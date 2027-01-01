#!/usr/bin/env python3
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
import contextlib, errno, fcntl, hashlib, importlib.util, io, json, os, stat, subprocess, sys, tempfile, time, threading, types, unittest
from unittest import mock
from pathlib import Path
import select
from types import SimpleNamespace

P=Path(__file__).with_name("dispatch_contract.py")
ROOT=P.parent.parent
sys.path.insert(0,str(P.parent))
sys.path.insert(0,str(ROOT/"tools"))
from fixture_processes import reap, unique_attempt_id  # noqa: E402
from fixtures.host_scan import scan_only  # noqa: E402
import dispatch_contract as D
import dispatch_contract_process as PROC
from replica_batch_contract import build_manifest
from split_module_fixture import patch_split


class PidfdOpenTest(unittest.TestCase):
 def raw(self, result=7, error=0):
  import ctypes
  syscall=mock.Mock(return_value=result)
  libc=types.SimpleNamespace(syscall=syscall)
  patches=(mock.patch.object(D.os,"pidfd_open",None,create=True),
           mock.patch.object(D.sys,"platform","linux"),
           mock.patch("platform.machine",return_value="x86_64"),
           mock.patch.object(ctypes,"CDLL",return_value=libc),
           mock.patch.object(ctypes,"get_errno",return_value=error),
           mock.patch.object(D.os,"set_inheritable"))
  return contextlib.ExitStack(), patches, syscall

 def test_native_delegation_and_original_error(self):
  with mock.patch.object(D.os,"pidfd_open",return_value=12,create=True) as native:
   self.assertEqual(D.pidfd_open(123,4),12)
   native.assert_called_once_with(123,4)
  failure=PermissionError(errno.EPERM,"native refused")
  with mock.patch.object(D.os,"pidfd_open",side_effect=failure,create=True):
   with self.assertRaises(PermissionError) as caught:
    D.pidfd_open(123)
   self.assertIs(caught.exception,failure)

 def test_raw_success_zero_and_descriptor_close_on_post_open_failure(self):
  stack,patches,syscall=self.raw(result=0)
  with stack:
   for patch in patches: stack.enter_context(patch)
   self.assertEqual(D.pidfd_open(123),0)
   self.assertEqual([arg.value for arg in syscall.call_args.args],[434,123,0])
   D.os.set_inheritable.assert_called_once_with(0,False)
  stack,patches,syscall=self.raw(result=9)
  with stack:
   for patch in patches: stack.enter_context(patch)
   D.os.set_inheritable.side_effect=OSError(errno.EIO,"cloexec")
   with mock.patch.object(D.os,"close") as close:
    with self.assertRaises(OSError): D.pidfd_open(123)
    close.assert_called_once_with(9)

 def test_absent_native_binding_uses_raw_syscall(self):
  import ctypes
  syscall=mock.Mock(return_value=0)
  native=getattr(D.os,"pidfd_open",None)
  had_native=hasattr(D.os,"pidfd_open")
  if had_native:
   delattr(D.os,"pidfd_open")
  try:
   with mock.patch.object(D.sys,"platform","linux"), \
        mock.patch("platform.machine",return_value="x86_64"), \
        mock.patch.object(ctypes,"CDLL",return_value=types.SimpleNamespace(syscall=syscall)), \
        mock.patch.object(D.os,"set_inheritable") as inheritable:
    self.assertEqual(D.pidfd_open(1),0)
    self.assertEqual([arg.value for arg in syscall.call_args.args],[434,1,0])
    inheritable.assert_called_once_with(0,False)
  finally:
   if had_native:
    setattr(D.os,"pidfd_open",native)

 def test_raw_errno_is_preserved(self):
  for error,kind in ((errno.ESRCH,ProcessLookupError),(errno.EPERM,PermissionError),
                     (errno.EINVAL,OSError),(errno.ENOSYS,OSError)):
   with self.subTest(error=error):
    stack,patches,_=self.raw(result=-1,error=error)
    with stack:
     for patch in patches: stack.enter_context(patch)
     with self.assertRaises(kind) as caught: D.pidfd_open(123)
     self.assertEqual(caught.exception.errno,error)

 def test_invalid_arguments_cannot_narrow_to_another_process(self):
  stack,patches,syscall=self.raw()
  with stack:
   for patch in patches: stack.enter_context(patch)
   for pid,flags,error in ((object(),0,TypeError),(1,object(),TypeError),
                           (1<<32,0,OverflowError),(-(1<<31)-1,0,OverflowError),
                           (1,-1,OverflowError),(1,1<<32,OverflowError)):
    with self.subTest(pid=pid,flags=flags):
     with self.assertRaises(error): D.pidfd_open(pid,flags)
   syscall.assert_not_called()

 def test_unsupported_platform_abis_and_loading_fail_closed(self):
  import ctypes
  with mock.patch.object(D.os,"pidfd_open",None,create=True):
   with mock.patch.object(D.sys,"platform","darwin"):
    with self.assertRaises(OSError) as caught: D.pidfd_open(1)
    self.assertEqual(caught.exception.errno,errno.ENOSYS)
   with mock.patch.object(D.sys,"platform","linux"):
    for machine in ("mips64","alpha","unknown"):
     with mock.patch("platform.machine",return_value=machine), \
          mock.patch.object(ctypes,"CDLL") as libc:
      with self.assertRaises(OSError) as caught: D.pidfd_open(1)
      self.assertEqual(caught.exception.errno,errno.ENOSYS)
      libc.assert_not_called()
    with mock.patch("platform.machine",return_value="x86_64"), \
         mock.patch.object(ctypes,"sizeof",return_value=4), \
         mock.patch.object(ctypes,"CDLL") as libc:
     with self.assertRaises(OSError) as caught: D.pidfd_open(1)
     self.assertEqual(caught.exception.errno,errno.ENOSYS)
     libc.assert_not_called()
    with mock.patch("platform.machine",return_value="x86_64"):
     for libc in (mock.Mock(side_effect=OSError("missing libc")),
                  mock.Mock(return_value=types.SimpleNamespace()),
                  mock.Mock(return_value=types.SimpleNamespace(syscall=None))):
      with mock.patch.object(ctypes,"CDLL",libc):
       with self.assertRaises(OSError) as caught: D.pidfd_open(1)
       self.assertEqual(caught.exception.errno,errno.ENOSYS)
     with mock.patch.dict(sys.modules,{"ctypes":None}):
      with self.assertRaises(OSError) as caught: D.pidfd_open(1)
      self.assertEqual(caught.exception.errno,errno.ENOSYS)

CURRENT="attempt_schema_version=2,dispatch_depth=2,transport=headless,execution_surface=registered-headless,registered_worker=1,fallback_hop=same-harness-headless"

def controlled_process_scope(jobs):
 # Contract and registry consumer fixtures observe the same controlled actors.
 spec=importlib.util.spec_from_file_location("contract_process_fixture",
                                          P.with_name("dispatch_registry.test.py"))
 module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module)
 return module.fixture_process_scope(jobs)

class ControlledConsumerTestCase(unittest.TestCase):
 """Known actor fixtures; raw observer tests keep their normal procfs scans."""
 def run(self,result=None):
  with controlled_process_scope(lambda:getattr(self,"jobs",None)):
   return super().run(result)

class RegistryMetadataCacheTest(unittest.TestCase):
 """The row parse cache keeps about one registry of row text, never every generation."""
 def rows(self,count,start=0):
  return [f"attempt_id=att-{i:06d},harness=codex,status_word=open,launch_claimed=1,"
          f"note={'x'*40},log_file=/state/logs/row-{i:06d}.jsonl" for i in range(start,start+count)]
 def test_results_match_a_plain_parse_and_each_caller_gets_its_own_dict(self):
  cache=D._RegistryMetadataCache(64,1<<20)
  for pipe in ["a=1,b=x=y,c,d=", "dup=1,dup=2", "", "k=v"]+self.rows(3):
   expected=dict(part.split("=",1) for part in pipe.split(",") if "=" in part)
   self.assertEqual(dict(cache(pipe)),expected)
   self.assertEqual(dict(cache(pipe)),expected)
  info=cache.cache_info()
  self.assertEqual((info.hits,info.misses,info.maxsize,info.currsize),(7,7,64,7))
  first,second=D.parse_registry_metadata("a=1"),D.parse_registry_metadata("a=1")
  first["a"]="changed"
  self.assertEqual(second,{"a":"1"})
 def test_row_text_bound_drops_the_oldest_rows_first(self):
  rows=self.rows(40)
  budget=sum(len(pipe) for pipe in rows[:10])
  cache=D._RegistryMetadataCache(1000,budget)
  for pipe in rows:
   cache(pipe)
  self.assertLessEqual(cache._bytes,budget)
  self.assertEqual(list(cache._entries),rows[-10:])
  cache(rows[-10])                        # a hit refreshes, so the next miss drops rows[-9]
  cache(self.rows(1,start=99)[0])
  self.assertIn(rows[-10],cache._entries)
  self.assertNotIn(rows[-9],cache._entries)
  cache.cache_clear()
  self.assertEqual((cache._bytes,cache.cache_info().currsize,len(cache._shared)),(0,0,0))
 def test_field_names_and_short_values_are_shared_and_long_values_are_not(self):
  cache=D._RegistryMetadataCache(64,1<<20)
  left,right=(dict(cache(pipe)) for pipe in self.rows(2))
  name=lambda row,key:next(k for k in row if k==key)
  self.assertIs(name(left,"harness"),name(right,"harness"))
  self.assertIs(left["harness"],right["harness"])
  self.assertIs(left["launch_claimed"],right["launch_claimed"])
  self.assertIsNot(left["note"],right["note"])            # 40 characters: not shared
  with patch_split(D,"_REGISTRY_METADATA_SHARED_MAX",4):
   for pipe in self.rows(5,start=10):
    cache(pipe)
   self.assertLessEqual(len(cache._shared),4)
 def test_the_module_cache_keeps_the_lru_surface_and_its_bounds(self):
  info=D._registry_metadata_items.cache_info()
  self.assertEqual(info.maxsize,D._REGISTRY_METADATA_CACHE_SIZE)
  self.assertEqual(D._registry_metadata_items.maxbytes,D._REGISTRY_METADATA_CACHE_BYTES)
  D._registry_metadata_items.cache_clear()
  D.parse_registry_metadata("attempt_id=att-1");D.parse_registry_metadata("attempt_id=att-1")
  self.assertEqual(D._registry_metadata_items.cache_info()[:2],(1,1))

class PreviousBootQuiescenceTest(unittest.TestCase):
 def test_boot_only_claim_matches_kernel_then_keeps_process_checks(self):
  import resource_run_registry as R
  boot='10000088-0000-4000-8000-000000000097'
  metadata={'pid':'123','pid_start':'456','pid_ns':'pid:[789]'}
  identity={'pid':123,'starttime':'456','pid_namespace':789,'boot_id':boot}
  with mock.patch.object(R,'recorded_governor_identity',return_value=identity), \
    mock.patch.object(R,'boot_identity',return_value={}), \
    mock.patch.object(R,'kernel_boot_id',return_value=boot), \
    patch_split(D,'_attempt_process_quiescence_impl',
                return_value=D.ProcessQuiescence('live','still-running')) as normal:
   result=D.attempt_process_quiescence(metadata)
   self.assertEqual((result.state,result.reason),('live','still-running'))
   normal.assert_called_once_with(metadata)
  for recorded,current in ((identity,None),(identity,'10000094-0000-4000-8000-0000000000a3'),
      ({**identity,'boot_id':None},boot),({**identity,'boot_host':'local'},boot)):
   with self.subTest(recorded=recorded,current=current), \
     mock.patch.object(R,'recorded_governor_identity',return_value=recorded), \
     mock.patch.object(R,'boot_identity',return_value={}), \
     mock.patch.object(R,'kernel_boot_id',return_value=current), \
     patch_split(D,'_attempt_process_quiescence_impl') as normal:
    result=D.attempt_process_quiescence(metadata)
    self.assertEqual((result.state,result.reason),('unverifiable','process-boot-unverifiable'))
    normal.assert_not_called()

 def test_exact_retained_identity_uses_shared_host_proof_before_pid_reuse(self):
  import resource_run_registry as R
  old='10000094-0000-4000-8000-0000000000a3'
  current={'boot_id':'10000088-0000-4000-8000-000000000097','boot_host':'local'}
  with tempfile.TemporaryDirectory() as td:
   metadata={'artifact_root':td,'pid':'123','pid_start':'456','pid_ns':'pid:[789]'}
   state=Path(td)/'.runtime/model-worker-governor/state.json';state.parent.mkdir(parents=True)
   identity={'pid':123,'starttime':'456','pid_namespace':789,'boot_id':old}
   def write(value):state.write_text(json.dumps({'claims':{'token':{'claimant_identity':value}}}))
   with mock.patch.object(R,'boot_identity',return_value=current), \
     mock.patch.object(R,'local_boot_history',return_value={old,current['boot_id']}), \
     patch_split(D,'_attempt_process_quiescence_impl',side_effect=AssertionError('reused PID')):
    write(identity)
    result=D.attempt_process_quiescence(metadata)
    self.assertEqual((result.state,result.reason),('quiescent','host-reboot'))
    for value in ({**identity,'boot_host':'foreign'}, {**identity,'boot_id':'invalid'}):
     write(value)
     self.assertEqual(D.attempt_process_quiescence(metadata).state,'unverifiable')
    write(identity)
    with mock.patch.object(R,'local_boot_history',return_value={current['boot_id']}):
     self.assertEqual(D.attempt_process_quiescence(metadata).state,'unverifiable')
    for changes in ({'claimant_pid':124}, {'claimant_starttime':'wrong'},
      {'claimant_witness':{'identity':{**identity,'boot_host':'foreign'}}}):
     state.write_text(json.dumps({'claims':{'token':{'claimant_identity':identity,**changes}}}))
     self.assertEqual(D.attempt_process_quiescence(metadata).state,'unverifiable')
    state.write_text(json.dumps({'claims':{'old':{'claimant_identity':identity},
      'current':{'claimant_identity':{**identity,'boot_id':current['boot_id']}}}}))
    self.assertEqual(D.attempt_process_quiescence(metadata).state,'unverifiable')
   write({**identity,**current})
   expected=D.ProcessQuiescence('live','normal-current-boot')
   with mock.patch.object(R,'boot_identity',return_value=current), \
     patch_split(D,'_attempt_process_quiescence_impl',return_value=expected) as normal:
    self.assertEqual(D.attempt_process_quiescence(metadata),expected)
    normal.assert_called_once_with(metadata)


class RuntimeOwnerLaunchPredicateTest(unittest.TestCase):
 def test_workflow_receipt_uses_the_shared_exact_predicate(self):
  args=type("Args",(),dict(worker_type="owner",owner_route_binding=None,
      route_file="/route.json",dispatch_depth=1))()
  self.assertTrue(D.is_runtime_owner_launch(args))
  self.assertEqual(D.workflow_completion_receipt(args),",workflow_completion=runtime-v1")
  args.dispatch_depth=2
  self.assertFalse(D.is_runtime_owner_launch(args))
  self.assertEqual(D.workflow_completion_receipt(args),"")
  args.dispatch_depth=1;args.worker_type="stage"
  self.assertFalse(D.is_runtime_owner_launch(args))

def cancellation_metadata(attempt="att-cancellation-proof",portable=False):
 metadata={
  "attempt_id":attempt,"route_id":"rt-recovery",
  "route_hash":"sha256:"+"4"*64,"route_node":"execute",
  "pid":"41","pid_start":"900","pgid":"41",
  "pid_scope":"namespace-local","pid_observer_ns":"pid:[401]",
  "pid_ns":"pid:[401]","launch_lifecycle":"detached",
 }
 if portable:
  metadata.update({
   "launch_outcome":"governed-process-group-drained",
   "group_reap_proof":D.GROUP_REAP_PROOF,"group_reap_pgid":"41",
   "attempt_descendant_proof":D.ATTEMPT_DESCENDANT_PROOF,
   "attempt_descendant_observer_ns":"pid:[401]",
  })
 return metadata

def attempt_row(metadata,status="open"):
 pipe=CURRENT+","+",".join(f"{key}={value}" for key,value in metadata.items())
 return f"2026-08-25T00:00:00Z\t{status}\t/r\t/w\texecute\t{pipe}"

@contextlib.contextmanager
def controlled_metadata_scope(metadata):
 """Use the original fixture fields as the controlled actor census."""
 with tempfile.TemporaryDirectory() as td:
  jobs=Path(td)/"jobs.log";jobs.write_text(attempt_row(metadata)+"\n")
  with controlled_process_scope(jobs):yield

class RegistrationParseTest(unittest.TestCase):
 def test_the_literal_attempt_check_agrees_with_the_parsed_identity(self):
  for pipe,attempt,expected in (("attempt_id=att-a1,x=1","att-a1",True),
                                ("attempt_id=att-a10","att-a1",False),
                                ("parent_attempt_id=att-a1,attempt_id=att-b","att-a1",False),
                                ("note=attempt_id=att-a1,attempt_id=att-b","att-a1",False),
                                ("attempt_id=att-b,attempt_id=att-a1","att-a1",True),
                                ("attempt_id=,x=1","",True),("x=1","",False)):
   self.assertEqual(D.row_has_attempt(pipe,attempt),expected,(pipe,attempt))
   self.assertEqual(D.row_has_attempt(pipe,attempt),D.parse_registry_metadata(pipe).get("attempt_id")==attempt)
 def test_one_parse_per_row_text_stays_aligned_with_every_read(self):
  parsed=D._RegistryParse(); row="t\topen\tr\tw\ts\tattempt_id=att-a1"
  first=parsed.rows([row,"malformed"]); later=parsed.rows(["new\tdone\tr\tw\ts\tattempt_id=att-b",row])
  self.assertIsNone(first[1]); self.assertIs(later[1],first[0])
  self.assertEqual(later[0][1]["attempt_id"],"att-b"); self.assertEqual(first[0][0][1],"open")
  with patch_split(D,"parse_registry_metadata",side_effect=AssertionError("parsed again")):
   self.assertIs(parsed.rows([row])[0],first[0])


class FrameLaunchGateTest(unittest.TestCase):
 def test_launch_degradation_uses_existing_writer_and_write_failure_is_harmless(self):
  with tempfile.TemporaryDirectory() as td:
   base=Path(td); jobs=base/"jobs.log"; jobs.touch()
   route={"route_id":"rt-launch-ledger","route_hash":"sha256:launch-ledger"}
   D.record_frame_launch_degradation(route,jobs,["att-capacity"],"att-first","codex")
   records=[json.loads(line) for line in (base/"degradations"/"rt-launch-ledger.jsonl").read_text().splitlines()]
   self.assertEqual(len(records),1)
   self.assertEqual(records[0]["writer"],"dispatch_contract.py")
   self.assertEqual(records[0]["reason"],"frame-single-available-harness")
   self.assertEqual(records[0]["prior_attempt_ids"],["att-capacity"])
   D.record_frame_launch_degradation(route,jobs,[],"att-first","codex",
       reason="frame-other-harness-unusable",detail='{"codex":"limited"}')
   records=[json.loads(line) for line in (base/"degradations"/"rt-launch-ledger.jsonl").read_text().splitlines()]
   self.assertEqual(records[-1]["reason"],"frame-other-harness-unusable")
   self.assertEqual(records[-1]["detail"],"[detail omitted]")
   with mock.patch("dispatch_degradation.record_degradation",return_value=None):
    self.assertIsNone(D.record_frame_launch_degradation(route,jobs,["att-capacity"],"att-first","codex"))

 def fixture(self, base, harnesses=("codex", "claude"), candidates=("codex", "claude")):
  route={"dispatch_contract_version":3,"route_id":"rt-frame-gate",
         "route_hash":"sha256:frame-gate","effective_intensity":"standard",
         "dispatch_evidence":{"tuples":[{"status":"supported","child_harness":h}
                                         for h in candidates]},
         "human_gate_bindings":[{"gate":"frame-review","node":"plan","position":"entry"}],
         "nodes":[{"id":n,"dispatch_depth":1,"worker_type":"frame","unit":"plan/frame",
                   "depends_on":[],"continuation":{"kind":"human-gate","gate":"frame-review"}}
                  for n in ("frame","frame-alternative")]+
                 [{"id":"plan","depends_on":["frame","frame-alternative"]}]}
  rows=[]; markers={}
  for node,harness in zip(route["nodes"],harnesses):
   attempt="att-"+node["id"]
   marker={"attempt_id":attempt,"registered_worker":True}
   markers[node["id"]]=marker
   metadata={"attempt_id":attempt,"route_id":route["route_id"],"route_hash":route["route_hash"],
             "route_node":node["id"],"harness":harness,"worker_type":"frame",
             "note":"completed-marker"}
   rows.append(attempt_row(metadata,"done"))
   directory=base/".dispatch"/"completion"/route["route_id"]
   directory.mkdir(parents=True,exist_ok=True)
   (directory/(node["id"]+".json")).write_text(json.dumps(marker))
  path=base/"route.json";path.write_text(json.dumps(route))
  jobs=base/"jobs.log";jobs.write_text("\n".join(rows))
  return route,path,jobs,markers,rows

 def test_actual_pair_allows_same_harness_personas_and_rejects_unsupported(self):
  with tempfile.TemporaryDirectory() as td:
   base=Path(td)
   for harnesses,candidates,reason in (
       (("codex","claude"),("codex","claude"),None),
       (("codex","codex"),("codex","claude"),None),
       (("codex","codex"),("codex",),None),
       (("codex","opencode"),("codex","claude"),"frame-harness-unsupported")):
    with self.subTest(harnesses=harnesses,candidates=candidates):
     route,path,jobs,markers,rows=self.fixture(base,harnesses,candidates)
     if reason:
      with self.assertRaises(D.DispatchContractError) as caught:
       D._frame_pair_attempt_gate(route,route["nodes"][-1],markers,jobs,rows)
      self.assertEqual(caught.exception.reason,reason)
     else:
      D._frame_pair_attempt_gate(route,route["nodes"][-1],markers,jobs,rows)

 def test_standard_owner_is_fenced_by_real_gate_journal(self):
  import workflow_state as WS
  from types import SimpleNamespace
  with tempfile.TemporaryDirectory() as td:
   base=Path(td);route,path,jobs,markers,rows=self.fixture(base)
   binding=SimpleNamespace(route_file=str(path))
   with patch_split(D,"completion_marker_is_current",return_value=True), \
        patch_split(D,"completion_attempt_readiness",return_value=D.AttemptReadiness("ready","test")):
    with self.assertRaises(D.DispatchContractError) as caught:
     D.owner_frame_launch_gate(binding,"start",base,jobs)
    self.assertEqual(caught.exception.reason,"human-gate-not-raised")
    ledger=WS.WorkflowLedger(route["route_id"],route["route_hash"],jobs=jobs)
    ledger.set_workflow_state("BLOCKED_HUMAN_GATE",evidence={"gate":"frame-review"},actor="gate")
    with self.assertRaises(D.DispatchContractError) as caught:
     D.owner_frame_launch_gate(binding,"start",base,jobs)
    self.assertEqual(caught.exception.reason,"human-gate-unreleased")
    ledger.set_workflow_state("RUNNING",evidence={"released_gate":"frame-review",
      "decision":"proceed","actor_kind":"human","released_by":"test-person"},actor="gate")
    D.owner_frame_launch_gate(binding,"start",base,jobs)
    # Same-harness personas remain valid after a real human release.
    self.fixture(base,("codex","codex"))
    D.owner_frame_launch_gate(binding,"start",base,jobs)

 def test_owner_gate_accepts_a_fan_out_after_the_frame_pair(self):
  # 2026-09-30 Cairn report: autopilot-spec standard starts research and
  # research-alternative after the two frames; the gate demanded one entry.
  import workflow_state as WS
  from types import SimpleNamespace
  with tempfile.TemporaryDirectory() as td:
   base=Path(td);route,path,jobs,markers,rows=self.fixture(base)
   route["nodes"]=route["nodes"][:2]+[{"id":n,"depends_on":["frame","frame-alternative"]}
                                      for n in ("research","research-alternative")]
   route["human_gate_bindings"]=[{"gate":"frame-review","node":"research","position":"entry"}]
   path.write_text(json.dumps(route))
   binding=SimpleNamespace(route_file=str(path))
   with patch_split(D,"completion_marker_is_current",return_value=True), \
        patch_split(D,"completion_attempt_readiness",return_value=D.AttemptReadiness("ready","test")):
    ledger=WS.WorkflowLedger(route["route_id"],route["route_hash"],jobs=jobs)
    ledger.set_workflow_state("BLOCKED_HUMAN_GATE",evidence={"gate":"frame-review"},actor="gate")
    with self.assertRaises(D.DispatchContractError) as caught:
     D.owner_frame_launch_gate(binding,"start",base,jobs)
    self.assertEqual(caught.exception.reason,"human-gate-unreleased")
    ledger.set_workflow_state("RUNNING",evidence={"released_gate":"frame-review",
      "decision":"proceed","actor_kind":"human","released_by":"test-person"},actor="gate")
    D.owner_frame_launch_gate(binding,"start",base,jobs)
   route["nodes"]=route["nodes"][:2]
   path.write_text(json.dumps(route))
   with self.assertRaises(D.DispatchContractError) as caught:
    D.owner_frame_launch_gate(binding,"start",base,jobs)
   self.assertEqual(caught.exception.reason,"frame-owner-entry-invalid")

 def test_legacy_same_harness_pair_needs_no_quota_proof_or_degradation(self):
  with tempfile.TemporaryDirectory() as td:
   base=Path(td);route,path,jobs,markers,rows=self.fixture(base,("codex","codex"))
   for node in route["nodes"][:2]:
    node["harness_diversity"]="cross-harness"
   before=json.dumps(route,sort_keys=True)
   with mock.patch.object(D,"_frame_capacity_failures",side_effect=AssertionError("unneeded quota proof")), \
        mock.patch("dispatch_degradation.record_degradation") as record:
    self.assertEqual(D.frame_harness_admission(route,jobs,rows,["codex","codex"],[None,None]),[])
    D._frame_pair_attempt_gate(route,route["nodes"][-1],markers,jobs,rows)
   record.assert_not_called()
   self.assertEqual(json.dumps(route,sort_keys=True),before)

 def test_duplicate_or_empty_frame_persona_is_refused_on_either_harness(self):
  with tempfile.TemporaryDirectory() as td:
   base=Path(td)
   for harnesses in (("codex","codex"),("codex","claude")):
    route,path,jobs,markers,rows=self.fixture(base,harnesses)
    for values in (("same","same"),(" ","other"),("same",None)):
     for node,value in zip(route["nodes"],values):
      node["perspective"]=value
     with self.assertRaises(D.DispatchContractError) as caught:
      D._frame_pair_attempt_gate(route,route["nodes"][-1],markers,jobs,rows)
     self.assertEqual(caught.exception.reason,"frame-perspective-duplicate")

 def test_one_frame_leg_passes_only_on_a_framed_route(self):
  # User decision 2026-10-07: a framed route may run one leg; a recipe still frames with the pair.
  with tempfile.TemporaryDirectory() as td:
   base=Path(td);route,path,jobs,markers,rows=self.fixture(base)
   route["nodes"]=[route["nodes"][0],{"id":"route-decision","kind":"runtime-terminal","terminal":True,
                                       "depends_on":["frame"]}]
   del markers["frame-alternative"]
   with self.assertRaises(D.DispatchContractError) as caught:
    D._frame_pair_attempt_gate(route,route["nodes"][-1],markers,jobs,rows)
   self.assertEqual(caught.exception.reason,"frame-pair-incomplete")
   route.update(capability="route-frame",selection={"shape":"framed"})
   D._frame_pair_attempt_gate(route,route["nodes"][-1],markers,jobs,rows)
   self.assertEqual(D.frame_harness_admission(route,jobs,rows,["codex"],[None]),[])
   with self.assertRaises(D.DispatchContractError) as caught:
    D.frame_harness_admission(route,jobs,rows,["codex","claude"],[None,None])
   self.assertEqual(caught.exception.reason,"frame-harness-unsupported")

 def test_same_attempt_cannot_supply_both_frame_personas(self):
  with tempfile.TemporaryDirectory() as td:
   base=Path(td);route,path,jobs,markers,rows=self.fixture(base,("codex","codex"))
   markers["frame-alternative"]["attempt_id"]=markers["frame"]["attempt_id"]
   with self.assertRaises(D.DispatchContractError):
    D._frame_pair_attempt_gate(route,route["nodes"][-1],markers,jobs,rows)



class DispatchContractTest(unittest.TestCase):
 def test_repository_diagnosis_shares_a_deadline_between_both_git_calls(self):
  result=types.SimpleNamespace(returncode=0,stdout="/repo\n",stderr="")
  bare=types.SimpleNamespace(returncode=0,stdout="false\n",stderr="")
  with mock.patch.object(D.time,"monotonic",side_effect=[10.0,10.22]), \
       mock.patch.object(D.subprocess,"run",side_effect=[result,subprocess.TimeoutExpired("git",0.14)]) as run:
   self.assertEqual(D.diagnose_repository_start("/repo",deadline=10.36)["state"],"error")
   self.assertEqual(run.call_count,2)
   self.assertAlmostEqual(run.call_args_list[0].kwargs["timeout"],0.36)
   self.assertAlmostEqual(run.call_args_list[1].kwargs["timeout"],0.14)
  with mock.patch.object(D.subprocess,"run",side_effect=[result,bare]) as run:
   self.assertEqual(D.diagnose_repository_start("/repo")["state"],"git")
   self.assertEqual([call.kwargs["timeout"] for call in run.call_args_list],[60,60])

 def test_repository_diagnosis_keeps_git_non_git_and_broken_git_distinct(self):
  with tempfile.TemporaryDirectory() as td:
   root=Path(td);repo=root/"repo";repo.mkdir()
   subprocess.run(["git","init","-q",str(repo)],check=True)
   child=repo/"nested";child.mkdir()
   self.assertEqual(D.diagnose_repository_start(child)["state"],"git")
   self.assertEqual(D.work_root_identity(child),str(repo.resolve()))
   plain=root/"plain";plain.mkdir()
   self.assertEqual(D.diagnose_repository_start(plain)["state"],"non-git")
   with self.assertRaisesRegex(D.DispatchContractError,"non-git-route-identity-unbound"):
    D.work_root_identity(plain)
   broken=root/"broken";broken.mkdir();(broken/".git").mkdir()
   self.assertEqual(D.diagnose_repository_start(broken)["state"],"error")

 def test_access_observation_exempts_exiting_and_vanished_processes_only(self):
  entry=Path("/proc/4242")
  stat_tail=lambda state,flags: "4242 (fixture) %s 1 2 3 4 5 %d 7 8 9 10 11 12 13 14 15 16 17 18 99" % (state,flags)
  with mock.patch.object(Path,"stat",return_value=types.SimpleNamespace(st_uid=os.getuid())), \
       mock.patch.object(Path,"read_text",side_effect=lambda *a,**k: stat_tail("S",4)), \
       patch_split(D,"_forked_across_uid_boundary",return_value=False):
   self.assertEqual(D._tag_access_observation(entry,"99"),("", ""))

  for error in (FileNotFoundError(), ProcessLookupError()):
   with self.subTest(error=type(error).__name__), \
        mock.patch.object(Path,"stat",return_value=types.SimpleNamespace(st_uid=os.getuid())), \
        mock.patch.object(Path,"read_text",side_effect=error):
    self.assertEqual(D._tag_access_observation(entry,"99"),("", ""))

  with mock.patch.object(Path,"stat",return_value=types.SimpleNamespace(st_uid=os.getuid())), \
       mock.patch.object(Path,"read_text",return_value=stat_tail("S",0)), \
       patch_split(D,"_forked_across_uid_boundary",return_value=False):
   self.assertEqual(D._tag_access_observation(entry,"99"),
                    ("99", "procfs-environ:4242:same-uid-unobservable"))

 def test_cancel_closes_witness_only_on_cancelled_receipt(self):
  with tempfile.TemporaryDirectory() as td:
   root=Path(td)
   handle=D.create_witness(root,"reservation")
   token="cancel-receipt-token"
   D._GOVERNOR_WITNESS_HANDLES[D._governor_witness_key(root,token)]=handle
   with patch_split(D,"_governor_json",return_value={"state":"unclaimed"}), \
        mock.patch.object(D.subprocess,"run",return_value=subprocess.CompletedProcess([],0,stdout="reservation=absent\n",stderr="")):
    D.cancel_governor_reservation(Path("governor"),root,token)
   self.assertIn(D._governor_witness_key(root,token),D._GOVERNOR_WITNESS_HANDLES)
   self.assertFalse(handle._closed)
   D.close_witness(handle)
   D._GOVERNOR_WITNESS_HANDLES.pop(D._governor_witness_key(root,token),None)

 def test_reserve_receipt_validation_closes_unretained_witness(self):
  with tempfile.TemporaryDirectory() as td:
   root=Path(td)
   handles=[]
   real_create_witness=D.create_witness
   def witness(*args,**kwargs):
    handle=real_create_witness(root,"reservation")
    handles.append(handle)
    return handle
   with patch_split(D,"create_witness",side_effect=witness), \
        patch_split(D,"_governor_json",return_value={"tokens":[]}):
    with self.assertRaises(D.DispatchContractError):
     D.reserve_governor_token(Path("governor"),root,"dispatch")
   self.assertEqual(len(handles),1)
   self.assertTrue(handles[0]._closed)

 def test_governor_witness_map_is_root_scoped_and_provided_token_is_not_owned(self):
  with tempfile.TemporaryDirectory() as td:
   a,b=Path(td)/"a",Path(td)/"b";token="a"*32
   with patch_split(D,"_governor_json",return_value={"tokens":[token]}):
    D.reserve_governor_token(Path("governor"),a,"dispatch")
    D.reserve_governor_token(Path("governor"),b,"dispatch")
   ha=D._GOVERNOR_WITNESS_HANDLES[D._governor_witness_key(a,token)]
   hb=D._GOVERNOR_WITNESS_HANDLES[D._governor_witness_key(b,token)]
   try:
    with patch_split(D,"_governor_json",return_value={"state":"unclaimed"}), mock.patch.object(D.subprocess,"run",return_value=subprocess.CompletedProcess([],0,stdout="reservation=cancelled\n",stderr="")):
     D.cancel_governor_reservation(Path("governor"),a,token)
    self.assertTrue(ha._closed);self.assertFalse(hb._closed)
    with patch_split(D,"_governor_json",return_value={"state":"unclaimed"}), patch_split(D,"create_witness",side_effect=AssertionError("provided token must not issue FD")):
     self.assertEqual(D.reserve_governor_token(Path("governor"),b,"dispatch",provided_token=token)[0],token)
    self.assertFalse(hb._closed)
   finally:
    D.close_witness(ha);D.close_witness(hb)
    D._GOVERNOR_WITNESS_HANDLES.pop(D._governor_witness_key(a,token),None)
    D._GOVERNOR_WITNESS_HANDLES.pop(D._governor_witness_key(b,token),None)

 def test_cancel_claim_race_requires_exact_issuer_receipt_before_fd_return(self):
  with tempfile.TemporaryDirectory() as td:
   root=Path(td);token="b"*32;h=D.create_witness(root,"reservation")
   key=D._governor_witness_key(root,token);D._GOVERNOR_WITNESS_HANDLES[key]=h
   try:
    with self.assertRaises(D.DispatchContractError):D._return_governor_witness(root,token,{"owner_witness":{}})
    self.assertFalse(h._closed)
    with patch_split(D,"_governor_json",side_effect=[{"state":"unclaimed"},{"state":"claimed","owner_witness":h.binding()}]), mock.patch.object(D.subprocess,"run",return_value=subprocess.CompletedProcess([],75,stdout="",stderr="reservation already claimed")):
     D.cancel_governor_reservation(Path("governor"),root,token)
    self.assertTrue(h._closed);self.assertNotIn(key,D._GOVERNOR_WITNESS_HANDLES)
   finally:D.close_witness(h);D._GOVERNOR_WITNESS_HANDLES.pop(key,None)

 def test_governor_refusal_fields_from_refused_payload(self):
  with tempfile.TemporaryDirectory() as td:
   refusal={"state":"refused","refusal":"start-budget","class":"dispatch",
            "used":20,"limit":20,"retryable":True,"retry_after_seconds":41,"frees_at":1790000600}
   script=Path(td)/"fake_governor_refused.py"
   script.write_text(
    "import json,sys\n"
    "print(json.dumps("+repr(refusal)+"))\n"
    "print('model-worker-governor: rolling model-worker start budget reached: "
    "class=dispatch used=20 limit=20 retry_after_seconds=41',file=sys.stderr)\n"
    "sys.exit(75)\n")
   with self.assertRaises(D.DispatchContractError) as caught:
    D._governor_json([sys.executable,str(script)])
   self.assertEqual(caught.exception.reason,"model-worker-governor-denied")
   self.assertEqual(D.governor_refusal_fields(caught.exception),{
    "retryable":"1","refusal":"start-budget","worker_class":"dispatch",
    "retry_after_seconds":"41","frees_at":"1790000600",
   })

 def test_governor_refusal_fields_empty_for_kill_switch(self):
  with tempfile.TemporaryDirectory() as td:
   script=Path(td)/"fake_governor_kill_switch.py"
   script.write_text(
    "import sys\n"
    "print('model-worker-governor: model-worker kill switch active',file=sys.stderr)\n"
    "sys.exit(75)\n")
   with self.assertRaises(D.DispatchContractError) as caught:
    D._governor_json([sys.executable,str(script)])
   self.assertEqual(D.governor_refusal_fields(caught.exception),{})

 def test_versioned_source_registry_fallback_matrix(self):
  with tempfile.TemporaryDirectory() as td:
   base=Path(td)
   runtime=base/"runtime"
   bundle=runtime/".harness"/"bundles"/"bundle-id"/"source"
   release=base/".local"/"share"/"hearting"/"releases"/"v2.41.0"
   checkout=base/"hearting-checkout"
   userhome=base/"userhome"
   bundle.mkdir(parents=True);release.mkdir(parents=True);checkout.mkdir();userhome.mkdir()
   stable_env={"HOME":str(userhome)}
   stable_jobs=(userhome/".local"/"state"/"hearting"/"dispatch"/"jobs.log").resolve()

   # Bundle activation-owned root is unaffected by chain-3 supersession.
   selected=D.resolve_global_registry(bundle,None,1,"start",{})
   self.assertEqual(selected.path,runtime/".harness"/"dispatch"/"jobs.log")
   self.assertEqual(selected.source,"activation-runtime")
   self.assertEqual(
    D.resolve_dispatch_state_root(bundle,environ={}),
    runtime/".harness"/"dispatch")

   # State-root chain (3) supersession (SD-112 §13.33.2-(8), B-16): a shared
   # managed release now defaults to the stable per-user root instead of its
   # release-relative tree. Succession moves file *contents* into the
   # successor release, not the sealed `jobs_path` *identity* that
   # `revalidate_launch_compatibility` compares -- exactly the drift this
   # migration closes.
   release_selected=D.resolve_global_registry(release,None,1,"start",stable_env)
   self.assertEqual(release_selected.path,stable_jobs)
   self.assertEqual(release_selected.source,"stable-state-root")
   self.assertEqual(
    D.resolve_dispatch_state_root(release,environ=stable_env),
    stable_jobs.parent)

   internal=bundle/".dispatch"/"jobs.log"
   for resolver in (
    lambda: D.resolve_global_registry(checkout,str(internal),1,"start",{}),
    lambda: D.resolve_global_registry(
     checkout,None,1,"start",{"AGENT_DISPATCH_JOBS":str(internal)}),
    lambda: D.resolve_dispatch_state_root(checkout,explicit_jobs=internal,environ={}),
    lambda: D.resolve_dispatch_state_root(
     checkout,environ={"AGENT_DISPATCH_JOBS":str(internal)}),
   ):
    with self.assertRaises(D.DispatchContractError) as caught:
     resolver()
    self.assertEqual(caught.exception.reason,"versioned-source-registry-fallback")

   # Maintainer checkout also defaults to the stable root now; only an
   # explicit chain ①/② selection picks the checkout-local `.dispatch`
   # (decision 2 / "isolated opt-in").
   checkout_selected=D.resolve_global_registry(checkout,None,1,"start",stable_env)
   self.assertEqual(checkout_selected.path,stable_jobs)
   self.assertEqual(checkout_selected.source,"stable-state-root")
   self.assertEqual(
    D.resolve_dispatch_state_root(checkout,environ=stable_env),
    stable_jobs.parent)

   isolated=checkout/".dispatch"/"jobs.log"
   isolated_selected=D.resolve_global_registry(checkout,str(isolated),1,"start",{})
   self.assertEqual(isolated_selected.path,isolated.resolve())
   self.assertEqual(
    D.resolve_dispatch_state_root(checkout,explicit_jobs=isolated,environ={}),
    isolated.resolve().parent)

   # B-16: `environ={}` must never fabricate a real user home. With none of
   # HARNESS_STATE_ROOT/XDG_STATE_HOME/HOME set, the chain-③ fallback fails
   # closed *before* touching the filesystem instead of guessing a default.
   with self.assertRaises(D.DispatchContractError) as caught:
    D.resolve_global_registry(checkout,None,1,"start",{})
   self.assertEqual(caught.exception.reason,"dispatch-state-root-unresolved")
   with self.assertRaises(D.DispatchContractError) as caught:
    D.resolve_dispatch_state_root(checkout,environ={})
   self.assertEqual(caught.exception.reason,"dispatch-state-root-unresolved")

 def test_inherited_jobs_argument_defaults_only_to_the_inherited_registry(self):
  # An omitted `--jobs` takes AGENT_DISPATCH_JOBS when set; with nothing
  # inherited it stays required, so no fallback registry is ever guessed.
  with mock.patch.dict(os.environ,{"AGENT_DISPATCH_JOBS":"/state/jobs.log"}):
   options=D.inherited_jobs_argument()
  self.assertEqual((options["default"],options["required"]),("/state/jobs.log",False))
  env={k:v for k,v in os.environ.items() if k!="AGENT_DISPATCH_JOBS"}
  for value in (None,""):
   if value is not None: env["AGENT_DISPATCH_JOBS"]=value
   with mock.patch.dict(os.environ,env,clear=True):
    options=D.inherited_jobs_argument()
   self.assertEqual((options["default"],options["required"]),(None,True))

 def test_codex_standard_owner_network_profile_is_exactly_scoped(self):
  self.assertTrue(D.codex_standard_owner_network_enabled(
   dispatch_depth=1, worker_type="owner", intensity="standard",
   sandbox="workspace-write"))
  for changed in (
   {"dispatch_depth":2}, {"worker_type":"support"}, {"worker_type":"review"},
   {"sandbox":"danger-full-access"},
  ):
   values={"dispatch_depth":1, "worker_type":"owner", "intensity":"standard",
           "sandbox":"workspace-write"}
   values.update(changed)
   self.assertFalse(D.codex_standard_owner_network_enabled(**values), changed)
  # PG-51: a quick (and so also a report-scope) owner has the same network posture.
  for intensity in ("direct", "quick", "standard", "thorough"):
   self.assertTrue(D.codex_standard_owner_network_enabled(
    dispatch_depth=1, worker_type="owner", intensity=intensity,
    sandbox="workspace-write"), intensity)

 def test_codex_worker_network_posture_is_exactly_the_declared_set(self):
  import itertools
  granted=set()
  for depth, worker, sandbox, gpu, fence in itertools.product(
   (0,1,2), ("owner","stage","review","support","frame"),
   ("read-only","workspace-write","danger-full-access"), (False,True), (False,True)):
   if D.codex_worker_network_posture(dispatch_depth=depth, worker_type=worker,
     sandbox=sandbox, gpu_resource_owner=gpu, observation_only=fence):
    granted.add((depth, worker, sandbox, gpu, fence))
  self.assertEqual(granted, {
   (1,"owner","workspace-write",False,False), (1,"owner","workspace-write",True,False),
   (1,"support","workspace-write",False,False), (1,"support","workspace-write",True,False),
   (1,"review","workspace-write",False,False), (1,"review","workspace-write",True,False),
   (1,"owner","danger-full-access",True,False)})

 def test_recovery_metadata_round_trips_through_annotate_and_close(self):
  with tempfile.TemporaryDirectory() as td:
   jobs=Path(td)/"jobs.log";attempt="att-recovery-schema"
   row=(f"2026-08-25T00:00:00Z\topen\t/r\t/w\texecute\t{CURRENT},"
        f"route_id=rt-source,route_node=execute,attempt_id={attempt}")
   self.assertTrue(D.claim_attempt_row(jobs,attempt,row))
   rid="rec-"+"3"*64  # an existing SD-106 recovery row's identity
   mutable={
    "recovery_id":rid,
    "retry_ordinal":"1",
    "retry_attempt_id":"att-retry-schema",
    "retry_claimed_at":"2026-08-25T00:00:01Z",
    "cancellation_quiescence_receipt":
     D.ATTEMPT_CANCELLATION_QUIESCENCE_RECEIPT,
    "cancellation_receipt_digest":"sha256:"+"2"*64,
    "quiescence_pgid_proof":D.GROUP_REAP_PROOF,
    "quiescence_descendant_proof":D.ATTEMPT_DESCENDANT_PROOF,
   }
   self.assertTrue(D.annotate_attempt_row(jobs,attempt,mutable))
   annotated=D.parse_registry_metadata(jobs.read_text().strip().split("\t",5)[5])
   D.validate_attempt_metadata(annotated)
   self.assertEqual({key:annotated[key] for key in mutable},mutable)
   terminal={
    "classifier_source":D.AUTOMATIC_RECEIPTLESS_CLASSIFIER,
    "failure_class":"cancelled",
    "receipt_state":"unavailable",
    "marker_state":"absent",
   }
   self.assertTrue(D.close_attempt_row_if(
    jobs,attempt,"cancelled-receipt-unavailable",lambda _fields:True,
    evidence=terminal))
   fields=jobs.read_text().strip().split("\t",5)
   closed=D.parse_registry_metadata(fields[5])
   D.validate_attempt_metadata(closed)
   self.assertEqual(fields[1],"done")
   self.assertEqual({key:closed[key] for key in mutable},mutable)
   self.assertEqual({key:closed[key] for key in terminal},terminal)

 def test_cancellation_quiescence_requires_both_empty_sets_and_authority(self):
  metadata=cancellation_metadata()
  cases=(
   ("both-empty",D.ProcessGroupObservation("empty"),
    D.ProcessGroupObservation("empty"),True,True),
   ("descendants-unverifiable",D.ProcessGroupObservation("empty"),
    D.ProcessGroupObservation("unverifiable",reason="foreign"),True,False),
   ("group-populated",D.ProcessGroupObservation(
     "populated",((41,"900","S"),)),
    D.ProcessGroupObservation("empty"),True,False),
   ("foreign-namespace",D.ProcessGroupObservation("empty"),
    D.ProcessGroupObservation("empty"),False,False),
  )
  for name,group,descendants,authority,expected in cases:
   with self.subTest(name=name),patch_split(
    D,"process_group_observation",return_value=group,
   ),patch_split(
    D,"attempt_tagged_descendants",return_value=descendants,
   ),patch_split(
    D,"attempt_scan_namespace_authority",return_value=authority,
   ):
    proof=D.prove_attempt_quiescence(metadata,max_wait_seconds=0)
   self.assertEqual(proof.proven,expected)
   self.assertEqual(
    proof.reason,
    "cancellation-quiescence-proven" if expected
    else "cancellation-quiescence-unproven")

 def test_cancellation_quiescence_wait_is_bounded(self):
  metadata=cancellation_metadata()
  populated=D.ProcessGroupObservation("populated",((41,"900","S"),))
  with patch_split(
   D,"process_group_observation",return_value=populated,
  ),patch_split(
   D,"attempt_tagged_descendants",return_value=D.ProcessGroupObservation("empty"),
  ),patch_split(
   D,"attempt_scan_namespace_authority",return_value=True,
  ),mock.patch.object(
   D.time,"monotonic",side_effect=(10.0,10.05,10.05,10.2),
  ),mock.patch.object(D.time,"sleep") as sleep:
   proof=D.prove_attempt_quiescence(
    metadata,max_wait_seconds=0.1,poll_seconds=0.05)
  self.assertFalse(proof.proven)
  self.assertEqual(sleep.call_count,1)

 def test_authenticated_portable_teardown_is_equal_but_live_evidence_wins(self):
  metadata=cancellation_metadata(portable=True)
  unverifiable=D.ProcessGroupObservation("unverifiable",reason="foreign")
  with patch_split(
   D,"process_group_observation",return_value=unverifiable,
  ),patch_split(
   D,"attempt_tagged_descendants",return_value=unverifiable,
  ),patch_split(
   D,"attempt_scan_namespace_authority",return_value=False,
  ):
   portable=D.prove_attempt_quiescence(metadata,max_wait_seconds=0)
  self.assertTrue(portable.proven)
  self.assertEqual(portable.source,"authenticated-namespace-portable")
  self.assertRegex(portable.portable_receipt_digest,r"^sha256:[0-9a-f]{64}$")

  with patch_split(
   D,"process_group_observation",return_value=D.ProcessGroupObservation(
    "populated",((41,"900","S"),)),
  ),patch_split(
   D,"attempt_tagged_descendants",return_value=unverifiable,
  ),patch_split(
   D,"attempt_scan_namespace_authority",return_value=False,
  ):
   stale=D.prove_attempt_quiescence(metadata,max_wait_seconds=0)
  self.assertFalse(stale.proven)

 def test_cancellation_receipt_seals_exact_and_portable_paths_once(self):
  for portable in (False,True):
   with self.subTest(portable=portable),tempfile.TemporaryDirectory() as td:
    jobs=Path(td)/"jobs.log";metadata=cancellation_metadata(portable=portable)
    jobs.write_text(attempt_row(metadata)+"\n",encoding="utf-8")
    group=(D.ProcessGroupObservation("unverifiable",reason="foreign")
           if portable else D.ProcessGroupObservation("empty"))
    descendants=(D.ProcessGroupObservation("unverifiable",reason="foreign")
                 if portable else D.ProcessGroupObservation("empty"))
    with patch_split(
     D,"process_group_observation",return_value=group,
    ),patch_split(
     D,"attempt_tagged_descendants",return_value=descendants,
    ),patch_split(
     D,"attempt_scan_namespace_authority",return_value=not portable,
    ):
     proof=D.prove_attempt_quiescence(metadata,max_wait_seconds=0)
    with patch_split(
     D,"_atomic_registry_replace",wraps=D._atomic_registry_replace,
    ) as replace:
     digest=D.seal_cancellation_quiescence_receipt(
      jobs,metadata["attempt_id"],proof)
     replay=D.seal_cancellation_quiescence_receipt(
      jobs,metadata["attempt_id"],proof)
    self.assertEqual(replay,digest)
    self.assertEqual(replace.call_count,1)
    sealed=D.parse_registry_metadata(jobs.read_text().strip().split("\t",5)[5])
    self.assertEqual(
     sealed["cancellation_quiescence_receipt"],
     D.ATTEMPT_CANCELLATION_QUIESCENCE_RECEIPT)
    self.assertEqual(sealed["cancellation_receipt_digest"],digest)
    self.assertEqual(sealed["quiescence_pgid_proof"],D.GROUP_REAP_PROOF)
    self.assertEqual(
     sealed["quiescence_descendant_proof"],D.ATTEMPT_DESCENDANT_PROOF)

 def test_stored_cancellation_receipt_revalidates_binding_and_digest(self):
  with tempfile.TemporaryDirectory() as td:
   jobs=Path(td)/"jobs.log";metadata=cancellation_metadata()
   jobs.write_text(attempt_row(metadata)+"\n",encoding="utf-8")
   empty=D.ProcessGroupObservation("empty")
   with patch_split(D,"process_group_observation",return_value=empty), \
        patch_split(D,"attempt_tagged_descendants",return_value=empty), \
        patch_split(D,"attempt_scan_namespace_authority",return_value=True):
    proof=D.prove_attempt_quiescence(metadata,max_wait_seconds=0)
   D.seal_cancellation_quiescence_receipt(jobs,metadata["attempt_id"],proof)
   raw=jobs.read_text().strip().split("\t",5)
   drifted=D._updated_attempt_metadata(raw[5],{"pid_start":"901"})
   jobs.write_text("\t".join((*raw[:5],drifted))+"\n")
   with self.assertRaises(D.DispatchContractError) as caught:
    D.seal_cancellation_quiescence_receipt(jobs,metadata["attempt_id"],proof)
   self.assertEqual(caught.exception.reason,"cancellation-quiescence-proof-drift")

   jobs.write_text(attempt_row(metadata)+"\n",encoding="utf-8")
   digest=D.seal_cancellation_quiescence_receipt(jobs,metadata["attempt_id"],proof)
   raw=jobs.read_text().strip().split("\t",5)
   forged=D._updated_attempt_metadata(
    raw[5],{"cancellation_receipt_digest":"sha256:"+"f"*64})
   jobs.write_text("\t".join((*raw[:5],forged))+"\n")
   with self.assertRaises(D.DispatchContractError) as caught:
    D.seal_cancellation_quiescence_receipt(jobs,metadata["attempt_id"],proof)
   self.assertEqual(caught.exception.reason,"cancellation-quiescence-receipt-conflict")
   self.assertNotEqual(digest,"sha256:"+"f"*64)

 def test_four_field_marker_never_advances_to_false_pass(self):
  with tempfile.TemporaryDirectory() as td:
   base=Path(td);jobs=base/"jobs.log";attempt="att-marker-delivery"
   marker=base/"execute.json"
   marker.write_text(json.dumps({
    "schema_version":2,"route_id":"rt-delivery",
    "route_hash":"sha256:"+"3"*64,"node_id":"execute",
    "attempt_id":attempt,
   }),encoding="utf-8")
   metadata=(f"{CURRENT},attempt_id={attempt},route_id=rt-delivery,"
             f"route_hash=sha256:{'3'*64},route_node=execute,"
             f"completion_marker={marker},launch_outcome=never-launched")
   raw=f"2026-08-25T00:00:00Z\topen\t/r\t/w\texecute\t{metadata}"
   jobs.write_text(raw+"\n",encoding="utf-8")
   parsed=D.parse_registry_metadata(metadata)
   with patch_split(
    D,"_updated_attempt_metadata",wraps=D._updated_attempt_metadata,
   ) as update, patch_split(
    D,"_atomic_registry_replace",wraps=D._atomic_registry_replace,
   ) as replace, patch_split(
    D,"attempt_process_quiescence",
    side_effect=AssertionError("process inspection inside jobs lock"),
   ) as process:
    result=D.marker_bound_delivery_transaction(
     jobs,attempt,parent_attempt_id=attempt,
     expected_row_revision=hashlib.sha256(raw.encode()).hexdigest(),
     expected_process_identity=D.marker_bound_process_identity(parsed),
     process_observation=D.ProcessQuiescence("quiescent","fixture"),
    )
   self.assertFalse(result.advanced)
   self.assertEqual((result.status,result.verdict),("open",""))
   self.assertTrue(result.quiescent)
   self.assertEqual(result.owned_children,0)
   self.assertEqual(update.call_count,0)
   self.assertEqual(replace.call_count,0)
   process.assert_not_called()
   current=jobs.read_text(encoding="utf-8").strip()
   self.assertEqual(result.row_revision,hashlib.sha256(current.encode()).hexdigest())

 def test_duplicate_exact_attempt_or_owned_child_fails_closed(self):
  with tempfile.TemporaryDirectory() as td:
   base=Path(td);jobs=base/"jobs.log";attempt="att-marker-duplicate"
   marker=base/"execute.json";marker.write_text("{}")
   metadata=(f"{CURRENT},attempt_id={attempt},route_id=rt-delivery,"
             f"route_hash=sha256:{'3'*64},route_node=execute,"
             f"completion_marker={marker},launch_outcome=never-launched")
   raw=f"2026-08-25T00:00:00Z\topen\t/r\t/w\texecute\t{metadata}"
   child=(f"2026-08-25T00:00:01Z\topen\t/r\t/w\tchild\t{CURRENT},"
          f"attempt_id=att-owned-child,parent_attempt_id={attempt}")
   parsed=D.parse_registry_metadata(metadata)
   for duplicate in (raw,child):
    with self.subTest(duplicate=duplicate.split("\t")[4]):
     jobs.write_text("\n".join((raw,child,duplicate))+"\n")
     with self.assertRaises(D.DispatchContractError) as caught:
      D.marker_bound_delivery_transaction(
       jobs,attempt,parent_attempt_id=attempt,
       expected_row_revision=hashlib.sha256(raw.encode()).hexdigest(),
       expected_process_identity=D.marker_bound_process_identity(parsed),
       process_observation=D.ProcessQuiescence("quiescent","fixture"))
     self.assertEqual(caught.exception.reason,"attempt-row-not-unique")

 def test_full_marker_chain_is_proved_before_jobs_lock_and_advances_once(self):
  with tempfile.TemporaryDirectory() as td:
   base=Path(td);jobs=base/"jobs.log";attempt="att-marker-full"
   route_path=base/"route.json";marker_path=base/"execute.json"
   evidence=base/"evidence.md";evidence.write_text("verified\n")
   route={
    "route_id":"rt-delivery","route_hash":"sha256:"+"5"*64,
    "registry_digest":"sha256:"+"6"*64,
    "nodes":[{"id":"execute","completion_gate":"code-execute","dispatch_depth":2}],
   }
   route_path.write_text(json.dumps(route))
   marker={
    "schema_version":2,"sequence":1,"route_id":route["route_id"],
    "route_hash":route["route_hash"],"registry_digest":route["registry_digest"],
    "node_id":"execute","completion_gate":"code-execute","attempt_id":attempt,
    "dispatch_depth":2,"transport":"headless",
    "execution_surface":"registered-headless","registered_worker":True,
    "fallback_hop":"same-harness-headless",
    "evidence":{"path":str(evidence),"sha256":hashlib.sha256(evidence.read_bytes()).hexdigest()},
   }
   marker_path.write_text(json.dumps(marker))
   history=base/"execute.1.json";history.write_text(json.dumps(marker))
   link=base/f"execute.{attempt}.attempt.json"
   link.write_text(json.dumps({
    "schema_version":2,"route_id":route["route_id"],"node_id":"execute",
    "attempt_id":attempt,"dispatch_depth":2,"transport":"headless",
    "execution_surface":"registered-headless","registered_worker":True,
    "fallback_hop":"same-harness-headless",
    "evidence_sha256":marker["evidence"]["sha256"],
    "completion_marker":str(marker_path),"completion_marker_history":str(history),
   }))
   metadata=(f"{CURRENT},attempt_id={attempt},route_id={route['route_id']},"
             f"route_hash={route['route_hash']},route_node=execute,"
             f"route_file={route_path},completion_marker={marker_path},"
             "launch_outcome=never-launched")
   raw=f"2026-08-25T00:00:00Z\topen\t/r\t/w\texecute\t{metadata}"
   jobs.write_text(raw+"\n")
   guarded={route_path.resolve(),evidence.resolve(),history.resolve(),link.resolve()}
   original_read_text=Path.read_text;original_read_bytes=Path.read_bytes
   def assert_unlocked(path):
    if path.resolve() not in guarded: return
    with Path(f"{jobs}.lock").open("a") as probe:
     fcntl.flock(probe.fileno(),fcntl.LOCK_EX|fcntl.LOCK_NB)
     fcntl.flock(probe.fileno(),fcntl.LOCK_UN)
   def checked_read_text(path,*args,**kwargs):
    assert_unlocked(path);return original_read_text(path,*args,**kwargs)
   def checked_read_bytes(path,*args,**kwargs):
    assert_unlocked(path);return original_read_bytes(path,*args,**kwargs)
   parsed=D.parse_registry_metadata(metadata)
   with mock.patch.object(Path,"read_text",checked_read_text), \
        mock.patch.object(Path,"read_bytes",checked_read_bytes):
    result=D.marker_bound_delivery_transaction(
     jobs,attempt,parent_attempt_id=attempt,
     expected_row_revision=hashlib.sha256(raw.encode()).hexdigest(),
     expected_process_identity=D.marker_bound_process_identity(parsed),
     process_observation=D.ProcessQuiescence("quiescent","fixture"))
   self.assertTrue(result.advanced)
   self.assertEqual((result.status,result.verdict),("done","PASS"))

   # A publication timeout first delivered attention, then the same attempt
   # published the complete marker chain. Keep that old receipt and row bytes;
   # consumers must advance the recovered result without rerunning the worker.
   fields=jobs.read_text().strip().split("\t")
   recovered=D.parse_registry_metadata(fields[5])
   recovered.update({
    "note":D.DEFERRED_COMPLETION_NOTE,"failure_class":"infrastructure",
    "classifier_source":D.DEFERRED_COMPLETION_SOURCE,
    "reconcile_reason":"completion-transient:TimeoutExpired",
    "parent_sid":"thread-parent","parent_completion_delivery":"codex-native-queue",
   })
   old=dict(recovered);old.pop("completion_marker",None)
   recovered.update(D._delivery_intent_values(fields,old))
   recovered["note"]="completed-marker"
   self.assertFalse(D._delivery_commit_proven(recovered))
   fields[5]=",".join(f"{k}={v}" for k,v in recovered.items())
   settled="\t".join(fields)+"\n";jobs.write_text(settled)
   def observed(observation=None):
    return D.marker_bound_delivery_transaction(
     jobs,attempt,parent_attempt_id=attempt,
     expected_row_revision=hashlib.sha256(settled.strip().encode()).hexdigest(),
     expected_process_identity=D.marker_bound_process_identity(recovered),
     process_observation=observation or D.ProcessQuiescence("quiescent","fixture"),
     advance=False)
   from dispatch_completion_join import CurrentDeliveryState,delivery_classification
   def classification(value):
    return delivery_classification(CurrentDeliveryState(
     value.marker,value.marker_digest,value.row_revision,value.row_digest,
     value.status,value.verdict,value.quiescent,value.owned_children,value.advanced,
     completion_proven=value.completion_proven,terminal_conflict=value.terminal_conflict))
   recovered_result=observed()
   self.assertTrue(recovered_result.completion_proven)
   self.assertEqual(classification(recovered_result),"success")
   self.assertEqual(jobs.read_text(),settled)
   self.assertEqual(classification(observed(D.ProcessQuiescence("unverifiable","fixture"))),"attention")
   for verdict in ("fail","blocked"):
    with self.subTest(worker_verdict=verdict):
     failed={**recovered,"note":"dead-worker-"+verdict,
             "failure_class":verdict,"classifier_source":"worker-terminal-envelope-v1"}
     changed=fields[:];changed[5]=",".join(f"{k}={v}" for k,v in failed.items())
     jobs.write_text("\t".join(changed)+"\n")
     self.assertEqual(classification(observed()),"attention")
   conflicted={**recovered,"terminal_conflict":"1",
               "conflicting_terminal_note":"dead-worker-fail",
               "conflicting_failure_class":"fail"}
   changed=fields[:];changed[5]=",".join(f"{k}={v}" for k,v in conflicted.items())
   jobs.write_text("\t".join(changed)+"\n")
   self.assertEqual(classification(observed()),"attention")
   jobs.write_text(settled)
   marker_path.write_text(json.dumps({**marker,"attempt_id":"att-foreign"}))
   invalid=observed()
   self.assertFalse(invalid.completion_proven)
   self.assertEqual(classification(invalid),"attention")
   self.assertEqual(jobs.read_text(),settled)

 def test_marker_bound_delivery_revision_drift_refuses_false_pass(self):
  with tempfile.TemporaryDirectory() as td:
   base=Path(td);jobs=base/"jobs.log";attempt="att-marker-drift"
   marker=base/"execute.json"
   marker.write_text(json.dumps({
    "route_id":"rt-delivery","route_hash":"sha256:"+"4"*64,
    "node_id":"execute","attempt_id":attempt,
   }),encoding="utf-8")
   metadata=(f"{CURRENT},attempt_id={attempt},route_id=rt-delivery,"
             f"route_hash=sha256:{'4'*64},route_node=execute,"
             f"completion_marker={marker},launch_outcome=never-launched")
   raw=f"2026-08-25T00:00:00Z\topen\t/r\t/w\texecute\t{metadata}"
   jobs.write_text(raw+"\n",encoding="utf-8")
   parsed=D.parse_registry_metadata(metadata)
   with patch_split(D,"_atomic_registry_replace") as replace:
    result=D.marker_bound_delivery_transaction(
     jobs,attempt,parent_attempt_id=attempt,
     expected_row_revision="0"*64,
     expected_process_identity=D.marker_bound_process_identity(parsed),
     process_observation=D.ProcessQuiescence("quiescent","stale"),
    )
   self.assertFalse(result.advanced)
   self.assertFalse(result.quiescent)
   self.assertEqual((result.status,result.verdict),("open",""))
   replace.assert_not_called()

 def owner_row(self,attempt,pid,start,slug="owner",extra=""):
  return (f"2026-07-23T00:00:00Z\topen\t/repo\t/wt\t{slug}\t"
          "attempt_schema_version=2,dispatch_depth=1,transport=headless,"
          "execution_surface=registered-headless,registered_worker=1,"
          "fallback_hop=same-harness-headless,worker_type=owner,"
          f"attempt_id={attempt},pid={pid},pid_start={start}{extra}")

 def parent_row(self,attempt,pid,start,*,status="open",worktree="/wt",
                repo="/repo",slug="owner",extra=""):
  return (f"2026-08-13T00:00:00Z\t{status}\t{repo}\t{worktree}\t{slug}\t"
          "attempt_schema_version=2,dispatch_depth=1,transport=headless,"
          "execution_surface=registered-headless,registered_worker=1,"
          "fallback_hop=same-harness-headless,worker_type=owner,"
          f"attempt_id={attempt},pid={pid},pid_start={start}{extra}")

 def test_resolve_parent_extinction_proof_matrix(self):
  child={"attempt_schema_version":2,"dispatch_depth":2,"transport":"headless",
         "execution_surface":"registered-headless","registered_worker":1,
         "fallback_hop":"same-harness-headless","pid_scope":"namespace-local",
         "launch_lifecycle":"foreground-scoped","parent_attempt_id":"att-parent",
         "parent":"owner","repo":"/repo","worktree":"/wt",
         "route_id":"rt-parent","route_file":"/route.json"}
  terminal=self.parent_row("att-parent",999999,"1",status="done")
  rows=lambda *values: [(value.split("\t"), D.parse_registry_metadata(value.split("\t",5)[5]))
                        for value in values]
  with patch_split(D,"post_exit_receipt_reason",return_value="receipt"), \
       patch_split(D,"attempt_process_quiescence",return_value=D.ProcessQuiescence("quiescent","gone")):
   self.assertEqual(D.resolve_parent_extinction(child, rows(terminal)).state,"proven")
  with patch_split(D,"post_exit_receipt_reason",return_value="receipt"), \
       patch_split(
        D,"attempt_process_quiescence",
        return_value=D.ProcessQuiescence("live","local-pid-live")):
   proof=D.resolve_parent_extinction(child,rows(terminal))
   self.assertEqual(proof.state,"unproven")
   self.assertEqual(proof.reason,"parent-process-still-live:local-pid-live")
  for label, changed in (
   ("open", {"status":"open"}),
   ("detached", {"launch_lifecycle":"detached"}),
   ("host-pid", {"pid_scope":"host-visible"}),
   ("unregistered", {"registered_worker":0}),
   ("depth", {"dispatch_depth":1}),
   ("parent-contract", {"parent_dispatch_depth":2, "parent_worker_type":"stage"}),
   ("legacy-child", {"attempt_schema_version":1}),
   ("missing-parent", {"parent_attempt_id":""}),
   ("foreign-repo", {"repo":"/other"}),
   ("foreign-worktree", {"worktree":"/other"}),
   ("missing-repo", {"repo":""}),
   ("missing-worktree", {"worktree":""}),
   ("partial-route", {"route_file":""}),
   ("slug", {"parent":"retry"}),
  ):
   value=dict(child); value.update(changed)
   parent_status=changed.get("status","done")
   parent_slug="retry" if label == "slug" else "owner"
   row=terminal.replace("\tdone\t", f"\t{parent_status}\t", 1).replace("\towner\t", f"\t{parent_slug}\t", 1)
   if label == "parent-contract":
    row=row.replace("dispatch_depth=1,", "dispatch_depth=2,").replace("worker_type=owner", "worker_type=stage")
   self.assertEqual(D.resolve_parent_extinction(value, rows(row)).state,"unproven",label)
  self.assertEqual(D.resolve_parent_extinction(child, ()).reason,"parent-attempt-absent")
  self.assertEqual(D.resolve_parent_extinction(child, rows(terminal, terminal)).reason,"parent-attempt-ambiguous")
  legacy_parent=terminal.replace("attempt_schema_version=2","attempt_schema_version=1")
  self.assertEqual(D.resolve_parent_extinction(child,rows(legacy_parent)).reason,
                   "parent-contract-not-current")
  missing_parent_repo=self.parent_row(
   "att-parent",999999,"1",status="done",repo="")
  self.assertEqual(
   D.resolve_parent_extinction(child,rows(missing_parent_repo)).reason,
   "parent-identity-incomplete")
  conflicting_sibling=(
   "2026-08-13T00:00:01Z\topen\t/repo\t/wt\tchild-other\t"
   "attempt_schema_version=2,dispatch_depth=2,transport=headless,"
   "execution_surface=registered-headless,registered_worker=1,"
   "fallback_hop=same-harness-headless,worker_type=stage,"
   "attempt_id=att-child-other,parent=owner,parent_attempt_id=att-parent,"
   "route_id=rt-other,route_file=/other-route.json")
  self.assertEqual(
   D.resolve_parent_extinction(
    child,rows(terminal,conflicting_sibling)).reason,
   "parent-route-context-conflict")
  with patch_split(D,"canonical_repository_identity",return_value="/same-repo"), \
       patch_split(D,"post_exit_receipt_reason",return_value="receipt"):
   other_tree=dict(child,worktree="/same-repo-other-worktree")
   self.assertEqual(D.resolve_parent_extinction(other_tree,rows(terminal)).reason,
                    "parent-worktree-foreign")
  watcher_parent=self.parent_row(
   "att-parent",999999,"1",status="done")
  observation={"state":"extinct","parent_attempt_id":"att-parent",
               "pid":"999999","pid_start":"1",
               "pid_observer_ns":"pid:[watcher]"}
  with patch_split(D,"post_exit_receipt_reason",return_value=""), \
       patch_split(
        D,"attempt_process_quiescence",
        return_value=D.ProcessQuiescence(
         "unverifiable","local-process-group-identity-unverifiable")), \
       patch_split(D,"process_namespace_identity",return_value="pid:[watcher]"), \
       patch_split(D,"_proc_observation",return_value=("missing","","")):
   proof=D.resolve_parent_extinction(child,rows(watcher_parent),observation)
   self.assertEqual(proof.reason,"parent-terminal-watcher-pid-extinct")
   live_observation=dict(observation,pid_start="2")
   self.assertEqual(
    D.resolve_parent_extinction(child,rows(watcher_parent),live_observation).state,
    "unproven")
   foreign_observation=dict(observation,pid_observer_ns="pid:[foreign]")
   self.assertEqual(
    D.resolve_parent_extinction(child,rows(watcher_parent),foreign_observation).state,
    "unproven")
   with patch_split(D,"_proc_observation",return_value=("inaccessible","","")):
    self.assertEqual(
     D.resolve_parent_extinction(child,rows(watcher_parent),observation).state,
     "unproven")
   namespace_parent=self.parent_row(
    "att-parent",999999,"1",status="done",extra=",pid_scope=namespace-local")
   self.assertEqual(
    D.resolve_parent_extinction(child,rows(namespace_parent),observation).state,
    "unproven")
  with patch_split(D,"post_exit_receipt_reason",return_value=""), \
       patch_split(D,"attempt_process_quiescence",return_value=D.ProcessQuiescence("unverifiable","live")):
   self.assertEqual(D.resolve_parent_extinction(child, rows(terminal)).state,"unproven")

 # F-1: parent_completion_window's typed `source` pins the fail-closed axes
 # (§F-1.2) — one fixture per source value, absent/not-open/ambiguous/
 # contract-invalid/foreign-slug/foreign-worktree/pid-start-mismatch fail
 # closed, only live-process/live-supervisor-lease defer.
 def test_parent_completion_window_source_axes(self):
  with tempfile.TemporaryDirectory() as td:
   base=Path(td);jobs=base/"jobs.log"
   child_fields=["2026-08-13T00:00:00Z","open","/repo","/wt","leg","meta"]

   jobs.write_text("")
   self.assertEqual(
    D.parent_completion_window(jobs,child_fields,{}).source,
    "parent-attempt-absent")

   child_meta={"parent_attempt_id":"att-parent","parent":"owner"}
   self.assertEqual(
    D.parent_completion_window(jobs,child_fields,child_meta).source,
    "parent-attempt-absent")

   jobs.write_text(self.parent_row("att-parent",999999,"1",status="done")+"\n")
   self.assertEqual(
    D.parent_completion_window(jobs,child_fields,child_meta).source,
    "parent-attempt-not-open")

   jobs.write_text(
    self.parent_row("att-parent",999999,"1")+"\n"+
    self.parent_row("att-parent",999998,"1")+"\n")
   self.assertEqual(
    D.parent_completion_window(jobs,child_fields,child_meta).source,
    "parent-attempt-ambiguous")

   jobs.write_text(
    "2026-08-13T00:00:00Z\topen\t/repo\t/wt\towner\t"
    "attempt_schema_version=1,attempt_id=att-parent\n")
   self.assertEqual(
    D.parent_completion_window(jobs,child_fields,child_meta).source,
    "parent-contract-invalid")

   jobs.write_text(self.parent_row("att-parent",999999,"1",slug="different")+"\n")
   self.assertEqual(
    D.parent_completion_window(jobs,child_fields,child_meta).source,
    "parent-identity-foreign")

   jobs.write_text(
    self.parent_row("att-parent",999999,"1",worktree="/wt-foreign")+"\n")
   self.assertEqual(
    D.parent_completion_window(jobs,child_fields,child_meta).source,
    "parent-identity-foreign")

   proc=subprocess.Popen(["sleep","30"])
   try:
    jobs.write_text(self.parent_row("att-parent",proc.pid,"1")+"\n")
    window=D.parent_completion_window(jobs,child_fields,child_meta)
    self.assertFalse(window.deferred)
    self.assertTrue(window.source.startswith("parent-not-live:"),window.source)

    start=D.process_start_ticks(proc.pid)
    jobs.write_text(self.parent_row("att-parent",proc.pid,start)+"\n")
    self.assertEqual(
     D.parent_completion_window(jobs,child_fields,child_meta),
     D.ParentCompletionWindow(True,"parent-live:process"))
   finally:
    proc.kill();proc.wait(timeout=5)

   lease=D.supervisor_lease_path(jobs,"att-parent")
   lease.parent.mkdir(parents=True)
   holder=lease.open("a+")
   fcntl.flock(holder.fileno(),fcntl.LOCK_EX|fcntl.LOCK_NB)
   try:
    nonce="a"*64
    extra=(",harness=codex,runtime_sandbox=workspace-write,"
           "completion_delivery=app-server-supervised,"
           f"supervisor_lease={D.SUPERVISOR_LEASE_KIND},"
           f"supervisor_lease_file={lease},supervisor_lease_nonce={nonce},"
           "pid_scope=namespace-local,"
           "pid_observer_ns=pid:[outer],pid_ns=pid:[outer]")
    jobs.write_text(self.parent_row("att-parent",424242,"1",extra=extra)+"\n")
    holder.seek(0);holder.truncate()
    holder.write(f"kind={D.SUPERVISOR_LEASE_KIND}\nattempt_id=att-parent\nnonce={nonce}\n")
    holder.flush()
    with patch_split(D,"process_namespace_identity",return_value="pid:[inner]"):
     window=D.parent_completion_window(jobs,child_fields,child_meta)
    self.assertEqual(window,D.ParentCompletionWindow(True,"parent-live:supervisor-lease"))
   finally:
    fcntl.flock(holder.fileno(),fcntl.LOCK_UN);holder.close()

 def test_live_parent_binding_is_attempt_exact_and_same_slug_safe(self):
  with tempfile.TemporaryDirectory() as td:
   jobs=Path(td)/"jobs.log"
   first=subprocess.Popen(["sleep","60"])
   second=subprocess.Popen(["sleep","60"])
   try:
    first_start=D.process_start_ticks(first.pid);second_start=D.process_start_ticks(second.pid)
    jobs.write_text(self.owner_row("att-parent-first",first.pid,first_start)+"\n"+
                    self.owner_row("att-parent-second",second.pid,second_start)+"\n")
    with self.assertRaises(D.DispatchContractError) as caught:
     D.resolve_live_parent_attempt(jobs,parent_slug="owner",repo="/repo",worktree="/wt")
    self.assertEqual(caught.exception.reason,"parent-attempt-ambiguous")
    binding=D.resolve_live_parent_attempt(
     jobs,parent_slug="owner",repo="/repo",worktree="/wt",
     expected_attempt_id="att-parent-second")
    self.assertEqual(binding.attempt_id,"att-parent-second")
    self.assertEqual((binding.observed_pid,binding.observed_pid_start),(second.pid,second_start))
   finally:
    for proc in (first,second):
     if proc.poll() is None:proc.kill()
     proc.wait()

 def test_parent_wait_reuses_generation_without_taking_the_writer_lock(self):
  import dispatch_registry_cache as cache
  with tempfile.TemporaryDirectory() as td:
   jobs=Path(td)/"jobs.log"
   parent=subprocess.Popen(["sleep","30"])
   try:
    start=D.process_start_ticks(parent.pid)
    row=self.owner_row("att-parent-wait",parent.pid,start)+"\n"
    jobs.write_text(row)
    binding=D.resolve_live_parent_attempt(jobs,parent_slug="owner",repo="/repo",worktree="/wt",
                                         expected_attempt_id="att-parent-wait")
    cache.clear_cache();cache.reset_metrics()
    with Path(str(jobs)+".lock").open("a") as lock:
     fcntl.flock(lock,fcntl.LOCK_EX)
     with mock.patch.object(D.fcntl,"flock",side_effect=AssertionError("wait reacquired jobs lock")):
      self.assertTrue(D.parent_attempt_binding_is_live(jobs,binding))
      self.assertTrue(D.parent_attempt_binding_is_live(jobs,binding))
    self.assertEqual(cache.metrics_snapshot()["content_reads"],1)
    stamp=jobs.stat()
    staged=Path(td)/"jobs-replacement.log"
    staged.write_text(row.replace("\topen\t","\tdone\t"))
    staged.replace(jobs)
    os.utime(jobs,ns=(stamp.st_atime_ns,stamp.st_mtime_ns))
    self.assertFalse(D.parent_attempt_binding_is_live(jobs,binding))
    jobs.unlink();jobs.write_text(row)
    self.assertTrue(D.parent_attempt_binding_is_live(jobs,binding))
    parent.kill();parent.wait()
    self.assertFalse(D.parent_attempt_binding_is_live(jobs,binding))
   finally:
    if parent.poll() is None:parent.kill()
    parent.wait()

 def test_dead_or_identity_missing_parent_prevents_claim(self):
  with tempfile.TemporaryDirectory() as td:
   jobs=Path(td)/"jobs.log"
   jobs.write_text(self.owner_row("att-parent-dead",99999971,"1")+"\n")
   with self.assertRaises(D.DispatchContractError) as caught:
    D.resolve_live_parent_attempt(
     jobs,parent_slug="owner",repo="/repo",worktree="/wt",
     expected_attempt_id="att-parent-dead")
   self.assertEqual(caught.exception.reason,"parent-attempt-not-live")

 def test_supervised_lease_is_live_only_when_exact_held_and_pid_namespace_unverifiable(self):
  for descendants in (D.ProcessGroupObservation("empty"),
                      D.ProcessGroupObservation("populated",((901,"1"),)),
                      D.ProcessGroupObservation("unverifiable",reason="foreign")):
   with self.subTest(descendants=descendants.state):
    self._check_supervised_lease_with_descendants(descendants)

 def _check_supervised_lease_with_descendants(self,descendants):
  with tempfile.TemporaryDirectory() as td, \
       patch_split(D,"attempt_tagged_descendants",return_value=descendants):
   base=Path(td);jobs=base/"jobs.log";attempt="att-parent-lease"
   parent=subprocess.Popen(["sleep","60"])
   lease=D.supervisor_lease_path(jobs,attempt)
   lease.parent.mkdir(parents=True)
   holder=lease.open("a+")
   fcntl.flock(holder.fileno(),fcntl.LOCK_EX|fcntl.LOCK_NB)
   try:
    start=D.process_start_ticks(parent.pid)
    nonce="a"*64
    extra=(",harness=codex,runtime_sandbox=workspace-write,"
           "completion_delivery=app-server-supervised,"
           f"supervisor_lease={D.SUPERVISOR_LEASE_KIND},"
           f"supervisor_lease_file={lease},supervisor_lease_nonce={nonce},"
           "pid_scope=namespace-local,"
           "pid_observer_ns=pid:[outer],pid_ns=pid:[outer]")
    jobs.write_text(self.owner_row(attempt,parent.pid,start,extra=extra)+"\n")
    holder.seek(0);holder.truncate()
    holder.write(f"kind={D.SUPERVISOR_LEASE_KIND}\nattempt_id={attempt}\nnonce={nonce}\n")
    holder.flush()
    with patch_split(D,"process_namespace_identity",return_value="pid:[inner]"):
     binding=D.resolve_live_parent_attempt(
      jobs,parent_slug="owner",repo="/repo",worktree="/wt",
      expected_attempt_id=attempt)
     self.assertTrue(D.parent_attempt_binding_is_live(jobs,binding))
    self.assertEqual(binding.liveness_source,"supervisor-lease")
    self.assertIsNone(binding.observed_pid)
    self.assertTrue(D.parent_attempt_binding_is_live(jobs,binding))
    # A normal writer may observe supervision while owning jobs.lock.
    real_flock=D.fcntl.flock
    def no_nested_jobs_lock(fd,operation):
     if (operation & fcntl.LOCK_EX and os.path.realpath(os.readlink(f"/proc/self/fd/{fd}"))==str(jobs)+".lock"):
      raise AssertionError("supervision observation reacquired jobs lock")
     return real_flock(fd,operation)
    with Path(str(jobs)+".lock").open("a") as registry_lock:
     real_flock(registry_lock,fcntl.LOCK_EX)
     with mock.patch.object(D.fcntl,"flock",side_effect=no_nested_jobs_lock):
      self.assertTrue(D.parent_attempt_binding_is_live(jobs,binding))
    sealed_row=jobs.read_text()
    jobs.write_text(sealed_row.replace(
     f"supervisor_lease_nonce={nonce}",f"supervisor_lease_nonce={'e'*64}"))
    self.assertFalse(D.parent_attempt_binding_is_live(jobs,binding))
    jobs.write_text(sealed_row)

    fcntl.flock(holder.fileno(),fcntl.LOCK_UN);holder.close();holder=None
    with patch_split(D,"process_namespace_identity",return_value="pid:[inner]"):
     with self.assertRaises(D.DispatchContractError) as released:
      D.resolve_live_parent_attempt(
       jobs,parent_slug="owner",repo="/repo",worktree="/wt",
       expected_attempt_id=attempt)
    self.assertEqual(released.exception.reason,"parent-attempt-not-live")

    foreign_holder=lease.open("w+")
    foreign_holder.write("kind=flock-v1\nattempt_id=att-foreign\nnonce="+("f"*64)+"\n")
    foreign_holder.flush()
    fcntl.flock(foreign_holder.fileno(),fcntl.LOCK_EX|fcntl.LOCK_NB)
    try:
     with patch_split(D,"process_namespace_identity",return_value="pid:[inner]"):
      with self.assertRaises(D.DispatchContractError) as foreign:
       D.resolve_live_parent_attempt(
        jobs,parent_slug="owner",repo="/repo",worktree="/wt",
        expected_attempt_id=attempt)
     self.assertEqual(foreign.exception.reason,"parent-attempt-not-live")
    finally:
     fcntl.flock(foreign_holder.fileno(),fcntl.LOCK_UN);foreign_holder.close()

    target=base/"foreign-lease";target.touch()
    lease.unlink();lease.symlink_to(target)
    target_holder=target.open("a+")
    fcntl.flock(target_holder.fileno(),fcntl.LOCK_EX|fcntl.LOCK_NB)
    try:
     with patch_split(D,"process_namespace_identity",return_value="pid:[inner]"):
      with self.assertRaises(D.DispatchContractError) as symlinked:
       D.resolve_live_parent_attempt(
        jobs,parent_slug="owner",repo="/repo",worktree="/wt",
        expected_attempt_id=attempt)
     self.assertEqual(symlinked.exception.reason,"parent-attempt-not-live")
    finally:
     fcntl.flock(target_holder.fileno(),fcntl.LOCK_UN);target_holder.close()
   finally:
    if holder is not None:
     fcntl.flock(holder.fileno(),fcntl.LOCK_UN);holder.close()
    if parent.poll() is None:parent.kill()
    parent.wait()

 def test_supervised_lease_never_overrides_positive_pid_reuse(self):
  with tempfile.TemporaryDirectory() as td:
   base=Path(td);jobs=base/"jobs.log";attempt="att-parent-reused"
   lease=D.supervisor_lease_path(jobs,attempt);lease.parent.mkdir(parents=True)
   holder=lease.open("a+");fcntl.flock(holder.fileno(),fcntl.LOCK_EX|fcntl.LOCK_NB)
   try:
    nonce="b"*64
    extra=(",harness=codex,runtime_sandbox=workspace-write,"
           "completion_delivery=app-server-supervised,"
           f"supervisor_lease={D.SUPERVISOR_LEASE_KIND},"
           f"supervisor_lease_file={lease},supervisor_lease_nonce={nonce}")
    jobs.write_text(self.owner_row(attempt,437,"20",extra=extra)+"\n")
    holder.write(f"kind={D.SUPERVISOR_LEASE_KIND}\nattempt_id={attempt}\nnonce={nonce}\n")
    holder.flush()
    with patch_split(
        D,"_proc_observation",return_value=("present","different","S")):
     with self.assertRaises(D.DispatchContractError) as caught:
      D.resolve_live_parent_attempt(
       jobs,parent_slug="owner",repo="/repo",worktree="/wt",
       expected_attempt_id=attempt)
    self.assertEqual(caught.exception.reason,"parent-attempt-not-live")
    # SD-OPEN-61: neither a dead/reused leader nor tagged survivors can make
    # an exact held lease authoritative outside the namespace-only fallback.
    for observation in (("present","different","S"),("missing",None,None)):
     with self.subTest(observation=observation), \
          patch_split(D,"_proc_observation",return_value=observation), \
          patch_split(D,"attempt_tagged_descendants",return_value=
                            D.ProcessGroupObservation("populated",((901,"1"),))):
      with self.assertRaises(D.DispatchContractError) as rejected:
       D.resolve_live_parent_attempt(
        jobs,parent_slug="owner",repo="/repo",worktree="/wt",
        expected_attempt_id=attempt)
      self.assertEqual(rejected.exception.reason,"parent-attempt-not-live")
   finally:
    fcntl.flock(holder.fileno(),fcntl.LOCK_UN);holder.close()

 def test_parent_refusal_reports_process_reason_and_observer_namespaces(self):
  with tempfile.TemporaryDirectory() as td:
   jobs=Path(td)/"jobs.log"
   jobs.write_text(self.owner_row("att-parent-diagnostic",437,"20",extra=
    ",pid_observer_ns=pid:[outer],pid_ns=pid:[outer]")+"\n")
   for reason in ("local-pid-reused","process-namespace-unverifiable"):
    with self.subTest(reason=reason), \
         patch_split(D,"_parent_liveness_evidence",return_value=(False,reason,None)), \
         patch_split(D,"process_namespace_identity",return_value="pid:[inner]"):
     with self.assertRaises(D.DispatchContractError) as caught:
      D.resolve_live_parent_attempt(jobs,parent_slug="owner",repo="/repo",worktree="/wt",
       expected_attempt_id="att-parent-diagnostic")
     self.assertEqual(caught.exception.reason,"parent-attempt-not-live")
     detail=json.loads(caught.exception.detail)
     self.assertEqual(detail,{"attempt_id":"att-parent-diagnostic","liveness_reason":reason,
      "pid":"437","pid_start":"20","recorded_observer_ns":"pid:[outer]",
      "observer_ns":"pid:[inner]"})

 def test_supervisor_lease_file_is_preserved_for_recovery_exception(self):
  with tempfile.TemporaryDirectory() as td:
   base=Path(td);jobs=base/"jobs.log";attempt="att-parent-recovery"
   lease=D.supervisor_lease_path(jobs,attempt);nonce="d"*64
   extra=(",harness=codex,runtime_sandbox=workspace-write,"
          "completion_delivery=app-server-supervised,"
          f"supervisor_lease={D.SUPERVISOR_LEASE_KIND},"
          f"supervisor_lease_file={lease},supervisor_lease_nonce={nonce}")
   jobs.write_text(self.owner_row(attempt,437,"20",extra=extra)+"\n")
   manager=D.hold_supervisor_lease(jobs,attempt,lease)
   manager.__enter__()
   error=RuntimeError("recovery")
   manager.__exit__(RuntimeError,error,error.__traceback__)
   self.assertTrue(lease.is_file())
   self.assertFalse(D.supervisor_lease_is_held(jobs,D.parse_registry_metadata(
    jobs.read_text().split("\t",5)[5])))
   self.assertTrue(D.remove_supervisor_lease(lease))

 def test_claude_and_codex_share_parked_supervisor_liveness(self):
  for harness,delivery in (
   ("claude","session-resume-supervised"),
   ("codex","app-server-supervised"),
  ):
   with self.subTest(harness=harness), tempfile.TemporaryDirectory() as td:
    base=Path(td);jobs=base/"jobs.log";attempt=f"att-{harness}-parked"
    lease=D.supervisor_lease_path(jobs,attempt);lease.parent.mkdir(parents=True)
    nonce=("a" if harness=="claude" else "b")*64
    extra=(f",harness={harness},runtime_sandbox=workspace-write,"
           f"completion_delivery={delivery},"
           f"supervisor_lease={D.SUPERVISOR_LEASE_KIND},"
           f"supervisor_lease_file={lease},supervisor_lease_nonce={nonce}")
    row=self.owner_row(attempt,99999991,"1",extra=extra)
    jobs.write_text(row+"\n")
    holder=lease.open("a+")
    holder.write(f"kind={D.SUPERVISOR_LEASE_KIND}\nattempt_id={attempt}\nnonce={nonce}\n")
    holder.flush();fcntl.flock(holder.fileno(),fcntl.LOCK_EX|fcntl.LOCK_NB)
    try:
     metadata=D.parse_registry_metadata(row.split("\t",5)[5])
     observed=D.observed_supervised_owner_liveness(
      jobs,"open",metadata,supervisor_phase="parked")
     self.assertEqual(observed.state,"parked-supervised")
     self.assertEqual(observed.reason,"supervisor-parked")
    finally:
     fcntl.flock(holder.fileno(),fcntl.LOCK_UN);holder.close()
    stale=D.observed_supervised_owner_liveness(
     jobs,"open",metadata,supervisor_phase="parked")
    self.assertNotEqual(stale.state,"parked-supervised")

 def test_parent_repo_identity_canonicalizes_primary_and_linked_but_keeps_worktree_exact(self):
  with tempfile.TemporaryDirectory() as td:
   base=Path(td);primary=base/"primary";linked=base/"linked"
   subprocess.run(["git","init","-q",str(primary)],check=True)
   subprocess.run(["git","-C",str(primary),"config","user.name","test"],check=True)
   subprocess.run(["git","-C",str(primary),"config","user.email","test@example.com"],check=True)
   (primary/"seed").write_text("seed\n")
   subprocess.run(["git","-C",str(primary),"add","seed"],check=True)
   subprocess.run(["git","-C",str(primary),"commit","-qm","seed"],check=True)
   subprocess.run(["git","-C",str(primary),"worktree","add","-q","-b","linked",str(linked)],check=True)
   proc=subprocess.Popen(["sleep","60"],start_new_session=True)
   try:
    start=D.process_start_ticks(proc.pid);jobs=base/"jobs.log"
    row=self.owner_row("att-parent-canonical",proc.pid,start)
    row=row.replace("\t/repo\t/wt\t",f"\t{primary}\t{linked}\t")
    jobs.write_text(row+"\n")
    binding=D.resolve_live_parent_attempt(
     jobs,parent_slug="owner",repo=str(linked),worktree=str(linked),
     expected_attempt_id="att-parent-canonical")
    self.assertEqual(binding.repository_identity,
                     D.canonical_repository_identity(primary))
    self.assertEqual(binding.repository_path, str(primary))
    # Git can time out on NAS after admission and return a physical-path
    # fallback. That is not parent extinction and must never enter the
    # foreground guard's TERM path. No repeated Git call is needed here.
    with patch_split(D, "canonical_repository_identity", return_value=str(primary)) as git:
     self.assertTrue(D.parent_attempt_binding_is_live(jobs, binding))
     git.assert_not_called()
     jobs.write_text(row.replace(f"\t{primary}\t", "\t/foreign\t") + "\n")
     self.assertFalse(D.parent_attempt_binding_is_live(jobs, binding))
     git.assert_not_called()
    jobs.write_text(row + "\n")
    with self.assertRaises(D.DispatchContractError) as wrong_worktree:
     D.resolve_live_parent_attempt(
      jobs,parent_slug="owner",repo=str(linked),worktree=str(primary),
      expected_attempt_id="att-parent-canonical")
    self.assertEqual(wrong_worktree.exception.reason,"parent-attempt-not-found")
    foreign=base/"foreign";subprocess.run(["git","init","-q",str(foreign)],check=True)
    with self.assertRaises(D.DispatchContractError) as wrong_repo:
     D.resolve_live_parent_attempt(
      jobs,parent_slug="owner",repo=str(foreign),worktree=str(linked),
      expected_attempt_id="att-parent-canonical")
    self.assertEqual(wrong_repo.exception.reason,"parent-attempt-not-found")
   finally:
    if proc.poll() is None:proc.kill()
    proc.wait()

 def test_parent_lookup_worktree_remaps_only_for_slice_with_exact_attempt_id(self):
  with tempfile.TemporaryDirectory() as td:
   base=Path(td);primary=base/"primary";linked=base/"linked";foreign=base/"foreign"
   for repo in (primary,foreign):
    subprocess.run(["git","init","-q",str(repo)],check=True)
   subprocess.run(["git","-C",str(primary),"-c","user.name=t","-c","user.email=t@t","commit","--allow-empty","-qm","seed"],check=True)
   subprocess.run(["git","-C",str(primary),"worktree","add","-q","-b","linked",str(linked)],check=True)
   route_file=base/"route.json";route_file.write_text(json.dumps({"cwd":str(primary)}))
   lookup=lambda worktree,**kw:D.parent_lookup_worktree(worktree,str(route_file),**kw)
   self.assertEqual(lookup(str(linked),subsession=True,parent_attempt_id="att-owner"),str(primary))
   self.assertEqual(lookup(str(linked),subsession=True,parent_attempt_id=None),str(linked))
   self.assertEqual(lookup(str(linked),subsession=True,parent_attempt_id=""),str(linked))
   self.assertEqual(lookup(str(linked),subsession=False,parent_attempt_id="att-owner"),str(linked))
   self.assertEqual(lookup(str(foreign),subsession=True,parent_attempt_id="att-owner"),str(foreign))
   self.assertEqual(lookup(str(primary),subsession=True,parent_attempt_id="att-owner"),str(primary))
   self.assertEqual(D.parent_lookup_worktree(str(linked),str(base/"missing.json"),subsession=True,parent_attempt_id="att-owner"),str(linked))
   self.assertEqual(D.parent_lookup_worktree(str(linked),None,subsession=True,parent_attempt_id="att-owner"),str(linked))

 def test_observed_liveness_and_terminal_reconcile_are_exact_and_idempotent(self):
  with tempfile.TemporaryDirectory() as td:
   jobs=Path(td)/"jobs.log"
   meta=("attempt_schema_version=2,dispatch_depth=1,transport=headless,"
         "execution_surface=registered-headless,registered_worker=1,"
         "fallback_hop=same-harness-headless,worker_type=owner,"
         "attempt_id=att-reconcile,launch_outcome=reaped-before-publish")
   jobs.write_text("2026-07-24T00:00:00Z\topen\t/r\t/w\towner\t"+meta+"\n")
   parsed=D.parse_registry_metadata(meta)
   without=D.observed_attempt_liveness("open",parsed)
   with_envelope=D.observed_attempt_liveness(
    "open",parsed,terminal_envelope=True)
   self.assertEqual((without.state,without.reason),
                    ("reconcile-needed","process-exited"))
   self.assertEqual((with_envelope.state,with_envelope.reason),
                    ("reconcile-needed","terminal-observed"))
   self.assertEqual(
    D.reconcile_attempt_terminal(
     jobs,"att-reconcile","dead-capacity",
     evidence={"failure_class":"capacity","terminal_event":"claude-result"}),
    "closed")
   self.assertEqual(
    D.reconcile_attempt_terminal(jobs,"att-reconcile","dead-runtime-exit"),
    "already-terminal")
   text=jobs.read_text()
   self.assertIn("\tdone\t/r\t/w\towner\t",text)
   self.assertIn("note=dead-capacity",text)
   self.assertIn("failure_class=capacity",text)

 def test_launch_identity_records_outer_pid_start_and_group(self):
  proc=subprocess.Popen(["sleep","60"],start_new_session=True)
  try:
   identity=D.process_launch_identity(proc.pid)
   self.assertEqual(identity["pid"],str(proc.pid))
   self.assertEqual(identity["pid_start"],D.process_start_ticks(proc.pid))
   nspid=D.process_namespace_pids(proc.pid)
   if len(nspid) > 1 and D.process_namespace_identity(1):
    self.assertEqual(identity.get("pid_host"),str(nspid[0]))
    self.assertEqual(identity.get("pid_host_start"),identity["pid_start"])
    self.assertEqual(identity.get("pid_host_ns"),D.process_namespace_identity(1))
    self.assertEqual(identity.get("pid_host_proof"),D.PID_HOST_NAMESPACE_PROOF)
   else:
    self.assertNotIn("pid_host",identity)
   self.assertEqual(identity.get("pgid"),str(proc.pid))
  finally:
   proc.kill();proc.wait()

 def test_conflicting_supervisor_cannot_rewrite_the_committed_foreground_verdict(self):
  with tempfile.TemporaryDirectory() as td:
   jobs=Path(td)/"jobs.log"
   meta=("attempt_schema_version=2,dispatch_depth=2,transport=headless,"
         "execution_surface=registered-headless,registered_worker=1,"
         "fallback_hop=same-harness-headless,attempt_id=att-race,"
         "note=dead-worker-fail,failure_class=fail,"
         "detected_by=foreground-terminal-handoff,"
         "classifier_source=foreground-tail-v1")
   jobs.write_text("2026-08-06T00:00:00Z\tdone\t/r\t/w\tstage\t"+meta+"\n")
   result=D.reconcile_attempt_terminal(
    jobs,"att-race","completed-supervisor",
    evidence={
     "failure_class":"pass",
     "classifier_source":"supervisor-terminal-v1",
     "detected_by":"completion-supervisor",
     "terminal_event":"turn.completed",
     "reconcile_reason":"exact-final-handoff",
    })
   self.assertEqual(result,"terminal-conflict")
   text=jobs.read_text()
   self.assertEqual(D.parse_registry_metadata(text.split("\t")[5])["note"], "dead-worker-fail")
   self.assertIn("prior_failure_class=fail",text)
   self.assertIn("terminal_conflict=1",text)

 def test_conflict_preserves_pass_and_requests_inspection(self):
  with tempfile.TemporaryDirectory() as td:
   jobs=Path(td)/"jobs.log"
   meta=("attempt_schema_version=2,dispatch_depth=1,transport=headless,"
         "execution_surface=registered-headless,registered_worker=1,"
         "fallback_hop=same-harness-headless,"
         "attempt_id=att-conflict,note=completed-supervisor,"
         "failure_class=pass,classifier_source=supervisor-terminal-v1")
   jobs.write_text("2026-08-06T00:00:00Z\tdone\t/r\t/w\towner\t"+meta+"\n")
   result=D.reconcile_attempt_terminal(
    jobs,"att-conflict","dead-worker-fail",
    evidence={"failure_class":"fail","classifier_source":"supervisor-terminal-v1"})
   self.assertEqual(result,"terminal-conflict")
   meta=D.parse_registry_metadata(jobs.read_text().strip().split("\t")[5])
   self.assertEqual((meta["note"],meta["failure_class"]),("completed-supervisor","pass"))
   self.assertEqual(D.decide_attempt("done",meta,process_state="quiescent").action,"inspect-conflict")

 def test_remounted_proc_nspid_is_bound_to_inner_namespace(self):
  inner_namespace="pid:[inner-remounted]"
  def namespace_identity(pid="self"):
   return None if pid == 1 else inner_namespace
  with patch_split(D,"process_namespace_identity",side_effect=namespace_identity), \
       patch_split(D,"process_start_ticks",return_value="42"), \
       patch_split(D,"process_namespace_pids",return_value=(7,)), \
       mock.patch.object(D.os,"getpgid",return_value=7):
   identity=D.process_launch_identity(7)
  self.assertNotIn("pid_host",identity)
  self.assertNotIn("pid_host_start",identity)
  self.assertNotIn("pid_host_ns",identity)
  self.assertNotIn("pid_host_proof",identity)
  with patch_split(D,"process_namespace_identity",return_value="pid:[outer]"), \
       patch_split(D,"_proc_observation") as observation:
   result=D.attempt_process_quiescence({**identity,"pid_scope":"namespace-local"})
  self.assertEqual((result.state,result.reason),
                   ("unverifiable","process-namespace-unverifiable"))
  observation.assert_not_called()

 def test_unverifiable_leader_with_exact_descendant_is_live(self):
  metadata={"attempt_id":"att-unverifiable-descendant",
            "pid_scope":"namespace-local"}
  probe=mock.Mock(state="populated",members=((901,"42","S"),),reason="")
  with patch_split(D,"_attempt_process_quiescence_impl",
                         return_value=D.ProcessQuiescence("unverifiable","process-namespace-unverifiable")), \
       patch_split(D,"attempt_tagged_descendants",return_value=probe):
   result=D.attempt_process_quiescence(metadata)
  self.assertEqual((result.state,result.reason,result.pid),
                   ("live","attempt-descendant-live",901))

 def test_exact_process_quiescence_is_live_then_ready_only_after_reap(self):
  proc=subprocess.Popen(
   [sys.executable,"-c","import time; time.sleep(30)"],
   start_new_session=True)
  try:
   metadata=D.process_launch_identity(proc.pid)
   live=D.attempt_process_quiescence(metadata)
   self.assertEqual(live.state,"live")
   self.assertEqual(live.pid,proc.pid)
   proc.terminate();proc.wait(timeout=5)
   with controlled_metadata_scope(metadata):
    gone=D.attempt_process_quiescence(metadata)
   self.assertEqual(gone.state,"quiescent")
   self.assertIn("pid-gone",gone.reason)
  finally:
   if proc.poll() is None:proc.kill()
   proc.wait()

 def test_process_quiescence_fail_closed_and_terminal_edge_matrix(self):
  self.assertEqual(
   D.attempt_process_quiescence({}).state,"unverifiable")
  self.assertEqual(
   D.attempt_process_quiescence({"launch_outcome":"never-launched"}).state,
   "quiescent")
  with patch_split(D,"process_namespace_identity",return_value="pid:[other]"):
   mismatch=D.attempt_process_quiescence({
    "pid":str(os.getpid()),"pid_start":D.process_start_ticks(os.getpid()),
    "pid_scope":"namespace-local","pid_observer_ns":"pid:[source]",
   })
  self.assertEqual((mismatch.state,mismatch.reason),
                   ("unverifiable","process-namespace-unverifiable"))
  host_metadata={
   "pid":"437","pid_start":"20","pid_scope":"namespace-local",
   "pid_observer_ns":"pid:[source]","pid_host":"1437","pid_host_start":"20",
   "pid_host_ns":"pid:[observer]",
  }
  with patch_split(D,"process_namespace_identity",return_value="pid:[observer]"), \
       patch_split(D,"_proc_observation",return_value=("present","20","S")):
   no_proof=D.attempt_process_quiescence(host_metadata)
   legacy_proof=D.attempt_process_quiescence({
    **host_metadata,"pid_host_proof":"nspid-outermost"})
   proven=D.attempt_process_quiescence({
    **host_metadata,"pid_host_proof":D.PID_HOST_NAMESPACE_PROOF})
  self.assertEqual(no_proof.state,"unverifiable")
  self.assertEqual(legacy_proof.state,"unverifiable")
  self.assertEqual((proven.state,proven.pid),("live",1437))
  with patch_split(D,"_proc_observation",return_value=("present","different","S")):
   reused=D.attempt_process_quiescence({
    "pid":str(os.getpid()),"pid_start":"original","pid_scope":"host-visible",
   })
  self.assertEqual((reused.state,reused.reason),("quiescent","local-pid-reused"))

 def test_legacy_unstarted_slice_close_is_quiescent_and_lookalikes_are_not(self):
  # The key set of a slice row closed before the close also wrote launch_outcome.
  legacy={
   "attempt_id":"att-slice","parent_attempt_id":"att-owner","session_chain_id":"ssc-aaaa",
   "subsession_mode":"parallel","launch_claimed":"0","registered_worker":"1",
   "execution_surface":"registered-headless",
  }
  for note in ("subsession-batch-start-failed","subsession-batch-registration-incomplete"):
   with self.subTest(legacy=note):
    result=D.attempt_process_quiescence({**legacy,"note":note},terminal_receipt=True)
    self.assertEqual((result.state,result.reason),("quiescent","never-launched"))
  base={**legacy,"note":"subsession-batch-start-failed"}
  lookalikes={
   "launch-cleanup-unverified":{"launch_outcome":"launch-cleanup-unverified"},
   "pid-and-start":{"pid":"4242","pid_start":"77"},
   "other-note":{"note":"completed"},
   "claimed":{"launch_claimed":"1"},
   "started":{"launch_started":"1"},
   "no-note":{"note":""},
   "no-chain":{"session_chain_id":""},
  }
  for name,change in lookalikes.items():
   with self.subTest(lookalike=name):
    metadata={**base,**change}
    if name=="no-note": metadata.pop("note")
    # The recorded pid is made up: a real process holding it would read as pid reuse.
    with patch_split(D,"_proc_observation",return_value=("missing","","")):
     self.assertNotEqual(
      D.attempt_process_quiescence(metadata,terminal_receipt=True).state,"quiescent")

 def test_foreground_reap_note_cannot_override_a_live_recorded_process(self):
  metadata={
   "pid":str(os.getpid()),
   "pid_start":D.process_start_ticks(os.getpid()),
   "launch_outcome":"governed-process-reaped",
  }
  result=D.attempt_process_quiescence(metadata)
  self.assertEqual(result.state,"live")

 def test_process_identity_and_group_observation_fail_closed_on_unknown(self):
  with patch_split(
      D,"_proc_observation",return_value=("inaccessible","", "")):
   self.assertFalse(D.process_identity_is_live(123,"42"))
  with patch_split(
      D,"_proc_observation",return_value=("missing","", "")):
   self.assertFalse(D.process_identity_is_live(123,"42"))
  with mock.patch.object(D.Path,"iterdir",side_effect=PermissionError(13,"denied")):
   observation=D.process_group_observation(77)
  self.assertEqual(observation.state,"unverifiable")
  self.assertIn("procfs-enumeration",observation.reason)

 def test_process_identity_disposition_distinguishes_dead_live_and_unresolved(self):
  # F-1: 'inaccessible' (permission/namespace/procfs denial) must be
  # 'unresolved', never 'dead' -- collapsing it into 'dead' is exactly the
  # defect the review found in the reconcile expiry caller.
  with patch_split(
      D,"_proc_observation",return_value=("missing","","")):
   self.assertEqual(D.process_identity_disposition(123,"42"),"dead")
  with patch_split(
      D,"_proc_observation",return_value=("inaccessible","","")):
   self.assertEqual(D.process_identity_disposition(123,"42"),"unresolved")
  with patch_split(
      D,"_proc_observation",return_value=("present","99","R")):
   # start tick mismatch: pid reused by a different process -- positively dead.
   self.assertEqual(D.process_identity_disposition(123,"42"),"dead")
  with patch_split(
      D,"_proc_observation",return_value=("present","42","Z")):
   self.assertEqual(D.process_identity_disposition(123,"42"),"dead")
  with patch_split(
      D,"_proc_observation",return_value=("present","42","R")):
   self.assertEqual(D.process_identity_disposition(123,"42"),"live")
  self.assertEqual(D.process_identity_disposition(123,""),"unresolved")

 def test_known_group_member_outranks_partial_procfs_scan_failure(self):
  entries=(Path("/proc/101"),Path("/proc/102"))
  stat="101 (worker) "+" ".join(["S","1","77"]+["0"]*16+["42"])
  original_read_text=D.Path.read_text
  def read_text(path,*args,**kwargs):
   if str(path)=="/proc/101/stat": return stat
   if str(path)=="/proc/102/stat": raise PermissionError(13,"denied")
   return original_read_text(path,*args,**kwargs)
  with mock.patch.object(D.Path,"iterdir",return_value=entries), \
       mock.patch.object(D.Path,"read_text",new=read_text):
   observation=D.process_group_observation(77)
  self.assertEqual(observation.state,"populated")
  self.assertEqual(observation.members,((101,"42","S"),))
  self.assertIn("procfs-member:102",observation.reason)

 def test_foreground_reap_receipt_is_namespace_portable_but_never_hides_live(self):
  receipt={
   "pid":"437","pid_start":"42","pgid":"437",
   "pid_scope":"namespace-local","pid_observer_ns":"pid:[source]",
   "pid_ns":"pid:[source]","launch_lifecycle":"foreground-scoped",
   "launch_outcome":"governed-process-reaped",
   "group_reap_proof":D.GROUP_REAP_PROOF,"group_reap_pgid":"437",
  }
  with patch_split(D,"process_namespace_identity",return_value="pid:[other]"):
   reaped=D.attempt_process_quiescence(receipt)
  self.assertEqual(
   (reaped.state,reaped.reason),
   ("quiescent","governed-process-group-reaped"))
  with patch_split(D,"process_namespace_identity",return_value="pid:[source]"), \
       patch_split(D,"_proc_observation",return_value=("present","42","S")):
   live=D.attempt_process_quiescence(receipt)
   terminal_live=D.attempt_process_quiescence(receipt,terminal_receipt=True)
  self.assertEqual((live.state,live.reason),("live","local-pid-live"))
  self.assertEqual((terminal_live.state,terminal_live.reason),
                   ("live","local-pid-live"))

 def test_terminal_namespace_local_quiescence_waits_for_complete_receipt(self):
  base={
   "pid":"437","pid_start":"42","pgid":"437",
   "pid_scope":"namespace-local","pid_observer_ns":D.process_namespace_identity(),
   "pid_ns":D.process_namespace_identity(),"attempt_id":"att-receipt-race",
   "registered_worker":"1",
  }
  with patch_split(D,"_proc_observation",return_value=("missing","", "")), \
       patch_split(D,"process_group_observation",
                         return_value=D.ProcessGroupObservation("empty")), \
       patch_split(D,"attempt_tagged_descendants",
                         return_value=D.ProcessGroupObservation("empty")):
   local=D.attempt_process_quiescence(base)
   pending=D.attempt_process_quiescence(base,terminal_receipt=True)
   partial=D.attempt_process_quiescence(
    dict(base,launch_outcome="governed-process-reaped"),terminal_receipt=True)
   complete=D.attempt_process_quiescence(dict(
    base,launch_lifecycle="foreground-scoped",
    launch_outcome="governed-process-reaped",group_reap_proof=D.GROUP_REAP_PROOF,
    group_reap_pgid="437"),terminal_receipt=True)
  self.assertEqual(local.state,"quiescent")
  self.assertEqual((pending.state,pending.reason),
                   ("unverifiable","post-exit-receipt-incomplete"))
  self.assertEqual((partial.state,partial.reason),
                   ("unverifiable","post-exit-receipt-incomplete"))
  self.assertEqual((complete.state,complete.reason),
                   ("quiescent","governed-process-group-reaped"))

 def test_terminal_receipt_gate_dominates_namespace_unavailability(self):
  metadata={
   "pid":"437","pid_start":"42","pgid":"437",
   "pid_scope":"namespace-local","pid_observer_ns":"pid:[source]",
   "pid_ns":"pid:[source]","attempt_id":"att-receipt-unavailable",
   "registered_worker":"1",
  }
  with patch_split(D,"_proc_observation",
                         return_value=("inaccessible","", "")):
   result=D.attempt_process_quiescence(metadata,terminal_receipt=True)
  self.assertEqual((result.state,result.reason),
                   ("unverifiable","post-exit-receipt-incomplete"))

 def test_host_visible_terminal_quiescence_does_not_require_portable_receipt(self):
  metadata={"pid":"437","pid_start":"42","pgid":"437",
            "pid_scope":"host-visible","attempt_id":"att-host-visible",
            "registered_worker":"1"}
  with patch_split(D,"_proc_observation",return_value=("missing","", "")), \
       patch_split(D,"process_group_observation",
                         return_value=D.ProcessGroupObservation("empty")), \
       patch_split(D,"attempt_tagged_descendants",
                         return_value=D.ProcessGroupObservation("empty")):
   result=D.attempt_process_quiescence(metadata,terminal_receipt=True)
  self.assertEqual((result.state,result.reason),("quiescent","local-pid-gone"))

 def test_missing_leader_requires_complete_owned_group_observation(self):
  metadata={"pid":"437","pid_start":"42","pgid":"437"}
  unknown=D.ProcessGroupObservation("unverifiable",reason="denied")
  with patch_split(D,"_proc_observation",return_value=("missing","", "")), \
       patch_split(D,"process_group_observation",return_value=unknown):
   result=D.attempt_process_quiescence(metadata)
  self.assertEqual(
   (result.state,result.reason),
   ("unverifiable","local-process-group-unverifiable"))
  with patch_split(D,"_proc_observation",return_value=("missing","", "")):
   no_group=D.attempt_process_quiescence({"pid":"437","pid_start":"42"})
  self.assertEqual(no_group.state,"unverifiable")
  with patch_split(D,"_proc_observation",return_value=("missing","", "")), \
       mock.patch.object(D.os,"killpg") as killpg:
   authority=D.signal_exact_process_group(437,"42",__import__("signal").SIGTERM)
  self.assertEqual(authority,"leader-gone")
  killpg.assert_not_called()

 def test_launch_identity_rejects_procfs_pid_namespace_mismatch(self):
  def namespace(pid="self"):
   return "pid:[inner]" if pid==437 else "pid:[observer]"
  with patch_split(D,"process_namespace_identity",side_effect=namespace), \
       patch_split(D,"process_start_ticks",return_value="42") as start, \
       patch_split(D,"process_namespace_pids",return_value=(1437,437)) as nspid, \
       mock.patch.object(D.os,"getpgid",return_value=437):
   identity=D.process_launch_identity(437)
  self.assertNotIn("pid_start",identity)
  self.assertNotIn("pid_host",identity)
  start.assert_not_called();nspid.assert_not_called()

 def test_conflicting_local_and_host_identity_proofs_have_no_authority(self):
  metadata={
   "pid":"437","pid_start":"42","pgid":"437",
   "pid_observer_ns":"pid:[observer]","pid_ns":"pid:[observer]",
   "pid_host":"1437","pid_host_start":"42","pgid_host":"1437",
   "pid_host_ns":"pid:[observer]","pid_host_proof":D.PID_HOST_NAMESPACE_PROOF,
  }
  with patch_split(D,"process_namespace_identity",return_value="pid:[observer]"), \
       patch_split(D,"_proc_observation") as observation:
   self.assertEqual(D.authoritative_process_identities(metadata),())
   result=D.attempt_process_quiescence(metadata)
  self.assertEqual(result.state,"unverifiable")
  observation.assert_not_called()

 def test_replica_expectation_rejects_register_and_binds_exact_start(self):
  with tempfile.TemporaryDirectory() as td:
   route_path=Path(td)/"route.json"
   fallback=[{"fallback_hop":"same-harness-headless","ordinal":1,
              "candidates":[{"child_harness":"codex","status":"supported"}]},
             {"fallback_hop":"cross-harness-headless","ordinal":2,
              "candidates":[{"child_harness":"claude","status":"supported"},
                            {"child_harness":"opencode","status":"supported"}]}]
   route={"route_id":"rt-replica","nodes":[
    {"id":"plan","dispatch_depth":2,"parallel_group":"plan","replica_group":"plan",
     "model_profile":"deep","perspective":"primary-plan","parallel_leg_index":0,"fallback_hops":fallback},
    {"id":"plan-alternative","dispatch_depth":2,"parallel_group":"plan","replica_group":"plan",
     "model_profile":"balanced-deep","perspective":"independent-plan","parallel_leg_index":1,"fallback_hops":fallback},
   ]}
   route_path.write_text(__import__("json").dumps(route))
   with self.assertRaises(D.DispatchContractError) as caught:
    D.replica_batch_expectation(route_path,"plan","register")
   self.assertEqual(caught.exception.reason,"parallel-group-batch-required")
   expected=D.replica_batch_expectation(
    route_path,"plan","start",attempt_id="att-replica-start",
    parent_attempt_id="att-parent",harness="codex",
    fallback_hop="same-harness-headless",fallback_ordinal=1)
   self.assertEqual(expected["batch_group"],"plan")
   self.assertEqual(expected["batch_attempt_id"],"att-replica-start")
   self.assertEqual(expected["batch_parent_attempt_id"],"att-parent")
   self.assertIn(
    {"harness":"opencode","fallback_hop":"cross-harness-headless",
     "fallback_ordinal":2},
    expected["_batch_allowed_members"]["plan-alternative"])

   manifest,manifest_digest,leg_digests=build_manifest(
    replica_group="plan",route_id="rt-replica",parent_attempt_id="att-parent",
    independence="cross-harness",members=[
     {"assignment_sha256":"sha256:"+"a"*64,"attempt_id":"att-replica-start",
     "route_node":"plan","harness":"codex",
      "fallback_hop":"same-harness-headless","fallback_ordinal":1,
      "model_profile":"deep","perspective":"primary-plan","parallel_leg_index":0,
      "leg_class":"peer"},
     {"assignment_sha256":"sha256:"+"a"*64,"attempt_id":"att-replica-peer",
      "route_node":"plan-alternative","harness":"opencode",
      "fallback_hop":"cross-harness-headless","fallback_ordinal":2,
      "model_profile":"balanced-deep","perspective":"independent-plan","parallel_leg_index":1,
      "leg_class":"peer"},
    ],required_independence_axes=["cross-harness","model-profile","perspective"],
    realized_independence_axes=["cross-harness","model-profile","perspective"])
   expected=D.replica_batch_expectation(
    route_path,"plan","start",attempt_id="att-replica-start",
    parent_attempt_id="att-parent",harness="codex",
    fallback_hop="same-harness-headless",fallback_ordinal=1,
    assignment_sha256="sha256:"+"a"*64)
   payload={**{key:value for key,value in expected.items() if not key.startswith("_")},
            "batch_admission_count":2,"batch_independence":"cross-harness",
            "batch_manifest":manifest,"batch_manifest_sha256":manifest_digest,
            "batch_leg_sha256":leg_digests["att-replica-start"]}
   D._validate_replica_reservation(payload,expected)
   tampered={**payload,"batch_assignment_sha256":"sha256:"+"b"*64}
   with self.assertRaises(D.DispatchContractError):
    D._validate_replica_reservation(tampered,expected)

   proof={
    "agent_home":"/agent-home","attempt_id":"att-replica-peer",
    "jobs":"/agent-home/.dispatch/jobs.log",
    "manifest_sha256":manifest_digest,"reason":"host-pid-live",
    "route":"/route.json","state":"active",
   }
   proof_set=[proof]
   proof_digest="sha256:"+__import__("hashlib").sha256(
    __import__("json").dumps(
     proof_set,separators=(",",":"),sort_keys=True).encode()).hexdigest()
   partial={
    **payload,"batch_admission_count":1,
    "batch_peer_count":1,"batch_peer_set":proof_set,
    "batch_peer_set_sha256":proof_digest,
   }
   D._validate_replica_reservation(partial,expected)
   for mutation in (
    lambda value:value.pop("batch_peer_set"),
    lambda value:value["batch_peer_set"][0].update(attempt_id="att-wrong-peer"),
    lambda value:value["batch_peer_set"][0].update(reason="tampered"),
   ):
    broken=__import__("copy").deepcopy(partial)
    mutation(broken)
    with self.assertRaises(D.DispatchContractError):
     D._validate_replica_reservation(broken,expected)

 def test_replica_token_cannot_authorize_non_replica_start(self):
  with self.assertRaises(D.DispatchContractError) as caught:
   D._validate_replica_reservation({"reservation_kind":"parallel-batch"},None)
  self.assertEqual(caught.exception.reason,"parallel-group-reservation-mismatch")

 def test_replica_reservation_mismatch_is_rejected_before_claim(self):
  expected={
   "reservation_kind":"parallel-batch","batch_declared_size":2,
   "batch_group":"plan","batch_route_id":"rt-replica",
   "batch_parent_attempt_id":"att-parent","batch_attempt_id":"att-leg",
   "batch_route_node":"plan","batch_harness":"codex",
   "batch_fallback_hop":"same-harness-headless","batch_fallback_ordinal":1,
  }
  payload={
   **expected,"state":"unclaimed",
   "batch_route_node":"plan-replica",
   "batch_manifest_sha256":"sha256:"+"a"*64,
   "batch_leg_sha256":"sha256:"+"b"*64,
  }
  with patch_split(D,"_governor_json",return_value=payload):
   with self.assertRaises(D.DispatchContractError) as caught:
    D.reserve_governor_token(
     Path("/governor"),Path("/root"),"dispatch",
     provided_token="a"*32,expected_reservation=expected)
  self.assertEqual(caught.exception.reason,"parallel-group-reservation-mismatch")

 def test_process_group_descendant_keeps_attempt_live_after_leader_exit(self):
  proc=subprocess.Popen(
   [sys.executable,"-c",
    "import subprocess,time; subprocess.Popen(['sleep','0.6']); time.sleep(0.1)"],
   start_new_session=True)
  identity=D.process_launch_identity(proc.pid)
  proc.wait(timeout=5)
  draining=D.attempt_process_quiescence(identity)
  self.assertEqual((draining.state,draining.reason),
                   ("live","local-process-group-live"))
  __import__("time").sleep(0.7)
  with controlled_metadata_scope(identity):
   self.assertEqual(D.attempt_process_quiescence(identity).state,"quiescent")

 def test_mutation_api_rejects_immutable_identity_and_conflicting_outcome(self):
  with tempfile.TemporaryDirectory() as td:
   jobs=Path(td)/"jobs.log"
   jobs.write_text(
    "2026-07-24T00:00:00Z\topen\t/repo\t/wt\tworker\t"+CURRENT+
    ",attempt_id=att-mutation-test,launch_claimed=1\n",encoding="utf-8")
   with self.assertRaises(D.DispatchContractError) as caught:
    D.annotate_attempt_row(jobs,"att-mutation-test",{"attempt_id":"att-forged"})
   self.assertEqual(caught.exception.reason,"attempt-immutable-metadata-mutation")
   self.assertTrue(D.annotate_attempt_row(
    jobs,"att-mutation-test",{"launch_outcome":"never-launched"}))
   with self.assertRaises(D.DispatchContractError) as caught:
    D.annotate_attempt_row(
     jobs,"att-mutation-test",{"launch_outcome":"governed-process-reaped"})
   self.assertEqual(caught.exception.reason,"attempt-launch-outcome-conflict")

 def test_semantic_completion_readiness_blocks_live_process_and_conflicting_retry(self):
  with tempfile.TemporaryDirectory() as td:
   jobs=Path(td)/"jobs.log"
   proc=subprocess.Popen(
    [sys.executable,"-c","import time; time.sleep(30)"],
    start_new_session=True)
   try:
    identity=D.process_launch_identity(proc.pid)
    metadata=(
     f"{CURRENT},route_id=rt-ready,route_node=plan,attempt_id=att-ready-main,"
     "note=completed-marker,"+
     ",".join(f"{key}={value}" for key,value in identity.items())
    )
    jobs.write_text(
     f"2026-07-24T00:00:00Z\tdone\t/repo\t/wt\tplan\t{metadata}\n",
     encoding="utf-8")
    route={"route_id":"rt-ready"}; node={"id":"plan","kind":"pipeline-stage"}
    marker={"attempt_id":"att-ready-main","registered_worker":True}
    draining=D.completion_attempt_readiness(route,node,marker,jobs)
    self.assertEqual(draining.state,"draining")
    proc.terminate();proc.wait(timeout=5)
    ready=D.completion_attempt_readiness(route,node,marker,jobs)
    self.assertEqual(ready.state,"ready")
    with jobs.open("a",encoding="utf-8") as handle:
     handle.write(
      f"2026-07-24T00:00:01Z\topen\t/repo\t/wt\tplan-retry\t{CURRENT},"
      "route_id=rt-ready,route_node=plan,attempt_id=att-ready-retry\n")
    conflict=D.completion_attempt_readiness(route,node,marker,jobs)
    self.assertEqual((conflict.state,conflict.reason),
                     ("draining","conflicting-active-retry"))
   finally:
    if proc.poll() is None:proc.kill()
    proc.wait()

 def test_completion_readiness_ignores_withdrawn_but_drains_for_active_siblings(self):
  route={"route_id":"rt-ready-fence"};node={"id":"plan","kind":"pipeline-stage"}
  marker={"attempt_id":"att-ready-main","registered_worker":True}
  exact=attempt_row({"route_id":route["route_id"],"route_node":node["id"],
                     "attempt_id":marker["attempt_id"],"note":"completed-marker",
                     "failure_class":"pass"},status="done")
  residue={"route_id":route["route_id"],"route_node":node["id"],
           "attempt_id":"att-ready-residue","launch_claimed":"0"}
  withdrawn={**residue,"failure_class":"cancelled","launch_outcome":"never-launched"}
  cases=(
   (withdrawn,"done","ready"),
   ({**residue},"open","draining"),
   ({**residue},"running","draining"),
   ({**residue,"launch_claimed":"1"},"open","draining"),
   ({**residue,"pid":"123"},"open","draining"),
   ({**residue,"launch_started":"1"},"open","draining"),
   ({key:value for key,value in residue.items() if key!="launch_claimed"},"open","draining"),
  )
  with patch_split(D,"attempt_process_quiescence",
                         return_value=D.ProcessQuiescence("quiescent","fixture")):
   for sibling,status,expected in cases:
    with self.subTest(sibling=sibling):
     result=D.completion_attempt_readiness(
      route,node,marker,Path("unused"),
      registry_lines=[exact,attempt_row(sibling,status=status)])
     self.assertEqual(result.state,expected)

 def test_withdrawn_before_launch_predicate_requires_terminal_cancellation(self):
  base={"route_id":"rt-withdrawn","route_node":"plan","attempt_id":"att-withdrawn",
        "launch_claimed":"0","launch_outcome":"never-launched","failure_class":"cancelled"}
  for status in ("done","cancelled","killed"):
   self.assertTrue(D.attempt_row_withdrawn_before_launch(
    attempt_row(base,status=status).split("\t")))
  negatives=(
   (attempt_row(base,status="open").split("\t")),
   (attempt_row(base,status="running").split("\t")),
   (attempt_row({k:v for k,v in base.items() if k!="launch_claimed"},status="done").split("\t")),
   (attempt_row({**base,"launch_claimed":"1"},status="done").split("\t")),
   (attempt_row({**base,"pid":"123"},status="done").split("\t")),
   (attempt_row({**base,"launch_started":"1"},status="done").split("\t")),
   (attempt_row({**base,"launch_outcome":"started"},status="done").split("\t")),
   (attempt_row({k:v for k,v in base.items() if k!="failure_class"},status="done").split("\t")),
   (attempt_row({**base,"failure_class":"contract"},status="done").split("\t")),
   (attempt_row({**base,"failure_class":"capacity"},status="done").split("\t")),
   (attempt_row(base,status="done").split("\t")[:5]),
  )
  for fields in negatives:
   with self.subTest(fields=fields):
    self.assertFalse(D.attempt_row_withdrawn_before_launch(fields))

 def test_terminal_never_started_is_shared_and_rejects_conflicting_evidence(self):
  base={"route_id":"rt-no-start","route_node":"plan-check","attempt_id":"att-no-start",
        "launch_claimed":"0","launch_outcome":"never-launched"}
  for status in ("done","cancelled","killed"):
   fields=attempt_row(base,status=status).split("\t")
   self.assertTrue(D.attempt_row_terminal_never_started(fields))
   self.assertTrue(D.terminal_attempt_never_started(status,D.parse_registry_metadata(fields[5])))
  negatives=(
   ("open",base), ("running",base), ("done",{k:v for k,v in base.items() if k!="launch_claimed"}),
   ("done",{**base,"launch_claimed":"1"}), ("done",{**base,"pid":"123"}),
   ("done",{**base,"launch_started":"1"}), ("done",{**base,"launch_outcome":"started"}),
   ("done",{**base,"note":"completed-marker"}),
  )
  for status,metadata in negatives:
   with self.subTest(status=status,metadata=metadata):
    self.assertFalse(D.attempt_row_terminal_never_started(attempt_row(metadata,status=status).split("\t")))

 def test_no_start_rejects_every_persisted_child_identity_but_ignores_parent_lineage(self):
  base={"route_id":"rt-no-start","route_node":"plan-check","attempt_id":"att-no-start",
        "launch_claimed":"0","launch_outcome":"never-launched"}
  identities={"pid":"41","pid_start":"900","pid_scope":"namespace-local",
              "pid_host":"1041","pid_host_start":"900","pid_ns":"pid:[12]",
              "pid_observer_ns":"pid:[12]","pgid":"41","pgid_host":"1041"}
  for key,value in identities.items():
   metadata={**base,key:value}
   with self.subTest(identity=key):
    self.assertFalse(D.attempt_row_never_started(
     attempt_row(metadata,status="open").split("\t")))
    fields=attempt_row(metadata,status="done").split("\t")
    self.assertFalse(D.attempt_row_terminal_never_started(fields))
    self.assertFalse(D.terminal_attempt_never_started(
     "done",D.parse_registry_metadata(fields[5])))

  lineage={**base,"parent_attempt_id":"att-parent","parent_pid":"41",
           "parent_pid_start":"900","dispatch_depth":"2",
           "worker_type":"stage","registered_worker":"1"}
  fields=attempt_row(lineage,status="done").split("\t")
  self.assertTrue(D.attempt_row_terminal_never_started(fields))
  self.assertTrue(D.terminal_attempt_never_started(
   "done",D.parse_registry_metadata(fields[5])))

 def test_terminal_no_start_keeps_pending_and_reviewed_conflicting_results(self):
  import base64
  base={"launch_claimed":"0","launch_outcome":"never-launched",
        "note":"dead-capacity","failure_class":"capacity"}
  history={"late-result":{"note":"completed-marker","failure_class":"pass"}}
  for reviewed in (False,True):
   if reviewed: history["late-result"]["review_sha256"]="f"*64
   encoded=base64.b64encode(json.dumps(history).encode()).decode()
   metadata={**base,"terminal_conflict":"1","terminal_conflicts_b64":encoded}
   self.assertEqual(D.terminal_conflict_pending(metadata),not reviewed)
   self.assertFalse(D.terminal_attempt_never_started("done",metadata))
   self.assertFalse(D.attempt_row_terminal_never_started(
    attempt_row(metadata,status="done").split("\t")))
  for extra in ({"terminal_conflict":"1"},{"terminal_conflicts_b64":encoded},
                {"terminal_conflicts_b64":"unreadable-history"},
                {"conflicting_terminal_note":"completed-review-blocking"},
                {"conflicting_failure_class":"fail"}):
   with self.subTest(extra=extra):
    self.assertFalse(D.terminal_attempt_never_started("done",{**base,**extra}))
  self.assertTrue(D.terminal_attempt_never_started("done",base))

 def _respawn_owner_row(self, jobs, attempt, pid="99999999", start="100"):
  lease=D.supervisor_lease_path(jobs,attempt)
  extra=(",harness=codex,runtime_sandbox=workspace-write,"
         "completion_delivery=app-server-supervised,"
         f"supervisor_lease={D.SUPERVISOR_LEASE_KIND},"
         f"supervisor_lease_file={lease},supervisor_lease_nonce={'a'*64},"
         "launch_claimed=1,launch_started=1,launch_lifecycle=detached,"
         f"pid_scope=namespace-local,pid_ns={D.process_namespace_identity(os.getpid())},"
         f"pid_observer_ns={D.process_namespace_identity(os.getpid())}")
  return self.owner_row(attempt,pid,start,extra=extra)

 def test_attempt_identity_lineage_contains_only_exact_pid_start_pairs(self):
  self.assertEqual(D.attempt_identity_lineage({
   "pid":"333","pid_start":"30",
   "owner_identity_lineage":"111:10+222:20+bad+333:x",
  }), {("111","10"),("222","20"),("333","30")})

 def test_respawn_claim_rechecks_dead_identity_and_publishes_lineage_once(self):
  with tempfile.TemporaryDirectory() as td:
   jobs=Path(td)/"jobs.log";attempt="att-owner-respawn"
   jobs.write_text(self._respawn_owner_row(jobs,attempt)+"\n")
   children=[]
   def spawn(gate_fd):
    child=subprocess.Popen(
     [sys.executable,str(Path(__file__).with_name("launch-fence.py")),
      "--parent-pid",str(os.getpid()),"--gate-fd",str(gate_fd),"--",
      "sleep","60"],pass_fds=(gate_fd,),start_new_session=True)
    children.append(child)
    return child
   try:
    with mock.patch("route_parent_close.row_requested",return_value=False), \
         mock.patch("route_authority.owns",return_value=True), \
         patch_split(D,"attempt_governed_process_quiescence",
                           return_value=D.ProcessQuiescence("quiescent","gone")), \
         patch_split(D,"supervisor_lease_is_held",return_value=False):
     proc,identity=D.spawn_claimed_attempt(
      jobs,attempt,parent_binding=None,spawn=spawn,respawn_of=("99999999","100"),
      pre_release=lambda _identity:{"summary_owner":"dispatch-v1"})
     rows=jobs.read_text().splitlines()
     self.assertEqual(len(rows),1)
     meta=D.parse_registry_metadata(rows[0].split("\t",5)[5])
     self.assertEqual((meta["pid"],meta["pid_start"]),
                      (str(proc.pid),identity["pid_start"]))
     self.assertEqual(meta["owner_identity_lineage"],"99999999:100")
     # The first leader's row named no user namespace, so its descendants may live in another one.
     self.assertEqual(meta["launch_user_ns"],"")
     self.assertEqual(meta["launch_claimed"],"1")
     self.assertEqual(meta["summary_owner"],"dispatch-v1")
     self.assertEqual(D.attempt_identity_lineage(meta),
                      {("99999999","100"),(str(proc.pid),identity["pid_start"])})
    binding=D.resolve_live_parent_attempt(
     jobs,parent_slug="owner",repo="/repo",worktree="/wt",expected_attempt_id=attempt)
    child_attempt="att-owner-respawn-child"
    child_row=(f"2026-07-23T00:00:01Z\topen\t/repo\t/wt\tchild\t"
               f"{CURRENT},worker_type=stage,parent=owner,parent_attempt_id={attempt},"
               f"attempt_id={child_attempt}")
    self.assertTrue(D.claim_attempt_row(jobs,child_attempt,child_row,launch=False))
    child=None
    try:
     child,_=D.spawn_claimed_attempt(
      jobs,child_attempt,parent_binding=binding,spawn=self._fence_spawn)
     child_meta=D.parse_registry_metadata(jobs.read_text().splitlines()[1].split("\t",5)[5])
     self.assertEqual(child_meta["parent_attempt_id"],attempt)
    finally:
     if child is not None and child.poll() is None: child.kill()
     if child is not None: child.wait()
   finally:
    for child in children:
     if child.poll() is None: child.kill()
     child.wait()

 def test_respawn_claim_refuses_live_lease_or_changed_identity_before_spawn(self):
  with tempfile.TemporaryDirectory() as td:
   jobs=Path(td)/"jobs.log";attempt="att-owner-respawn-refuse"
   jobs.write_text(self._respawn_owner_row(jobs,attempt)+"\n")
   spawned=[]
   spawn=lambda _fd:spawned.append(True)
   with mock.patch("route_parent_close.row_requested",return_value=False), \
        mock.patch("route_authority.owns",return_value=True):
    with patch_split(D,"attempt_governed_process_quiescence",
                           return_value=D.ProcessQuiescence("live","still-running")), \
         patch_split(D,"supervisor_lease_is_held",return_value=False):
     with self.assertRaises(D.DispatchContractError) as caught:
      D.spawn_claimed_attempt(jobs,attempt,parent_binding=None,spawn=spawn,
                              respawn_of=("99999999","100"))
     self.assertEqual(caught.exception.reason,"attempt-respawn-consumer-live")
    with patch_split(D,"attempt_governed_process_quiescence",
                           return_value=D.ProcessQuiescence("quiescent","gone")), \
         patch_split(D,"supervisor_lease_is_held",return_value=True):
     with self.assertRaises(D.DispatchContractError) as caught:
      D.spawn_claimed_attempt(jobs,attempt,parent_binding=None,spawn=spawn,
                              respawn_of=("99999999","100"))
     self.assertEqual(caught.exception.reason,"attempt-respawn-lease-held")
   with self.assertRaises(D.DispatchContractError) as caught:
    D.spawn_claimed_attempt(jobs,attempt,parent_binding=None,spawn=spawn,
                            respawn_of=("88888888","100"))
   self.assertEqual(caught.exception.reason,"attempt-respawn-identity-changed")
   self.assertEqual(spawned,[])

 def test_concurrent_respawn_claims_publish_one_new_identity(self):
  with tempfile.TemporaryDirectory() as td:
   jobs=Path(td)/"jobs.log";attempt="att-owner-respawn-race"
   here=os.readlink("/proc/self/ns/user")
   jobs.write_text(self._respawn_owner_row(jobs,attempt)+f",launch_user_ns={here}\n")
   children=[];results=[];errors=[]
   def spawn(gate_fd):
    child=subprocess.Popen(
     [sys.executable,str(Path(__file__).with_name("launch-fence.py")),
      "--parent-pid",str(os.getpid()),"--gate-fd",str(gate_fd),"--",
      "sleep","60"],pass_fds=(gate_fd,),start_new_session=True)
    children.append(child);return child
   def run():
    try:
     results.append(D.spawn_claimed_attempt(
      jobs,attempt,parent_binding=None,spawn=spawn,respawn_of=("99999999","100")))
    except D.DispatchContractError as exc:
     errors.append(exc.reason)
   try:
    with mock.patch("route_parent_close.row_requested",return_value=False), \
         mock.patch("route_authority.owns",return_value=True), \
         patch_split(D,"attempt_governed_process_quiescence",
                           return_value=D.ProcessQuiescence("quiescent","gone")), \
         patch_split(D,"supervisor_lease_is_held",return_value=False):
     threads=[threading.Thread(target=run) for _ in range(2)]
     for thread in threads:thread.start()
     for thread in threads:thread.join(timeout=10)
    self.assertTrue(all(not thread.is_alive() for thread in threads))
    self.assertEqual(len(results),1)
    self.assertEqual(len(children),1)
    self.assertEqual(len(errors),1)
    meta=D.parse_registry_metadata(jobs.read_text().splitlines()[0].split("\t",5)[5])
    self.assertEqual(meta["owner_identity_lineage"],"99999999:100")
    self.assertEqual(meta["launch_user_ns"],here)   # both leaders ran in this one
   finally:
    for child in children:
     if child.poll() is None:child.kill()
     child.wait()

 def test_claimed_spawn_rechecks_parent_and_publishes_identity_under_lock(self):
  with tempfile.TemporaryDirectory() as td:
   jobs=Path(td)/"jobs.log"
   parent=subprocess.Popen(["sleep","60"])
   child=None
   try:
    start=D.process_start_ticks(parent.pid)
    owner=self.owner_row("att-parent-atomic",parent.pid,start)
    child_row=("2026-07-23T00:00:01Z\topen\t/repo\t/wt\tchild\t"
               f"{CURRENT},worker_type=stage,parent=owner,"
               "parent_attempt_id=att-parent-atomic,attempt_id=att-child-atomic")
    jobs.write_text(owner+"\n")
    binding=D.resolve_live_parent_attempt(
     jobs,parent_slug="owner",repo="/repo",worktree="/wt",
     expected_attempt_id="att-parent-atomic")
    self.assertTrue(D.claim_attempt_row(jobs,"att-child-atomic",child_row,launch=False))
    child,identity=D.spawn_claimed_attempt(
     jobs,"att-child-atomic",parent_binding=binding,
     spawn=lambda gate_fd: subprocess.Popen(
      [sys.executable, str(Path(__file__).with_name("launch-fence.py")),
       "--parent-pid", str(os.getpid()), "--gate-fd", str(gate_fd), "--",
       "sleep", "60"],
      pass_fds=(gate_fd,), start_new_session=True),
     launch_metadata={"launch_lifecycle":"detached"})
    meta=D.parse_registry_metadata(jobs.read_text().splitlines()[1].split("\t")[5])
    self.assertEqual(meta["pid"],str(child.pid))
    self.assertEqual(meta["pid_start"],identity["pid_start"])
    self.assertEqual(meta["pgid"],str(child.pid))
    self.assertEqual(meta["launch_lifecycle"],"detached")
   finally:
    for proc in (child,parent):
     if proc is not None and proc.poll() is None:proc.kill()
     if proc is not None:proc.wait()

 def _fenced_spawn(self,td,suffix,**kwargs):
  """A live owner process, the jobs log and the binding for a claimed, not yet spawned child row."""
  jobs=Path(td)/"jobs.log"
  parent=subprocess.Popen(["sleep","60"])
  start=D.process_start_ticks(parent.pid)
  jobs.write_text(self.owner_row(f"att-parent-{suffix}",parent.pid,start)+"\n")
  binding=D.resolve_live_parent_attempt(
   jobs,parent_slug="owner",repo="/repo",worktree="/wt",
   expected_attempt_id=f"att-parent-{suffix}")
  child_row=("2026-07-23T00:00:01Z\topen\t/repo\t/wt\tchild\t"
             f"{CURRENT},worker_type=stage,parent=owner,"
             f"parent_attempt_id=att-parent-{suffix},attempt_id=att-child-{suffix}")
  self.assertTrue(D.claim_attempt_row(jobs,f"att-child-{suffix}",child_row,launch=False))
  return parent,jobs,binding

 def _fence_spawn(self,gate_fd):
  return subprocess.Popen(
   [sys.executable, str(Path(__file__).with_name("launch-fence.py")),
    "--parent-pid", str(os.getpid()), "--gate-fd", str(gate_fd), "--",
    "sleep", "60"],
   pass_fds=(gate_fd,), start_new_session=True)

 def test_claimed_spawn_records_the_launch_cgroup_while_the_child_is_fenced(self):
  with tempfile.TemporaryDirectory() as td:
   parent,jobs,binding=self._fenced_spawn(td,"cgroup-record")
   child=None
   try:
    with patch_split(D,"process_unified_cgroup",return_value="/x/session-1.scope"), \
         patch_split(D,"process_cgroup_namespace_identity",return_value="cgroup:[9]"):
     child,_identity=D.spawn_claimed_attempt(
      jobs,"att-child-cgroup-record",parent_binding=binding,spawn=self._fence_spawn,
      launch_metadata={"launch_lifecycle":"detached"})
    meta=D.parse_registry_metadata(jobs.read_text().splitlines()[1].split("\t")[5])
    self.assertEqual(D._recorded_launch_cgroup(meta),("/x/session-1.scope","cgroup:[9]"))
    self.assertEqual(meta["launch_cgroup_ns"],"cgroup:[9]")
    self.assertEqual(meta["launch_user_ns"],os.readlink("/proc/self/ns/user"))
   finally:
    for proc in (child,parent):
     if proc is not None and proc.poll() is None:proc.kill()
     if proc is not None:proc.wait()

 def test_claimed_spawn_refuses_a_supplied_launch_cgroup(self):
  with tempfile.TemporaryDirectory() as td:
   parent,jobs,binding=self._fenced_spawn(td,"cgroup-supplied")
   try:
    with self.assertRaises(D.DispatchContractError) as caught:
     D.spawn_claimed_attempt(
      jobs,"att-child-cgroup-supplied",parent_binding=binding,spawn=self._fence_spawn,
      launch_metadata={"launch_cgroup_b64":"L3g="})
    self.assertEqual(caught.exception.reason,"attempt-launch-identity-metadata-conflict")
   finally:
    parent.kill();parent.wait()

 def test_claimed_spawn_starts_zero_children_when_parent_dies_before_final_check(self):
  with tempfile.TemporaryDirectory() as td:
   jobs=Path(td)/"jobs.log"
   parent=subprocess.Popen(["sleep","60"])
   start=D.process_start_ticks(parent.pid)
   jobs.write_text(self.owner_row("att-parent-race",parent.pid,start)+"\n")
   binding=D.resolve_live_parent_attempt(
    jobs,parent_slug="owner",repo="/repo",worktree="/wt",
    expected_attempt_id="att-parent-race")
   child_row=("2026-07-23T00:00:01Z\topen\t/repo\t/wt\tchild\t"
              f"{CURRENT},worker_type=stage,parent=owner,"
              "parent_attempt_id=att-parent-race,attempt_id=att-child-race")
   self.assertTrue(D.claim_attempt_row(jobs,"att-child-race",child_row,launch=False))
   parent.kill();parent.wait()
   spawned=[]
   with self.assertRaises(D.DispatchContractError) as caught:
    D.spawn_claimed_attempt(
     jobs,"att-child-race",parent_binding=binding,
     spawn=lambda gate_fd: spawned.append(True))
   self.assertEqual(caught.exception.reason,"parent-attempt-not-live")
   self.assertEqual(spawned,[])

 def test_pre_release_observer_is_attached_before_gate_and_committed_atomically(self):
  with tempfile.TemporaryDirectory() as td:
   base=Path(td);jobs=base/"jobs.log";marker=base/"payload-started"
   attempt="att-summary-atomic"
   row=(f"2026-07-23T00:00:01Z\topen\t/repo\t/wt\tchild\t{CURRENT},"
        f"attempt_id={attempt}")
   self.assertTrue(D.claim_attempt_row(jobs,attempt,row,launch=False))
   observed=[]
   writer_progress=[]
   def spawn(gate_fd):
    return subprocess.Popen(
     [sys.executable,str(Path(__file__).with_name("launch-fence.py")),
      "--parent-pid",str(os.getpid()),"--gate-fd",str(gate_fd),"--",
      sys.executable,"-c",f"from pathlib import Path; import time; Path({str(marker)!r}).write_text('yes'); time.sleep(.2)"],
     pass_fds=(gate_fd,),start_new_session=True)
   def attach(identity):
    self.assertFalse(marker.exists())
    with Path(f"{jobs}.lock").open("a") as contender:
     fcntl.flock(contender.fileno(),fcntl.LOCK_EX|fcntl.LOCK_NB)
     writer_progress.append(True)
     fcntl.flock(contender.fileno(),fcntl.LOCK_UN)
    observed.append(dict(identity))
    return {"summary_owner":"dispatch-v1","summary_owner_pid":"777"}
   proc,identity=D.spawn_claimed_attempt(
    jobs,attempt,parent_binding=None,spawn=spawn,pre_release=attach)
   self.assertIsNone(proc.poll())
   with Path(f"{jobs}.lock").open("a") as contender:
    fcntl.flock(contender.fileno(),fcntl.LOCK_EX|fcntl.LOCK_NB)
    self.assertIsNone(proc.poll())
    fcntl.flock(contender.fileno(),fcntl.LOCK_UN)
   proc.wait(timeout=5)
   self.assertTrue(marker.exists())
   self.assertEqual(writer_progress,[True])
   self.assertEqual(observed[0]["pid"],str(proc.pid))
   meta=D.parse_registry_metadata(jobs.read_text().strip().split("\t",5)[5])
   self.assertEqual(meta["summary_owner"],"dispatch-v1")
   self.assertEqual(meta["summary_owner_pid"],"777")
   self.assertEqual(meta["launch_claimed"],"1")
   self.assertEqual(identity["summary_owner"],"dispatch-v1")

 def test_pre_release_wait_yields_registry_writer_for_all_harnesses(self):
  for harness in ("claude", "codex", "opencode"):
   with self.subTest(harness=harness), tempfile.TemporaryDirectory() as td:
    base=Path(td);jobs=base/"jobs.log";marker=base/"payload-started"
    attempt=f"att-summary-{harness}"
    row=(f"2026-07-23T00:00:01Z\topen\t/repo\t/wt\tchild\t{CURRENT},"
         f"harness={harness},attempt_id={attempt}")
    self.assertTrue(D.claim_attempt_row(jobs,attempt,row,launch=False))
    writer_progress=[]
    def spawn(gate_fd):
     return subprocess.Popen(
      [sys.executable,str(Path(__file__).with_name("launch-fence.py")),
       "--parent-pid",str(os.getpid()),"--gate-fd",str(gate_fd),"--",
       sys.executable,"-c",f"from pathlib import Path; import time; Path({str(marker)!r}).write_text('yes'); time.sleep(10)"],
      pass_fds=(gate_fd,),start_new_session=True)
    def attach(_identity):
     self.assertFalse(marker.exists())
     with Path(f"{jobs}.lock").open("a") as contender:
      fcntl.flock(contender.fileno(),fcntl.LOCK_EX|fcntl.LOCK_NB)
      writer_progress.append(True)
      fcntl.flock(contender.fileno(),fcntl.LOCK_UN)
     time.sleep(0.01)  # Stand in for the bounded summary-owner activation wait.
     return {"summary_owner":"dispatch-v1"}
    proc,_identity=D.spawn_claimed_attempt(
     jobs,attempt,parent_binding=None,spawn=spawn,pre_release=attach)
    try:
     until=time.monotonic()+1
     while not marker.exists() and proc.poll() is None and time.monotonic()<until:
      time.sleep(0.01)
     self.assertTrue(marker.exists())
     self.assertIsNone(proc.poll())
     with Path(f"{jobs}.lock").open("a") as contender:
      fcntl.flock(contender.fileno(),fcntl.LOCK_EX|fcntl.LOCK_NB)
      self.assertIsNone(proc.poll())
      fcntl.flock(contender.fileno(),fcntl.LOCK_UN)
    finally:
     if proc.poll() is None:
      proc.terminate()
     proc.wait(timeout=5)
    self.assertEqual(writer_progress,[True])

 def test_post_claim_runs_unlocked_then_rejects_terminal_row_race(self):
  with tempfile.TemporaryDirectory() as td:
   base=Path(td);jobs=base/"jobs.log";marker=base/"must-not-run";children=[]
   attempt="att-post-claim-status-race"
   row=(f"2026-07-23T00:00:01Z\topen\t/repo\t/wt\tchild\t{CURRENT},"
        f"attempt_id={attempt}")
   self.assertTrue(D.claim_attempt_row(jobs,attempt,row,launch=False))
   def spawn(gate_fd):
    proc=subprocess.Popen(
     [sys.executable,str(Path(__file__).with_name("launch-fence.py")),
      "--parent-pid",str(os.getpid()),"--gate-fd",str(gate_fd),"--",
      sys.executable,"-c",f"from pathlib import Path;Path({str(marker)!r}).write_text('bad')"],
     pass_fds=(gate_fd,),start_new_session=True)
    children.append(proc);return proc
   def mutate(_identity):
    with Path(f"{jobs}.lock").open("a") as contender:
     fcntl.flock(contender.fileno(),fcntl.LOCK_EX|fcntl.LOCK_NB)
     fields=jobs.read_text().strip().split("\t")
     fields[1]="done"
     jobs.write_text("\t".join(fields)+"\n")
    return {"review_lease_deadline":"2099-01-01T00:00:00Z"}
   with self.assertRaises(D.DispatchContractError) as caught:
    D.spawn_claimed_attempt(
     jobs,attempt,parent_binding=None,spawn=spawn,post_claim=mutate)
   self.assertEqual(caught.exception.reason,"attempt-post-claim-identity-changed")
   self.assertFalse(marker.exists())
   self.assertIsNotNone(children[0].poll())

 def test_post_claim_rechecks_parent_liveness_before_fence_release(self):
  with tempfile.TemporaryDirectory() as td:
   base=Path(td);jobs=base/"jobs.log";marker=base/"must-not-run"
   parent=subprocess.Popen(["sleep","60"]);children=[]
   try:
    start=D.process_start_ticks(parent.pid)
    jobs.write_text(self.owner_row("att-parent-post-claim",parent.pid,start)+"\n")
    binding=D.resolve_live_parent_attempt(
     jobs,parent_slug="owner",repo="/repo",worktree="/wt",
     expected_attempt_id="att-parent-post-claim")
    attempt="att-child-post-claim"
    row=(f"2026-07-23T00:00:01Z\topen\t/repo\t/wt\tchild\t{CURRENT},"
         "worker_type=stage,parent=owner,parent_attempt_id=att-parent-post-claim,"
         f"attempt_id={attempt}")
    self.assertTrue(D.claim_attempt_row(jobs,attempt,row,launch=False))
    def spawn(gate_fd):
     proc=subprocess.Popen(
      [sys.executable,str(Path(__file__).with_name("launch-fence.py")),
       "--parent-pid",str(os.getpid()),"--gate-fd",str(gate_fd),"--",
       sys.executable,"-c",f"from pathlib import Path;Path({str(marker)!r}).write_text('bad')"],
      pass_fds=(gate_fd,),start_new_session=True)
     children.append(proc);return proc
    def kill_parent(_identity):
     parent.kill();parent.wait()
     return {}
    with self.assertRaises(D.DispatchContractError) as caught:
     D.spawn_claimed_attempt(
      jobs,attempt,parent_binding=binding,spawn=spawn,post_claim=kill_parent)
    self.assertEqual(caught.exception.reason,"parent-attempt-not-live-after-post-claim")
    self.assertFalse(marker.exists())
    self.assertIsNotNone(children[0].poll())
   finally:
    if parent.poll() is None:parent.kill()
    parent.wait()
    for proc in children:
     if proc.poll() is None:proc.kill()
     proc.wait()

 def test_pre_release_failure_aborts_fenced_payload_and_leaves_claim_retryable(self):
  with tempfile.TemporaryDirectory() as td:
   base=Path(td);jobs=base/"jobs.log";marker=base/"must-not-run";children=[]
   attempt="att-summary-failure"
   row=(f"2026-07-23T00:00:01Z\topen\t/repo\t/wt\tchild\t{CURRENT},"
        f"attempt_id={attempt}")
   self.assertTrue(D.claim_attempt_row(jobs,attempt,row,launch=False))
   def spawn(gate_fd):
    proc=subprocess.Popen(
     [sys.executable,str(Path(__file__).with_name("launch-fence.py")),
      "--parent-pid",str(os.getpid()),"--gate-fd",str(gate_fd),"--",
      sys.executable,"-c",f"from pathlib import Path;Path({str(marker)!r}).write_text('bad')"],
     pass_fds=(gate_fd,),start_new_session=True)
    children.append(proc);return proc
   with self.assertRaises(D.DispatchContractError) as caught:
    D.spawn_claimed_attempt(
     jobs,attempt,parent_binding=None,spawn=spawn,
     pre_release=lambda _identity: (_ for _ in ()).throw(RuntimeError("owner failed")))
   self.assertEqual(caught.exception.reason,"attempt-pre-release-callback-failed")
   self.assertFalse(marker.exists())
   self.assertIsNotNone(children[0].poll())
   meta=D.parse_registry_metadata(jobs.read_text().strip().split("\t",5)[5])
   self.assertEqual(meta["launch_claimed"],"0")
   self.assertNotIn("summary_owner",meta)

 def test_incomplete_launch_identity_never_releases_fence(self):
  with tempfile.TemporaryDirectory() as td:
   base=Path(td);jobs=base/"jobs.log";marker=base/"marker"
   attempt="att-incomplete-launch"
   row=(f"2026-07-23T00:00:01Z\topen\t/repo\t/wt\tchild\t{CURRENT},"
        f"attempt_id={attempt}")
   self.assertTrue(D.claim_attempt_row(jobs,attempt,row,launch=False))
   child=[]
   def spawn(gate_fd):
    proc=subprocess.Popen(
     [sys.executable,str(Path(__file__).with_name("launch-fence.py")),
      "--parent-pid",str(os.getpid()),"--gate-fd",str(gate_fd),"--",
      sys.executable,"-c",f"from pathlib import Path;Path({str(marker)!r}).write_text('bad')"],
     pass_fds=(gate_fd,),start_new_session=True)
    child.append(proc);return proc
   with patch_split(D,"process_launch_identity",side_effect=lambda pid:{"pid":str(pid)}):
    with self.assertRaises(D.DispatchContractError) as caught:
     D.spawn_claimed_attempt(
      jobs,attempt,parent_binding=None,spawn=spawn,
      launch_metadata={"launch_lifecycle":"detached"})
   self.assertEqual(caught.exception.reason,"attempt-launch-identity-incomplete")
   self.assertFalse(marker.exists())
   self.assertIsNotNone(child[0].poll())

 def test_parent_death_after_spawn_prevents_fence_release(self):
  with tempfile.TemporaryDirectory() as td:
   base=Path(td);jobs=base/"jobs.log";marker=base/"marker"
   parent=subprocess.Popen(["sleep","60"]);child=[]
   try:
    start=D.process_start_ticks(parent.pid)
    jobs.write_text(self.owner_row("att-parent-post-spawn",parent.pid,start)+"\n")
    binding=D.resolve_live_parent_attempt(
     jobs,parent_slug="owner",repo="/repo",worktree="/wt",
     expected_attempt_id="att-parent-post-spawn")
    attempt="att-child-post-spawn"
    row=(f"2026-07-23T00:00:01Z\topen\t/repo\t/wt\tchild\t{CURRENT},"
         "worker_type=stage,parent=owner,parent_attempt_id=att-parent-post-spawn,"
         f"attempt_id={attempt}")
    self.assertTrue(D.claim_attempt_row(jobs,attempt,row,launch=False))
    def spawn(gate_fd):
     proc=subprocess.Popen(
      [sys.executable,str(Path(__file__).with_name("launch-fence.py")),
       "--parent-pid",str(os.getpid()),"--gate-fd",str(gate_fd),"--",
       sys.executable,"-c",f"from pathlib import Path;Path({str(marker)!r}).write_text('bad')"],
      pass_fds=(gate_fd,),start_new_session=True)
     child.append(proc)
     parent.terminate();parent.wait(timeout=5)
     return proc
    with self.assertRaises(D.DispatchContractError) as caught:
     D.spawn_claimed_attempt(
      jobs,attempt,parent_binding=binding,spawn=spawn,
      launch_metadata={"launch_lifecycle":"detached"})
    self.assertEqual(caught.exception.reason,"parent-attempt-not-live-after-spawn")
    self.assertFalse(marker.exists())
    self.assertIsNotNone(child[0].poll())
   finally:
    if parent.poll() is None:parent.kill()
    parent.wait()
    for proc in child:
     if proc.poll() is None:proc.kill()
     proc.wait()

 def test_supervisor_lease_release_after_spawn_prevents_fence_release(self):
  with tempfile.TemporaryDirectory() as td:
   base=Path(td);jobs=base/"jobs.log";marker=base/"marker"
   parent=subprocess.Popen(["sleep","60"]);children=[]
   attempt="att-parent-lease-race";nonce="c"*64
   lease=D.supervisor_lease_path(jobs,attempt);lease.parent.mkdir(parents=True)
   holder=lease.open("w+");fcntl.flock(holder.fileno(),fcntl.LOCK_EX|fcntl.LOCK_NB)
   try:
    start=D.process_start_ticks(parent.pid)
    extra=(",harness=codex,runtime_sandbox=workspace-write,"
           "completion_delivery=app-server-supervised,"
           f"supervisor_lease={D.SUPERVISOR_LEASE_KIND},"
           f"supervisor_lease_file={lease},supervisor_lease_nonce={nonce},"
           "pid_scope=namespace-local,pid_observer_ns=pid:[outer],"
           "pid_ns=pid:[outer]")
    jobs.write_text(self.owner_row(attempt,parent.pid,start,extra=extra)+"\n")
    holder.write(f"kind={D.SUPERVISOR_LEASE_KIND}\nattempt_id={attempt}\nnonce={nonce}\n")
    holder.flush()
    with patch_split(D,"process_namespace_identity",return_value="pid:[inner]"):
     binding=D.resolve_live_parent_attempt(
      jobs,parent_slug="owner",repo="/repo",worktree="/wt",
      expected_attempt_id=attempt)
     child_attempt="att-child-lease-race"
     row=(f"2026-07-23T00:00:01Z\topen\t/repo\t/wt\tchild\t{CURRENT},"
          f"worker_type=stage,parent=owner,parent_attempt_id={attempt},"
          f"attempt_id={child_attempt}")
     self.assertTrue(D.claim_attempt_row(jobs,child_attempt,row,launch=False))
     def spawn(gate_fd):
      proc=subprocess.Popen(
       [sys.executable,str(Path(__file__).with_name("launch-fence.py")),
        "--parent-pid",str(os.getpid()),"--gate-fd",str(gate_fd),"--",
        sys.executable,"-c",f"from pathlib import Path;Path({str(marker)!r}).write_text('bad')"],
       pass_fds=(gate_fd,),start_new_session=True)
      children.append(proc)
      fcntl.flock(holder.fileno(),fcntl.LOCK_UN);holder.close()
      return proc
     with self.assertRaises(D.DispatchContractError) as caught:
      D.spawn_claimed_attempt(
       jobs,child_attempt,parent_binding=binding,spawn=spawn,
       launch_metadata={"launch_lifecycle":"foreground-scoped"})
    self.assertEqual(caught.exception.reason,"parent-attempt-not-live-after-spawn")
    self.assertFalse(marker.exists())
    self.assertIsNotNone(children[0].poll())
   finally:
    if not holder.closed:
     fcntl.flock(holder.fileno(),fcntl.LOCK_UN);holder.close()
    if parent.poll() is None:parent.kill()
    parent.wait()
    for proc in children:
     if proc.poll() is None:proc.kill()
     proc.wait()

 def test_dead_unstarted_registry_fence_is_atomically_retryable(self):
  with tempfile.TemporaryDirectory() as td:
   jobs=Path(td)/"jobs.log";attempt="att-unstarted-recovery"
   proc=subprocess.Popen(["sleep","0.05"],start_new_session=True)
   identity=D.process_launch_identity(proc.pid)
   metadata=(
    f"{CURRENT},attempt_id={attempt},launch_claimed=1,"
    "launch_fence=registry-v1,launch_lifecycle=detached,"+
    ",".join(f"{key}={value}" for key,value in identity.items())
   )
   jobs.write_text(
    f"2026-07-24T00:00:00Z\topen\t/repo\t/wt\tworker\t{metadata}\n",
    encoding="utf-8")
   proc.wait(timeout=5)
   self.assertTrue(D.recover_unstarted_attempt(jobs,attempt))
   recovered=D.parse_registry_metadata(
    jobs.read_text(encoding="utf-8").strip().split("\t",5)[5])
   self.assertEqual(recovered["launch_claimed"],"0")
   self.assertNotIn("pid",recovered)
   self.assertTrue(D.attempt_launch_is_available(jobs,attempt))

 def test_launcher_sigkill_after_registration_leaves_retryable_unclaimed_row(self):
  with tempfile.TemporaryDirectory() as td:
   base=Path(td);jobs=base/"jobs.log";ready=base/"ready"
   attempt="att-register-crash-retry"
   row=(
    f"2026-07-24T00:00:00Z\topen\t/repo\t/wt\tworker\t{CURRENT},"
    f"attempt_id={attempt},launch_fence=registry-v1"
   )
   launcher=subprocess.Popen([
    sys.executable,"-c",
    (
     "import time;from pathlib import Path;"
     "from dispatch_contract import claim_attempt_row;"
     f"claim_attempt_row(Path({str(jobs)!r}),{attempt!r},{row!r},launch=False);"
     f"Path({str(ready)!r}).write_text('ready');time.sleep(60)"
    )],env={**os.environ,"PYTHONPATH":str(P.parent)})
   try:
    deadline=time.monotonic()+5
    while not ready.exists() and time.monotonic()<deadline:
     time.sleep(0.01)
    self.assertTrue(ready.exists())
    launcher.kill();launcher.wait(timeout=5)
    metadata=D.parse_registry_metadata(
     jobs.read_text(encoding="utf-8").strip().split("\t",5)[5])
    self.assertEqual(metadata["launch_claimed"],"0")
    self.assertNotIn("pid",metadata)
    self.assertTrue(D.attempt_launch_is_available(jobs,attempt))
   finally:
    if launcher.poll() is None:launcher.kill()
    launcher.wait()

 def test_started_registry_fence_can_never_be_reset_for_retry(self):
  with tempfile.TemporaryDirectory() as td:
   jobs=Path(td)/"jobs.log";attempt="att-started-no-recovery"
   proc=subprocess.Popen(["sleep","0.05"],start_new_session=True)
   identity=D.process_launch_identity(proc.pid)
   metadata=(
    f"{CURRENT},attempt_id={attempt},launch_claimed=1,"
    "launch_fence=registry-v1,launch_started=1,launch_lifecycle=detached,"+
    ",".join(f"{key}={value}" for key,value in identity.items())
   )
   jobs.write_text(
    f"2026-07-24T00:00:00Z\topen\t/repo\t/wt\tworker\t{metadata}\n",
    encoding="utf-8")
   proc.wait(timeout=5)
   self.assertFalse(D.recover_unstarted_attempt(jobs,attempt))
   self.assertIn("launch_claimed=1",jobs.read_text(encoding="utf-8"))

 def test_nested_registry_is_inherited_and_immutable(self):
  with tempfile.TemporaryDirectory() as td:
   root=Path(td); global_jobs=(root/"global/jobs.log").resolve(); local=(root/"cycle/jobs.log").resolve()
   selected=D.resolve_global_registry(root,str(global_jobs),1,"start",{})
   self.assertEqual(selected.path,global_jobs)
   inherited=D.resolve_global_registry(root,str(global_jobs),2,"start",{"AGENT_DISPATCH_JOBS":str(global_jobs)})
   self.assertTrue(inherited.inherited)
   with self.assertRaisesRegex(D.DispatchContractError,"explicit=.*inherited"):
    D.resolve_global_registry(root,str(local),2,"start",{"AGENT_DISPATCH_JOBS":str(global_jobs)})
   with self.assertRaises(D.DispatchContractError) as caught:
    D.resolve_global_registry(root,str(local),2,"start",{})
   self.assertEqual(caught.exception.reason,"global-registry-unset")
 def test_unwritable_registry_is_structured(self):
  with self.assertRaises(D.DispatchContractError) as caught:
   D.ensure_global_registry_writable(Path("/proc/1/stage-dispatch-v11/jobs.log"))
  self.assertEqual(caught.exception.reason,"global-registry-unwritable")
 def test_attempt_id_and_nested_unknown(self):
  self.assertTrue(D.new_attempt_id().startswith("att-"))
  with self.assertRaises(D.DispatchContractError) as caught:
   D.validate_nested_eligibility(dispatch_depth=2,action="start",parent_harness="codex",parent_transport="headless",parent_sandbox="workspace-write",child_harness="codex",launch_authority="conductor",status="unknown",source="fixture")
  self.assertEqual(caught.exception.reason,"nested-child-spawn-unknown")
 def test_runtime_surface_label_is_rejected_as_parent_transport(self):
  with self.assertRaises(D.DispatchContractError) as caught:
   D.validate_nested_eligibility(dispatch_depth=2,action="start",parent_harness="codex",parent_transport="codex-exec-headless",parent_sandbox="workspace-write",child_harness="codex",launch_authority="conductor",status="supported",source="fixture")
  self.assertEqual(caught.exception.reason,"invalid-parent-transport")
 def test_attempt_namespaces_reject_unknowns_before_claim(self):
  base=dict(attempt_schema_version=2,dispatch_depth=1,transport="headless",
            execution_surface="registered-headless",registered_worker=True,
            fallback_hop="same-harness-headless")
  for field,value,reason in (
      ("transport","detached-process","invalid-transport"),
      ("execution_surface","mystery","invalid-execution-surface"),
      ("fallback_hop","mystery","invalid-fallback-hop"),
      ("registered_worker","maybe","invalid-registered-worker")):
   metadata=dict(base);metadata[field]=value
   with self.subTest(field=field),self.assertRaises(D.DispatchContractError) as caught:
    D.validate_attempt_metadata(metadata)
   self.assertEqual(caught.exception.reason,reason)
 def test_current_attempt_rejects_every_bare_depth_alias(self):
  base=dict(attempt_schema_version=2,dispatch_depth=1,transport="headless",
            execution_surface="registered-headless",registered_worker=True,
            fallback_hop="same-harness-headless")
  for field in ("depth","owner_depth","max_depth"):
   metadata=dict(base);metadata[field]=1
   with self.subTest(field=field),self.assertRaises(D.DispatchContractError) as caught:
    D.validate_attempt_metadata(metadata)
   self.assertEqual(caught.exception.reason,"bare-dispatch-depth-field")
 def test_direct_and_runtime_native_attempt_axes_are_independent(self):
  D.validate_attempt_metadata(dict(
   attempt_schema_version=2,dispatch_depth=0,transport="interactive",
   execution_surface="inline",registered_worker=False,fallback_hop=""))
  for surface in ("codex-native-subagent","claude-subagent"):
   with self.subTest(surface=surface):
    D.validate_attempt_metadata(dict(
     attempt_schema_version=2,dispatch_depth=2,transport="headless",
     execution_surface=surface,registered_worker=False,fallback_hop="native-subagent"))
  with self.assertRaises(D.DispatchContractError) as caught:
   D.validate_attempt_metadata(dict(
    attempt_schema_version=2,dispatch_depth=2,transport="interactive",
    execution_surface="claude-agent-team-teammate",registered_worker=False,
    fallback_hop="native-subagent"))
  self.assertEqual(caught.exception.reason,"teammate-not-dispatch-attempt")
 def test_atomic_attempt_claim_is_exact_and_idempotent(self):
  with tempfile.TemporaryDirectory() as td:
   jobs=Path(td)/"jobs.log"; attempt="att-123456789abc"; prefix="att-123456789abc-extra"
   row=f"2026-07-16T00:00:00Z\topen\t/repo\t/wt\tstage\t{CURRENT},capability=code-plan,attempt_id={prefix}"
   self.assertTrue(D.claim_attempt_row(jobs,prefix,row))
   exact=f"2026-07-16T00:00:01Z\topen\t/repo\t/wt\tstage\t{CURRENT},capability=code-plan,attempt_id={attempt}"
   self.assertTrue(D.claim_attempt_row(jobs,attempt,exact))
   self.assertFalse(D.claim_attempt_row(jobs,attempt,exact))
   self.assertTrue(D.claim_attempt_row(jobs,attempt,exact,launch=True))
   self.assertFalse(D.claim_attempt_row(jobs,attempt,exact,launch=True))
   self.assertIn("launch_claimed=1",jobs.read_text())
   self.assertEqual(len(jobs.read_text().splitlines()),2)
 def test_preclaim_runs_unlocked_and_refusal_preserves_launch_claim(self):
  with tempfile.TemporaryDirectory() as td:
   jobs=Path(td)/"jobs.log"; attempt="att-preclaim00001"
   row=f"2026-07-16T00:00:00Z\topen\t/repo\t/wt\tstage\t{CURRENT},capability=code-plan,attempt_id={attempt}"
   self.assertTrue(D.claim_attempt_row(jobs,attempt,row))
   before=jobs.read_bytes()
   observed=[]
   def reject(lines):
    with Path(f"{jobs}.lock").open("a") as contender:
     fcntl.flock(contender.fileno(),fcntl.LOCK_EX|fcntl.LOCK_NB)
    observed.extend(lines)
    raise D.DispatchContractError("predecessor-process-draining","fixture")
   with self.assertRaises(D.DispatchContractError) as caught:
    D.claim_attempt_row(jobs,attempt,row,launch=True,preclaim=reject)
   self.assertEqual(caught.exception.reason,"predecessor-process-draining")
   self.assertEqual(observed,before.decode().splitlines())
   self.assertEqual(jobs.read_bytes(),before)
   self.assertNotIn("launch_claimed=1",jobs.read_text())
 def test_observed_worker_home_does_not_change_assignment_identity(self):
  for harness in ('codex','claude','opencode'):
   with self.subTest(harness=harness), tempfile.TemporaryDirectory() as td:
    jobs=Path(td)/'jobs.log'; attempt='att-home-observed'
    row=(f'2026-07-16T00:00:00Z\topen\t/repo\t/wt\tstage\t{CURRENT},'
         f'harness={harness},model=fixture,attempt_id={attempt}')
    self.assertTrue(D.claim_attempt_row(jobs,attempt,row,launch=True))
    D.annotate_attempt_row(jobs,attempt,{'runtime_home':str(Path(td)/'worker-home')})
    before=jobs.read_bytes()
    self.assertFalse(D.claim_attempt_row(jobs,attempt,row,launch=True))
    self.assertEqual(jobs.read_bytes(),before)
    with self.assertRaises(D.DispatchContractError) as caught:
     D.claim_attempt_row(jobs,attempt,row.replace('model=fixture','model=different'),launch=True)
    self.assertEqual(caught.exception.reason,'attempt-identity-conflict')
    self.assertEqual(jobs.read_bytes(),before)
 def test_existing_attempt_id_rejects_conflicting_immutable_identity_without_mutation(self):
  with tempfile.TemporaryDirectory() as td:
   jobs=Path(td)/"jobs.log"; attempt="att-conflict00001"
   row=f"2026-07-16T00:00:00Z\topen\t/repo\t/wt-a\tstage\t{CURRENT},route_id=rt-a,route_node=plan,attempt_id={attempt}"
   self.assertTrue(D.claim_attempt_row(jobs,attempt,row))
   before=jobs.read_bytes()
   conflict=f"2026-07-16T00:00:01Z\topen\t/repo\t/wt-b\tstage\t{CURRENT},route_id=rt-b,route_node=execute,attempt_id={attempt}"
   with self.assertRaises(D.DispatchContractError) as caught:
    D.claim_attempt_row(jobs,attempt,conflict,launch=True)
   self.assertEqual(caught.exception.reason,"attempt-identity-conflict")
   self.assertEqual(jobs.read_bytes(),before)
 def test_a_launcher_stopped_before_its_claim_is_replaced_by_the_next_launcher(self):
  # A usage-limit resume registered the replacement owner, then its launcher was
  # killed before the claim. The next launcher of the same attempt mints its own
  # lease nonce (and may run from a newer release); it takes over the row.
  with tempfile.TemporaryDirectory() as td:
   jobs=Path(td)/"jobs.log"; attempt="att-relaunch00001"
   def row(nonce,home,**extra):
    tail="".join(f",{k}={v}" for k,v in extra.items())
    return (f"2026-07-16T00:00:00Z\topen\t/repo\t/wt\towner\t{CURRENT},route_id=rt-a,route_node=plan,"
            f"parent_sid=sid-a,supervisor_lease_nonce={nonce},launch_home={home},attempt_id={attempt}{tail}")
   self.assertTrue(D.claim_attempt_row(jobs,attempt,row("aa","/rel/1")))
   self.assertFalse(D.claim_attempt_row(jobs,attempt,row("bb","/rel/2")))
   self.assertTrue(D.claim_attempt_row(jobs,attempt,row("cc","/rel/2"),launch=True))
   rows=jobs.read_text().splitlines()
   self.assertEqual(len(rows),1)
   self.assertIn("supervisor_lease_nonce=cc",rows[0]); self.assertIn("launch_home=/rel/2",rows[0])
   self.assertTrue(rows[0].endswith(",launch_claimed=1"))
   # Once claimed, a different launch is a real conflict again.
   before=jobs.read_bytes()
   with self.assertRaises(D.DispatchContractError) as caught:
    D.claim_attempt_row(jobs,attempt,row("dd","/rel/2"),launch=True)
   self.assertEqual(caught.exception.reason,"attempt-identity-conflict")
   self.assertEqual(jobs.read_bytes(),before)
 def test_a_never_claimed_row_still_refuses_other_work(self):
  with tempfile.TemporaryDirectory() as td:
   jobs=Path(td)/"jobs.log"; attempt="att-relaunch00002"
   base=(f"2026-07-16T00:00:00Z\topen\t/repo\t/wt\towner\t{CURRENT},route_id=rt-a,route_node=plan,"
         f"parent_sid=sid-a,supervisor_lease_nonce=aa,attempt_id={attempt}")
   self.assertTrue(D.claim_attempt_row(jobs,attempt,base))
   before=jobs.read_bytes()
   for change in (("parent_sid=sid-a","parent_sid=sid-b"),("route_node=plan","route_node=execute"),("\t/wt\t","\t/wt-b\t")):
    with self.subTest(change=change),self.assertRaises(D.DispatchContractError) as caught:
     D.claim_attempt_row(jobs,attempt,base.replace(*change).replace("=aa","=bb"),launch=True)
    self.assertEqual(caught.exception.reason,"attempt-identity-conflict")
   self.assertEqual(jobs.read_bytes(),before)
 def test_standard_route_candidate_requires_exact_checked_launch_tuple(self):
  with tempfile.TemporaryDirectory() as td:
   route_path=Path(td)/"route.json"
   candidate={
    "parent_harness":"claude","parent_transport":"headless",
    "parent_sandbox":"workspace-write","child_harness":"codex",
    "launch_authority":"conductor","status":"supported"}
   route={
    "schema_version":2,"effective_intensity":"standard",
    "nodes":[{"id":"execute","dispatch_depth":2,"fallback_hops":[
     {"ordinal":1,"fallback_hop":"same-harness-headless","candidates":[]},
     {"ordinal":2,"fallback_hop":"cross-harness-headless","candidates":[candidate]},
     {"ordinal":3,"fallback_hop":"native-subagent","candidates":[]},
     {"ordinal":4,"fallback_hop":"inline","candidates":[]}]}]}
   route_path.write_text(__import__("json").dumps(route))
   with self.assertRaises(D.DispatchContractError) as caught:
    D.headless_attempt_policy(
     route_file=str(route_path),route_node="execute",intensity="standard",
     harness="codex",dispatch_depth=2,parent_slug="owner",
     execution_surface="registered-headless",registered_worker=True,
     fallback_hop="cross-harness-headless",fallback_ordinal=2,
     parent_harness="codex",parent_transport="headless",
     parent_sandbox="workspace-write",launch_authority="conductor")
   self.assertEqual(caught.exception.reason,"route-fallback-candidate-mismatch")
 def test_concurrent_attempt_claim_has_one_winner(self):
  with tempfile.TemporaryDirectory() as td:
   jobs=Path(td)/"jobs.log"; attempt="att-concurrent1234"
   code=("import sys;from pathlib import Path;sys.path.insert(0,sys.argv[1]);"
         "import dispatch_contract as D;"
         "print(int(D.claim_attempt_row(Path(sys.argv[2]),sys.argv[3],sys.argv[4],launch=True)))")
   row=f"2026-07-16T00:00:00Z\topen\t/repo\t/wt\tstage\t{CURRENT},capability=code-plan,attempt_id={attempt}"
   procs=[subprocess.Popen([sys.executable,"-c",code,str(P.parent),str(jobs),attempt,row],text=True,stdout=subprocess.PIPE) for _ in range(8)]
   winners=[p.communicate(timeout=10)[0].strip() for p in procs]
   self.assertTrue(all(p.returncode == 0 for p in procs), winners)
   self.assertEqual(winners.count("1"),1,winners)
   self.assertEqual(winners.count("0"),7,winners)
   self.assertEqual(len(jobs.read_text().splitlines()),1)
 def test_terminal_claim_fence_blocks_mutation_inside_existing_jobs_lock(self):
  with tempfile.TemporaryDirectory() as td:
   jobs=Path(td)/"jobs.log"; attempt="att-terminal-fence01"; route="rt-terminal-fence"
   row=f"2026-07-16T00:00:00Z\topen\t/repo\t/wt\tstage\t{CURRENT},route_id={route},route_node=execute,attempt_id={attempt}"
   jobs.write_text(row+"\n")
   with (Path(f"{jobs}.lock")).open("a") as lock:
    fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
    D.claim_terminal_route_locked(jobs, route, attempt, lock_fd=lock.fileno(), proof={"test":"marker"})
   with self.assertRaises(D.DispatchContractError) as caught:
    D.claim_attempt_row(jobs, attempt, row, launch=True,
                        mutation_precheck=lambda lines: D.ensure_terminal_claim_absent(jobs, route, attempt))
   self.assertEqual(caught.exception.reason,"terminal-claim-conflict")
   self.assertIn("\topen\t",jobs.read_text())
 def test_terminal_claim_requires_held_exact_registry_lock(self):
  with tempfile.TemporaryDirectory() as td:
   jobs=Path(td)/"jobs.log"; jobs.write_text("")
   with Path(f"{jobs}.lock").open("a") as lock:
    self.assertFalse(D._terminal_claim_lock_owned(lock.fileno(), jobs))
    fcntl.flock(lock.fileno(),fcntl.LOCK_EX)
    self.assertTrue(D._terminal_claim_lock_owned(lock.fileno(), jobs))
    self.assertFalse(D._terminal_claim_lock_owned(lock.fileno(), Path(td)/"other.log"))

 def test_portable_admission_without_adapter_callback_rejects_owner_fence(self):
  with tempfile.TemporaryDirectory() as td:
   jobs=Path(td)/"jobs.log"; route="rt-portable-fence"; owner="att-owner"
   jobs.write_text("")
   with Path(f"{jobs}.lock").open("a") as lock:
    fcntl.flock(lock.fileno(),fcntl.LOCK_EX)
    D.claim_terminal_route_locked(jobs,route,owner,lock_fd=lock.fileno(),proof={"current":True})
   for harness in ("claude","codex","opencode"):
    with self.subTest(harness=harness):
     child="att-child-"+harness
     metadata=CURRENT+",harness="+harness
     row=f"2026-07-16T00:00:00Z\topen\t/repo\t/wt\tstage\t{metadata},route_id={route},attempt_id={child},parent_attempt_id={owner}"
     with self.assertRaises(D.DispatchContractError) as caught:
      D.claim_attempt_row(jobs,child,row,launch=True)
     self.assertEqual(caught.exception.reason,"terminal-claim-conflict")
     self.assertEqual(jobs.read_bytes(),b"")

 def test_child_mutation_observes_owner_terminal_fence(self):
  with tempfile.TemporaryDirectory() as td:
   jobs=Path(td)/"jobs.log"; route="rt-parent-fence"; owner="att-owner"; child="att-child"
   jobs.write_text(f"2026-07-16T00:00:00Z\topen\t/repo\t/wt\tstage\t{CURRENT},route_id={route},attempt_id={child},parent_attempt_id={owner}\n")
   with Path(f"{jobs}.lock").open("a") as lock:
    fcntl.flock(lock.fileno(),fcntl.LOCK_EX)
    D.claim_terminal_route_locked(jobs,route,owner,lock_fd=lock.fileno(),proof={"current":True})
    with self.assertRaises(D.DispatchContractError) as caught:
     D.ensure_terminal_claim_absent(jobs,route,child)
    self.assertEqual(caught.exception.reason,"terminal-claim-conflict")
   D.terminal_claim_path(jobs,route,owner).write_text("{")
   with self.assertRaises(D.DispatchContractError) as caught:
    D.ensure_terminal_claim_absent(jobs,route,child)
   self.assertEqual(caught.exception.reason,"terminal-claim-record-invalid")

 def test_sentinel_or_other_route_cannot_hide_owner_route_admission_fence(self):
  for route_value in ("-", "", "rt-other-route"):
   for registered in (False,True):
    for launch in (False,True):
     with self.subTest(route_value=route_value,registered=registered,launch=launch), tempfile.TemporaryDirectory() as td:
      jobs=Path(td)/"jobs.log"; route="rt-ownerroute-fence"; owner="att-ownerroute"; child="att-child"
      row=f"2026-07-16T00:00:00Z\topen\t/repo\t/wt\tstage\t{CURRENT},route_id={route_value},owner_route_id={route},attempt_id={child},parent_attempt_id={owner}"
      jobs.write_text(row+",launch_claimed=0\n" if registered else "")
      before=jobs.read_bytes()
      with Path(f"{jobs}.lock").open("a") as lock:
       fcntl.flock(lock.fileno(),fcntl.LOCK_EX)
       D.claim_terminal_route_locked(jobs,route,owner,lock_fd=lock.fileno(),proof={"current":True})
      with self.assertRaises(D.DispatchContractError) as caught:
       D.claim_attempt_row(jobs,child,row,launch=launch)
      self.assertEqual(caught.exception.reason,"terminal-claim-conflict")
      self.assertEqual(jobs.read_bytes(),before)

 def _run_terminal_claim_race(self, marker_actor, terminal_actor):
  """Run two real writers with a bounded join and return their typed outcomes."""
  outcomes=[]; barrier=threading.Barrier(2)
  def run(label, actor):
   try:
    barrier.wait(timeout=5)
    actor()
   except D.DispatchContractError as caught:
    outcomes.append((label,"conflict",caught.reason))
   except BaseException as caught:
    outcomes.append((label,"error",repr(caught)))
   else:
    outcomes.append((label,"winner",None))
  threads=[threading.Thread(target=run,args=("marker",marker_actor),daemon=True),
           threading.Thread(target=run,args=("terminal",terminal_actor),daemon=True)]
  for thread in threads: thread.start()
  for thread in threads: thread.join(timeout=10)
  self.assertTrue(all(not thread.is_alive() for thread in threads),outcomes)
  self.assertEqual(len(outcomes),2,outcomes)
  self.assertEqual([item[1] for item in outcomes].count("winner"),1,outcomes)
  self.assertEqual([item[1] for item in outcomes].count("conflict"),1,outcomes)
  self.assertEqual([item[2] for item in outcomes if item[1]=="conflict"],["terminal-claim-conflict"])
  return outcomes

 def test_competing_marker_publication_and_terminal_claim_have_one_typed_winner(self):
  with tempfile.TemporaryDirectory() as td:
   jobs=Path(td)/"jobs.log"; jobs.write_text("")
   route="rt-marker-race"; attempt="att-marker-race"
   def publish_marker():
    with (Path(f"{jobs}.lock")).open("a") as lock:
     fcntl.flock(lock.fileno(),fcntl.LOCK_EX)
     return D.claim_terminal_route_locked(jobs,route,attempt,lock_fd=lock.fileno(),proof={"writer":"marker"})
   def terminal_claim():
    with (Path(f"{jobs}.lock")).open("a") as lock:
     fcntl.flock(lock.fileno(),fcntl.LOCK_EX)
     return D.claim_terminal_route_locked(jobs,route,attempt,lock_fd=lock.fileno(),proof={"writer":"terminal"})
   self._run_terminal_claim_race(publish_marker,terminal_claim)
   self.assertIsNotNone(D.terminal_claim_observation(jobs,route,attempt))

 def test_start_precheck_can_pass_then_terminal_claim_fence_blocks_start(self):
  with tempfile.TemporaryDirectory() as td:
   jobs=Path(td)/"jobs.log"; route="rt-start-race"; attempt="att-start-race"
   row=f"2026-07-16T00:00:00Z\topen\t/repo\t/wt\tstage\t{CURRENT},route_id={route},route_node=execute,attempt_id={attempt}"
   jobs.write_text(row+"\n")
   precheck_passed=threading.Event(); release_start=threading.Event()
   def start_actor():
    self.assertIsNone(D.terminal_claim_observation(jobs,route,attempt))
    precheck_passed.set()
    self.assertTrue(release_start.wait(timeout=5))
    return D.claim_attempt_row(jobs,attempt,row,launch=True,
      mutation_precheck=lambda _lines:D.ensure_terminal_claim_absent(jobs,route,attempt))
   def terminal_actor():
    self.assertTrue(precheck_passed.wait(timeout=5))
    with (Path(f"{jobs}.lock")).open("a") as lock:
     fcntl.flock(lock.fileno(),fcntl.LOCK_EX)
     result=D.claim_terminal_route_locked(jobs,route,attempt,lock_fd=lock.fileno(),proof={"writer":"terminal"})
    release_start.set()
    return result
   self._run_terminal_claim_race(start_actor,terminal_actor)
   self.assertNotIn("launch_claimed=1",jobs.read_text())

 def test_register_to_start_transition_is_crash_atomic(self):
  with tempfile.TemporaryDirectory() as td:
   jobs=Path(td)/"jobs.log"; attempt="att-crashatomic123"
   row=f"2026-07-16T00:00:00Z\topen\t/repo\t/wt\tstage\t{CURRENT},capability=code-plan,attempt_id={attempt}"
   self.assertTrue(D.claim_attempt_row(jobs,attempt,row))
   before=jobs.read_text()
   with mock.patch.object(D.os,"replace",side_effect=OSError("fixture-crash")):
    with self.assertRaises(OSError): D.claim_attempt_row(jobs,attempt,row,launch=True)
   self.assertEqual(jobs.read_text(),before)
   self.assertFalse(list(Path(td).glob(".jobs.log.claim-*")))
 def test_capacity_retry_claim_is_exclusive_per_route_node(self):
  with tempfile.TemporaryDirectory() as td:
   jobs=Path(td)/"jobs.log"
   code=("import sys;from pathlib import Path;sys.path.insert(0,sys.argv[1]);"
         "import dispatch_contract as D;a=sys.argv[3];"
         "row=f'2026-07-16T00:00:00Z\\topen\\t/r\\t/w\\ts\\tattempt_schema_version=2,dispatch_depth=2,transport=headless,execution_surface=registered-headless,registered_worker=1,fallback_hop=same-harness-headless,route_id=r,route_node=n,attempt_id={a},capacity_retry=1';"
         "print(int(D.claim_attempt_row(Path(sys.argv[2]),a,row,launch=True,exclusive_metadata={'route_id':'r','route_node':'n','capacity_retry':'1'})))")
   procs=[subprocess.Popen([sys.executable,"-c",code,str(P.parent),str(jobs),f"att-capacity{i:04d}"],text=True,stdout=subprocess.PIPE) for i in range(8)]
   winners=[p.communicate(timeout=10)[0].strip() for p in procs]
   self.assertEqual(winners.count("1"),1,winners)
   self.assertEqual(len(jobs.read_text().splitlines()),1)
 def test_terminal_close_collapses_only_identical_legacy_immutable_duplicates(self):
  with tempfile.TemporaryDirectory() as td:
   jobs=Path(td)/"jobs.log"; attempt="att-duplicate-source"
   pipe=(f"{CURRENT},route_id=r,route_node=n,attempt_id={attempt},"
         "model_source=profile+diversity,model_source=profile+diversity")
   row=f"2026-07-16T00:00:00Z\topen\t/r\t/w\ts\t{pipe}\n"
   jobs.write_text(row)
   with self.assertRaises(D.DispatchContractError) as caught:
    D.annotate_attempt_row(jobs,attempt,{"launch_started":"1"})
   self.assertEqual(caught.exception.reason,"attempt-immutable-metadata-duplicate")
   with self.assertRaises(D.DispatchContractError):
    D._updated_attempt_metadata(pipe,{"note":"completed-marker"},terminal=True)
   self.assertFalse(D.close_attempt_row_if(jobs,attempt,"completed-marker",lambda _fields:True))
   self.assertEqual(jobs.read_text(),row)
   self.assertFalse(D.close_attempt_row_if(jobs,attempt,"dead-exact-pid",lambda _fields:False))
   self.assertEqual(jobs.read_text(),row)
   self.assertTrue(D.close_attempt_row_if(jobs,attempt,"dead-exact-pid",lambda _fields:True))
   fields=jobs.read_text().strip().split("\t",5)
   self.assertEqual(fields[1],"done")
   self.assertEqual(fields[5].count("model_source="),1)
   self.assertEqual(D.parse_registry_metadata(fields[5])["model_source"],"profile+diversity")
   self.assertEqual(D.parse_registry_metadata(fields[5])["attempt_id"],attempt)
   self.assertFalse(D.close_attempt_row_if(jobs,attempt,"dead-exact-pid",lambda _fields:True))

 def test_identical_authority_duplicates_remain_refused_during_dead_settlement(self):
  with tempfile.TemporaryDirectory() as td:
   jobs=Path(td)/"jobs.log"; attempt="att-duplicate-authority"
   row=(f"2026-07-16T00:00:00Z\topen\t/r\t/w\ts\t{CURRENT},"
        f"route_id=r,route_id=r,route_node=n,attempt_id={attempt}\n")
   jobs.write_text(row); error={}
   self.assertFalse(D.close_attempt_row_if(jobs,attempt,"dead-exact-pid",lambda _fields:True,
                                          write_error=error))
   self.assertEqual(error,{"reason":"attempt-immutable-metadata-duplicate","detail":"route_id"})
   self.assertEqual(jobs.read_text(),row)

 def test_conflicting_immutable_duplicates_report_writer_error_without_mutation(self):
  with tempfile.TemporaryDirectory() as td:
   jobs=Path(td)/"jobs.log"; attempt="att-conflicting-source"
   row=(f"2026-07-16T00:00:00Z\topen\t/r\t/w\ts\t{CURRENT},"
        f"route_id=r,route_node=n,attempt_id={attempt},model_source=profile,model_source=explicit\n")
   jobs.write_text(row); error={}
   self.assertFalse(D.close_attempt_row_if(jobs,attempt,"dead-exact-pid",lambda _fields:True,
                                          write_error=error))
   self.assertEqual(error,{"reason":"attempt-immutable-metadata-duplicate","detail":"model_source"})
   self.assertEqual(jobs.read_text(),row)

 def test_conditional_close_revalidates_under_lock(self):
  with tempfile.TemporaryDirectory() as td:
   jobs=Path(td)/"jobs.log";attempt="att-revalidate001"
   row=f"2026-07-16T00:00:00Z\topen\t/r\t/w\ts\t{CURRENT},route_id=r,route_node=n,attempt_id={attempt}"
   self.assertTrue(D.claim_attempt_row(jobs,attempt,row))
   self.assertFalse(D.close_attempt_row_if(jobs,attempt,"dead-test",lambda _fields:False))
   self.assertIn("\topen\t",jobs.read_text())
   self.assertTrue(D.close_attempt_row_if(jobs,attempt,"dead-test",lambda _fields:True))
   self.assertIn("note=dead-test",jobs.read_text())

 def test_conditional_close_refuses_claimed_rows_and_duplicate_identity(self):
  with tempfile.TemporaryDirectory() as td:
   jobs=Path(td)/"jobs.log";attempt="att-close-claim-race"
   row=(f"2026-07-16T00:00:00Z\topen\t/r\t/w\ts\t{CURRENT},"
        f"route_id=r,route_node=n,attempt_id={attempt},launch_claimed=0")
   self.assertTrue(D.claim_attempt_row(jobs,attempt,row))
   self.assertTrue(D.claim_attempt_row(jobs,attempt,row,launch=True))
   self.assertFalse(D.close_attempt_row_if(
    jobs,attempt,"never-launched",D.attempt_row_never_started))
   fields=jobs.read_text().strip().split("\t")
   metadata=D.parse_registry_metadata(fields[5])
   self.assertEqual((metadata["launch_claimed"],fields[1]),("1","open"))
   jobs.write_text("\n".join((row,row))+"\n",encoding="utf-8")
   self.assertFalse(D.close_attempt_row_if(
    jobs,attempt,"never-launched",D.attempt_row_never_started))
   self.assertEqual([line.split("\t")[1] for line in jobs.read_text().splitlines()],
                    ["open","open"])

 def test_timeout_close_and_launch_claim_race_has_one_winner(self):
  with tempfile.TemporaryDirectory() as td:
   jobs=Path(td)/"jobs.log";attempt="att-close-launch-race"
   row=(f"2026-07-16T00:00:00Z\topen\t/r\t/w\ts\t{CURRENT},"
        f"route_id=r,route_node=n,attempt_id={attempt},launch_claimed=0")
   self.assertTrue(D.claim_attempt_row(jobs,attempt,row))
   gate=threading.Barrier(3);results={}
   def close():
    gate.wait(timeout=5)
    results["close"]=D.close_attempt_row_if(
     jobs,attempt,"never-launched",D.attempt_row_never_started)
   def claim():
    gate.wait(timeout=5)
    results["claim"]=D.claim_attempt_row(jobs,attempt,row,launch=True)
   workers=[threading.Thread(target=close),threading.Thread(target=claim)]
   for worker in workers:worker.start()
   gate.wait(timeout=5)
   for worker in workers:worker.join(timeout=5)
   self.assertTrue(all(not worker.is_alive() for worker in workers))
   self.assertEqual(sum(bool(results.get(key)) for key in ("close","claim")),1,results)
   fields=jobs.read_text(encoding="utf-8").strip().split("\t")
   metadata=D.parse_registry_metadata(fields[5])
   if results["close"]:
    self.assertEqual(fields[1],"done")
    self.assertEqual(metadata.get("launch_claimed"),"0")
   else:
    self.assertEqual(fields[1],"open")
    self.assertEqual(metadata.get("launch_claimed"),"1")
    self.assertFalse(D.close_attempt_row_if(
     jobs,attempt,"never-launched",D.attempt_row_never_started))

 def test_teardown_claim_excludes_ordinary_close_and_owner_closes_atomically(self):
  with tempfile.TemporaryDirectory() as td:
   jobs=Path(td)/"jobs.log";attempt="att-teardown-cas01"
   row=f"2026-07-16T00:00:00Z\topen\t/r\t/w\ts\t{CURRENT},attempt_id={attempt}"
   self.assertTrue(D.claim_attempt_row(jobs,attempt,row))
   self.assertTrue(D.annotate_attempt_row_if(
    jobs,attempt,{"teardown_claim":"claim-1","teardown_claimed_at":"now",
                  "teardown_claim_pid":str(os.getpid()),
                  "teardown_claim_pid_start":D.process_start_ticks(os.getpid())},
    lambda _fields:True))
   self.assertFalse(D.close_attempt_row(jobs,attempt,"ordinary-completion"))
   self.assertFalse(D.close_attempt_row_if(
    jobs,attempt,"ordinary-reconcile",lambda _fields:True))
   self.assertFalse(D.close_attempt_row_if(
    jobs,attempt,"wrong-owner",lambda _fields:True,teardown_claim="claim-2"))
   self.assertTrue(D.close_attempt_row_if(
    jobs,attempt,"dead-parent-terminated",lambda _fields:True,
    teardown_claim="claim-1"))
   metadata=D.parse_registry_metadata(jobs.read_text().split("\t")[5])
   self.assertEqual(metadata.get("teardown_claim"),"")
   self.assertEqual(metadata.get("teardown_claim_pid"),"")
   self.assertEqual(metadata["note"],"dead-parent-terminated")
 def test_quick_attempts_are_serial_and_exhaust_exactly(self):
  with tempfile.TemporaryDirectory() as td:
   jobs=Path(td)/"jobs.log"
   def row(attempt,stamp):
    return (f"{stamp}\topen\t/r\t/w\tquick\t{CURRENT},route_id=rt-q,"
            f"route_node=one-shot,attempt_id={attempt}")
   exclusive={"route_id":"rt-q","route_node":"one-shot"}
   first="att-quick000001"; second="att-quick000002"; third="att-quick000003"
   self.assertTrue(D.claim_attempt_row(jobs,first,row(first,"2026-07-20T00:00:00Z"),
                                       launch=True,exclusive_live_metadata=exclusive,
                                       terminal_attempt_limit=2))
   self.assertFalse(D.claim_attempt_row(jobs,second,row(second,"2026-07-20T00:00:01Z"),
                                        launch=True,exclusive_live_metadata=exclusive,
                                        terminal_attempt_limit=2))
   self.assertTrue(D.close_attempt_row(jobs,first,"dead-fixture"))
   self.assertTrue(D.claim_attempt_row(jobs,second,row(second,"2026-07-20T00:00:02Z"),
                                       launch=True,exclusive_live_metadata=exclusive,
                                       terminal_attempt_limit=2))
   self.assertTrue(D.close_attempt_row(jobs,second,"dead-fixture"))
   with self.assertRaises(D.DispatchContractError) as caught:
    D.claim_attempt_row(jobs,third,row(third,"2026-07-20T00:00:03Z"),
                        launch=True,exclusive_live_metadata=exclusive,
                        terminal_attempt_limit=2)
   self.assertEqual(caught.exception.reason,"quick-registered-headless-exhausted")
   self.assertEqual(len(jobs.read_text().splitlines()),2)
 def test_a_later_turn_counts_each_earlier_turn_once_through_its_replacements(self):
  # A BLOCKED, its replacement B PASS: turn 2 continues B with the limit one turn wider (1 + turn - 1).
  # Only a later turn reads A as taken over; an ordinary launch counts as before.
  with tempfile.TemporaryDirectory() as td:
   jobs=Path(td)/"jobs.log"
   def row(attempt,status="open",**extra):
    pipe="".join(f",{key}={value}" for key,value in extra.items())
    return (f"2026-11-26T00:00:00Z\t{status}\t/r\t/w\tquick\t{CURRENT},route_id=rt-t,"
            f"route_node=one-shot,attempt_id={attempt}{pipe}")
   exclusive={"route_id":"rt-t","route_node":"one-shot"}
   first,second,later,other="att-turn00000a","att-turn00000b","att-turn00002a","att-turn0000xx"
   self.assertTrue(D.claim_attempt_row(jobs,first,row(first),launch=True,
                                       exclusive_live_metadata=exclusive,terminal_attempt_limit=1))
   self.assertTrue(D.close_attempt_row(jobs,first,"dead-worker-blocked"))
   with jobs.open("a") as handle:   # the runtime's replacement of A, settled PASS
    handle.write(row(second,"done",automatic_retry_of=first,replacement_original_attempt_id=first,
                     launch_claimed=1,note="completed-marker")+"\n")
   with self.assertRaises(D.DispatchContractError) as caught:
    D.claim_attempt_row(jobs,other,row(other),launch=True,exclusive_live_metadata=exclusive,
                        terminal_attempt_limit=2)
   self.assertEqual(caught.exception.reason,"quick-registered-headless-exhausted")
   self.assertTrue(D.claim_attempt_row(jobs,later,row(later,continues_attempt_id=second,turn=2),launch=True,
                                       exclusive_live_metadata=exclusive,terminal_attempt_limit=2))
   # Turn 2 is replaced too; turn 3 counts B and the replacement of turn 2, under its limit of 3.
   self.assertTrue(D.close_attempt_row(jobs,later,"dead-worker-blocked"))
   with jobs.open("a") as handle:
    handle.write(row("att-turn00002b","done",automatic_retry_of=later,launch_claimed=1,
                     note="completed-marker")+"\n")
   self.assertTrue(D.claim_attempt_row(jobs,"att-turn00003a",
                                       row("att-turn00003a",continues_attempt_id="att-turn00002b",turn=3),
                                       launch=True,exclusive_live_metadata=exclusive,terminal_attempt_limit=3))
 # Item 4: a failed terminal note in replacement_notes gets its own budget
 # (default 1) separate from terminal_attempt_limit, so one dead-protocol/
 # dead-permission-reject terminal allows exactly one same-route relaunch
 # without touching the ordinary success-exhaustion behavior.
 def test_replacement_attempt_budget_is_separate_from_success_exhaustion(self):
  with tempfile.TemporaryDirectory() as td:
   jobs=Path(td)/"jobs.log"
   def row(attempt,stamp):
    return (f"{stamp}\topen\t/r\t/w\tquick\t{CURRENT},route_id=rt-r,"
            f"route_node=one-shot,attempt_id={attempt}")
   exclusive={"route_id":"rt-r","route_node":"one-shot"}
   notes=frozenset({"dead-protocol","dead-permission-reject"})
   first="att-repl000001"; second="att-repl000002"; third="att-repl000003"
   self.assertTrue(D.claim_attempt_row(jobs,first,row(first,"2026-07-21T00:00:00Z"),
                                       launch=True,exclusive_live_metadata=exclusive,
                                       terminal_attempt_limit=1,
                                       replacement_attempt_limit=1,replacement_notes=notes))
   self.assertTrue(D.close_attempt_row(jobs,first,"dead-protocol"))
   # replacement 1 of 1: same route relaunches once after the failed terminal.
   self.assertTrue(D.claim_attempt_row(jobs,second,row(second,"2026-07-21T00:00:01Z"),
                                       launch=True,exclusive_live_metadata=exclusive,
                                       terminal_attempt_limit=1,
                                       replacement_attempt_limit=1,replacement_notes=notes))
   self.assertTrue(D.close_attempt_row(jobs,second,"dead-permission-reject"))
   # replacement budget now exhausted (2 replacement terminals > limit 1).
   with self.assertRaises(D.DispatchContractError) as caught:
    D.claim_attempt_row(jobs,third,row(third,"2026-07-21T00:00:02Z"),
                        launch=True,exclusive_live_metadata=exclusive,
                        terminal_attempt_limit=1,
                        replacement_attempt_limit=1,replacement_notes=notes)
   self.assertEqual(caught.exception.reason,"quick-replacement-attempts-exhausted")
 def test_replacement_notes_do_not_relax_post_success_exhaustion(self):
  with tempfile.TemporaryDirectory() as td:
   jobs=Path(td)/"jobs.log"
   def row(attempt,stamp):
    return (f"{stamp}\topen\t/r\t/w\tquick\t{CURRENT},route_id=rt-s,"
            f"route_node=one-shot,attempt_id={attempt}")
   exclusive={"route_id":"rt-s","route_node":"one-shot"}
   notes=frozenset({"dead-protocol","dead-permission-reject"})
   first="att-succ000001"; second="att-succ000002"
   self.assertTrue(D.claim_attempt_row(jobs,first,row(first,"2026-07-22T00:00:00Z"),
                                       launch=True,exclusive_live_metadata=exclusive,
                                       terminal_attempt_limit=1,
                                       replacement_attempt_limit=1,replacement_notes=notes))
   # a success note is not in replacement_notes, so it still counts against
   # the ordinary (unrelaxed) terminal_attempt_limit -- duplicate launch
   # after success stays refused exactly as before item 4.
   self.assertTrue(D.close_attempt_row(jobs,first,"completed-marker"))
   with self.assertRaises(D.DispatchContractError) as caught:
    D.claim_attempt_row(jobs,second,row(second,"2026-07-22T00:00:01Z"),
                        launch=True,exclusive_live_metadata=exclusive,
                        terminal_attempt_limit=1,
                        replacement_attempt_limit=1,replacement_notes=notes)
   self.assertEqual(caught.exception.reason,"quick-registered-headless-exhausted")
 def test_open_running_duplicate_launch_still_refused_with_replacement_budget(self):
  with tempfile.TemporaryDirectory() as td:
   jobs=Path(td)/"jobs.log"
   def row(attempt,stamp):
    return (f"{stamp}\topen\t/r\t/w\tquick\t{CURRENT},route_id=rt-o,"
            f"route_node=one-shot,attempt_id={attempt}")
   exclusive={"route_id":"rt-o","route_node":"one-shot"}
   notes=frozenset({"dead-protocol"})
   first="att-open000001"; second="att-open000002"
   self.assertTrue(D.claim_attempt_row(jobs,first,row(first,"2026-07-23T00:00:00Z"),
                                       launch=True,exclusive_live_metadata=exclusive,
                                       terminal_attempt_limit=1,
                                       replacement_attempt_limit=1,replacement_notes=notes))
   # first row is still open|running -- immediate refusal, unaffected by the
   # replacement budget existing at all.
   self.assertFalse(D.claim_attempt_row(jobs,second,row(second,"2026-07-23T00:00:01Z"),
                                        launch=True,exclusive_live_metadata=exclusive,
                                        terminal_attempt_limit=1,
                                        replacement_attempt_limit=1,replacement_notes=notes))
 def test_orphan_watch_launch_is_exact_and_detached(self):
  fake=mock.Mock(pid=4321)
  with mock.patch.object(D.subprocess,"Popen",return_value=fake) as popen:
   watcher=D.launch_orphan_watch(
    Path("/tmp/jobs.log"),Path("/tmp/agent-home"),"att-watch-contract",1234,"5678")
  self.assertEqual(watcher,4321)
  argv=popen.call_args.args[0]
  self.assertIn("dispatch-orphan-watch.py",argv[1])
  self.assertIn("att-watch-contract",argv)
  self.assertEqual(popen.call_args.kwargs["cwd"],"/")
  self.assertTrue(popen.call_args.kwargs["start_new_session"])
  with self.assertRaises(D.DispatchContractError) as caught:
   D.launch_orphan_watch(Path("/tmp/jobs.log"),Path("/tmp/home"),"",0,"")
  self.assertEqual(caught.exception.reason,"orphan-watch-identity-invalid")
 def test_legacy_reconcile_is_read_only(self):
  with tempfile.TemporaryDirectory() as td:
   root=Path(td); local=root/"local.log"; global_jobs=root/"global.log"
   rows=[]
   for i in range(6):
    pipe=f"capability=code-plan,route_id=rt-1,route_node=plan,parent=owner,attempt_id=att-{i:012d},note=dead-network"
    rows.append(f"2026-07-15T00:00:0{i}Z\tdone\t/repo\t/wt\tstage-r{i}\t{pipe}\n")
   local.write_text("".join(rows),encoding="utf-8")
   self.assertEqual(D.reconcile_local_registry(global_jobs,local),(0,6))
   self.assertEqual(global_jobs.read_text(encoding="utf-8"),"")
 def test_current_reconcile_is_idempotent(self):
  with tempfile.TemporaryDirectory() as td:
   root=Path(td); local=root/"local.log"; global_jobs=root/"global.log"
   rows=[]
   for i in range(2):
    attempt=f"att-current{i:05d}"
    pipe=f"{CURRENT},route_id=rt-1,route_node=plan,parent=owner,attempt_id={attempt},note=dead-network"
    rows.append(f"2026-07-15T00:00:0{i}Z\tdone\t/repo\t/wt\tstage-r{i}\t{pipe}\n")
   local.write_text("".join(rows),encoding="utf-8")
   self.assertEqual(D.reconcile_local_registry(global_jobs,local),(2,0))
   self.assertEqual(D.reconcile_local_registry(global_jobs,local),(0,0))
   copied=global_jobs.read_text(encoding="utf-8").splitlines()
   self.assertEqual(len(copied),2)
   self.assertTrue(all("reconciled_from=" in row for row in copied))

 def test_parent_sandbox_table_matches_what_the_wrappers_export(self):
  # WRAPPER_PARENT_SANDBOXES is a copy of literals owned by the adapters. It
  # used to gate only the probe, so drift was cheap; it now also gates route
  # compile, where a stale copy would reject correctly probed evidence.
  import re
  root=P.parent.parent
  for harness in D.WRAPPER_PARENT_HARNESSES:
   source=(root/"adapters"/harness/"bin"/"dispatch-headless.py").read_text(encoding="utf-8")
   # The wrapper passes its value to the shared worker environment
   # (dispatch_headless_main.worker_environment), which exports it.
   export=re.search(r'\bcurrent_sandbox=([^,\n]+)',source)
   self.assertIsNotNone(export,harness)
   value=export.group(1).strip()
   with self.subTest(harness=harness):
    if value.startswith('"'):
     self.assertEqual(set(D.WRAPPER_PARENT_SANDBOXES[harness]),{value.strip('"')})
    else:
     # codex resolves dynamically: the --sandbox choices plus the nested
     # danger-full-access downgrade in effective_runtime_sandbox().
     choices=re.search(r'"--sandbox",\s*\n\s*choices=\(([^)]*)\)',source)
     self.assertIsNotNone(choices,harness)
     labels=set(re.findall(r'"([a-z-]+)"',choices.group(1)))
     body=source.split("def effective_runtime_sandbox",1)[1].split("\ndef ",1)[0]
     labels |= set(re.findall(r'return\s+"([a-z-]+)"',body))
     self.assertEqual(set(D.WRAPPER_PARENT_SANDBOXES[harness]),labels)

 def test_depth2_parent_transport_must_be_registered_headless(self):
  # The depth-2 parent is the depth-1 owner; `interactive` is canonical
  # vocabulary for the depth-0 caller and a contradiction at this call site.
  with self.assertRaises(D.DispatchContractError) as caught:
   D.validate_nested_eligibility(dispatch_depth=2,action="start",parent_harness="claude",
    parent_transport="interactive",parent_sandbox="adapter-default",child_harness="claude",
    launch_authority="conductor",status="supported",source="fixture")
  self.assertEqual(caught.exception.reason,"parent-transport-not-registered-headless")
  D.validate_nested_eligibility(dispatch_depth=1,action="start",parent_harness="claude",
   parent_transport="interactive",parent_sandbox="adapter-default",child_harness="claude",
   launch_authority="conductor",status="supported",source="fixture")

 # A-P1. The leader leaves a tagged descendant in its own session, so the
 # recorded process group empties while the attempt is still running. The
 # asserts on _attempt_process_quiescence_impl are the point: they pin that this
 # fixture is red without the seam and green with it, permanently.
 def test_escaped_attempt_descendant_refuses_a_false_quiescent_verdict(self):
  attempt=unique_attempt_id("att-escaped-descendant-fixture")
  script=("import os,subprocess,sys\n"
          "env=dict(os.environ,AGENT_DISPATCH_ATTEMPT_ID=sys.argv[1])\n"
          "subprocess.Popen([sys.executable,'-c','import time; time.sleep(30)'],\n"
          "                 env=env,start_new_session=True)\n")
  proc=subprocess.Popen([sys.executable,"-c",script,attempt],start_new_session=True)
  identity=dict(D.process_launch_identity(proc.pid),attempt_id=attempt)
  proc.wait(timeout=10)
  probe=None
  for _ in range(50):
   probe=D.attempt_tagged_descendants(identity)
   if probe.state=="populated":break
   time.sleep(0.1)
  try:
   self.assertEqual(probe.state,"populated",probe.reason)
   # Without the repair the recorded group is empty and this reads as done.
   with controlled_metadata_scope(identity):
    self.assertEqual(D._attempt_process_quiescence_impl(identity).state,"quiescent")
   verdict=D.attempt_process_quiescence(identity)
   self.assertEqual((verdict.state,verdict.reason),
                    ("live","attempt-descendant-live"))
   self.assertEqual(verdict.pid,probe.members[0][0])
  finally:
   reap(attempt)

 # SD-OPEN-47 (H7-b): the recorded parent leader is an ancestor of the child,
 # never its descendant. Even a mis-tagged owner process must not keep the
 # child's row alive for as long as the owner lives.
 def test_sd_open_47_parent_leader_pid_is_never_a_descendant_of_its_child(self):
  attempt=unique_attempt_id("att-child-of-owner-fixture")
  owner=subprocess.Popen([sys.executable,"-c","import time; time.sleep(30)"],
                         env=dict(os.environ,AGENT_DISPATCH_ATTEMPT_ID=attempt),
                         start_new_session=True)
  self.addCleanup(lambda:(owner.kill(),owner.wait(timeout=5)))
  child=subprocess.Popen([sys.executable,"-c","pass"],start_new_session=True)
  identity=dict(D.process_launch_identity(child.pid),attempt_id=attempt)
  child.wait(timeout=10)
  probe=None
  for _ in range(50):
   probe=D.attempt_tagged_descendants(identity)
   if probe.state=="populated":break
   time.sleep(0.1)
  self.assertEqual(probe.state,"populated",probe.reason)
  self.assertEqual([pid for pid,_s,_st in probe.members],[owner.pid])
  owner_start=D.process_start_ticks(owner.pid)
  excluded=dict(identity,parent_pid=str(owner.pid),parent_pid_start=owner_start)
  with controlled_metadata_scope(excluded):
   self.assertEqual(D.attempt_tagged_descendants(excluded).state,"empty")
   self.assertEqual(D.attempt_process_quiescence(excluded).state,"quiescent")
  # review finding 2: a pid number alone is not an identity -- a reused or
  # mismatched start keeps the tagged process as a descendant
  stale=dict(identity,parent_pid=str(owner.pid),parent_pid_start="1")
  self.assertEqual(D.attempt_tagged_descendants(stale).state,"populated")
  number_only=dict(identity,parent_pid=str(owner.pid))
  self.assertEqual(D.attempt_tagged_descendants(number_only).state,"populated")
  # a host-namespace number is comparable only for a host-visible parent in the observer namespace
  host=dict(identity,parent_pid_host=str(owner.pid),parent_pid_host_start=owner_start,
            parent_pid_scope="host-visible")
  with controlled_metadata_scope(host):
   self.assertEqual(D.attempt_tagged_descendants(host).state,"empty")
  foreign=dict(host,pid_ns="pid:[1]")
  self.assertEqual(D.attempt_tagged_descendants(foreign).state,"populated")

 # SD-OPEN-47 (H7): a sidecar-sealed residue receipt names the survivors as
 # leftovers of a finished worker; they never veto quiescence again.
 def test_historical_residue_receipt_does_not_lift_live_descendant_veto(self):
  attempt=unique_attempt_id("att-residue-receipt-fixture")
  residue=subprocess.Popen([sys.executable,"-c","import time; time.sleep(30)"],
                           env=dict(os.environ,AGENT_DISPATCH_ATTEMPT_ID=attempt),
                           start_new_session=True)
  self.addCleanup(lambda:(residue.kill(),residue.wait(timeout=5)))
  leader=subprocess.Popen([sys.executable,"-c","pass"],start_new_session=True)
  identity=dict(D.process_launch_identity(leader.pid),attempt_id=attempt,
                launch_lifecycle="detached")
  leader.wait(timeout=10)
  for _ in range(50):
   if D.attempt_tagged_descendants(identity).state=="populated":break
   time.sleep(0.1)
  self.assertEqual(D.attempt_process_quiescence(identity).reason,
                   "attempt-descendant-live")
  ns=identity["pid_observer_ns"]
  sealed=dict(identity,launch_outcome="governed-process-group-drained",
              group_reap_proof=D.GROUP_REAP_PROOF,group_reap_pgid=identity["pgid"],
              attempt_descendant_proof=D.ATTEMPT_DESCENDANT_RESIDUE_PROOF,
              attempt_descendant_observer_ns=ns,
              attempt_descendant_residue=f"{residue.pid}:1",
              attempt_descendant_residue_basis="terminal-envelope")
  self.assertTrue(D.tagged_residue_receipt(sealed))
  self.assertEqual(D.post_exit_receipt_reason(sealed),"")
  self.assertEqual(D.attempt_process_quiescence(sealed).state,"live")
  self.assertEqual(D.attempt_process_quiescence(sealed,terminal_receipt=True).state,"live")
  artifact=dict(sealed,post_exit_receipt_substitute=D.ARTIFACT_PROOF_RECEIPT,
                artifact_proof_sha256="a"*64,artifact_proof_verdict="PASS",
                artifact_proof_observer_ns=ns)
  self.assertTrue(D._artifact_proof_receipt(artifact))
  self.assertEqual(D.attempt_process_quiescence(artifact,terminal_receipt=True).state,"live")
  # The empty proof is still the only other accepted descendant proof.
  bogus=dict(sealed,attempt_descendant_proof="attempt-tagged-anything-v1")
  self.assertFalse(D.tagged_residue_receipt(bogus))
  self.assertEqual(D.attempt_process_quiescence(bogus).reason,"attempt-descendant-live")
  unbased=dict(sealed,attempt_descendant_residue_basis="")
  self.assertFalse(D.tagged_residue_receipt(unbased))
  residue.terminate();residue.wait(timeout=5)
  with controlled_metadata_scope(artifact):
   self.assertEqual(D.attempt_process_quiescence(artifact,terminal_receipt=True).state,"quiescent")

 # A-N1. A confirmed death still advances, with its original reason intact.
 def test_confirmed_death_without_tagged_processes_stays_quiescent(self):
  proc=subprocess.Popen([sys.executable,"-c","import time; time.sleep(30)"],
                        start_new_session=True)
  identity=dict(D.process_launch_identity(proc.pid),
                attempt_id="att-confirmed-death-fixture")
  proc.terminate();proc.wait(timeout=5)
  with controlled_metadata_scope(identity):
   self.assertEqual(D.attempt_tagged_descendants(identity).state,"empty")
   verdict=D.attempt_process_quiescence(identity)
   self.assertEqual(verdict.state,"quiescent")
   self.assertEqual(verdict.reason,
                    D._attempt_process_quiescence_impl(identity).reason)

 # A-N2 is test_process_group_descendant_keeps_attempt_live_after_leader_exit:
 # a survivor inside the recorded group is already `live`, so it never reaches
 # the post-processing seam at all. Left where it is rather than duplicated.

 # A-N3. An empty scan is only evidence of absence in the namespace that could
 # have seen the process. A reap receipt recorded elsewhere remains unusable in
 # ordinary liveness queries; only an exact terminal readiness gate may consume
 # a complete receipt that includes the launcher's tagged-descendant proof.
 def test_empty_scan_from_a_foreign_namespace_is_unverifiable(self):
  pid=str(os.getpid())
  receipt={
   "pid":pid,"pgid":pid,"pid_start":D.process_start_ticks(os.getpid()),
   "pid_ns":"pid:[foreign]","pid_observer_ns":"pid:[foreign]",
   "launch_lifecycle":"foreground-scoped",
   "launch_outcome":"governed-process-reaped",
   "group_reap_proof":D.GROUP_REAP_PROOF,"group_reap_pgid":pid,
   "attempt_id":"att-foreign-namespace-fixture",
  }
  self.assertEqual(D._attempt_process_quiescence_impl(receipt).state,"quiescent")
  probe=D.attempt_tagged_descendants(receipt)
  self.assertEqual((probe.state,probe.reason),
                   ("unverifiable","observer-namespace-mismatch"))
  verdict=D.attempt_process_quiescence(receipt)
  self.assertEqual((verdict.state,verdict.reason),
                   ("unverifiable","attempt-descendant-unverifiable"))
  terminal=D.attempt_process_quiescence(receipt,terminal_receipt=True)
  self.assertEqual((terminal.state,terminal.reason),
                   ("quiescent","governed-process-group-reaped"))
  # A canonical terminal registry row is itself the exact terminal gate. Its
  # complete post-exit receipt must survive the observer namespace exit rather
  # than being revived by a stale summary/UI heartbeat.
  observed=D.observed_attempt_liveness("done",receipt)
  self.assertEqual((observed.state,observed.process_state),
                   ("terminal","quiescent"))
  self.assertEqual(observed.process_reason,"governed-process-group-reaped")
  still_open=D.observed_attempt_liveness("open",receipt)
  self.assertEqual((still_open.state,still_open.process_state),
                   ("unverifiable","unverifiable"))
  # An equivalent receipt observed from its own namespace keeps its verdict, so
  # the seam did not break the ordinary foreground-reap path.
  proc=subprocess.Popen([sys.executable,"-c","import time; time.sleep(30)"],
                        start_new_session=True)
  reaped=str(proc.pid)
  start=D.process_start_ticks(proc.pid)
  proc.terminate();proc.wait(timeout=5)
  here=D.process_namespace_identity()
  local=dict(receipt,pid=reaped,pgid=reaped,pid_start=start,
             group_reap_pgid=reaped,pid_ns=here,pid_observer_ns=here)
  with controlled_metadata_scope(local):
   self.assertEqual(D.attempt_tagged_descendants(local).state,"empty")
   self.assertEqual(D.attempt_process_quiescence(local).state,"quiescent")

 # Whether an empty scan proves absence is a different question from whether a
 # recorded PID number means anything here, and the two must not be conflated:
 # a namespace-local row is unreadable by PID yet fully scannable from the
 # namespace that watched it launch.
 def test_scan_authority_is_not_pid_identity_authority(self):
  here=D.process_namespace_identity()
  ghost={"pid":"7","pid_start":"1","pid_scope":"namespace-local",
         "pid_ns":"pid:[inner]","pid_observer_ns":here}
  self.assertFalse(D.local_identity_namespace_authority(ghost))
  self.assertTrue(D.attempt_scan_namespace_authority(ghost))
  # Proven procfs-root observation sees every descendant, whoever recorded it.
  outer=dict(ghost,pid_observer_ns="pid:[inner]",pid_host="7",
             pid_host_ns=here,pid_host_proof=D.PID_HOST_NAMESPACE_PROOF)
  self.assertTrue(D.attempt_scan_namespace_authority(outer))
  # A sibling namespace's empty scan is invisibility, not absence.
  self.assertFalse(D.attempt_scan_namespace_authority(
   dict(ghost,pid_observer_ns="pid:[elsewhere]")))
  # Rows predating the observer field stay readable if they were host-visible.
  self.assertTrue(D.attempt_scan_namespace_authority({"pid":"7"}))
  self.assertFalse(D.attempt_scan_namespace_authority(
   {"pid":"7","pid_scope":"namespace-local"}))

 def sibling_gate_case(self,td,note,sibling_metadata,attempt="att-gate-newcomer",
                       status="done"):
  """Run completion_marker_gate for a node whose only sibling row is `note`."""
  route={"dispatch_contract_version":3,"route_id":"rt-sibling-gate",
         "nodes":[{"id":"execute","depends_on":[]}]}
  path=Path(td)/"route.json"; path.write_text(json.dumps(route),encoding="utf-8")
  pipe=",".join(f"{k}={v}" for k,v in {
   **{"route_id":"rt-sibling-gate","route_node":"execute","note":note},
   **sibling_metadata}.items())
  lines=[f"2026-08-07T00:00:00Z\t{status}\t/repo\t/wt\texecute\t{pipe}"]
  # The newcomer's own claimed row is already in the registry when the gate
  # runs at launch, and it has no pid yet -- it must not block itself.
  lines.append(
   "2026-08-07T00:00:01Z\topen\t/repo\t/wt\texecute\t"
   f"route_id=rt-sibling-gate,route_node=execute,attempt_id={attempt}")
  jobs=Path(td)/"jobs.log";jobs.write_text("\n".join(lines)+"\n")
  with controlled_process_scope(jobs):
   D.completion_marker_gate(str(path),"execute","start",Path(td),jobs,
                            registry_lines=lines,attempt_id=attempt)

 # A launch asks this gate several times and the registry holds other routes' rows by the ten
 # thousand: only rows carrying the route's id are parsed.
 def test_sibling_gate_parses_only_the_routes_own_rows(self):
  import dispatch_contract_gates as gates
  lines=["2026-08-07T00:00:00Z\tdone\t/repo\t/wt\texecute\t"
         f"route_id=rt-other-{n},route_node=execute,attempt_id=att-other-{n}" for n in range(500)]
  lines.append("2026-08-07T00:00:00Z\topen\t/repo\t/wt\texecute\t"
               "route_id=rt-sibling-gate,route_node=plan,attempt_id=att-own-plan")
  with mock.patch.object(gates,"parse_registry_metadata",wraps=gates.parse_registry_metadata) as parse:
   gates._sibling_attempt_gate({"route_id":"rt-sibling-gate"},"execute",Path("/unused"),
                               registry_lines=lines,attempt_id="att-own-new")
  self.assertEqual(parse.call_count,1)

 # A-P2. A sibling attempt whose row was closed by a false death verdict, but
 # whose tagged descendant is still running, stops the launch before any spawn.
 def test_live_sibling_attempt_blocks_the_node_before_any_spawn(self):
  attempt=unique_attempt_id("att-live-sibling-fixture")
  script=("import os,subprocess,sys\n"
          "env=dict(os.environ,AGENT_DISPATCH_ATTEMPT_ID=sys.argv[1])\n"
          "subprocess.Popen([sys.executable,'-c','import time; time.sleep(30)'],\n"
          "                 env=env,start_new_session=True)\n")
  proc=subprocess.Popen([sys.executable,"-c",script,attempt],start_new_session=True)
  sibling=dict(D.process_launch_identity(proc.pid),attempt_id=attempt)
  proc.wait(timeout=10)
  probe=None
  for _ in range(50):
   probe=D.attempt_tagged_descendants(sibling)
   if probe.state=="populated":break
   time.sleep(0.1)
  try:
   self.assertEqual(probe.state,"populated",probe.reason)
   with tempfile.TemporaryDirectory() as td:
    with self.assertRaises(D.DispatchContractError) as caught:
     self.sibling_gate_case(td,"dead-worker-fail",sibling)
   self.assertEqual(caught.exception.reason,"prior-attempt-still-live")
   self.assertIn(attempt,caught.exception.detail)
   # The one exit code every caller maps to "nothing spawned, waiting may help".
   self.assertIn("prior-attempt-still-live",D.PRELAUNCH_PROCESS_BLOCK_REASONS)
  finally:
   reap(attempt)

 # A-N4/A-N5. An ordinary retry follows a sibling that really did stop, whether
 # it was cooled off for capacity or gave up on its own. This is the control
 # that proves the gate does not wedge the pipeline.
 def test_quiescent_sibling_never_blocks_an_ordinary_retry(self):
  proc=subprocess.Popen([sys.executable,"-c","import time; time.sleep(30)"],
                        start_new_session=True)
  sibling=dict(D.process_launch_identity(proc.pid),
               attempt_id="att-quiescent-sibling-fixture")
  proc.terminate();proc.wait(timeout=5)
  self.assertIsNotNone(proc.returncode)
  for note in ("dead-capacity","dead-no-progress","dead-worker-fail"):
   with tempfile.TemporaryDirectory() as td:
    self.sibling_gate_case(td,note,sibling)

 def test_terminal_foreign_namespace_receipt_allows_successor_and_retry(self):
  pid=str(os.getpid())
  receipt={
   "pid":pid,"pgid":pid,"pid_start":D.process_start_ticks(os.getpid()),
   "pid_ns":"pid:[extinct]","pid_observer_ns":"pid:[extinct]",
   "launch_lifecycle":"foreground-scoped",
   "launch_outcome":"governed-process-reaped",
   "group_reap_proof":D.GROUP_REAP_PROOF,"group_reap_pgid":pid,
   "attempt_descendant_proof":"attempt-tagged-empty-v1",
   "attempt_descendant_observer_ns":"pid:[extinct]",
  }
  for predecessor_harness,successor_harness in (
      ("claude","codex"),("codex","claude")):
   with self.subTest(
       predecessor=predecessor_harness,successor=successor_harness), \
       tempfile.TemporaryDirectory() as td:
    base=Path(td)
    route_id=f"rt-58b1f678fad8f3f8-{predecessor_harness}-{successor_harness}"
    predecessor_receipt=dict(receipt)
    if predecessor_harness == "claude":
     predecessor_receipt.update(
      launch_lifecycle="detached",
      launch_outcome="governed-process-group-drained",
     )
    route={
     "dispatch_contract_version":3,"route_id":route_id,
     "nodes":[
      {"id":"plan","depends_on":[],"harness_affinity":predecessor_harness},
      {"id":"execute","depends_on":["plan"],
       "harness_affinity":successor_harness},
     ],
    }
    route_path=base/"route.json"
    route_path.write_text(json.dumps(route),encoding="utf-8")
    marker_dir=base/".dispatch"/"completion"/route_id
    marker_dir.mkdir(parents=True)
    (marker_dir/"plan.json").write_text(json.dumps({
     "attempt_id":"att-terminal-predecessor","registered_worker":True,
    }),encoding="utf-8")
    pipe=",".join(f"{key}={value}" for key,value in {
     **{"route_id":route_id,"route_node":"plan",
        "attempt_id":"att-terminal-predecessor","note":"completed-marker",
        "harness":predecessor_harness},
     **predecessor_receipt,
    }.items())
    rows=[
     "2026-08-09T00:00:00Z\tdone\t/repo\t/wt\tplan\t"
     f"{CURRENT},{pipe}"
    ]
    with patch_split(D,"completion_marker_is_current",return_value=True):
     D.completion_marker_gate(
      str(route_path),"execute","start",base,base/"jobs.log",
      registry_lines=rows,attempt_id="att-successor-new",
     )

  sibling=dict(receipt,attempt_id="att-terminal-sibling")
  with tempfile.TemporaryDirectory() as td:
   self.sibling_gate_case(td,"completed-marker",sibling)
  with tempfile.TemporaryDirectory() as td:
   with self.assertRaises(D.DispatchContractError) as caught:
    self.sibling_gate_case(td,"completed-marker",sibling,status="open")
  self.assertEqual(caught.exception.reason,"prior-attempt-unverifiable")

 # -- SD-129 defect M: a gated node cannot start until a person released it -----
 def _gated_route(self,base,route_id="rt-gate-fence00001"):
  """`frame -> plan` with `frame-review` bound at plan's entry, frame's marker
  present, so only the human gate decides whether plan may start."""
  route={"dispatch_contract_version":3,"route_id":route_id,
         "route_hash":"sha256:"+"9"*64,"registry_digest":"sha256:"+"a"*64,
         "human_gates":["frame-review"],
         "human_gate_bindings":[{"gate":"frame-review","node":"plan","position":"entry"}],
         "nodes":[{"id":"frame","depends_on":[],"kind":"pipeline-stage",
                   "completion_gate":"code-frame","dispatch_depth":2,
                   "continuation":{"kind":"human-gate","gate":"frame-review"}},
                  {"id":"plan","depends_on":["frame"],"kind":"pipeline-stage",
                   "completion_gate":"code-plan","dispatch_depth":2}]}
  path=base/"route.json"; path.write_text(json.dumps(route),encoding="utf-8")
  marker_dir=base/".dispatch"/"completion"/route_id
  marker_dir.mkdir(parents=True,exist_ok=True)
  (marker_dir/"frame.json").write_text(json.dumps({"attempt_id":"att-frame",
   "registered_worker":True}),encoding="utf-8")
  return route,path

 def _fence_start(self,base,path,node="plan"):
  jobs=base/"jobs.log"
  jobs.write_text("",encoding="utf-8")
  ready=D.AttemptReadiness("ready","fixture-ready","att-frame")
  with patch_split(D,"completion_marker_is_current",return_value=True), \
       patch_split(D,"completion_attempt_readiness",return_value=ready), \
       patch_split(D,"_sibling_attempt_gate"):
   D.completion_marker_gate(str(path),node,"start",base,jobs,
                            registry_lines=[],attempt_id="att-plan-new")

 def test_launch_gate_names_the_resource_step_not_revise(self):
  with tempfile.TemporaryDirectory() as td:
   base=Path(td)
   route={"dispatch_contract_version":3,"route_id":"rt-resource-gate0001",
          "route_hash":"sha256:"+"9"*64,"registry_digest":"sha256:"+"a"*64,
          "nodes":[{"id":"host-run","depends_on":[],"kind":"resource-runner",
                    "completion_gate":"resource-exit","continuation":{"kind":"supervised"}},
                   {"id":"impl-review","depends_on":["host-run"],"kind":"review-worker",
                    "completion_gate":"code-impl-review","dispatch_depth":2}]}
   path=base/"route.json"; path.write_text(json.dumps(route),encoding="utf-8")
   marker_dir=base/".dispatch"/"completion"/route["route_id"]
   marker_dir.mkdir(parents=True,exist_ok=True)
   (marker_dir/"host-run.json").write_text(json.dumps({"attempt_id":None,"registered_worker":False}),
                                           encoding="utf-8")
   jobs=base/"jobs.log"; jobs.write_text("",encoding="utf-8")
   expected={D.RESOURCE_STAGE_UNOBSERVABLE:"can be read again",
             D.RESOURCE_STAGE_UNSETTLED:"continue resource stage host-run",
             "completion-marker-missing":"missing or malformed"}
   for reason,step in expected.items():
    currency=D.GateCurrency("resource-stage-not-current",reason)
    with patch_split(D,"completion_marker_is_current",return_value=False), \
         patch_split(D,"gate_currency",return_value=currency), \
         patch_split(D,"_sibling_attempt_gate"):
     with self.assertRaises(D.DispatchContractError) as caught:
      D.completion_marker_gate(str(path),"impl-review","start",base,jobs,
                               registry_lines=[],attempt_id="att-review-new")
    self.assertEqual((caught.exception.reason,caught.exception.detail),
                     ("completion-marker-missing","host-run"))
    self.assertIn(step,caught.exception.next_action)
    self.assertNotIn("revise",caught.exception.next_action)

 def test_resource_predecessor_without_marker_gets_resource_guidance(self):
  with tempfile.TemporaryDirectory() as td:
   base=Path(td)
   route={"dispatch_contract_version":3,"route_id":"rt-resource-gate0002",
          "route_hash":"sha256:"+"9"*64,"registry_digest":"sha256:"+"a"*64,
          "nodes":[{"id":"host-run","depends_on":[],"kind":"resource-runner",
                    "completion_gate":"resource-exit","continuation":{"kind":"supervised"}},
                   {"id":"impl-review","depends_on":["host-run"],"kind":"review-worker",
                    "completion_gate":"code-impl-review","dispatch_depth":2}]}
   path=base/"route.json"; path.write_text(json.dumps(route),encoding="utf-8")
   jobs=base/"jobs.log"; jobs.write_text("",encoding="utf-8")
   with patch_split(D,"_sibling_attempt_gate"):
    with self.assertRaises(D.DispatchContractError) as caught:
     D.completion_marker_gate(str(path),"impl-review","start",base,jobs,
                              registry_lines=[],attempt_id="att-review-new")
   self.assertEqual(caught.exception.reason,"completion-marker-missing")
   self.assertIn("continue resource stage host-run",caught.exception.next_action)
   self.assertNotIn("wait for node",caught.exception.next_action)

 def test_not_current_predecessor_gets_the_same_human_step_as_missing(self):
  # A predecessor marker that stands but is not current (either the generic
  # not-current fallthrough or resource-stage-not-current) names the same
  # human-run step as the no-marker case, instead of a bare wait.
  with tempfile.TemporaryDirectory() as td:
   base=Path(td)
   route={"dispatch_contract_version":3,"route_id":"rt-resource-gate0003",
          "route_hash":"sha256:"+"9"*64,"registry_digest":"sha256:"+"a"*64,
          "nodes":[{"id":"host-run","depends_on":[],"kind":"resource-runner",
                    "completion_gate":"resource-exit","continuation":{"kind":"supervised"}},
                   {"id":"impl-review","depends_on":["host-run"],"kind":"review-worker",
                    "completion_gate":"code-impl-review","dispatch_depth":2}]}
   path=base/"route.json"; path.write_text(json.dumps(route),encoding="utf-8")
   marker_dir=base/".dispatch"/"completion"/route["route_id"]
   marker_dir.mkdir(parents=True,exist_ok=True)
   (marker_dir/"host-run.json").write_text(json.dumps({"attempt_id":None,"registered_worker":False}),
                                           encoding="utf-8")
   jobs=base/"jobs.log"; jobs.write_text("",encoding="utf-8")
   for currency in (D.GateCurrency("evidence-changed","fixture"),
                    D.GateCurrency("resource-stage-not-current",D.RESOURCE_STAGE_UNSETTLED)):
    with patch_split(D,"completion_marker_is_current",return_value=False), \
         patch_split(D,"gate_currency",return_value=currency), \
         patch_split(D,"_sibling_attempt_gate"):
     with self.assertRaises(D.DispatchContractError) as caught:
      D.completion_marker_gate(str(path),"impl-review","start",base,jobs,
                               registry_lines=[],attempt_id="att-review-new")
    self.assertIn("has no start command yet",caught.exception.next_action)
    self.assertNotIn("wait for node",caught.exception.next_action)

 def _gate_ledger(self,base,route):
  import workflow_state as WS
  return WS.WorkflowLedger(route["route_id"],route["route_hash"],root=base/"workflow")

 def test_a_gated_node_never_raised_is_refused_before_spawn(self):
  with tempfile.TemporaryDirectory() as td:
   base=Path(td); route,path=self._gated_route(base)
   with mock.patch.dict(os.environ,{"AGENT_WORKFLOW_ROOT":str(base/"workflow")}):
    with self.assertRaises(D.DispatchContractError) as caught:
     self._fence_start(base,path)
    self.assertEqual(caught.exception.reason,"human-gate-not-raised")
    self.assertIn("frame-review",caught.exception.detail)
    # the gated predecessor itself is not fenced by its own successor's gate
    self._fence_start(base,path,node="frame")

 def test_a_missing_explicit_jobs_authority_is_refused_before_spawn(self):
  with tempfile.TemporaryDirectory() as td:
   base=Path(td); _route,path=self._gated_route(base)
   ready=D.AttemptReadiness("ready","fixture-ready","att-frame")
   with patch_split(D,"completion_marker_is_current",return_value=True), \
        patch_split(D,"completion_attempt_readiness",return_value=ready), \
        patch_split(D,"_sibling_attempt_gate"):
    with self.assertRaises(D.DispatchContractError) as caught:
     D.completion_marker_gate(
      str(path),"plan","start",base,base/"missing"/"jobs.log",
      registry_lines=[],attempt_id="att-plan-new",
     )
   self.assertEqual(caught.exception.reason,"workflow-ledger-authority-invalid")
   self.assertIn("jobs-authority-invalid:explicit-jobs:missing",caught.exception.detail)
   self.assertFalse((base/"missing"/"workflow").exists())

 def test_a_raised_unreleased_gate_refuses_the_start(self):
  with tempfile.TemporaryDirectory() as td:
   base=Path(td); route,path=self._gated_route(base)
   with mock.patch.dict(os.environ,{"AGENT_WORKFLOW_ROOT":str(base/"workflow")}):
    ledger=self._gate_ledger(base,route)
    with ledger.lock():
     ledger.set_workflow_state("READY",evidence={},actor="fixture")
     ledger.set_workflow_state("BLOCKED_HUMAN_GATE",
      evidence={"gate":"frame-review","artifact":"shards/frame/interview.json"},actor="gate")
    with self.assertRaises(D.DispatchContractError) as caught:
     self._fence_start(base,path)
    self.assertEqual(caught.exception.reason,"human-gate-unreleased")
    self.assertIn("blocked",caught.exception.detail)

 def test_a_released_gate_opens_the_start_and_revise_or_stop_keeps_it_shut(self):
  for decision,opens in (("proceed",True),("revise",False),("stop",False)):
   with self.subTest(decision=decision), tempfile.TemporaryDirectory() as td:
    base=Path(td); route,path=self._gated_route(base)
    with mock.patch.dict(os.environ,{"AGENT_WORKFLOW_ROOT":str(base/"workflow")}):
     ledger=self._gate_ledger(base,route)
     with ledger.lock():
      ledger.set_workflow_state("READY",evidence={},actor="fixture")
      ledger.set_workflow_state("BLOCKED_HUMAN_GATE",
       evidence={"gate":"frame-review","artifact":"a.json"},actor="gate")
      if decision=="stop":
       ledger.set_workflow_state("CANCELLED",evidence={"gate":"frame-review",
        "released_gate":"frame-review","released_by":"user","actor_kind":"user",
        "abandon_reason":"operator-decision"},actor="release")
      else:
       ledger.set_workflow_state("RUNNING",evidence={"released_gate":"frame-review",
        "released_by":"user","actor_kind":"user","decision":decision},actor="release")
     if opens:
      self._fence_start(base,path)
     else:
      with self.assertRaises(D.DispatchContractError) as caught:
       self._fence_start(base,path)
      self.assertEqual(caught.exception.reason,"human-gate-unreleased")
      self.assertIn(decision,caught.exception.detail)

 def test_the_fence_and_supervisor_share_explicit_jobs_across_ambient_roots(self):
  """Two actors with different ambient roots still read one explicit registry ledger."""
  with tempfile.TemporaryDirectory() as td:
   base=Path(td); route,path=self._gated_route(base)
   jobs=base/"explicit-state"/"jobs.log"; jobs.parent.mkdir(parents=True)
   jobs.write_text("",encoding="utf-8")
   with mock.patch.dict(os.environ,{"AGENT_WORKFLOW_ROOT":str(base/"raise-ambient")}):
    import workflow_state as WS
    ledger=WS.WorkflowLedger(route["route_id"],route["route_hash"],jobs=jobs)
    self.assertEqual(ledger.root,jobs.parent/"workflow"/route["route_id"])
    with ledger.lock():
     ledger.set_workflow_state("READY",evidence={},actor="fixture")
     ledger.set_workflow_state("BLOCKED_HUMAN_GATE",evidence={"gate":"frame-review"},actor="gate")
     ledger.set_workflow_state("RUNNING",evidence={"released_gate":"frame-review",
      "decision":"proceed","released_by":"user"},actor="release")
   with mock.patch.dict(os.environ,{"AGENT_WORKFLOW_ROOT":str(base/"release-ambient")}):
    ready=D.AttemptReadiness("ready","fixture-ready","att-frame")
    with patch_split(D,"completion_marker_is_current",return_value=True), \
         patch_split(D,"completion_attempt_readiness",return_value=ready), \
         patch_split(D,"_sibling_attempt_gate"):
     D.completion_marker_gate(str(path),"plan","start",base,jobs,
                              registry_lines=[],attempt_id="att-plan-new")
    foreign=WS.WorkflowLedger(route["route_id"],route["route_hash"],
                              root=base/"release-ambient")
    self.assertEqual(foreign.read_only_state()["workflow_state"],"CREATED")


 def _owner_operation_route(self):
  """`review` raises preview-disposition; `transaction` is the owner's own entry-bound operation."""
  return {"dispatch_contract_version":3,"route_id":"rt-owner-op0000001","route_hash":"sha256:"+"8"*64,
          "human_gates":["preview-disposition"],
          "human_gate_bindings":[{"gate":"preview-disposition","node":"transaction","position":"entry"}],
          "nodes":[{"id":"review","depends_on":[],"dispatch_depth":2,
                    "continuation":{"kind":"human-gate","gate":"preview-disposition"}},
                   {"id":"transaction","depends_on":["review"],"kind":"capability-owner",
                    "unit":"_kernel/owner","dispatch_depth":1,"terminal":True,
                    "write_scope":["target-artifact"]}]}

 def _gate_journal(self,base,route,*events):
  ledger=self._gate_ledger(base,route)
  ledger.journal_path.parent.mkdir(parents=True,exist_ok=True)
  with ledger.journal_path.open("a") as stream:
   for state,evidence in events:
    stream.write(json.dumps({"workflow_state":state,"evidence":evidence,"at":"2026-10-01T00:00:00Z"})+"\n")

 def test_the_owner_operation_fence_wants_a_persons_release_of_the_current_preview(self):
  """The same entry-fence rule the launch path uses, asked for the node the owner executes itself.

  With `release_proof` a `proceed` must also be a person's (not a registered owner's) and the
  released preview must be unchanged; without it the child-launch semantics are untouched."""
  import hashlib
  with tempfile.TemporaryDirectory() as td:
   base=Path(td); route=self._owner_operation_route(); node=route["nodes"][1]
   preview=base/"preview.md"; preview.write_text("the edit")
   digest=hashlib.sha256(preview.read_bytes()).hexdigest()
   raised=("BLOCKED_HUMAN_GATE",{"gate":"preview-disposition","artifact":str(preview),"artifact_sha256":digest})
   proceed=lambda actor:("RUNNING",{"released_gate":"preview-disposition","decision":"proceed","actor_kind":actor})
   jobs=base/"jobs.log"; jobs.write_text("")
   def verdict(**kw):
    try:
     D.human_gate_entry_fence(route,node,jobs=jobs,**kw)
    except D.DispatchContractError as exc:
     return exc.reason
    return "ok"
   with mock.patch.dict(os.environ,{"AGENT_WORKFLOW_ROOT":str(base/"workflow")}):
    self.assertEqual(verdict(release_proof=True),"human-gate-not-raised")
    self._gate_journal(base,route,raised)
    self.assertEqual(verdict(release_proof=True),"human-gate-unreleased")
    self._gate_journal(base,route,proceed("headless-owner"))
    self.assertEqual(verdict(),"ok")                      # launch semantics unchanged
    self.assertEqual(verdict(release_proof=True),"human-gate-unreleased")
    self._gate_journal(base,route,raised,proceed("user"))
    self.assertEqual(verdict(release_proof=True),"ok")
    preview.write_text("a different edit")
    with contextlib.redirect_stderr(io.StringIO()):
     self.assertEqual(verdict(release_proof=True),"ok")           # a changed preview is only reported, as everywhere else
     preview.unlink()
     self.assertEqual(verdict(release_proof=True),"ok")           # a preview that is gone is read as a changed one: only reported
    preview.write_text("the edit")
    self.assertEqual(verdict(release_proof=True),"ok")
    for decision,event in (("revise",("RUNNING",{"released_gate":"preview-disposition","decision":"revise","actor_kind":"user"})),
                           ("stop",("CANCELLED",{"gate":"preview-disposition","abandon_reason":"operator-decision","actor_kind":"user"}))):
     self._gate_journal(base,route,raised,event)
     self.assertEqual(verdict(release_proof=True),"human-gate-unreleased",decision)

 def test_the_local_owner_operation_predicate_is_the_route_modules_own(self):
  """Kept local so a write check never loads capability-route.py; it must not drift from the original."""
  module=D._route_module()
  base={"id":"transaction","kind":"capability-owner","unit":"_kernel/owner","dispatch_depth":1,"terminal":True}
  for change in ({},{"terminal":False},{"terminal":None},{"kind":"map-worker"},{"unit":"editorial/review"},
                 {"dispatch_depth":2},{"dispatch_depth":"1"},{"dispatch_depth":0}):
   node={**base,**change}
   self.assertEqual(D._owner_executed_node(node),module.owner_executed_terminal(node),change)
  self.assertTrue(D._owner_executed_node(base))

 def test_the_owner_operation_fence_ignores_nodes_and_gates_it_does_not_hold(self):
  with tempfile.TemporaryDirectory() as td:
   base=Path(td); route=self._owner_operation_route()
   jobs=base/"jobs.log"; jobs.write_text("")
   with mock.patch.dict(os.environ,{"AGENT_WORKFLOW_ROOT":str(base/"workflow")}):
    D.human_gate_entry_fence(route,route["nodes"][0],jobs=jobs,release_proof=True)   # the preview node itself
    route["human_gate_bindings"]=[]
    D.human_gate_entry_fence(route,route["nodes"][1],jobs=jobs,release_proof=True)   # no binding
    # frame-review on an owner-executed node (a quick one-shot) is settled before the owner launches
    route["human_gates"]=["frame-review"]
    route["human_gate_bindings"]=[{"gate":"frame-review","node":"transaction","position":"entry"}]
    route["nodes"][0]["continuation"]={"kind":"human-gate","gate":"frame-review"}
    D.owner_operation_fence(route,route["nodes"][1],jobs=jobs)
    self.assertEqual(D.owner_operation_gates(route),[])
    with self.assertRaises(D.DispatchContractError):
     D.human_gate_entry_fence(route,route["nodes"][1],jobs=jobs)          # the launch-side fence still asks
   route=self._owner_operation_route()
   with mock.patch.dict(os.environ,{"AGENT_WORKFLOW_ROOT":str(base/"workflow2")}):
    self.assertEqual([(n["id"],g) for n,g in D.owner_operation_gates(route)],[("transaction","preview-disposition")])
    with self.assertRaises(D.DispatchContractError) as caught:
     D.owner_operation_fence(route,route["nodes"][1],jobs=jobs)
    self.assertEqual(caught.exception.reason,"human-gate-not-raised")

 def test_a_binding_no_node_raises_is_not_fenced(self):
  """Historical routes may carry bindings that no node's continuation raises;
  the §0.4 card satisfies them, and no command in the harness could release
  them. Only a gate that some node
  raises (`continuation.kind == human-gate`) is fenced."""
  with tempfile.TemporaryDirectory() as td:
   base=Path(td); route,path=self._gated_route(base)
   route["human_gates"]=["intent-confirmation","frame-review"]
   route["human_gate_bindings"]=[{"gate":"intent-confirmation","node":"frame","position":"entry"},
                                 {"gate":"frame-review","node":"plan","position":"entry"}]
   path.write_text(json.dumps(route),encoding="utf-8")
   with mock.patch.dict(os.environ,{"AGENT_WORKFLOW_ROOT":str(base/"workflow")}):
    self._fence_start(base,path,node="frame")      # bound, never raised, not fenced
    with self.assertRaises(D.DispatchContractError) as caught:
     self._fence_start(base,path)                  # frame raises frame-review: fenced
    self.assertEqual(caught.exception.reason,"human-gate-not-raised")
    self.assertIn("ledger",caught.exception.detail)
    self.assertIn(route["route_id"],caught.exception.detail)
   # the same binding on a route whose frame does NOT continue into the gate
   route["nodes"][0]["continuation"]={"kind":"inline-next"}
   path.write_text(json.dumps(route),encoding="utf-8")
   with mock.patch.dict(os.environ,{"AGENT_WORKFLOW_ROOT":str(base/"workflow")}):
    self._fence_start(base,path)

 def test_the_fence_scope_against_the_real_topology(self):
  """review round 2, B1 residue / N4: table-driven over `capabilities/topologies.json`.
  Exactly the gates in FENCED_HUMAN_GATES fence their bound node; every other
  bound node of every other recipe starts, whether or not the topology declares
  a raising continuation for its gate."""
  registry=json.loads((Path(__file__).resolve().parents[1]/"capabilities"/"topologies.json").read_text(encoding="utf-8"))
  self.assertEqual(D.FENCED_HUMAN_GATES,frozenset({"frame-review","preview-disposition"}))
  seen=[]
  for recipe in registry["recipes"]:
   bindings=recipe.get("human_gate_bindings") or []
   nodes=(recipe.get("standard_plus") or {}).get("nodes") or []
   if not bindings or not nodes: continue
   for binding in bindings:
    if (binding.get("position") or "entry")!="entry": continue
    with tempfile.TemporaryDirectory() as td:
     base=Path(td)
     route={"dispatch_contract_version":3,"route_id":"rt-topo-"+recipe["capability"][-8:],
            "route_hash":"sha256:"+"b"*64,"registry_digest":"sha256:"+"c"*64,
            "human_gates":recipe.get("human_gates") or [],"human_gate_bindings":bindings,
            "nodes":[{k:v for k,v in n.items()} for n in nodes]}
     path=base/"route.json"; path.write_text(json.dumps(route),encoding="utf-8")
     marker_dir=base/".dispatch"/"completion"/route["route_id"]; marker_dir.mkdir(parents=True)
     (base/"jobs.log").write_text("",encoding="utf-8")
     for n in nodes:
      (marker_dir/f"{n['id']}.json").write_text(json.dumps({"attempt_id":"att-"+n["id"],"registered_worker":True}),encoding="utf-8")
     ready=D.AttemptReadiness("ready","fixture-ready","att-dep")
     with mock.patch.dict(os.environ,{"AGENT_WORKFLOW_ROOT":str(base/"workflow")}), \
          patch_split(D,"completion_marker_is_current",return_value=True), \
          patch_split(D,"completion_attempt_readiness",return_value=ready), \
          patch_split(D,"_sibling_attempt_gate"), \
          patch_split(D,"_frame_pair_attempt_gate"), \
          patch_split(D,"_auxiliary_arbitration_gate"):
      try:
       D.completion_marker_gate(str(path),binding["node"],"start",base,base/"jobs.log",
                                registry_lines=[],attempt_id="att-new")
       verdict="started"
      except D.DispatchContractError as exc:
       verdict=exc.reason
     seen.append((recipe["capability"],binding["gate"],binding["node"],verdict))
  fenced=[row for row in seen if row[3]!="started"]
  # `frame-review` is a universal gate now: every autopilot recipe that has a
  # frame pair binds it to the entry of its first work node, and each of those
  # bound nodes must be fenced. The rule is unchanged -- exactly the gates in
  # FENCED_HUMAN_GATES fence, and nothing else does.
  self.assertEqual(fenced,[
   ("autopilot-code","frame-review","plan","human-gate-not-raised"),
   ("autopilot-design","frame-review","refs","human-gate-not-raised"),
   ("autopilot-draft","frame-review","material-strategy","human-gate-not-raised"),
   ("autopilot-refine","frame-review","review","human-gate-not-raised"),
   # refine's preview approval before the transaction applies an edit
   # (user decision 2026-09-10: an approval, not a direction, so not absorbed)
   ("autopilot-refine","preview-disposition","transaction","human-gate-not-raised"),
   ("autopilot-spec","frame-review","research","human-gate-not-raised"),
   # the framed route (SD-164) binds the same gate at the entry of its model-less terminal,
   # so the decision cannot be settled before the person has answered
   ("route-frame","frame-review","route-decision","human-gate-not-raised"),
  ],seen)
  self.assertEqual({row[1] for row in fenced},set(D.FENCED_HUMAN_GATES))
  self.assertGreaterEqual(len(seen),5)

 def test_an_old_generation_route_keeps_its_own_gate_and_is_never_retro_fitted(self):
  """W5 gate absorption: `autopilot-{design,draft,refine,spec}` retired their own
  direction gates (`direction-confirmation`, `user-refine-disposition`,
  `preview-disposition`, `intent-confirmation`) in favour of the one universal
  `frame-review` raised by the frame legs. Routes compiled BEFORE that change
  are never retro-fitted -- the same rule `core/WORKFLOW.md` already states for
  the SD-123 gate ("a route sealed before this cycle keeps `inline-next` and is
  never retro-fitted"). The fence reads only the route object it is handed, so
  no version branch and no migration code exist: an old-generation route is
  judged by its own nodes, gate names and bindings."""
  registry=json.loads((Path(__file__).resolve().parents[1]/"capabilities"/"topologies.json").read_text(encoding="utf-8"))
  today={r["capability"]:r for r in registry["recipes"]}

  # (a) old-generation `autopilot-code`: one depth-2 `frame` node, no
  # `frame-alternative` leg -- today's topology seals two depth-1 legs.
  with tempfile.TemporaryDirectory() as td:
   base=Path(td); route,path=self._gated_route(base,route_id="rt-oldgen-code0001")
   self.assertEqual([n["id"] for n in route["nodes"]],["frame","plan"])
   self.assertEqual(route["nodes"][0]["dispatch_depth"],2)
   new_frame=[n for n in today["autopilot-code"]["standard_plus"]["nodes"] if n["id"].startswith("frame")]
   self.assertEqual([n["id"] for n in new_frame],["frame","frame-alternative"])
   self.assertEqual({n["dispatch_depth"] for n in new_frame},{1})
   with mock.patch.dict(os.environ,{"AGENT_WORKFLOW_ROOT":str(base/"workflow")}):
    with self.assertRaises(D.DispatchContractError) as caught:
     self._fence_start(base,path)
    self.assertEqual(caught.exception.reason,"human-gate-not-raised")
    ledger=self._gate_ledger(base,route)
    with ledger.lock():
     ledger.set_workflow_state("READY",evidence={},actor="fixture")
     ledger.set_workflow_state("BLOCKED_HUMAN_GATE",
      evidence={"gate":"frame-review","artifact":"interview.json"},actor="gate")
     ledger.set_workflow_state("RUNNING",evidence={"released_gate":"frame-review",
      "released_by":"user","actor_kind":"user","decision":"proceed"},actor="release")
    self._fence_start(base,path)   # the old generation's own gate still opens it

  # (b) old-generation `autopilot-{design,refine}`: no frame legs at all, the
  # first work node raises the retired direction gate, and the binding sits on
  # that gate's successor. Today's topology fences those recipes at `refs` /
  # `review` on `frame-review`; the old route is untouched by that and starts,
  # exactly as it did before this cycle.
  for capability,gate,raiser,gated_node in (
    ("autopilot-design","direction-confirmation","refs","build"),):
   with self.subTest(capability=capability), tempfile.TemporaryDirectory() as td:
    base=Path(td)
    route={"dispatch_contract_version":3,"route_id":"rt-oldgen-"+capability[-6:],
           "route_hash":"sha256:"+"7"*64,"registry_digest":"sha256:"+"8"*64,
           "human_gates":[gate],
           "human_gate_bindings":[{"gate":gate,"node":gated_node,"position":"entry"}],
           "nodes":[{"id":raiser,"depends_on":[],"kind":"pipeline-stage",
                     "completion_gate":capability+"-"+raiser,"dispatch_depth":2,
                     "continuation":{"kind":"human-gate","gate":gate}},
                    {"id":gated_node,"depends_on":[raiser],"kind":"pipeline-stage",
                     "completion_gate":capability+"-"+gated_node,"dispatch_depth":2}]}
    path=base/"route.json"; path.write_text(json.dumps(route),encoding="utf-8")
    marker_dir=base/".dispatch"/"completion"/route["route_id"]
    marker_dir.mkdir(parents=True)
    (marker_dir/f"{raiser}.json").write_text(json.dumps({"attempt_id":"att-frame",
     "registered_worker":True}),encoding="utf-8")
    # today: one gate, `frame-review`, bound at the frame legs' shared successor
    self.assertEqual(today[capability]["human_gates"],["frame-review"])
    self.assertEqual(today[capability]["human_gate_bindings"],
                     [{"gate":"frame-review","node":raiser,"position":"entry"}])
    self.assertNotIn(gate,{(n.get("continuation") or {}).get("gate")
                           for n in today[capability]["standard_plus"]["nodes"]})
    # the old route: its own gate is read, found unfenced, and nothing is
    # rewritten to `frame-review` -- the node starts with no ledger at all.
    with mock.patch.dict(os.environ,{"AGENT_WORKFLOW_ROOT":str(base/"workflow")}):
     self._fence_start(base,path,node=gated_node)
    self.assertEqual(json.loads(path.read_text(encoding="utf-8")),route)

  # (c) `autopilot-refine` is the exception: `preview-disposition` was NOT
  # absorbed (user decision 2026-09-10 -- it approves an edit before the
  # transaction applies it; it is not a direction). Today's recipe keeps it,
  # bound at `transaction`, and it is fenced. So an old-generation refine route
  # is judged by its own gate exactly as before -- nothing is rewritten -- but
  # that gate now actually holds: refused until released, started after.
  refine=today["autopilot-refine"]
  self.assertEqual(refine["human_gates"],["frame-review","preview-disposition"])
  self.assertIn({"gate":"preview-disposition","node":"transaction","position":"entry"},
                refine["human_gate_bindings"])
  self.assertEqual({n["id"]:(n.get("continuation") or {}).get("gate")
                    for n in refine["standard_plus"]["nodes"]}["review"],"preview-disposition")
  with tempfile.TemporaryDirectory() as td:
   base=Path(td)
   route={"dispatch_contract_version":3,"route_id":"rt-oldgen-refine01",
          "route_hash":"sha256:"+"7"*64,"registry_digest":"sha256:"+"8"*64,
          "human_gates":["preview-disposition"],
          "human_gate_bindings":[{"gate":"preview-disposition","node":"transaction","position":"entry"}],
          "nodes":[{"id":"review","depends_on":[],"kind":"pipeline-stage",
                    "completion_gate":"autopilot-refine-review","dispatch_depth":2,
                    "continuation":{"kind":"human-gate","gate":"preview-disposition"}},
                   {"id":"transaction","depends_on":["review"],"kind":"pipeline-stage",
                    "completion_gate":"autopilot-refine-transaction","dispatch_depth":2}]}
   path=base/"route.json"; path.write_text(json.dumps(route),encoding="utf-8")
   marker_dir=base/".dispatch"/"completion"/route["route_id"]; marker_dir.mkdir(parents=True)
   (marker_dir/"review.json").write_text(json.dumps({"attempt_id":"att-review",
    "registered_worker":True}),encoding="utf-8")
   with mock.patch.dict(os.environ,{"AGENT_WORKFLOW_ROOT":str(base/"workflow")}):
    with self.assertRaises(D.DispatchContractError) as caught:
     self._fence_start(base,path,node="transaction")
    self.assertEqual(caught.exception.reason,"human-gate-not-raised")
    ledger=self._gate_ledger(base,route)
    with ledger.lock():
     ledger.set_workflow_state("READY",evidence={},actor="fixture")
     ledger.set_workflow_state("BLOCKED_HUMAN_GATE",
      evidence={"gate":"preview-disposition","artifact":"preview.md"},actor="gate")
     ledger.set_workflow_state("RUNNING",evidence={"released_gate":"preview-disposition",
      "released_by":"user","actor_kind":"user","decision":"proceed"},actor="release")
    self._fence_start(base,path,node="transaction")
   self.assertEqual(json.loads(path.read_text(encoding="utf-8")),route)

 def test_a_route_without_bindings_is_not_fenced(self):
  with tempfile.TemporaryDirectory() as td:
   base=Path(td); route,path=self._gated_route(base)
   route["human_gate_bindings"]=[]; route["human_gates"]=[]
   path.write_text(json.dumps(route),encoding="utf-8")
   with mock.patch.dict(os.environ,{"AGENT_WORKFLOW_ROOT":str(base/"workflow")}):
    self._fence_start(base,path)

 def _auxiliary_group_route(self,base,route_id="rt-aux-arbitration"):
  """A realized auxiliary-bearing group (owner-merge arbiter) plus one consumer."""
  def leg(index,suffix,leg_class):
   node_id="plan-check" if index==0 else f"plan-check-{suffix}"
   return {"id":node_id,"depends_on":["plan"],"kind":"review-worker",
           "completion_gate":"code-plan","dispatch_depth":2,
           "parallel_group":"plan-check","parallel_leg_index":index,
           "parallel_anchor":"plan-check","leg_class":leg_class}
  route={"dispatch_contract_version":3,"route_id":route_id,
         "route_hash":"sha256:"+"7"*64,"registry_digest":"sha256:"+"8"*64,
         "nodes":[{"id":"plan","depends_on":[],"kind":"pipeline-stage",
                   "completion_gate":"code-plan-draft","dispatch_depth":2},
                  leg(0,"anchor","peer"),leg(1,"alternative","peer"),
                  leg(2,"simplicity","auxiliary"),
                  {"id":"execute","kind":"pipeline-stage","dispatch_depth":2,
                   "completion_gate":"code-execute",
                   "depends_on":["plan-check","plan-check-alternative",
                                 "plan-check-simplicity"]}]}
  path=base/"route.json"; path.write_text(json.dumps(route),encoding="utf-8")
  marker_dir=base/".dispatch"/"completion"/route_id
  marker_dir.mkdir(parents=True,exist_ok=True)
  for node in route["nodes"]:
   (marker_dir/f"{node['id']}.json").write_text(json.dumps({
    "attempt_id":f"att-{node['id']}","registered_worker":True,
   }),encoding="utf-8")
  return route,path,marker_dir

 # G1 (d) 1: `execute` depends on every leg of an auxiliary-bearing group whose
 # arbiter is the owner's merge record. Completion markers alone are not the
 # whole gate -- without a registered arbitration the start is refused with its
 # own typed reason, before the wrapper spawns anything.
 def test_unarbitrated_auxiliary_group_refuses_the_dependent_start(self):
  with tempfile.TemporaryDirectory() as td:
   base=Path(td)
   route,path,marker_dir=self._auxiliary_group_route(base)
   ready=D.AttemptReadiness("ready","fixture-ready","att-predecessor")
   with patch_split(D,"completion_marker_is_current",return_value=True), \
        patch_split(D,"completion_attempt_readiness",return_value=ready), \
        patch_split(D,"_sibling_attempt_gate"):
    with self.assertRaises(D.DispatchContractError) as caught:
     D.completion_marker_gate(str(path),"execute","start",base,base/"jobs.log",
                              registry_lines=[],attempt_id="att-execute-new")
    self.assertEqual(caught.exception.reason,"auxiliary-arbitration-missing")
    self.assertEqual(caught.exception.detail,"plan-check")
    # a member's OWN start is not gated by its group's arbitration: the
    # arbitration cannot exist until the group has joined (G1 regression).
    D.completion_marker_gate(str(path),"plan-check","start",base,base/"jobs.log",
                             registry_lines=[],attempt_id="att-anchor-new")
    # registering the owner merge record opens the dependent start
    evidence=base/"merge_record.md"
    evidence.write_text("---\nauxiliary_findings_considered:\n  - adopted\n---\n",
                        encoding="utf-8")
    record={"schema_version":1,"route_id":route["route_id"],
            "route_hash":route["route_hash"],
            "registry_digest":route["registry_digest"],
            "group_id":"plan-check","anchor_node":"plan-check",
            "arbiter":"owner-merge",
            "member_nodes":["plan-check","plan-check-alternative","plan-check-simplicity"],
            "auxiliary_nodes":["plan-check-simplicity"],
            "auxiliary_findings_considered":["adopted"],
            "evidence":{"path":str(evidence),
                        "sha256":hashlib.sha256(evidence.read_bytes()).hexdigest()}}
    (marker_dir/"plan-check.arbitration.json").write_text(
     json.dumps(record,indent=2),encoding="utf-8")
    D.completion_marker_gate(str(path),"execute","start",base,base/"jobs.log",
                             registry_lines=[],attempt_id="att-execute-new")

 # B4: the gate is HANDED its state root so the writer and every reader are
 # structurally forced onto one root. A record it was never handed must not open
 # the spawn -- `_arbitration_observation`'s `path=None` fallback re-resolves the
 # root from the environment, which made the gate fail OPEN across a state-root
 # rotation (`dispatch_state_root_rotation` makes that rotation real).
 def test_arbitration_under_another_state_root_does_not_open_the_start(self):
  def probe(where):
   with tempfile.TemporaryDirectory() as td:
    gate_home=Path(td)/"gate_home"; env_home=Path(td)/"env_home"
    gate_home.mkdir(); env_home.mkdir()
    gate_jobs=gate_home/".dispatch"/"jobs.log"
    gate_jobs.parent.mkdir(parents=True,exist_ok=True); gate_jobs.touch()
    env_jobs=env_home/".dispatch"/"jobs.log"
    env_jobs.parent.mkdir(parents=True,exist_ok=True); env_jobs.touch()
    route,path,_marker_dir=self._auxiliary_group_route(gate_home)
    target=(gate_home if where=="handed" else env_home)/".dispatch"/"completion"/route["route_id"]
    target.mkdir(parents=True,exist_ok=True)
    evidence=Path(td)/"merge_record.md"
    evidence.write_text("---\nauxiliary_findings_considered:\n  - adopted\n---\n",
                        encoding="utf-8")
    record={"schema_version":1,"route_id":route["route_id"],
            "route_hash":route["route_hash"],
            "registry_digest":route["registry_digest"],
            "group_id":"plan-check","anchor_node":"plan-check","arbiter":"owner-merge",
            "member_nodes":["plan-check","plan-check-alternative","plan-check-simplicity"],
            "auxiliary_nodes":["plan-check-simplicity"],
            "auxiliary_findings_considered":["adopted"],
            "evidence":{"path":str(evidence),
                        "sha256":hashlib.sha256(evidence.read_bytes()).hexdigest()}}
    (target/"plan-check.arbitration.json").write_text(json.dumps(record,indent=2),
                                                      encoding="utf-8")
    ready=D.AttemptReadiness("ready","fixture-ready","att-predecessor")
    # the environment points at a DIFFERENT dispatch state root than the one
    # the gate was handed -- exactly what a rotation leaves behind
    with mock.patch.dict(os.environ,{"AGENT_DISPATCH_JOBS":str(env_jobs)}), \
         patch_split(D,"completion_marker_is_current",return_value=True), \
         patch_split(D,"completion_attempt_readiness",return_value=ready), \
         patch_split(D,"_sibling_attempt_gate"):
     D.completion_marker_gate(str(path),"execute","start",gate_home,gate_jobs,
                              registry_lines=[],attempt_id="att-execute-new")
  with self.assertRaises(D.DispatchContractError) as caught:
   probe("env")
  self.assertEqual(caught.exception.reason,"auxiliary-arbitration-missing")
  # and the same gate still opens on a record under the root it WAS handed,
  # so this is a one-root rule and not a blanket refusal
  probe("handed")

 # M3: a route-integrity failure and "the owner has not merged yet" are different
 # events with different responses -- `arbitrate` resolves the second and raises
 # on the first at the same point with the same error. The start gate used to
 # call both `auxiliary-arbitration-missing`, sending the operator to a command
 # that cannot help, while `terminal_gate_observation` already used the accurate
 # name. The two consumers now agree.
 def test_unresolvable_arbiter_is_named_apart_from_an_unmerged_group(self):
  with tempfile.TemporaryDirectory() as td:
   base=Path(td)
   route,path,_marker_dir=self._auxiliary_group_route(base)
   ready=D.AttemptReadiness("ready","fixture-ready","att-predecessor")
   with patch_split(D,"completion_marker_is_current",return_value=True), \
        patch_split(D,"completion_attempt_readiness",return_value=ready), \
        patch_split(D,"_sibling_attempt_gate"):
    # a resolvable group that nobody has arbitrated yet
    with self.assertRaises(D.DispatchContractError) as caught:
     D.completion_marker_gate(str(path),"execute","start",base,base/"jobs.log",
                              registry_lines=[],attempt_id="att-execute-new")
    self.assertEqual(caught.exception.reason,"auxiliary-arbitration-missing")
    # the same group, but its arbiter cannot be resolved at all
    route_module=D._route_module()
    with patch_split(route_module,"owner_merge_auxiliary_groups",
                           return_value={"plan-check":
                                         "auxiliary-arbiter-ambiguous:plan-check:a,b"}):
     with self.assertRaises(D.DispatchContractError) as caught:
      D.completion_marker_gate(str(path),"execute","start",base,base/"jobs.log",
                               registry_lines=[],attempt_id="att-execute-new")
    self.assertEqual(caught.exception.reason,"auxiliary-arbiter-unresolved")
    self.assertIn("auxiliary-arbiter-ambiguous",caught.exception.detail)
    # the name matches the one the terminal gate already publishes
    self.assertEqual(
     route_module._arbitration_observation(
      route,"plan-check","auxiliary-arbiter-ambiguous:plan-check:a,b")["reason"],
     "auxiliary-arbiter-unresolved")

 # The durable untouched-claim fence proves no process was started. A missing
 # PID alone remains unknown, including on a legacy row already marked done.
 def test_sibling_row_with_durable_never_started_fence_is_not_a_claimant(self):
  with tempfile.TemporaryDirectory() as td:
   self.sibling_gate_case(td,"dead-claim-abandoned",
                          {"attempt_id":"att-never-launched-fixture","launch_claimed":"0"})

 def test_sibling_missing_process_identity_without_fence_remains_unknown(self):
  with tempfile.TemporaryDirectory() as td:
   with self.assertRaises(D.DispatchContractError) as caught:
    self.sibling_gate_case(td,"dead-claim-abandoned",
                           {"attempt_id":"att-unknown-launch-fixture"})
   self.assertEqual(caught.exception.reason,"prior-attempt-unverifiable")

 # D-1. A legacy row carries no attempt id, so there is nothing to scan for and
 # its existing verdict is left exactly as it was.
 def test_legacy_row_without_attempt_id_keeps_its_verdict(self):
  proc=subprocess.Popen([sys.executable,"-c","import time; time.sleep(30)"],
                        start_new_session=True)
  identity=D.process_launch_identity(proc.pid)
  proc.terminate();proc.wait(timeout=5)
  self.assertNotIn("attempt_id",identity)
  with controlled_metadata_scope(identity):
   self.assertEqual(D.attempt_tagged_descendants(identity).state,"unverifiable")
   self.assertEqual(D.attempt_process_quiescence(identity),
                    D._attempt_process_quiescence_impl(identity))

 def test_post_claim_admission_is_idempotent_and_rejects_commit_after_abort(self):
  calls=[]
  cleanup=D.ReviewAdmissionCleanup(
   watchdog_group="empty", fenced_child_group="empty", readiness="closed-removed",
   review_lease="never-acquired", governed_witness="unlocked",
   payload_marker="absent", status="verified-never-launched")
  admission=D.PostClaimAdmission(
   {"review_admission":"prepared"},
   abort=lambda reason: (calls.append(("abort",reason)) or cleanup),
   commit=lambda: calls.append(("commit", "ok")),
  )
  first=admission.abort("fault")
  self.assertIs(first, cleanup)
  self.assertIs(admission.abort("duplicate"), cleanup)
  with self.assertRaises(D.DispatchContractError) as caught:
   admission.commit()
  self.assertEqual(caught.exception.reason,"review-admission-commit-after-abort")
  self.assertEqual(calls,[("abort","fault")])

 def _cleanup_fault_row(self, base, attempt):
  jobs=Path(base)/"jobs.log"
  row=(f"2026-07-23T00:00:01Z\topen\t/repo\t/wt\tchild\t{CURRENT},"
       f"attempt_id={attempt}")
  self.assertTrue(D.claim_attempt_row(jobs,attempt,row,launch=False))
  return jobs

 @staticmethod
 def _cleanup_fault_spawn(gate_fd):
  return subprocess.Popen(
   [sys.executable,str(Path(__file__).with_name("launch-fence.py")),
    "--parent-pid",str(os.getpid()),"--gate-fd",str(gate_fd),"--",
    "sleep","60"], pass_fds=(gate_fd,), start_new_session=True)

 @staticmethod
 def _cleanup_record(status="verified-never-launched", lease="released"):
  return D.ReviewAdmissionCleanup(
   watchdog_group="empty", fenced_child_group="empty",
   readiness="closed-removed", review_lease=lease,
   governed_witness="unlocked",
   payload_marker=("may-have-started" if status == "verified-post-release-reaped" else "absent"),
   status=status)

 def test_post_claim_abort_runs_when_registered_group_proof_fails_and_annotates_unverified(self):
  with tempfile.TemporaryDirectory() as td:
   jobs=self._cleanup_fault_row(td,"att-cleanup-group-fault")
   child=[];abort_calls=[]
   cleanup=self._cleanup_record()
   def spawn(gate_fd):
    proc=self._cleanup_fault_spawn(gate_fd);child.append(proc);return proc
   admission=D.PostClaimAdmission(
    {"review_admission":"prepared","invalid":"metadata"},
    abort=lambda reason: (abort_calls.append(reason) or cleanup),
    commit=lambda: None)
   with mock.patch.object(D,"_abort_fenced_launch",return_value=False):
    with self.assertRaises(D.DispatchContractError) as caught:
     D.spawn_claimed_attempt(jobs,"att-cleanup-group-fault",parent_binding=None,spawn=spawn,
                             post_claim=lambda _identity: admission)
   self.assertEqual(caught.exception.reason,"attempt-launch-cleanup-unverified")
   self.assertEqual(abort_calls,["post-claim-metadata-invalid"])
   meta=D.parse_registry_metadata(jobs.read_text().strip().split("\t",5)[5])
   self.assertEqual(meta["review_admission"],"aborted")
   self.assertEqual(meta["review_admission_cleanup"],"unverified")
   self.assertEqual(meta["launch_claimed"],"1")
   for proc in child:
    if proc.poll() is None:proc.kill()
    proc.wait()

 def test_post_claim_abort_merges_returned_cleanup_after_registered_group_proof(self):
  with tempfile.TemporaryDirectory() as td:
   jobs=self._cleanup_fault_row(td,"att-cleanup-merge")
   child=[];abort_calls=[]
   cleanup=self._cleanup_record()
   def spawn(gate_fd):
    proc=self._cleanup_fault_spawn(gate_fd);child.append(proc);return proc
   def mutate(_identity):
    fields=jobs.read_text().strip().split("\t")
    fields[1]="done"
    jobs.write_text("\t".join(fields)+"\n")
    return D.PostClaimAdmission(
     {"review_admission":"prepared"},
     abort=lambda reason: (abort_calls.append(reason) or cleanup),
     commit=lambda: None)
   with mock.patch.object(D,"_abort_fenced_launch",return_value=True):
    with self.assertRaises(D.DispatchContractError) as caught:
     D.spawn_claimed_attempt(jobs,"att-cleanup-merge",parent_binding=None,spawn=spawn,
                             post_claim=mutate)
   self.assertEqual(caught.exception.reason,"attempt-post-claim-identity-changed")
   self.assertEqual(abort_calls,["post-claim-record-failed"])
   meta=D.parse_registry_metadata(jobs.read_text().strip().split("\t",5)[5])
   self.assertEqual(meta["review_admission"],"aborted")
   self.assertEqual(meta["review_admission_cleanup"],"verified-lease-released-v1")
   for proc in child:
    if proc.poll() is None:proc.kill()
    proc.wait()

 def test_post_release_commit_failure_merges_cleanup_and_records_terminal_failure(self):
  with tempfile.TemporaryDirectory() as td:
   jobs=self._cleanup_fault_row(td,"att-cleanup-commit")
   child=[];abort_calls=[]
   cleanup=self._cleanup_record("verified-post-release-reaped")
   def spawn(gate_fd):
    proc=self._cleanup_fault_spawn(gate_fd);child.append(proc);return proc
   admission=D.PostClaimAdmission(
    {"review_admission":"prepared"},
    abort=lambda reason: (abort_calls.append(reason) or cleanup),
    commit=lambda: (_ for _ in ()).throw(RuntimeError("commit-close-fault")))
   with mock.patch.object(D,"_abort_fenced_launch",return_value=True):
    with self.assertRaises(D.DispatchContractError) as caught:
     D.spawn_claimed_attempt(jobs,"att-cleanup-commit",parent_binding=None,spawn=spawn,
                             post_claim=lambda _identity: admission)
   self.assertEqual(caught.exception.reason,"attempt-post-claim-commit-failed")
   self.assertEqual(abort_calls,["post-release-commit-failed"])
   meta=D.parse_registry_metadata(jobs.read_text().strip().split("\t",5)[5])
   self.assertEqual(meta["review_admission"],"commit-failed")
   self.assertEqual(meta["review_admission_cleanup"],"verified-post-release-reaped-v1")
   self.assertEqual(meta["launch_outcome"],"post-release-failed")
   for proc in child:
    if proc.poll() is None:proc.kill()
    proc.wait()

 def test_real_watchdog_commit_close_fault_drains_before_lease_and_outside_jobs_lock(self):
  import dispatch_lifecycle as lifecycle
  import review_watchdog
  import time
  import signal
  with tempfile.TemporaryDirectory() as td:
   base=Path(td); attempt="att-real-commit-fault"
   jobs=self._cleanup_fault_row(td,attempt); marker=base/"grandchild"
   budget=lifecycle.begin_finite_watchdog(30); holder={}; order=[]
   code=("import pathlib,subprocess,time; p=subprocess.Popen(['sleep','30'],start_new_session=True); "
         f"pathlib.Path({str(marker)!r}).write_text(str(p.pid)); time.sleep(30)")
   def spawn(gate_fd):
    handle=review_watchdog.launch_review_watchdog(
     [sys.executable,str(Path(__file__).with_name("launch-fence.py")),
      "--parent-pid",str(os.getpid()),"--gate-fd",str(gate_fd),"--",sys.executable,"-c",code],
     gate_fd=gate_fd,budget=budget,attempt_id=attempt,nonce="a"*64)
    holder["handle"]=handle
    return handle.process
   def admission(identity):
    handle=holder["handle"]; receipt=handle.read_ready(2); child=receipt["child"]
    def release():
     self.assertIsNotNone(handle.process.poll())
     with controlled_metadata_scope(dict(identity,attempt_id=attempt)):
      self.assertEqual(D.attempt_tagged_descendants(dict(identity,attempt_id=attempt)).state,"empty")
     # The production watchdog also seals an outcome through this lock.
     with Path(str(jobs)+".lock").open("a") as probe:
      D.fcntl.flock(probe.fileno(),D.fcntl.LOCK_EX|D.fcntl.LOCK_NB)
     order.append("release"); return True
    def commit():
     handle.commit()
     deadline=time.monotonic()+3
     while not marker.exists() and time.monotonic()<deadline:time.sleep(.02)
     self.assertTrue(marker.exists())
     raise OSError("COMMIT delivered but close failed")
    return D.PostClaimAdmission(
     {"review_admission":"prepared","review_fence_pid":str(child["pid"])},
     abort=lambda _reason:lifecycle._review_cleanup(handle,child=child,lease_acquired=True,
       lease_release=release,witness_probe=lambda:handle.process.poll() is not None),commit=commit)
   try:
    with self.assertRaises(D.DispatchContractError) as caught:
     D.spawn_claimed_attempt(jobs,attempt,parent_binding=None,spawn=spawn,post_claim=admission)
    self.assertEqual(caught.exception.reason,"attempt-post-claim-commit-failed")
    self.assertEqual(order,["release"])
    self.assertEqual(holder["handle"].process.returncode,-signal.SIGTERM)
    metadata=D.parse_registry_metadata(jobs.read_text().strip().split("\t",5)[5])
    self.assertEqual(metadata["launch_outcome"],"post-release-failed")
    self.assertEqual(metadata["review_admission_cleanup"],"verified-post-release-reaped-v1")
   finally:
    handle=holder.get("handle")
    if handle is not None and handle.process.poll() is None:
     handle.process.terminate();handle.process.wait(timeout=5)

 def test_review_holder_uses_live_process_past_deadline_and_rejects_future_timestamp(self):
  identity=D.process_launch_identity(os.getpid())
  nonce="f"*64
  metadata=dict(identity,attempt_id="att-holder",review_governed_lease=D.REVIEW_GOVERNED_LEASE_KIND,
               review_governed_lease_nonce=nonce)
  record={"schema_version":2,"attempt_id":"att-holder","cycle_id":"cyc-holder",
          "acquired_at":"2020-01-01T00:00:00Z","deadline":"2020-01-01T00:01:00Z",
          "released_at":None,"expired":False}
  metadata["review_lease_record_digest"]=D.review_lease_record_digest(record)
  self.assertEqual(D.review_holder_disposition(record,metadata,Path("/tmp"),now=2_000_000_000).state,"live")
  future=dict(record,acquired_at="2099-01-01T00:00:00Z",deadline="2099-01-01T00:01:00Z")
  self.assertEqual(D.review_holder_disposition(future,metadata,Path("/tmp"),now=2_000_000_000).reason,
                   "lease-acquired-in-future")

 def test_review_holder_uses_flock_only_for_namespace_unverifiable(self):
  nonce="0"*64
  metadata={"attempt_id":"att-witness","pid":"1","pid_start":"1","pgid":"1",
            "pid_ns":"n","pid_observer_ns":"o","review_governed_lease":D.REVIEW_GOVERNED_LEASE_KIND,
            "review_governed_lease_nonce":nonce}
  record={"schema_version":2,"attempt_id":"att-witness","cycle_id":"cyc-witness",
          "acquired_at":"2020-01-01T00:00:00Z","deadline":"2099-01-01T00:01:00Z",
          "released_at":None,"expired":False}
  metadata["review_lease_record_digest"]=D.review_lease_record_digest(record)
  with patch_split(D,"attempt_governed_process_quiescence",
                         return_value=D.ProcessQuiescence("unverifiable","process-namespace-unverifiable")), \
       patch_split(D,"review_governed_lease_is_held",return_value=True):
   self.assertEqual(D.review_holder_disposition(record,metadata,Path("/tmp")).state,"live")
  with patch_split(D,"attempt_governed_process_quiescence",
                         return_value=D.ProcessQuiescence("quiescent","process-pid-gone")), \
       patch_split(D,"review_governed_lease_is_held",return_value=True):
   self.assertEqual(D.review_holder_disposition(record,metadata,Path("/tmp")).state,"dead")

def extinct_metadata(attempt="att-extinct-fixture"):
 # CURRENT (used by attempt_row()) already carries registered_worker=1.
 return cancellation_metadata(attempt)

def direct_extinct_metadata(attempt="att-extinct-fixture"):
 # Only for calling observer_namespace_extinct(metadata) directly -- CURRENT
 # (used by attempt_row()) already supplies registered_worker=1 for the
 # row-based fixtures, so this key is added here only, not in extinct_metadata().
 metadata=cancellation_metadata(attempt)
 metadata["registered_worker"]="1"
 return metadata


class LinkedWorktreeSliceStartPathTest(unittest.TestCase):
 """F13/F15/F16: a sub-session slice runs in a linked worktree of its owner's repo."""

 SLICE_FIELDS=("subsession_mode=parallel,subsession_index=1,subsession_count=2,"
               "subsession_purpose=planned,expected_round_trips=2,parallel_group=execute,"
               "phase_brief=/b.md,state_ledger=/l.yaml,"
               f"phase_brief_sha256={'a'*64},fixed_files_sha256={'b'*64},narrow_verify_sha256={'c'*64}")

 def owner(self,attempt="att-owner",status="open",worktree="/repo"):
  return (f"2026-10-02T00:00:00Z\t{status}\t/repo\t{worktree}\towner\t"
          "attempt_schema_version=2,dispatch_depth=1,transport=headless,"
          "execution_surface=registered-headless,registered_worker=1,"
          "fallback_hop=same-harness-headless,worker_type=owner,"
          f"attempt_id={attempt},pid=999999,pid_start=1")

 def child_row(self,attempt,*,slice_=True,chain="ssc-aaaa",status="open",pid="",worktree="/repo-linked",route="rt-1",node="execute"):
  extra=(f",subsession_id=ss-{attempt},stage_authority=0,{self.SLICE_FIELDS},session_chain_id={chain}"
         if slice_ else "")
  pidpart=f",pid={pid},pid_start=1" if pid else ""
  return (f"2026-10-02T00:00:01Z\t{status}\t/repo\t{worktree}\towner\t"
          "attempt_schema_version=2,dispatch_depth=2,transport=headless,"
          "execution_surface=registered-headless,registered_worker=1,"
          "fallback_hop=same-harness-headless,worker_type=stage,"
          f"attempt_id={attempt},parent=owner,parent_attempt_id=att-owner,"
          f"route_id={route},route_node={node}{pidpart}{extra}")

 def test_f13_plain_provided_token_returns_empty_reservation_payload(self):
  with tempfile.TemporaryDirectory() as td:
   token="a"*32
   with patch_split(D,"_governor_json",return_value={"state":"unclaimed"}):
    self.assertEqual(
     D.reserve_governor_token(Path("governor"),Path(td),"dispatch",provided_token=token),
     (token,{}))
   with patch_split(D,"_governor_json",
                          return_value={"state":"unclaimed","reservation_kind":"parallel-batch"}):
    with self.assertRaises(D.DispatchContractError):
     D.reserve_governor_token(Path("governor"),Path(td),"dispatch",provided_token=token)

 def test_f15_linked_slice_helper_needs_subsession_id_and_zero_authority(self):
  self.assertTrue(D.is_linked_worktree_slice({"subsession_id":"ss","stage_authority":"0"}))
  self.assertFalse(D.is_linked_worktree_slice({"stage_authority":"0"}))
  self.assertFalse(D.is_linked_worktree_slice({"subsession_id":"ss","stage_authority":"1"}))
  self.assertFalse(D.is_linked_worktree_slice({"subsession_id":"ss"}))

 def test_f15_completion_window_accepts_slice_but_refuses_other_child(self):
  with tempfile.TemporaryDirectory() as td:
   jobs=Path(td)/"jobs.log"
   proc=subprocess.Popen(["sleep","30"])
   try:
    start=D.process_start_ticks(proc.pid)
    owner=self.owner().replace("pid=999999,pid_start=1",f"pid={proc.pid},pid_start={start}")
    jobs.write_text(owner+"\n")
    slice_meta=D.parse_registry_metadata(self.child_row("att-s1").split("\t",5)[5])
    plain_meta=D.parse_registry_metadata(self.child_row("att-p1",slice_=False).split("\t",5)[5])
    fields=["t","open","/repo","/repo-linked","owner","m"]
    self.assertEqual(D.parent_completion_window(jobs,fields,slice_meta),
                     D.ParentCompletionWindow(True,"parent-live:process"))
    self.assertEqual(D.parent_completion_window(jobs,fields,plain_meta).source,
                     "parent-identity-foreign")
   finally:
    proc.kill();proc.wait(timeout=5)

 def test_f15_extinction_proof_for_slice_in_linked_worktree_and_its_sibling(self):
  rows=lambda *v:[(x.split("\t"),D.parse_registry_metadata(x.split("\t",5)[5])) for x in v]
  parent=self.owner(status="done")
  def child(slice_):
   return {"attempt_schema_version":2,"dispatch_depth":2,"transport":"headless",
           "execution_surface":"registered-headless","registered_worker":1,
           "fallback_hop":"same-harness-headless","pid_scope":"namespace-local",
           "launch_lifecycle":"foreground-scoped","parent_attempt_id":"att-owner",
           "parent":"owner","repo":"/repo","worktree":"/repo-linked",
           "route_id":"rt-1","route_file":"/route.json",
           **({"subsession_id":"ss-slice1","stage_authority":"0","session_chain_id":"ssc-aaaa",
               "route_node":"execute",
               **dict(kv.split("=",1) for kv in self.SLICE_FIELDS.split(","))} if slice_ else {})}
  sibling=(self.child_row("att-s2").replace("route_id=rt-1","route_id=rt-1,route_file=/route.json"))
  with patch_split(D,"post_exit_receipt_reason",return_value="receipt"), \
       patch_split(D,"attempt_process_quiescence",
                         return_value=D.ProcessQuiescence("quiescent","gone")):
   self.assertEqual(D.resolve_parent_extinction(child(True),rows(parent)).state,"proven")
   self.assertEqual(D.resolve_parent_extinction(child(True),rows(parent,sibling)).state,"proven")
   self.assertEqual(D.resolve_parent_extinction(child(False),rows(parent)).reason,
                    "parent-worktree-foreign")
   plain_sibling=self.child_row("att-p2",slice_=False).replace(
    "route_id=rt-1","route_id=rt-1,route_file=/route.json")
   self.assertEqual(D.resolve_parent_extinction(child(True),rows(parent,plain_sibling)).reason,
                    "parent-route-context-conflict")

 def test_f16_sibling_gate_skips_same_chain_but_not_other_chain_or_plain_attempt(self):
  proc=subprocess.Popen(["sleep","30"])
  try:
   start=D.process_start_ticks(proc.pid)
   live=lambda row:row.replace("pid=1,","pid=1,").replace(",pid_start=1",f",pid_start={start}")
   def row(attempt,**kw):
    return live(self.child_row(attempt,pid=str(proc.pid),**kw))
   route={"route_id":"rt-1"}
   mine=self.child_row("att-s2")
   same=row("att-s1")
   D._sibling_attempt_gate(route,"execute",Path("/none"),registry_lines=[same,mine],attempt_id="att-s2")
   other=row("att-x1",chain="ssc-bbbb")
   with self.assertRaises(D.DispatchContractError) as caught:
    D._sibling_attempt_gate(route,"execute",Path("/none"),registry_lines=[other,mine],attempt_id="att-s2")
   self.assertEqual(caught.exception.reason,"prior-attempt-still-live")
   plain=row("att-p1",slice_=False)
   with self.assertRaises(D.DispatchContractError):
    D._sibling_attempt_gate(route,"execute",Path("/none"),registry_lines=[plain,mine],attempt_id="att-s2")
   # a non-slice starter keeps the old behaviour against a live slice
   starter=self.child_row("att-p2",slice_=False)
   with self.assertRaises(D.DispatchContractError):
    D._sibling_attempt_gate(route,"execute",Path("/none"),registry_lines=[same,starter],attempt_id="att-p2")
  finally:
   proc.kill();proc.wait(timeout=5)


class ObserverNamespaceExtinctTest(unittest.TestCase):
 def test_permission_denied_namespace_uses_only_proven_procfs_root_membership(self):
  import errno
  for status, self_status, expected in (
   ("NSpid:\t7\n", f"NSpid:\t{os.getpid()}\n", "extinct"),
   ("NSpid:\t7 1\n", f"NSpid:\t{os.getpid()}\n", "unverifiable"),
   ("Name:\tunknown\n", f"NSpid:\t{os.getpid()}\n", "unverifiable"),
   ("NSpid:\t7\nNSpid:\t7\n", f"NSpid:\t{os.getpid()}\n", "unverifiable"),
   ("NSpid:\t8\n", f"NSpid:\t{os.getpid()}\n", "unverifiable"),
   ("NSpid:\tgarbled\n", f"NSpid:\t{os.getpid()}\n", "unverifiable"),
   ("NSpid:\t7\n", "Name:\tunknown\n", "unverifiable"),
   ("NSpid:\t7\n", f"NSpid:\t{os.getpid()} 1\n", "unverifiable"),
   (PermissionError(errno.EACCES,"denied"), f"NSpid:\t{os.getpid()}\n", "unverifiable"),
  ):
   def readlink(path):
    if path == "/proc/self/ns/pid": return "pid:[999]"
    raise PermissionError(errno.EACCES,"denied")
   def read_text(path,*a,**kw):
    if str(path) == "/proc/self/status": return self_status
    if isinstance(status,Exception): raise status
    return status
   with self.subTest(status=status,self_status=self_status), mock.patch.object(D.os,"readlink",side_effect=readlink), patch_split(D,"_current_observer_is_host_like",return_value=True), mock.patch.object(D.os,"listdir",return_value=["7"]), mock.patch.object(Path,"read_text",read_text):
    self.assertEqual(D.observer_namespace_extinct(direct_extinct_metadata()),expected)

 def test_present_when_a_live_entry_matches_the_recorded_namespace(self):
  # C-1
  metadata=direct_extinct_metadata()
  with mock.patch.object(D.os,"readlink",side_effect=self._fake_readlink(
    self_ns="pid:[999]",entries={"7":"pid:[401]"})), \
       patch_split(D,"_current_observer_is_host_like",return_value=True), \
       mock.patch.object(D.os,"listdir",return_value=["7"]):
   self.assertEqual(D.observer_namespace_extinct(metadata),"present")

 def test_extinct_after_a_complete_walk_with_no_match(self):
  # C-2
  metadata=direct_extinct_metadata()
  with mock.patch.object(D.os,"readlink",side_effect=self._fake_readlink(
    self_ns="pid:[999]",entries={"7":"pid:[500]"})), \
       patch_split(D,"_current_observer_is_host_like",return_value=True), \
       mock.patch.object(D.os,"listdir",return_value=["7"]):
   self.assertEqual(D.observer_namespace_extinct(metadata),"extinct")

 def test_unverifiable_when_walk_raises_permission_error_midway(self):
  # C-3
  metadata=direct_extinct_metadata()
  def readlink(path):
   if path=="/proc/self/ns/pid":
    return "pid:[999]"
   raise PermissionError()
  with mock.patch.object(D.os,"readlink",side_effect=readlink), \
       patch_split(D,"_current_observer_is_host_like",return_value=True), \
       mock.patch.object(D.os,"listdir",return_value=["7"]):
   self.assertEqual(D.observer_namespace_extinct(metadata),"unverifiable")

 def test_unverifiable_when_own_namespace_readlink_raises(self):
  # C-3a
  metadata=direct_extinct_metadata()
  def readlink(path):
   if path=="/proc/self/ns/pid":
    raise OSError("denied")
   return "pid:[500]"
  with mock.patch.object(D.os,"readlink",side_effect=readlink):
   self.assertEqual(D.observer_namespace_extinct(metadata),"unverifiable")

 def test_present_on_pid_namespace_inode_reuse(self):
  # C-3b
  metadata=direct_extinct_metadata()
  with mock.patch.object(D.os,"readlink",side_effect=self._fake_readlink(
    self_ns="pid:[999]",entries={"9":"pid:[401]"})), \
       patch_split(D,"_current_observer_is_host_like",return_value=True), \
       mock.patch.object(D.os,"listdir",return_value=["9"]):
   self.assertEqual(D.observer_namespace_extinct(metadata),"present")
  # The registry-level consequence (a recycled inode is never
  # cancellation-eligible) is proven in dispatch_registry.test.py's R-1/C-3b
  # coverage, which calls the real `_receiptless_namespace_cancel_reason`.

 def test_unverifiable_when_current_observer_itself_namespace_scoped(self):
  # C-4
  metadata=direct_extinct_metadata()
  with mock.patch.object(D.os,"readlink",return_value="pid:[999]"), \
       patch_split(D,"_current_observer_is_host_like",return_value=False):
   self.assertEqual(D.observer_namespace_extinct(metadata),"unverifiable")

 def test_unverifiable_on_missing_observer_fields(self):
  # C-5
  base=extinct_metadata()
  for mutation in (
   {"pid_observer_ns":""},
   {"pid_scope":"host-visible"},
   {"registered_worker":"0"},
  ):
   metadata={**base,**mutation}
   self.assertEqual(D.observer_namespace_extinct(metadata),"unverifiable")

 @staticmethod
 def _fake_readlink(self_ns,entries):
  def readlink(path):
   if path=="/proc/self/ns/pid":
    return self_ns
   for pid,ns in entries.items():
    if path==f"/proc/{pid}/ns/pid":
     return ns
   raise FileNotFoundError()
  return readlink


class CancellationQuiescenceExtinctSourceTest(unittest.TestCase):
 def test_default_opt_in_off_leaves_extinct_row_unproven(self):
  # C-6
  metadata=extinct_metadata()
  empty=D.ProcessGroupObservation("empty")
  with patch_split(D,"process_group_observation",return_value=empty), \
       patch_split(D,"attempt_tagged_descendants",return_value=empty), \
       patch_split(D,"attempt_scan_namespace_authority",return_value=False), \
       patch_split(D,"observer_namespace_extinct",return_value="extinct") as extinct_probe:
   proof=D.prove_attempt_quiescence(metadata,max_wait_seconds=0)
  self.assertFalse(proof.proven)
  self.assertEqual(proof.reason,"cancellation-quiescence-unproven")
  extinct_probe.assert_not_called()

 def test_opt_in_extinct_source_proves_when_both_scans_empty(self):
  # C-7
  metadata=extinct_metadata()
  empty=D.ProcessGroupObservation("empty")
  with patch_split(D,"process_group_observation",return_value=empty), \
       patch_split(D,"attempt_tagged_descendants",return_value=empty), \
       patch_split(D,"attempt_scan_namespace_authority",return_value=False), \
       patch_split(D,"observer_namespace_extinct",return_value="extinct"):
   proof=D.prove_attempt_quiescence(
    metadata,max_wait_seconds=0,allow_namespace_extinct=True)
  self.assertTrue(proof.proven)
  self.assertEqual(proof.source,"namespace-extinct")
  self.assertTrue(proof.namespace_authority)
  self.assertEqual(proof.portable_receipt_digest,"")

 def test_opt_in_extinct_source_does_not_prove_with_populated_descendant(self):
  # C-8
  metadata=extinct_metadata()
  empty=D.ProcessGroupObservation("empty")
  populated=D.ProcessGroupObservation("populated",((41,"900","S"),))
  with patch_split(D,"process_group_observation",return_value=empty), \
       patch_split(D,"attempt_tagged_descendants",return_value=populated), \
       patch_split(D,"attempt_scan_namespace_authority",return_value=False), \
       patch_split(D,"observer_namespace_extinct",return_value="extinct"):
   proof=D.prove_attempt_quiescence(
    metadata,max_wait_seconds=0,allow_namespace_extinct=True)
  self.assertFalse(proof.proven)

 def test_unverifiable_group_scan_never_seals_extinct_source(self):
  # C-8a (round 1 tripwire)
  metadata=extinct_metadata()
  unverifiable=D.ProcessGroupObservation("unverifiable",reason="foreign")
  empty=D.ProcessGroupObservation("empty")
  with patch_split(D,"process_group_observation",return_value=unverifiable), \
       patch_split(D,"attempt_tagged_descendants",return_value=empty), \
       patch_split(D,"attempt_scan_namespace_authority",return_value=False), \
       patch_split(D,"observer_namespace_extinct",return_value="extinct"):
   proof=D.prove_attempt_quiescence(
    metadata,max_wait_seconds=0,allow_namespace_extinct=True)
  self.assertFalse(proof.proven)
  self.assertEqual(proof.reason,"cancellation-quiescence-unproven")

 def test_unverifiable_descendant_scan_never_seals_extinct_source(self):
  # C-8b (round 1 tripwire, descendant side)
  metadata=extinct_metadata()
  unverifiable=D.ProcessGroupObservation("unverifiable",reason="foreign")
  empty=D.ProcessGroupObservation("empty")
  with patch_split(D,"process_group_observation",return_value=empty), \
       patch_split(D,"attempt_tagged_descendants",return_value=unverifiable), \
       patch_split(D,"attempt_scan_namespace_authority",return_value=False), \
       patch_split(D,"observer_namespace_extinct",return_value="extinct"):
   proof=D.prove_attempt_quiescence(
    metadata,max_wait_seconds=0,allow_namespace_extinct=True)
  self.assertFalse(proof.proven)


class NormalCleanupSettlementTest(ControlledConsumerTestCase):
 def setUp(self):
  self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
  self.jobs=Path(self.tmp.name)/"jobs.log"
  self.metadata=cancellation_metadata("att-normal-cleanup")
  namespace=D.process_namespace_identity()
  self.metadata.update(pid="99999996",pgid="99999996",pid_start="123",
                       pid_ns=namespace,pid_observer_ns=namespace,
                       group_reap_proof=D.GROUP_REAP_PROOF,group_reap_pgid="99999996",
                       launch_lifecycle="foreground-scoped",launch_outcome="governed-process-reaped",
                       note="completed-marker",failure_class="pass",completion_marker="original-marker",
                       delivery_receipt_b64="original-delivery")
  self.jobs.write_text(attempt_row(self.metadata,"done")+"\n")
  self.empty=D.ProcessGroupObservation("empty")
  self.denied=D.ProcessGroupObservation("unverifiable",reason="procfs-environ:997325:same-uid-unobservable")

 def observations(self,tag=None,group=None,authority=True,leader=("missing","","")):
  stack=contextlib.ExitStack()
  stack.enter_context(patch_split(D,"_proc_observation",return_value=leader))
  stack.enter_context(patch_split(D,"process_group_observation",return_value=group or self.empty))
  stack.enter_context(patch_split(D,"attempt_tagged_descendants",return_value=tag or self.empty))
  stack.enter_context(patch_split(D,"attempt_scan_namespace_authority",return_value=authority))
  stack.enter_context(patch_split(D,"observer_namespace_extinct",return_value="present"))
  return stack

 def seal(self):
  with self.observations():
   result=D.resolve_attempt_cleanup(self.jobs,self.metadata["attempt_id"],apply=True)
  self.assertTrue(result["changed"],result)
  self.assertEqual(result["proof_source"],"exact-teardown")
  return D.parse_registry_metadata(self.jobs.read_text().strip().split("\t",5)[5])

 def test_normal_full_cleanup_is_durable_and_later_unknown_consumes_it(self):
  original=self.jobs.read_bytes()
  with self.observations():
   preview=D.resolve_attempt_cleanup(self.jobs,self.metadata["attempt_id"])
  self.assertEqual(preview["reason"],"cleanup-proof-available")
  self.assertEqual(self.jobs.read_bytes(),original)
  sealed=self.seal();original=self.jobs.read_bytes()
  self.assertEqual({k:sealed[k] for k in self.metadata},self.metadata)
  self.assertFalse(D._detached_group_drain_receipt(sealed))
  with self.observations(tag=self.denied):
   self.assertEqual(D.attempt_process_quiescence(sealed,terminal_receipt=True).state,"quiescent")
   self.assertEqual(D.attempt_process_quiescence(sealed).state,"unverifiable")
   for _ in range(2):
    result=D.resolve_attempt_cleanup(self.jobs,sealed["attempt_id"],apply=True)
    self.assertTrue(result["settled"]);self.assertFalse(result["changed"])
    self.assertEqual(self.jobs.read_bytes(),original)
  self.assertFalse(D.cancellation_receipt_reason(sealed))
  self.assertNotIn("retry_attempt_id",sealed)

 def test_live_leader_group_and_tag_win_over_normal_receipt(self):
  sealed=self.seal();live=D.ProcessGroupObservation("populated",((42,"901","S"),))
  for opts in ({"leader":("visible","123","S"),"tag":self.denied},
               {"group":live,"tag":self.denied},{"tag":live}):
   with self.subTest(opts=opts),self.observations(**opts):
    self.assertEqual(D.attempt_process_quiescence(sealed,terminal_receipt=True).state,"live")

 def test_missing_tampered_foreign_and_binding_changes_keep_unknown(self):
  sealed=self.seal()
  mutations=[{"cleanup_receipt_b64":""},{"cleanup_receipt_b64":"garbage"},
             {"cleanup_receipt_digest":"sha256:wrong"}]
  mutations += [{key:"foreign"} for key in ("pid","pid_start","pgid","attempt_id","route_id",
                "route_hash","route_node","pid_observer_ns","pid_ns","parallel_group")]
  for mutation in mutations:
   with self.subTest(mutation=mutation),self.observations(tag=self.denied):
    self.assertEqual(D.attempt_process_quiescence({**sealed,**mutation},terminal_receipt=True).state,"unverifiable")
  for key,value in (("namespace_authority",False),("proof_source","group-only"),
                    ("process_group",{"state":"empty"}),
                    ("attempt_tagged_descendants",{"state":"empty"})):
   record=json.loads(D.base64.b64decode(sealed["cleanup_receipt_b64"]))
   record[key]=value
   altered={**sealed,"cleanup_receipt_b64":D.base64.b64encode(json.dumps(record).encode()).decode(),
            "cleanup_receipt_digest":D._canonical_sha256(record)}
   with self.subTest(key=key),self.observations(tag=self.denied):
    self.assertEqual(D.attempt_process_quiescence(altered,terminal_receipt=True).state,"unverifiable")

 def test_namespace_and_unknown_group_refuse_normal_settlement(self):
  sealed=self.seal()
  for opts in ({"authority":False},{"group":D.ProcessGroupObservation("unverifiable",reason="procfs-stat-denied")}):
   with self.subTest(opts=opts),self.observations(tag=self.denied,**opts):
    self.assertEqual(D.attempt_process_quiescence(sealed,terminal_receipt=True).state,"unverifiable")

 def test_group_only_and_genuine_unknown_never_create_full_cleanup(self):
  original=self.jobs.read_bytes()
  diagnostic=io.StringIO()
  with self.observations(tag=self.denied),contextlib.redirect_stderr(diagnostic):
   result=D.resolve_attempt_cleanup(self.jobs,self.metadata["attempt_id"],apply=True)
  self.assertFalse(result["settled"])
  self.assertEqual(self.jobs.read_bytes(),original)
  self.assertEqual(diagnostic.getvalue(),"")
  self.assertEqual(result["group_state"],"empty")
  self.assertEqual(result["descendant_state"],"unverifiable")
  diagnostic=io.StringIO()
  group=D.ProcessGroupObservation("unverifiable",reason="procfs-stat-denied")
  with self.observations(group=group,tag=self.denied),contextlib.redirect_stderr(diagnostic):
   self.assertEqual(D.attempt_process_quiescence(self.metadata,terminal_receipt=True).state,"unverifiable")
   payload=D._cleanup_observation_diagnostic(self.metadata,group=group,descendants=self.denied)
  self.assertEqual(diagnostic.getvalue(),"")
  self.assertEqual(payload["process_group"]["reason"],"procfs-stat-denied")
  self.assertEqual(payload["attempt_tagged_descendants"]["reason"],self.denied.reason)

 def test_settlement_compare_and_set_rejects_changed_row(self):
  original=self.jobs.read_bytes()
  with self.observations(),patch_split(D,"annotate_attempt_row_if",return_value=False) as writer:
   result=D.resolve_attempt_cleanup(self.jobs,self.metadata["attempt_id"],apply=True)
  self.assertFalse(result["settled"])
  self.assertEqual(result["reason"],"cleanup-row-changed")
  self.assertFalse(writer.call_args.args[3](["foreign"]*6))
  self.assertEqual(self.jobs.read_bytes(),original)


class TerminalCleanupResponsibilityTest(ControlledConsumerTestCase):
 def setUp(self):
  self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
  self.jobs=Path(self.tmp.name)/"jobs.log"

 def portable_cleanup(self):
  metadata=cancellation_metadata("att-portable-cleanup",portable=True)
  namespace=D.process_namespace_identity()
  metadata.update(pid="99999996",pgid="99999996",pid_start=D.process_start_ticks(os.getpid()),
                  pid_ns=namespace,pid_observer_ns=namespace,group_reap_pgid="99999996",
                  attempt_descendant_observer_ns=namespace)
  metadata.update(note="completed-marker",completion_marker="original-marker",
                  delivery_receipt_b64="original-delivery",failure_class="pass")
  self.jobs.write_text(attempt_row(metadata,"done")+"\n")
  denied=D.ProcessGroupObservation("unverifiable",reason="procfs-environ:997325:same-uid-unobservable")
  with patch_split(D,"_proc_observation",return_value=("missing","","")), \
       patch_split(D,"process_group_observation",return_value=D.ProcessGroupObservation("empty")), \
       patch_split(D,"attempt_tagged_descendants",return_value=denied), \
       patch_split(D,"attempt_scan_namespace_authority",return_value=True):
   result=D.resolve_attempt_cleanup(self.jobs,metadata["attempt_id"],apply=True)
  self.assertTrue(result["changed"],result)
  self.assertEqual(result["proof_source"],"authenticated-namespace-portable")
  return D.parse_registry_metadata(self.jobs.read_text().strip().split("\t",5)[5]),denied

 def test_portable_cleanup_converges_despite_later_private_environment(self):
  sealed,denied=self.portable_cleanup()
  original=self.jobs.read_bytes()
  with patch_split(D,"_proc_observation",return_value=("missing","","")), \
       patch_split(D,"process_group_observation",return_value=D.ProcessGroupObservation("empty")), \
       patch_split(D,"attempt_tagged_descendants",return_value=denied), \
       patch_split(D,"attempt_scan_namespace_authority",return_value=True):
   self.assertEqual(D.attempt_process_quiescence(sealed,terminal_receipt=True).state,"quiescent")
   for _ in range(2):
    result=D.resolve_attempt_cleanup(self.jobs,sealed["attempt_id"],apply=True)
    self.assertTrue(result["settled"],result)
    self.assertFalse(result["changed"],result)
    self.assertEqual(self.jobs.read_bytes(),original)
   self.assertEqual(D.attempt_process_quiescence(sealed).state,"unverifiable")
  self.assertEqual(sealed["completion_marker"],"original-marker")
  self.assertEqual(sealed["delivery_receipt_b64"],"original-delivery")
  self.assertEqual(sealed["failure_class"],"pass")

 def test_portable_cleanup_never_overrides_live_or_unknown_group(self):
  sealed,denied=self.portable_cleanup()
  live=D.ProcessGroupObservation("populated",((42,"901","S"),))
  with patch_split(D,"_proc_observation",return_value=("missing","","")), \
       patch_split(D,"attempt_scan_namespace_authority",return_value=True):
   with patch_split(D,"process_group_observation",return_value=D.ProcessGroupObservation("empty")), \
        patch_split(D,"attempt_tagged_descendants",return_value=live):
    self.assertEqual(D.attempt_process_quiescence(sealed,terminal_receipt=True).state,"live")
   for group,expected in ((live,"live"),(D.ProcessGroupObservation("unverifiable",reason="unreadable"),"unverifiable")):
    with self.subTest(group=group.state), \
         patch_split(D,"process_group_observation",return_value=group), \
         patch_split(D,"attempt_tagged_descendants",return_value=denied):
     self.assertEqual(D.attempt_process_quiescence(sealed,terminal_receipt=True).state,expected)

 def test_portable_cleanup_requires_exact_binding_and_current_namespace(self):
  sealed,denied=self.portable_cleanup()
  for mutation in ({"cleanup_receipt_b64":""},{"cleanup_receipt_digest":"sha256:wrong"},
                   {"pid_start":"another-process"},{"route_hash":"sha256:foreign"},
                   {"pid_observer_ns":"pid:[foreign]"}):
   with self.subTest(mutation=mutation), \
        patch_split(D,"_proc_observation",return_value=("missing","","")), \
        patch_split(D,"process_group_observation",return_value=D.ProcessGroupObservation("empty")), \
        patch_split(D,"attempt_tagged_descendants",return_value=denied), \
        patch_split(D,"attempt_scan_namespace_authority",return_value=True):
    self.assertEqual(D.attempt_process_quiescence({**sealed,**mutation},terminal_receipt=True).state,"unverifiable")
  with patch_split(D,"_proc_observation",return_value=("missing","","")), \
       patch_split(D,"process_group_observation",return_value=D.ProcessGroupObservation("empty")), \
       patch_split(D,"attempt_tagged_descendants",return_value=denied), \
       patch_split(D,"attempt_scan_namespace_authority",return_value=False):
   self.assertEqual(D.attempt_process_quiescence(sealed,terminal_receipt=True).state,"unverifiable")

 def test_terminal_proof_preserves_success_and_cannot_authorize_retry(self):
  metadata=extinct_metadata("att-cleanup-success")
  metadata.update(note="completed-marker",completion_marker="original-marker",
                  delivery_receipt_b64="original-receipt",failure_class="pass")
  self.jobs.write_text(attempt_row(metadata,"done")+"\n")
  empty=D.ProcessGroupObservation("empty")
  mismatch=D.ProcessGroupObservation("unverifiable",reason="observer-namespace-mismatch")
  with patch_split(D,"process_group_observation",return_value=empty), \
       patch_split(D,"attempt_tagged_descendants",return_value=mismatch), \
       patch_split(D,"attempt_scan_namespace_authority",return_value=False), \
       patch_split(D,"observer_namespace_extinct",return_value="extinct"):
   original=self.jobs.read_bytes()
   planned=D.resolve_attempt_cleanup(self.jobs,metadata["attempt_id"])
   self.assertEqual(planned["reason"],"cleanup-proof-available")
   self.assertEqual(self.jobs.read_bytes(),original)
   result=D.resolve_attempt_cleanup(self.jobs,metadata["attempt_id"],apply=True)
   self.assertTrue(result["settled"],result)
   sealed=D.parse_registry_metadata(self.jobs.read_text().strip().split("\t",5)[5])
   self.assertTrue(D._cleanup_receipt_reason(sealed))
   self.assertEqual(D.attempt_process_quiescence(sealed,terminal_receipt=True).state,"quiescent")
   again=self.jobs.read_bytes()
   self.assertTrue(D.resolve_attempt_cleanup(self.jobs,metadata["attempt_id"],apply=True)["settled"])
   self.assertEqual(self.jobs.read_bytes(),again)
  self.assertEqual({k:sealed[k] for k in metadata},metadata)
  self.assertEqual(D.cancellation_receipt_reason(sealed),"")
  self.assertEqual(D.post_exit_receipt_reason(sealed),"")
  self.assertNotIn("retry_attempt_id",sealed)
  self.assertFalse(D._cleanup_receipt_reason(dict(sealed,pid_start="another-process")))
  self.assertFalse(D._cleanup_receipt_reason(dict(sealed,cleanup_receipt_digest="sha256:wrong")))
  populated=D.ProcessGroupObservation("populated",((4242,"900","S"),))
  with patch_split(D,"attempt_tagged_descendants",return_value=populated):
   self.assertEqual(D.attempt_process_quiescence(sealed,terminal_receipt=True).state,"live")

 def test_incomplete_observation_preserves_obligation_and_all_bytes(self):
  metadata=extinct_metadata("att-cleanup-unknown")
  self.jobs.write_text(attempt_row(metadata,"done")+"\n")
  original=self.jobs.read_bytes()
  with patch_split(D,"process_group_observation",return_value=D.ProcessGroupObservation("empty")), \
       patch_split(D,"attempt_tagged_descendants",return_value=D.ProcessGroupObservation("unverifiable",reason="proc-permission-denied")), \
       patch_split(D,"attempt_scan_namespace_authority",return_value=False), \
       patch_split(D,"observer_namespace_extinct",return_value="extinct"):
   result=D.resolve_attempt_cleanup(self.jobs,metadata["attempt_id"],apply=True)
  self.assertFalse(result["settled"],result)
  self.assertEqual(self.jobs.read_bytes(),original)

 def test_live_terminal_child_remains_owned_then_real_exit_settles(self):
  attempt=unique_attempt_id("att-cleanup-live")
  child=subprocess.Popen([sys.executable,"-c","import sys; sys.stdin.read()"],
                         stdin=subprocess.PIPE,start_new_session=True,
                         env=dict(os.environ,AGENT_DISPATCH_ATTEMPT_ID=attempt))
  self.addCleanup(lambda: child.poll() is None and (child.kill(),child.wait(timeout=5)))
  metadata={**D.process_launch_identity(child.pid),"attempt_id":attempt,
            "note":"completed-marker","launch_lifecycle":"foreground-scoped",
            "pid_scope":"namespace-local"}
  self.jobs.write_text(attempt_row(metadata,"done")+"\n")
  original=self.jobs.read_bytes()
  self.assertFalse(D.resolve_attempt_cleanup(self.jobs,metadata["attempt_id"],apply=True)["settled"])
  self.assertEqual(self.jobs.read_bytes(),original)
  child.stdin.close();child.wait(timeout=5)
  result=D.resolve_attempt_cleanup(self.jobs,metadata["attempt_id"],apply=True)
  self.assertTrue(result["settled"],result)
  sealed=D.parse_registry_metadata(self.jobs.read_text().strip().split("\t",5)[5])
  self.assertEqual(sealed["note"],"completed-marker")
  self.assertEqual(D.attempt_process_quiescence(sealed,terminal_receipt=True).state,"quiescent")


def residue_sealed_metadata(attempt="att-residue-drain"):
 """Open row whose recorded residue is gone: a pid that cannot exist, current namespace."""
 namespace=D.process_namespace_identity()
 metadata=cancellation_metadata(attempt)
 metadata.update({
  "pid":"99999996","pgid":"99999996","pid_start":D.process_start_ticks(os.getpid()),
  "pid_observer_ns":namespace,"pid_ns":namespace,
  "launch_outcome":"governed-process-group-drained",
  "group_reap_proof":D.GROUP_REAP_PROOF,"group_reap_pgid":"99999996",
  "attempt_descendant_proof":D.ATTEMPT_DESCENDANT_RESIDUE_PROOF,
  "attempt_descendant_residue":"99999997:2",
  "attempt_descendant_residue_count":"1",
  "attempt_descendant_residue_basis":"terminal-envelope",
  "attempt_descendant_residue_at":"2026-10-02T04:05:30Z",
  "attempt_descendant_observer_ns":namespace,
 })
 return metadata


class ResidueDrainRefreshTest(ControlledConsumerTestCase):
 def setUp(self):
  self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
  self.jobs=Path(self.tmp.name)/"jobs.log"
  self.metadata=residue_sealed_metadata()
  self.attempt=self.metadata["attempt_id"]

 def write(self,status="open",metadata=None):
  self.jobs.write_text(attempt_row(metadata or self.metadata,status)+"\n")
  return self.jobs.read_bytes()

 def row_metadata(self):
  return D.parse_registry_metadata(self.jobs.read_text().strip().split("\t",5)[5])

 def assert_refused(self,state,reason,**mocks):
  original=self.jobs.read_bytes()
  with contextlib.ExitStack() as stack:
   for name,value in mocks.items():
    stack.enter_context(patch_split(D,name,**value))
   result=D.resolve_residue_drain(self.jobs,self.attempt,apply=True)
  self.assertEqual((result["state"],result["changed"]),(state,False),result)
  self.assertTrue(result["reason"].startswith(reason),result)
  self.assertEqual(self.jobs.read_bytes(),original)
  return result

 def test_gone_residue_upgrades_to_the_watchers_clean_drain_keys_only(self):
  original=self.write()
  before=self.row_metadata()
  planned=D.resolve_residue_drain(self.jobs,self.attempt)
  self.assertEqual((planned["state"],planned["changed"]),("drained",False))
  self.assertEqual(self.jobs.read_bytes(),original)
  done=D.resolve_residue_drain(self.jobs,self.attempt,apply=True)
  self.assertEqual((done["state"],done["changed"],done["reason"]),("drained",True,"residue-drain-refreshed"))
  sealed=self.row_metadata()
  changed={key for key in sealed if sealed[key]!=before.get(key)}
  self.assertEqual(changed,{"attempt_descendant_proof"})
  self.assertEqual(sealed["attempt_descendant_proof"],D.ATTEMPT_DESCENDANT_PROOF)
  self.assertEqual(sealed["attempt_descendant_observer_ns"],self.metadata["pid_observer_ns"])
  self.assertEqual(D.attempt_process_quiescence(sealed,terminal_receipt=True).state,"quiescent")

 def test_observer_namespace_mismatch_changes_nothing(self):
  self.write()
  self.assert_refused("unverifiable","residue-observer-namespace-mismatch",
                      process_namespace_identity=dict(return_value="pid:[other]"))

 def test_untagged_group_member_keeps_waiting(self):
  self.write()
  populated=D.ProcessGroupObservation("populated",((4242,"900","S"),))
  self.assert_refused("live","governed-group-live",
                      process_group_observation=dict(return_value=populated),
                      attempt_tagged_descendants=dict(return_value=D.ProcessGroupObservation("empty")))

 def test_unverifiable_scan_changes_nothing(self):
  self.write()
  self.assert_refused("unverifiable","residue-scan-unverifiable:proc-permission-denied",
                      process_group_observation=dict(return_value=D.ProcessGroupObservation("empty")),
                      attempt_tagged_descendants=dict(return_value=D.ProcessGroupObservation(
                       "unverifiable",reason="proc-permission-denied")))

 def test_live_tagged_survivor_is_reported_with_its_pid(self):
  self.write()
  populated=D.ProcessGroupObservation("populated",((4242,"900","S"),))
  result=self.assert_refused("residue-live","attempt-descendant-live",
                             process_group_observation=dict(return_value=D.ProcessGroupObservation("empty")),
                             attempt_tagged_descendants=dict(return_value=populated))
  self.assertEqual(result["live_pids"],[4242])
  with patch_split(D,"attempt_tagged_descendants",return_value=populated):
   self.assertEqual(D.residue_live_pids(self.metadata),(4242,))
  self.assertEqual(D.residue_live_pids({}),())

 def test_row_without_residue_receipt_is_not_applicable(self):
  plain=dict(self.metadata,attempt_descendant_proof=D.ATTEMPT_DESCENDANT_PROOF)
  self.write(metadata=plain)
  self.assert_refused("not-applicable","residue-receipt-absent")

 def test_terminal_row_is_left_to_attempt_cleanup(self):
  self.write("done")
  self.assert_refused("not-applicable","residue-open-row-required")

 def test_row_changed_after_observation_is_not_overwritten(self):
  self.write()
  with patch_split(D,"annotate_attempt_row_if",return_value=False):
   result=D.resolve_residue_drain(self.jobs,self.attempt,apply=True)
  self.assertEqual((result["state"],result["changed"],result["reason"]),
                   ("drained",False,"residue-row-changed"))


@contextlib.contextmanager
def ready_tagged_process(test, attempt):
    """Hold a fixture child after the exec that installed its attempt tag."""
    hold = "import os; os.write(1, b'R'); os.read(0, 1)"
    child = subprocess.Popen([sys.executable, "-c", hold],
                             env={**os.environ, D.ATTEMPT_DESCENDANT_ENV: attempt},
                             stdin=subprocess.PIPE, stdout=subprocess.PIPE)
    try:
        with child.stdout:
            test.assertTrue(select.select([child.stdout], [], [], 10)[0], "tagged child did not start")
            test.assertEqual(child.stdout.read(1), b"R", "tagged child exited before it was ready")
        yield child
    finally:
        child.stdin.close()
        child.terminate()
        child.wait(timeout=5)


class DrainReceiptDeniedEnvironTest(unittest.TestCase):
 """A same-UID process born after a drained attempt whose environment cannot be read
 (one exiting, an sshd session) is outside that attempt once the watcher sealed it
 drained; the sealed receipt is not undone by the current process table."""

 def setUp(self):
  proc=subprocess.Popen([sys.executable,"-c","import time; time.sleep(30)"],start_new_session=True)
  identity=dict(D.process_launch_identity(proc.pid),pgid=str(proc.pid),
                attempt_id=unique_attempt_id("att-drained-denied-environ"),launch_lifecycle="detached")
  proc.terminate();proc.wait(timeout=5)
  self.plain=identity
  self.sealed=dict(identity,launch_outcome="governed-process-group-drained",
                   group_reap_proof=D.GROUP_REAP_PROOF,group_reap_pgid=identity["pgid"],
                   attempt_descendant_proof=D.ATTEMPT_DESCENDANT_PROOF,
                   attempt_descendant_observer_ns=identity["pid_observer_ns"])
  self.assertTrue(D._detached_group_drain_receipt(self.sealed))
  # Born after the attempt: the old rule could only place earlier births outside.
  self.late=subprocess.Popen([sys.executable,"-c","import time; time.sleep(30)"])
  self.addCleanup(self.late.wait,5);self.addCleanup(self.late.terminate)

 def denied(self,error=errno.EACCES):
  real=Path.read_bytes
  target=f"/proc/{self.late.pid}/environ"
  def read_bytes(path):
   if str(path)==target:
    raise PermissionError(error,"denied") if error in {errno.EACCES,errno.EPERM} else OSError(error,"io")
   return real(path)
  return mock.patch.object(Path,"read_bytes",read_bytes)

 def test_a_sealed_drain_is_not_undone_by_a_later_unreadable_environment(self):
  with self.denied():
   self.assertEqual(D.attempt_tagged_descendants(self.sealed).state,"empty")
   for terminal in (True,False):
    verdict=D.attempt_process_quiescence(self.sealed,terminal_receipt=terminal)
    self.assertEqual(verdict.state,"quiescent",(terminal,verdict))
    self.assertEqual(verdict.reason,D._attempt_process_quiescence_impl(self.sealed).reason)

 def test_without_the_receipt_the_same_process_stays_unverifiable(self):
  with self.denied():
   probe=D.attempt_tagged_descendants(self.plain)
   self.assertEqual((probe.state,probe.reason),
                    ("unverifiable",f"procfs-environ:{self.late.pid}:same-uid-unobservable"))
   residue=dict(self.sealed,attempt_descendant_proof=D.ATTEMPT_DESCENDANT_RESIDUE_PROOF)
   self.assertEqual(D.attempt_tagged_descendants(residue).state,"unverifiable")

 def parent_uid(self,uid):
  """The late process's live parent (this test process) reads as running under `uid`."""
  real=Path.read_text
  target=f"/proc/{os.getpid()}/status"
  def read_text(path,*args,**kwargs):
   text=real(path,*args,**kwargs)
   if str(path)==target:
    return "".join(f"Uid:\t{uid}\t{uid}\t{uid}\t{uid}\n" if line.startswith("Uid:") else line+"\n"
                   for line in text.splitlines())
   return text
  return mock.patch.object(Path,"read_text",read_text)

 def test_an_unreadable_process_forked_across_a_uid_boundary_is_outside_the_attempt(self):
  # A VS Code Remote-SSH session: root's `sshd [priv]` forks a non-dumpable `sshd: user@notty`.
  with self.denied(),self.parent_uid(0):
   self.assertEqual(D.attempt_tagged_descendants(self.plain).state,"empty")
   with D.process_table_scan_scope():                   # the batch scan reads the same judgement
    self.assertEqual(D.attempt_tagged_descendants(self.plain).state,"empty")

 def test_an_unreadable_user_service_manager_is_outside_the_attempt(self):
  # `systemd --user` and `(sd-pam)` are non-dumpable and may restart after the attempt began.
  uid=os.getuid()
  real=Path.read_text
  target=f"/proc/{self.late.pid}/cgroup"
  def read_text(path,*args,**kwargs):
   if str(path)==target:
    return f"0::/user.slice/user-{uid}.slice/user@{uid}.service/init.scope\n"
   return real(path,*args,**kwargs)
  with self.denied(),mock.patch.object(Path,"read_text",read_text):
   self.assertEqual(D.attempt_tagged_descendants(self.plain).state,"empty")
   with D.process_table_scan_scope():
    self.assertEqual(D.attempt_tagged_descendants(self.plain).state,"empty")

 def test_an_unreadable_process_under_a_same_uid_parent_stays_unverifiable(self):
  # What an attempt's own descendant looks like: its parent runs as the attempt's user.
  with self.denied(),self.parent_uid(os.getuid()):
   probe=D.attempt_tagged_descendants(self.plain)
   self.assertEqual((probe.state,probe.reason),
                    ("unverifiable",f"procfs-environ:{self.late.pid}:same-uid-unobservable"))
   self.assertEqual(D.attempt_process_quiescence(self.plain,terminal_receipt=True).reason,
                    "attempt-descendant-unverifiable")

 def test_a_readable_tag_is_live_and_another_error_stays_unverifiable(self):
  with ready_tagged_process(self,self.sealed["attempt_id"]) as tagged, self.denied():
   verdict=D.attempt_process_quiescence(self.sealed,terminal_receipt=True)
   self.assertEqual((verdict.state,verdict.reason,verdict.pid),("live","attempt-descendant-live",tagged.pid))
  with self.denied(errno.EIO):
   probe=D.attempt_tagged_descendants(self.sealed)
   self.assertEqual((probe.state,probe.reason),
                    ("unverifiable",f"procfs-environ:{self.late.pid}:{errno.EIO}"))
   self.assertEqual(D.attempt_process_quiescence(self.sealed,terminal_receipt=True).reason,
                    "attempt-descendant-unverifiable")


# A root that forks `levels` descendants one below the other, each `gap` seconds after its
# parent. Flag `h`: the deepest makes itself non-dumpable (its environment then reads EACCES).
# Flag `z`: the root first leaves one exited child unreaped (a zombie, reported as `z <pid>`).
DENIED_CHAIN = (
 "import ctypes, os, sys, time\n"
 "levels, gap, flags = int(sys.argv[1]), float(sys.argv[2]), sys.argv[3]\n"
 "if 'z' in flags:\n"
 "    zombie = os.fork()\n"
 "    if not zombie:\n"
 "        os._exit(0)\n"
 "    os.write(1, b'z %d\\n' % zombie)\n"
 "level = child = 0\n"
 "while level < levels:\n"
 "    time.sleep(gap)\n"
 "    child = os.fork()\n"
 "    if child:\n"
 "        break\n"
 "    level += 1\n"
 "if 'h' in flags and level == levels and ctypes.CDLL(None, use_errno=True).prctl(4, 0, 0, 0, 0) != 0:\n"
 "    os._exit(3)\n"
 "os.write(1, b'%d %d\\n' % (level, os.getpid()))\n"
 "os.read(0, 1)\n"
 "if child:\n"
 "    os.waitpid(child, 0)\n"
 "os._exit(0)\n"
)


@contextlib.contextmanager
def denied_chain(test, levels, *, env, hide=False, zombie=False, extra=()):
    """Yield `{level: (pid, start)}` (and `"z"`) of a running chain whose root has exactly `env` as its dispatch values."""
    base = {key: value for key, value in os.environ.items() if not key.startswith("AGENT_")}
    flags = ("h" if hide else "") + ("z" if zombie else "") or "-"
    root = subprocess.Popen([sys.executable, "-c", DENIED_CHAIN, str(levels), "0.05", flags, *extra],
                            env={**base, **env}, stdin=subprocess.PIPE, stdout=subprocess.PIPE)
    expected = [*range(levels + 1), *(["z"] if zombie else [])]
    found = {}
    try:
        pending = b""
        deadline = time.monotonic() + 10
        while len(found) < len(expected) and time.monotonic() < deadline:
            if not select.select([root.stdout], [], [], 0.5)[0]:
                continue
            chunk = os.read(root.stdout.fileno(), 4096)
            if not chunk:
                break
            *lines, pending = (pending + chunk).split(b"\n")
            for line in lines:
                key, pid = line.decode().split()
                found[key if key == "z" else int(key)] = (int(pid), D.process_start_ticks(int(pid)))
        test.assertEqual(sorted(found, key=str), sorted(expected, key=str), "the process chain did not start")
        yield found
    finally:
        root.stdin.close()
        try:
            root.wait(timeout=5)
        except subprocess.TimeoutExpired:
            for pid, _start in found.values():
                with contextlib.suppress(ProcessLookupError):
                    os.kill(pid, 9)
            root.wait(timeout=5)
        root.stdout.close()


class YoungerTaggedAncestorDeniedEnvironTest(unittest.TestCase):
 """A same-UID process whose environment cannot be read is outside an attempt when its nearest
 readable ancestor, reached over denied same-UID parents only, carries another attempt's tag,
 names this attempt nowhere and was born after the attempt: another task's sandbox. A process
 on that walk that is a zombie, is exiting or could have adopted it, and anything else, keeps
 today's unverifiable answer."""

 def setUp(self):
  proc=subprocess.Popen([sys.executable,"-c","import time; time.sleep(30)"],start_new_session=True)
  self.plain=dict(D.process_launch_identity(proc.pid),pgid=str(proc.pid),
                  attempt_id=unique_attempt_id("att-younger-ancestor"),launch_lifecycle="detached")
  proc.terminate();proc.wait(timeout=5)
  self.other=unique_attempt_id("att-other-task")
  self.own=set()     # this test's processes
  scan_only(self,self.own)
  time.sleep(0.05)   # every chain below is born at a later clock tick than this attempt

 @contextlib.contextmanager
 def chain(self,levels=1,env=None,**kwargs):
  with denied_chain(self,levels,env={D.ATTEMPT_DESCENDANT_ENV:self.other} if env is None else env,
                    **kwargs) as found:
   self.own.update(pid for pid,_start in found.values())
   yield found

 def denied(self,*pids):
  real=Path.read_bytes
  targets={f"/proc/{pid}/environ" for pid in pids}
  def read_bytes(path):
   if str(path) in targets:
    raise PermissionError(errno.EACCES,"denied")
   return real(path)
  return mock.patch.object(Path,"read_bytes",read_bytes)

 def stat_fields(self,change):
  """The ancestor walk's stat reads, `change(fields, pid, nth read of that pid)` applied."""
  real=PROC._stat_fields
  reads={}
  def fields(path):
   pid=int(path.name);reads[pid]=reads.get(pid,0)+1
   return change(list(real(path)),pid,reads[pid])
  return mock.patch.object(PROC,"_stat_fields",fields)

 @staticmethod
 def edit(pid,index,value,when=lambda _nth:True):
  """A `stat_fields` change: field `index` of `pid`'s reads for which `when(nth)` holds becomes `value(old)`."""
  def change(fields,read_pid,nth):
   if read_pid==pid and when(nth):
    fields[index]=value(fields[index])
   return fields
  return change

 @contextlib.contextmanager
 def alias(self,source,target):
  """`/proc/<source>` and its files read as `/proc/<target>`'s."""
  prefix=f"/proc/{source}"
  def moved(path):
   text=str(path)
   return Path(f"/proc/{target}"+text[len(prefix):]) if text==prefix or text.startswith(prefix+"/") else path
  read_text,read_bytes,stat_=Path.read_text,Path.read_bytes,Path.stat
  with mock.patch.object(Path,"read_text",lambda path,*a,**k:read_text(moved(path),*a,**k)), \
       mock.patch.object(Path,"read_bytes",lambda path:read_bytes(moved(path))), \
       mock.patch.object(Path,"stat",lambda path,*a,**k:stat_(moved(path),*a,**k)):
   yield

 def probes(self,metadata,preserved=frozenset(),**kwargs):
  """Single-shot and batch answers for the same row."""
  single=D.attempt_tagged_descendants(metadata,preserved=preserved,**kwargs)
  with D.process_table_scan_scope():
   batch=D.attempt_tagged_descendants(metadata,preserved=preserved,**kwargs)
  self.assertEqual((single.state,single.reason,single.blocker),(batch.state,batch.reason,batch.blocker))
  return single

 def unverifiable(self,metadata,pid,preserved=frozenset(),**kwargs):
  probe=self.probes(metadata,preserved,**kwargs)
  self.assertEqual((probe.state,probe.reason,probe.blocker),
                   ("unverifiable",f"procfs-environ:{pid}:same-uid-unobservable",f"blocker_pid={pid}"))

 def test_an_unreadable_process_under_a_younger_ancestor_of_another_attempt_is_outside_the_attempt(self):
  with self.chain() as chain,self.denied(chain[1][0]):
   self.assertGreater(int(chain[0][1]),int(self.plain["pid_start"]))
   self.assertEqual(self.probes(self.plain).state,"empty")
   self.assertEqual(D.attempt_process_quiescence(self.plain,terminal_receipt=True).state,"quiescent")

 def run_as(self,pid,uid):
  """`pid` reads as running under `uid`."""
  real=Path.read_text
  target=f"/proc/{pid}/status"
  def read_text(path,*args,**kwargs):
   text=real(path,*args,**kwargs)
   if str(path)==target:
    return "".join(f"Uid:\t{uid}\t{uid}\t{uid}\t{uid}\n" if line.startswith("Uid:") else line+"\n"
                   for line in text.splitlines())
   return text
  return mock.patch.object(Path,"read_text",read_text)

 def test_an_unreadable_child_of_an_unreadable_session_across_a_uid_boundary_is_outside_the_attempt(self):
  # 12-29: another machine mounted a folder here over ssh. root's `sshd [priv]` forks `sshd: user@notty`,
  # which forks `sftp-server`; neither shows its environment, and the mount keeps both for days.
  with self.chain(2,env={}) as chain,self.denied(chain[1][0],chain[2][0]),self.run_as(chain[0][0],0):
   self.assertGreater(int(chain[0][1]),int(self.plain["pid_start"]))
   self.assertEqual(self.probes(self.plain).state,"empty")
   self.assertEqual(D.attempt_process_quiescence(self.plain,terminal_receipt=True).state,"quiescent")

 def test_only_unreadable_parents_that_forked_it_lead_to_the_uid_boundary(self):
  # A readable parent on the way is what an attempt's own unreadable child hangs under.
  with self.chain(2,env={}) as chain,self.denied(chain[2][0]),self.run_as(chain[0][0],0):
   self.unverifiable(self.plain,chain[2][0])
  # A parent that may have adopted it never gave it its environment.
  with self.chain(2,env={},extra=("/opt/hearting/utilities/model-worker-governor.py",)) as chain, \
       self.denied(chain[1][0],chain[2][0]),self.run_as(chain[0][0],0):
   self.unverifiable(self.plain,chain[2][0])
  # No other UID above: every parent runs as the attempt's user.
  with self.chain(2,env={}) as chain,self.denied(chain[1][0],chain[2][0]):
   probe=self.probes(self.plain)
   self.assertEqual((probe.state,probe.blocker.rpartition("+")[2]),("unverifiable","1"))
  with self.chain(2,env={}) as chain,self.denied(chain[1][0],chain[2][0]),self.run_as(chain[0][0],0):
   parent,child=chain[1][0],chain[2]
   second=lambda nth:nth%2==0                             # each walk reads the parent before and after its environment
   for name,change in {
    # A parent younger than its child holds a reused number.
    "parent-younger":self.edit(parent,19,lambda _start:str(int(child[1])+1)),
    # An unreadable `systemd --user` hangs under init, and holds the orphans it adopted.
    "parent-under-init":self.edit(parent,1,lambda _ppid:"1"),
    # A readable parent that ends while it is read is denied like an unreadable one.
    "parent-ended-while-read":self.edit(parent,0,lambda _state:"Z",when=second),
    "parent-replaced-while-read":self.edit(parent,19,lambda start:str(int(start)-1),when=second),
   }.items():
    with self.subTest(name),self.stat_fields(change):
     self.unverifiable(self.plain,child[0])

 def test_two_unreadable_levels_under_a_younger_tagged_ancestor_are_outside_the_attempt(self):
  # A network sandbox's outer stage and its fork child, both denied.
  with self.chain(2) as chain,self.denied(chain[1][0],chain[2][0]):
   probe=self.probes(self.plain)
   self.assertEqual((probe.state,probe.blocker),("empty",""))

 def test_an_unreadable_orphan_under_an_older_tagged_subreaper_stays_unverifiable(self):
  # An ancestor no younger than the attempt may be its launch path (a governor that adopted its orphan).
  with self.chain() as chain,self.denied(chain[1][0]):
   for born in (chain[0][1],str(int(chain[0][1])+1)):
    self.unverifiable(dict(self.plain,pid_start=born),chain[1][0])

 def test_an_ancestor_that_may_have_adopted_the_process_keeps_it_unverifiable(self):
  # A Hearting subreaper or a PID-namespace init may hold an orphan whose environment it never gave.
  with self.chain(extra=("/opt/hearting/utilities/model-worker-governor.py",)) as chain,self.denied(chain[1][0]):
   self.unverifiable(self.plain,chain[1][0])
  with self.chain() as chain,self.denied(chain[1][0]):
   real=Path.read_text
   target=f"/proc/{chain[0][0]}/status"
   def read_text(path,*args,**kwargs):
    text=real(path,*args,**kwargs)
    if str(path)==target:
     return "".join(f"NSpid:\t{chain[0][0]}\t1\n" if line.startswith("NSpid:") else line+"\n"
                    for line in text.splitlines())
    return text
   with mock.patch.object(Path,"read_text",read_text):
    self.unverifiable(self.plain,chain[1][0])

 def test_an_ancestor_that_names_this_attempt_keeps_the_process_unverifiable(self):
  own=self.plain["attempt_id"]
  with self.chain(env={D.ATTEMPT_DESCENDANT_ENV:own}) as chain,self.denied(chain[1][0]):
   self.assertEqual(self.probes(self.plain).state,"populated")   # the ancestor is this attempt's member
   self.unverifiable(self.plain,chain[1][0],preserved=frozenset({chain[0]}))
  with self.chain(env={D.ATTEMPT_DESCENDANT_ENV:self.other,"AGENT_DISPATCH_PARENT_ATTEMPT_ID":own}) as chain, \
       self.denied(chain[1][0]):
   self.unverifiable(self.plain,chain[1][0])   # a worker this attempt launched

 def test_an_untagged_or_unstable_ancestor_chain_keeps_todays_answer(self):
  for env in ({},{D.ATTEMPT_DESCENDANT_ENV:""}):
   with self.subTest(env=env),self.chain(env=env) as chain,self.denied(chain[1][0]):
    self.unverifiable(self.plain,chain[1][0])
  with self.chain() as chain,self.denied(chain[1][0]):
   root,child=chain[0][0],chain[1][0]
   edit,later=self.edit,lambda start:str(int(start)+1)
   first,second=(lambda nth:nth%2==1),(lambda nth:nth%2==0)   # each walk reads the child, then rereads it
   def fail(fields,read_pid,_nth):
    if read_pid==root:
     raise OSError(errno.EIO,"io")
    return fields
   variants={
    "parent-younger-than-child":edit(root,19,lambda _start:later(chain[1][1])),
    "parent-is-init":edit(child,1,lambda _ppid:"1"),
    "parent-exiting":edit(root,6,lambda flags:str(int(flags)|0x4)),
    "parent-zombie":edit(root,0,lambda _state:"Z"),
    "child-start-changed-before-the-walk":edit(child,19,later,when=first),
    "child-start-changed-while-reread":edit(child,19,later,when=second),
    "parent-start-changed-while-reread":edit(root,19,later,when=second),
    "child-ppid-changed-while-reread":edit(child,1,later,when=second),
    "read-failed-while-walking":fail,
   }
   for name,change in variants.items():
    with self.subTest(name),self.stat_fields(change):
     self.unverifiable(self.plain,child)
   real=Path.stat
   def other_uid(path,*args,**kwargs):
    result=real(path,*args,**kwargs)
    if str(path)==f"/proc/{root}":
     values=list(result[:10]);values[4]=result.st_uid+1
     return os.stat_result(values)
    return result
   with self.subTest("parent-under-another-uid"),mock.patch.object(Path,"stat",other_uid):
    self.unverifiable(self.plain,child)

 def test_a_real_non_dumpable_child_of_a_younger_other_attempt_process_is_outside(self):
  with self.chain(hide=True) as chain:
   parent,child=chain[0],chain[1]
   try:
    Path(f"/proc/{child[0]}/environ").read_bytes()
   except PermissionError:
    pass
   else:
    self.skipTest("this observer reads a non-dumpable process's environment")
   self.assertGreater(int(parent[1]),int(self.plain["pid_start"]))
   self.assertEqual(self.probes(self.plain).state,"empty")
   # The same structure seen by an attempt born after that parent and no later than the child.
   probe=self.probes(dict(self.plain,pid_start=str(int(parent[1])+1)))
   self.assertEqual((probe.state,probe.reason),
                    ("unverifiable",f"procfs-environ:{child[0]}:same-uid-unobservable"))

 def test_a_parent_numbered_one_ends_the_walk(self):
  # Here /proc/1 reads as the younger tagged ancestor itself: only `ppid > 1` stops the walk.
  with self.chain() as chain,self.denied(chain[1][0]):
   root,child=chain[0][0],chain[1][0]
   with self.alias(1,root),self.stat_fields(self.edit(child,1,lambda _ppid:"1")):
    self.unverifiable(self.plain,child)

 def test_the_walk_takes_at_most_sixteen_parents(self):
  for levels,state in ((16,"empty"),(17,"unverifiable")):
   with self.subTest(levels=levels),self.chain(levels) as chain, \
        self.denied(*(chain[level][0] for level in range(1,levels+1))):
    if state=="empty":
     self.assertEqual(self.probes(self.plain).state,"empty")
    else:   # only the deepest needs a seventeenth parent
     self.unverifiable(self.plain,chain[levels][0])

 def test_the_rule_needs_the_namespace_that_recorded_the_attempt(self):
  # A host-like observer of extinct namespaces may still judge older births, never this rule.
  with self.chain() as chain,self.denied(chain[1][0]), \
       patch_split(D,"attempt_scan_namespace_authority",return_value=False), \
       patch_split(D,"_current_observer_is_host_like",return_value=True), \
       patch_split(D,"namespace_gone",return_value="extinct"):
   self.unverifiable(self.plain,chain[1][0],host_complete=True)

 def test_a_zombie_parent_ends_the_walk(self):
  # The parent the child's stat named can exit before its own reads: a zombie's environment reads
  # EACCES like a denied parent's, and walking past it would reach a parent it never forked from.
  with self.chain(zombie=True) as chain,self.denied(chain[1][0]):
   zombie,child=chain["z"][0],chain[1][0]
   self.assertEqual(PROC._stat_fields(Path(f"/proc/{zombie}"))[0],"Z")
   with self.assertRaises(PermissionError):
    Path(f"/proc/{zombie}/environ").read_bytes()
   with self.stat_fields(self.edit(child,1,lambda _ppid:str(zombie))):
    self.unverifiable(self.plain,child)

 def test_an_orphan_under_a_real_observation_subreaper_stays_unverifiable(self):
  # `worktree-cleanup.py _observe` is a subreaper: an orphan it adopted never inherited its tag.
  orphan=("import ctypes, os, sys, time\n"
          "if os.fork():\n"
          "    os._exit(0)\n"
          "assert ctypes.CDLL(None, use_errno=True).prctl(4, 0, 0, 0, 0) == 0\n"
          "time.sleep(0.2)\n"
          "open(sys.argv[1] + '.part', 'w').write('%d %d' % (os.getpid(), os.getppid()))\n"
          "os.rename(sys.argv[1] + '.part', sys.argv[1])\n"
          "for _ in range(400):\n"
          "    if os.path.exists(sys.argv[2]):\n"
          "        break\n"
          "    time.sleep(0.05)\n")
  hold=("import os, subprocess, sys, time\n"
        "ready, release, tag, orphan = sys.argv[1:5]\n"
        "subprocess.run([sys.executable, orphan, ready, release],\n"
        "               env={**os.environ, 'AGENT_DISPATCH_ATTEMPT_ID': tag})\n"
        "for _ in range(400):\n"
        "    if os.path.exists(release):\n"
        "        break\n"
        "    time.sleep(0.05)\n")
  with tempfile.TemporaryDirectory() as tmp:
   tmp=Path(tmp);ready,release=tmp/"ready",tmp/"release"
   (tmp/"orphan.py").write_text(orphan);(tmp/"hold.py").write_text(hold)
   base={key:value for key,value in os.environ.items() if not key.startswith("AGENT_")}
   argv=[sys.executable,str(tmp/"hold.py"),str(ready),str(release),self.plain["attempt_id"],str(tmp/"orphan.py")]
   observer=subprocess.Popen([sys.executable,str(ROOT/"utilities"/"worktree-cleanup.py"),"_observe","20",
                              json.dumps(argv)],env={**base,D.ATTEMPT_DESCENDANT_ENV:self.other},
                             stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
   orphan_identity=None
   try:
    deadline=time.monotonic()+10
    while not ready.exists() and time.monotonic()<deadline:
     time.sleep(0.05)
    pid,ppid=map(int,ready.read_text().split())
    orphan_identity=(pid,D.process_start_ticks(pid))
    self.own.add(pid)
    self.assertEqual(ppid,observer.pid)   # adopted, still carrying this attempt's tag
    try:
     Path(f"/proc/{pid}/environ").read_bytes()
    except PermissionError:
     pass
    else:
     self.skipTest("this observer reads a non-dumpable process's environment")
    self.unverifiable(self.plain,pid)
   finally:
    release.touch()
    try:
     observer.wait(timeout=30)
    except subprocess.TimeoutExpired:
     observer.kill();observer.wait(timeout=5)
    # The orphan sees the release file within 0.05 s; end it here before its directory goes.
    deadline=time.monotonic()+5
    while orphan_identity and D.process_start_ticks(orphan_identity[0])==orphan_identity[1]:
     if time.monotonic()>deadline:
      with contextlib.suppress(ProcessLookupError):
       os.kill(orphan_identity[0],9)
      break
     time.sleep(0.05)

 def test_the_adopter_names_cover_every_subreaper_in_the_repository(self):
  # A new subreaper fails here until `_SUBREAPER_SCRIPTS` names it or this says why no name can.
  unnamed={"first-journey.py":"runs its subreaper as `python3 -c` under `clean_env`, which has no attempt tag"}
  listed=subprocess.run(["git","-C",str(ROOT),"ls-files","-z"],capture_output=True)
  if listed.returncode:
   self.skipTest("not a git checkout")
  import re
  site=re.compile(r"prctl\(\s*[\w.:]*?(?:\b36\b|PR_SET_CHILD_SUBREAPER\b)|(?<!def )\b_?become_subreaper\(")
  found={}
  for name in filter(None,listed.stdout.decode().split("\0")):
   path=Path(name)
   if (path.suffix==".md" or path.parts[0]=="docs" or "tests" in path.parts or ".test." in path.name
       or path.name.startswith("test_") or path.name.endswith("_test.py")):
    continue
   try:
    text=(ROOT/path).read_text(encoding="utf-8")
   except (OSError,UnicodeDecodeError):
    continue
   if site.search(text):
    found.setdefault(path.name,[]).append(name)
  self.assertEqual(set(found)-set(unnamed),set(PROC._SUBREAPER_SCRIPTS),found)
  self.assertLessEqual(set(unnamed),set(found),found)


class DeniedLateProcess(unittest.TestCase):
 """An ended attempt beside one same-UID process born after it whose environment cannot be read."""

 def setUp(self):
  proc=subprocess.Popen([sys.executable,"-c","import time; time.sleep(30)"],start_new_session=True)
  self.plain=dict(D.process_launch_identity(proc.pid),pgid=str(proc.pid),
                  attempt_id=unique_attempt_id("att-launch-cgroup"),launch_lifecycle="detached")
  proc.terminate();proc.wait(timeout=5)
  self.late=subprocess.Popen([sys.executable,"-c","import time; time.sleep(30)"])
  self.addCleanup(self.late.wait,5);self.addCleanup(self.late.terminate)
  self.own={self.late.pid}
  scan_only(self,self.own)

 def denied(self):
  real=Path.read_bytes
  target=f"/proc/{self.late.pid}/environ"
  def read_bytes(path):
   if str(path)==target:
    raise PermissionError(errno.EACCES,"denied")
   return real(path)
  return mock.patch.object(Path,"read_bytes",read_bytes)

 def shown(self,name,content):
  """What `/proc/<late>/<name>` reads as: a text, or an error to raise."""
  real=Path.read_text
  target=f"/proc/{self.late.pid}/{name}"
  def read_text(p,*args,**kwargs):
   if str(p)==target:
    if isinstance(content,Exception):
     raise content
    return content
   return real(p,*args,**kwargs)
  return mock.patch.object(Path,"read_text",read_text)

 def probes(self,metadata):
  """Single-shot and batch answers for the same row."""
  single=D.attempt_tagged_descendants(metadata)
  with D.process_table_scan_scope():
   batch=D.attempt_tagged_descendants(metadata)
  self.assertEqual((single.state,single.reason),(batch.state,batch.reason))
  return single

 def unverifiable(self,metadata):
  probe=self.probes(metadata)
  self.assertEqual((probe.state,probe.reason),
                   ("unverifiable",f"procfs-environ:{self.late.pid}:same-uid-unobservable"))


class LaunchCgroupDeniedEnvironTest(DeniedLateProcess):
 """A same-UID process whose environment cannot be read is outside the attempt when it runs in a
 systemd service unit or a login session disjoint from the cgroup recorded at launch; anything else stays unverifiable."""

 LAUNCH="/user.slice/user-1000.slice/session-7.scope"
 NS="cgroup:[4026531835]"
 DBUS="/user.slice/user-1000.slice/user@1000.service/dbus.service"

 def setUp(self):
  super().setUp()
  self.recorded=dict(self.plain,**D.launch_cgroup_values(self.LAUNCH,self.NS))

 def cgroup(self,path):
  return self.shown("cgroup",f"0::{path}\n")

 def same_ns(self,namespace=None):
  return patch_split(D,"process_cgroup_namespace_identity",return_value=namespace or self.NS)

 def test_a_denied_process_inside_the_launch_cgroup_stays_unverifiable(self):
  for path in (self.LAUNCH,self.LAUNCH+"/sub"):
   with self.denied(),self.cgroup(path),self.same_ns():
    self.unverifiable(self.recorded)
    self.assertEqual(D.attempt_process_quiescence(self.recorded,terminal_receipt=True).reason,
                     "attempt-descendant-unverifiable")

 def test_a_denied_service_born_after_launch_outside_the_launch_cgroup_is_not_a_descendant(self):
  for path in (self.DBUS,"/user.slice/user-1000.slice/user@1000.service/app.slice/gnome-keyring.service"):
   with self.denied(),self.cgroup(path),self.same_ns():
    self.assertEqual(self.probes(self.recorded).state,"empty")
    self.assertEqual(D.attempt_process_quiescence(self.recorded,terminal_receipt=True).state,"quiescent")

 def test_a_denied_process_in_another_login_session_is_not_a_descendant(self):
  # a training started over ssh while the attempt ran: launched from a terminal server's service, or from a login itself
  served=dict(self.plain,**D.launch_cgroup_values("/user.slice/user-1000.slice/user@1000.service",self.NS))
  for path in ("/user.slice/user-1000.slice/session-8.scope","/user.slice/user-1000.slice/session-c2.scope"):
   for recorded in (self.recorded,served):
    with self.denied(),self.cgroup(path),self.same_ns():
     self.assertEqual(self.probes(recorded).state,"empty")
     self.assertEqual(D.attempt_process_quiescence(recorded,terminal_receipt=True).state,"quiescent")

 def test_a_disjoint_scope_a_user_can_open_stays_unverifiable(self):
  for path in ("/user.slice/user-1000.slice/user@1000.service/app.slice/vte-spawn-1.scope",
               "/user.slice/user-1000.slice/user@1000.service/app.slice/session-8.scope",
               "/user.slice/user-1000.slice/user@1000.service/app.slice/run-u8.scope",
               "/user.slice/user-1000.slice/session-8.scope/below"):
   with self.denied(),self.cgroup(path),self.same_ns():
    self.unverifiable(self.recorded)

 def test_a_row_without_a_launch_cgroup_keeps_todays_answer(self):
  with self.denied(),self.cgroup(self.DBUS),self.same_ns():
   self.unverifiable(self.plain)
   self.assertEqual(D.attempt_process_quiescence(self.plain,terminal_receipt=True).reason,
                    "attempt-descendant-unverifiable")

 def test_another_cgroup_namespace_or_an_enclosing_launch_cgroup_never_excludes(self):
  with self.denied(),self.cgroup(self.DBUS):
   with self.same_ns("cgroup:[1]"):
    self.unverifiable(self.recorded)
   with self.same_ns():
    self.unverifiable(dict(self.plain,**D.launch_cgroup_values("/",self.NS)))
    self.unverifiable(dict(self.plain,**D.launch_cgroup_values(self.DBUS+"/x",self.NS)))
    self.unverifiable(dict(self.recorded,launch_cgroup_b64="!!not-base64!!"))
    for malformed in ("L3g=!!!","L3g=garbage"):
     self.unverifiable(dict(self.recorded,launch_cgroup_b64=malformed))
    self.unverifiable(dict(self.recorded,launch_cgroup_ns=""))

 def test_a_readable_tag_still_wins_over_a_service_cgroup(self):
  with ready_tagged_process(self,self.recorded["attempt_id"]) as tagged, \
       self.denied(),self.cgroup(self.DBUS),self.same_ns():
   self.own.add(tagged.pid)
   verdict=D.attempt_process_quiescence(self.recorded,terminal_receipt=True)
   self.assertEqual((verdict.state,verdict.reason,verdict.pid),("live","attempt-descendant-live",tagged.pid))

 def test_a_changed_start_between_reads_is_not_excluded(self):
  real=Path.read_text
  target=f"/proc/{self.late.pid}/stat"
  reads=[]
  def read_text(path,*args,**kwargs):
   text=real(path,*args,**kwargs)
   if str(path)==target:
    reads.append(text)
    if len(reads)>1:   # the cgroup re-check sees another incarnation of the pid
     head,_,tail=text.rpartition(") ")
     fields=tail.split();fields[19]=str(int(fields[19])+1)
     return head+") "+" ".join(fields)
   return text
  with self.denied(),self.cgroup(self.DBUS),self.same_ns(),mock.patch.object(Path,"read_text",read_text):
   probe=D.attempt_tagged_descendants(self.recorded)
  self.assertGreater(len(reads),1)
  self.assertEqual((probe.state,probe.reason),
                   ("unverifiable",f"procfs-environ:{self.late.pid}:same-uid-unobservable"))


class LaunchUserNamespaceDeniedEnvironTest(DeniedLateProcess):
 """A same-UID process whose environment cannot be read is outside the attempt when it lives outside
 the user namespace the attempt was launched in, and only if this observer is in that same one. `quiescence_lineage_fact.test.py` U1-U3 runs it under a real bwrap."""

 HERE="user:[4026533507]"
 OUTSIDE="         0 4294967295 4294967295\n"   # the initial namespace, read from one that maps one id

 def setUp(self):
  super().setUp()
  self.recorded=dict(self.plain,launch_user_ns=self.HERE)

 def uid_map(self,text):
  return self.shown("uid_map",text)

 def observer_in(self,namespace):
  return patch_split(D,"process_user_namespace_identity",return_value=namespace)

 def test_a_process_outside_the_namespace_of_launch_and_observer_is_not_a_descendant(self):
  for text in (self.OUTSIDE,"0 1000 1\n1 4294967295 65536\n"):
   with self.subTest(uid_map=text),self.denied(),self.uid_map(text),self.observer_in(self.HERE):
    self.assertEqual(self.probes(self.recorded).state,"empty")
    self.assertEqual(D.attempt_process_quiescence(self.recorded,terminal_receipt=True).state,"quiescent")

 def test_a_launch_recorded_elsewhere_or_nowhere_keeps_todays_answer(self):
  with self.denied(),self.uid_map(self.OUTSIDE):
   with self.observer_in(self.HERE):
    self.unverifiable(self.plain)
    self.unverifiable(dict(self.recorded,launch_user_ns=""))
    self.unverifiable(dict(self.recorded,launch_user_ns="user:[4026531837]"))
   with self.observer_in(""):   # an observer that cannot name its own namespace
    self.unverifiable(dict(self.recorded,launch_user_ns=""))
    self.unverifiable(self.recorded)

 def test_a_process_that_may_be_inside_stays_unverifiable(self):
  for text in ("1000 1000 1\n","0 1000 1\n","","malformed\n",PermissionError(errno.EACCES,"denied"),
               FileNotFoundError(errno.ENOENT,"gone")):
   with self.subTest(uid_map=text),self.denied(),self.uid_map(text),self.observer_in(self.HERE):
    self.unverifiable(self.recorded)

 def test_a_readable_tag_still_wins(self):
  with ready_tagged_process(self,self.recorded["attempt_id"]) as tagged, \
       self.denied(),self.uid_map(self.OUTSIDE),self.observer_in(self.HERE):
   self.own.add(tagged.pid)
   verdict=D.attempt_process_quiescence(self.recorded,terminal_receipt=True)
   self.assertEqual((verdict.state,verdict.reason,verdict.pid),("live","attempt-descendant-live",tagged.pid))


class CancellationReceiptWedgeTest(unittest.TestCase):
 def test_namespace_local_row_with_no_receipt_stays_incomplete(self):
  # C-9 (regression). An observer that cannot prove the recorded namespace
  # gone (a sandbox, or any non-host procfs) still wedges on the receipt. A
  # host-like observer that does prove it is NamespaceExtinctQuiescenceTest.
  metadata=direct_extinct_metadata()
  with patch_split(D,"namespace_gone",return_value="unverifiable"):
   self.assertEqual(
    D.attempt_process_quiescence(metadata,terminal_receipt=True),
    D.ProcessQuiescence("unverifiable","post-exit-receipt-incomplete"))

 def _sealed_cancellation_metadata(self):
  metadata=extinct_metadata()
  empty=D.ProcessGroupObservation("empty")
  with patch_split(D,"process_group_observation",return_value=empty), \
       patch_split(D,"attempt_tagged_descendants",return_value=empty), \
       patch_split(D,"attempt_scan_namespace_authority",return_value=False), \
       patch_split(D,"observer_namespace_extinct",return_value="extinct"):
   proof=D.prove_attempt_quiescence(
    metadata,max_wait_seconds=0,allow_namespace_extinct=True)
  with tempfile.TemporaryDirectory() as td:
   jobs=Path(td)/"jobs.log"
   jobs.write_text(attempt_row(metadata)+"\n",encoding="utf-8")
   D.seal_cancellation_quiescence_receipt(jobs,metadata["attempt_id"],proof)
   sealed=D.parse_registry_metadata(jobs.read_text().strip().split("\t",5)[5])
  return sealed,proof

 def test_sealed_cancellation_receipt_clears_the_wedge(self):
  # C-10
  sealed,_=self._sealed_cancellation_metadata()
  with patch_split(D,"_attempt_process_quiescence_impl") as impl:
   impl.return_value=D.ProcessQuiescence("quiescent","")
   result=D.attempt_process_quiescence(sealed,terminal_receipt=True)
  self.assertNotEqual(result.reason,"post-exit-receipt-incomplete")

 def test_partial_seal_still_wedges(self):
  # C-11
  sealed,_=self._sealed_cancellation_metadata()
  partial={**sealed,"quiescence_pgid_proof":"garbage"}
  # As C-9: the wedge belongs to an observer that cannot see the namespace.
  with patch_split(D,"namespace_gone",return_value="unverifiable"):
   self.assertEqual(
    D.attempt_process_quiescence(partial,terminal_receipt=True).reason,
    "post-exit-receipt-incomplete")

 def test_cancellation_receipt_is_not_a_post_exit_receipt(self):
  # C-12 (SD-79 negative)
  sealed,_=self._sealed_cancellation_metadata()
  self.assertEqual(D._post_exit_receipt_reason(sealed),"")
  self.assertEqual(D.cancellation_receipt_reason(sealed),"cancellation-receipt-sealed")


class CancellationSealSourceValidatorTest(unittest.TestCase):
 def test_extinct_source_rejects_a_nonempty_portable_digest(self):
  # C-13
  metadata=extinct_metadata()
  with tempfile.TemporaryDirectory() as td:
   jobs=Path(td)/"jobs.log"
   jobs.write_text(attempt_row(metadata)+"\n",encoding="utf-8")
   binding_digest=D._cancellation_quiescence_binding_digest(metadata)
   proof=D.QuiescenceProof(
    True,"cancellation-quiescence-proven",metadata["attempt_id"],
    "namespace-extinct",41,"empty","empty",True,binding_digest,
    portable_receipt_digest="sha256:"+"a"*64)
   with self.assertRaises(D.DispatchContractError) as caught:
    D.seal_cancellation_quiescence_receipt(jobs,metadata["attempt_id"],proof)
   self.assertEqual(
    caught.exception.reason,"cancellation-quiescence-proof-source-invalid")

 def test_extinct_source_seal_is_idempotent(self):
  # C-14
  metadata=extinct_metadata()
  empty=D.ProcessGroupObservation("empty")
  with patch_split(D,"process_group_observation",return_value=empty), \
       patch_split(D,"attempt_tagged_descendants",return_value=empty), \
       patch_split(D,"attempt_scan_namespace_authority",return_value=False), \
       patch_split(D,"observer_namespace_extinct",return_value="extinct"):
   proof=D.prove_attempt_quiescence(
    metadata,max_wait_seconds=0,allow_namespace_extinct=True)
  with tempfile.TemporaryDirectory() as td:
   jobs=Path(td)/"jobs.log"
   jobs.write_text(attempt_row(metadata)+"\n",encoding="utf-8")
   first=D.seal_cancellation_quiescence_receipt(jobs,metadata["attempt_id"],proof)
   second=D.seal_cancellation_quiescence_receipt(jobs,metadata["attempt_id"],proof)
  self.assertEqual(first,second)

 def test_receipt_digest_is_stable_against_a_hard_coded_expected_value(self):
  # C-15 (proves no key was added to the receipt record)
  metadata=extinct_metadata("att-digest-stability")
  binding_digest=D._cancellation_quiescence_binding_digest(metadata)
  proof=D.QuiescenceProof(
   True,"cancellation-quiescence-proven",metadata["attempt_id"],
   "namespace-extinct",41,"empty","empty",True,binding_digest)
  record=D._cancellation_quiescence_receipt_record(metadata,proof)
  digest=D._canonical_sha256(record)
  self.assertEqual(set(record),{
   "contract_version","receipt_type","attempt_id","route_id","route_hash",
   "node_or_group_leg","proof_source","binding_digest","process_group",
   "attempt_tagged_descendants","namespace_authority","portable_receipt_digest",
  })
  # Recomputing from the same inputs must reproduce the exact same digest --
  # any future key addition to the record would change this value.
  self.assertEqual(D._canonical_sha256(record),digest)


class StageAdvanceClaimTest(unittest.TestCase):
 """SD-110 A-4/A-11: `claim_stage_advance`'s CAS store, and the fail-closed
 handoff of cancelled/receiptless successor rows back to SD-105/106."""

 def test_A4_duplicate_successor_claim_conflicts_zero_processes(self):
  with tempfile.TemporaryDirectory() as td:
   jobs=Path(td)/"jobs.log"
   jobs.write_text("",encoding="utf-8")
   D.claim_stage_advance(
    jobs,stage_advance_id="sadv-"+"a"*64,route_hash="sha256:"+"1"*64,
    successor_node="execute",advance_generation=0,
    source_route_id="rt-a4",predecessor_attempt_id="att-first")
   with self.assertRaises(D.DispatchContractError) as ctx:
    D.claim_stage_advance(
     jobs,stage_advance_id="sadv-"+"b"*64,route_hash="sha256:"+"1"*64,
     successor_node="execute",advance_generation=0,
     source_route_id="rt-a4",predecessor_attempt_id="att-second")
  self.assertEqual(ctx.exception.reason,"stage-advance-claim-conflict")

 def test_A4_same_stage_advance_id_replays_the_same_claim(self):
  with tempfile.TemporaryDirectory() as td:
   jobs=Path(td)/"jobs.log"
   jobs.write_text("",encoding="utf-8")
   kwargs=dict(
    stage_advance_id="sadv-"+"c"*64,route_hash="sha256:"+"2"*64,
    successor_node="test",advance_generation=0,
    source_route_id="rt-a4b",predecessor_attempt_id="att-only")
   first=D.claim_stage_advance(jobs,**kwargs)
   second=D.claim_stage_advance(jobs,**kwargs)
  self.assertTrue(second.replayed)
  self.assertEqual(first.successor_attempt_id,second.successor_attempt_id)
  self.assertEqual(first.claim_key,second.claim_key)

 def test_A11_cancelled_successor_row_is_started_not_reclaimable(self):
  # A cancelled/receiptless successor row must still count as "started" so
  # `runnable_successors` (dispatch_stage_advance.py) never reclaims it --
  # its recovery is SD-106's same-node retry, never stage advance
  # (plan-check round 1, non-blocking finding 1).
  import dispatch_stage_advance as SA
  with tempfile.TemporaryDirectory() as td:
   jobs=Path(td)/"jobs.log"
   route_hash="sha256:"+"a"*64
   metadata_cancelled=(
    "route_id=rt-a11,route_node=execute,route_hash="+route_hash+","
    "note=automatic-receipt-unavailable-v1")
   metadata_receiptless=(
    "route_id=rt-a11,route_node=impl-review,route_hash="+route_hash+","
    "note=operator-receiptless-cancel-v1")
   metadata_intent_only=(
    "route_id=rt-a11,route_node=test,route_hash="+route_hash+",cancellation_intent=1")
   lines=[
    "\t".join(["job","done","worktree","worktree","slug",metadata_cancelled]),
    "\t".join(["job","done","worktree","worktree","slug",metadata_receiptless]),
    "\t".join(["job","open","worktree","worktree","slug",metadata_intent_only]),
   ]
   jobs.write_text("\n".join(lines)+"\n",encoding="utf-8")
   started=SA.started_nodes(jobs,"rt-a11",route_hash)
  self.assertEqual(started,frozenset({"execute","impl-review","test"}))


class DispatchStateModeEnforcementTest(unittest.TestCase):
 """B-12: new dispatch root 0700 / new migration-journal 0600; an existing
 wide mode is a typed refusal, never a chmod. `geteuid()==0` leaves the
 negative fixtures SKIP=unproven -- root bypasses POSIX permission checks.

 Mode enforcement in `ensure_global_registry_writable` is scoped to the
 stable per-user dispatch root only (`_is_stable_dispatch_root`), so every
 fixture here pins `HOME` to make `jobs.parent` resolve to that root -- a
 non-stable dispatch root (Codex bundle, legacy release/checkout, or any
 other fixture-owned tree) keeps the historical mode-agnostic mkdir, proven
 unaffected by the dedicated non-stable test below and the unrelated
 suites this mode enforcement must not regress."""
 # `stable_state_root` reads HARNESS_STATE_ROOT -> XDG_STATE_HOME -> HOME in
 # that order, so pinning HOME alone leaves an ambient XDG_STATE_HOME (or an
 # installer-owned HARNESS_STATE_ROOT) owning the real stable root --
 # `_is_stable_dispatch_root(self._stable_jobs.parent)` then reads false and
 # mode enforcement never fires. Pin the whole chain, per the isolation
 # pattern in `dispatch_state_root_rotation.test.py`.
 _STABLE_ROOT_ENV=("HOME","XDG_STATE_HOME","HARNESS_STATE_ROOT")
 def setUp(self):
  self._tmp=tempfile.TemporaryDirectory()
  self._home=Path(self._tmp.name)/"home"; self._home.mkdir()
  self._stable_jobs=self._home/".local"/"state"/"hearting"/"dispatch"/"jobs.log"
  self._prev_env={key:os.environ.get(key) for key in self._STABLE_ROOT_ENV}
  os.environ.pop("XDG_STATE_HOME",None)
  os.environ.pop("HARNESS_STATE_ROOT",None)
  os.environ["HOME"]=str(self._home)
  self.addCleanup(self._restore)
 def _restore(self):
  for key,value in self._prev_env.items():
   if value is None: os.environ.pop(key,None)
   else: os.environ[key]=value
  self._tmp.cleanup()
 def test_new_dispatch_root_forces_0700(self):
  D.ensure_global_registry_writable(self._stable_jobs)
  self.assertEqual(stat.S_IMODE(self._stable_jobs.parent.stat().st_mode),0o700)
 def test_non_stable_dispatch_root_keeps_mode_agnostic_mkdir(self):
  # Proves the scoping: an ordinary (non-stable) dispatch root is untouched
  # by mode enforcement, matching every other suite's existing fixtures.
  legacy=Path(self._tmp.name)/"release-v1"/".dispatch"/"jobs.log"
  D.ensure_global_registry_writable(legacy)
  mode=stat.S_IMODE(legacy.parent.stat().st_mode)
  self.assertNotEqual(mode,0o700)
 def test_new_migration_journal_forces_0600(self):
  journal=self._stable_jobs.parent/D.MIGRATION_JOURNAL_FILENAME
  D._ensure_new_file_mode(journal,0o600)
  self.assertTrue(journal.is_file())
  self.assertEqual(stat.S_IMODE(journal.stat().st_mode),0o600)
 @unittest.skipIf(os.geteuid()==0,"SKIP=unproven: root bypasses POSIX mode checks")
 def test_existing_wide_dispatch_root_is_typed_refusal_not_chmod(self):
  self._stable_jobs.parent.mkdir(parents=True,mode=0o755)
  os.chmod(self._stable_jobs.parent,0o755)
  with self.assertRaises(D.DispatchContractError) as caught:
   D.ensure_global_registry_writable(self._stable_jobs)
  self.assertEqual(caught.exception.reason,"dispatch-state-root-mode-violation")
  self.assertEqual(stat.S_IMODE(self._stable_jobs.parent.stat().st_mode),0o755)
 @unittest.skipIf(os.geteuid()==0,"SKIP=unproven: root bypasses POSIX mode checks")
 def test_existing_wide_migration_journal_is_typed_refusal_not_chmod(self):
  journal=self._stable_jobs.parent/D.MIGRATION_JOURNAL_FILENAME
  journal.parent.mkdir(parents=True)
  journal.write_text("",encoding="utf-8")
  os.chmod(journal,0o644)
  with self.assertRaises(D.DispatchContractError) as caught:
   D._ensure_new_file_mode(journal,0o600)
  self.assertEqual(caught.exception.reason,"dispatch-state-root-mode-violation")
  self.assertEqual(stat.S_IMODE(journal.stat().st_mode),0o644)
 def test_symlink_stable_root_is_refused(self):
  real=Path(self._tmp.name)/"real"; real.mkdir(mode=0o700); os.chmod(real,0o700)
  self._stable_jobs.parent.parent.mkdir(parents=True)
  self._stable_jobs.parent.symlink_to(real)
  with self.assertRaises(D.DispatchContractError) as caught:
   D.ensure_global_registry_writable(self._stable_jobs)
  self.assertEqual(caught.exception.reason,"dispatch-state-root-unwritable")


class LogDirBoundaryStableRootTest(unittest.TestCase):
 """B-17: `validate_dispatch_log_dir` is unchanged by the stable-root
 migration -- it derives its boundary from whatever `jobs.log` path it is
 given, stable or legacy, with false positives at 0."""
 def test_logs_subdir_of_stable_root_is_accepted(self):
  with tempfile.TemporaryDirectory() as td:
   jobs=Path(td)/"userhome"/".local"/"state"/"hearting"/"dispatch"/"jobs.log"
   result=D.validate_dispatch_log_dir(jobs,None)
   self.assertEqual(result,jobs.parent/"logs")
 def test_outside_root_and_root_itself_and_symlink_are_rejected(self):
  with tempfile.TemporaryDirectory() as td:
   jobs=Path(td)/"stable"/"dispatch"/"jobs.log"
   jobs.parent.mkdir(parents=True)
   state_root=jobs.parent
   outside=Path(td)/"elsewhere"
   with self.assertRaises(D.DispatchContractError) as caught:
    D.validate_dispatch_log_dir(jobs,outside)
   self.assertEqual(caught.exception.reason,"log-dir-outside-dispatch-state-root")
   with self.assertRaises(D.DispatchContractError) as caught:
    D.validate_dispatch_log_dir(jobs,state_root)
   self.assertEqual(caught.exception.reason,"log-dir-outside-dispatch-state-root")
   real=Path(td)/"real-logs"; real.mkdir()
   link=state_root/"logs"; link.symlink_to(real)
   with self.assertRaises(D.DispatchContractError) as caught:
    D.validate_dispatch_log_dir(jobs,None)
   self.assertEqual(caught.exception.reason,"log-dir-outside-dispatch-state-root")


class NestedJobsVocabByteIdentityTest(unittest.TestCase):
 """B-18: inherited/explicit registry-mismatch and inherited-unset typed
 vocabulary is unchanged by the stable-root migration."""
 def test_mismatched_explicit_and_inherited_is_noncanonical_nested_jobs(self):
  with tempfile.TemporaryDirectory() as td:
   root=Path(td)
   explicit=(root/"a"/"jobs.log").resolve(); inherited=(root/"b"/"jobs.log").resolve()
   with self.assertRaises(D.DispatchContractError) as caught:
    D.resolve_global_registry(
     root,str(explicit),2,"start",{"AGENT_DISPATCH_JOBS":str(inherited)})
   self.assertEqual(caught.exception.reason,"noncanonical-nested-jobs")
 def test_nested_start_without_inherited_is_global_registry_unset(self):
  with tempfile.TemporaryDirectory() as td:
   root=Path(td)
   with self.assertRaises(D.DispatchContractError) as caught:
    D.resolve_global_registry(root,None,2,"start",{})
   self.assertEqual(caught.exception.reason,"global-registry-unset")


class DeliveryIntentValuesTest(unittest.TestCase):
    """SD-111 P2 (D-4): `_delivery_intent_values` pure function + wiring into
    the four `open|running -> done` writers (W1-W4)."""

    def _metadata(self, **overrides):
        base = {
            "attempt_id": "att-delivery-intent",
            "parent_attempt_id": "att-delivery-parent",
            "parent_completion_delivery": "claude-parent-runtime",
            "parent_sid": "sess-delivery-intent",
            "route_id": "rt-delivery-intent",
            "route_node": "execute",
            "harness": "claude",
        }
        base.update(overrides)
        return base

    def _fields(self, metadata, status="done"):
        pipe = ",".join(f"{k}={v}" for k, v in metadata.items())
        return f"2026-08-28T00:00:00Z\t{status}\t/r\t/w\texecute\t{pipe}".split("\t")

    def test_no_recipient_declared_yields_no_intent(self):
        metadata = {"attempt_id": "att-legacy", "note": "completed-marker", "failure_class": "pass"}
        self.assertEqual(D._delivery_intent_values(self._fields(metadata), metadata), {})

    def test_success_stamps_advance_completed_intent(self):
        metadata = self._metadata(note="completed-marker", failure_class="pass")
        fields = self._fields(metadata)
        intent = D._delivery_intent_values(fields, metadata)
        self.assertEqual(intent["delivery_intent"], "1")
        self.assertTrue(intent["delivery_id"].startswith("delivery-"))
        self.assertEqual(len(intent["delivery_id"]), len("delivery-") + 32)
        self.assertEqual(
            intent["delivery_recipient_digest"],
            hashlib.sha256(b"sess-delivery-intent").hexdigest(),
        )
        self.assertEqual(intent["delivery_recipient_kind"], "claude-parent-runtime")
        restored = json.loads(
            D.base64.standard_b64decode(
                intent["delivery_receipt_b64"] + "=" * (-len(intent["delivery_receipt_b64"]) % 4)
            )
        )
        self.assertEqual(restored["children"][0]["delivery_classification"], "success")
        self.assertEqual(restored["children"][0]["required_action"], "advance-completed")
        self.assertNotIn("reason", restored["children"][0])
        canonical = {k: v for k, v in restored.items() if k in __import__("dispatch_receipt_identity").CANONICAL_RECEIPT_KEYS}
        canonical["children"] = [
            {k: v for k, v in c.items() if k in __import__("dispatch_receipt_identity").CANONICAL_CHILD_KEYS}
            for c in restored["children"]
        ]
        digest = hashlib.sha256(
            json.dumps(canonical, separators=(",", ":"), sort_keys=True).encode("utf-8")
        ).hexdigest()
        self.assertEqual(intent["delivery_receipt_digest"], digest)

    def test_failure_stamps_inspect_done_failure_intent(self):
        metadata = self._metadata(note="dead-fixture", failure_class="fail")
        intent = D._delivery_intent_values(self._fields(metadata), metadata)
        restored = json.loads(
            D.base64.standard_b64decode(
                intent["delivery_receipt_b64"] + "=" * (-len(intent["delivery_receipt_b64"]) % 4)
            )
        )
        self.assertEqual(restored["children"][0]["delivery_classification"], "attention")
        self.assertEqual(restored["children"][0]["required_action"], "inspect-done-failure")
        self.assertEqual(restored["children"][0]["reason"], "terminal-failure-or-unclosed")

    def test_committed_delivery_proof_is_independent_of_harness_and_terminal_producer(self):
        for harness in ("claude", "codex", "opencode"):
            for note in ("completed-review", "completed-marker", "completed-supervisor", "completed-subsession"):
                with self.subTest(harness=harness, note=note):
                    metadata = self._metadata(harness=harness, note=note, failure_class="pass")
                    metadata.update(D._delivery_intent_values(self._fields(metadata), metadata))
                    self.assertTrue(D._delivery_commit_proven(metadata))

    def test_committed_receipt_cannot_be_rebound_or_replace_failure_with_success(self):
        metadata = self._metadata(note="completed-review", failure_class="pass")
        metadata.update(D._delivery_intent_values(self._fields(metadata), metadata))
        for changes in (
            {"attempt_id": "att-other"}, {"parent_attempt_id": "att-other"},
            {"parent_sid": "other-session"}, {"parent_completion_delivery": "codex-native-queue"},
            {"harness": "opencode"}, {"delivery_receipt_digest": "0" * 64},
            {"delivery_receipt_b64": "!invalid"}, {"delivery_receipt_b64": "W10"},
            {"delivery_receipt_b64": D.base64.b64encode(b'{"kind":{}}').decode()},
            {"delivery_intent": "0"}, {"note": "dead-failed", "failure_class": "fail"},
        ):
            with self.subTest(changes=changes):
                self.assertFalse(D._delivery_commit_proven({**metadata, **changes}))
        failed = self._metadata(note="dead-failed", failure_class="fail")
        failed.update(D._delivery_intent_values(self._fields(failed), failed))
        self.assertFalse(D._delivery_commit_proven(failed))

    def test_already_stamped_row_never_restamps(self):
        metadata = self._metadata(
            note="completed-marker", failure_class="pass",
            delivery_intent="1", delivery_id="delivery-" + "a" * 32,
        )
        self.assertEqual(D._delivery_intent_values(self._fields(metadata), metadata), {})

    def test_sd105_cancellation_marker_excludes_intent(self):
        metadata = self._metadata(
            note="cancelled-receipt-unavailable", failure_class="cancelled",
        )
        self.assertEqual(D._delivery_intent_values(self._fields(metadata), metadata), {})

    def test_two_renders_of_the_same_row_are_byte_identical(self):
        # delivery_intent_at_ns is a fresh time.monotonic_ns() stamp on each
        # call by design (it is observability, not identity) -- everything
        # that IS identity must still match across two independent renders.
        metadata = self._metadata(note="completed-marker", failure_class="pass")
        fields = self._fields(metadata)
        first = D._delivery_intent_values(fields, dict(metadata))
        second = D._delivery_intent_values(fields, dict(metadata))
        for key in (
            "delivery_intent", "delivery_id", "delivery_recipient_kind",
            "delivery_recipient_digest", "delivery_receipt_digest",
            "delivery_row_revision", "delivery_receipt_b64",
        ):
            self.assertEqual(first[key], second[key], key)

    def test_a47_2_stamp_vocabulary_equals_recipient_kinds(self):
        # SD-113 A47-2: dispatch_contract.py's own record of the vocabulary
        # it recognizes must equal dispatch_pending_delivery.RECIPIENT_KINDS
        # exactly -- imported directly (not duplicated), so this also proves
        # the module-top self-check that raises DispatchContractError on
        # drift did not fire (D itself imported cleanly above).
        self.assertEqual(D._KNOWN_DELIVERY_RECIPIENT_KINDS, frozenset(D.RECIPIENT_KINDS))

    def test_a47_10_supervised_rows_no_stamp_no_record_no_refusal(self):
        # A47-10: `parent-runtime-supervised` (SD-78 supervisor outbox) and
        # `poll-fallback` are not in RECIPIENT_KINDS -- neither stamp nor
        # refusal is owed on those rows, only an empty dict.
        for kind in ("parent-runtime-supervised", "poll-fallback"):
            metadata = self._metadata(
                parent_completion_delivery=kind, note="completed-marker", failure_class="pass",
            )
            result = D._delivery_intent_values(self._fields(metadata), metadata)
            self.assertEqual(result, {}, kind)
            self.assertNotIn("delivery_persistence_refused", result, kind)

    def test_a47_11_a12_scoped_to_record_creating_kinds(self):
        # A47-11: the new not-in-RECIPIENT_KINDS guard must not narrow A-12's
        # existing scope -- every actual record-creating recipient kind still
        # gets its ordinary stamp.
        for kind in sorted(D.RECIPIENT_KINDS):
            metadata = self._metadata(
                parent_completion_delivery=kind, note="completed-marker", failure_class="pass",
            )
            intent = D._delivery_intent_values(self._fields(metadata), metadata)
            self.assertEqual(intent["delivery_intent"], "1", kind)
            self.assertEqual(intent["delivery_recipient_kind"], kind)


class DeliveryIntentWiringTest(unittest.TestCase):
    """Integration: each of W1-W4 stamps the intent exactly once; the two
    reconcile_attempt_terminal repair branches never do (§4.3)."""

    def _row(self, jobs_status="open", **meta_overrides):
        metadata = {
            **{
                "attempt_id": "att-w-fixture",
                "parent_attempt_id": "att-w-parent",
                "parent_completion_delivery": "claude-parent-runtime",
                "parent_sid": "sess-w-fixture",
                "route_id": "rt-w-fixture",
                "route_node": "execute",
                "harness": "claude",
            },
            **meta_overrides,
        }
        return attempt_row(metadata, status=jobs_status)

    def test_w2_close_attempt_row_stamps_intent(self):
        with tempfile.TemporaryDirectory() as td:
            jobs = Path(td) / "jobs.log"
            jobs.write_text(self._row() + "\n", encoding="utf-8")
            self.assertTrue(D.close_attempt_row(jobs, "att-w-fixture", "completed-marker"))
            line = jobs.read_text(encoding="utf-8").splitlines()[0]
            metadata = D.parse_registry_metadata(line.split("\t")[5])
            self.assertEqual(metadata.get("delivery_intent"), "1")
            self.assertIn("delivery_receipt_b64", metadata)

    def test_w4_close_attempt_row_if_stamps_intent(self):
        with tempfile.TemporaryDirectory() as td:
            jobs = Path(td) / "jobs.log"
            jobs.write_text(self._row() + "\n", encoding="utf-8")
            self.assertTrue(
                D.close_attempt_row_if(jobs, "att-w-fixture", "completed-marker", lambda _f: True)
            )
            metadata = D.parse_registry_metadata(
                jobs.read_text(encoding="utf-8").splitlines()[0].split("\t")[5]
            )
            self.assertEqual(metadata.get("delivery_intent"), "1")

    def test_w4_sd105_exclusion_leaves_no_intent(self):
        with tempfile.TemporaryDirectory() as td:
            jobs = Path(td) / "jobs.log"
            jobs.write_text(self._row() + "\n", encoding="utf-8")
            self.assertTrue(
                D.close_attempt_row_if(
                    jobs, "att-w-fixture", "cancelled-receipt-unavailable", lambda _f: True,
                    evidence={"note": "cancelled-receipt-unavailable", "failure_class": "cancelled"},
                )
            )
            metadata = D.parse_registry_metadata(
                jobs.read_text(encoding="utf-8").splitlines()[0].split("\t")[5]
            )
            self.assertNotIn("delivery_intent", metadata)

    def test_w3_reconcile_attempt_terminal_closed_branch_stamps_intent(self):
        with tempfile.TemporaryDirectory() as td:
            jobs = Path(td) / "jobs.log"
            jobs.write_text(self._row() + "\n", encoding="utf-8")
            outcome = D.reconcile_attempt_terminal(jobs, "att-w-fixture", "completed-marker")
            self.assertEqual(outcome, "closed")
            metadata = D.parse_registry_metadata(
                jobs.read_text(encoding="utf-8").splitlines()[0].split("\t")[5]
            )
            self.assertEqual(metadata.get("delivery_intent"), "1")

    def test_w3_conflict_never_rewrites_committed_result_or_receipt(self):
        with tempfile.TemporaryDirectory() as td:
            jobs = Path(td) / "jobs.log"
            jobs.write_text(self._row() + "\n", encoding="utf-8")
            first = D.reconcile_attempt_terminal(
                jobs, "att-w-fixture", "completed-marker",
                evidence={"failure_class": "pass"},
            )
            self.assertEqual(first, "closed")
            before = D.parse_registry_metadata(
                jobs.read_text(encoding="utf-8").splitlines()[0].split("\t")[5]
            )
            self.assertEqual(before.get("delivery_intent"), "1")
            outcome = D.reconcile_attempt_terminal(
                jobs, "att-w-fixture", "supervisor-repair",
                evidence={
                    "failure_class": "fail",
                    "classifier_source": "supervisor-terminal-v1",
                },
            )
            self.assertEqual(outcome, "terminal-conflict")
            after = D.parse_registry_metadata(
                jobs.read_text(encoding="utf-8").splitlines()[0].split("\t")[5]
            )
            self.assertEqual((after["note"], after["failure_class"]), ("completed-marker", "pass"))
            self.assertEqual(after.get("delivery_intent"), before.get("delivery_intent"))
            self.assertEqual(after.get("delivery_id"), before.get("delivery_id"))
            self.assertEqual(
                after.get("delivery_receipt_digest"), before.get("delivery_receipt_digest")
            )

    def test_w3_fleet_cancellation_keeps_its_result_and_delivery_on_late_pass(self):
        with tempfile.TemporaryDirectory() as td:
            jobs = Path(td) / "jobs.log"
            jobs.write_text(self._row() + "\n", encoding="utf-8")
            evidence = {"failure_class": "cancelled", "classifier_source": "fleet-cancel-v1",
                        "reconcile_reason": "user-terminated"}
            self.assertEqual(D.reconcile_attempt_terminal(
                jobs, "att-w-fixture", "fleet-kill", evidence=evidence), "closed")
            before = jobs.read_bytes()
            self.assertEqual(D.reconcile_attempt_terminal(
                jobs, "att-w-fixture", "fleet-kill", evidence=evidence), "already-terminal")
            self.assertEqual(jobs.read_bytes(), before)
            self.assertEqual(D.reconcile_attempt_terminal(
                jobs, "att-w-fixture", "completed-supervisor", evidence={"failure_class": "pass"}),
                "terminal-conflict")
            original = D.parse_registry_metadata(before.decode().strip().split("\t", 5)[5])
            after = D.parse_registry_metadata(jobs.read_text().strip().split("\t", 5)[5])
            self.assertEqual((after["note"], after["failure_class"]), ("fleet-kill", "cancelled"))
            self.assertEqual(D.committed_outcome("done", after), "cancelled")
            self.assertTrue(D.terminal_conflict_pending(after))
            for key in ("delivery_id", "delivery_intent", "delivery_receipt_digest"):
                self.assertEqual(after.get(key), original.get(key))

    def test_w1_marker_bound_delivery_transaction_stamps_intent(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            jobs = base / "jobs.log"
            attempt = "att-w1-fixture"
            route_path = base / "route.json"
            marker_path = base / "execute.json"
            evidence = base / "evidence.md"
            evidence.write_text("verified\n")
            route = {
                "route_id": "rt-w1", "route_hash": "sha256:" + "5" * 64,
                "registry_digest": "sha256:" + "6" * 64,
                "nodes": [{"id": "execute", "completion_gate": "code-execute", "dispatch_depth": 2}],
            }
            route_path.write_text(json.dumps(route))
            marker = {
                "schema_version": 2, "sequence": 1, "route_id": route["route_id"],
                "route_hash": route["route_hash"], "registry_digest": route["registry_digest"],
                "node_id": "execute", "completion_gate": "code-execute", "attempt_id": attempt,
                "dispatch_depth": 2, "transport": "headless",
                "execution_surface": "registered-headless", "registered_worker": True,
                "fallback_hop": "same-harness-headless",
                "evidence": {
                    "path": str(evidence),
                    "sha256": hashlib.sha256(evidence.read_bytes()).hexdigest(),
                },
            }
            marker_path.write_text(json.dumps(marker))
            history = base / "execute.1.json"
            history.write_text(json.dumps(marker))
            link = base / f"execute.{attempt}.attempt.json"
            link.write_text(json.dumps({
                "schema_version": 2, "route_id": route["route_id"], "node_id": "execute",
                "attempt_id": attempt, "dispatch_depth": 2, "transport": "headless",
                "execution_surface": "registered-headless", "registered_worker": True,
                "fallback_hop": "same-harness-headless",
                "evidence_sha256": marker["evidence"]["sha256"],
                "completion_marker": str(marker_path), "completion_marker_history": str(history),
            }))
            metadata_pipe = (
                f"{CURRENT},attempt_id={attempt},route_id={route['route_id']},"
                f"route_hash={route['route_hash']},route_node=execute,"
                f"route_file={route_path},completion_marker={marker_path},"
                "launch_outcome=never-launched,"
                "parent_completion_delivery=claude-parent-runtime,"
                "parent_sid=sess-w1-fixture,parent_attempt_id=att-w1-parent,"
                "harness=claude"
            )
            raw = f"2026-08-25T00:00:00Z\topen\t/r\t/w\texecute\t{metadata_pipe}"
            jobs.write_text(raw + "\n", encoding="utf-8")
            parsed = D.parse_registry_metadata(metadata_pipe)
            result = D.marker_bound_delivery_transaction(
                jobs, attempt, parent_attempt_id=attempt,
                expected_row_revision=hashlib.sha256(raw.encode()).hexdigest(),
                expected_process_identity=D.marker_bound_process_identity(parsed),
                process_observation=D.ProcessQuiescence("quiescent", "fixture"),
            )
            self.assertTrue(result.advanced)
            metadata = D.parse_registry_metadata(
                jobs.read_text(encoding="utf-8").splitlines()[0].split("\t")[5]
            )
            self.assertEqual(metadata.get("delivery_intent"), "1")
            self.assertEqual(metadata.get("delivery_recipient_kind"), "claude-parent-runtime")

    def test_immutable_delivery_fields_reject_mutation_at_the_low_level_writer(self):
        pipe = (
            "delivery_intent=1,delivery_id=delivery-" + "a" * 32
            + ",delivery_recipient_digest=" + "b" * 64
            + ",delivery_receipt_digest=" + "c" * 64
        )
        with self.assertRaises(D.DispatchContractError) as caught:
            D._updated_attempt_metadata(
                pipe, {"delivery_id": "delivery-" + "z" * 32}, terminal=True,
            )
        self.assertEqual(caught.exception.reason, "pending-delivery-identity-conflict")

    def test_oversized_receipt_body_refuses_stamp_but_still_closes_the_row(self):
        with tempfile.TemporaryDirectory() as td:
            jobs = Path(td) / "jobs.log"
            jobs.write_text(
                self._row(parent_attempt_id="att-w-parent-" + "x" * 2200) + "\n",
                encoding="utf-8",
            )
            self.assertTrue(D.close_attempt_row(jobs, "att-w-fixture", "completed-marker"))
            metadata = D.parse_registry_metadata(
                jobs.read_text(encoding="utf-8").splitlines()[0].split("\t")[5]
            )
            self.assertNotIn("delivery_intent", metadata)
            self.assertEqual(
                metadata.get("delivery_persistence_refused"), "pending-delivery-oversized"
            )

    def test_static_scan_every_terminal_edge_goes_through_delivery_intent_values(self):
        # R-11: a W-site that calls _updated_attempt_metadata(..., terminal=True)
        # without first merging _delivery_intent_values(...) would silently
        # never create a delivery record for that edge. `rg` is unavailable on
        # this machine (plan §10.2) -- this scan uses pure Python line
        # scanning, never `rg`, so it is not a vacuous pass.
        #
        # Every `terminal=True` call site in the module falls into exactly
        # one of two buckets, and this scan asserts *both* directions so
        # neither an accidental omission (a W-site silently loses the merge)
        # nor an accidental widening (a §4.3-excluded site starts stamping,
        # e.g. `repaired-terminal` clobbering an existing intent) passes
        # unnoticed:
        #   - the four W1-W4 open|running->done edges: MUST merge
        #     _delivery_intent_values(...) first (marker_bound_delivery_
        #     transaction's advance branch, close_attempt_row,
        #     reconcile_attempt_terminal's `closed` branch, close_attempt_row_if).
        #   - the remaining reconcile_attempt_terminal `repaired-terminal`/
        #     `terminal-conflict` branches, §4.3 exclusion table): MUST NOT.
        # dispatch_contract.py is split into dispatch_contract_*.py siblings; scan them all.
        here = Path(__file__).parent
        source = "\n".join(path.read_text(encoding="utf-8") for path in (
            here / "dispatch_contract.py", *sorted(here.glob("dispatch_contract_*.py"))))
        lines = source.splitlines()
        sites = [
            index for index, line in enumerate(lines)
            if "terminal=True" in line and "`" not in line  # skip the one docstring mention
        ]
        self.assertEqual(len(sites), 6, "unexpected count of terminal=True call sites -- "
                          "a new one was added without updating this fixture's bucket split")
        wired = 0
        for index in sites:
            window = "\n".join(lines[max(0, index - 6):index])
            if "_delivery_intent_values" in window:
                wired += 1
        self.assertEqual(
            wired, 4,
            "exactly 4 sites (W1-W4) must merge _delivery_intent_values(...); "
            f"found {wired}",
        )

    def test_a18_eligible_linear_candidate_still_gets_ordinary_receipt_and_record(self):
        # A-18, the counter-case to A-17: SD-110 eligible-linear success
        # exclusion is unimplemented (§4.3.1, no marker exists at intent-
        # stamp time -- see the P2 dev log). This is the plan's own safe
        # default, not a bug, but it must be proven not to *break* anything:
        # a row shaped exactly like an eligible-linear predecessor candidate
        # (dispatch_depth=2, note=completed-marker, failure_class=pass --
        # precisely what `dispatch_stage_advance.py`'s
        # `claim_stage_advance`/`coordinate_stage_advance` would read off a
        # *closed* predecessor row) still gets its ordinary byte-identical
        # intent stamp and enters the pending-delivery record path exactly
        # like any other successful completion -- "leave it unexcluded"
        # never means "leave it unstamped".
        # `dispatch_stage_advance.py`/its test file are out of this phase's
        # fixed files (P4's route-advance integration owns that surface), so
        # this proves the invariant at the W-level this phase does own.
        with tempfile.TemporaryDirectory() as td:
            jobs = Path(td) / "jobs.log"
            metadata = {
                "attempt_id": "att-a18-fixture",
                "parent_attempt_id": "att-a18-parent",
                "parent_completion_delivery": "claude-parent-runtime",
                "parent_sid": "sess-a18-fixture",
                "route_id": "rt-a18-fixture",
                "route_node": "execute",
                "harness": "claude",
            }
            jobs.write_text(attempt_row(metadata) + "\n", encoding="utf-8")
            self.assertTrue(
                D.close_attempt_row(jobs, "att-a18-fixture", "completed-marker")
            )
            line = jobs.read_text(encoding="utf-8").splitlines()[0]
            fields = line.split("\t")
            after = D.parse_registry_metadata(fields[5])
            # Ordinary receipt: unchanged classification/note, no SD-110
            # marker suppressed anything.
            self.assertEqual(after.get("note"), "completed-marker")
            # Record path entered: the same 8-key intent stamp any other
            # successful W2 close produces.
            self.assertEqual(after.get("delivery_intent"), "1")
            self.assertIn("delivery_receipt_b64", after)
            self.assertIn("delivery_id", after)

    def test_a47_5_every_close_edge_stamps_intent(self):
        # A47-5: named acceptance test tying together the four independent
        # W1-W4 wiring tests above (each already proves its own edge stamps)
        # plus the static scan's "exactly 4 sites" count -- one place that
        # asserts the acceptance predicate by name, not just by coincidence
        # of four separately-named tests.
        with tempfile.TemporaryDirectory() as td:
            jobs = Path(td) / "jobs.log"
            jobs.write_text(self._row() + "\n", encoding="utf-8")
            self.assertTrue(D.close_attempt_row(jobs, "att-w-fixture", "completed-marker"))
            metadata = D.parse_registry_metadata(
                jobs.read_text(encoding="utf-8").splitlines()[0].split("\t")[5]
            )
            self.assertEqual(metadata.get("delivery_intent"), "1")  # W2
        with tempfile.TemporaryDirectory() as td:
            jobs = Path(td) / "jobs.log"
            jobs.write_text(self._row() + "\n", encoding="utf-8")
            self.assertTrue(
                D.close_attempt_row_if(jobs, "att-w-fixture", "completed-marker", lambda _f: True)
            )
            metadata = D.parse_registry_metadata(
                jobs.read_text(encoding="utf-8").splitlines()[0].split("\t")[5]
            )
            self.assertEqual(metadata.get("delivery_intent"), "1")  # W4
        with tempfile.TemporaryDirectory() as td:
            jobs = Path(td) / "jobs.log"
            jobs.write_text(self._row() + "\n", encoding="utf-8")
            outcome = D.reconcile_attempt_terminal(jobs, "att-w-fixture", "completed-marker")
            self.assertEqual(outcome, "closed")
            metadata = D.parse_registry_metadata(
                jobs.read_text(encoding="utf-8").splitlines()[0].split("\t")[5]
            )
            self.assertEqual(metadata.get("delivery_intent"), "1")  # W3


class RuntimeAncestryBindingTest(unittest.TestCase):
    """SD-111 P2 round 2 C-3 (2-a-5): the launch-time incarnation walk.

    ``compute-hosts.py``'s own ``proc_stat``/``harness_process`` turned out
    to live inside ``PROBE_SCRIPT``, a string shipped to remote hosts over
    SSH, not an importable module-level function (see the P2 dev log) --
    ``runtime_ancestry_binding`` reimplements the same two small reads
    in-module. This fixture measures the walk against this test process's
    *own* real ancestry, which is itself a live descendant of a `claude`
    runtime process (the interactive session that dispatched this worker) --
    the same structural relationship a hook process has to its runtime.
    """

    def test_own_process_resolves_a_claude_ancestor(self):
        # F-5: this is an opportunistic extra, not the assertion the suite
        # rests on -- a sandbox with no real Claude ancestor in this
        # process's /proc tree (e.g. a nested `claude -p` runner, or a CI
        # container with no harness ancestor) must skip, not fail. The
        # deterministic binding *logic* is covered everywhere-runnable by
        # the three tests below; this stays fixture-measured / live-unproven
        # (§7.1) either way -- a pass here never upgrades that grade.
        result = D.runtime_ancestry_binding(os.getpid())
        if result is None:
            raise unittest.SkipTest(
                "no live claude ancestor observable in this process's /proc "
                "tree -- environment limitation, not a code regression"
            )
        pid, start, ns = result
        self.assertTrue(pid.isdigit())
        self.assertTrue(start.isdigit())
        self.assertTrue(ns)

    def test_no_claude_ancestor_returns_none(self):
        # A process tree with no `claude` comm/argv0 anywhere in it (mocked)
        # must return None, not raise and not guess.
        def fake_stat(pid):
            return {1: {"ppid": 0, "start": 10}}.get(pid)

        with patch_split(D, "_runtime_ancestry_proc_stat", side_effect=fake_stat), \
             patch_split(D, "_runtime_ancestry_harness_process", return_value=None):
            self.assertIsNone(D.runtime_ancestry_binding(1))

    def test_unresolvable_ancestor_stat_returns_none(self):
        with patch_split(D, "_runtime_ancestry_proc_stat", return_value=None):
            self.assertIsNone(D.runtime_ancestry_binding(999999))

    def test_missing_namespace_identity_returns_none_not_partial(self):
        # A resolved claude ancestor whose namespace link is unreadable must
        # not return a two-of-three partial tuple.
        def fake_stat(pid):
            return {42: {"ppid": 0, "start": 99}}.get(pid)

        with patch_split(D, "_runtime_ancestry_proc_stat", side_effect=fake_stat), \
             patch_split(D, "_runtime_ancestry_harness_process", return_value="claude"), \
             patch_split(D, "process_namespace_identity", return_value=None):
            self.assertIsNone(D.runtime_ancestry_binding(42))


class ReservationClaimTimeoutTest(unittest.TestCase):
    def test_default_absorbs_pre_claim_route_verification(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop(D.RESERVATION_CLAIM_TIMEOUT_ENV, None)
            self.assertEqual(D.reservation_claim_timeout(), D.RESERVATION_CLAIM_TIMEOUT_DEFAULT)
        self.assertGreaterEqual(D.RESERVATION_CLAIM_TIMEOUT_DEFAULT, 30.0)

    def test_env_override_is_clamped(self):
        cases = {"120": 120.0, "0.2": 1.0, "9000": 600.0, "nonsense": D.RESERVATION_CLAIM_TIMEOUT_DEFAULT,
                 "": D.RESERVATION_CLAIM_TIMEOUT_DEFAULT, "  ": D.RESERVATION_CLAIM_TIMEOUT_DEFAULT}
        for raw, expected in cases.items():
            with mock.patch.dict(os.environ, {D.RESERVATION_CLAIM_TIMEOUT_ENV: raw}):
                self.assertEqual(D.reservation_claim_timeout(), expected, raw)

    def test_wait_uses_env_budget_and_dead_child_still_fails_fast(self):
        class DeadProc:
            pid = 4242
            returncode = 1
            def poll(self):
                return 1
        with mock.patch.dict(os.environ, {D.RESERVATION_CLAIM_TIMEOUT_ENV: "600"}), \
             patch_split(D, "_governor_json", return_value={"state": "unclaimed"}):
            start = time.monotonic()
            with self.assertRaises(D.DispatchContractError) as ctx:
                D.wait_governor_reservation_claim(Path("/g"), Path("/r"), "tok", DeadProc())
            self.assertLess(time.monotonic() - start, 5.0)
            self.assertEqual(ctx.exception.reason, "model-worker-reservation-claim-timeout")

    def test_runner_that_claims_and_exits_during_the_read_is_claimed(self):
        # CI run 43419406229: the read said unclaimed, the fast runner claimed
        # and exited before the exit check, and a launch that ran was reported
        # `claim-timeout state=unclaimed exit=0` (exit 75, row closed dead).
        class Proc:
            pid = 4242
            returncode = None
            def poll(self):
                return self.returncode
        proc = Proc()
        claimed = {"state": "claimed", "claimant_pid": 4242, "claimant_starttime": "7"}
        reads = []
        def read(*_args, **_kwargs):
            reads.append(1)
            if len(reads) == 1:
                proc.returncode = 0  # claims and exits while this read is in flight
                return {"state": "unclaimed"}
            return claimed
        with patch_split(D, "_governor_json", side_effect=read), \
             patch_split(D, "process_start_ticks", return_value=None), \
             patch_split(D, "_return_governor_witness") as returned:
            payload = D.wait_governor_reservation_claim(Path("/g"), Path("/r"), "tok", proc, timeout=5)
        self.assertEqual(payload, claimed)
        returned.assert_called_once_with(Path("/r"), "tok", claimed)

    def test_runner_that_claims_during_a_read_slower_than_the_deadline_is_claimed(self):
        # PR #1605 review: the runner claimed 0.014s after start and exited 0,
        # but the read that had begun before the claim answered `unclaimed`
        # only after the deadline, and the wait failed with `claim-timeout
        # state=unclaimed exit=0` without reading the claim that was there.
        class Proc:
            pid = 4242
            returncode = None
            def poll(self):
                return self.returncode
        proc = Proc()
        claimed = {"state": "claimed", "claimant_pid": 4242, "claimant_starttime": "7"}
        clock = [100.0]
        reads = []
        def read(*_args, **_kwargs):
            reads.append(1)
            if len(reads) == 1:
                proc.returncode = 0  # claims and exits while this read is in flight
                clock[0] += 0.5  # ... and the read answers after the deadline
                return {"state": "unclaimed"}
            return claimed
        import dispatch_contract_governor as governor
        fake_time = SimpleNamespace(monotonic=lambda: clock[0], sleep=lambda _seconds: None)
        with patch_split(D, "_governor_json", side_effect=read), \
             patch_split(D, "process_start_ticks", return_value=None), \
             patch_split(D, "_return_governor_witness") as returned, \
             mock.patch.object(governor, "time", fake_time):
            payload = D.wait_governor_reservation_claim(Path("/g"), Path("/r"), "tok", proc, timeout=0.1)
        self.assertEqual(payload, claimed)
        returned.assert_called_once_with(Path("/r"), "tok", claimed)

    @unittest.skipUnless(hasattr(os, "waitid") and Path("/proc/self/stat").exists(), "Linux child identity")
    def test_claim_wait_leaves_an_exited_runner_for_the_foreground_wait(self):
        # PR #1605 review: the exit check before the read reaped a runner that
        # had claimed and exited 0; its /proc entry went with it, and the
        # foreground wait closed a normal run as `process-identity-unavailable`.
        import dispatch_lifecycle as lifecycle
        proc = subprocess.Popen([sys.executable, "-c", "pass"], start_new_session=True)
        try:
            os.waitid(os.P_PID, proc.pid, os.WEXITED | os.WNOWAIT)  # exited, not reaped
            start = D.process_start_ticks(proc.pid)
            self.assertTrue(start)
            claimed = {"state": "claimed", "claimant_pid": proc.pid, "claimant_starttime": start}
            with patch_split(D, "_governor_json", return_value=claimed), \
                 patch_split(D, "_return_governor_witness"):
                payload = D.wait_governor_reservation_claim(Path("/g"), Path("/r"), "tok", proc, timeout=5)
            self.assertEqual(payload, claimed)
            self.assertEqual(D.process_start_ticks(proc.pid), start)
            result = lifecycle.wait_foreground(proc, 5, poll_interval=0.01)
            self.assertEqual((result.exit_code, result.failure, result.group_empty), (0, "", True))
        finally:
            if proc.poll() is None:
                proc.kill()
            proc.wait()

    @unittest.skipUnless(hasattr(os, "waitid"), "non-reaping exit check")
    def test_exited_unclaimed_runner_still_fails_with_its_exit_code(self):
        proc = subprocess.Popen([sys.executable, "-c", "raise SystemExit(3)"], start_new_session=True)
        try:
            os.waitid(os.P_PID, proc.pid, os.WEXITED | os.WNOWAIT)  # exited, not reaped
            with patch_split(D, "_governor_json", return_value={"state": "unclaimed"}):
                with self.assertRaises(D.DispatchContractError) as ctx:
                    D.wait_governor_reservation_claim(Path("/g"), Path("/r"), "tok", proc, timeout=5)
            self.assertEqual(ctx.exception.reason, "model-worker-reservation-claim-timeout")
            self.assertEqual(ctx.exception.detail, "state=unclaimed exit=3")
        finally:
            if proc.poll() is None:
                proc.kill()
            proc.wait()


class SealedLaunchHomeRowFieldTest(unittest.TestCase):
    # C47-13 (SD-115 axis 4 (a)): dispatch_adapters_v11.test.py's
    # test_launch_home_row_field_is_the_resolved_release_never_the_current_symlink
    # spawns each wrapper as a subprocess, which cannot pass in this
    # environment (noncanonical-model-governor-root fires even on baseline
    # 9a272951 -- 21 tests/30 failures with no code under test involved).
    # This burns the shared row-assembly leaf directly instead: every
    # wrapper's row line is built with the same
    # f",launch_home={sealed_launch_home(args.agent_home)}" call, so proving
    # the leaf resolves a mutable pointer to its concrete release proves the
    # row field for all three adapters without spawning anything.
    def test_resolves_a_symlinked_pointer_to_the_concrete_release(self):
        module_root = Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory() as td:
            current = Path(td) / "current"
            current.symlink_to(module_root)
            sealed = D.sealed_launch_home(current)
            self.assertEqual(sealed, module_root.resolve())
            self.assertNotEqual(str(sealed), str(current))

    def test_non_harness_root_is_returned_unchanged(self):
        with tempfile.TemporaryDirectory() as td:
            not_a_release = Path(td) / "not-a-release"
            not_a_release.mkdir()
            self.assertEqual(D.sealed_launch_home(not_a_release), not_a_release)

    def test_every_wrapper_seals_launch_home_through_the_shared_leaf(self):
        # Guards against a future edit silently swapping the shared leaf call
        # for a raw args.agent_home interpolation in just one wrapper.
        # append_job is shared in dispatch_wrapper_common: the leaf lives
        # there now, reached through each wrapper's append_job delegation.
        module_root = module_root_for_adapters()
        common = (module_root.parent / "utilities" / "dispatch_wrapper_common.py").read_text()
        self.assertIn("sealed_launch_home(args.agent_home)", common)
        for harness in ("claude", "codex", "opencode"):
            source = (module_root / harness / "bin" / "dispatch-headless.py").read_text()
            with self.subTest(harness=harness):
                self.assertIn("WRAPPER_COMMON.append_job", source)
                self.assertNotIn("launch_home={args.agent_home}", source)


def module_root_for_adapters():
    return Path(__file__).resolve().parents[1] / "adapters"


class ActualRowAssemblyLaunchHomeTest(unittest.TestCase):
    """C47-13 (review round 1 🟡3): `SealedLaunchHomeRowFieldTest` above proves
    the shared `sealed_launch_home` leaf resolves a symlink and that all three
    wrappers' *source* currently calls it, but it never runs a wrapper's own
    `append_job()` -- an import alias mistake, a different code branch, or a
    pipe-field ordering/escaping bug in just one adapter would not show up in
    either check. This exercises `--register` (append an open job without
    launching, per `parser()`'s own help text) through each wrapper's real
    `main()`, in-process via `importlib` (never a subprocess -- no `claude`,
    `codex`, or `opencode` binary needs to exist, and nothing is launched:
    `child_spawned=0` in every fixture run below), against a throwaway
    `AGENT_HOME`/`AGENT_ARTIFACT_ROOT`/`--jobs` -- never the real
    `~/.local/share/hearting/releases` or this repo's own registry.
    """

    def _fixture(self, root):
        repo = root / "repo"
        repo.mkdir()
        for cmd in (
            ["git", "init", "-q", str(repo)],
            ["git", "-C", str(repo), "config", "user.email", "fixture@example.com"],
            ["git", "-C", str(repo), "config", "user.name", "Fixture"],
        ):
            subprocess.run(cmd, check=True)
        (repo / "x").write_text("x", encoding="utf-8")
        subprocess.run(["git", "-C", str(repo), "add", "x"], check=True)
        subprocess.run(["git", "-C", str(repo), "commit", "-qm", "init"], check=True)
        artifact_root = root / ".agent_reports"
        artifact_root.mkdir()
        release = root / "release"
        (release / "core").mkdir(parents=True)
        (release / "core" / "CORE.md").write_text("fixture\n", encoding="utf-8")
        current = root / "current"
        current.symlink_to(release)
        return repo, artifact_root, current, release

    def _load_wrapper(self, harness):
        path = module_root_for_adapters() / harness / "bin" / "dispatch-headless.py"
        spec = importlib.util.spec_from_file_location(f"{harness}_append_job_fixture", path)
        module = importlib.util.module_from_spec(spec)
        # Importing by path writes `adapters/<h>/bin/__pycache__` into the
        # projection tree, and `tools/check-adaptation-boundary.sh` fails a
        # bytecode cache there -- a mandatory pre-commit/pre-push gate. A test
        # must not make the tree it reads unmergeable.
        previous = sys.dont_write_bytecode
        sys.dont_write_bytecode = True
        try:
            spec.loader.exec_module(module)
        finally:
            sys.dont_write_bytecode = previous
        return module

    MODEL_ARGS = {
        "claude": ["--model-role", "fast implementer"],
        "codex": ["--model", "gpt-test", "--reasoning", "low"],
        "opencode": ["--model", "provider/test", "--variant", "low"],
    }

    def test_each_wrapper_seals_the_resolved_release_with_no_current_literal(self):
        for harness in ("claude", "codex", "opencode"):
            with self.subTest(harness=harness), tempfile.TemporaryDirectory() as td:
                root = Path(td)
                repo, artifact_root, current, release = self._fixture(root)
                jobs = root / "jobs.log"
                wrapper = self._load_wrapper(harness)
                argv = [
                    "dispatch-headless.py", "--register",
                    "--worktree", str(repo), "--slug", f"{harness}-append-job-fx",
                    "--capability", "autopilot-code", "--capability-mode", "debug",
                    "--jobs", str(jobs), "--attempt-id", f"att-{harness}-append-job-fx",
                ] + self.MODEL_ARGS[harness]
                env = {
                    **{
                        key: value for key, value in os.environ.items()
                        if not key.startswith("AGENT_DISPATCH_")
                        and not key.startswith("AGENT_OWNER_ROUTE_")
                        and not key.startswith("AGENT_ROUTE_")
                    },
                    "AGENT_HOME": str(current),
                    "AGENT_ARTIFACT_ROOT": str(artifact_root),
                    "HOME": str(root / "home"),
                }
                for stale in (
                    "AGENT_DISPATCH_JOBS", "AGENT_MODEL_GOVERNOR_ROOT",
                    "CLAUDE_CODE_SESSION_ID", "CODEX_THREAD_ID",
                    "CODEX_SESSION_ID",
                    # A fixture that drives a wrapper must not inherit the
                    # ambient session's route binding: run from inside a
                    # dispatch owner, these make the wrapper refuse with
                    # `owner-route-verification-failed` and the row is never
                    # written, so the assertion below would fail for reasons
                    # that have nothing to do with `launch_home`.
                    "AGENT_OWNER_ROUTE_FILE", "AGENT_OWNER_ROUTE_ID",
                    "AGENT_OWNER_ROUTE_HASH", "AGENT_ROUTE_FILE",
                    "AGENT_ROUTE_ID", "AGENT_ROUTE_NODE",
                    "AGENT_DISPATCH_PARENT_SESSION_ID",
                    "AGENT_DISPATCH_PARENT_ATTEMPT_ID",
                    "AGENT_DISPATCH_PARENT_SLUG", "AGENT_DISPATCH_CHILD",
                    "AGENT_DISPATCH_CURRENT_HARNESS",
                    "AGENT_DISPATCH_CURRENT_TRANSPORT",
                    "AGENT_DISPATCH_CURRENT_SANDBOX",
                ):
                    env.pop(stale, None)
                with mock.patch.dict(os.environ, env, clear=True):
                    if harness == "claude":
                        with mock.patch.object(
                            wrapper, "probe_claude_session_resume",
                            return_value=wrapper.ClaudeResumeProbe(
                                "supported", "fixture", 0, 20000,
                                ("--resume", "--session-id"), "fixture",
                            ),
                        ):
                            rc = wrapper.main(argv)
                    else:
                        rc = wrapper.main(argv)
                self.assertEqual(rc, 0, harness)
                self.assertTrue(jobs.is_file(), harness)
                row = jobs.read_text(encoding="utf-8").strip()
                # `--register` never launches (parser() help text); the row's
                # own `launch_claimed=0` is that adapter-agnostic proof.
                self.assertIn(",launch_claimed=0", row, harness)
                fields = row.split("\t")[5].split(",")
                launch_home_field = next(f for f in fields if f.startswith("launch_home="))
                self.assertEqual(launch_home_field, f"launch_home={release}", harness)
                self.assertNotIn("current", launch_home_field, harness)



class LaunchMismatchAnnotationTest(unittest.TestCase):
    """Three codex owners died on 2026-09-04 with `dead-launch-runtime-root-mismatch`
    and nothing on the row said which root diverged; the cause had to be inferred."""

    def _detail(self, mismatches):
        return "launch-runtime-root-mismatch " + json.dumps(
            {"phase": "start", "mismatches": mismatches}, sort_keys=True
        )

    def test_names_the_diverged_roots_and_fields(self):
        detail = self._detail({
            "runtime_root": {
                "expected": {"path": "/home/u/.local/share/hearting/releases/v1"},
                "actual": {"path": "/home/u/.codex/.harness/bundles/release-v1-a/source"},
                "fields": ["binding_digest", "path", "release_id"],
            },
        })
        annotation = D.launch_mismatch_annotation(detail)
        self.assertEqual(annotation["launch_mismatch_roots"], "runtime_root")
        self.assertEqual(
            annotation["launch_mismatch_fields"],
            "runtime_root:binding_digest|path|release_id",
        )
        self.assertEqual(
            annotation["launch_mismatch_expected"],
            "runtime_root:/home/u/.local/share/hearting/releases/v1",
        )
        self.assertEqual(
            annotation["launch_mismatch_observed"],
            "runtime_root:/home/u/.codex/.harness/bundles/release-v1-a/source",
        )

    def test_every_diverged_root_is_listed(self):
        detail = self._detail({
            "runtime_root": {"fields": ["path"]},
            "jobs_path": {"fields": ["path"]},
            "grounding_roots.cwd": {"fields": ["release_id"]},
        })
        self.assertEqual(
            D.launch_mismatch_annotation(detail)["launch_mismatch_roots"],
            "grounding_roots.cwd|jobs_path|runtime_root",
        )

    def test_values_can_never_break_the_row_encoding(self):
        # Rows are tab-delimited with comma-separated `k=v` metadata; a raw path
        # carrying any separator would parse back as extra keys.
        detail = self._detail({
            "runtime_root": {
                "expected": {"path": "/weird,path\twith=separators"},
                "actual": {"path": "/x"},
                "fields": ["path"],
            },
        })
        annotation = D.launch_mismatch_annotation(detail)
        # Every character `str.splitlines()` breaks on, not just the obvious few:
        # a path may legally contain any of them and each one splits a row.
        value = annotation["launch_mismatch_expected"].split(":", 1)[1]
        for separator in (",", "\t", "\n", "\r", "\v", "\f",
                          "\x1c", "\x1d", "\x1e", "\x85", "\u2028", "\u2029"):
            self.assertNotIn(separator, value)
        row = D.parse_registry_metadata(
            ",".join(f"{key}={value}" for key, value in annotation.items())
        )
        self.assertEqual(row["launch_mismatch_observed"], "runtime_root:/x")
        self.assertEqual(row["launch_mismatch_roots"], "runtime_root")

    def test_the_annotation_survives_the_real_registry_writer(self):
        # Review B3: the four keys were absent from ATTEMPT_MUTABLE_METADATA, so
        # annotate_attempt_row raised attempt-immutable-metadata-mutation inside
        # the launcher's except block, `close_job_row` never ran, and the attempt
        # leaked open with a sealed launch_home. Every unit test passed because
        # none of them went through the writer. This one does.
        detail = self._detail({
            "runtime_root": {
                "expected": {"path": "/home/u/.local/share/hearting/releases/v1"},
                "actual": {"path": "/home/u/.codex/.harness/bundles/release-v1-a/source"},
                "fields": ["path", "release_id"],
            },
        })
        with tempfile.TemporaryDirectory() as tmp:
            jobs = Path(tmp) / "jobs.log"
            attempt = "att-" + "b" * 32
            meta = ",".join((
                "attempt_schema_version=2", "dispatch_depth=1", "transport=headless",
                "execution_surface=registered-headless", "registered_worker=1",
                "fallback_hop=same-harness-headless", "worker_type=owner",
                "unit=_kernel/owner", f"attempt_id={attempt}", "launch_claimed=1",
            ))
            jobs.write_text("\t".join((
                "2026-09-04T00:00:00Z", "open", "repo", "worktree", "q-fixture", meta,
            )) + "\n", encoding="utf-8")
            annotation = {"launch_outcome": "never-launched"}
            annotation.update(D.launch_mismatch_annotation(detail))
            self.assertTrue(D.annotate_attempt_row(jobs, attempt, annotation))
            row = D.parse_registry_metadata(
                jobs.read_text(encoding="utf-8").splitlines()[-1].split("\t")[5]
            )
            self.assertEqual(row["launch_mismatch_roots"], "runtime_root")
            self.assertEqual(row["launch_mismatch_fields"], "runtime_root:path|release_id")
            self.assertTrue(row["launch_mismatch_expected"].startswith("runtime_root:"))
            self.assertEqual(row["launch_outcome"], "never-launched")
            # The row still closes, and the diagnostic survives the close.
            self.assertTrue(
                D.close_attempt_row(jobs, attempt, "dead-launch-runtime-root-mismatch")
            )
            closed = D.parse_registry_metadata(
                jobs.read_text(encoding="utf-8").splitlines()[-1].split("\t")[5]
            )
            self.assertEqual(closed["launch_mismatch_roots"], "runtime_root")

    def test_the_reported_paths_name_the_root_they_describe(self):
        # Review S7: an alphabetical first pick let a row list three roots while
        # its paths silently described a different one.
        detail = self._detail({
            "grounding_roots.cwd": {"expected": {"path": "/CWD-A"},
                                    "actual": {"path": "/CWD-B"}, "fields": ["release_id"]},
            "jobs_path": {"fields": ["path"]},
            "runtime_root": {"expected": {"path": "/REL"}, "actual": {"path": "/BUNDLE"},
                             "fields": ["path"]},
        })
        annotation = D.launch_mismatch_annotation(detail)
        self.assertEqual(
            annotation["launch_mismatch_roots"],
            "grounding_roots.cwd|jobs_path|runtime_root",
        )
        self.assertEqual(annotation["launch_mismatch_fields"], "runtime_root:path")
        self.assertEqual(annotation["launch_mismatch_expected"], "runtime_root:/REL")
        self.assertEqual(annotation["launch_mismatch_observed"], "runtime_root:/BUNDLE")

    def test_an_unreadable_detail_is_not_a_second_failure(self):
        for detail in ("", "launch-runtime-root-mismatch", "reason not-json",
                       'reason {"mismatches":{}}', 'reason {"mismatches":[]}',
                       "reason null"):
            self.assertEqual(D.launch_mismatch_annotation(detail), {}, detail)


class ForegroundOutcomeSealTest(unittest.TestCase):
 def _jobs(self, directory, extra=""):
  jobs=Path(directory)/"jobs.log"
  jobs.write_text(
   "2026-09-11T00:00:00Z\topen\t/r\t/w\treview\t"
   "attempt_schema_version=2,dispatch_depth=1,transport=headless,"
   "execution_surface=registered-headless,registered_worker=1,"
   "fallback_hop=same-harness-headless,worker_type=review,"
   "launch_lifecycle=foreground-scoped,attempt_id=att-contract,"
   "pid=123,pid_start=456,pgid=123,pid_ns=pid:[1],pid_observer_ns=pid:[1]"
   + extra + "\n", encoding="utf-8")
  return jobs

 def test_partial_and_seventh_outcome_keys_are_rejected_without_mutation(self):
  for extra, reason in (
   (",foreground_outcome_schema=1", "foreground-outcome-partial"),
   (",foreground_outcome_schema=1,foreground_outcome_ready=1,foreground_extra=x", "foreground-outcome-malformed"),
  ):
   with self.subTest(reason=reason), tempfile.TemporaryDirectory() as td:
    jobs=self._jobs(td, extra)
    before=jobs.read_bytes()
    with self.assertRaises(D.DispatchContractError) as ctx:
     D.seal_foreground_result(jobs,"att-contract",123,"456",123,exit_code=0,failure="",group_empty=True)
    self.assertEqual(ctx.exception.reason, reason)
    self.assertEqual(jobs.read_bytes(), before)

 def test_each_route_identity_key_refuses_authority(self):
  for key in D.ROUTE_IDENTITY_METADATA_KEYS:
   with self.subTest(key=key), tempfile.TemporaryDirectory() as td:
    jobs=self._jobs(td, f",{key}=route-value")
    with self.assertRaises(D.DispatchContractError) as ctx:
     D.seal_foreground_result(jobs,"att-contract",123,"456",123,exit_code=0,failure="",group_empty=True)
    self.assertEqual(ctx.exception.reason, "foreground-outcome-ineligible")

 def test_concurrent_identical_seals_converge_and_conflict_preserves_bytes(self):
  with tempfile.TemporaryDirectory() as td:
   jobs=self._jobs(td)
   barrier=threading.Barrier(2)
   results=[]
   def identical():
    barrier.wait()
    try: results.append(D.seal_foreground_result(jobs,"att-contract",123,"456",123,exit_code=0,failure="",group_empty=True))
    except Exception as exc: results.append(exc)
   threads=[threading.Thread(target=identical) for _ in range(2)]
   for thread in threads: thread.start()
   for thread in threads: thread.join()
   self.assertEqual(len(results), 2)
   self.assertTrue(all(isinstance(item, D.SealedForegroundOutcome) for item in results))
   committed=jobs.read_bytes()
   with self.assertRaises(D.DispatchContractError) as ctx:
    D.seal_foreground_result(jobs,"att-contract",123,"456",123,exit_code=7,failure="exit-7",group_empty=True)
   self.assertEqual(ctx.exception.reason, "foreground-outcome-conflict")
   self.assertEqual(jobs.read_bytes(), committed)


class _AttemptPolicyFixture(unittest.TestCase):
 """Shared route-file plumbing for the depth-1 registration tests below."""
 def policy(self,route,**kw):
  args=dict(route_node="frame",intensity="standard",harness="codex",dispatch_depth=1,
   parent_slug=None,execution_surface="registered-headless",registered_worker=True,
   fallback_hop="same-harness-headless",fallback_ordinal=1,parent_harness="claude",
   parent_transport="headless",parent_sandbox="workspace-write",launch_authority="conductor")
  args.update(kw)
  with tempfile.TemporaryDirectory() as td:
   path=Path(td)/"route.json"; path.write_text(json.dumps(route))
   return D.headless_attempt_policy(route_file=str(path),**args)
 def refusal(self,route,**kw):
  with self.assertRaises(D.DispatchContractError) as caught: self.policy(route,**kw)
  return caught.exception

class FrameLegRegistrationTest(_AttemptPolicyFixture):
 """N1: a standard+ frame leg is dispatch depth 1 and carries NO `fallback_hops`.

 The compiler attaches a checked chain to depth-2 nodes only, so before the
 early return every frame registration died at `route-fallback-hops-missing`
 while compile and route-verify both passed. These tests pin the return AND
 the three refusals that fence it, and -- the load-bearing half -- pin that a
 node MISSING the axes still fails loudly rather than slipping through.
 """
 def frame_node(self,**overrides):
  node={"id":"frame","dispatch_depth":1,"worker_type":"frame","unit":"plan/frame","launch_authority":"depth-0"}
  node.update(overrides)
  return {key:value for key,value in node.items() if value is not None}
 def route(self,node,harnesses=("codex","claude")):
  return {"schema_version":2,"effective_intensity":"standard",
   "dispatch_evidence":{"tuples":[
    {"parent_harness":"claude","parent_transport":"headless",
     "parent_sandbox":"workspace-write","child_harness":harness,
     "launch_authority":"conductor","status":"supported"} for harness in harnesses]},
   "nodes":[node,{"id":"plan","dispatch_depth":2,"fallback_hops":[
    {"ordinal":1,"fallback_hop":"same-harness-headless","candidates":[]}]}]}

 def test_a_well_formed_frame_leg_registers_on_both_headless_hops(self):
  """The positive case, on both hops the frame pair may use. It never reaches
  the `fallback_hops` check -- the node deliberately has no chain at all."""
  node=self.frame_node()
  self.assertNotIn("fallback_hops",node)
  for hop,ordinal in (("same-harness-headless",1),("cross-harness-headless",2)):
   with self.subTest(hop=hop):
    policy=self.policy(self.route(node),fallback_hop=hop,fallback_ordinal=ordinal)
    self.assertEqual(policy["fallback_hop"],hop)
    self.assertEqual(policy["fallback_ordinal"],ordinal)
    self.assertFalse(policy["quick"])
    self.assertIsNone(policy["terminal_attempt_limit"])

 def test_an_absent_axis_key_fails_loudly_instead_of_taking_the_early_return(self):
  """The guard against "the key was added but nothing reads it". A frame node
  that does not SAY it is one takes the ordinary standard+ path, where its
  missing chain is a loud refusal -- not a silent admission."""
  for missing in ("worker_type","unit"):
   with self.subTest(missing=missing):
    node=self.frame_node(**{missing:None})
    self.assertNotIn(missing,node)
    exception=self.refusal(self.route(node))
    self.assertEqual(exception.reason,"route-fallback-hops-missing")
    self.assertEqual(exception.detail,"frame")
  # ...and a wrong value is refused the same way, not merely an absent key.
  for wrong in ({"worker_type":"owner"},{"unit":"_kernel/owner"}):
   with self.subTest(wrong=wrong):
    self.assertEqual(self.refusal(self.route(self.frame_node(**wrong))).reason,
                     "route-fallback-hops-missing")

 def test_a_stringly_typed_registered_worker_is_the_frame_branchs_own_refusal(self):
  """The one surface refusal that is genuinely the frame branch's to make.

  `validate_attempt_metadata` normalizes `"1"` to True and lets the call
  through, so the branch's `registered_worker is not True` identity check is
  the only thing standing between a stringly-typed caller and an unchecked
  registration -- and it must answer `frame-route-surface-invalid`, not
  quick's `quick-route-surface-invalid`."""
  route=self.route(self.frame_node())
  self.assertTrue(D._registered_worker("1"))  # the validator is genuinely satisfied
  exception=self.refusal(route,registered_worker="1")
  self.assertEqual((exception.reason,exception.detail),
                   ("frame-route-surface-invalid","registered-headless"))
  self.assertNotEqual(exception.reason,"quick-route-surface-invalid")

 def test_a_non_headless_surface_or_hop_is_refused_before_the_frame_branch(self):
  """The other two frame-surface clauses are belt-and-braces: this entry point
  always validates as a registered-headless WRAPPER, so a non-registered
  surface or a non-headless hop is refused one layer earlier, with that
  layer's own reason. Both layers are pinned -- the observable refusal
  unmuted, and the branch's own clause with the outer layer muted -- so
  neither can be dropped on the assumption that the other still covers it."""
  route=self.route(self.frame_node())
  for kw,outer in (
    (dict(execution_surface="claude-subagent",registered_worker=False,
          fallback_hop="native-subagent",fallback_ordinal=3),
     "headless-wrapper-surface-mismatch"),
    (dict(fallback_hop="inline",fallback_ordinal=4),
     "registered-worker-fallback-mismatch"),
  ):
   with self.subTest(outer=outer):
    self.assertEqual(self.refusal(route,**kw).reason,outer)
    with patch_split(D,"validate_attempt_metadata"):
     inner=self.refusal(route,**kw)
    self.assertEqual(inner.reason,"frame-route-surface-invalid")
    self.assertNotEqual(inner.reason,"quick-route-surface-invalid")

 def test_the_requested_harness_must_be_in_the_routes_checked_evidence(self):
  """Standard+ HAS checked dispatch evidence, so the harness is verified
  against it rather than taken on trust. A frame leg may run on the harness its
  owner may run on (a supported tuple's parent) or on one its own launch was
  checked for (a supported tuple's child): `route_authority.depth1_supported_harnesses`."""
  route=self.route(self.frame_node(),harnesses=("codex",))
  # claude is the parent of the only supported tuple: eligible
  self.assertEqual(self.policy(route,harness="claude")["fallback_hop"],"same-harness-headless")
  # opencode appears nowhere in the supported rows
  exception=self.refusal(route,harness="opencode")
  self.assertEqual((exception.reason,exception.detail),("frame-harness-unsupported","opencode"))
  # an `unsupported` row is not a supported row, for parent or child
  degraded=self.route(self.frame_node())
  degraded["dispatch_evidence"]["tuples"].append(
   {"parent_harness":"opencode","parent_transport":"headless","parent_sandbox":"workspace-write",
    "child_harness":"opencode","launch_authority":"conductor","status":"unsupported"})
  self.assertEqual(self.refusal(degraded,harness="opencode").reason,"frame-harness-unsupported")
  self.assertEqual(self.policy(degraded,harness="codex")["fallback_hop"],"same-harness-headless")

 def test_incident_rt_ad3fb_frame_pin_harness_is_registered_through_parent_rows(self):
  """rt-ad3fb: every child_harness=opencode tuple was unsupported; the
  parent_harness=opencode rows (child claude/codex) were supported."""
  fixture=json.loads((Path(__file__).resolve().parent/"fixtures"/"frame-assignment-incidents-1101.json").read_text())
  rt=fixture["rt_ad3fb"]
  route={"schema_version":2,"route_id":rt["route_id"],"effective_intensity":"standard",
   "dispatch_evidence":rt["dispatch_evidence"],
   "nodes":[{"id":"frame","dispatch_depth":1,"worker_type":"frame","unit":"plan/frame",
             "launch_authority":"depth-0","perspective":"primary-frame"},
            {"id":"frame-alternative","dispatch_depth":1,"worker_type":"frame","unit":"plan/frame",
             "launch_authority":"depth-0","perspective":"alternative-frame"},
            {"id":"plan","dispatch_depth":2,"fallback_hops":[
             {"ordinal":1,"fallback_hop":"same-harness-headless","candidates":[]}]}]}
  self.assertEqual({r["status"] for r in rt["dispatch_evidence"]["tuples"] if r["child_harness"]=="opencode"},
                   {"unsupported"})
  for node in ("frame","frame-alternative"):
   with self.subTest(node=node):
    policy=self.policy(route,route_node=node,harness="opencode",parent_harness="claude",
                       fallback_hop="cross-harness-headless",fallback_ordinal=2)
    self.assertEqual(policy["fallback_hop"],"cross-harness-headless")
  # the pair admission the selector runs for the second leg
  with tempfile.TemporaryDirectory() as td:
   jobs=Path(td)/"jobs.log"; jobs.write_text("")
   self.assertEqual(D.frame_harness_admission(route,jobs,[],["opencode","opencode"],["top","top"]),[])
   self.assertEqual(D.frame_harness_admission(route,jobs,[],["codex","opencode"],["top","top"]),[])
   with self.assertRaises(D.DispatchContractError) as caught:
    D.frame_harness_admission(route,jobs,[],["opencode","gemini"],["top","top"])
   self.assertEqual(caught.exception.reason,"frame-harness-unsupported")

 def test_launch_authority_and_depth_zero_are_not_the_same_axis(self):
  """A frame leg is launched under `launch_authority: "depth-0"`, which is a
  DIFFERENT axis from the fallback-chain authority enum. Conflating them was
  the wide change this cycle deliberately rejected; pin that they stay apart."""
  self.assertNotIn("depth-0",D.LAUNCH_AUTHORITIES)
  self.assertEqual(D.LAUNCH_AUTHORITIES,{"conductor","ancestor-broker"})

class QuickThreeNodeRegistrationTest(_AttemptPolicyFixture):
 """Quick is a three-node route, so its shape check is a per-node-id table."""
 NODES={
  "one-shot":("owner","_kernel/owner"),
  "frame":("frame","plan/frame"),
  "frame-alternative":("frame","plan/frame"),
 }
 def route(self,**overrides):
  nodes=[]
  for node_id,(worker_type,unit) in self.NODES.items():
   node={"id":node_id,"dispatch_depth":1,"worker_type":worker_type,"unit":unit,
         "execution_surface":"registered-headless","registered_worker":True}
   node.update(overrides.get(node_id) or {})
   nodes.append(node)
  # a node id quick's table does not know, present in the route so the walk
  # gets past `route-node-unknown` and reaches the shape table itself
  nodes.append({"id":"mystery","dispatch_depth":1,"worker_type":"frame","unit":"plan/frame",
                "execution_surface":"registered-headless","registered_worker":True})
  return {"schema_version":2,"effective_intensity":"quick","nodes":nodes,
   "registered_headless_candidates":[
    {"harness":harness,"transport":"headless","surface":"registered-headless",
     "status":"supported"} for harness in ("codex","claude")]}

 def test_each_node_id_must_carry_its_own_tuple(self):
  for node_id in self.NODES:
   with self.subTest(node_id=node_id):
    policy=self.policy(self.route(),route_node=node_id,intensity="quick")
    self.assertTrue(policy["quick"])
    self.assertEqual(policy["terminal_attempt_limit"],1)  # one candidate per harness
  for node_id,wrong in (("one-shot",{"worker_type":"frame"}),
                        ("one-shot",{"unit":"plan/frame"}),
                        ("frame",{"worker_type":"owner"}),
                        ("frame",{"unit":"_kernel/owner"}),
                        ("frame-alternative",{"worker_type":"owner"}),
                        ("frame-alternative",{"unit":"_kernel/owner"})):
   with self.subTest(node_id=node_id,wrong=wrong):
    exception=self.refusal(self.route(**{node_id:wrong}),route_node=node_id,intensity="quick")
    if (node_id,wrong)==("one-shot",{"unit":"plan/frame"}):
     # the owner is read from the nodes (a `one-shot` node of unit `_kernel/owner`): a one-shot node that is not
     # one reads as no owner, so the route is not a serial-attempt route and its depth-1 node is refused by the
     # checked-chain rule instead (still a refusal; only the rule that names it differs)
     self.assertEqual((exception.reason,exception.detail),("route-fallback-hops-missing",node_id))
    else:
     self.assertEqual((exception.reason,exception.detail),("quick-route-shape-invalid",node_id))

 def test_a_node_id_outside_the_table_is_a_shape_refusal(self):
  """`mystery` is a real node in the route -- it is not `route-node-unknown`.
  Quick admits exactly three ids and nothing else, however well formed."""
  exception=self.refusal(self.route(),route_node="mystery",intensity="quick")
  self.assertEqual((exception.reason,exception.detail),("quick-route-shape-invalid","mystery"))

 def test_the_same_harness_pin_narrowed_to_the_work_node(self):
  """The pin exists to keep quick's WORK on one harness. The frame pair's one
  MANDATORY independence axis is cross-harness, so keeping the restriction
  system-wide would have broken the pair it was meant to protect."""
  exception=self.refusal(self.route(),route_node="one-shot",intensity="quick",
   fallback_hop="cross-harness-headless",fallback_ordinal=2,harness="claude")
  self.assertEqual((exception.reason,exception.detail),
                   ("quick-fallback-forbidden","cross-harness-headless"))
  for node_id in ("frame","frame-alternative"):
   with self.subTest(node_id=node_id):
    policy=self.policy(self.route(),route_node=node_id,intensity="quick",
     fallback_hop="cross-harness-headless",fallback_ordinal=2,harness="claude")
    self.assertEqual(policy["fallback_hop"],"cross-harness-headless")
    self.assertTrue(policy["quick"])
  # a frame leg is still fenced to the two HEADLESS hops -- widening the pin
  # did not open the native-subagent or inline hops to it
  with patch_split(D,"validate_attempt_metadata"):
   for hop in ("native-subagent","inline"):
    with self.subTest(hop=hop):
     exception=self.refusal(self.route(),route_node="frame",intensity="quick",
      fallback_hop=hop,fallback_ordinal=3)
     self.assertEqual((exception.reason,exception.detail),("quick-fallback-forbidden",hop))

 def test_the_surface_refusal_stays_quicks_own_reason(self):
  """Quick reads the surface off the NODE (the frame branch reads it off the
  caller's arguments); the two refusals must not be confused for each other."""
  for node_id in self.NODES:
   with self.subTest(node_id=node_id):
    exception=self.refusal(self.route(**{node_id:{"registered_worker":False}}),
     route_node=node_id,intensity="quick")
    self.assertEqual(exception.reason,"quick-route-surface-invalid")
    self.assertNotEqual(exception.reason,"frame-route-surface-invalid")


def _deferred_pending_row_metadata():
    return {
        "note": "completion-deferred",
        "failure_class": "infrastructure",
        "classifier_source": D.DEFERRED_COMPLETION_SOURCE,
    }


def _deferred_completed_row_metadata():
    metadata = _deferred_pending_row_metadata()
    metadata.update({
        "note": "completed-marker",
        "completion_marker": "/artifacts/.runtime/completions/execute.json",
    })
    return metadata


class MarkerBoundRowVerdictDeferredTest(unittest.TestCase):
    """C11 (S3a): one atomic-pass predicate, `verdict_pass`/`success_note`.

    The marker-append writer already stamps `note=completed-marker` on a
    deferred row the instant its marker is published (5784-5786), so this
    predicate's pre-existing `note in SUCCESS_NOTES` branch already reads
    that as PASS -- there is no red state to force here. This test pins the
    post-swap behaviour instead of proving a regression.
    """

    def test_pending_deferred_row_is_not_pass(self):
        self.assertNotEqual(D._marker_bound_row_verdict(_deferred_pending_row_metadata()), "PASS")

    def test_marker_bound_deferred_row_is_pass(self):
        self.assertEqual(D._marker_bound_row_verdict(_deferred_completed_row_metadata()), "PASS")


class FrameUnavailabilitySkipsCompletedDeferredLegTest(unittest.TestCase):
    """C12 (S3a): `_frame_capacity_failures` must not re-litigate a leg whose
    completion was only deferred by the completion-budget transport."""

    def _route(self):
        return {"route_id": "rt-frame-deferred", "route_hash": "sha256:" + "5" * 64}

    def _row_line(self, harness, metadata):
        pipe = ",".join(f"{key}={value}" for key, value in metadata.items())
        return f"2026-09-24T00:00:00Z\tdone\t/r\t/w\tframe\t{pipe}"

    def test_completed_deferred_leg_is_not_treated_as_unavailable(self):
        import codex_dispatch_terminal
        route = self._route()
        metadata = {
            "route_id": route["route_id"], "route_hash": route["route_hash"],
            "worker_type": "frame", "dispatch_depth": "1", "harness": "codex",
            "attempt_id": "att-frame-deferred",
        }
        metadata.update(_deferred_completed_row_metadata())
        lines = [self._row_line("codex", metadata)]
        # `verdict_pass` must short-circuit the skip before this terminal
        # inspection is ever reached -- stub it to look like a genuine
        # capacity death so an un-fixed skip condition (still reading plain
        # `failure_class == "pass"`) would fall through and misclassify this
        # completed-deferred leg as unavailable.
        with patch_split(
            D, "attempt_process_quiescence",
            return_value=D.ProcessQuiescence("quiescent", "no-pid"),
        ), mock.patch.object(
            codex_dispatch_terminal, "inspect_terminal_attempt",
            return_value={"failure_class": "capacity"},
        ):
            unavailable = D._frame_capacity_failures(route, lines, {"codex"})
        self.assertEqual(unavailable, {})

    def test_still_pending_leg_can_be_found_unavailable(self):
        import codex_dispatch_terminal
        route = self._route()
        metadata = {
            "route_id": route["route_id"], "route_hash": route["route_hash"],
            "worker_type": "frame", "dispatch_depth": "1", "harness": "codex",
            "attempt_id": "att-frame-capacity", "failure_class": "capacity",
            "note": "dead-capacity",
        }
        lines = [self._row_line("codex", metadata)]
        with patch_split(
            D, "attempt_process_quiescence",
            return_value=D.ProcessQuiescence("quiescent", "no-pid"),
        ), mock.patch.object(
            codex_dispatch_terminal, "inspect_terminal_attempt",
            return_value={"failure_class": "capacity"},
        ):
            unavailable = D._frame_capacity_failures(route, lines, {"codex"})
        self.assertEqual(unavailable, {"codex": "att-frame-capacity"})


class SourceLineageRowFieldsTest(unittest.TestCase):
    def test_source_lineage_row_fields_carry_launch_head(self):
        validation = {"source_lineage": {
            "kind": "descendant", "sealed": "a"*40, "observed": "b"*40,
            "distance": 1, "branch": "main", "reason": None,
        }}
        fields = D.source_lineage_row_fields(validation)
        self.assertEqual(fields, {
            "launch_head": "b"*40, "source_commit_sealed": "a"*40,
            "source_commit_distance": "1", "source_commit_branch": "main",
        })

    def test_absent_or_unverifiable_source_lineage_contributes_nothing(self):
        self.assertEqual(D.source_lineage_row_fields(None), {})
        self.assertEqual(D.source_lineage_row_fields({}), {})
        self.assertEqual(
            D.source_lineage_row_fields({"source_lineage": {"kind": "unverifiable", "reason": "not-a-repo"}}),
            {},
        )

    def test_exact_kind_carries_distance_zero(self):
        validation = {"source_lineage": {
            "kind": "exact", "sealed": "a"*40, "observed": "a"*40,
            "distance": 0, "branch": "main",
        }}
        fields = D.source_lineage_row_fields(validation)
        self.assertEqual(fields["source_commit_distance"], "0")
        self.assertEqual(fields["launch_head"], "a"*40)


class DiffAttributionTest(unittest.TestCase):
    def _repo(self, tmp):
        repo = Path(tmp)/"repo"; repo.mkdir()
        subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True)
        subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@t"], check=True)
        subprocess.run(["git", "-C", str(repo), "config", "user.name", "t"], check=True)
        (repo/"a").write_text("1")
        subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
        subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "a"], check=True)
        sealed = subprocess.run(
            ["git", "-C", str(repo), "rev-parse", "HEAD"], capture_output=True, text=True, check=True,
        ).stdout.strip()
        return repo, sealed

    def _route(self, repo, sealed):
        return {
            "route_id": "rt-diff-fixture", "source_commit": sealed, "cwd": str(repo),
            "nodes": [
                {"id": "execute", "depends_on": []},
                {"id": "test", "depends_on": ["execute"]},
                {"id": "report", "depends_on": ["test"]},
            ],
        }

    def test_a_sd156_5_impl_review_diff_base_is_execute_launch_head(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo, sealed = self._repo(tmp)
            (repo/"a").write_text("2")
            subprocess.run(["git", "-C", str(repo), "commit", "-qam", "execute output"], check=True)
            head = subprocess.run(
                ["git", "-C", str(repo), "rev-parse", "HEAD"], capture_output=True, text=True, check=True,
            ).stdout.strip()
            route = self._route(repo, sealed)
            jobs = Path(tmp)/"jobs.log"
            pipe = f"route_id=rt-diff-fixture,route_node=execute,attempt_id=att-execute,launch_head={head}"
            jobs.write_text(
                "2026-09-26T00:00:00Z\tdone\trepo\tworktree\tslug\t"+pipe+"\n", encoding="utf-8",
            )
            test_node = route["nodes"][1]
            lines = D.diff_attribution_lines(route, test_node, jobs)
            self.assertEqual(lines, [f"diff_base={head}", f"pre_node_commits={head}"])
            # `report` is also downstream of `execute` (through `test`), not just
            # execute's direct dependent.
            report_node = route["nodes"][2]
            self.assertEqual(D.diff_attribution_lines(route, report_node, jobs), lines)

    def test_a_sd156_5_claude_wrapper_prompt_carries_diff_attribution(self):
        """A-SD156-5, claude wrapper leg: `test_a_sd156_5_impl_review_diff_base_
        is_execute_launch_head` above proves `dispatch_contract.
        diff_attribution_lines` itself; it never touches the wrapper's own
        `diff_attribution_prompt`, which is the actual function the "Dispatch
        metadata:" block calls (`dispatch-headless.py:671`). This drives the
        real wrapper function, on a route file and jobs.log read from disk
        exactly the way a live launch would, and asserts the assembled prompt
        fragment contains `diff_base=`/`pre_node_commits=`."""
        wrapper_path = ROOT / "adapters" / "claude" / "bin" / "dispatch-headless.py"
        spec = importlib.util.spec_from_file_location("claude_wrapper_diff_attribution", wrapper_path)
        wrapper = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(wrapper)
        with tempfile.TemporaryDirectory() as tmp:
            repo, sealed = self._repo(tmp)
            (repo / "a").write_text("2")
            subprocess.run(["git", "-C", str(repo), "commit", "-qam", "execute output"], check=True)
            head = subprocess.run(
                ["git", "-C", str(repo), "rev-parse", "HEAD"], capture_output=True, text=True, check=True,
            ).stdout.strip()
            route = self._route(repo, sealed)
            route_path = Path(tmp) / "route.json"
            route_path.write_text(json.dumps(route), encoding="utf-8")
            jobs = Path(tmp) / "jobs.log"
            pipe = f"route_id=rt-diff-fixture,route_node=execute,attempt_id=att-execute,launch_head={head}"
            jobs.write_text(
                "2026-09-26T00:00:00Z\tdone\trepo\tworktree\tslug\t" + pipe + "\n", encoding="utf-8",
            )
            args = type("Args", (), {
                "route_file": str(route_path), "route_node": "test",
                "agent_home": Path(tmp), "jobs": jobs,
            })()
            fragment = wrapper.diff_attribution_prompt(args)
        self.assertEqual(fragment, f"- diff_base={head}\n- pre_node_commits={head}\n")

    def test_execute_node_itself_gets_no_diff_attribution(self):
        route = {"route_id": "rt", "nodes": [{"id": "execute", "depends_on": []}]}
        self.assertEqual(
            D.diff_attribution_lines(route, route["nodes"][0], Path("/nonexistent")), [],
        )

    def test_no_terminal_execute_attempt_yields_no_lines(self):
        with tempfile.TemporaryDirectory() as tmp:
            jobs = Path(tmp)/"jobs.log"; jobs.write_text("")
            route = {
                "route_id": "rt",
                "nodes": [{"id": "execute", "depends_on": []}, {"id": "test", "depends_on": ["execute"]}],
            }
            self.assertEqual(D.diff_attribution_lines(route, route["nodes"][1], jobs), [])

    def test_node_not_downstream_of_execute_yields_no_lines(self):
        with tempfile.TemporaryDirectory() as tmp:
            jobs = Path(tmp)/"jobs.log"; jobs.write_text("")
            route = {
                "route_id": "rt",
                "nodes": [{"id": "plan", "depends_on": []}, {"id": "execute", "depends_on": ["plan"]}],
            }
            self.assertEqual(D.diff_attribution_lines(route, route["nodes"][0], jobs), [])



def namespace_row_metadata(attempt="att-namespace-extinct"):
 # The 5th Codex run's plan row: a receiptless namespace-local worker whose
 # recorded (kernel-shaped) PID namespace is not this observer's.
 return {"attempt_id":attempt,"route_id":"rt-namespace","route_hash":"sha256:"+"5"*64,
         "route_node":"plan","pid":"464","pid_start":D.process_start_ticks(os.getpid()),"pgid":"464",
         "pid_scope":"namespace-local","pid_observer_ns":"pid:[4026534323]",
         "pid_ns":"pid:[4026534323]","registered_worker":"1",
         "launch_lifecycle":"foreground-scoped"}

def namespace_row(attempt,status="open",**extra):
 # attempt_row() already carries registered_worker=1 (CURRENT).
 metadata={key:value for key,value in namespace_row_metadata(attempt).items()
           if key!="registered_worker"}
 return attempt_row({**metadata,**extra},status=status)


class NamespaceGoneTest(unittest.TestCase):
 """B1: both recorded namespaces must be extinct; present wins, then unverifiable."""

 def walk(self,entries,*,host_like=True,self_ns="pid:[4026531836]"):
  def readlink(path):
   if path=="/proc/self/ns/pid":return self_ns
   return entries[path.split("/")[2]]
  stack=contextlib.ExitStack()
  stack.enter_context(mock.patch.object(D.os,"readlink",side_effect=readlink))
  stack.enter_context(mock.patch.object(D.os,"listdir",return_value=list(entries)))
  stack.enter_context(patch_split(D,"_current_observer_is_host_like",return_value=host_like))
  return stack

 def test_extinct_only_when_every_recorded_namespace_is_gone(self):
  metadata=namespace_row_metadata()
  with self.walk({"7":"pid:[4026531836]"}):
   self.assertEqual(D.namespace_gone(metadata),"extinct")
  split={**metadata,"pid_ns":"pid:[4026534999]"}
  with self.walk({"7":"pid:[4026531836]"}):
   self.assertEqual(D.namespace_gone(split),"extinct")
  # One of the two still has a process: not a death.
  with self.walk({"7":"pid:[4026534999]"}):
   self.assertEqual(D.namespace_gone(split),"present")
  with self.walk({"7":"pid:[4026534323]"}):
   self.assertEqual(D.namespace_gone(split),"present")

 def test_inode_reuse_reads_present(self):
  # A recycled inode on an unrelated live namespace is a value match.
  with self.walk({"9":"pid:[4026534323]"}):
   self.assertEqual(D.namespace_gone(namespace_row_metadata()),"present")

 def test_any_unverifiable_namespace_is_unverifiable_unless_one_is_present(self):
  split={**namespace_row_metadata(),"pid_ns":"pid:[4026534999]"}
  for states,expected in (
   ({"pid:[4026534323]":"extinct","pid:[4026534999]":"unverifiable"},"unverifiable"),
   ({"pid:[4026534323]":"unverifiable","pid:[4026534999]":"extinct"},"unverifiable"),
   ({"pid:[4026534323]":"unverifiable","pid:[4026534999]":"present"},"present"),
  ):
   with self.subTest(states=states), patch_split(
     D,"_recorded_pid_namespace_state",side_effect=lambda value,states=states:states[value]):
    self.assertEqual(D.namespace_gone(split),expected)

 def test_sandboxed_observer_and_incomplete_walk_are_unverifiable(self):
  with self.walk({"7":"pid:[4026531836]"},host_like=False):
   self.assertEqual(D.namespace_gone(namespace_row_metadata()),"unverifiable")
  import errno
  def readlink(path):
   if path=="/proc/self/ns/pid":return "pid:[4026531836]"
   raise OSError(errno.EIO,"io")
  with mock.patch.object(D.os,"readlink",side_effect=readlink), \
       mock.patch.object(D.os,"listdir",return_value=["7"]), \
       patch_split(D,"_current_observer_is_host_like",return_value=True):
   self.assertEqual(D.namespace_gone(namespace_row_metadata()),"unverifiable")

 def test_rows_without_a_recorded_kernel_namespace_prove_nothing(self):
  base=namespace_row_metadata()
  for mutation in ({"pid_observer_ns":""},{"pid_scope":"host-visible"},
                   {"registered_worker":"0"},{"pid_observer_ns":"pid:[source]"},
                   {"pid_ns":"pid:[inner]"}):
   with self.subTest(mutation=mutation), patch_split(
     D,"_recorded_pid_namespace_state",return_value="extinct") as walk:
    self.assertEqual(D.namespace_gone({**base,**mutation}),"unverifiable")
    walk.assert_not_called()


class NamespaceExtinctQuiescenceTest(unittest.TestCase):
 """B1: extinct namespaces + a complete host walk with no tag = quiescent."""

 def verdict(self,metadata=None,*,gone="extinct",host=None,ordinary=None,terminal_receipt=False):
  metadata=metadata or namespace_row_metadata()
  host=host or D.ProcessGroupObservation("empty")
  ordinary=ordinary or D.ProcessGroupObservation(
   "unverifiable",(),"observer-namespace-mismatch")
  def probe(_metadata,*,host_complete=False):
   return host if host_complete else ordinary
  with patch_split(D,"namespace_gone",return_value=gone), \
       patch_split(D,"attempt_tagged_descendants",side_effect=probe):
   return D.attempt_process_quiescence(metadata,terminal_receipt=terminal_receipt)

 def test_extinct_namespaces_and_empty_host_walk_are_quiescent_past_the_receipt_gate(self):
  for terminal_receipt in (False,True):
   with self.subTest(terminal_receipt=terminal_receipt):
    self.assertEqual(self.verdict(terminal_receipt=terminal_receipt),
                     D.ProcessQuiescence("quiescent",D.NAMESPACE_EXTINCT_REASON))

 def test_a_namespace_that_is_not_proven_gone_keeps_the_previous_verdict(self):
  # One namespace still present, an observer that cannot see (sandbox), or
  # a recycled inode (present) -- exactly the old answers.
  for gone in ("present","unverifiable"):
   with self.subTest(gone=gone):
    self.assertEqual(self.verdict(gone=gone),
                     D.ProcessQuiescence("unverifiable","process-namespace-unverifiable"))
    self.assertEqual(self.verdict(gone=gone,terminal_receipt=True),
                     D.ProcessQuiescence("unverifiable","post-exit-receipt-incomplete"))

 def test_a_tagged_process_in_another_namespace_is_live(self):
  live=D.ProcessGroupObservation("populated",((4242,"1","S"),))
  self.assertEqual(self.verdict(host=live),
                   D.ProcessQuiescence("live","attempt-descendant-live",4242))

 def test_incomplete_walk_or_sandboxed_observer_is_never_absence(self):
  for host in (D.ProcessGroupObservation("unverifiable",(),"procfs-environ:7:5"),
               D.ProcessGroupObservation("unverifiable",(),"observer-namespace-mismatch")):
   with self.subTest(reason=host.reason):
    self.assertEqual(self.verdict(host=host),
                     D.ProcessQuiescence("unverifiable","process-namespace-unverifiable"))
    self.assertEqual(self.verdict(host=host,terminal_receipt=True),
                     D.ProcessQuiescence("unverifiable","post-exit-receipt-incomplete"))

 def test_only_the_receiptless_no_identity_branch_is_widened(self):
  metadata=namespace_row_metadata()
  for governed in (D.ProcessQuiescence("unverifiable","local-process-identity-inaccessible"),
                   D.ProcessQuiescence("unverifiable","process-identity-missing")):
   with self.subTest(reason=governed.reason), \
        patch_split(D,"_attempt_process_quiescence_impl",return_value=governed), \
        patch_split(D,"attempt_tagged_descendants",
                          return_value=D.ProcessGroupObservation("empty")), \
        patch_split(D,"namespace_gone",return_value="extinct") as gone:
    self.assertEqual(D.attempt_process_quiescence(metadata).state,"unverifiable")
    gone.assert_not_called()
  legacy={key:value for key,value in metadata.items() if key!="attempt_id"}
  with patch_split(D,"namespace_gone",return_value="extinct") as gone:
   self.assertEqual(D.attempt_process_quiescence(legacy).reason,"process-namespace-unverifiable")
   gone.assert_not_called()
  # The governed-process-only surface is not widened at all.
  with patch_split(D,"namespace_gone",return_value="extinct"):
   self.assertEqual(D.attempt_governed_process_quiescence(metadata),
                    D.ProcessQuiescence("unverifiable","process-namespace-unverifiable"))

 def test_host_complete_walk_needs_a_host_like_observer_and_still_sees_tags(self):
  metadata=namespace_row_metadata(f"att-host-walk-{os.getpid()}")
  # Absence is a controlled fixture input. The actual tagged child below stays
  # a raw procfs observation, independent of this complete-walk comparison.
  with controlled_metadata_scope(metadata):
   for host_like,expected in ((True,"empty"),(False,"unverifiable")):
    with self.subTest(host_like=host_like), \
         patch_split(D,"_current_observer_is_host_like",return_value=host_like):
     self.assertEqual(D.attempt_tagged_descendants(metadata,host_complete=True).state,expected)
     with D.process_table_scan_scope():
      self.assertEqual(D.attempt_tagged_descendants(metadata,host_complete=True).state,expected)
     # The ordinary authority is unchanged: this observer did not record the row.
     self.assertEqual(D.attempt_tagged_descendants(metadata).reason,"observer-namespace-mismatch")
  child=subprocess.Popen([sys.executable,"-c","import time; time.sleep(30)"],
                         env={**os.environ,D.ATTEMPT_DESCENDANT_ENV:metadata["attempt_id"]})
  try:
   deadline=time.monotonic()+5
   while time.monotonic()<deadline:
    with patch_split(D,"_current_observer_is_host_like",return_value=True):
     found=D.attempt_tagged_descendants(metadata,host_complete=True)
    if found.state=="populated":break
    time.sleep(0.05)
   self.assertEqual(found.state,"populated")
   self.assertIn(child.pid,[member[0] for member in found.members])
  finally:
   child.kill();child.wait(timeout=5)

 def test_open_row_needs_reconcile_and_closed_rows_follow_their_outcome(self):
  metadata=namespace_row_metadata()
  with patch_split(D,"namespace_gone",return_value="extinct"), \
       patch_split(D,"attempt_tagged_descendants",
                         side_effect=lambda _m,*,host_complete=False:D.ProcessGroupObservation(
                          "empty" if host_complete else "unverifiable",(),
                          "" if host_complete else "observer-namespace-mismatch")):
   observed=D.observed_attempt_liveness("open",metadata,terminal_receipt_gate=True)
   self.assertEqual((observed.state,observed.process_state,observed.process_reason),
                    ("reconcile-needed","quiescent",D.NAMESPACE_EXTINCT_REASON))
   self.assertEqual(D.decide_attempt("open",metadata,process_state=observed.process_state,
                                     process_reason=observed.process_reason).action,"reconcile")
   for note,action,retry in (("dead-namespace-absent","inspect-failure","fallback"),
                             ("completed-marker","advance","")):
    with self.subTest(note=note):
     closed={**metadata,"note":note}
     observed=D.observed_attempt_liveness("done",closed)
     self.assertEqual((observed.state,observed.process_reason),
                      ("terminal",D.NAMESPACE_EXTINCT_REASON))
     decision=D.decide_attempt("done",closed,process_state=observed.process_state,
                               process_reason=observed.process_reason)
     self.assertEqual((decision.action,decision.retry_kind),(action,retry))

 def test_cleanup_settles_and_keeps_sealing_the_existing_receipt_when_provable(self):
  metadata={**namespace_row_metadata(),"note":"dead-namespace-absent"}
  for provable in (False,True):
   with self.subTest(provable=provable), tempfile.TemporaryDirectory() as td:
    jobs=Path(td)/"jobs.log"
    jobs.write_text(namespace_row(metadata["attempt_id"],"done",note="dead-namespace-absent")+"\n",
                    encoding="utf-8")
    proof=D.QuiescenceProof(
     provable,"cancellation-quiescence-proven" if provable else "cancellation-quiescence-unproven",
     metadata["attempt_id"],"namespace-extinct",464,"empty","empty",True,
     D._cancellation_quiescence_binding_digest(metadata))
    with patch_split(D,"attempt_process_quiescence",
                           return_value=D.ProcessQuiescence("quiescent",D.NAMESPACE_EXTINCT_REASON)), \
         patch_split(D,"prove_attempt_quiescence",return_value=proof):
     result=D.resolve_attempt_cleanup(jobs,metadata["attempt_id"],apply=True)
    self.assertTrue(result["settled"],result)
    saved=D.parse_registry_metadata(jobs.read_text().strip().split("\t",5)[5])
    self.assertEqual("cleanup_receipt_digest" in saved,provable)
    self.assertEqual(result["reason"],
                     "attempt-cleanup-proven" if provable else D.NAMESPACE_EXTINCT_REASON)


class ExistingAttemptLaunchStateTest(unittest.TestCase):
 def test_open_row_state_comes_from_the_shared_verdict(self):
  with tempfile.TemporaryDirectory() as td:
   jobs=Path(td)/"jobs.log"
   jobs.write_text(namespace_row("att-existing")+"\n",encoding="utf-8")
   for verdict,expected in (
    (D.ProcessQuiescence("live","attempt-descendant-live",7),("existing-active","attempt-descendant-live")),
    (D.ProcessQuiescence("quiescent",D.NAMESPACE_EXTINCT_REASON),("existing-dead","namespace-extinct")),
    (D.ProcessQuiescence("unverifiable","process-namespace-unverifiable"),
     ("existing-unverified","process-namespace-unverifiable")),
   ):
    with self.subTest(state=verdict.state), \
         patch_split(D,"attempt_process_quiescence",return_value=verdict):
     self.assertEqual(D.existing_attempt_launch_state(jobs,"att-existing"),expected)
     self.assertEqual(D.attempt_launch_state(jobs,"att-existing",claimed=False,action="start"),
                      expected[0])
   with patch_split(D,"attempt_process_quiescence",side_effect=OSError("boom")):
    self.assertEqual(D.existing_attempt_launch_state(jobs,"att-existing"),
                     ("existing-unverified","process-observation-failed"))
   self.assertEqual(D.attempt_launch_state(jobs,"att-existing",claimed=True,action="start"),"claimed")
   self.assertEqual(D.attempt_launch_state(jobs,"att-existing",claimed=False,action="dry-run"),
                    "preview-only")

 def test_closed_missing_and_unreadable_rows(self):
  with tempfile.TemporaryDirectory() as td:
   jobs=Path(td)/"jobs.log"
   jobs.write_text(namespace_row("att-closed","done")+"\n",encoding="utf-8")
   with patch_split(D,"attempt_process_quiescence") as probe:
    self.assertEqual(D.existing_attempt_launch_state(jobs,"att-closed"),
                     ("existing-completed","attempt-closed"))
    self.assertEqual(D.existing_attempt_launch_state(jobs,"att-missing"),
                     ("existing-unknown","attempt-row-missing"))
    probe.assert_not_called()
   self.assertEqual(D.existing_attempt_launch_state(Path(td)/"absent.log","att-closed"),
                    ("existing-unknown","registry-unreadable"))


class ForegroundInterruptedOutcomeTest(unittest.TestCase):
 def test_interrupted_round_trips_through_storage(self):
  self.assertIn("interrupted",D.FOREGROUND_FAILURES)
  values=D._foreground_outcome_values(exit_code=-15,failure="interrupted",group_empty=True)
  self.assertEqual(values["foreground_process_failure"],"interrupted")
  pipe=",".join(f"{key}={value}" for key,value in
                {**values,"foreground_outcome_source":D.FOREGROUND_OUTCOME_SOURCE}.items())
  self.assertEqual(D._foreground_outcome_values_from_pipe(pipe)["foreground_process_failure"],
                   "interrupted")

 def test_no_progress_round_trips_as_a_fixed_failure(self):
  self.assertIn("no-progress",D.FOREGROUND_FAILURES)
  values=D._foreground_outcome_values(exit_code=-15,failure="no-progress",group_empty=True)
  pipe=",".join(f"{key}={value}" for key,value in
                {**values,"foreground_outcome_source":D.FOREGROUND_OUTCOME_SOURCE}.items())
  self.assertEqual(D._foreground_outcome_values_from_pipe(pipe)["foreground_process_failure"],
                   "no-progress")

 def test_unknown_words_and_the_none_exit_relation_still_fail(self):
  for failure,exit_code in (("interrupted-1",-15),("interrupt",-15),("interrupted",0)):
   with self.subTest(failure=failure,exit_code=exit_code), \
        self.assertRaises(D.DispatchContractError):
    D._foreground_outcome_values(exit_code=exit_code,failure=failure,group_empty=True)


class TagScanPermissionScopeTest(unittest.TestCase):
 def check_scan(self, start, expected, *, uid=None, stable=None, positive=False, authority=True, origin='100', extra=None):
  with tempfile.TemporaryDirectory() as home:
   entry=Path(home)/'123';entry.mkdir()
   def raw(value):
    tail=['S','1','123']+['0']*16+[value]
    return '123 (fixture) '+' '.join(tail)
   (entry/'stat').write_text(raw(start));(entry/'environ').write_bytes(b'AGENT_DISPATCH_ATTEMPT_ID=att-scope\0')
   original_bytes=Path.read_bytes;original_stat=Path.stat;original_text=Path.read_text
   def read_bytes(path):
    if path==entry/'environ' and not positive:raise PermissionError(13,'denied')
    return original_bytes(path)
   def stat(path,*args,**kw):
    if path==entry:
     if uid=='unknown':raise PermissionError(13,'denied')
     return types.SimpleNamespace(st_uid=os.getuid() if uid is None else uid)
    return original_stat(path,*args,**kw)
   reads=[0]
   def read_text(path,*args,**kw):
    if path==entry/'stat':
     reads[0]+=1
     return raw(start if reads[0]%2==1 or stable is None else stable)
    return original_text(path,*args,**kw)
   metadata={'attempt_id':'att-scope','pid_start':origin,**(extra or {})}
   with mock.patch.object(Path,'iterdir',return_value=iter([entry])), \
        mock.patch.object(Path,'read_bytes',read_bytes),mock.patch.object(Path,'stat',stat), \
        mock.patch.object(Path,'read_text',read_text), \
        patch_split(D,'_parent_leader_pids',return_value=set()), \
        patch_split(D,'attempt_scan_namespace_authority',return_value=authority):
    self.assertEqual(D.attempt_tagged_descendants(metadata).state,expected)
   reads[0]=0
   with mock.patch.object(Path,'iterdir',return_value=iter([entry])), \
        mock.patch.object(Path,'read_bytes',read_bytes),mock.patch.object(Path,'stat',stat), \
        mock.patch.object(Path,'read_text',read_text), \
        patch_split(D,'_parent_leader_pids',return_value=set()), \
        patch_split(D,'attempt_scan_namespace_authority',return_value=authority):
    scan=D.scan_process_table()
    self.assertEqual(D._tagged_descendants_from_scan(scan,metadata,'att-scope').state,expected)

 def test_denied_same_uid_older_is_outside_child_but_equal_new_unknown_are_not(self):
  self.check_scan('99','empty')
  for start in ('100','101','bad'):
   with self.subTest(start=start):self.check_scan(start,'unverifiable')
  self.check_scan('99','unverifiable',stable='101')
  self.check_scan('99','unverifiable',uid='unknown')
  self.check_scan('99','unverifiable',authority=False)

 def test_different_uid_skip_and_positive_exact_tag_live_priority(self):
  self.check_scan('101','empty',uid=os.getuid()+1)
  self.check_scan('99','populated',positive=True)

 def test_atomic_register_only_excludes_denial_but_claim_or_identity_does_not(self):
  metadata=dict(launch_claimed='0',registered_worker='1',
                execution_surface='registered-headless')
  self.check_scan('101','empty',origin='',extra=metadata)
  self.check_scan('101','populated',origin='',extra=metadata,positive=True)
  for changes in ({'launch_claimed':'1'},{'launch_started':'1'},
                  {'pid':'123'},{'pid_host_start':'100'},{'registered_worker':'0'}):
   with self.subTest(changes=changes):
    self.check_scan('101','unverifiable',origin='',extra={**metadata,**changes})

class ReviewSelfDispositionObserverTest(unittest.TestCase):
 def test_marker_bound_observer_proves_current_successor_and_snapshots_origin(self):
  path=Path(__file__).with_name("capability_route.test.py")
  spec=importlib.util.spec_from_file_location("disposition_observer_fixture",path)
  fixture=importlib.util.module_from_spec(spec);spec.loader.exec_module(fixture)
  f=fixture.HistoricalReviewSelfDispositionTest();f.setUp();self.addCleanup(f.doCleanups)
  f.historical_fixture(legacy=True);marker=f.replay()
  meta=fixture.R._find_attempt_row_metadata(f.jobs,f.review_attempt_id)
  proof=D._marker_bound_prepare_marker_proof(meta,f.review_attempt_id)
  self.assertIsNotNone(proof)
  self.assertEqual(proof.marker,marker)
  self.assertIn(str(f.directory/f"{f.node['id']}.1.json"),dict(proof.immutable_file_digests))
  self.assertIn(str(f.log),dict(proof.immutable_file_digests))
  self.assertEqual(meta["review_independence"],"degraded")
  self.assertEqual(proof.marker["review_independence"],"independent")
  origin=f.directory/f"{f.node['id']}.1.json"
  origin.write_bytes(origin.read_bytes()+b" ")
  self.assertIsNone(D._marker_bound_prepare_marker_proof(meta,f.review_attempt_id))


class GitOptionalLocksEnvironmentTest(unittest.TestCase):
 def test_worker_override_is_fixed_and_does_not_mutate_parent_environment(self):
  for inherited in (None, "0", "1"):
   with self.subTest(inherited=inherited):
    values={} if inherited is None else {"GIT_OPTIONAL_LOCKS": inherited}
    with mock.patch.dict(os.environ, values, clear=True):
     before=dict(os.environ)
     self.assertEqual(D.git_optional_locks_env(), {"GIT_OPTIONAL_LOCKS":"0"})
     self.assertEqual(dict(os.environ), before)

class AttemptExecutionObservationTest(unittest.TestCase):
 def _observe(self, command, *, start="11", actual_start="11", comm="python3"):
  metadata={"attempt_id":"att-observe","harness":"codex",
            "pid_observer_ns":D.process_namespace_identity(),
            "pid_ns":D.process_namespace_identity()}
  member=D.ProcessGroupObservation("populated",((101,start,"S"),))
  def read_bytes(path):
   if str(path)=="/proc/101/cmdline": return command
   raise FileNotFoundError(path)
  def read_text(path,encoding=None):
   if str(path)=="/proc/101/comm": return comm+"\n"
   raise FileNotFoundError(path)
  with patch_split(D,"attempt_tagged_descendants",return_value=member), \
       patch_split(D,"process_start_ticks",return_value=actual_start), \
       mock.patch.object(D.Path,"read_bytes",read_bytes), \
       mock.patch.object(D.Path,"read_text",read_text):
   return D.attempt_execution_observation(metadata)

 def test_exact_runtime_command_is_active_and_registered_carrier_is_absent(self):
  active=self._observe(b"/usr/bin/codex"+bytes([0])+b"exec"+bytes([0]),comm="codex")
  self.assertEqual(active.state,"active")
  self.assertEqual(active.reason,"runtime-command-live")
  carrier=self._observe(b"/usr/bin/python3"+bytes([0])+b"/tmp/peer-steward.py"+bytes([0]),comm="python3")
  self.assertEqual((carrier.state,carrier.reason),("absent","carrier-only"))
  self.assertEqual(carrier.identities,((101,"11","peer-steward.py"),))

 def test_unclassified_role_pid_reuse_and_incomplete_scan_remain_unknown(self):
  role=self._observe(b"/usr/bin/sleep"+bytes([0]),comm="sleep")
  self.assertEqual((role.state,role.reason),("unknown","attempt-process-role-unclassified"))
  reused=self._observe(b"/usr/bin/codex"+bytes([0]),actual_start="12",comm="codex")
  self.assertEqual((reused.state,reused.reason),("unknown","attempt-process-identity-changed"))
  with patch_split(D,"attempt_tagged_descendants",
       return_value=D.ProcessGroupObservation("unverifiable",reason="observer-namespace-mismatch")):
   self.assertEqual(D.attempt_execution_observation({"attempt_id":"att-observe",
       "harness":"codex"}).state,"unknown")

 def test_empty_complete_tag_census_is_absent(self):
  with patch_split(D,"attempt_tagged_descendants",
       return_value=D.ProcessGroupObservation("empty")):
   result=D.attempt_execution_observation({"attempt_id":"att-observe","harness":"codex"})
  self.assertEqual((result.state,result.reason),("absent","attempt-tag-census-empty"))




class ResourceStageMarkerSuccessorTest(unittest.TestCase):
    """d1 marker currency: an inherited row admits only its current successor owner."""

    def setUp(self):
        import dispatch_resource_wait as ORD
        import resource_resume as RESUME
        import workflow_state as WS

        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.jobs = self.base / "dispatch" / "jobs.log"
        self.jobs.parent.mkdir()
        self.jobs.write_text("")
        self.route_id = "rt-marker-successor"
        self.route_hash = "sha256:marker-successor"
        self.source_id = "rt-marker-source"
        self.source_hash = "sha256:marker-source"
        self.route = {"route_id": self.route_id, "route_hash": self.route_hash,
                      "artifact_root": str(self.base / ".agent_reports"),
                      "cwd": str(self.base),
                      "nodes": [{"id": "full-run", "kind": "resource-runner",
                                 "outputs": ["run.json"],
                                 "continuation": {"kind": "supervised"}}]}
        self.registry = self.base / "runs.json"
        self.owner_wait = {"parent_attempt_id": "att-old", "session_id": "sid-old",
                           "route_id": self.source_id, "route_hash": self.source_hash,
                           "jobs": str(self.jobs)}
        self.row = {"run_id": "run-1", "route": str(self.base / "source-route.json"),
                    "route_id": self.source_id, "node": "full-run",
                    "jobs": str(self.jobs), "resource_policy": "supervised-owner",
                    "owner_wait": dict(self.owner_wait)}
        self.registry.write_text(json.dumps({"schema_version": 1, "runs": {"run-1": self.row}}))
        self.armed = {"route_id": self.source_id, "route_hash": self.source_hash,
                      "route_file": str(self.base / "source-route.json"),
                      "node": "full-run", "predecessor_kind": "resource",
                      "predecessor_id": "run-1", "resource_registry": str(self.registry),
                      "artifact_base": str(self.base / "cycle"),
                      "declared_outputs": ["run.json"], "jobs": str(self.jobs),
                      "successor_external": True, "successors": ["run-verify"],
                      "resource_binding": ORD.resource_legacy_body_digest(self.row)}
        self.ledger = WS.WorkflowLedger(self.route_id, self.route_hash, jobs=self.jobs)
        (self.ledger.root / "armed").mkdir(parents=True)
        (self.ledger.root / "armed" / "full-run.json").write_text(json.dumps(self.armed))
        self.identity = "resource-identity-fixture"
        self.output = self.base / "cycle" / "run.json"
        self.marker_path = self.base / "completion" / "full-run.json"
        self.marker_path.parent.mkdir(parents=True)
        self.marker_doc = {"sequence": 1, "resource_execution_identity": self.identity,
                           "evidence": {"path": str(self.output)}}
        self.marker_path.write_text(json.dumps(self.marker_doc))
        self.evidence = {
            "resource_execution_identity": self.identity, "identity": self.identity,
            "resource_sha256": RESUME.row_digest(self.row),
            "owner_attempt_id": "att-old", "owner_session_id": "sid-old",
            "owner_successor_start": True,
        }
        self.ledger._append({"at": WS.now_iso(), "route_id": self.route_id,
                             "route_hash": self.route_hash, "node": "full-run",
                             "state": "STAGE_SUCCEEDED", "evidence": self.evidence})

    def holder(self, inherited):
        origin = {"route_file": self.row["route"], "route_id": self.source_id,
                  "route_hash": self.source_hash}
        if inherited:
            return {"route_file": str(self.base / "successor-route.json"),
                    "route_id": self.route_id, "route_hash": self.route_hash,
                    "inherited": True, "origin": origin, "chain": []}
        return {"route_file": self.row["route"], "route_id": self.route_id,
                "route_hash": self.route_hash, "inherited": False,
                "origin": origin, "chain": []}

    def binding(self, route_id=None, route_hash=None):
        return types.SimpleNamespace(route_id=route_id or self.route_id,
                                     route_hash=route_hash or self.route_hash,
                                     route_file=str(self.base / "successor-route.json"))

    def current(self, evidence, holder, binding):
        import dispatch_resource_wait as ORD
        import owner_route_binding as OWNER
        self.ledger._append({"at": self.ledger.journal()[-1]["at"], "route_id": self.route_id,
                             "route_hash": self.route_hash, "node": "full-run",
                             "state": "STAGE_SUCCEEDED", "evidence": evidence})
        node = self.route["nodes"][0]
        with mock.patch.object(ORD, "resource_holder", return_value=holder), \
                mock.patch.object(OWNER, "resolve_owner_route_lifecycle",
                                  return_value=(binding, "owner-route-launch-binding")):
            return D._resource_stage_marker_current(
                self.route, node, self.marker_doc, self.marker_path, str(self.jobs))

    def test_resource_stage_marker_current_accepts_successor_owner_admission(self):
        evidence = {**self.evidence, "owner_attempt_id": "att-successor",
                    "owner_session_id": "sid-successor"}
        self.assertIsNone(self.current(evidence, self.holder(True), self.binding()))
        unrelated = self.current(
            {**evidence, "owner_attempt_id": "att-outsider"},
            self.holder(True), self.binding(self.source_id, self.source_hash))
        self.assertEqual(unrelated.state, "resource-stage-not-current")

    def test_resource_stage_marker_current_keeps_non_inherited_exactness(self):
        row = {**self.row, "parent_attempt_id": "att-owner",
               "owner_wait": {"parent_attempt_id": "att-owner", "session_id": "sid-owner",
                              "route_id": self.route_id, "route_hash": self.route_hash,
                              "jobs": str(self.jobs)}}
        self.registry.write_text(json.dumps({"schema_version": 1, "runs": {"run-1": row}}))
        evidence = {**self.evidence, "owner_attempt_id": "att-owner",
                    "owner_session_id": "sid-owner",
                    "resource_sha256": __import__("resource_resume").row_digest(row)}
        self.assertIsNone(self.current(evidence, self.holder(False), self.binding()))
        self.assertEqual(self.current(
            {**evidence, "owner_attempt_id": "att-other"},
            self.holder(False), self.binding()).state, "resource-stage-not-current")

    def test_hand_marker_beside_a_stage_still_running_after_a_failed_run_is_not_its_result(self):
        # The owner's last run failed, the stage stayed RUNNING, and a hand `complete`
        # wrote a marker without a resource identity (Cairn v216 host-run).
        self.ledger._append({"at": self.ledger.journal()[-1]["at"], "route_id": self.route_id,
                             "route_hash": self.route_hash, "node": "full-run",
                             "state": "RUNNING", "evidence": {"next_resource": "run-2"}})
        hand = {"sequence": 1, "evidence": {"path": str(self.output)}}
        self.marker_path.write_text(json.dumps(hand))
        currency = D._resource_stage_marker_current(
            self.route, self.route["nodes"][0], hand, self.marker_path, str(self.jobs))
        self.assertEqual((currency.state, currency.reason),
                         ("resource-stage-not-current", "resource-stage-unsettled"))
        self.assertTrue(D.resource_stage_unsettled(currency))
        self.assertFalse(D.completion_superseded(currency))

    def test_hand_marker_on_an_unreadable_ledger_is_not_current(self):
        # Cairn v216 on a stalled NAS: a hand marker (no resource identity) and an EIO reading the
        # run registry. The marker is not reused as the stage's result; the read is retried.
        import errno
        hand = {"sequence": 1, "evidence": {"path": str(self.output)}}
        self.marker_path.write_text(json.dumps(hand))
        registry, read_text = self.registry, Path.read_text

        def stalled(path, *args, **kwargs):
            if Path(path) == registry:
                raise OSError(errno.EIO, "Input/output error", str(path))
            return read_text(path, *args, **kwargs)

        with mock.patch.object(Path, "read_text", stalled):
            currency = D._resource_stage_marker_current(
                self.route, self.route["nodes"][0], hand, self.marker_path, str(self.jobs))
        self.assertIsNotNone(currency)
        self.assertEqual((currency.state, currency.reason),
                         ("resource-stage-not-current", "resource-stage-unobservable"))
        self.assertTrue(D.resource_stage_unobservable(currency))
        self.assertFalse(D.resource_stage_unsettled(currency))
        self.assertIn("can be read again", D.resource_stage_next_action(currency, "full-run"))

    def test_settled_stage_with_a_mismatched_proof_or_unreadable_records_is_unknown_not_unsettled(self):
        node = self.route["nodes"][0]
        # Settled, but the admitting owner is not this route's current one.
        mismatched = self.current({**self.evidence, "owner_attempt_id": "att-outsider"},
                                  self.holder(True), self.binding(self.source_id, self.source_hash))
        self.assertEqual((mismatched.state, mismatched.reason),
                         ("resource-stage-not-current", "completion-marker-missing"))
        self.assertFalse(D.resource_stage_unsettled(mismatched))
        def read():
            return D._resource_stage_marker_current(
                self.route, node, self.marker_doc, self.marker_path, str(self.jobs))
        # The run registry exists but cannot be read right now: unobservable, not unsettled.
        registry = self.registry.read_bytes()
        self.registry.unlink()
        self.registry.mkdir()
        unreadable = read()
        self.assertEqual(unreadable.reason, "resource-stage-unobservable")
        self.assertTrue(D.resource_stage_unobservable(unreadable))
        self.assertFalse(D.resource_stage_unsettled(unreadable))
        # The run registry is missing: unknown.
        self.registry.rmdir()
        missing = read()
        self.assertEqual(missing.reason, "completion-marker-missing")
        self.assertFalse(D.resource_stage_unsettled(missing) or D.resource_stage_unobservable(missing))
        self.registry.write_bytes(registry)
        # The ledger records no state for this stage: no observation, not unsettled.
        self.ledger.journal_path.write_text(json.dumps(
            {"at": "2026-11-03T00:00:00Z", "route_id": self.route_id, "route_hash": self.route_hash,
             "node": "other-node", "state": "RUNNING"}) + "\n", encoding="utf-8")
        absent = read()
        self.assertEqual(absent.reason, "completion-marker-missing")
        self.assertFalse(D.resource_stage_unsettled(absent))
        # The journal is malformed: damage, not unsettled.
        self.ledger.journal_path.write_text("not json\n", encoding="utf-8")
        corrupt = read()
        self.assertEqual(corrupt.reason, "completion-marker-missing")
        self.assertFalse(D.resource_stage_unsettled(corrupt) or D.resource_stage_unobservable(corrupt))


class RegistryLineageWriterTest(unittest.TestCase):
    def setUp(self):
        import dispatch_registry_cache
        self.cache = dispatch_registry_cache
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.jobs = Path(self.tmp.name) / "jobs.log"

    def test_atomic_replace_records_the_line_aligned_prefix_and_child_key(self):
        self.jobs.write_text("a\tx\nb\ty\n", encoding="utf-8")
        parent = self.cache.registry_key(self.jobs.stat())
        D._atomic_registry_replace(self.jobs, ["a\tx", "b\tz"])
        child = self.cache.registry_key(self.jobs.stat())
        resolved = self.cache.resolve_lineage(self.jobs, parent, child)
        self.assertIsNotNone(resolved)
        prefix, anchor = resolved
        self.assertEqual(prefix, len("a\tx\n"))
        self.assertEqual(anchor, hashlib.sha256(b"a\tx\n").hexdigest())

    def test_atomic_replace_matching_prefix_uses_the_full_parent_tail(self):
        self.jobs.write_text("a\nb\n", encoding="utf-8")
        parent = self.cache.registry_key(self.jobs.stat())
        D._atomic_registry_replace(self.jobs, ["a", "b", "c"])
        child = self.cache.registry_key(self.jobs.stat())
        self.assertEqual(self.cache.resolve_lineage(self.jobs, parent, child)[0], 4)

    def test_parent_changing_during_the_replace_records_nothing(self):
        self.jobs.write_text("a\nb\n", encoding="utf-8")
        real = self.cache.common_prefix_line_aligned

        def racing(old, new):
            result = real(old, new)
            with self.jobs.open("a", encoding="utf-8") as handle:
                handle.write("changed\n")
            return result

        with mock.patch.object(self.cache, "common_prefix_line_aligned", side_effect=racing):
            D._atomic_registry_replace(self.jobs, ["a", "b"])
        self.assertFalse(self.cache.lineage_path(self.jobs).exists())

    def test_append_helper_records_the_previous_end_and_keeps_the_bytes(self):
        self.jobs.write_text("a\tx\nb\ty\n", encoding="utf-8")
        parent = self.cache.registry_key(self.jobs.stat())
        D._append_registry_rows(self.jobs, ["c\tz", "d\tw"])
        self.assertEqual(self.jobs.read_text(encoding="utf-8"), "a\tx\nb\ty\nc\tz\nd\tw\n")
        child = self.cache.registry_key(self.jobs.stat())
        prefix, anchor = self.cache.resolve_lineage(self.jobs, parent, child)
        self.assertEqual(prefix, len("a\tx\nb\ty\n"))
        self.assertEqual(anchor, hashlib.sha256(b"a\tx\nb\ty\n").hexdigest())

    def test_an_append_without_a_trailing_newline_records_nothing(self):
        self.jobs.write_text("a\tx\nb\ty", encoding="utf-8")
        D._append_registry_rows(self.jobs, ["c\tz"])
        self.assertFalse(self.cache.lineage_path(self.jobs).exists())

    def test_atomic_replace_finishes_a_short_os_write_before_the_rename(self):
        self.jobs.write_text("a\n", encoding="utf-8")
        rows = [f"row-{index}\t" + "x" * 50 for index in range(200)]
        real_write = os.write
        calls = []

        def short_write(fd, data):
            calls.append(len(data))
            return real_write(fd, bytes(data[:97]))

        with mock.patch.object(D.os, "write", side_effect=short_write):
            D._atomic_registry_replace(self.jobs, rows)
        self.assertGreater(len(calls), 1)
        self.assertEqual(self.jobs.read_text(encoding="utf-8"), "\n".join(rows) + "\n")

    def test_append_after_a_concurrent_replace_records_no_borrowed_fact(self):
        self.jobs.write_text("a\tx\nb\ty\n", encoding="utf-8")
        real_pread = os.pread
        replaced = []

        def pread_then_replace(fd, length, offset):
            data = real_pread(fd, length, offset)
            if length > 1 and not replaced:
                replacement = self.jobs.with_name("jobs.log.other")
                replacement.write_text("z\tq\nb\ty\n", encoding="utf-8")
                os.replace(replacement, self.jobs)
                replaced.append(True)
            return data

        with mock.patch.object(D.os, "pread", side_effect=pread_then_replace):
            D._append_registry_rows(self.jobs, ["c\tz"])
        self.assertEqual(replaced, [True])
        self.assertEqual(self.jobs.read_text(encoding="utf-8"), "z\tq\nb\ty\nc\tz\n")
        self.assertFalse(self.cache.lineage_path(self.jobs).exists())

    def test_sidecar_failure_never_changes_the_replacement(self):
        self.jobs.write_text("a\n", encoding="utf-8")
        with mock.patch.object(self.cache, "record_lineage", side_effect=OSError("read-only")):
            D._atomic_registry_replace(self.jobs, ["b"])
        self.assertEqual(self.jobs.read_text(encoding="utf-8"), "b\n")


if __name__ == "__main__": unittest.main()
