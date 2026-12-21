#!/usr/bin/env python3
"""Hermetic registration and D-42 regression for the OpenCode V2 plugin API."""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
import os
import importlib.util
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock
from contextlib import ExitStack

ROOT = Path(__file__).resolve().parents[1]
# A test run inside a registered worker must not lend the fixture its markers.
WORKER_MARKERS = ("AGENT_SESSION_ROLE", "AGENT_DISPATCH_CHILD", "AGENT_DISPATCH_DEPTH",
                  "OPENCODE_DISPATCH_SLUG", "FLEET_TITLE_REFRESH", "AGENT_DISPATCH_REGISTERED_WORKER")
BASE_ENV = {key: value for key, value in os.environ.items() if key not in WORKER_MARKERS}
sys.path.insert(0, str(ROOT / "tools"))
import fixture_processes


def fixture_tempdir(stack):
    raw = stack.enter_context(tempfile.TemporaryDirectory())
    stack.callback(fixture_processes.reap, raw)
    return raw


class OpenCodeV2PluginTest(unittest.TestCase):
    def test_v2_compaction_ended_uses_the_existing_postcompact_callback(self):
        node = shutil.which("node")
        if not node:
            self.skipTest("node is required")
        with tempfile.TemporaryDirectory() as temporary:
            script = r'''
import assert from "node:assert/strict"
import childProcess from "node:child_process"
import { syncBuiltinESMExports } from "node:module"
import { pathToFileURL } from "node:url"
const calls = []
childProcess.spawnSync = (_command, args, options) => {
  calls.push({ args, body: options?.input || "" })
  return { status: 0, stdout: args.includes("pending") ? "[]" : "{}", stderr: "" }
}
childProcess.spawn = () => ({ on() {}, unref() {}, stdin: { on() {}, end() {} } })
syncBuiltinESMExports()
const plugin = (await import(pathToFileURL(process.env.PLUGIN_PATH))).default
let drained
const done = new Promise(resolve => { drained = resolve })
const ctx = {
  location: { directory: process.cwd() },
  session: { hook: async () => {}, get: async ({ sessionID }) => ({
    id: sessionID, title: "Main", parentID: null, directory: process.cwd(),
  }) },
  tool: { hook: async () => {} }, shell: { hook: async () => {} },
  permission: { hook: async () => {} },
  event: { subscribe: async function* ({ signal }) {
    yield { type: "session.compaction.ended", data: { sessionID: "ses_compact" } }
    drained()
    await new Promise(resolve => signal.addEventListener("abort", resolve, { once: true }))
  } },
}
const cleanup = await plugin.setup(ctx)
try {
  await done
  const compact = calls.filter(call => call.args.includes("compact-after"))
  assert.equal(compact.length, 1, JSON.stringify(calls))
  assert.equal(JSON.parse(compact[0].body).sessionID, "ses_compact")
  assert.ok(!calls.some(call => call.args.includes("continue")))
} finally { await cleanup() }
'''
            env = dict(BASE_ENV, HOME=temporary, XDG_STATE_HOME=str(Path(temporary) / "state"),
                       XDG_CONFIG_HOME=str(Path(temporary) / "config"), AGENT_HOME=str(ROOT),
                       OPENCODE_VERSION="2.0.32",
                       PLUGIN_PATH=str(ROOT / "adapters/opencode/plugins/hearting-guards.js"))
            result = subprocess.run([node, "--input-type=module", "-e", script], cwd=temporary,
                                    env=env, text=True, capture_output=True, timeout=15)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_synchronous_completion_transport_preserves_existing_output_capacity(self):
        node = shutil.which("node")
        self.assertIsNotNone(node)
        with tempfile.TemporaryDirectory() as temporary:
            folder = Path(temporary)
            helper = folder / "reply.py"
            helper.write_text("import json\nprint(json.dumps({'text': 'x'*1100000, 'records': []}))\n")
            script = r'''
import fs from 'node:fs'
import {spawnSync} from 'node:child_process'
import assert from 'node:assert/strict'
const source = fs.readFileSync(process.env.PLUGIN_PATH, 'utf8')
const a = source.indexOf('function carrierCommand(')
const b = source.indexOf('function createCompletionCarrier(ctx)', a)
assert(a >= 0 && b > a)
const invoke = new Function('resolveRuntimeTarget', 'sweepRel', 'root', 'spawnSync', 'CARRIER_KIND',
  source.slice(a,b) + '\nreturn carrierCommand("settle", "B", {}, () => {}, true)')
const result = invoke(() => ({root: process.cwd(), helper: process.env.REPLY_HELPER}),
  'utilities/dispatch_session_sweep.py', process.cwd(), spawnSync, 'opencode-turn')
assert.equal(result?.text?.length, 1100000)
console.log(JSON.stringify({bytes: result.text.length}))
'''
            result = subprocess.run([node, "--input-type=module", "-e", script], cwd=folder,
                env=dict(BASE_ENV, PLUGIN_PATH=str(ROOT / "adapters/opencode/plugins/hearting-guards.js"),
                         REPLY_HELPER=str(helper)), capture_output=True, text=True, timeout=30)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def completion_case(self, **case):
        """Exact carrier/helpers/events; real private notice, lineage, sweep and store.

        Only pane admission, native SDK and the interval clock are deterministic.
        Every case gets separate state, including the Python helper processes.
        """
        sys.path.insert(0, str(ROOT / "utilities"))
        import dispatch_pending_delivery as pending
        import dispatch_session_sweep as sweep
        import peer_obligations
        import session_notice
        import session_tidy as tidy
        for module in (pending, sweep, peer_obligations, session_notice, tidy):
            self.assertTrue(Path(module.__file__).resolve().is_relative_to(ROOT))
        node = shutil.which("node")
        self.assertIsNotNone(node, "node is required for behavioral carrier checks")
        with ExitStack() as stack:
            root = Path(fixture_tempdir(stack))
            env = dict(BASE_ENV, AGENT_HOME=str(ROOT), HERDR_PANE_ID="w1:pCarrier",
                       OPENCODE_SESSION_ID="B", AGENT_DISPATCH_CALLER_HARNESS="opencode",
                       HARNESS_STATE_ROOT=str(root / "harness"), AGENT_PEER_LEDGER_ROOT=str(root / "peer"),
                       AGENT_DISPATCH_JOBS=str(root / "jobs.log"),
                       HERDR_SOCKET_PATH=str(root / "native.sock"),
                       CODEX_HOME=str(root / "codex"), CLAUDE_CONFIG_DIR=str(root / "claude"))
            for name in ("HOME", "XDG_STATE_HOME", "XDG_DATA_HOME", "XDG_CONFIG_HOME",
                         "XDG_CACHE_HOME", "MEM_STORE", "TMPDIR"):
                target = root / name.lower()
                target.mkdir()
                env[name] = str(target)
            (root / "jobs.log").touch()
            stack.enter_context(mock.patch.dict(os.environ, env, clear=True))
            stack.enter_context(mock.patch("pane_ownership.verified_pane",
                                          side_effect=lambda pane, *a, **kw: pane))
            stack.enter_context(mock.patch.object(peer_obligations, "ensure_normal_runner", return_value=False))
            seat = tidy.resolve_seat("opencode", str(ROOT), os.environ, "B")
            for row in (dict(event="start", harness="opencode", sid="A", ts=1),
                        dict(event="succession", source="tidy-clear", harness="opencode",
                             sid="B", **{"from": "A"}, ts=2),
                        dict(event="start", harness="opencode", sid="B", ts=3)):
                tidy._append_ledger_entry(seat, row)
            storage = case.get("storage", "A")
            notices = [session_notice.notify("opencode", storage, key=f"carrier-{index}",
                subject="carrier fixture", text=f"private notice {index}", jobs=env["AGENT_DISPATCH_JOBS"])
                for index in range(case.get("count", 1))]
            identities = [pending.received_ack_identity(row, storage, row["delivery_id"]) for row in notices]
            if case.get("historical"):
                row = pending.claim(root, storage, notices[0]["delivery_id"], claim_owner="old-carrier",
                                    lease_seconds=30, require_generation_proof=False)
                row = pending.mark_sent_ambiguous(root, storage, row["delivery_id"], claim_owner="old-carrier")
                case["history"] = sweep.delivery_context([(root, [{**row, sweep.STORAGE_KEY: storage}])])
                pending.reclaim(root, storage, row["delivery_id"], now_ns=row["claim_deadline_ns"] + 1)
            bridge = root / "bridge.py"
            bridge.write_text(r'''
import os, sys
from pathlib import Path
from unittest import mock
root = Path(os.environ['AGENT_HOME']).resolve()
sys.path[:0] = [str(root/'utilities'), str(root/'tools')]
import dispatch_session_sweep as sweep
import dispatch_pending_delivery as pending
assert Path(sweep.__file__).resolve() == root/'utilities/dispatch_session_sweep.py'
sweep._state_roots = lambda: [Path(os.environ['AGENT_DISPATCH_JOBS']).parent]
if sys.argv[1] == 'move-lineage':
    import json
    import dispatch_seat_handover as handover
    import session_tidy as tidy
    folder = tidy.state_root() / 'sessions'
    folder.mkdir(parents=True, exist_ok=True)
    (folder / 'reviewer-late-successor.jsonl').write_text(json.dumps({
        'event': 'succession', 'source': 'tidy-clear', 'harness': 'opencode',
        'sid': 'C', 'from': 'B', 'ts': 4}) + '\n')
    handed = json.load(sys.stdin)['records']
    targets = [handover.record_recipient(pending.read(Path(r['root']), r['storage_key'], r['delivery_id']),
        r['storage_key'], harness='opencode') for r in handed]
    assert targets and set(targets) == {'C'}, targets
    print(json.dumps({'actual_current_recipients': targets}))
elif sys.argv[1] == 'replace-claim':
    import json
    handed = json.load(sys.stdin)['records'][0]
    base, sid, did = Path(handed['root']), handed['storage_key'], handed['delivery_id']
    row = pending.read(base, sid, did)
    pending.reclaim(base, sid, did, now_ns=row['claim_deadline_ns']+1)
    pending.claim(base, sid, did, claim_owner='replacement-carrier', lease_seconds=30,
                  require_generation_proof=False)
    print('{}')
else:
    with mock.patch('pane_ownership.verified_pane', side_effect=lambda pane,*a,**kw:pane):
        sys.exit(sweep.main([sys.argv[1], '--recipient-kind', 'opencode-turn', '--session', sys.argv[2]]))
''')
            script = root / "carrier.mjs"
            script.write_text(r'''
import assert from 'node:assert/strict'
import fs from 'node:fs'
import path from 'node:path'
import {createHash} from 'node:crypto'
import {spawnSync} from 'node:child_process'
const cfg = JSON.parse(process.env.CARRIER_CASE)
const source = fs.readFileSync(process.env.PLUGIN_PATH, 'utf8')
const extract = (start, end) => {
  const a = source.indexOf(start), b = source.indexOf(end, a)
  assert(a >= 0 && b > a, `missing actual source: ${start}`)
  return source.slice(a, b)
}
let tick, carrier, api, handed, writes = 0, histories = 0, roots = 0, statuses = 0
let changed = false
const actions = [], logs = []
const bridge = (action, data) => {
  actions.push(action)
  const result = spawnSync('python3', [process.env.CARRIER_BRIDGE, action, 'B'], {
    input: data ? JSON.stringify(data) : '', encoding: 'utf8',
  })
  assert.equal(result.status, 0, result.stderr)
  return JSON.parse(result.stdout)
}
const boundary = name => {
  if (name !== cfg.boundary || changed) return
  changed = true
  if (cfg.change === 'origin') api.invalidate()
  else if (cfg.change === 'client') ctx.client = {...ctx.client, session: {...session}}
  else if (cfg.change === 'dispose') carrier.dispose(true)
  else if (cfg.change === 'claim') bridge('replace-claim', handed)
  else if (cfg.change === 'lineage') logs.push(bridge('move-lineage', handed))
  else if (cfg.change === 'peer-working') api.peerStatus('working')
  else carrier.status('B', cfg.change || 'blocked')
}
const nativeResponse = data => ({data, response: {ok: true, status: 200}})
const session = {
  get: async () => {
    roots++
    boundary(`root:${roots}`)
    let info = {id: 'B', projectID: 'fixture', directory: process.cwd(), slug: 'fixture',
      title: 'fixture', version: '1', time: {created: 1, updated: 1}}
    if (cfg.native === 'wrong-root') info.id = 'C'
    if (cfg.native === 'child') info.parentID = 'A'
    if (cfg.native === 'malformed-root') delete info.time
    return nativeResponse(info)
  },
  status: async () => {
    statuses++
    boundary(`status:${statuses}`)
    if (cfg.native === 'unavailable') throw Error('fixture native unavailable')
    if (cfg.native === 'invalid-response') return {data: {}, response: {ok: false, status: 503}}
    const kind = cfg.native?.startsWith('final-')
      ? (statuses > 1 ? cfg.native.slice(6) : 'idle') : cfg.native
    const values = {empty: {}, missing: {other: {type: 'idle'}}, invalid: [],
      unknown: {B: {type: 'unknown'}}, malformed: {B: {type: 'retry'}},
      'invalid-other': {other: {type: 'unknown'}}, busy: {B: {type: 'busy'}},
      retry: {B: {type: 'retry', attempt: 1, message: 'retry', next: 10}}}
    return nativeResponse(values[kind] ?? {B: {type: 'idle'}})
  },
  messages: async () => {
    histories++
    boundary(`history:${histories}`)
    if (cfg.receipt === 'unknown' || (cfg.receipt === 'final-unknown' && histories >= 2))
      return {error: {name: 'unavailable'}}
    let text = cfg.history || ''
    if (handed && ['before', 'partial'].includes(cfg.receipt) && histories >= 2) text = handed.text
    if (handed && cfg.receipt === 'after' && writes) text = handed.text
    if (text && cfg.receipt === 'partial') text = text.slice(0, text.lastIndexOf('HEARTING_RECEIPT_V1'))
    return nativeResponse(text ? [{info: {sessionID: cfg.wrongReceiver ? 'C' : 'B', role: 'user'},
      parts: [{type: 'text', text}]}] : [])
  },
  promptAsync: async request => {
    writes++
    assert.equal(request.path.id, 'B')
    assert(request.body.parts[0].text.includes('HEARTING_RECEIPT_V1'))
    if (cfg.acceptance === 'ambiguous') throw Error('fixture lost response')
    return {response: {ok: true, status: 204}}
  },
}
if (cfg.native === 'missing-api') delete session.status
const ctx = {directory: process.cwd(), client: {session, app: {log: async row => logs.push(row.body.extra)}}}
const command = (action, sid, data, observe, synchronous = false) => {
  const result = bridge(action, data)
  if (action === 'deliver') handed = result
  // Queue the event after the helper response, before the caller resumes.
  if (cfg.afterAwait && action === cfg.boundary) queueMicrotask(() => boundary(action))
  else boundary(action)
  return synchronous ? result : Promise.resolve(result)
}
const setup = new Function('ctx', 'carrierCommand', 'path', 'readdirSync', 'readFileSync',
  'realpathSync', 'createHash', 'setInterval', 'baseDir', 'isWorkerSession', 'pendingPeerDelivery',
  `let paneNativeOrigin = {sid: 'B', directory: ctx.directory, state: 'pending'};
   const paneContexts = new WeakMap([[ctx, {active: true, ownsOrigin: true}]]);
   let paneOwningContext = ctx;
   const pendingPeerStatus = new Map();
   const sessionInfoById = new Map(), v2SessionInfo = new Map();
   ${extract('function pendingPeerRoot(ctx, sid)', 'function nativeMessageTime')}
   ${extract('function sdkResponseData(result)', 'function runCompactHook')}
   ${extract('async function compactMessages(ctx, sid)', '// A declared sub-session')}
   ${extract('const CARRIER_ENV =', '// One bounded sweep step')}
   ${extract('function createCompletionCarrier(ctx)', '// Session card / tidy notice')}
   const completionCarrier = createCompletionCarrier(ctx);
   const observeCompactRuntimeStatus = () => {};
   const noteInteractionRequest = () => {};
   const event = event => {
     ${extract('    if (event && ["question.asked", "permission.asked"]', '    if (event && event.type === "session.idle")')}
   };
   return {carrier: completionCarrier, event, invalidate: () => {paneNativeOrigin.state = 'invalidated'},
     peerStatus: type => pendingPeerStatus.set('B', type)};`)
// The event's external telemetry is silent under its existing worker check;
// delivery itself runs as a normal carrier in the same exact function.
let eventMode = false
api = setup(ctx, command, path, fs.readdirSync, fs.readFileSync, fs.realpathSync, createHash,
  fn => {tick = fn; return {unref(){}}}, x => x.directory, () => eventMode, async () => {})
carrier = api.carrier
carrier.env('B')
carrier.status('B', cfg.local || 'idle')
const drain = async () => {for (let i=0; i<100; i++) await new Promise(resolve => setImmediate(resolve))}
try {
  if (cfg.event) {
    eventMode = true; api.event({type: cfg.event+'.asked', properties: {sessionID: 'B'}}); eventMode = false
    tick(); await drain(); assert.equal(writes, 0)
    eventMode = true; api.event({type: cfg.event+'.replied', properties: {sessionID: 'B'}}); eventMode = false
    tick(); await drain(); assert.equal(writes, 0)
    api.peerStatus('idle'); carrier.status('B','idle')
  }
  tick(); await drain()
  assert.equal(writes, cfg.writes, JSON.stringify({cfg, writes, actions, logs}))
  if (cfg.boundary) assert(changed, `boundary not reached: ${cfg.boundary}`)
  console.log(JSON.stringify({writes, actions, logs, changed, roots, statuses, histories}))
} finally {carrier.dispose(true)}
''')
            result = subprocess.run([node, str(script)], cwd=ROOT, env=dict(env,
                CARRIER_CASE=json.dumps(case), CARRIER_BRIDGE=str(bridge),
                PLUGIN_PATH=str(ROOT / "adapters/opencode/plugins/hearting-guards.js")),
                capture_output=True, text=True, timeout=30)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            observed = json.loads(result.stdout)
            final = [pending.read(root, storage, row["delivery_id"]) for row in notices]
            self.assertEqual([pending.received_ack_identity(row, storage, row["delivery_id"])
                              for row in final], identities)
            # A prompt the native API accepted without an observed receipt stays
            # claimed (sent, not unsent): the next idle pass settles it from history
            # and only the expired claim lease makes it deliverable again.
            held = case.get("writes", 0) >= 1 and case.get("acceptance") != "ambiguous"
            expected_state = case.get("state", "claimed" if held else "pending")
            self.assertTrue(all(row["state"] == expected_state for row in final), final)
            if held and expected_state == "claimed":
                self.assertNotIn("release", observed["actions"])
            self.assertTrue(all(pending.read(root, "B" if storage == "A" else "A", row["delivery_id"])
                                is None for row in notices))
            return observed, final

    def test_completion_carrier_rechecks_lineage_after_native_and_helper_awaits(self):
        for storage in ("A", "B"):
            for boundary in ("root:2", "status:2", "history:2", "settle"):
                for count in (1, 2):
                    with self.subTest(storage=storage, boundary=boundary, count=count):
                        self.completion_case(storage=storage, boundary=boundary,
                                             change="lineage", writes=0, count=count,
                                             afterAwait=boundary == "settle")

    def test_completion_carrier_withholds_own_and_inherited_non_idle_turns(self):
        for storage in ("A", "B"):
            for status in ("blocked", "working", "busy", "retry", "idle"):
                with self.subTest(storage=storage, status=status):
                    self.completion_case(storage=storage, local=status, writes=int(status == "idle"))

    def test_completion_carrier_uses_existing_exact_native_root_and_idle_contract(self):
        for native in ("empty", "missing", "busy", "retry", "invalid", "unknown", "malformed",
                       "invalid-other", "unavailable", "invalid-response", "wrong-root", "child",
                       "malformed-root", "missing-api", "final-busy", "final-unknown", "final-invalid"):
            with self.subTest(native=native):
                self.completion_case(native=native, writes=int(native in {"empty", "missing"}))

    def test_completion_carrier_transient_native_read_does_not_hide_the_session(self):
        # The V2 root read registering a session as foreign must require
        # definite evidence (a parentID, or a directory that realpaths
        # elsewhere): one incomplete read (no time fields yet) rejects only
        # that pass, and the next pass delivers. A definite child stays
        # registered, as before.
        node = shutil.which("node")
        if not node:
            self.skipTest("node is required")
        with tempfile.TemporaryDirectory() as temporary:
            script = r'''
import assert from 'node:assert/strict'
import fs from 'node:fs'
import {realpathSync} from 'node:fs'
const source = fs.readFileSync(process.env.PLUGIN_PATH, 'utf8')
const extract = (start, end) => {
  const a = source.indexOf(start), b = source.indexOf(end, a)
  assert(a >= 0 && b > a, `missing actual source: ${start}`)
  return source.slice(a, b)
}
const row = {ref: 'r1', text: 'hello', state: 'pending', created: 1700000000}
const trace = [], pendingPeerBusy = new Set(), pendingPeerStatus = new Map()
let writes = 0, malformed = true, childInfo = false
const session = {
  get: async () => {
    const info = {id: 'B', projectID: 'fixture', location: {directory: process.cwd()},
      time: {created: 1, updated: 1}}
    if (malformed) delete info.time
    if (childInfo) info.parentID = 'A'
    return {data: info, response: {ok: true, status: 200}}
  },
  wait: async () => {},
  messages: async () => ({data: [], response: {ok: true, status: 200}}),
  promptAsync: async () => { writes++; return {response: {ok: true, status: 204}} },
}
const ctx = {directory: process.cwd(), nativeHost: 'v2', client: {session}}
const build = new Function('ctx', 'pendingPeerTrace', 'pendingPeerCommandAsync', 'pendingPeerCommand',
  'pendingPeerTransition', 'pendingPeerTransitionAsync', 'pendingPeerProcessIdentity',
  'pendingPeerRoot', 'peerSendText', 'promptText', 'realpathSync', 'paneNativeOrigin',
  `const pendingPeerBusy = new Set(), pendingPeerStatus = new Map();
   ${extract('const v2ForeignSessions', 'function knownChildSession')}
   ${extract('function pendingPeerRoot(ctx, sid)', 'function nativeMessageTime')}
   ${extract('function nativeMessageTime', 'async function pendingPeerDelivery(')}
   ${extract('async function pendingPeerDeliveryV2', '// What the prompt hook may know')}
   return {deliver: pendingPeerDeliveryV2, foreign: sid => v2ForeignSession(ctx, sid)};`)
const api = build(ctx,
  (c, sid, stage, reason) => trace.push([stage, reason]),
  async () => [row],
  (sid, args) => args[0] === '--reserve'
    ? {...row, rpc_claim: {token: 'tok'}}
    : {...row, state: 'unverified', rpc_claim: {token: 'tok'}},
  () => true, async () => true,
  () => ({pid: process.pid, start: '1'}),
  () => true, r => r.text, () => '', realpathSync, {sid: 'B', directory: process.cwd(), state: 'pending'})
assert.equal(await api.deliver(ctx, 'B'), 'not-root-session')
assert.equal(api.foreign('B'), false, 'a transient incomplete read registered the session foreign')
malformed = false
assert.equal(await api.deliver(ctx, 'B'), 'processed', JSON.stringify(trace))
assert.equal(writes, 1)
childInfo = true
assert.equal(await api.deliver(ctx, 'B'), 'not-root-session')
assert.equal(api.foreign('B'), true, 'a definite child answer is still kept foreign')
console.log(JSON.stringify({writes, trace}))
'''
            env = dict(BASE_ENV, PLUGIN_PATH=str(ROOT / "adapters/opencode/plugins/hearting-guards.js"))
            result = subprocess.run([node, "--input-type=module", "-e", script], cwd=temporary,
                                    env=env, text=True, capture_output=True, timeout=60)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertEqual(json.loads(result.stdout)["writes"], 1)

    def test_completion_carrier_rechecks_every_prewrite_await_and_releases_own_claim(self):
        for boundary in ("roots", "recipients", "root:1", "status:1", "history:1", "deliver",
                         "root:2", "status:2", "history:2", "settle"):
            for change in ("blocked", "working", "origin", "client"):
                with self.subTest(boundary=boundary, change=change):
                    self.completion_case(boundary=boundary, change=change, writes=0)
        for change in ("blocked", "peer-working", "dispose", "client"):
            with self.subTest(afterAwait=change):
                self.completion_case(boundary="settle", afterAwait=True, change=change, writes=0)

    def test_completion_carrier_question_and_permission_resume_only_after_idle(self):
        for event in ("question", "permission"):
            with self.subTest(event=event):
                self.completion_case(event=event, writes=1)

    def test_completion_carrier_preserves_claim_change_and_exact_receipts(self):
        observed, rows = self.completion_case(boundary="status:2", change="claim", writes=0, state="claimed")
        self.assertEqual(rows[0]["claim_owner"], "replacement-carrier")
        self.assertNotIn("release", observed["actions"])
        for case in (dict(receipt="before", boundary="root:2", change="blocked", writes=0, state="acked"),
                     dict(receipt="after", writes=1, state="acked"),
                     dict(receipt="after", wrongReceiver=True, writes=1),
                     dict(historical=True, writes=0, state="acked"),
                     dict(acceptance="ambiguous", writes=1),
                     dict(receipt="unknown", writes=0),
                     dict(receipt="final-unknown", writes=0),
                     dict(count=2, receipt="partial", writes=1),
                     dict(count=2, receipt="before", writes=0, state="acked")):
            with self.subTest(case=case):
                self.completion_case(**case)

    def test_completion_carrier_queries_shared_lineage_and_bounds_negative_cache(self):
        source = (ROOT / "adapters/opencode/plugins/hearting-guards.js").read_text(encoding="utf-8")
        self.assertIn('command("recipients", sid, { create: createMode })', source)
        self.assertIn('const recipientCache = new Map()', source)
        self.assertIn("cached.generation !== current.generation", source)
        self.assertIn("CARRIER_RECIPIENT_CACHE_MS", source)
        self.assertIn("CARRIER_NEGATIVE_CACHE_MS", source)
        self.assertIn("cached.negativeUntil = now + CARRIER_NEGATIVE_CACHE_MS", source)
        self.assertIn("for (const digest of cached.digests)", source)

    def test_completion_resend_limit_defers_to_the_next_natural_turn(self):
        # A prompt accepted again and again whose exact text never appears in the
        # native history (the review's history-read fault) opens at most
        # CARRIER_UNOBSERVED_SEND_LIMIT turns. The record is not dropped: it stays
        # owed, opens no idle turn, and the next user prompt or completed tool of a
        # running turn carries and acks it once.
        node = shutil.which("node")
        self.assertIsNotNone(node, "node is required for behavioral carrier checks")
        with ExitStack() as stack:
            root = Path(fixture_tempdir(stack))
            script = root / "limit.mjs"
            script.write_text(r"""
import assert from 'node:assert/strict'
import fs from 'node:fs'
import path from 'node:path'
import {createHash} from 'node:crypto'
const source = fs.readFileSync(process.env.PLUGIN_PATH, 'utf8')
const extract = (start, end) => {
  const a = source.indexOf(start), b = source.indexOf(end, a)
  assert(a >= 0 && b > a, `missing actual source: ${start}`)
  return source.slice(a, b)
}
const limit = Number(/const CARRIER_UNOBSERVED_SEND_LIMIT = (\d+)/.exec(source)[1])
assert(limit >= 1)
let tick, writes = 0, owedState = 'claimed'
const actions = [], logs = []
const record = {root: '/fixture', storage_key: 'B', delivery_id: 'delivery-fixture',
  claim_owner: 'sweep-carrier', immutable_identity: {delivery_id: 'delivery-fixture'}}
const body = 'Hearting runtime delivery\nHEARTING_RECEIPT_V1 delivery-fixture ' + '0'.repeat(64)
const command = async (action, sid, data) => {
  actions.push(action)
  if (action === 'roots') return ['/fixture']
  if (action === 'recipients')
    return {generation: 'g', digests: [], delivery_ids: owedState === 'acked' ? [] : [record.delivery_id]}
  if (action === 'deliver') return owedState === 'acked' ? {text: '', records: []} : {text: body, records: [record]}
  if (action === 'settle') return {received_ids: [], settled_count: 0, unknown_ids: [],
    text: data.text, records: data.records}
  if (action === 'release') return {count: 1}
  if (action === 'ack') { owedState = 'acked'; return {count: 1} }
  throw Error('unexpected ' + action)
}
const nativeResponse = data => ({data, response: {ok: true, status: 200}})
const session = {
  get: async () => nativeResponse({id: 'B', projectID: 'fixture', directory: process.cwd(),
    slug: 'fixture', title: 'fixture', version: '1', time: {created: 1, updated: 1}}),
  status: async () => nativeResponse({B: {type: 'idle'}}),
  messages: async () => nativeResponse([]),
  promptAsync: async () => { writes++; return {response: {ok: true, status: 204}} },
}
const ctx = {directory: process.cwd(), client: {session, app: {log: async row => logs.push(row.body.extra)}}}
const sync = (action, sid, data) => {
  actions.push(action)
  return {received_ids: [], settled_count: 0, unknown_ids: [], text: data.text, records: data.records}
}
const carrierCommand = (action, sid, data, observe, synchronous = false) =>
  synchronous ? sync(action, sid, data) : command(action, sid, data)
const realTimeout = setTimeout
const setup = new Function('ctx', 'carrierCommand', 'path', 'readdirSync', 'readFileSync',
  'realpathSync', 'createHash', 'setInterval', 'setTimeout', 'baseDir', 'isWorkerSession', 'pendingPeerDelivery',
  `let paneNativeOrigin = {sid: 'B', directory: ctx.directory, state: 'pending'};
   const paneContexts = new WeakMap([[ctx, {active: true, ownsOrigin: true}]]);
   let paneOwningContext = ctx;
   const pendingPeerStatus = new Map();
   const sessionInfoById = new Map(), v2SessionInfo = new Map();
   ${extract('function pendingPeerRoot(ctx, sid)', 'function nativeMessageTime')}
   ${extract('function sdkResponseData(result)', 'function runCompactHook')}
   ${extract('async function compactMessages(ctx, sid)', '// A declared sub-session')}
   ${extract('const CARRIER_ENV =', '// One bounded sweep step')}
   ${extract('function createCompletionCarrier(ctx)', '// Session card / tidy notice')}
   return createCompletionCarrier(ctx);`)
// The post-send history look-again waits are collapsed; nothing else is timed.
const fastTimeout = (fn, ms) => realTimeout(fn, ms === 500 ? 0 : ms)
const carrier = setup(ctx, carrierCommand, path, fs.readdirSync, fs.readFileSync, fs.realpathSync,
  createHash, fn => {tick = fn; return {unref(){}}}, fastTimeout, x => x.directory, () => false, async () => {})
carrier.env('B')
carrier.status('B', 'idle')
const drain = async () => {for (let i = 0; i < 200; i++) await new Promise(resolve => realTimeout(resolve, 0))}
try {
  // Each tick stands for one expired claim lease: the record is claimable again.
  for (let pass = 0; pass < limit + 3; pass++) { tick(); await drain() }
  assert.equal(writes, limit, JSON.stringify({writes, actions, logs}))
  assert(logs.some(row => row.reason === 'sent-unobserved-held' && row.resend_limit_reached))
  // The idle callback after a natural turn looks past the inbox; it still opens no turn.
  await carrier.idle('B'); await drain()
  assert.equal(writes, limit)
  assert(logs.some(row => row.reason === 'resend-limit-deferred'))
  assert(!actions.includes('ack'))
  // The next natural turn carries the deferred record and acks it.
  const text = await carrier.inTurn('B')
  assert.equal(text, body)
  assert.equal(owedState, 'acked')
  assert.equal(await carrier.inTurn('B'), '')
  tick(); await drain()
  assert.equal(writes, limit)
  console.log(JSON.stringify({writes, limit}))
} finally { carrier.dispose(true) }
""")
            result = subprocess.run([node, str(script)], cwd=ROOT, env=dict(BASE_ENV,
                PLUGIN_PATH=str(ROOT / "adapters/opencode/plugins/hearting-guards.js")),
                capture_output=True, text=True, timeout=60)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_the_carrier_asks_for_a_missing_record_with_backoff_and_delivers_it_once_made(self):
        # The close's first call made no record (the result was not approved yet). The
        # carrier's timer asks the helper for it: a full ask backs off 5 s, 10 s ... to 300 s,
        # a probe each tick in between, the reason is logged once, and once the record exists
        # the ordinary claim sends it exactly one time.
        node = shutil.which("node")
        self.assertIsNotNone(node, "node is required for behavioral carrier checks")
        with ExitStack() as stack:
            root = Path(fixture_tempdir(stack))
            script = root / "creating.mjs"
            script.write_text(r"""
import assert from 'node:assert/strict'
import fs from 'node:fs'
import path from 'node:path'
import {createHash} from 'node:crypto'
const source = fs.readFileSync(process.env.PLUGIN_PATH, 'utf8')
const extract = (start, end) => {
  const a = source.indexOf(start), b = source.indexOf(end, a)
  assert(a >= 0 && b > a, `missing actual source: ${start}`)
  return source.slice(a, b)
}
let tick, writes = 0, made = false, acked = false, clock = 1_000_000
Date.now = () => clock
const asks = [], logs = []
const record = {root: '/fixture', storage_key: 'B', delivery_id: 'delivery-fixture',
  claim_owner: 'sweep-carrier', immutable_identity: {delivery_id: 'delivery-fixture'}}
const body = 'Hearting runtime delivery\nHEARTING_RECEIPT_V1 delivery-fixture ' + '0'.repeat(64)
const command = async (action, sid, data) => {
  if (action === 'roots') return ['/fixture']
  if (action === 'recipients') {
    asks.push({at: clock, mode: data && data.create})
    if (!made) return {generation: 'g0', digests: [], delivery_ids: [],
      creating: [{attempt_id: 'att-x', reason: 'admission-pending', wait: true, created: false}]}
    return {generation: 'g1', digests: [], delivery_ids: acked ? [] : [record.delivery_id]}
  }
  if (action === 'deliver') return acked ? {text: '', records: []} : {text: body, records: [record]}
  if (action === 'settle') {
    // The exact body is in the native history once it was written: the helper settles it received and ACKs.
    if (writes) { acked = true; return {received_ids: [record.delivery_id], settled_count: 1, unknown_ids: [], text: '', records: []} }
    return {received_ids: [], settled_count: 0, unknown_ids: [], text: data.text, records: data.records}
  }
  if (action === 'release') return {count: 1}
  if (action === 'ack') { acked = true; return {count: 1} }
  throw Error('unexpected ' + action)
}
const nativeResponse = data => ({data, response: {ok: true, status: 200}})
const session = {
  get: async () => nativeResponse({id: 'B', projectID: 'fixture', directory: process.cwd(),
    slug: 'fixture', title: 'fixture', version: '1', time: {created: 1, updated: 1}}),
  status: async () => nativeResponse({B: {type: 'idle'}}),
  messages: async () => nativeResponse(writes ? [{info: {id: 'm1', role: 'user', sessionID: 'B', time: {created: 2}},
    parts: [{type: 'text', text: body}]}] : []),
  promptAsync: async () => { writes++; return {response: {ok: true, status: 204}} },
}
const ctx = {directory: process.cwd(), client: {session, app: {log: async row => logs.push(row.body.extra)}}}
const sync = (action, sid, data) => ({received_ids: [], settled_count: 0, unknown_ids: [], text: data.text, records: data.records})
const carrierCommand = (action, sid, data, observe, synchronous = false) =>
  synchronous ? sync(action, sid, data) : command(action, sid, data)
const realTimeout = setTimeout
const setup = new Function('ctx', 'carrierCommand', 'path', 'readdirSync', 'readFileSync',
  'realpathSync', 'createHash', 'setInterval', 'setTimeout', 'baseDir', 'isWorkerSession', 'pendingPeerDelivery',
  `let paneNativeOrigin = {sid: 'B', directory: ctx.directory, state: 'pending'};
   const paneContexts = new WeakMap([[ctx, {active: true, ownsOrigin: true}]]);
   let paneOwningContext = ctx;
   const pendingPeerStatus = new Map();
   const sessionInfoById = new Map(), v2SessionInfo = new Map();
   ${extract('function pendingPeerRoot(ctx, sid)', 'function nativeMessageTime')}
   ${extract('function sdkResponseData(result)', 'function runCompactHook')}
   ${extract('async function compactMessages(ctx, sid)', '// A declared sub-session')}
   ${extract('const CARRIER_ENV =', '// One bounded sweep step')}
   ${extract('function createCompletionCarrier(ctx)', '// Session card / tidy notice')}
   return createCompletionCarrier(ctx);`)
const fastTimeout = (fn, ms) => realTimeout(fn, ms === 500 ? 0 : ms)
const carrier = setup(ctx, carrierCommand, path, fs.readdirSync, fs.readFileSync, fs.realpathSync,
  createHash, fn => {tick = fn; return {unref(){}}}, fastTimeout, x => x.directory, () => false, async () => {})
carrier.env('B')
carrier.status('B', 'idle')
const drain = async () => {for (let i = 0; i < 200; i++) await new Promise(resolve => realTimeout(resolve, 0))}
try {
  // Ticks every 5 s for 14 minutes while the result is not approved.
  for (let step = 0; step < 170; step++) { tick(); await drain(); clock += 5000 }
  const full = asks.filter(ask => ask.mode === 'full').map(ask => ask.at - 1_000_000)
  assert.deepEqual(full.slice(0, 7), [0, 5000, 15000, 35000, 75000, 155000, 315000], JSON.stringify(full))
  assert(full[7] - full[6] === 300000, JSON.stringify(full))
  assert(asks.some(ask => ask.mode === 'probe'))
  assert.equal(logs.filter(row => row.reason === 'admission-pending').length, 1)
  assert.equal(writes, 0)
  // Approved: the next full ask finds the record made, the ordinary claim sends it once.
  made = true
  for (let step = 0; step < 120 && !acked; step++) { tick(); await drain(); clock += 5000 }
  assert.equal(writes, 1, JSON.stringify({writes, acked, logs: logs.slice(-12)}))
  assert.equal(acked, true)
  for (let step = 0; step < 10; step++) { tick(); await drain(); clock += 5000 }
  assert.equal(writes, 1)
  // The service restarts: a new plugin instance has no memory of the backoff, asks in full at
  // once, finds the record settled and sends nothing more.
  carrier.dispose(true)
  const restarted = setup(ctx, carrierCommand, path, fs.readdirSync, fs.readFileSync, fs.realpathSync,
    createHash, fn => {tick = fn; return {unref(){}}}, fastTimeout, x => x.directory, () => false, async () => {})
  try {
    restarted.env('B')
    restarted.status('B', 'idle')
    const before = asks.length
    tick(); await drain()
    assert.equal(asks[before].mode, 'full')
    for (let step = 0; step < 5; step++) { clock += 5000; tick(); await drain() }
    assert.equal(writes, 1)
  } finally { restarted.dispose(true) }
  console.log(JSON.stringify({full: full.slice(0, 9), writes}))
} finally { carrier.dispose(true) }
""")
            result = subprocess.run([node, str(script)], cwd=ROOT, env=dict(BASE_ENV,
                PLUGIN_PATH=str(ROOT / "adapters/opencode/plugins/hearting-guards.js")),
                capture_output=True, text=True, timeout=120)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_the_rearm_pass_names_sessions_with_an_owed_completion_from_the_registry(self):
        source = (ROOT / "adapters/opencode/plugins/hearting-guards.js").read_text(encoding="utf-8")
        self.assertIn('command("owed-sessions", "", { generation: owedSessions.generation })', source)
        self.assertIn("...(await this.completionCandidates())", source)

    def test_a_quiet_supervisor_notice_opens_no_idle_turn_and_rides_the_next_natural_turn(self):
        # `dispatch_session_sweep deliver` marks a quiet notice to a supervising session
        # `waits` (session_notice.waits_for_next_delivery). The carrier keeps it deferred,
        # like a resend-limited record: no idle turn, carried by the next natural turn.
        node = shutil.which("node")
        self.assertIsNotNone(node, "node is required for behavioral carrier checks")
        with ExitStack() as stack:
            root = Path(fixture_tempdir(stack))
            script = root / "quiet.mjs"
            script.write_text(r"""
import assert from 'node:assert/strict'
import fs from 'node:fs'
import path from 'node:path'
import {createHash} from 'node:crypto'
const source = fs.readFileSync(process.env.PLUGIN_PATH, 'utf8')
const extract = (start, end) => {
  const a = source.indexOf(start), b = source.indexOf(end, a)
  assert(a >= 0 && b > a, `missing actual source: ${start}`)
  return source.slice(a, b)
}
const limit = Number(/const CARRIER_UNOBSERVED_SEND_LIMIT = (\d+)/.exec(source)[1])
assert(limit >= 1)
let tick, writes = 0, owedState = 'claimed'
const actions = [], logs = []
const record = {root: '/fixture', storage_key: 'B', delivery_id: 'delivery-fixture',
  claim_owner: 'sweep-carrier', immutable_identity: {delivery_id: 'delivery-fixture'}, waits: true}
const body = 'Hearting runtime delivery\nHEARTING_RECEIPT_V1 delivery-fixture ' + '0'.repeat(64)
const command = async (action, sid, data) => {
  actions.push(action)
  if (action === 'roots') return ['/fixture']
  if (action === 'recipients')
    return {generation: 'g', digests: [], delivery_ids: owedState === 'acked' ? [] : [record.delivery_id]}
  if (action === 'deliver') return owedState === 'acked' ? {text: '', records: []} : {text: body, records: [record]}
  if (action === 'settle') return {received_ids: [], settled_count: 0, unknown_ids: [],
    text: data.text, records: data.records}
  if (action === 'release') return {count: 1}
  if (action === 'ack') { owedState = 'acked'; return {count: 1} }
  throw Error('unexpected ' + action)
}
const nativeResponse = data => ({data, response: {ok: true, status: 200}})
const session = {
  get: async () => nativeResponse({id: 'B', projectID: 'fixture', directory: process.cwd(),
    slug: 'fixture', title: 'fixture', version: '1', time: {created: 1, updated: 1}}),
  status: async () => nativeResponse({B: {type: 'idle'}}),
  messages: async () => nativeResponse([]),
  promptAsync: async () => { writes++; return {response: {ok: true, status: 204}} },
}
const ctx = {directory: process.cwd(), client: {session, app: {log: async row => logs.push(row.body.extra)}}}
const sync = (action, sid, data) => {
  actions.push(action)
  return {received_ids: [], settled_count: 0, unknown_ids: [], text: data.text, records: data.records}
}
const carrierCommand = (action, sid, data, observe, synchronous = false) =>
  synchronous ? sync(action, sid, data) : command(action, sid, data)
const realTimeout = setTimeout
const setup = new Function('ctx', 'carrierCommand', 'path', 'readdirSync', 'readFileSync',
  'realpathSync', 'createHash', 'setInterval', 'setTimeout', 'baseDir', 'isWorkerSession', 'pendingPeerDelivery',
  `let paneNativeOrigin = {sid: 'B', directory: ctx.directory, state: 'pending'};
   const paneContexts = new WeakMap([[ctx, {active: true, ownsOrigin: true}]]);
   let paneOwningContext = ctx;
   const pendingPeerStatus = new Map();
   const sessionInfoById = new Map(), v2SessionInfo = new Map();
   ${extract('function pendingPeerRoot(ctx, sid)', 'function nativeMessageTime')}
   ${extract('function sdkResponseData(result)', 'function runCompactHook')}
   ${extract('async function compactMessages(ctx, sid)', '// A declared sub-session')}
   ${extract('const CARRIER_ENV =', '// One bounded sweep step')}
   ${extract('function createCompletionCarrier(ctx)', '// Session card / tidy notice')}
   return createCompletionCarrier(ctx);`)
// The post-send history look-again waits are collapsed; nothing else is timed.
const fastTimeout = (fn, ms) => realTimeout(fn, ms === 500 ? 0 : ms)
const carrier = setup(ctx, carrierCommand, path, fs.readdirSync, fs.readFileSync, fs.realpathSync,
  createHash, fn => {tick = fn; return {unref(){}}}, fastTimeout, x => x.directory, () => false, async () => {})
carrier.env('B')
carrier.status('B', 'idle')
const drain = async () => {for (let i = 0; i < 200; i++) await new Promise(resolve => realTimeout(resolve, 0))}
try {
  // Only a quiet notice to a supervising session is owed: idle ticks open no turn.
  for (let pass = 0; pass < 3; pass++) { tick(); await drain() }
  assert.equal(writes, 0, JSON.stringify({writes, actions, logs}))
  assert(logs.some(row => row.reason === 'quiet-waits-for-next-turn'))
  assert(actions.includes('release'))
  // After the first look it is deferred: later ticks do not claim it again.
  const claims = actions.filter(action => action === 'deliver').length
  tick(); await drain()
  assert.equal(actions.filter(action => action === 'deliver').length, claims)
  // The next natural turn carries it and acks it.
  const text = await carrier.inTurn('B')
  assert.equal(text, body)
  assert.equal(owedState, 'acked')
  assert.equal(writes, 0)
  console.log(JSON.stringify({writes, claims}))
} finally { carrier.dispose(true) }
""")
            result = subprocess.run([node, str(script)], cwd=ROOT, env=dict(BASE_ENV,
                PLUGIN_PATH=str(ROOT / "adapters/opencode/plugins/hearting-guards.js")),
                capture_output=True, text=True, timeout=60)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_natural_turn_takes_over_the_live_claim_right_after_the_resend_limit(self):
        # The review's gap (RV-PR1454): the limited second send still holds its
        # 120-second claim lease, and a fresh claim is refused while it lives. A
        # completed tool result or the user's next prompt arriving in that window
        # must carry the body on that very turn by taking the exact claim over
        # (settle revalidates owner, lease and recipient), then ack it once.
        node = shutil.which("node")
        self.assertIsNotNone(node, "node is required for behavioral carrier checks")
        with ExitStack() as stack:
            root = Path(fixture_tempdir(stack))
            script = root / "takeover.mjs"
            script.write_text(r"""
import assert from 'node:assert/strict'
import fs from 'node:fs'
import path from 'node:path'
import {createHash} from 'node:crypto'
const source = fs.readFileSync(process.env.PLUGIN_PATH, 'utf8')
const extract = (start, end) => {
  const a = source.indexOf(start), b = source.indexOf(end, a)
  assert(a >= 0 && b > a, `missing actual source: ${start}`)
  return source.slice(a, b)
}
const limit = Number(/const CARRIER_UNOBSERVED_SEND_LIMIT = (\d+)/.exec(source)[1])
const LEASE = 120
const body = 'Hearting runtime delivery\nHEARTING_RECEIPT_V1 delivery-fixture ' + '0'.repeat(64)
async function run(boundary, {expireFirst = false} = {}) {
  // A shared-sweep stand-in that keeps the real lease rule: a live claim is not
  // claimable again, and only its exact owner may settle, release or hand it on.
  let now = 0, owners = 0, writes = 0, tick
  const store = {state: 'pending', owner: null, deadline: 0, acked_by: null}
  const actions = [], logs = []
  const live = () => store.state === 'claimed' && now < store.deadline
  const view = () => ({root: '/fixture', storage_key: 'B', delivery_id: 'delivery-fixture',
    claim_owner: store.owner, immutable_identity: {delivery_id: 'delivery-fixture'}})
  const command = async (action, sid, data) => {
    actions.push(action)
    if (action === 'roots') return ['/fixture']
    if (action === 'recipients')
      return {generation: 'g', digests: [], delivery_ids: sid === 'B' && store.state !== 'acked' ? ['delivery-fixture'] : []}
    if (action === 'deliver') {
      if (sid !== 'B' || store.state === 'acked' || live()) return {text: '', records: []}
      store.state = 'claimed'; store.owner = 'owner-' + (++owners); store.deadline = now + LEASE
      return {text: body, records: [view()]}
    }
    if (action === 'settle') {
      const records = (data.records || []).filter(r => sid === 'B' && live() && r.claim_owner === store.owner)
      const unknown = (data.records || []).filter(r => !records.includes(r)).map(r => r.delivery_id)
      if (unknown.length) {
        for (const r of data.records || []) if (store.state === 'claimed' && r.claim_owner === store.owner) store.state = 'pending'
        return {received_ids: [], settled_count: 0, unknown_ids: unknown, text: '', records: []}
      }
      return {received_ids: [], settled_count: 0, unknown_ids: [], text: records.length ? body : '', records}
    }
    if (action === 'release') {
      for (const r of data.records || []) if (store.state === 'claimed' && r.claim_owner === store.owner) store.state = 'pending'
      return {count: 1}
    }
    if (action === 'ack') { store.state = 'acked'; store.acked_by = sid; return {count: data.records.length} }
    throw Error('unexpected ' + action)
  }
  const nativeResponse = data => ({data, response: {ok: true, status: 200}})
  const session = {
    get: async () => nativeResponse({id: 'B', projectID: 'fixture', directory: process.cwd(),
      slug: 'fixture', title: 'fixture', version: '1', time: {created: 1, updated: 1}}),
    status: async () => nativeResponse({B: {type: 'idle'}}),
    messages: async () => nativeResponse([]),
    promptAsync: async () => { writes++; return {response: {ok: true, status: 204}} },
  }
  const ctx = {directory: process.cwd(), client: {session, app: {log: async row => logs.push(row.body.extra)}}}
  const sync = (action, sid, data) => {
    actions.push(action)
    return {received_ids: [], settled_count: 0, unknown_ids: [], text: data.text, records: data.records}
  }
  const carrierCommand = (action, sid, data, observe, synchronous = false) =>
    synchronous ? sync(action, sid, data) : command(action, sid, data)
  const realTimeout = setTimeout
  const setup = new Function('ctx', 'carrierCommand', 'path', 'readdirSync', 'readFileSync',
    'realpathSync', 'createHash', 'setInterval', 'setTimeout', 'baseDir', 'isWorkerSession', 'pendingPeerDelivery',
    `let paneNativeOrigin = {sid: 'B', directory: ctx.directory, state: 'pending'};
     const paneContexts = new WeakMap([[ctx, {active: true, ownsOrigin: true}]]);
     let paneOwningContext = ctx;
     const pendingPeerStatus = new Map();
     const sessionInfoById = new Map(), v2SessionInfo = new Map();
     ${extract('function pendingPeerRoot(ctx, sid)', 'function nativeMessageTime')}
     ${extract('function sdkResponseData(result)', 'function runCompactHook')}
     ${extract('async function compactMessages(ctx, sid)', '// A declared sub-session')}
     ${extract('const CARRIER_ENV =', '// One bounded sweep step')}
     ${extract('function createCompletionCarrier(ctx)', '// Session card / tidy notice')}
     return createCompletionCarrier(ctx);`)
  const fastTimeout = (fn, ms) => realTimeout(fn, ms === 500 ? 0 : ms)
  const carrier = setup(ctx, carrierCommand, path, fs.readdirSync, fs.readFileSync, fs.realpathSync,
    createHash, fn => {tick = fn; return {unref(){}}}, fastTimeout, x => x.directory, () => false, async () => {})
  carrier.env('B')
  carrier.status('B', 'idle')
  const drain = async () => {for (let i = 0; i < 200; i++) await new Promise(resolve => realTimeout(resolve, 0))}
  try {
    // Real ordering: one send per expired lease, 5-second ticks in between refuse a re-claim.
    for (let pass = 0; pass < limit; pass++) {
      tick(); await drain()
      assert.equal(writes, pass + 1, JSON.stringify({pass, writes, actions, logs}))
      now += 5; tick(); await drain()
      assert.equal(writes, pass + 1)
      if (pass + 1 < limit) now += LEASE
    }
    assert(logs.some(row => row.reason === 'sent-unobserved-held' && row.resend_limit_reached))
    assert.equal(store.state, 'claimed')
    assert(live(), 'the limited claim is still live')
    if (expireFirst) {
      // Control: the claim lease ends first; idle ticks still open no turn of their own.
      now += LEASE + 5; tick(); await drain(); tick(); await drain()
      assert.equal(writes, limit)
    }
    // The foreign session never gets the body or an ACK.
    assert.equal(await carrier.inTurn('C'), '')
    assert.notEqual(store.state, 'acked')
    now += 1
    // The natural turn arrives while the limited claim lives (boundary: a completed
    // tool of the running turn, or the user's next prompt).
    if (boundary === 'tool') carrier.status('B', 'busy')
    const text = await carrier.inTurn('B')
    assert.equal(text, body, JSON.stringify({boundary, actions, logs, store}))
    assert.equal(store.state, 'acked')
    assert.equal(store.acked_by, 'B')
    assert.equal(await carrier.inTurn('B'), '')
    carrier.status('B', 'idle'); tick(); await drain()
    assert.equal(writes, limit)
    return {boundary, expireFirst, writes, owners}
  } finally { carrier.dispose(true) }
}
const out = []
for (const boundary of ['tool', 'user']) out.push(await run(boundary))
out.push(await run('user', {expireFirst: true}))
console.log(JSON.stringify(out))
""")
            result = subprocess.run([node, str(script)], cwd=ROOT, env=dict(BASE_ENV,
                PLUGIN_PATH=str(ROOT / "adapters/opencode/plugins/hearting-guards.js")),
                capture_output=True, text=True, timeout=60)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_post_tool_context_reads_a_flushed_line_after_the_timeout_kill(self):
        node = shutil.which("node")
        self.assertIsNotNone(node, "node is required for behavioral carrier checks")
        with ExitStack() as stack:
            root = Path(fixture_tempdir(stack))
            (root / "utilities").mkdir()
            # Flushes one complete line, then outlives the plugin's timeout.
            (root / "utilities" / "peer-message.py").write_text(
                "import json, sys, time\n"
                "import pathlib\n"
                "print(json.dumps({'context': 'FLUSHED-BEFORE-KILL'}), flush=True)\n"
                "pathlib.Path(__file__).parents[1].joinpath('flushed').touch()\n"
                "time.sleep(30)\n")
            script = root / "drain.mjs"
            script.write_text(r"""
import assert from 'node:assert/strict'
import fs from 'node:fs'
import path from 'node:path'
import {spawn} from 'node:child_process'
const source = fs.readFileSync(process.env.PLUGIN_PATH, 'utf8')
const a = source.indexOf('function peerToolContextAsync('), b = source.indexOf('function pendingPeerProcessIdentity', a)
assert(a >= 0 && b > a)
const peerToolContextAsync = new Function('spawn', 'path', 'root', 'process',
  source.slice(a, b) + '; return peerToolContextAsync')(spawn, path, process.env.FIXTURE_ROOT, process)
// Hold the event loop past the timeout while the child flushes its line: the
// timer phase then runs before the pipe is read, the race the drain closes.
const started = Date.now()
const pending = peerToolContextAsync('B', 300)
const flushed = path.join(process.env.FIXTURE_ROOT, 'flushed')
while (!fs.existsSync(flushed) && Date.now() - started < 20000) {}
const holdUntil = Date.now() + 300
while (Date.now() < holdUntil) {}
assert.deepEqual(await pending, {text: 'FLUSHED-BEFORE-KILL', system: ''})
assert(Date.now() - started < 25000)
""")
            result = subprocess.run([node, str(script)], cwd=ROOT, env=dict(BASE_ENV,
                FIXTURE_ROOT=str(root),
                PLUGIN_PATH=str(ROOT / "adapters/opencode/plugins/hearting-guards.js")),
                capture_output=True, text=True, timeout=60)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_pending_peer_delivery_releases_only_prewrite_reservations(self):
        node = shutil.which("node")
        if not node:
            self.skipTest("node is required for the native plugin harness")
        spec = importlib.util.spec_from_file_location("opencode_delivery_peer", ROOT / "utilities/peer-message.py")
        peer = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(peer)
        real_python = shutil.which("python3")
        plugin = ROOT / "adapters/opencode/plugins/hearting-guards.js"
        script = r'''
import assert from "node:assert/strict"
import fs from "node:fs"
import childProcess from "node:child_process"
import { pathToFileURL } from "node:url"
const ownStat = fs.readFileSync("/proc/self/stat", "utf8")
const ownSplit = ownStat.lastIndexOf(") ")
const ownStart = ownStat.slice(ownSplit + 2).trim().split(/\s+/)[19]
const selectionDir = `${process.env.XDG_STATE_HOME}/hearting/tui-identity`
fs.mkdirSync(selectionDir, { recursive: true })
fs.writeFileSync(`${selectionDir}/${process.pid}-${ownStart}.json`, JSON.stringify({
  schema: "hearting-tui-selection-v1", sessionID: process.env.TARGET_SID,
  pid: process.pid, start: ownStart,
}))
const { AgentHarnessGuards } = await import(pathToFileURL(process.env.PLUGIN_PATH))
const sid = process.env.TARGET_SID
const marker = process.env.RESERVE_MARKER
const otherDirectory = process.env.ALT_DIRECTORY
let writes = 0
const traces = []
let directoryReads = 0
let messageReads = 0
let nativeType = "idle"
const nativeResponse = (data) => ({ data, response: { ok: true, status: 200 } })
const ctx = { location: { directory: process.cwd() }, client: { app: { log: async (row) => traces.push(row.body.extra) }, session: {
  get: async () => nativeResponse({ id: sid, projectID: "fixture", directory: process.cwd(),
    slug: "fixture", title: "fixture", version: "1", time: { created: 1, updated: 1 } }),
  status: async () => nativeResponse({ [sid]: { type: nativeType } }),
  messages: async () => {
    messageReads++
    if (["dispatch-race", "quoted-dispatch-marker"].includes(process.env.CASE) && messageReads >= 2) {
      return nativeResponse([{ info: { sessionID: sid, role: "user" },
        parts: [{ type: "text", text: process.env.CASE === "quoted-dispatch-marker"
          ? `Quoted text: ${process.env.RECEIPT_MARKER}` : process.env.EXPECTED_TEXT }] }])
    }
    return nativeResponse([])
  },
  prompt: async (request) => {
    writes++
    if (process.env.CASE === "late-header") {
      assert.equal(request.body.parts[0].text, process.env.EXPECTED_TEXT,
        "the courier sent the sealed text instead of the fixed header text")
    }
    if (process.env.CASE === "ambiguous") throw Object.assign(new Error("lost"), {
      response: { ok: false, status: 500 },
    })
    return nativeResponse({ info: { id: "user_saved", sessionID: sid, role: "user" },
      parts: [{ type: "text", text: process.env.EXPECTED_TEXT }] })
  },
  promptAsync: async () => ({ response: { ok: true, status: 204 } }),
} } }
Object.defineProperty(ctx, "directory", { get() {
  directoryReads++
  if (fs.existsSync(marker)) { fs.unlinkSync(marker); return otherDirectory }
  return process.cwd()
} })
const hooks = await AgentHarnessGuards(ctx)
const readTransfer = () => {
  const result = childProcess.spawnSync("python3", [process.env.PEER_HELPER, "pending",
    "--to-harness", "opencode", "--to-session-id", sid], { encoding: "utf8" })
  assert.equal(result.status, 0, result.stderr)
  return JSON.parse(result.stdout).find((candidate) => candidate.ref === process.env.TRANSFER_REF)
}
try {
  const compactCase = ["compact-resume", "compact-busy", "compact-blocked"].includes(process.env.CASE)
  if (compactCase) {
    await hooks.event({ event: { type: "session.status", properties: {
      sessionID: sid, status: { type: "busy" },
    } } })
    nativeType = process.env.CASE === "compact-busy" ? "busy" : "idle"
    if (process.env.CASE === "compact-blocked") {
      await hooks.event({ event: { type: "permission.asked", properties: { sessionID: sid } } })
    }
    await hooks.event({ event: { type: "session.compacted", properties: { sessionID: sid } } })
    if (process.env.CASE === "compact-busy") {
      assert.equal(writes, 0, "compact callback overrode an actually busy native session")
      nativeType = "idle"
      await hooks.event({ event: { type: "session.idle", properties: { sessionID: sid } } })
    }
    const expectedWrites = process.env.CASE === "compact-blocked" ? 0 : 1
    assert.equal(writes, expectedWrites, "peer missed idle or entered a pending permission")
    await hooks.event({ event: { type: "session.compacted", properties: { sessionID: sid } } })
    assert.equal(writes, expectedWrites, "compact callback submitted the same peer twice")
  } else {
    await hooks.event({ event: { type: "session.idle", properties: { sessionID: sid } } })
  }
  if (compactCase) {
    assert.equal(writes, process.env.CASE === "compact-blocked" ? 0 : 1)
  } else if (process.env.CASE === "root-change") {
    assert.equal(writes, 0)
    const released = readTransfer()
    assert.equal(released.state, "pending")
    assert.equal(released.rpc_claim, null)
    await hooks.event({ event: { type: "session.idle", properties: { sessionID: sid } } })
    assert.equal(writes, 1, `the next callback did not deliver the released reservation: ${JSON.stringify({ traces, row: readTransfer(), directoryReads, reserves: fs.existsSync(process.env.RESERVE_LOG) ? fs.readFileSync(process.env.RESERVE_LOG, "utf8") : "" })}`)
  } else if (process.env.CASE === "begin-refused") {
    assert.equal(writes, 0)
  } else if (process.env.CASE === "dispatch-race") {
    assert.equal(writes, 0, "peer carrier sent after final exact native receipt recheck")
    const released = readTransfer()
    assert.equal(released.state, "pending")
    assert.equal(released.rpc_claim, null)
  } else if (process.env.CASE === "quoted-dispatch-marker") {
    assert.equal(writes, 1, "a quoted marker was treated as a native dispatch receipt")
  } else if (process.env.CASE === "late-header") {
    assert.equal(writes, 1, JSON.stringify(traces))
    const row = readTransfer()
    assert.equal(row.state, "queued", "the fixed header text did not settle as queued: " + JSON.stringify(row.delay_header))
    assert.ok(typeof row.delay_header === "string" && row.delay_header.startsWith("[지연 전달"))
  } else {
    assert.equal(writes, 1, JSON.stringify(traces))
    const stat = fs.readFileSync("/proc/self/stat", "utf8")
    const split = stat.lastIndexOf(") ")
    const start = stat.slice(split + 2).trim().split(/\s+/)[19]
    const row = readTransfer()
    assert.equal(row.state, "unverified")
    const released = childProcess.spawnSync("python3", [process.env.PEER_HELPER, "pending",
      "--to-harness", "opencode", "--to-session-id", sid, "--release-reservation", row.ref,
      "--claim-token", row.rpc_claim.token, "--claim-pid", String(process.pid), "--claim-start", start],
      { encoding: "utf8" })
    assert.equal(released.status, 1, "release must be a no-op after begin-write")
    await hooks.event({ event: { type: "session.idle", properties: { sessionID: sid } } })
    assert.equal(writes, 1, "an ambiguous write was submitted again")
  }
} finally { hooks.dispose?.({ silent: true }) }
'''
        for case in ("root-change", "begin-refused", "ambiguous", "dispatch-race",
                     "quoted-dispatch-marker", "compact-resume", "compact-busy", "compact-blocked",
                     "late-header"):
            with self.subTest(case=case), ExitStack() as stack:
                tmp = fixture_tempdir(stack)
                root = Path(tmp)
                peer_root = root / "peer"
                fake_bin = root / "bin"
                fake_bin.mkdir()
                native_node = fake_bin / "opencode"
                native_node.symlink_to(node)
                marker = root / "reserved"
                once = root / "root-change-used"
                sid = "ses_deliveryfixture"
                recipient = {"harness": "opencode", "session_id": sid}
                dispatch_root = root / "harness" / "dispatch"
                dispatch_root.mkdir(parents=True, exist_ok=True)
                (dispatch_root / "jobs.log").touch()
                with mock.patch.dict(os.environ, {
                        "HOME": str(root / "home"), "XDG_STATE_HOME": str(root / "state"),
                        "AGENT_PEER_LEDGER_ROOT": str(peer_root),
                        "HARNESS_STATE_ROOT": str(root / "harness"),
                        "AGENT_DISPATCH_JOBS": str(root / "harness" / "dispatch" / "jobs.log"),
                        "AGENT_RUNTIME_ROOT": str(root / "runtime")}):
                    receipt_marker = ""
                    if case in {"dispatch-race", "quoted-dispatch-marker"}:
                        import dispatch_pending_delivery as pending
                        import dispatch_recipient_receipt as recipient_receipt
                        jobs = dispatch_root / "jobs.log"
                        jobs.parent.mkdir(parents=True, exist_ok=True)
                        jobs.touch()
                        body = {"schema_version": 1, "kind": "supervision",
                                "owner_attempt_id": "att-owner", "reason": "waiting"}
                        record = pending.create(
                            dispatch_root, recipient_kind="opencode-turn", recipient_key=sid,
                            delivery_id="delivery-" + "d" * 32, session_generation="g1",
                            session_generation_supported="1", attempt_ids=["att-owner"],
                            parent_attempt_id="att-owner", route_id="route-fixture",
                            route_node="execute", receipt=body,
                            receipt_digest=pending._canonical_receipt_digest(body),
                            row_revisions={"att-owner": "revision-1"})
                        pending.claim(dispatch_root, sid, record["delivery_id"],
                                      claim_owner="sweep-carrier", lease_seconds=30,
                                      require_generation_proof=False)
                        pending.mark_sent_ambiguous(
                            dispatch_root, sid, record["delivery_id"],
                            claim_owner="sweep-carrier")
                        record = pending.read(dispatch_root, sid, record["delivery_id"])
                        receipt_marker = recipient_receipt.receipt_marker(record, sid)
                    transfer_text = ("Hearting delivery context\n" + receipt_marker
                                     if receipt_marker else "one original prompt")
                    duty_id = "registered-batch-fixture"
                    refs = ([duty_id, "att-owner", record["delivery_id"]]
                            if receipt_marker else [])
                    _text, ref = peer.prepare_peer_message(transfer_text, {
                        "harness": "codex", "session_id": "sender"}, recipient,
                        defer=True, refs=refs)
                    if receipt_marker:
                        peer.bind_dispatch_notice(ref, {
                            "duty_id": duty_id,
                            "jobs": str(dispatch_root / "jobs.log"),
                            "attempt_id": "att-owner", "carrier": "opencode-turn",
                            "recipient_sid": sid, "storage_recipient": sid,
                            "delivery_id": record["delivery_id"],
                            "claim_owner": "retained-rewake:" + duty_id,
                        })
                    if case == "late-header":
                        import time as _time
                        with peer.pending_lock(ref):
                            peer._save_pending(dict(peer._read_pending(ref), created=_time.time() - 9600))
                        with peer.pending_lock(ref):
                            peer._save_pending(peer._fix_delay_header(peer._read_pending(ref)))
                        _late = peer._read_pending(ref)
                        expected_text = _late["delay_header"] + _late["text"]
                    else:
                        expected_text = peer._read_pending(ref)["text"]
                    fake_peer = root / "fake-peer-command.py"
                    fake_peer.write_text(r'''import json, os, sys
from pathlib import Path
args = sys.argv[1:]
def value(option, default=None):
    try: return args[args.index(option) + 1]
    except (ValueError, IndexError): return default
ref = (value("--reserve") or value("--release-reservation") or value("--begin-write")
       or value("--queued") or value("--resuming") or os.environ["TRANSFER_REF"])
path = Path(os.environ["AGENT_PEER_LEDGER_ROOT"]) / "peer-messages" / "pending" / (ref + ".json")
row = json.loads(path.read_text())
def save(): path.write_text(json.dumps(row))
if "--reserve" in args:
    row["rpc_claim"] = {"token": "fixture-claim", "pid": int(value("--claim-pid")),
        "start": value("--claim-start"), "receipt": "opencode-prompt-inflight",
        "recipient": {"harness": "opencode", "session_id": value("--to-session-id"), "pane_id": None}}
    save(); print(json.dumps(row)); raise SystemExit(0)
if "--release-reservation" in args:
    if row.get("state") != "pending" or row.get("rpc_claim", {}).get("token") != value("--claim-token"):
        raise SystemExit(1)
    row.update(rpc_claim=None, receipt="opencode-prompt-reservation-released")
    save(); raise SystemExit(0)
if "--begin-write" in args:
    if os.environ.get("CASE") == "begin-refused": raise SystemExit(1)
    row.update(state="unverified", receipt="opencode-prompt-inflight")
    save(); print(json.dumps(row)); raise SystemExit(0)
if "--queued" in args:
    row.update(state="queued", rpc_claim=None, receipt="context-api-accepted",
               actual_message_id=value("--message-id"))
    save(); raise SystemExit(0)
if "--resuming" in args:
    row["resume_attempted"] = True
    save(); raise SystemExit(0)
if "--received" in args:
    row.update(state="received", receipt="exact-native-history")
    save(); raise SystemExit(0)
print(json.dumps([row]))
''', encoding="utf-8")
                    wrapper = fake_bin / "python3"
                    wrapper.write_text(
                        "#!/bin/sh\n"
                        f"REAL_PYTHON={real_python}\n"
                        + (f"case \" $* \" in *\" --reserve \"*) if [ ! -e {once} ]; then touch {once} {marker}; fi;; esac\n"
                           if case == "root-change" else "")
                        + (f"case \" $* \" in *\" --reserve \"*) echo reserve >> {root / 'reserves'};; esac\n"
                           if case == "root-change" else "")
                        + ("for arg in \"$@\"; do [ \"$arg\" = \"--begin-write\" ] && exit 1; done\n"
                           if case == "begin-refused" else "")
                        + "if [ \"$1\" = \"$PEER_HELPER\" ] && [ \"$2\" = \"pending\" ]; then shift; exec \"$REAL_PYTHON\" \"$FAKE_PEER_HELPER\" \"$@\"; fi\n"
                        + "exec \"$REAL_PYTHON\" \"$@\"\n", encoding="utf-8")
                    wrapper.chmod(0o755)
                    alt = root / "other-directory"
                    alt.mkdir()
                    env = {**BASE_ENV, "PATH": f"{fake_bin}:/usr/bin:/bin", "HOME": str(root / "home"),
                        "XDG_STATE_HOME": str(root / "state"), "XDG_CONFIG_HOME": str(root / "config"),
                        "XDG_DATA_HOME": str(root / "data"), "XDG_CACHE_HOME": str(root / "cache"),
                        "AGENT_HOME": str(ROOT), "AGENT_PEER_LEDGER_ROOT": str(peer_root),
                        "HARNESS_STATE_ROOT": str(root / "harness"),
                        "AGENT_DISPATCH_JOBS": str(root / "harness" / "dispatch" / "jobs.log"),
                        "AGENT_RUNTIME_ROOT": str(root / "runtime"),
                        "PLUGIN_PATH": str(plugin), "TARGET_SID": sid, "TRANSFER_REF": ref,
                        "EXPECTED_TEXT": expected_text, "RESERVE_MARKER": str(marker),
                        "ALT_DIRECTORY": str(alt), "PEER_HELPER": str(ROOT / "utilities/peer-message.py"),
                        "FAKE_PEER_HELPER": str(fake_peer),
                        "RESERVE_LOG": str(root / "reserves"),
                        "CASE": case, "RECEIPT_MARKER": receipt_marker,
                        "PYTHONDONTWRITEBYTECODE": "1", "OPENCODE_VERSION": "1.19.0"}
                    run = subprocess.run([str(native_node), "--input-type=module", "-e", script],
                        cwd=root, env=env, text=True, capture_output=True, timeout=20)
                    self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
                    row = peer._read_pending(ref)
                    if case == "root-change":
                        self.assertIn(row["state"], {"queued", "received"})
                    elif case == "begin-refused":
                        self.assertEqual(row["state"], "pending")
                        self.assertIsNone(row.get("rpc_claim"))
                    elif case == "dispatch-race":
                        self.assertEqual(row["state"], "pending")
                        self.assertIsNone(row.get("rpc_claim"))
                        self.assertEqual(pending.read(dispatch_root, sid,
                            "delivery-" + "d" * 32)["state"], "acked")
                    elif case == "quoted-dispatch-marker":
                        self.assertEqual(pending.read(dispatch_root, sid,
                            "delivery-" + "d" * 32)["state"], "sent-ambiguous")
                    elif case in ("compact-resume", "compact-busy"):
                        self.assertIn(row["state"], {"queued", "unverified", "received"})
                    elif case == "compact-blocked":
                        self.assertEqual(row["state"], "pending")
                    elif case == "late-header":
                        self.assertEqual(row["state"], "queued")
                        self.assertTrue(row["delay_header"].startswith("[지연 전달"))
                    else:
                        self.assertEqual(row["state"], "unverified")

    def test_v2_peer_delivery_holds_new_send_while_permission_pending(self):
        # Native OpenCode 2 returns an array directly from permission.list.
        # Exercise both orders of a held message and an already persisted receipt.
        node = shutil.which("node")
        if not node:
            self.skipTest("node is required for the native plugin harness")
        script = r'''
import assert from 'node:assert/strict'
import fs from 'node:fs'
import vm from 'node:vm'
const source = fs.readFileSync(process.env.PLUGIN_PATH, 'utf8')
const extract = (begin, end) => {
  const a = source.indexOf(begin), b = source.indexOf(end, a)
  assert.ok(a >= 0 && b > a)
  return source.slice(a, b)
}
const code = extract('function pendingPeerSdkData(', 'function pendingPeerSdkNoContent(') +
  extract('async function pendingPeerDeliveryV2(', '// What the prompt hook may know') +
  '\npendingPeerDeliveryV2'
const ok = data => ({data, response: {ok: true, status: 200}})
async function run(mode, held) {
  const events = [], queried = [], states = new Map()
  let aborted = false
  const row = {ref: 'new', state: 'pending', text: 'new'}
  const old = {ref: 'old', state: 'queued', text: 'old', actual_message_id: 'seen'}
  const history = [{info: {id: 'seen', sessionID: 'A', role: 'user'}, text: old.text}]
  const rows = mode === 'receipt-only' ? [old] : [row, old, {...row, ref: 'second', text: 'another message'}]
  const session = {
    get: async () => ok({id: 'A'}), wait: async () => {}, messages: async () => ok(history),
    promptAsync: async ({path, body}) => {
      events.push('prompt:' + path.id)
      history.push({info: {id: 'sent', sessionID: path.id, role: 'user'}, text: body.parts[0].text})
      return {response: {ok: true}}
    },
  }
  const registration = {}
  const ctx = {client: {session}, armedSessions: new Map([['A', registration]])}
  if (mode !== 'unsupported') ctx.permission = {async list({sessionID}, {signal}) {
    queried.push(sessionID)
    if (mode === 'error') throw Error('unavailable')
    if (mode === 'timeout') return new Promise(() => {
      signal.addEventListener('abort', () => { aborted = true }, {once: true})
    })
    if (mode === 'malformed') return {}
    if (mode === 'pending') return [{id: 'request', sessionID}]
    if (mode === 'busy') states.set('A', 'busy')
    if (mode === 'archive') registration.lastArchive = Symbol()
    if (mode === 'other') states.set('B', 'blocked')
    return []
  }}
  const send = vm.runInNewContext(code, {
    setTimeout, clearTimeout, AbortController, pendingPeerStatus: states, pendingPeerBusy: new Set(),
    pendingPeerTrace: () => {}, carrierOrigin: () => '/fixture', pendingPeerIsNativeRoot: () => true,
    pendingPeerRoot: () => true, pendingPeerCommandAsync: async () => rows,
    pendingPeerProcessIdentity: () => ({pid: 1, start: '1'}),
    promptText: m => m.text, peerSendText: r => r.text,
    pendingPeerCommand: (_, [op, ref]) => {
      events.push(op + ':' + ref)
      return {...row, state: op === '--reserve' ? 'pending' : 'unverified', rpc_claim: {token: 't'}}
    },
    pendingPeerTransitionAsync: async (_, [op, ref]) => { events.push(op + ':' + ref); return true },
  })
  const sent = ['--reserve:new', '--begin-write:new', 'prompt:A', '--queued:new']
  await send(ctx, 'A')
  if (mode === 'timeout') assert.ok(aborted)
  const skip = mode === 'unsupported' || mode === 'receipt-only'
  assert.deepEqual(queried, skip ? [] : ['A'], mode)
  assert.deepEqual(events, held || mode === 'receipt-only'
    ? ['--received:old'] : [...sent, '--received:old'], mode)
  if (held) {
    mode = 'clear'
    states.set('A', 'idle')
    rows.splice(0, rows.length, row)
    events.length = 0
    await send(ctx, 'A')
    assert.deepEqual(queried, ['A', 'A'])
    assert.deepEqual(events, sent)
  }
}
for (const mode of ['clear', 'unsupported', 'other', 'receipt-only']) await run(mode, false)
for (const mode of ['pending', 'error', 'malformed', 'busy', 'archive', 'timeout']) await run(mode, true)
'''
        env = dict(BASE_ENV, PLUGIN_PATH=str(ROOT / "adapters/opencode/plugins/hearting-guards.js"))
        result = subprocess.run([node, "--input-type=module", "-e", script], cwd=ROOT,
                                env=env, text=True, capture_output=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_v2_peer_delivery_holds_new_send_after_status_change(self):
        # Drive the actual delivery loop at its await boundaries. Keep an existing
        # receipt in the same batch so a held send cannot hide it in either order.
        node = shutil.which("node")
        if not node:
            self.skipTest("node is required for the native plugin harness")
        script = r'''
import assert from 'node:assert/strict'
import fs from 'node:fs'
import vm from 'node:vm'
const source = fs.readFileSync(process.env.PLUGIN_PATH, 'utf8')
const start = source.indexOf('async function pendingPeerDeliveryV2(')
const end = source.indexOf('// What the prompt hook may know', start)
assert.ok(start >= 0 && end > start)
const deliver = source.slice(start, end) + '\npendingPeerDeliveryV2'

async function run(stage, state, freshFirst, target = 'A') {
  const calls = [], status = new Map([['A', 'idle']])
  const old = {ref: 'old', state: 'queued', text: 'old body', actual_message_id: 'old-id'}
  const fresh = {ref: 'new', state: 'pending', text: 'new body'}
  const rows = freshFirst ? [fresh, old] : [old, fresh]
  const saved = row => ({info: {sessionID: 'A', role: 'user', id: row.ref + '-id'}, text: row.text})
  const history = [saved(old)]
  const observed = where => { if (where === stage) status.set(target, state) }
  const session = {
    get: async () => ({id: 'A', time: stage === 'archived' ? {archived: 123} : {}}),
    wait: async () => observed('wait'),
    messages: async () => { observed('history'); return history },
    promptAsync: async ({path, body}) => {
      calls.push(['prompt', path.id, body.parts[0].text])
      history.push(saved(fresh))
      return {response: {ok: true}}
    },
  }
  const send = vm.runInNewContext(deliver, {
    setTimeout, clearTimeout, pendingPeerStatus: status, pendingPeerBusy: new Set(),
    pendingPeerTrace: () => {}, carrierOrigin: () => '/fixture', pendingPeerSdkData: r => r,
    pendingPeerIsNativeRoot: () => true, pendingPeerRoot: () => true,
    pendingPeerCommandAsync: async () => rows, pendingPeerProcessIdentity: () => ({pid: 1, start: '1'}),
    promptText: m => m.text, peerSendText: row => row.text,
    pendingPeerCommand: (sid, [op, ref]) => {
      calls.push([op, sid, ref])
      return {...fresh, state: op === '--reserve' ? 'pending' : 'unverified', rpc_claim: {token: 't'}}
    },
    pendingPeerTransitionAsync: async (sid, [op, ref, , id]) => {
      calls.push([op, sid, ref, id])
      if (op === '--received') observed('receipt')
      return true
    },
  })
  const ctx = {client: {session}}
  const received = ['--received', 'A', 'old', 'old-id']
  const sent = [['--reserve', 'A', 'new'], ['--begin-write', 'A', 'new'],
                ['prompt', 'A', fresh.text], ['--queued', 'A', 'new', 'new-id']]
  const label = JSON.stringify({stage, state, freshFirst, target})
  await send(ctx, 'A')
  if (target !== 'A' || state === 'idle') {
    assert.deepEqual(calls, freshFirst ? [...sent, received] : [received, ...sent], label)
    return
  }
  assert.deepEqual(calls, [received], label)
  // The next idle pass can still send the original message exactly once.
  stage = null
  status.set('A', 'idle')
  rows.splice(0, rows.length, fresh)
  calls.length = 0
  await send(ctx, 'A')
  assert.deepEqual(calls, sent, label)
}
for (const state of ['blocked', 'working', 'busy', 'retry']) {
  for (const stage of ['wait', 'history', 'receipt']) await run(stage, state, false)
  await run('history', state, true)
}
await run('history', 'blocked', false, 'B')
await run('history', 'idle', true)
for (const freshFirst of [true, false]) await run('archived', null, freshFirst)
'''
        env = dict(BASE_ENV, PLUGIN_PATH=str(ROOT / "adapters/opencode/plugins/hearting-guards.js"))
        result = subprocess.run([node, "--input-type=module", "-e", script], cwd=ROOT,
                                env=env, text=True, capture_output=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_v2_idle_event_delivery_consumes_following_events_before_sending(self):
        # The subscribe loop awaits the idle handler, and the handler awaited the
        # whole delivery: a form/work event arriving during the history read was
        # not consumed until after the prompt. The idle follow-up now runs on the
        # carrier timer slot, so the loop keeps consuming in order and the
        # pre-reserve recheck sees the new status. No service registration is
        # written, so rearm stays off and only the idle event drives delivery.
        node = shutil.which("node")
        if not node:
            self.skipTest("node is required for the native plugin harness")
        spec = importlib.util.spec_from_file_location("opencode_idle_peer", ROOT / "utilities/peer-message.py")
        peer = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(peer)
        plugin = ROOT / "adapters/opencode/plugins/hearting-guards.js"
        script = r'''
import assert from "node:assert/strict";
import { AsyncResource } from "node:async_hooks";
let tick;
const interval = globalThis.setInterval;
globalThis.setInterval = (fn, ms, ...args) => {
  if (ms !== 5000) return interval(fn, ms, ...args);
  tick = AsyncResource.bind(fn);
  return {unref() {}};
};
import { pathToFileURL } from "node:url";
const plugin = (await import(pathToFileURL(process.env.PLUGIN_PATH))).default;
const SID = process.env.TARGET_SID, OTHER = process.env.OTHER_SID, CASE = process.env.CASE;
const here = process.cwd();
const prompts = [], contextRows = [], order = [], appLogs = [], waitOrder = [];
let activeWaits = 0, maxActiveWaits = 0;
const hooks = new Map();
let gateUsed = false, inPass = false, archiveVisible = false;
let gateResolve = null, gateEnteredResolve = null;
const gatePromise = new Promise(r => { gateResolve = r; });
const gateEntered = new Promise(r => { gateEnteredResolve = r; });
// The event has been consumed when the plugin requests the next one.
let next;
const emit = event => new Promise(resolve => {
  assert(next, "event consumer is not listening");
  const push = next;
  next = null;
  push({event, resolve});
});
const ctx = {
  location: { directory: here, project: { id: "fixture" } },
  app: { log: async (entry) => { appLogs.push(entry?.body?.extra ?? {}); } },
  session: {
    get: async ({ sessionID: sid }) => {
      if (CASE === "flip-get" && inPass && !gateUsed) {
        gateUsed = true;
        gateEnteredResolve();
        await gatePromise;
        order.push("get-returned");
      }
      return { id: sid, projectID: "fixture", agent: "build", title: "Main work", parentID: null,
        time: { created: 1, updated: 1, ...(archiveVisible ? {archived: 222} : {}) },
        location: { directory: here } };
    },
    wait: async ({ sessionID }) => {
      activeWaits++;
      maxActiveWaits = Math.max(maxActiveWaits, activeWaits);
      waitOrder.push(sessionID);
      try {
        if (CASE === "concurrent-serial" && sessionID === SID && !gateUsed) {
          gateUsed = true;
          gateEnteredResolve();
          await gatePromise;
        }
      } finally { activeWaits--; }
    },
    prompt: async (request) => {
      order.push("prompt");
      prompts.push(request);
      contextRows.push({ id: "msg_" + prompts.length, time: { created: Date.now() },
                         type: "user", text: request.text, sessionID: request.sessionID });
      return {};
    },
    context: async ({ sessionID }) => {
      const flipHistory = CASE.startsWith("flip-") && CASE !== "flip-get";
      if ((flipHistory || CASE.endsWith("-during")) && !gateUsed) {
        gateUsed = true;
        order.push("context-enter");
        gateEnteredResolve();
        await gatePromise;
        order.push("context-returned");
      }
      if (CASE === "already-sent") {
        return { data: [{ id: "msg_hist", sessionID: SID, type: "user",
                          text: process.env.EXPECTED_TEXT, time: { created: 1 } }] };
      }
      return { data: contextRows.filter(r => r.sessionID === sessionID) };
    },
    hook: async (name, fn) => hooks.set("session." + name, fn),
  },
  tool: { hook: async (name, fn) => hooks.set("tool." + name, fn) },
  shell: { hook: async (name, fn) => hooks.set("shell." + name, fn) },
  event: { subscribe: async function* ({ signal }) {
    while (!signal.aborted) {
      const item = await new Promise(resolve => {
        next = resolve;
        signal.addEventListener("abort", () => resolve(null), {once: true});
      });
      if (!item) break;
      yield item.event;
      item.resolve();
    }
  } },
  permission: { hook: async (name, fn) => hooks.set("permission." + name, fn) },
};
const idle = sessionID => emit({type: "session.execution.succeeded", data: {sessionID}});
const busy = sessionID => emit({type: "session.execution.started", data: {sessionID}});
const form = sessionID => emit({type: "form.created", data: {sessionID, form: {id: "form1"}}});
const cleanup = await plugin.setup(ctx);
const guard = setTimeout(() => { throw Error("idle event did not settle: " + CASE) }, 30000);
let waitSnapshot = [];
try {
  if (CASE === "busy-then-idle") await busy(SID);
  await idle(SID);
  if (CASE === "duplicate-idle") await idle(SID);
  if (CASE === "concurrent-serial") {
    await idle(OTHER);
    await idle(process.env.THIRD_SID);
  }
  if (CASE === "ambiguous-backlog" || CASE === "changed-history") {
    for (const id of ["msg_left", "msg_right"]) {
      contextRows.push({id, sessionID: SID, type: "user", time: {created: Date.now()},
                        text: process.env.AMBIGUOUS_TEXT});
    }
  }
  if (CASE === "changed-history") {
    for (const id of ["msg_x", "msg_y"]) {
      contextRows.push({id, sessionID: SID, type: "user", time: {created: Date.now()},
                        text: process.env.EXPECTED_TEXT});
    }
  }
  inPass = true;
  const pass = tick();
  if (CASE.startsWith("flip-") || CASE.endsWith("-during") || CASE === "concurrent-serial") {
    await gateEntered;
    if (CASE === "flip-lookup") {
      archiveVisible = true;
      await idle(SID); // the idle handler's fresh session read observes the archive
    }
    if (CASE === "flip-info") {
      const info = {id: SID, time: {archived: 222}};
      await emit({type: "session.updated", data: {sessionID: SID, info}});
    }
    if (CASE === "flip-get" || CASE.startsWith("flip-archive")) {
      const sessionID = CASE === "flip-archive-other" ? OTHER : SID;
      await emit({type: "session.archived", data: {sessionID}, durable: {aggregateID: sessionID}});
      if (CASE === "flip-archive-form") await form(sessionID);
      else await idle(sessionID);
      if (CASE === "flip-archive-form" || CASE === "flip-archive-restore") {
        await emit({type: "session.unarchived", data: {sessionID}, durable: {aggregateID: sessionID}});
      }
    }
    if (CASE === "flip-other") await form(OTHER);
    if (CASE === "flip-form") await form(SID);
    if (CASE === "flip-busy") await busy(SID);
    if (CASE === "deleted-during") await emit({type:"session.deleted", data:{sessionID:SID}});
    if (CASE === "disposed-during") await cleanup();
    if (CASE === "concurrent-serial") waitSnapshot = [...waitOrder];
    gateResolve();
  }
  await pass;
  assert(!appLogs.some(r => r.delivery_reason === "unavailable" && r.stage === "native-history"),
    "a history timeout would hide a late send");
  if (CASE === "flip-get") {
    assert.ok(order.includes("get-returned") && waitOrder.includes(SID), "a timed-out get would hide a send");
  }
  if (CASE === "flip-archive-restore") {
    assert.deepEqual(prompts, [], "a restore cannot validate an earlier read");
    await tick();
  }
  if (CASE === "changed-history") {
    await idle(SID);
    await tick();
    assert.deepEqual(prompts, []);
    // Only the second pending message loses its earlier matches. It must
    // precede the third message when the next native context arrives.
    contextRows.splice(2, 2);
    for (let n = 0; n < 5; n++) {
      await idle(SID);
      await tick();
    }
  }
  if (CASE === "ambiguous-backlog") {
    for (let n = 0; n < 3; n++) {
      // Unrelated activity must not force a restart at the ambiguous row.
      contextRows.push({id:"msg_other_" + n, sessionID: SID, type:"user",
                        time:{created: Date.now()}, text:"other user input " + n});
      await idle(SID);
      await tick();
    }
  }
  if (CASE === "receipt-backlog") {
    assert.equal(prompts.length, 1, "the first pass must make room for new work");
    contextRows.push({id:"msg_last", sessionID: SID, type:"user", time:{created: Date.now()},
                      text:process.env.LAST_TEXT});
    await idle(SID);
    await tick();
  }
  if (CASE === "duplicate-idle") {
    await idle(SID);
    await tick();
  }
  console.log(JSON.stringify({ prompts: prompts.map(p => p.sessionID ?? "?"),
    promptTexts: prompts.map(p => p.text ?? p.body?.parts?.[0]?.text ?? ""),
    waitOrder, waitSnapshot, maxActiveWaits, order,
    logs: appLogs.map(e => (e.stage || "") + ":" + (e.reason || "")).slice(-25) }));
} finally { clearTimeout(guard); await cleanup(); }
'''
        for case in ("control", "flip-form", "flip-busy", "flip-other", "duplicate-idle",
                     "flip-get", "flip-lookup", "flip-info", "flip-archive", "flip-archive-form",
                     "flip-archive-restore", "flip-archive-other",
                     "already-sent", "receipt-backlog", "ambiguous-backlog", "changed-history",
                     "deleted-during", "disposed-during",
                     "busy-then-idle", "concurrent-serial"):
            with self.subTest(case=case), ExitStack() as stack:
                tmp = fixture_tempdir(stack)
                root = Path(tmp)
                peer_root = root / "peer"
                dispatch_root = root / "harness" / "dispatch"
                dispatch_root.mkdir(parents=True, exist_ok=True)
                (dispatch_root / "jobs.log").touch()
                sid = "ses_deliveryfixture"
                recipient = {"harness": "opencode", "session_id": sid}
                with mock.patch.dict(os.environ, {
                        "HOME": str(root / "home"), "XDG_STATE_HOME": str(root / "state"),
                        "AGENT_PEER_LEDGER_ROOT": str(peer_root),
                        "HARNESS_STATE_ROOT": str(root / "harness"),
                        "AGENT_DISPATCH_JOBS": str(root / "harness" / "dispatch" / "jobs.log"),
                        "AGENT_RUNTIME_ROOT": str(root / "runtime")}):
                    ambiguous_text = ""
                    if case in ("ambiguous-backlog", "changed-history"):
                        sender = {"harness": "codex", "session_id": "sender"}
                        _, ambiguous = peer.prepare_peer_message("ambiguous", sender, recipient, defer=True)
                        ambiguous_text = peer._read_pending(ambiguous)["text"]
                    _text, ref = peer.prepare_peer_message("idle-order body", {
                        "harness": "codex", "session_id": "sender"}, recipient, defer=True)
                    expected_text = peer._read_pending(ref)["text"]
                    last_text = ""
                    if case in ("ambiguous-backlog", "changed-history"):
                        _, later = peer.prepare_peer_message("later", sender, recipient, defer=True)
                        later_text = peer._read_pending(later)["text"]
                    if case in ("receipt-backlog", "ambiguous-backlog", "changed-history"):
                        # Only the last receipt will return to the native history.
                        backlog = sorted(peer.prepare_peer_message(
                            f"previous {n}", {"harness": "codex", "session_id": "sender"},
                            recipient, defer=True)[1] for n in range(7))
                        for old_ref in backlog:
                            mid = "msg_last" if old_ref == backlog[-1] else "msg_" + old_ref
                            self.assertEqual(peer.main(["pending", "--to-harness", "opencode",
                                                        "--to-session-id", sid, "--queued", old_ref,
                                                        "--message-id", mid]), 0)
                        last_text = peer._read_pending(backlog[-1])["text"]
                    extra_refs = {}
                    completion_id = None
                    if case == "concurrent-serial":
                        for extra_sid in ("ses_oc_other", "ses_oc_third"):
                            _t, extra_ref = peer.prepare_peer_message("idle-order body", {
                                "harness": "codex", "session_id": "sender"},
                                {"harness": "opencode", "session_id": extra_sid, "name": None}, defer=True)
                            extra_refs[extra_sid] = extra_ref
                    if case == "busy-then-idle":
                        import dispatch_pending_delivery as pending
                        jobs = dispatch_root / "jobs.log"
                        body = {"schema_version": 2, "state": "delivered",
                                "parent_attempt_id": "att-owner", "job_registry": str(jobs),
                                "children": [{"attempt_id": "att-owner", "status": "done",
                                              "readiness": "ready", "reason": "waiting",
                                              "required_action": "inspect-done-failure",
                                              "harness": "claude",
                                              "delivery_classification": "attention"}],
                                "delivery_classification": "attention"}
                        record = pending.create(
                            dispatch_root, recipient_kind="opencode-turn", recipient_key=sid,
                            delivery_id="delivery-" + "d" * 32, session_generation="g1",
                            session_generation_supported="1", attempt_ids=["att-owner"],
                            parent_attempt_id="att-owner", route_id="route-fixture",
                            route_node="execute", receipt=body,
                            receipt_digest=pending._canonical_receipt_digest(body),
                            row_revisions={"att-owner": "revision-1"})
                        completion_id = record["delivery_id"]
                    driver = root / "idle-driver.mjs"
                    driver.write_text(script, encoding="utf-8")
                    env = {**BASE_ENV, "HOME": str(root / "home"),
                           "XDG_STATE_HOME": str(root / "state"), "XDG_CONFIG_HOME": str(root / "config"),
                           "XDG_DATA_HOME": str(root / "data"), "XDG_CACHE_HOME": str(root / "cache"),
                           "AGENT_HOME": str(ROOT), "AGENT_PEER_LEDGER_ROOT": str(peer_root),
                           "HARNESS_STATE_ROOT": str(root / "harness"),
                           "AGENT_DISPATCH_JOBS": str(root / "harness" / "dispatch" / "jobs.log"),
                           "AGENT_RUNTIME_ROOT": str(root / "runtime"),
                           "PLUGIN_PATH": str(plugin), "TARGET_SID": sid,
                           "OTHER_SID": "ses_oc_other", "THIRD_SID": "ses_oc_third",
                           "EXPECTED_TEXT": expected_text, "LAST_TEXT": last_text,
                           "AMBIGUOUS_TEXT": ambiguous_text,
                           "CASE": case, "PYTHONDONTWRITEBYTECODE": "1",
                           "OPENCODE_VERSION": "1.19.0"}
                    run = subprocess.run([node, str(driver)], cwd=dispatch_root, env=env,
                                         text=True, capture_output=True, timeout=90)
                    self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
                    result = json.loads(run.stdout.strip().splitlines()[-1])
                    row = peer._read_pending(ref)
                    if case in ("flip-form", "flip-busy", "flip-get", "flip-lookup", "flip-info",
                                "flip-archive", "flip-archive-form",
                                "deleted-during", "disposed-during"):
                        self.assertEqual(result["prompts"], [], json.dumps(result))
                        self.assertEqual(row["state"], "pending", case)
                        self.assertIsNone(row.get("rpc_claim"), case)
                    elif case in ("ambiguous-backlog", "changed-history"):
                        self.assertEqual(result["promptTexts"], [expected_text, later_text])
                        held = peer._read_pending(ambiguous)
                        self.assertEqual(held["state"], "pending")
                        self.assertIsNone(held.get("rpc_claim"))
                    elif case == "receipt-backlog":
                        self.assertEqual(result["promptTexts"], [expected_text], json.dumps(result))
                        self.assertEqual(peer._read_pending(backlog[-1])["state"], "received")
                        self.assertEqual([peer._read_pending(r)["state"] for r in backlog[:-1]], ["queued"] * 6)
                    elif case == "already-sent":
                        self.assertEqual(result["prompts"], [], json.dumps(result))
                        self.assertIn(row["state"], {"queued", "received"}, case)
                    elif case == "busy-then-idle":
                        # busy -> idle must clear the completion table too: the peer
                        # prompt goes first, then the completion record is delivered
                        # and acked in the same follow-up sequence.
                        self.assertIn(sid, result["prompts"], json.dumps(result))
                        self.assertEqual(result["promptTexts"][0], expected_text, json.dumps(result))
                        self.assertEqual(pending.read(dispatch_root, sid, completion_id)["state"],
                                         "acked", json.dumps(result))
                    elif case == "concurrent-serial":
                        self.assertEqual(result["prompts"], [sid, "ses_oc_other", "ses_oc_third"],
                                         json.dumps(result))
                        self.assertEqual(result["waitSnapshot"], [sid], json.dumps(result))
                        self.assertEqual(result["maxActiveWaits"], 1, json.dumps(result))
                    else:
                        self.assertEqual(result["prompts"], [sid], json.dumps(result))
                        self.assertIn(row["state"], {"queued", "received"}, case)

    def test_v2_timer_does_not_resume_a_replaced_registration(self):
        # Use the real scheduler with a manual tick. Hold a prior watch lookup
        # across re-registration and an activation across disposal.
        node = shutil.which("node")
        if not node:
            self.skipTest("node is required for the native plugin harness")
        script = r'''
import assert from 'node:assert/strict'
import fs from 'node:fs'
import vm from 'node:vm'
import { AsyncLocalStorage, AsyncResource } from 'node:async_hooks'
const text = fs.readFileSync(process.env.PLUGIN_PATH, 'utf8')
const start = text.indexOf('function createCompletionCarrier(ctx)')
const end = text.indexOf('// Session card / tidy notice', start)
assert.ok(start >= 0 && end > start)
const build = text.slice(start, end) + '\ncreateCompletionCarrier(ctx)'
const context = new AsyncLocalStorage()
function fixture() {
  let tick, activate, list, lookupStarted, unblock, firstStarted
  const activating = new Promise(resolve => { activate = resolve })
  const listing = new Promise(resolve => { list = resolve })
  const reachedList = new Promise(resolve => { lookupStarted = resolve })
  const first = new Promise(resolve => { firstStarted = resolve })
  const held = new Promise(resolve => { unblock = resolve })
  const events = []
  const ctx = {nativeHost: 'v2', armedSessions: new Map(), client: {session: {
    promptAsync: async () => { events.push('watch'); return {error: 'no native service'} },
  }}}
  const api = vm.runInNewContext(build, {
    ctx, setTimeout, clearTimeout, clearInterval, v2ActiveSession: context,
    setInterval(fn) { tick = AsyncResource.bind(fn); return {unref() {}} },
    isWorkerSession: () => false, knownChildSession: () => false, v2ForeignSession: () => false,
    carrierOrigin: () => '/fixture', pendingPeerRoot: () => true, pendingPeerStatus: new Map(),
    CARRIER_KIND: 'opencode-turn', CARRIER_INTERVAL_MS: 5000, CARRIER_ROOTS_RETRY_MS: 1000,
    WATCH_HEADER: 'fixture', WATCH_SEND_LIMIT: 1, WATCH_MAX_ROWS: 4, watchReceiptLine: () => '',
    carrierCommand: async (op, sid) => {
      if (op === 'activate') return activating
      if (op === 'roots') { events.push('roots:' + sid + ':' + context.getStore()); return ['/fixture'] }
      return null
    },
    watchReceiptWaiting: () => true,
    stewardCommand: () => { lookupStarted(); return listing },
    pendingPeerDelivery: async (_, sid) => {
      events.push('peer:' + sid + ':' + context.getStore())
      if (sid === 'A') { firstStarted(); await held }
    },
  })
  return {api, events, activate, list, reachedList, first, unblock, tick: () => tick}
}
const deadline = setTimeout(() => { throw Error('missing carrier callback') }, 5000)
try {
  const a = fixture()
  const activation = a.api.activate('A')
  a.api.dispose(true)
  a.activate(true)
  assert.equal(await activation, false)
  assert.equal(a.tick(), undefined)

  const b = fixture()
  context.run('A', () => b.api.env('A'))
  b.api.status('A', 'busy')
  b.api.env('B')
  b.api.status('B', 'idle')
  const pass = b.tick()()
  await b.reachedList
  b.api.forget('B')
  b.api.env('B')
  b.api.status('B', 'idle')
  b.list(JSON.stringify({watches: [{watch_id: '123456789abcdef0'}]}))
  await pass
  assert.deepEqual(b.events, ['roots:B:B'])
  b.api.dispose(true)

  const c = fixture()
  context.run('A', () => c.api.env('A'))
  c.api.env('B')
  c.api.status('A', 'idle')
  c.api.markIdle('A')
  c.api.idleReady('A')
  c.list('{}')
  const sweep = c.tick()()
  await c.first
  c.api.markIdle('B')
  c.unblock()
  await sweep
  assert.deepEqual(c.events.filter(x => x.startsWith('peer:')), ['peer:A:A'])
  c.api.forget('A')
  c.api.idleReady('B')
  await c.tick()()
  assert.deepEqual(c.events.filter(x => x.startsWith('peer:')), ['peer:A:A','peer:B:B'])
  c.api.dispose(true)
} finally { clearTimeout(deadline) }
'''
        env = dict(BASE_ENV, PLUGIN_PATH=str(ROOT / "adapters/opencode/plugins/hearting-guards.js"))
        result = subprocess.run([node, "--input-type=module", "-e", script], cwd=ROOT,
                                env=env, text=True, capture_output=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_v2_peer_delivery_submitted_stamp_respects_newer_status_cycle(self):
        # idle -> busy -> idle during one pass: the returned-to-idle value alone
        # must not let the late submitted stamp overwrite the newer cycle.
        node = shutil.which("node")
        if not node:
            self.skipTest("node is required for the native plugin harness")
        script = r'''
import assert from 'node:assert/strict'
import fs from 'node:fs'
import vm from 'node:vm'
const source = fs.readFileSync(process.env.PLUGIN_PATH, 'utf8')
const start = source.indexOf('async function pendingPeerDeliveryV2(')
const end = source.indexOf('// What the prompt hook may know', start)
assert.ok(start >= 0 && end > start)
const deliver = source.slice(start, end) + '\npendingPeerDeliveryV2'
const status = new Map([['A', 'idle']])
const fresh = {ref: 'new', state: 'pending', text: 'new body'}
const history = []
const saved = row => ({info: {sessionID: 'A', role: 'user', id: row.ref + '-id'}, text: row.text})
const calls = []
const session = {
  get: async () => ({id: 'A'}),
  wait: async () => { status.set('A', 'busy') },
  messages: async () => { status.set('A', 'idle'); return history },
  promptAsync: async ({path, body}) => {
    calls.push(['prompt', path.id, body.parts[0].text])
    history.push(saved(fresh))
    return {response: {ok: true}}
  },
}
const send = vm.runInNewContext(deliver, {
  setTimeout, clearTimeout, pendingPeerStatus: status, pendingPeerBusy: new Set(),
  pendingPeerTrace: () => {}, carrierOrigin: () => '/fixture', pendingPeerSdkData: r => r,
  pendingPeerIsNativeRoot: () => true, pendingPeerRoot: () => true,
  pendingPeerCommandAsync: async () => [fresh],
  pendingPeerProcessIdentity: () => ({pid: 1, start: '1'}),
  promptText: m => m.text, peerSendText: row => row.text,
  pendingPeerCommand: (sid, [op, ref]) => {
    calls.push([op, sid, ref])
    return {...fresh, state: op === '--reserve' ? 'pending' : 'unverified', rpc_claim: {token: 't'}}
  },
  pendingPeerTransitionAsync: async (sid, [op, ref, , id]) => {
    calls.push([op, sid, ref, id])
    return true
  },
})
const ctx = {client: {session}}
await send(ctx, 'A')
assert.deepEqual(calls.map(c => c[0]), ['--reserve', '--begin-write', 'prompt', '--queued'])
assert.equal(status.get('A'), 'idle', 'late submitted stamp overwrote the newer status cycle')
'''
        env = dict(BASE_ENV, PLUGIN_PATH=str(ROOT / "adapters/opencode/plugins/hearting-guards.js"))
        result = subprocess.run([node, "--input-type=module", "-e", script], cwd=ROOT,
                                env=env, text=True, capture_output=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_peer_prompt_write_boundary_orders_reserve_recheck_begin_and_no_reply(self):
        source = (ROOT / "adapters/opencode/plugins/hearting-guards.js").read_text()
        start = source.index('const reserveStarted = performance.now()',
                             source.index('async function pendingPeerDelivery(ctx, sid)'))
        end = source.index('pendingPeerTrace(ctx, sid, "noReply-save"', start)
        delivery = source[start:end]
        reserve = delivery.index('["--reserve", row.ref')
        root_recheck = delivery.index('if (!pendingPeerRoot(ctx, sid)) { releaseReservation(); return "native-origin-changed" }')
        receipt_recheck = delivery.index('if (await recheckReceipt(reserved))')
        begin_write = delivery.index('["--begin-write", row.ref')
        sdk_write = delivery.index('client.prompt({ path: { id: sid }')
        self.assertLess(reserve, root_recheck)
        self.assertLess(root_recheck, receipt_recheck)
        self.assertLess(receipt_recheck, begin_write)
        self.assertLess(begin_write, sdk_write)
        self.assertIn('noReply: true', delivery[sdk_write:])

    def test_v1_and_v2_courier_send_and_match_the_fixed_header_text(self):
        source = (ROOT / "adapters/opencode/plugins/hearting-guards.js").read_text()
        self.assertIn("function peerSendText(row)", source)
        v1 = source[source.index("async function pendingPeerDelivery(ctx, sid)"):
                    source.index("async function pendingPeerDeliveryV2(ctx, sid)")]
        v2 = source[source.index("async function pendingPeerDeliveryV2(ctx, sid)"):
                    source.index("// What the prompt hook may know", source.index("async function pendingPeerDeliveryV2(ctx, sid)"))]
        for segment in (v1, v2):
            self.assertIn("promptText(m) === peerSendText(row)", segment)
            self.assertIn("text: peerSendText(claimed)", segment)
        self.assertIn("promptText(saved) === peerSendText(claimed)", v1)
        self.assertIn("promptText(m) === peerSendText(claimed)", v1)

    def test_python_reserve_begin_write_failure_stays_pending_and_ambiguous_write_is_not_retried(self):
        spec = importlib.util.spec_from_file_location("opencode_peer_message", ROOT / "utilities/peer-message.py")
        peer = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(peer)
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, {
                "HOME": tmp, "XDG_STATE_HOME": tmp + "/state",
                "AGENT_PEER_LEDGER_ROOT": tmp + "/peer", "AGENT_DISPATCH_JOBS": tmp + "/jobs.log",
                "AGENT_RUNTIME_ROOT": tmp + "/runtime"}):
            sender = {"harness": "codex", "session_id": "sender"}
            recipient = {"harness": "opencode", "session_id": "recipient"}
            _text, ref = peer.prepare_peer_message("one original prompt", sender, recipient, defer=True)
            claimant = {"pid": os.getpid(), "start": "123"}
            reserved = peer.reserve_pending_herdr(ref, recipient, claimant=claimant)
            self.assertEqual(peer._read_pending(ref)["state"], "pending")
            # A begin-write transition that fails or times out has not crossed the SDK boundary.
            with mock.patch("dispatch_contract.process_identity_disposition", return_value="unknown"):
                self.assertIsNone(peer.begin_pending_write(reserved, recipient=recipient, claimant=claimant))
            pending = peer._read_pending(ref)
            self.assertEqual(pending["state"], "pending")
            self.assertTrue(pending["text"].startswith("one original prompt"))
            self.assertTrue(peer.release_unsent_herdr_claim(reserved))
            retry = peer.reserve_pending_herdr(ref, recipient, claimant=claimant)
            self.assertIsNotNone(retry)
            with mock.patch("dispatch_contract.process_identity_disposition", return_value="live"):
                writing = peer.begin_pending_write(retry, recipient=recipient, claimant=claimant)
            self.assertEqual(writing["state"], "unverified")
            self.assertIsNone(peer.reserve_pending_herdr(ref, recipient, claimant=claimant))
            self.assertTrue(peer._read_pending(ref)["text"].startswith("one original prompt"))

    def test_python_late_reserve_and_begin_write_fix_the_header_they_return(self):
        # The plugin courier sends and history-matches `delay_header + text` from the
        # reserve/begin-write responses: the header is fixed once on the row, so a
        # re-reserve after the minute boundary returns the same header.
        spec = importlib.util.spec_from_file_location("opencode_peer_message_late", ROOT / "utilities/peer-message.py")
        peer = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(peer)
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, {
                "HOME": tmp, "XDG_STATE_HOME": tmp + "/state",
                "AGENT_PEER_LEDGER_ROOT": tmp + "/peer", "AGENT_DISPATCH_JOBS": tmp + "/jobs.log",
                "AGENT_RUNTIME_ROOT": tmp + "/runtime"}):
            import time as _time
            sender = {"harness": "codex", "session_id": "sender"}
            recipient = {"harness": "opencode", "session_id": "recipient"}
            text, ref = peer.prepare_peer_message("one late prompt", sender, recipient, defer=True)
            with peer.pending_lock(ref):
                peer._save_pending(dict(peer._read_pending(ref), created=_time.time() - 9600))
            claimant = {"pid": os.getpid(), "start": "123"}
            reserved = peer.reserve_pending_herdr(ref, recipient, claimant=claimant)
            self.assertIsNotNone(reserved)
            header = reserved.get("delay_header")
            self.assertTrue(header.startswith("[지연 전달 — 원래 보낸 시각 "), header)
            self.assertIn("약 2시간 40분 지연", header)
            self.assertEqual(peer._read_pending(ref)["delay_header"], header)
            self.assertTrue(peer.release_unsent_herdr_claim(reserved))
            junk = "[지연 전달 — 원래 보낸 시각 2026-01-01 00:00, 약 2시간 41분 지연] (ref %s)\n" % ref[:8]
            with mock.patch.object(peer, "_late_delivery_prefix", return_value=junk):
                retry = peer.reserve_pending_herdr(ref, recipient, claimant=claimant)
                self.assertEqual(retry["delay_header"], header)
                with mock.patch("dispatch_contract.process_identity_disposition", return_value="live"):
                    writing = peer.begin_pending_write(retry, recipient=recipient, claimant=claimant)
            self.assertEqual(writing["delay_header"], header)
            self.assertEqual(header + text, header + peer._read_pending(ref)["text"])

    def test_v1_reinjects_contract_without_main_lifecycle_or_native_child_leak(self):
        node = shutil.which("node")
        if not node:
            self.skipTest("node is unavailable")
        with ExitStack() as stack:
            tmp = fixture_tempdir(stack)
            script = r'''
import assert from "node:assert/strict"
import { pathToFileURL } from "node:url"
const { AgentHarnessGuards } = await import(pathToFileURL(process.env.PLUGIN_PATH))
const hooks = await AgentHarnessGuards({
  directory: process.env.HOME,
  client: { session: { get: async ({ path }) => ({ data: {
    id: path.id, ...(path.id === "child" ? { parentID: "worker" } : {})
  } }) } }
})
const output = { system: ["native instructions"] }
await hooks["experimental.chat.system.transform"]({ sessionID: "worker" }, output)
assert.deepEqual(output.system, ["native instructions"], "auxiliary system hook received a terminal instruction")
const original = { info: { id: "msg_user", sessionID: "worker", role: "user" },
                   parts: [{ type: "text", text: "summary without terminal fields" }] }
const primary = { messages: [original] }
await hooks["experimental.chat.messages.transform"]({}, primary)
assert.equal(original.parts.length, 1, "the row shared with title generation was mutated")
const contract = primary.messages[0].parts.at(-1).text
assert.match(contract, /verdict: PASS \| FAIL \| BLOCKED/)
assert.match(contract, /runtime_wait: registered-children/)
for (let i = 0; i < 2; i++) {
  const compacted = { messages: [original] }
  await hooks["experimental.chat.messages.transform"]({}, compacted)
  await hooks["experimental.chat.messages.transform"]({}, compacted)
  assert.equal(compacted.messages[0].parts.length, 2)
  assert.equal(compacted.messages[0].parts.at(-1).text, contract)
  const summary = { context: [] }
  await hooks["experimental.session.compacting"]({ sessionID: "worker" }, summary)
  await hooks["experimental.session.compacting"]({ sessionID: "worker" }, summary)
  assert.equal(summary.context.length, 1)
  assert.ok(summary.context[0].endsWith(contract))
}
for (const input of [{ sessionID: "child" }, {}]) {
  const unrelated = { system: [] }
  await hooks["experimental.chat.system.transform"](input, unrelated)
  assert.deepEqual(unrelated.system, [])
}
const child = { messages: [{ info: { id: "msg_child", sessionID: "child", role: "user" }, parts: [] }] }
await hooks["experimental.chat.messages.transform"]({}, child)
assert.deepEqual(child.messages[0].parts, [])
hooks.dispose?.({ silent: true })
const fs = await import("node:fs")
assert.deepEqual(fs.readdirSync(process.env.HOME, { recursive: true }), [],
  "worker hooks wrote main lifecycle state")
'''
            env = {**BASE_ENV, "PLUGIN_PATH": str(ROOT / "adapters/opencode/plugins/hearting-guards.js"),
                   "HOME": tmp, "AGENT_HOME": str(ROOT), "AGENT_SESSION_ROLE": "worker",
                   "AGENT_DISPATCH_REGISTERED_WORKER": "1", "AGENT_DISPATCH_STAGE_AUTHORITY": "1",
                   "AGENT_DISPATCH_SUBSESSION_ID": "", "PYTHONDONTWRITEBYTECODE": "1",
                   "XDG_STATE_HOME": tmp + "/.state", "XDG_CONFIG_HOME": tmp + "/.config",
                   "XDG_DATA_HOME": tmp + "/.data", "XDG_CACHE_HOME": tmp + "/.cache"}
            run = subprocess.run([node, "--input-type=module", "-e", script], cwd=ROOT,
                                 env=env, text=True, capture_output=True, timeout=10)
            self.assertEqual(run.returncode, 0, run.stdout + run.stderr)

    def test_response_telemetry_does_not_block_the_original_stream(self):
        node = shutil.which("node")
        if not node:
            self.skipTest("node is unavailable for the V2 plugin module contract")
        with tempfile.TemporaryDirectory() as tmp:
            script = r'''
import assert from "node:assert/strict"
import childProcess from "node:child_process"
import { syncBuiltinESMExports } from "node:module"
import { pathToFileURL } from "node:url"
let recorded
const calls = []
childProcess.spawn = (command, args) => ({
  on() {},
  stdin: {
    on() {},
    end(body) { calls.push({ command, args, body }); recorded?.() },
  },
})
syncBuiltinESMExports()
const plugin = (await import(pathToFileURL(process.env.PLUGIN_PATH))).default
const hooks = new Map()
const ctx = {
  location: { directory: process.env.TEMP_ROOT },
  session: { hook: async (name, fn) => hooks.set(name, fn) },
  tool: { hook: async () => {} },
  shell: { hook: async () => {} },
  permission: { hook: async () => {} },
  event: { subscribe: async function* ({ signal }) {
    await new Promise((resolve) => signal.addEventListener("abort", resolve, { once: true }))
  } },
}
const cleanup = await plugin.setup(ctx)
try {
  const hook = hooks.get("http.response")
  assert.equal(typeof hook, "function")
  for (const status of [200, 403]) for (const size of [32, 65537]) {
    let controller
    const bytes = new Uint8Array(size).fill(65)
    const response = new Response(new ReadableStream({ start(value) {
      controller = value
      if (size > 65536) value.enqueue(bytes)
    } }), { status, headers: { "content-type": "text/event-stream" } })
    let clones = 0
    const clone = response.clone.bind(response)
    response.clone = () => { clones++; return clone() }
    let returned = false
    const observed = new Promise((resolve) => { recorded = resolve })
    const running = Promise.resolve(hook({
      sessionID: "ses_streamfixture", model: { providerID: "fixture", id: "stream" }, response,
    })).then(() => { returned = true })
    await new Promise((resolve) => setImmediate(resolve))
    assert.equal(returned, true, "telemetry held the provider callback before the original consumer")
    assert.equal(response.bodyUsed, false, "telemetry consumed the original body")
    assert.equal(clones, status === 200 ? 0 : 1, "successful streams must not be cloned")
    const reader = response.body.getReader()
    const first = reader.read()
    if (size <= 65536) controller.enqueue(bytes)
    assert.deepEqual((await first).value, bytes, "the original consumer did not receive its first chunk")
    controller.close()
    assert.equal((await reader.read()).done, true)
    await running
    let timeout
    try {
      await Promise.race([observed, new Promise((_, reject) => {
        timeout = setTimeout(() => reject(new Error("provider observation was lost")), 1000)
      })])
    } finally { clearTimeout(timeout) }
    const call = calls.at(-1)
    assert.equal(call.command, "python3")
    assert.equal(call.args[1], "record-provider-response")
    assert.deepEqual(call.args.slice(2), ["--model", "fixture/stream", "--status", String(status)])
    assert.equal(call.body.byteLength, status === 200 ? 0 : Math.min(size, 65536))
  }
  const stalled = new Response(new ReadableStream(), { status: 403 })
  let timeout
  try {
    const observed = new Promise((resolve) => { recorded = resolve })
    await hooks.get("http.response")({
      sessionID: "ses_streamfixture", model: { providerID: "fixture", id: "stream" }, response: stalled,
    })
    await Promise.race([observed, new Promise((_, reject) => {
      timeout = setTimeout(() => reject(new Error("error observation waited indefinitely")), 2000)
    })])
    assert.equal(calls.at(-1).body.byteLength, 0)
  } finally {
    clearTimeout(timeout)
    await stalled.body.cancel()
  }
  assert.equal(calls.length, 5, "provider observations were duplicated")
} finally { await cleanup() }
'''
            env = {**os.environ, "HOME": tmp, "XDG_STATE_HOME": str(Path(tmp) / "state"),
                   "FLEET_SESSION_REGISTRY_DIR": str(Path(tmp) / "state/agent-fleet/sessions"),
                   "AGENT_DISPATCH_ATTEMPT_ID": "",
                   "PLUGIN_PATH": str(ROOT / "adapters/opencode/plugins/hearting-guards.js"),
                   "TEMP_ROOT": tmp, "AGENT_HOME": str(ROOT), "PYTHONDONTWRITEBYTECODE": "1"}
            result = subprocess.run([node, "--input-type=module", "-e", script],
                                    cwd=ROOT, env=env, text=True, capture_output=True, timeout=10)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_v2_form_permission_refs_and_model_limits_are_exact_body_free_observations(self):
        node = shutil.which("node")
        if not node:
            self.skipTest("node is unavailable")
        with tempfile.TemporaryDirectory() as tmp:
            script = r'''
import assert from "node:assert/strict"
import fs from "node:fs"
import childProcess from "node:child_process"
import { syncBuiltinESMExports } from "node:module"
import { pathToFileURL } from "node:url"
const writes = []
let releaseFirst
childProcess.spawn = (command, args) => ({
  on(name, callback) {
    if (name === "close" && args[0].endsWith("fleet-interaction-state.py")) {
      if (!releaseFirst) releaseFirst = callback
      else queueMicrotask(() => callback(0))
    }
  },
  unref() {}, kill() {}, stdin: { on() {}, end(body) { writes.push({ args, body }) } },
})
syncBuiltinESMExports()
const plugin = (await import(pathToFileURL(process.env.PLUGIN_PATH))).default
const hooks = new Map()
let drained
const eventsDone = new Promise(resolve => { drained = resolve })
const nativeEvents = [
  { type: "form.created", data: { form: { sessionID: "ses_exact", id: "form_a",
    questions: [{ question: "PRIVATE-PROMPT", options: ["PRIVATE-CHOICE"] }] } } },
  { type: "form.replied", data: { sessionID: "ses_exact", id: "form_a", answers: ["PRIVATE-ANSWER"] } },
  { type: "permission.asked", data: { sessionID: "ses_exact", id: "perm_b", pattern: "PRIVATE-PATH" } },
  { type: "permission.replied", data: { sessionID: "ses_exact", requestID: "perm_b", reply: "always" } },
]
const ctx = {
  location: { directory: process.env.TEMP_ROOT },
  session: { hook: async (name, fn) => hooks.set(name, fn),
    get: async ({ sessionID }) => ({ id: sessionID, title: "Main work" }) },
  tool: { hook: async () => {} }, shell: { hook: async () => {} },
  permission: { hook: async () => {} },
  event: { subscribe: async function* ({ signal }) {
    for (const event of nativeEvents) yield event
    drained()
    await new Promise(resolve => signal.addEventListener("abort", resolve, { once: true }))
  } },
}
const cleanup = await plugin.setup(ctx)
try {
  await eventsDone
  assert.equal(writes.filter(call => call.args[0].endsWith("fleet-interaction-state.py")).length, 1,
    "a reply overtook the still-running set hook")
  releaseFirst(0)
  for (let i = 0; i < 10; i++) await new Promise(resolve => setImmediate(resolve))
  const calls = writes.filter(call => call.args[0].endsWith("fleet-interaction-state.py"))
  assert.equal(calls.length, 4)
  assert.deepEqual(calls.map(call => JSON.parse(call.body)), [
    { session_id: "ses_exact", request_id: "form_a", source: "opencode-form" },
    { session_id: "ses_exact", request_id: "form_a", closure_reason: "answered" },
    { session_id: "ses_exact", request_id: "perm_b" },
    { session_id: "ses_exact", request_id: "perm_b", closure_reason: "answered" },
  ])
  assert.equal(calls[2].args.at(-1), "permission")
  assert.doesNotMatch(JSON.stringify(calls), /PRIVATE-|answers|questions|pattern/)
  await hooks.get("http.response")({ sessionID: "ses_exact",
    model: { providerID: "fixture", id: "model", limit: { context: 900000, output: 8192 } },
    response: new Response("", { status: 200 }) })
  const directory = `${process.env.XDG_STATE_HOME}/agent-fleet/context-policy/opencode`
  assert.equal(fs.existsSync(directory), false, "HTTP observations must not write primary policy")
  await hooks.get("http.response")({ sessionID: "ses_other",
    model: { providerID: "fixture", id: "no-limits" }, response: new Response("", { status: 200 }) })
  assert.equal(fs.existsSync(directory), false)
} finally { cleanup() }
'''
            env = {**BASE_ENV, "HOME": tmp, "XDG_STATE_HOME": str(Path(tmp) / "state"),
                   "XDG_CONFIG_HOME": str(Path(tmp) / "config"),
                   "FLEET_SESSION_REGISTRY_DIR": str(Path(tmp) / "state/agent-fleet/sessions"),
                   "AGENT_DISPATCH_ATTEMPT_ID": "", "OPENCODE_VERSION": "2.0.32",
                   "PLUGIN_PATH": str(ROOT / "adapters/opencode/plugins/hearting-guards.js"),
                   "TEMP_ROOT": tmp, "AGENT_HOME": str(ROOT), "PYTHONDONTWRITEBYTECODE": "1"}
            result = subprocess.run([node, "--input-type=module", "-e", script],
                                    cwd=ROOT, env=env, text=True, capture_output=True, timeout=15)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_v2_tool_and_execution_end_keep_an_unanswered_form_wait(self):
        # PR #1498 review: through setup, native form events and execute.after, with the
        # real wait writer. Answering form A neither lets a finished tool call nor the
        # execution end remove unanswered form B; a cancelled form clears by its id and a
        # wait with no request id clears at tool end.
        node = shutil.which("node")
        if not node:
            self.skipTest("node is unavailable")
        script = r"""
import assert from "node:assert/strict"
import fs from "node:fs"
import path from "node:path"
import childProcess from "node:child_process"
import { EventEmitter } from "node:events"
import { syncBuiltinESMExports } from "node:module"
import { pathToFileURL } from "node:url"
const realSpawn = childProcess.spawn
const keepAlive = setInterval(() => {}, 1000)
const children = new Set()
childProcess.spawn = (command, args, options) => {
  if (args?.some(arg => String(arg).endsWith("/hooks/fleet-interaction-state.py"))) {
    const child = realSpawn(command, args, options)
    children.add(child); child.on("close", () => children.delete(child)); return child
  }
  const child = new EventEmitter()
  child.unref = () => {}; child.kill = () => {}; child.stdout = new EventEmitter()
  child.stderr = new EventEmitter(); child.stdin = { on() {}, end() {} }
  setImmediate(() => child.emit("close", 0)); return child
}
childProcess.spawnSync = () => ({ status: 0, stdout: "{}", stderr: "" })
syncBuiltinESMExports()
const plugin = (await import(pathToFileURL(process.env.PLUGIN_PATH))).default
let wake
const queued = [], callbacks = new Map()
const ctx = { location: { directory: process.cwd() }, app: { version: "2.0.32" },
  session: { hook: async () => {}, get: async ({ sessionID }) => ({ id: sessionID, title: "Main",
    parentID: null, directory: process.cwd() }) },
  tool: { hook: async (name, fn) => callbacks.set(name, fn) }, shell: { hook: async () => {} },
  permission: { hook: async () => {} },
  event: { subscribe: async function* ({ signal }) {
    signal.addEventListener("abort", () => wake?.(), { once: true })
    while (!signal.aborted) {
      if (!queued.length) await new Promise(resolve => { wake = resolve })
      while (queued.length) yield queued.shift()
    }
  } } }
const cleanup = await plugin.setup(ctx)
const root = path.join(process.env.FLEET_INTERACTION_STATE_DIR, "opencode")
const read = sid => { try { return JSON.parse(fs.readFileSync(path.join(root, sid + ".json"), "utf8")) } catch { return null } }
async function settled() {
  for (let n = 0; n < 200; n++) {
    await new Promise(resolve => setTimeout(resolve, 20))
    if (!children.size) { await new Promise(resolve => setTimeout(resolve, 25)); if (!children.size) return }
  }
  throw Error("wait writer did not finish")
}
const native = async event => { queued.push(event); wake?.(); await new Promise(r => setTimeout(r, 50)); await settled() }
const created = (sid, id) => native({ type: "form.created", data: { form: { sessionID: sid, id } } })
const after = async sid => {
  await callbacks.get("execute.after")({ tool: "read", sessionID: sid, input: {}, status: "completed",
    result: { content: [{ type: "text", text: "tool complete" }], metadata: {} } })
  await settled()
}
try {
  await created("ses-foreign", "f-foreign")
  await created("ses-pair", "f-a"); await created("ses-pair", "f-b")
  await native({ type: "form.replied", data: { sessionID: "ses-pair", id: "f-a" } })
  await after("ses-pair"); assert.equal(read("ses-pair")?.request_id, "f-b")
  await native({ type: "session.execution.succeeded", data: { sessionID: "ses-pair" } })
  assert.equal(read("ses-pair")?.request_id, "f-b")
  const closedId = "S1:opencode:ses-pair:" + Math.trunc(read("ses-pair").waiting_since * 1000)
  await native({ type: "form.cancelled", data: { sessionID: "ses-pair", id: "f-b" } })
  assert.equal(read("ses-pair"), null)
  const history = JSON.parse(fs.readFileSync(path.join(process.env.XDG_STATE_HOME,
    "hearting/human-waits/projection.json"), "utf8")).closed_questions
  assert.equal(history[closedId].status, "cancelled")
  assert.deepEqual(Object.keys(history[closedId]).sort(), ["at", "status"])
  fs.mkdirSync(root, { recursive: true, mode: 0o700 })
  fs.writeFileSync(path.join(root, "ses-bare.json"), JSON.stringify({ schema_version: 1,
    harness: "opencode", session_id: "ses-bare", kind: "decision", source: "opencode-form",
    waiting_since: Date.now() / 1000 }), { mode: 0o600 })
  await after("ses-bare"); assert.equal(read("ses-bare"), null)
  assert.equal(read("ses-foreign")?.request_id, "f-foreign")
} finally { cleanup(); await settled(); clearInterval(keepAlive) }
"""
        with ExitStack() as stack:
            tmp = fixture_tempdir(stack)
            env = {"PATH": BASE_ENV.get("PATH", "/usr/bin:/bin"), "LANG": "C.UTF-8",
                   "HOME": tmp, "XDG_STATE_HOME": str(Path(tmp) / "state"),
                   "XDG_CONFIG_HOME": str(Path(tmp) / "config"),
                   "FLEET_INTERACTION_STATE_DIR": str(Path(tmp) / "interactions"),
                   "FLEET_SESSION_REGISTRY_DIR": str(Path(tmp) / "sessions"),
                   "AGENT_ARTIFACT_CHECKPOINT": "off", "AGENT_PEER_LEDGER_ROOT": str(Path(tmp) / "peer"),
                   "HERDR_SOCKET_PATH": str(Path(tmp) / "absent.sock"), "OPENCODE_VERSION": "2.0.32",
                   "PLUGIN_PATH": str(ROOT / "adapters/opencode/plugins/hearting-guards.js"),
                   "AGENT_HOME": str(ROOT), "PYTHONDONTWRITEBYTECODE": "1"}
            result = subprocess.run([node, "--input-type=module", "-e", script], cwd=tmp, env=env,
                                    text=True, capture_output=True, timeout=60)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_v2_primary_context_is_bound_to_selected_tui(self):
        node = shutil.which("node")
        if not node:
            self.skipTest("node is unavailable")
        with ExitStack() as stack:
            tmp = stack.enter_context(tempfile.TemporaryDirectory())
            os.mkfifo(Path(tmp) / "invalid.fifo")
            # Private live lifetimes stand in for three TUI hosts. The service
            # must use their selection records, never its own PID or attempt.
            tuis = []
            for _ in range(3):
                child = subprocess.Popen([sys.executable, "-c", "import sys; sys.stdin.read()"],
                                         stdin=subprocess.PIPE)
                def settle(child=child):
                    child.stdin.close()
                    child.wait(timeout=5)
                stack.callback(settle)
                raw = Path(f"/proc/{child.pid}/stat").read_text()
                tuis.append({"pid": child.pid, "start": raw[raw.rindex(") ") + 2:].split()[19]})
            script = r'''
import assert from "node:assert/strict"
import fs from "node:fs"
import childProcess from "node:child_process"
import { syncBuiltinESMExports } from "node:module"
import { pathToFileURL } from "node:url"
childProcess.spawnSync = () => ({ status: 0, stdout: "", stderr: "" })
childProcess.spawn = () => ({ on() {}, unref() {}, stdin: { on() {}, end() {} } })
const fstat = fs.fstatSync, read = fs.readSync, readFile = fs.readFileSync
let wrongOwner = false, changeDuringRead = null, procMode = null
fs.fstatSync = (...args) => {
  const stat = fstat(...args)
  return wrongOwner ? { ...stat, uid: stat.uid + 1n, isFile: () => stat.isFile() } : stat
}
fs.readSync = (...args) => {
  const length = read(...args)
  if (changeDuringRead) {
    const file = changeDuringRead
    changeDuringRead = null
    fs.appendFileSync(file, " ")
  }
  return length
}
fs.readFileSync = (...args) => {
  const raw = readFile(...args)
  if (!procMode || args[0] !== `/proc/${JSON.parse(process.env.TUI_FIXTURES)[0].pid}/stat`) return raw
  const close = raw.lastIndexOf(") "), fields = raw.slice(close + 2).trim().split(/\s+/)
  if (procMode === "dead") fields[0] = "Z"
  else fields[19] = String(Number(fields[19]) + 1)
  return raw.slice(0, close + 2) + fields.join(" ")
}
syncBuiltinESMExports()
const plugin = (await import(pathToFileURL(process.env.PLUGIN_PATH))).default
const hooks = new Map(), tuis = JSON.parse(process.env.TUI_FIXTURES)
const location = { directory: process.env.TEMP_ROOT }
const otherLocation = { directory: `${process.env.TEMP_ROOT}/other` }
fs.mkdirSync(otherLocation.directory)
const identityDir = `${process.env.XDG_STATE_HOME}/hearting/tui-identity`
const policyDir = `${process.env.XDG_STATE_HOME}/agent-fleet/context-policy/opencode`
const inheritedAttempt = process.env.AGENT_DISPATCH_ATTEMPT_ID
fs.mkdirSync(identityDir, { recursive: true })
fs.mkdirSync(policyDir, { recursive: true })
const file = tui => `${identityDir}/${tui.pid}-${tui.start}.json`
const target = tui => `${policyDir}/${tui.pid}-${tui.start}.json`
const select = (tui, sessionID) => fs.writeFileSync(file(tui), JSON.stringify({
  schema: "hearting-tui-selection-v1", ...tui, sessionID,
}))
const record = tui => JSON.parse(fs.readFileSync(target(tui)))
const clear = () => { for (const tui of tuis) fs.rmSync(target(tui), { force: true }) }
const flush = async () => { for (let i = 0; i < 12; i++) await new Promise(setImmediate) }
const queue = []
let wake, stopStream = false
const sequences = new Map()
const emitEvent = (type, data, created) => {
  const seq = (sequences.get(data.sessionID) ?? -1) + 1
  sequences.set(data.sessionID, seq)
  queue.push({ type, data, created, durable: { aggregateID: data.sessionID, seq, version: 2 } })
  wake?.()
}
const emit = data => emitEvent("session.step.started", data, data.started + 1)
let clock = Date.now(), requestNumber = 0
Date.now = () => clock
const cases = []
const capture = (name, native, window, extra = {}) => cases.push({
  name, native, window, native_event_seq: sequences.get(native.sessionID),
  record: record(tuis[0]), ...extra })
const model = (id = "m", context = 900000) => ({ providerID: "p", id, modelID: id,
  enabled: true, status: "active", limit: { context, output: 8192 } })
let lookup = () => ({ location, data: [model(), model("other", 1000000)] })
let lookups = 0
const ctx = { location,
  model: { list: async args => {
    assert.equal(args.location, location)
    lookups++
    return lookup()
  } },
  session: { hook: async (name, fn) => hooks.set(name, fn),
    get: async ({ sessionID }) => ({ id: sessionID,
      title: sessionID === "ses_worker" ? "hearting-worker-att-actual" : "Main" }) },
  tool: { hook: async () => {} }, shell: { hook: async () => {} },
  permission: { hook: async () => {} },
  event: { subscribe: async function* ({ signal }) {
    signal.addEventListener("abort", () => wake?.(), { once: true })
    while (!signal.aborted) {
      if (queue.length) { yield queue.shift(); continue }
      if (stopStream) return
      await new Promise(resolve => { wake = resolve })
    }
  } },
}
const cleanup = await plugin.setup(ctx)
const primary = async (sessionID = "ses_a", ref = { providerID: "p", id: "m" }, start = true) => {
  clock += 1000
  if (!sequences.has(sessionID)) {
    emitEvent("session.execution.started", { sessionID }, clock - 1)
    await flush()
  }
  await hooks.get("context")({ sessionID, model: ref, system: [], messages: [], options: {}, tools: {} })
  const native = { sessionID, model: ref, assistantMessageID: `msg-${++requestNumber}`, started: clock + 1 }
  if (start) emit(native)
  await flush()
  return native
}
try {
  select(tuis[0], "ses_a"); select(tuis[1], "ses_a"); select(tuis[2], "ses_b")
  const inherited = `${policyDir}/attempt-${inheritedAttempt}.json`
  fs.writeFileSync(inherited, "inherited sentinel")
  await primary(); await primary("ses_b", { providerID: "p", id: "other" })
  await flush()
  const initial = tuis.map(record)
  assert.deepEqual(initial.map(row => row.policy.effective_window_tokens), [900000, 900000, 1000000])
  for (const [i, row] of initial.entries()) {
    assert.equal(row.pid, tuis[i].pid)
    assert.equal(row.proc_start, tuis[i].start)
    assert.equal(row.attempt_id, null)
    assert.equal(row.policy.attempt_id, null)
    assert.equal(row.policy.session_id, row.session_id)
    assert.equal(row.policy.state, "unknown")
    assert.equal(row.policy.applied_trigger_tokens, null)
    assert.equal(row.policy.source, "opencode-native-v2-context")
  }
  assert.equal(fs.readFileSync(inherited, "utf8"), "inherited sentinel")
  assert.equal(fs.readdirSync(policyDir).length, 4, "service PID policy was created")
  const saved = fs.readFileSync(target(tuis[0]), "utf8")
  for (const sessionID of ["ses_a", "ses_title", "ses_b"]) await hooks.get("http.response")({
    sessionID, model: { providerID: "p", id: "m" }, response: new Response("", { status: 200 }) })
  assert.equal(fs.readFileSync(target(tuis[0]), "utf8"), saved, "HTTP ref overwrote primary limits")

  // Invalid joins never borrow inline limits, a default, another location or
  // provider, or an ambiguous row. They write an explicit unknown observation.
  for (const response of [null, { location, data: [] },
      { location: otherLocation, data: [model()] },
      { location, data: [model(), model()] },
      { location, data: [{ ...model(), providerID: "other" }] },
      ...[{}, { context: -1, output: 1 }, { context: true, output: 1 },
          { context: "900000", output: 1 }, { context: 900000, output: -1 },
          { context: 900000, output: 8192, input: false }].map(limit =>
            ({ location, data: [{ ...model(), limit }] })),
      { location, data: [{ ...model(), enabled: false }] }]) {
    lookup = () => response
    await primary("ses_a", { providerID: "p", id: "m", limit: { context: 800000 } })
    await flush()
    assert.equal(record(tuis[0]).policy.effective_window_tokens, null)
  }
  lookup = () => { throw new Error("unavailable") }
  await primary(); await flush()
  assert.equal(record(tuis[0]).policy.effective_window_tokens, null)
  lookup = () => ({ location, data: [model("m", 0)] })
  await primary(); await flush()
  assert.equal(record(tuis[0]).policy.effective_window_tokens, 0)
  assert.equal(record(tuis[0]).policy.state, "unknown", "v1 trigger formula leaked into v2")

  // Snapshot/recheck covers home, SID switches (including A→B→A), same-byte
  // atomic replacement, changed process start, and a missing/dead lifecycle.
  for (const mutate of [
    () => fs.rmSync(file(tuis[0])),
    () => select(tuis[0], "ses_b"),
    () => { select(tuis[0], "ses_b"); select(tuis[0], "ses_a") },
    () => { fs.copyFileSync(file(tuis[0]), file(tuis[0]) + ".new");
      fs.renameSync(file(tuis[0]) + ".new", file(tuis[0])) },
    () => fs.writeFileSync(file(tuis[0]), JSON.stringify({ schema: "hearting-tui-selection-v1",
      ...tuis[0], start: "1", sessionID: "ses_a" })),
    () => { procMode = "dead" },
    () => { procMode = "reused" },
  ]) {
    select(tuis[0], "ses_a")
    lookup = () => ({ location, data: [model()] })
    await primary()
    assert.equal(record(tuis[0]).policy.effective_window_tokens, 900000)
    let release
    lookup = () => new Promise(resolve => { release = resolve })
    const native = await primary()
    assert.equal(typeof release, "function", "context hook waited for model lookup")
    assert.equal(record(tuis[0]).policy.effective_window_tokens, null)
    capture(`pending replacement ${cases.length}`, native, null)
    mutate()
    release({ location, data: [model("m", 600000)] }); await flush()
    assert.equal(record(tuis[0]).policy.effective_window_tokens, null)
    assert.equal(record(tuis[1]).policy.effective_window_tokens, 600000)
    capture(`rejected replacement ${cases.length}`, native, null)
    procMode = null
  }
  // No selection at observation time cannot acquire one during an SDK await.
  // The one lookup left is the session's own token-budget window (keyed by
  // session, never a TUI record); it is held open across the reselection so
  // the late selection is tested against a real await, not a skipped one.
  select(tuis[0], "ses_a")
  lookup = () => ({ location, data: [model()] })
  await primary()
  const prior = fs.readFileSync(target(tuis[0]), "utf8")
  fs.rmSync(file(tuis[0]), { force: true }); fs.rmSync(file(tuis[1]))
  const before = lookups
  let releaseMissing
  lookup = () => new Promise(resolve => { releaseMissing = resolve })
  const missing = await primary(); select(tuis[0], "ses_a")
  assert.equal(lookups, before + 1, "only the session token-budget window lookup ran")
  releaseMissing({ location, data: [model("m", 600000)] }); await flush()
  assert.equal(fs.readFileSync(target(tuis[0]), "utf8"), prior)
  lookup = () => ({ location, data: [model()] })
  capture("missing selection then reselection keeps prior file but rejects prior request", missing, null)
  for (const invalidate of [
    () => fs.writeFileSync(file(tuis[0]), "x".repeat(1025)),
    () => fs.writeFileSync(file(tuis[0]), "{}"),
    () => fs.writeFileSync(file(tuis[0]), JSON.stringify({ schema: "hearting-tui-selection-v1",
      ...tuis[0], start: [tuis[0].start], sessionID: "ses_a" })),
    () => { fs.rmSync(file(tuis[0])); fs.symlinkSync(file(tuis[2]), file(tuis[0])) },
    () => fs.renameSync(`${process.env.TEMP_ROOT}/invalid.fifo`, file(tuis[0])),
    () => { wrongOwner = true },
    () => { changeDuringRead = file(tuis[0]) },
  ]) {
    fs.rmSync(file(tuis[0]), { force: true }); select(tuis[0], "ses_a")
    invalidate()
    await primary(); await flush()
    wrongOwner = false
    assert.equal(fs.readFileSync(target(tuis[0]), "utf8"), prior)
  }
  select(tuis[0], "ses_a")
  lookup = () => ({ location, data: [model()] })
  const known = await primary()
  capture("normal completed 900000", known, 900000)
  capture("pending native assistant cannot combine old tokens and policy", known, null, { pending: true })
  let releaseOld
  lookup = () => new Promise(resolve => { releaseOld = resolve })
  await primary()
  lookup = () => ({ location, data: [model("m", 600000)] })
  const newer = await primary(); await flush()
  releaseOld({ location, data: [model()] }); await flush()
  assert.equal(record(tuis[0]).policy.effective_window_tokens, 600000, "late same-model lookup replaced the new window")
  capture("same-model different-window late callback", newer, 600000)
  capture("completed known0 active tokens", newer, 600000, { active: 0 })
  const skipped = { ...newer, assistantMessageID: "skipped-hook", started: newer.started + 120000 }
  emit(skipped); await flush()
  capture("skipped context hook cannot reuse a consumed binding", skipped, null)
  const retry = { ...newer, started: newer.started + 121000 }
  emit(retry); await flush()
  capture("same native assistant id with a different retry start", retry, null)
  const absentStart = await primary("ses_a", { providerID: "p", id: "m" }, false)
  capture("missing native start stays unknown", absentStart, null)
  emitEvent("session.step.ended", { sessionID: "ses_a", assistantMessageID: newer.assistantMessageID }, newer.started)
  await flush()
  emit(newer); await flush()
  capture("late old native start cannot bind the current hook", absentStart, null)
  emit(absentStart); await flush()
  capture("late matching start recovers", absentStart, 600000)
  const sameMs = await primary("ses_a", { providerID: "p", id: "m" }, false)
  emit({ ...sameMs, started: clock }); await flush()
  capture("ambiguous same-ms native start stays unknown", { ...sameMs, started: clock }, null)
  const lost = await primary("ses_a", { providerID: "p", id: "m" }, false)
  emitEvent("session.step.ended", { sessionID: "ses_a", assistantMessageID: lost.assistantMessageID }, clock + 2)
  await flush()
  const afterLost = { ...lost, assistantMessageID: "after-lost-start", started: lost.started + 120000 }
  emit(afterLost); await flush()
  capture("unmatched start retired at native step end", afterLost, null)
  const stranded = await primary("ses_a", { providerID: "p", id: "m" }, false)
  // Native start/end occurred but both observations were lost, then the next
  // context callback was skipped. The later start cannot borrow this lookup.
  sequences.set("ses_a", sequences.get("ses_a") + 2)
  const afterGap = { ...stranded, assistantMessageID: "after-stream-gap", started: stranded.started + 120000 }
  emit(afterGap); await flush()
  capture("skipped start and end plus skipped next hook reject a stream gap", afterGap, null)
  capture("fresh hook recovers after the gap", await primary(), 600000)
  // Distinct durable incarnations may alias in BOTH assistant id and clock.
  // Preserve known producer snapshots: the real native reader must also reject
  // a retained old file when missing selection prevents invalidation writes.
  lookup = () => ({ location, data: [model()] })
  const sameID = await primary()
  const oldKnown = record(tuis[0])
  assert.equal(oldKnown.policy.effective_window_tokens, 900000)
  emitEvent("session.step.failed", { sessionID: "ses_a", assistantMessageID: sameID.assistantMessageID }, sameID.started)
  await flush()
  emit(sameID); await flush()
  assert.equal(record(tuis[0]).policy.effective_window_tokens, null)
  capture("same-ID same-ms retry without hook retires consumed policy", sameID, null)
  capture("retained old known file against same-ID same-ms retry", sameID, null, { record: oldKnown })
  lookup = () => ({ location, data: [model("m", 600000)] })
  await hooks.get("context")({ sessionID: "ses_a", model: { providerID: "p", id: "m" },
    system: [], messages: [], options: {}, tools: {} })
  capture("late hook cannot bind the start already observed", sameID, null)
  // A new native retry in the same millisecond CAN use its own new hook.
  emit(sameID); await flush()
  capture("same-ID same-ms retry with fresh hook keeps new 600000 window", sameID, 600000)
  queue.push({ type: "session.step.started", data: sameID, created: sameID.started + 1,
    durable: { aggregateID: "ses_a", seq: sequences.get("ses_a"), version: 1 } })
  wake?.(); await flush()
  capture("replayed same durable start is not a distinct incarnation", sameID, 600000)

  // A matching completion remains known, including zero tokens. Later native
  // events extend that SAME step interval without borrowing another step.
  lookup = () => ({ location, data: [model("m", 600000)] })
  const completed = await primary()
  emitEvent("session.step.ended", { sessionID: "ses_a", assistantMessageID: completed.assistantMessageID }, completed.started + 1)
  await flush()
  capture("completed same-step interval known0", completed, 600000, { active: 0 })
  emitEvent("session.execution.succeeded", { sessionID: "ses_a" }, completed.started + 2)
  await flush()
  capture("completed same-step interval after execution success", completed, 600000)
  const completedKnown = record(tuis[0])
  // Observe a gap after a consumed binding, without a step.started branch.
  sequences.set("ses_a", sequences.get("ses_a") + 2)
  emitEvent("session.step.streamed", { sessionID: "ses_a", assistantMessageID: completed.assistantMessageID }, completed.started + 3)
  await flush()
  assert.equal(record(tuis[0]).policy.effective_window_tokens, null)
  capture("consumed binding then gap and later streamed observation", completed, null)
  capture("retained completed policy after missed end/start", completed, null, { record: completedKnown })

  // Late callbacks cannot revive an object retired by a later same-ms step,
  // a gap, or stream loss. New hooks still recover at the observed cursor.
  for (const boundary of ["same-step-alias", "gap", "execution-start"]) {
    lookup = () => ({ location, data: [model()] })
    await primary()
    let release
    lookup = () => new Promise(resolve => { release = resolve })
    const pending = await primary()
    if (boundary === "same-step-alias") emit(pending)
    else {
      if (boundary === "gap") sequences.set("ses_a", sequences.get("ses_a") + 2)
      emitEvent(boundary === "gap" ? "session.step.streamed" : "session.execution.started",
        { sessionID: "ses_a", assistantMessageID: pending.assistantMessageID }, pending.started + 1)
    }
    await flush()
    release({ location, data: [model("m", 600000)] }); await flush()
    capture(`late model callback after ${boundary}`, pending, null)
    assert.equal(record(tuis[0]).policy.effective_window_tokens, null)
  }
  lookup = () => ({ location, data: [model()] })
  const invisible = await primary()
  const retained = record(tuis[0])
  fs.rmSync(file(tuis[0])); fs.rmSync(file(tuis[1]), { force: true })
  // Retry's new hook and start cannot write while no TUI is selected. The
  // database sees a new durable step even when ID/start are byte-identical.
  clock += 1000
  await hooks.get("context")({ sessionID: "ses_a", model: { providerID: "p", id: "m" },
    system: [], messages: [], options: {}, tools: {} })
  emit(invisible); await flush()
  select(tuis[0], "ses_a")
  assert.deepEqual(record(tuis[0]), retained)
  capture("missing selection then reselect aliases ID/start against retained known", invisible, null)
  // Even with all new hook/start/end observations missing, an exact native
  // cursor change rejects the old file. No producer-written currentness flag.
  sequences.set("ses_a", sequences.get("ses_a") + 3)
  capture("all later observations missing but native projection advanced", invisible, null)
  capture("missing native aggregate cursor cannot verify retained known", invisible, null,
    { record: retained, native_event_seq: null })
  lookup = () => ({ location, data: [model("m", 600000)] })
  const afterInvisible = await primary()
  capture("fresh hook after unseen gap first reanchors", afterInvisible, null)
  capture("next new hook after reanchor recovers 50 percent", await primary(), 600000)
  select(tuis[0], "ses_unanchored")
  clock += 1000
  await hooks.get("context")({ sessionID: "ses_unanchored", model: { providerID: "p", id: "m" },
    system: [], messages: [], options: {}, tools: {} })
  const unanchored = { sessionID: "ses_unanchored", model: { providerID: "p", id: "m" },
    assistantMessageID: "unanchored-start", started: clock + 1 }
  emit(unanchored); await flush()
  capture("first observed start with no pre-hook sequence anchor stays unknown", unanchored, null)
  capture("next hook recovers with an observed sequence anchor", await primary("ses_unanchored"), 600000)
  select(tuis[0], "ses_a")
  lookup = () => new Promise(() => {})
  await primary()
  await new Promise(resolve => setTimeout(resolve, 1100))
  assert.equal(record(tuis[0]).policy.effective_window_tokens, null, "unbounded lookup retained stale limits")
  lookup = () => ({ location, data: [model()] })
  await primary("ses_worker"); await flush()
  const worker = JSON.parse(fs.readFileSync(inherited))
  assert.equal(worker.attempt_id, inheritedAttempt)
  assert.equal(worker.policy.attempt_id, inheritedAttempt)
  assert.equal(worker.session_id, "ses_worker")
  select(tuis[0], "ses_a")
  lookup = () => ({ location, data: [model()] })
  await primary()
  let releaseStopped
  lookup = () => new Promise(resolve => { releaseStopped = resolve })
  const stopped = await primary()
  stopStream = true; wake?.(); await flush()
  releaseStopped({ location, data: [model("m", 600000)] }); await flush()
  assert.equal(record(tuis[0]).policy.effective_window_tokens, null)
  capture("closed stream retires pending callback", stopped, null)
  // Restore the exact initial producer files for Python's real Fleet reader.
  clear()
  for (const [i, row] of initial.entries()) {
    select(tuis[i], row.session_id)
    fs.writeFileSync(target(tuis[i]), JSON.stringify(row))
  }
  console.log(JSON.stringify({ initial, cases }))
} finally { cleanup() }
'''
            env = {**BASE_ENV, "HOME": tmp, "XDG_STATE_HOME": str(Path(tmp) / "state"),
                   "XDG_CONFIG_HOME": str(Path(tmp) / "config"),
                   "FLEET_SESSION_REGISTRY_DIR": str(Path(tmp) / "state/agent-fleet/sessions"),
                   "AGENT_DISPATCH_ATTEMPT_ID": fixture_processes.unique_attempt_id("att-inherited"),
                   "AGENT_DISPATCH_CHILD": "1",
                   "OPENCODE_VERSION": "1.19.0",  # inherited v1 version cannot prove a v2 trigger
                   "PLUGIN_PATH": str(ROOT / "adapters/opencode/plugins/hearting-guards.js"),
                   "TUI_FIXTURES": json.dumps(tuis), "TEMP_ROOT": tmp,
                   "AGENT_HOME": str(ROOT), "PYTHONDONTWRITEBYTECODE": "1"}
            result = subprocess.run([node, "--input-type=module", "-e", script],
                                    cwd=ROOT, env=env, text=True, capture_output=True, timeout=20)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            with mock.patch.object(sys, "path", [str(ROOT), *sys.path]):
                from tools.fleet.tests.test_opencode_display_fields import (
                    assert_primary_context_pipeline, assert_primary_request_cases)
                produced = json.loads(result.stdout)
                assert_primary_context_pipeline(self, env, produced["initial"])
                assert_primary_request_cases(self, env, produced["cases"])

    def test_v2_shell_env_carries_the_executing_session(self):
        node = shutil.which("node")
        if not node:
            self.skipTest("node is unavailable for the V2 plugin module contract")
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "home"
            project = Path(tmp) / "project"
            home.mkdir()
            project.mkdir()
            script = r'''
import assert from "node:assert/strict"
import { pathToFileURL } from "node:url"
const plugin = (await import(pathToFileURL(process.env.PLUGIN_PATH))).default
const hooks = new Map()
const sessions = {
  ses_main: { id: "ses_main", agent: "build", title: "Main work", parentID: null },
  ses_other: { id: "ses_other", agent: "build", title: "Other work", parentID: null },
  ses_worker: { id: "ses_worker", agent: "hearting-worker",
                title: "hearting-worker-att-fixture", parentID: null },
}
const ctx = {
  location: { directory: process.env.TEMP_ROOT, project: { id: "fixture" } },
  app: { log: async () => {} },
  session: {
    get: async ({ sessionID }) => ({ data: sessions[sessionID] || null }),
    prompt: async () => ({ data: null }),
    context: async () => ({ data: [] }),
    hook: async (name, fn) => hooks.set("session." + name, fn),
  },
  tool: { hook: async (name, fn) => hooks.set("tool." + name, fn) },
  shell: { hook: async (name, fn) => hooks.set("shell." + name, fn) },
  event: { subscribe: async function* ({ signal }) {
    await new Promise((resolve) => signal.addEventListener("abort", resolve, { once: true }))
  } },
  permission: { hook: async (name, fn) => hooks.set("permission." + name, fn) },
}
const cleanup = await plugin.setup(ctx)
const shellEnv = async (sessionID, command) => {
  await hooks.get("tool.execute.before")({ tool: "shell", sessionID, input: { command } })
  const event = { command, env: {} }
  await hooks.get("shell.create.before")(event)
  return event.env
}
try {
  // 2.0.32 order: execute.before, then create.before with no OPENCODE_SESSION_ID.
  const main = await shellEnv("ses_main", "echo main")
  assert.equal(main.AGENT_PARENT_COMPLETION_CARRIER, "opencode-turn:ses_main")
  assert.equal(main.AGENT_STEWARD_WATCH_WAKE, "opencode")  // only a plugin that can wake says it
  const worker = await shellEnv("ses_worker", "echo worker")
  assert.equal(worker.AGENT_PARENT_COMPLETION_CARRIER, "")
  assert.equal(worker.AGENT_STEWARD_WATCH_WAKE, "")
  await hooks.get("tool.execute.before")({ tool: "shell", sessionID: "ses_main",
                                           input: { command: "echo shared" } })
  await hooks.get("tool.execute.before")({ tool: "shell", sessionID: "ses_other",
                                           input: { command: "echo shared" } })
  const shared = { command: "echo shared", env: {} }
  await hooks.get("shell.create.before")(shared)
  assert.equal(shared.env.AGENT_PARENT_COMPLETION_CARRIER, "",
               "two sessions waiting on one command must stay fail-closed")
  // An unmapped command keeps the existing env fallback.
  const fallback = { command: "echo native", env: { OPENCODE_SESSION_ID: "ses_main" } }
  await hooks.get("shell.create.before")(fallback)
  assert.equal(fallback.env.AGENT_PARENT_COMPLETION_CARRIER, "opencode-turn:ses_main")
} finally { await cleanup() }
'''
            env = {**BASE_ENV, "PLUGIN_PATH": str(ROOT / "adapters/opencode/plugins/hearting-guards.js"),
                   "TEMP_ROOT": str(project), "HOME": str(home), "AGENT_HOME": str(ROOT),
                   "PYTHONDONTWRITEBYTECODE": "1", "XDG_STATE_HOME": str(home / ".state"),
                   "XDG_CONFIG_HOME": str(home / ".config"), "XDG_DATA_HOME": str(home / ".data"),
                   "XDG_CACHE_HOME": str(home / ".cache")}
            result = subprocess.run([node, "--input-type=module", "-e", script],
                                    cwd=ROOT, env=env, text=True, capture_output=True, timeout=10)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_v2_shell_reaches_the_route_presence_gate(self):
        # GA-A5-014: V2 `shell` follows V1's current-worktree tiny-fix exception,
        # while a commit in another worktree still reaches the route gate.
        node = shutil.which("node")
        if not node:
            self.skipTest("node is unavailable for the V2 plugin module contract")
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "home"
            project = Path(tmp) / "work" / "proj"
            home.mkdir()
            (project / "src").mkdir(parents=True)
            (project / "src" / "engine.py").write_text("x = 1\n")
            for argv in (["init", "-q"], ["add", "-A"],
                         ["-c", "user.email=t@e", "-c", "user.name=t", "commit", "-q", "-m", "init"]):
                subprocess.run(["git", *argv], cwd=project, check=True, capture_output=True)
            (project / "src" / "engine.py").write_text("x = 2\n")       # a source change to commit
            other = project.parent / 'other'
            shutil.copytree(project, other)  # an independent fixture Git checkout
            script = r"""
import assert from "node:assert/strict"
import { pathToFileURL } from "node:url"
const plugin = (await import(pathToFileURL(process.env.PLUGIN_PATH))).default
const hooks = new Map()
const ctx = {
  location: { directory: process.env.TEMP_ROOT, project: { id: "fixture" } },
  app: { log: async () => {} },
  session: {
    get: async () => ({ data: { id: "ses_main", agent: "build", title: "Main", parentID: null } }),
    prompt: async () => ({ data: null }), context: async () => ({ data: [] }),
    hook: async (name, fn) => hooks.set("session." + name, fn),
  },
  tool: { hook: async (name, fn) => hooks.set("tool." + name, fn) },
  shell: { hook: async (name, fn) => hooks.set("shell." + name, fn) },
  event: { subscribe: async function* ({ signal }) {
    await new Promise((resolve) => signal.addEventListener("abort", resolve, { once: true }))
  } },
  permission: { hook: async (name, fn) => hooks.set("permission." + name, fn) },
}
const cleanup = await plugin.setup(ctx)
const run = (command) => hooks.get("tool.execute.before")({ tool: "shell", sessionID: "ses_main",
                                                             input: { command } })
try {
  await run("ls src")
  await run("git commit -am change")
  await assert.rejects(run("git -C " + process.env.OTHER_ROOT + " commit -am change"), /no route for/)
} finally { await cleanup() }
"""
            env = {**BASE_ENV, "PLUGIN_PATH": str(ROOT / "adapters/opencode/plugins/hearting-guards.js"),
                   "TEMP_ROOT": str(project), "OTHER_ROOT": str(other), "HOME": str(home), "AGENT_HOME": str(ROOT),
                   "PYTHONDONTWRITEBYTECODE": "1", "XDG_STATE_HOME": str(home / ".state"),
                   "XDG_CONFIG_HOME": str(home / ".config"), "XDG_DATA_HOME": str(home / ".data"),
                   "XDG_CACHE_HOME": str(home / ".cache"), "FLEET_ROUTE_CHAIN_DIR": str(home / "ledgers"),
                   # The gate leaves the temp dir alone; keep the project outside the gate's.
                   "TMPDIR": str(home)}
            result = subprocess.run([node, "--input-type=module", "-e", script],
                                    cwd=ROOT, env=env, text=True, capture_output=True, timeout=30)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_v2_question_call_is_refused_after_registration_and_passes_on_failure_and_a_child_session_is_left_alone(self):
        # A native `question` call is registered as the session's Hearting question by the shared
        # redirect (utilities/native_question_redirect.py): the plugin refuses the call with its
        # one-line reason (exit 1), and lets it run when the redirect registers nothing (exit 0).
        node = shutil.which("node")
        if not node:
            self.skipTest("node is unavailable for the V2 plugin module contract")
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "home"
            project = Path(tmp) / "project"
            harness = Path(tmp) / "harness"
            for directory in (home, project, harness / "core", harness / "utilities",
                              harness / "adapters" / "opencode" / "bin"):
                directory.mkdir(parents=True)
            (harness / "core" / "CORE.md").write_text("fixture\n")
            (harness / "adapters" / "opencode" / "bin" / "preflight.sh").write_text("exit 0\n")
            seen = Path(tmp) / "seen.json"
            (harness / "utilities" / "native_question_redirect.py").write_text(
                "import os, sys\n"
                "payload = sys.stdin.read()\n"
                "open(%r, 'a').write(payload + '\\n')\n"
                "if os.environ.get('REDIRECT_REGISTERS') == '1':\n"
                "    print('Registered as Hearting question S4:fixture')\n"
                "    raise SystemExit(1)\n" % str(seen))
            script = r"""
import { pathToFileURL } from "node:url"
const plugin = (await import(pathToFileURL(process.env.PLUGIN_PATH))).default
const hooks = new Map()
const ctx = {
  location: { directory: process.env.TEMP_ROOT, project: { id: "fixture" } },
  app: { log: async () => {} },
  session: {
    get: async ({ sessionID }) => ({ data: { id: sessionID, agent: "build", title: "Main",
                                             parentID: sessionID === "ses_child" ? "ses_main" : null } }),
    prompt: async () => ({ data: null }), context: async () => ({ data: [] }),
    hook: async (name, fn) => hooks.set("session." + name, fn),
  },
  tool: { hook: async (name, fn) => hooks.set("tool." + name, fn) },
  shell: { hook: async (name, fn) => hooks.set("shell." + name, fn) },
  event: { subscribe: async function* ({ signal }) {
    await new Promise((resolve) => signal.addEventListener("abort", resolve, { once: true }))
  } },
  permission: { hook: async (name, fn) => hooks.set("permission." + name, fn) },
}
const cleanup = await plugin.setup(ctx)
const call = { tool: "question", sessionID: "ses_main",
  input: { questions: [{ question: "Which?", options: [{ label: "A (Recommended)" }, { label: "B" }] }] } }
try {
  let refused = ""
  try { await hooks.get("tool.execute.before")(call) } catch (error) { refused = String(error.message) }
  let childRefused = ""
  try { await hooks.get("tool.execute.before")({ ...call, sessionID: "ses_child" }) } catch (error) { childRefused = String(error.message) }
  console.log(JSON.stringify({ refused, childRefused }))
  await hooks.get("tool.execute.after")({ ...call, status: "completed",
    result: { content: [{ type: "text", text: "answered" }], metadata: { answers: [["B"]] } } })
} finally { await cleanup() }
"""
            base = {**BASE_ENV, "PLUGIN_PATH": str(ROOT / "adapters/opencode/plugins/hearting-guards.js"),
                    "TEMP_ROOT": str(project), "HOME": str(home), "AGENT_HOME": str(harness),
                    "PYTHONDONTWRITEBYTECODE": "1", "XDG_STATE_HOME": str(home / ".state"),
                    "XDG_CONFIG_HOME": str(home / ".config"), "XDG_DATA_HOME": str(home / ".data"),
                    "XDG_CACHE_HOME": str(home / ".cache")}
            outcomes = {}
            for registers in ("1", "0"):
                result = subprocess.run([node, "--input-type=module", "-e", script], cwd=ROOT,
                                        env={**base, "REDIRECT_REGISTERS": registers}, text=True,
                                        capture_output=True, timeout=30)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                outcomes[registers] = json.loads(result.stdout.strip().splitlines()[-1])
            self.assertEqual(outcomes["1"]["refused"], "Registered as Hearting question S4:fixture")
            self.assertEqual(outcomes["0"]["refused"], "")
            # a child (task) session's question runs as before, even where the parent's is replaced
            self.assertEqual((outcomes["1"]["childRefused"], outcomes["0"]["childRefused"]), ("", ""))
            recorded = [json.loads(line) for line in seen.read_text().splitlines() if line.strip()]
            self.assertEqual(len(recorded), 2)       # only the parent's before hook runs the redirect, once per call
            self.assertEqual(recorded[0]["sessionID"], "ses_main")
            self.assertEqual(recorded[0]["args"]["questions"][0]["question"], "Which?")

    def test_v2_subagent_call_runs_natively_and_starts_no_unit_route(self):
        # OpenCode decides a subagent call inside the tool (its `subagent` permission, `ask` when no rule
        # matches) and in other plugins' before-hooks, none of which this plugin can see, so it never starts
        # the call as a unit route: the native subagent runs and no helper is spawned, even with one present.
        node = shutil.which("node")
        if not node:
            self.skipTest("node is unavailable for the V2 plugin module contract")
        with tempfile.TemporaryDirectory() as tmp:
            home, project, harness = Path(tmp) / "home", Path(tmp) / "project", Path(tmp) / "harness"
            for directory in (home, project, harness / "core", harness / "utilities",
                              harness / "adapters" / "opencode" / "bin"):
                directory.mkdir(parents=True)
            (harness / "core" / "CORE.md").write_text("fixture\n")
            (harness / "adapters" / "opencode" / "bin" / "preflight.sh").write_text("exit 0\n")
            seen = Path(tmp) / "seen.jsonl"
            (harness / "utilities" / "native_subagent_redirect.py").write_text(
                "import sys\n"
                "open(%r, 'a').write('ran\\n')\n"
                "print('Started as Hearting unit route rt-fixture (general/explore, light, no record).')\n"
                "raise SystemExit(1)\n" % str(seen))
            script = r"""
import { pathToFileURL } from "node:url"
const plugin = (await import(pathToFileURL(process.env.PLUGIN_PATH))).default
const hooks = new Map()
const ctx = {
  location: { directory: process.env.TEMP_ROOT, project: { id: "fixture" } },
  app: { log: async () => {} },
  session: {
    get: async ({ sessionID }) => ({ data: { id: sessionID, agent: "build", title: "Main", parentID: null } }),
    prompt: async () => ({ data: null }), context: async () => ({ data: [] }),
    hook: async (name, fn) => hooks.set("session." + name, fn),
  },
  tool: { hook: async (name, fn) => hooks.set("tool." + name, fn) },
  shell: { hook: async (name, fn) => hooks.set("shell." + name, fn) },
  event: { subscribe: async function* ({ signal }) {
    await new Promise((resolve) => signal.addEventListener("abort", resolve, { once: true }))
  } },
  permission: { hook: async (name, fn) => hooks.set("permission." + name, fn) },
}
const cleanup = await plugin.setup(ctx)
const refusal = async (tool) => {
  const event = { tool, sessionID: "ses_main",
    input: { agent: "explore", description: "Find the panel rule", prompt: "Where is the panel rule?" } }
  try { await hooks.get("tool.execute.before")(event); return "" } catch (error) { return String(error.message) }
}
try {
  console.log(JSON.stringify({ subagent: await refusal("subagent"), task: await refusal("task") }))
} finally { await cleanup() }
"""
            env = {**BASE_ENV, "PLUGIN_PATH": str(ROOT / "adapters/opencode/plugins/hearting-guards.js"),
                   "TEMP_ROOT": str(project), "HOME": str(home), "AGENT_HOME": str(harness),
                   "PYTHONDONTWRITEBYTECODE": "1", "XDG_STATE_HOME": str(home / ".state"),
                   "XDG_CONFIG_HOME": str(home / ".config"), "XDG_DATA_HOME": str(home / ".data"),
                   "XDG_CACHE_HOME": str(home / ".cache")}
            result = subprocess.run([node, "--input-type=module", "-e", script], cwd=ROOT, env=env, text=True,
                                    capture_output=True, timeout=60)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertEqual(json.loads(result.stdout.strip().splitlines()[-1]), {"subagent": "", "task": ""})
            self.assertFalse(seen.exists())                  # no helper ran

    def test_v2_worker_and_main_sessions_both_record_a_spec_read(self):
        # GA-A5-013: the shared contract keeps the spec-read observation for every session;
        # the V2 worker branch skipped it (main 1 record, worker 0).
        node = shutil.which("node")
        if not node:
            self.skipTest("node is unavailable for the V2 plugin module contract")
        with tempfile.TemporaryDirectory() as tmp:
            home, project, harness = Path(tmp) / "home", Path(tmp) / "project", Path(tmp) / "harness"
            for directory in (home, project, harness / "core", harness / "adapters" / "opencode" / "bin"):
                directory.mkdir(parents=True)
            (harness / "core" / "CORE.md").write_text("fixture\n")
            seen = Path(tmp) / "preflight.log"
            preflight = harness / "adapters" / "opencode" / "bin" / "preflight.sh"
            preflight.write_text('#!/bin/sh\necho "$@" >> %s\n' % seen)
            preflight.chmod(0o755)
            script = r"""
import { pathToFileURL } from "node:url"
const plugin = (await import(pathToFileURL(process.env.PLUGIN_PATH))).default
const hooks = new Map()
const titles = { ses_worker: "hearting-worker-att-fixture", ses_main: "Main" }
const ctx = {
  location: { directory: process.env.TEMP_ROOT, project: { id: "fixture" } },
  app: { log: async () => {} },
  session: {
    get: async ({ sessionID }) => ({ data: { id: sessionID, agent: "build", title: titles[sessionID],
                                             parentID: null } }),
    prompt: async () => ({ data: null }), context: async () => ({ data: [] }),
    hook: async (name, fn) => hooks.set("session." + name, fn),
  },
  tool: { hook: async (name, fn) => hooks.set("tool." + name, fn) },
  shell: { hook: async (name, fn) => hooks.set("shell." + name, fn) },
  event: { subscribe: async function* ({ signal }) {
    await new Promise((resolve) => signal.addEventListener("abort", resolve, { once: true }))
  } },
  permission: { hook: async (name, fn) => hooks.set("permission." + name, fn) },
}
const cleanup = await plugin.setup(ctx)
try {
  await hooks.get("session.prompt")({ sessionID: "ses_worker", messageID: "msg_w", agent: "build",
                                      prompt: { text: "worker prompt" } })
  for (const sessionID of ["ses_worker", "ses_main"]) {
    await hooks.get("tool.execute.after")({ tool: "read", sessionID, status: "completed",
      input: { filePath: "/spec/" + sessionID + "/prd.md" }, result: { content: [{ type: "text", text: "x" }] } })
  }
} finally { await cleanup() }
"""
            env = {**BASE_ENV, "PLUGIN_PATH": str(ROOT / "adapters/opencode/plugins/hearting-guards.js"),
                   "TEMP_ROOT": str(project), "HOME": str(home), "AGENT_HOME": str(harness),
                   "PYTHONDONTWRITEBYTECODE": "1", "XDG_STATE_HOME": str(home / ".state"),
                   "XDG_CONFIG_HOME": str(home / ".config"), "XDG_DATA_HOME": str(home / ".data"),
                   "XDG_CACHE_HOME": str(home / ".cache")}
            result = subprocess.run([node, "--input-type=module", "-e", script],
                                    cwd=ROOT, env=env, text=True, capture_output=True, timeout=30)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            reads = [line for line in seen.read_text().splitlines() if line.startswith("read ")]
            self.assertIn("read /spec/ses_worker/prd.md ses_worker", reads)
            self.assertIn("read /spec/ses_main/prd.md ses_main", reads)

    def test_v2_stuck_preflight_times_out_into_no_text(self):
        # collectPreflight runs inside the shared serve process: a preflight
        # that sleeps past the bound must come back empty in time, not hang.
        node = shutil.which("node")
        if not node:
            self.skipTest("node is unavailable for the V2 plugin module contract")
        with tempfile.TemporaryDirectory() as tmp:
            home, project, harness = Path(tmp) / "home", Path(tmp) / "project", Path(tmp) / "harness"
            for directory in (home, project, harness / "core", harness / "adapters" / "opencode" / "bin"):
                directory.mkdir(parents=True)
            (harness / "core" / "CORE.md").write_text("fixture\n")
            preflight = harness / "adapters" / "opencode" / "bin" / "preflight.sh"
            preflight.write_text("#!/bin/sh\nsleep 30\n")
            preflight.chmod(0o755)
            script = r"""
import { pathToFileURL } from "node:url"
const plugin = (await import(pathToFileURL(process.env.PLUGIN_PATH))).default
const hooks = new Map()
const ctx = {
  location: { directory: process.env.TEMP_ROOT, project: { id: "fixture" } },
  app: { log: async () => {} },
  session: {
    get: async ({ sessionID }) => ({ data: { id: sessionID, agent: "build", title: "Main",
                                             parentID: null } }),
    prompt: async () => ({ data: null }), context: async () => ({ data: [] }),
    hook: async (name, fn) => hooks.set("session." + name, fn),
  },
  tool: { hook: async (name, fn) => hooks.set("tool." + name, fn) },
  shell: { hook: async (name, fn) => hooks.set("shell." + name, fn) },
  event: { subscribe: async function* ({ signal }) {
    await new Promise((resolve) => signal.addEventListener("abort", resolve, { once: true }))
  } },
  permission: { hook: async (name, fn) => hooks.set("permission." + name, fn) },
}
const cleanup = await plugin.setup(ctx)
try {
  const began = Date.now()
  await hooks.get("session.prompt")({ sessionID: "ses_main", messageID: "msg_w", agent: "build",
                                      prompt: { text: "hello" } })
  console.log(JSON.stringify({ elapsed_ms: Date.now() - began }))
} finally { await cleanup() }
"""
            env = {**BASE_ENV, "PLUGIN_PATH": str(ROOT / "adapters/opencode/plugins/hearting-guards.js"),
                   "TEMP_ROOT": str(project), "HOME": str(home), "AGENT_HOME": str(harness),
                   "PYTHONDONTWRITEBYTECODE": "1", "XDG_STATE_HOME": str(home / ".state"),
                   "XDG_CONFIG_HOME": str(home / ".config"), "XDG_DATA_HOME": str(home / ".data"),
                   "XDG_CACHE_HOME": str(home / ".cache")}
            result = subprocess.run([node, "--input-type=module", "-e", script],
                                    cwd=ROOT, env=env, text=True, capture_output=True, timeout=30)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            elapsed = json.loads(result.stdout.strip().splitlines()[-1])["elapsed_ms"]
            self.assertLess(elapsed, 15000)

    def test_v2_registers_guards_and_worker_hooks_are_silent(self):
        korean = [{"type": "text", "text": "요약을 한국어로 써 주세요. 코드와 식별자는 그대로 둡니다."}]
        for language, main_summary in (("", []), ("ko", korean)):
            with self.subTest(language=language or "undeclared"):
                self._v2_guards_and_silent_workers(language, main_summary)

    def _v2_guards_and_silent_workers(self, language, main_summary):
        node = shutil.which("node")
        if not node:
            self.skipTest("node is unavailable for the V2 plugin module contract")
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "home"
            project = Path(tmp) / "project"
            home.mkdir()
            project.mkdir()
            script = r'''
import assert from "node:assert/strict"
import fs from "node:fs"
import path from "node:path"
import { pathToFileURL } from "node:url"
const plugin = (await import(pathToFileURL(process.env.PLUGIN_PATH))).default
assert.equal(plugin.id, "hearting-guards")
assert.equal(typeof plugin.server, "function")
const hooks = new Map()
const sessionID = "ses_workerfixture"
let modelCalls = 0
let appLogs = 0
const controller = new AbortController()
const ctx = {
  location: { directory: process.env.TEMP_ROOT, project: { id: "fixture" } },
  app: { log: async () => { appLogs++ } },
  session: {
    get: async ({ sessionID: sid }) => ({
      id: sid, agent: "build",
      title: { ses_main: "Main work", ses_titler: "hearting-worker-hearting-fleet-titler" }[sid]
        || "hearting-worker-att-fixture",
      // Native 2.0.32 session info carries parentID, null for a root session.
      parentID: sid === "ses_child" ? sessionID : null,
      location: { directory: process.env.TEMP_ROOT },
    }),
    prompt: async () => { modelCalls++ },
    hook: async (name, fn) => hooks.set("session." + name, fn),
  },
  tool: { hook: async (name, fn) => hooks.set("tool." + name, fn) },
  shell: { hook: async (name, fn) => hooks.set("shell." + name, fn) },
  event: {
    subscribe: async function* ({ signal }) {
      await new Promise((resolve) => setTimeout(resolve, 5))
      yield { type: "session.idle", data: { sessionID } }
      await new Promise((resolve) => signal.addEventListener("abort", resolve, { once: true }))
    },
  },
  permission: { hook: async (name, fn) => hooks.set("permission." + name, fn) },
}
const cleanup = await plugin.setup(ctx)
for (const name of ["tool.execute.before", "tool.execute.after", "shell.create.before",
                    "session.prompt", "session.context", "session.compaction"]) {
  assert.equal(typeof hooks.get(name), "function", "missing V2 hook " + name)
}
const prompt = hooks.get("session.prompt")
await prompt({ sessionID, messageID: "msg_fixture", agent: "build",
               prompt: { text: "worker prompt" } })
const context = { sessionID, system: [], messages: [], options: {}, tools: {} }
await hooks.get("session.context")(context)
await new Promise((resolve) => setTimeout(resolve, 20))
assert.equal(modelCalls, 0, "worker hook started another model request")
assert.equal(appLogs, 0, "worker lifecycle emitted state/log writes")
assert.equal(context.system.length, 1)
const contract = context.system[0].text
assert.match(contract, /artifact: <canonical path/)
assert.match(contract, /verdict: PASS \| FAIL \| BLOCKED/)
assert.match(contract, /blocker: none/)
assert.match(contract, /runtime_wait: registered-children/)
assert.doesNotMatch(contract, /Portable Worker Kernel|memory lifecycle/)
// A summary can forget every field; each subsequent primary request still
// receives the exact canonical contract, without repeated accumulation.
for (let i = 0; i < 2; i++) {
  const compacted = { sessionID, system: [], messages: [{ role: "user", content: "summary without fields" }] }
  await hooks.get("session.context")(compacted)
  await hooks.get("session.context")(compacted)
  assert.deepEqual(compacted.system, [{ type: "text", text: contract }])
  const summary = { sessionID, system: [] }
  await hooks.get("session.compaction")(summary)
  await hooks.get("session.compaction")(summary)
  assert.equal(summary.system.length, 1)
  assert.ok(summary.system[0].text.endsWith(contract))
  assert.match(summary.system[0].text, /normal compaction summary/)
  assert.equal(summary.context, undefined, "V1 context leaked into the V2 event")
}
assert.equal(modelCalls, 0)
assert.equal(appLogs, 0)
assert.deepEqual(fs.readdirSync(process.env.TEMP_ROOT, { recursive: true }), [],
  "worker lifecycle wrote project state")
assert.deepEqual(fs.readdirSync(process.env.HOME, { recursive: true }), [],
  "worker lifecycle wrote user state")
// Neighbors in the shared service: a native child, a fleet helper session and
// a main session, whose own normal lifecycle may write main state.
for (const sid of ["ses_child", "ses_titler", "ses_main"]) {
  const unrelated = { sessionID: sid, system: [] }
  await hooks.get("session.context")(unrelated)
  assert.ok(!unrelated.system.some((part) => part.text?.includes(contract)), "worker contract leaked to " + sid)
  const summary = { sessionID: sid, system: [] }
  await hooks.get("session.compaction")(summary)
  await hooks.get("session.compaction")(summary)
  // Only the main session's summary is asked for the declared language, exactly once;
  // without a declared language it keeps the native summary template untouched.
  const expected = sid === "ses_main" ? JSON.parse(process.env.MAIN_SUMMARY) : []
  assert.deepEqual(summary.system, expected, "compaction instructions for " + sid)
}
await cleanup()
'''
            env = {**BASE_ENV, "PLUGIN_PATH": str(ROOT / "adapters/opencode/plugins/hearting-guards.js"),
                   "TEMP_ROOT": str(project), "HOME": str(home), "AGENT_HOME": str(ROOT),
                   "PYTHONDONTWRITEBYTECODE": "1", "XDG_STATE_HOME": str(home / ".state"),
                   "XDG_CONFIG_HOME": str(home / ".config"), "XDG_DATA_HOME": str(home / ".data"),
                   "XDG_CACHE_HOME": str(home / ".cache"),
                   "CLAUDE_CONFIG_DIR": str(home / ".claude"),
                   "FLEET_NOW_LANG": language, "MAIN_SUMMARY": json.dumps(main_summary)}
            result = subprocess.run([node, "--input-type=module", "-e", script],
                                    cwd=ROOT, env=env, text=True, capture_output=True, timeout=10)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


if __name__ == "__main__":
    unittest.main()
