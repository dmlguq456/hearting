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
        self.assertIn('command("recipients", sid)', source)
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
  prompt: async () => {
    writes++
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
                     "quoted-dispatch-marker", "compact-resume", "compact-busy", "compact-blocked"):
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
                    else:
                        self.assertEqual(row["state"], "unverified")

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

    def test_v2_registers_guards_and_worker_hooks_are_silent(self):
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
  // Main V2 compaction keeps the native summary template untouched.
  assert.deepEqual(summary.system, [], "compaction instructions leaked to " + sid)
}
await cleanup()
'''
            env = {**BASE_ENV, "PLUGIN_PATH": str(ROOT / "adapters/opencode/plugins/hearting-guards.js"),
                   "TEMP_ROOT": str(project), "HOME": str(home), "AGENT_HOME": str(ROOT),
                   "PYTHONDONTWRITEBYTECODE": "1", "XDG_STATE_HOME": str(home / ".state"),
                   "XDG_CONFIG_HOME": str(home / ".config"), "XDG_DATA_HOME": str(home / ".data"),
                   "XDG_CACHE_HOME": str(home / ".cache")}
            result = subprocess.run([node, "--input-type=module", "-e", script],
                                    cwd=ROOT, env=env, text=True, capture_output=True, timeout=10)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)



class RestartedV2InstanceTest(unittest.TestCase):
    """An install restarts the OpenCode 2 plugin: the new instance has seen no event of a
    session that was already resting, and still delivers its waiting peer message."""

    def test_a_restarted_v2_instance_tries_a_resting_recipient_once_per_new_message(self):
        node = shutil.which("node")
        self.assertIsNotNone(node, "node is required for behavioral carrier checks")
        script = r"""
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
const setup = new Function('ctx', 'path', 'readdirSync', 'readFileSync', 'realpathSync', 'createHash',
  'setInterval', 'isWorkerSession', 'pendingPeerDelivery', 'pendingPeerSpawn', 'statSync', 'openSync', 'readSync', 'closeSync', `
   const constants = {O_RDONLY: 0, O_NOFOLLOW: 0, O_NONBLOCK: 0}, v2WorkerSessions = new Set()
   const sessionInfoById = new Map(), v2SessionInfo = new Map();
   const carrierCommand = async () => null, baseDir = () => ctx.directory;
   ${extract('const CARRIER_ENV =', '// One bounded sweep step')}
   ${extract('function createCompletionCarrier(ctx)', '// Session card / tidy notice')}
   return {carrier: createCompletionCarrier(ctx), workers: v2WorkerSessions,
     foreign: id => { if (!v2ForeignSessions.has(ctx)) v2ForeignSessions.set(ctx, new Set()); v2ForeignSessions.get(ctx).add(id) },
     child: id => v2SessionInfo.set(id, {parentID: 'P'})}`)

const folder = {mtime: 100, files: new Map()}
const reads = {readdir: 0, body: 0}
const addFile = (name, to = 'opencode', from = 'codex') => { folder.files.set(name, JSON.stringify({state: 'pending', from: {harness: from}, to: {harness: to}})); folder.mtime++ }
const inFolder = dir => dir === '/fx/pending'
const outcome = {W: 'not-idle:busy', F: 'not-root-session'}
const tried = []
let listing = {}, spawns = 0, now = 1000, failList = false, cut = false, listArgs = [], duringList = null, folderAtList = null, holdList = null
Date.now = () => now
const keyOf = refs => refs.join(',')
const make = nativeHost => {
  let tick = null
  const api = setup({directory: '/fx', nativeHost, client: {session: {promptAsync: async () => ({})},
      app: {log: async () => {}}}}, path,
    dir => { if (inFolder(dir)) { reads.readdir++; return [...folder.files.keys()] } return fs.readdirSync(dir) },
    (file, ...rest) => fs.readFileSync(file, ...rest),
    fs.realpathSync, createHash,
    fn => { tick = fn; return {unref() {}} }, () => false,
    // The real delivery marks another directory's session from its native root check.
    async (_ctx, id) => {
      tried.push(id)
      if (outcome[id] === 'not-root-session') api.foreign(id)
      const value = Array.isArray(outcome[id]) ? (outcome[id].length > 1 ? outcome[id].shift() : outcome[id][0]) : outcome[id]
      return value || 'processed'
    },
    // The helper's answer: the sessions whose key is not skipped, as `peer-message.py pending --recipients`.
    async (sid, options) => {
      assert.equal(sid, null); assert.equal(options[0], '--recipients'); spawns++
      if (failList) return {code: 1, out: ''}
      const known = new Map()
      for (let i = 1; i < options.length; i += 2) {
        assert.equal(options[i], '--skip-session')
        const [id, key = ''] = options[i + 1].split(/:(.*)/s)
        known.set(id, key)
      }
      listArgs = [...known]
      const at = String(folder.mtime)
      if (duringList) { duringList(); duringList = null }
      if (holdList) { const held = holdList; holdList = null; await held }
      return {code: 0, out: JSON.stringify({directory: '/fx/pending', mtime_ns: folderAtList === null ? at : folderAtList, truncated: cut,
        sessions: Object.fromEntries(Object.entries(listing).filter(([id, refs]) => !known.has(id) || (known.get(id) && known.get(id) !== keyOf(refs))).map(([id, refs]) => [id, keyOf(refs)])),
        gone: [...known].filter(([id, key]) => key && !(id in listing)).map(([id]) => id)})}
    },
    (file, options) => { assert(inFolder(file)); assert.equal(options.bigint, true); return {mtimeNs: BigInt(folder.mtime)} },
    file => path.basename(file),
    (name, buffer) => buffer.write(folder.files.get(name) ?? '', 0, 'utf8') + (reads.body++, 0),
    () => {})
  return {api, tick: () => tick}
}
const drain = async () => { for (let i = 0; i < 50; i++) await new Promise(resolve => setImmediate(resolve)) }
const count = id => tried.filter(value => value === id).length
assert.equal(make(undefined).tick(), null, 'an OpenCode 1 instance still arms on its first env()')
const {api, tick} = make('v2')
assert.equal(typeof tick(), 'function', 'the OpenCode 2 instance did not arm its timer at start')
const run = async (times = 1) => { for (let i = 0; i < times; i++) { now += 5000; tick()(); await drain() } }
// A resting session this instance never saw an event of is tried at the first look, which
// lists once whatever the folder holds.
addFile('m0.json', 'codex'); listing = {B: ['b1']}
await run()
assert.deepEqual(tried, ['B'])
assert.equal(spawns, 1)
// After it the folder names are the baseline: an unchanged folder, a changed time with no new
// name, a new message of another harness (also one only the sender of which is OpenCode), and
// only lock or hidden files each spawn nothing.
await run(4)
folder.mtime++; await run()
addFile('m1.json', 'codex'); await run()
addFile('m1b.json', 'codex', 'opencode'); await run()
folder.files.set('.lock-m1', 'opencode'); folder.files.set('.m2.json', JSON.stringify({to: {harness: 'opencode'}})); folder.mtime++; await run()
assert.equal(spawns, 1, 'a folder change without a new message to OpenCode spawned the listing helper')
assert.deepEqual(tried, ['B'])
// An unchanged folder time reads no names and no file at all.
const readsBefore = {...reads}
await run(5)
assert.deepEqual(reads, readsBefore, 'a folder time that did not move still read the folder')
// A busy session is tried once however often the folder changes, and again for a new message.
listing = {B: ['b1'], W: ['w1']}
addFile('m3.json'); await run()
assert.equal(spawns, 2)
for (let i = 0; i < 4; i++) { addFile(`x${i}.json`, 'codex'); await run() }
assert.equal(spawns, 2)
assert.equal(count('W'), 1)
assert.equal(count('B'), 1)
listing = {B: ['b1'], W: ['w2', 'w1']}; addFile('m4.json'); await run()
assert.equal(spawns, 3)
assert(listArgs.some(([id, key]) => id === 'B' && key === 'b1') && listArgs.some(([id, key]) => id === 'W' && key === 'w1'), 'tried sessions were not named with their keys')
assert.equal(count('W'), 2)
// A session whose status says it is working is left to its own idle event.
api.carrier.status('K', 'working'); listing = {K: ['k1']}; addFile('m5.json'); await run()
assert.equal(count('K'), 0)
// Another directory's session is asked once; a child and a worker session never, and none of
// them is asked for again by the helper (the list leaves them out).
api.child('C'); api.workers.add('R'); listing = {F: ['f1'], C: ['c1'], R: ['r1']}; addFile('m6.json'); await run()
listing = {F: ['f2', 'f1'], C: ['c2', 'c1'], R: ['r2']}; addFile('m7.json'); await run()
assert.equal(count('F'), 1)
assert.equal(count('C'), 0)
assert.equal(count('R'), 0)
const foreignArgs = listArgs.filter(([, key]) => key === '').map(([id]) => id).sort()
assert.deepEqual(foreignArgs, ['C', 'F', 'R'], 'the helper was not told the confirmed exclusions')
// A transient failure is tried again on the next tick with no listing; a finished attempt never.
const transient = ['native-api-unavailable', 'pending-read-unavailable', 'history-unavailable', 'claim-unavailable',
  'claim-mismatch', 'delivery-error', 'inactive-session', 'root-unconfirmed', 'wait-unavailable', 'origin-unavailable',
  'claim-held', 'write-not-started', 'disposed']
const finished = ['processed', 'no-pending-rows', 'not-root-session', 'root-or-status-blocked', 'not-idle:busy']
listing = {}
for (const value of transient) { outcome[`t-${value}`] = [value, 'processed']; listing[`t-${value}`] = ['r1'] }
for (const value of finished) { outcome[`f-${value}`] = [value]; listing[`f-${value}`] = ['r1'] }
const before = spawns
addFile('m8.json'); await run(3)
assert.equal(spawns, before + 1, 'a retry listed the folder again')
for (const value of transient) assert.equal(count(`t-${value}`), 2, `${value} was not tried again once`)
for (const value of finished) assert.equal(count(`f-${value}`), 1, `${value} ended the attempt but was tried again`)
// The retry stops at CARRIER_ROOTS_RETRY_MS and stays stopped until a new message.
outcome.L = ['delivery-error']; listing = {L: ['l1']}; addFile('m9.json'); await run()
for (let i = 0; i < 20; i++) await run()
const limited = count('L')
assert(limited >= 12 && limited <= 14, `retry count ${limited}`)
await run(3); assert.equal(count('L'), limited)
listing = {L: ['l2', 'l1']}; addFile('m10.json'); await run()
assert.equal(count('L'), limited + 1)
// Other sessions' new messages neither renew a retry's sixty seconds nor drop it.
outcome.M = ['delivery-error']; listing = {M: ['m1']}; addFile('m11.json'); await run()
for (let i = 0; i < 18; i++) { listing = {M: ['m1'], [`O${i}`]: ['o']}; addFile(`o${i}.json`); await run() }
assert(count('M') >= 12 && count('M') <= 14, `a target's retry was renewed by other sessions: ${count('M')}`)
// A new message to the target (a ref older than the others too) is a new key and starts again.
const stopped = count('M')
listing = {M: ['m0', 'm1']}; addFile('m12.json'); await run()
assert.equal(count('M'), stopped + 1)
// A retry in progress is not dropped by a list it is not in, even a cut-short one.
outcome.P = ['history-unavailable', 'history-unavailable', 'processed']; listing = {P: ['p1']}; addFile('m13.json'); await run()
listing = {P: ['p1'], Q1: ['q'], Q2: ['q']}; cut = true; addFile('m14.json'); await run()
cut = false; await run()
assert(count('P') >= 3, 'a list that left the retrying session out dropped its retry')
// A retry the helper reports gone (no pending row left in the whole folder) stops.
outcome.G = ['delivery-error']; listing = {G: ['g1']}; addFile('m15.json'); await run()
const gone = count('G'); listing = {}; addFile('m16.json'); await run(3)
assert.equal(count('G'), gone, 'a session with no pending row left was still retried')
// A list cut short with something new in it is followed by another, with no new message.
listing = {X1: ['x'], X2: ['x']}; cut = true; addFile('m17.json'); await run()
const cutSpawns = spawns
listing = {X1: ['x'], X2: ['x'], X3: ['x']}; await run()
assert.equal(spawns, cutSpawns + 1, 'a cut-short list was not continued')
assert.equal(count('X3'), 1)
cut = false; await run(2)
assert.equal(spawns, cutSpawns + 2, 'a list that was no longer cut short was repeated')
// A listing that failed is asked again next tick: the new message is not marked as seen.
failList = true; listing = {Z: ['z1']}; addFile('m18.json'); await run()
const asked = spawns
failList = false; await run()
assert.equal(spawns, asked + 1)
assert.equal(count('Z'), 1)
// A message posted while a list runs: the folder time moved since the helper read it, so the
// names read afterwards are not its names, and the next tick lists again with no new message.
const mark = spawns
listing = {Y1: ['y']}; duringList = () => { addFile('late.json') }; addFile('m19.json'); await run()
assert.equal(spawns, mark + 1)
listing = {Y1: ['y'], Y2: ['y']}
await run()
assert.equal(spawns, mark + 2, 'the first list did not stand for a folder that changed while it ran')
assert.equal(count('Y2'), 1)
await run(3); assert.equal(spawns, mark + 2)
// The same for an instance's very first list, which has no look from before it: a message
// posted while it runs is found by the next tick, and a stable folder lists once.
{
  const second = make('v2')
  const next = async () => { now += 5000; second.tick()(); await drain() }
  listing = {}; addFile('first-a.json'); duringList = () => { addFile('first-late.json') }
  const base = spawns
  await next()
  assert.equal(spawns, base + 1)
  listing = {Y3: ['y']}
  await next()
  assert.equal(spawns, base + 2, 'the first list did not stand for a folder that changed while it ran')
  assert.equal(count('Y3'), 1)
  await next(); await next(); assert.equal(spawns, base + 2, 'a stable folder listed again')
  second.api.carrier.dispose(true)
}
// An instance disposed while its list runs tries nothing when the list returns.
listing = {D1: ['d']}; addFile('m20.json')
let release; holdList = new Promise(resolve => { release = resolve })
await run()
api.carrier.dispose(true); release(); await drain()
assert.equal(count('D1'), 0, 'a disposed instance tried a session')
console.log(JSON.stringify({tried: tried.length, spawns}))
"""
        result = subprocess.run([node, "--input-type=module", "-e", script], cwd=ROOT, env=dict(
            BASE_ENV, PLUGIN_PATH=str(ROOT / "adapters/opencode/plugins/hearting-guards.js")),
            capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def run_two_instances(self, *, claimed_elsewhere=False):
        """Two plugin instances (separate module loads, as after a restart) of one directory
        find the same waiting message; the real `peer-message.py` claim decides who sends."""
        node = shutil.which("node")
        self.assertIsNotNone(node, "node is required for the native plugin harness")
        spec = importlib.util.spec_from_file_location("opencode_idle_peer", ROOT / "utilities/peer-message.py")
        peer = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(peer)
        script = r"""
import assert from 'node:assert/strict'
import { pathToFileURL } from 'node:url'
const ticks = []
globalThis.setInterval = fn => { ticks.push(fn); return { unref() {} } }
const sid = process.env.TARGET_SID
const sent = [], waiting = []
let released = false
const nativeResponse = data => ({ data, response: { ok: true, status: 200 } })
const session = {
  get: async () => nativeResponse({ id: sid, projectID: 'fixture', title: 'fixture',
    location: { directory: process.cwd() }, time: { created: 1, updated: 1 } }),
  // Neither instance passes its idle check before both listed the row as pending.
  wait: () => new Promise(resolve => {
    waiting.push(resolve)
    if (waiting.length >= 2) { released = true; waiting.splice(0).forEach(go => go()) }
  }),
  messages: async () => nativeResponse(sent.map((text, index) => ({ info: { id: `msg_${index}`,
    sessionID: sid, role: 'user', time: { created: Date.now() } }, parts: [{ type: 'text', text }] }))),
  promptAsync: async request => { sent.push(request.body.parts[0].text); return { response: { ok: true, status: 204 } } },
}
const instances = []
for (const tag of ['a', 'b']) {
  const { AgentHarnessGuards } = await import(pathToFileURL(process.env.PLUGIN_PATH).href + '?' + tag)
  instances.push(await AgentHarnessGuards({ directory: process.cwd(), nativeHost: 'v2',
    client: { session, app: { log: async () => {} } } }, { initialize: false }))
}
assert.equal(ticks.length, 2, 'each instance arms its timer at start')
for (const tick of ticks) tick()
for (let i = 0; i < 150 && !released; i++) await new Promise(resolve => setTimeout(resolve, 100))
assert(released, 'the two instances did not both reach the idle check')
await new Promise(resolve => setTimeout(resolve, 4000))   // room for a second send, were one made
for (const hooks of instances) hooks.dispose?.({ silent: true })
console.log(JSON.stringify({ sent: sent.length }))
"""
        with ExitStack() as stack:
            root = Path(fixture_tempdir(stack))
            sid = "ses_idleholdfixture"
            recipient = {"harness": "opencode", "session_id": sid}
            (root / "harness" / "dispatch").mkdir(parents=True)
            (root / "harness" / "dispatch" / "jobs.log").touch()
            state = {"HOME": str(root / "home"), "XDG_STATE_HOME": str(root / "state"),
                     "XDG_CONFIG_HOME": str(root / "config"), "XDG_DATA_HOME": str(root / "data"),
                     "XDG_CACHE_HOME": str(root / "cache"), "AGENT_PEER_LEDGER_ROOT": str(root / "peer"),
                     "HARNESS_STATE_ROOT": str(root / "harness"),
                     "AGENT_DISPATCH_JOBS": str(root / "harness" / "dispatch" / "jobs.log"),
                     "AGENT_RUNTIME_ROOT": str(root / "runtime")}
            with mock.patch.dict(os.environ, state):
                _text, ref = peer.prepare_peer_message("[report] idle hold fixture", {
                    "harness": "codex", "session_id": "sender"}, recipient, defer=True)
                if claimed_elsewhere:
                    # The session shell's courier holds the claim from its own live process.
                    holder = subprocess.Popen(["sleep", "60"])
                    stack.callback(holder.wait)
                    stack.callback(holder.kill)
                    from dispatch_contract import process_start_ticks
                    self.assertTrue(peer.reserve_pending_herdr(ref, recipient, claimant={
                        "pid": holder.pid, "start": process_start_ticks(holder.pid)}))
                run = subprocess.run([node, "--input-type=module", "-e", script], cwd=root, env={
                    **BASE_ENV, **state, "AGENT_HOME": str(ROOT), "TARGET_SID": sid,
                    "PLUGIN_PATH": str(ROOT / "adapters/opencode/plugins/hearting-guards.js"),
                    "PYTHONDONTWRITEBYTECODE": "1"}, text=True, capture_output=True, timeout=40)
                self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
                return json.loads(run.stdout.strip().splitlines()[-1])["sent"], peer._read_pending(ref)

    def test_two_v2_instances_that_find_one_waiting_message_send_it_once(self):
        sent, row = self.run_two_instances()
        self.assertEqual(sent, 1)
        self.assertIn(row["state"], {"queued", "unverified"})

    def test_a_message_the_shell_courier_holds_is_not_sent_by_a_restarted_instance(self):
        sent, row = self.run_two_instances(claimed_elsewhere=True)
        self.assertEqual(sent, 0)
        self.assertEqual(row["state"], "pending")


SCENARIO_HELPER = r"""
import importlib.util, json, sys
from pathlib import Path
root = Path(sys.argv[1]); sys.path.insert(0, str(root / "utilities"))
spec = importlib.util.spec_from_file_location("peer_fixture", root / "utilities/peer-message.py")
peer = importlib.util.module_from_spec(spec); spec.loader.exec_module(peer)
cmd, args = sys.argv[2], sys.argv[3:]
recipient = lambda sid: {"harness": "opencode", "session_id": sid}
if cmd == "post":
    refs = []
    for sid, text, created in json.loads(args[0]):
        _text, ref = peer.prepare_peer_message(text, {"harness": "codex", "session_id": "sender"}, recipient(sid), defer=True)
        if created:
            peer._save_pending(dict(peer._read_pending(ref), created=created))
        refs.append(ref)
    print(json.dumps(refs))
elif cmd == "row":
    print(json.dumps(peer._read_pending(args[0])))
elif cmd == "hold":
    from dispatch_contract import process_start_ticks
    ref, sid, pid = args
    print(json.dumps(bool(peer.reserve_pending_herdr(ref, recipient(sid), claimant={
        "pid": int(pid), "start": process_start_ticks(int(pid))}))))
elif cmd == "release":
    print(json.dumps(bool(peer.release_pending_herdr_claim(peer._read_pending(args[0])))))
elif cmd == "finish":
    row = peer._read_pending(args[0])
    peer._save_pending(dict(row, state="queued", rpc_claim=None, receipt="fixture-completed", actual_message_id="msg_other"))
"""

# `python3` on the plugin's PATH: logs each call, and fails or holds the one the case names.
SCENARIO_SHIM = r"""#!/bin/sh
echo "$*" >> "$SHIM_LOG"
case " $* " in
  *" --begin-write "*) if [ -e "$FAIL_BEGIN" ]; then rm -f "$FAIL_BEGIN"; exit 1; fi ;;
  *" --recipients "*)
    if [ -e "$HOLD_LIST" ] && [ ! -e "$HELD_ONCE" ]; then
      : > "$HELD_ONCE"; out=$("$REAL_PYTHON" "$@")
      while [ -e "$HOLD_LIST" ]; do sleep 0.05; done
      printf '%s' "$out"; exit 0
    fi ;;
  *" --reserve "*|*" --queued "*|*" --received "*|*" --release-reservation "*) ;;
  *" pending "*) if [ -e "$FAIL_READ" ]; then rm -f "$FAIL_READ"; exit 1; fi ;;
esac
exec "$REAL_PYTHON" "$@"
"""

SCENARIO_PRELUDE = r"""
import assert from 'node:assert/strict'
import fs from 'node:fs'
import { execFileSync } from 'node:child_process'
import { pathToFileURL } from 'node:url'
const env = process.env
const ticks = []
globalThis.setInterval = fn => { ticks.push(fn); return { unref() {} } }
const realNow = Date.now.bind(Date), clock = { off: 0 }
Date.now = () => realNow() + clock.off
const sleep = ms => new Promise(resolve => setTimeout(resolve, ms))
const helper = (...args) => execFileSync(env.REAL_PYTHON, [env.HELPER, env.AGENT_HOME, ...args], { encoding: 'utf8', env }).trim()
const post = (...specs) => JSON.parse(helper('post', JSON.stringify(specs.map(([sid, text, created]) => [sid, text || 'fixture', created || null]))))
const rowOf = ref => JSON.parse(helper('row', ref))
const log = () => fs.existsSync(env.SHIM_LOG) ? fs.readFileSync(env.SHIM_LOG, 'utf8').split('\n').filter(Boolean) : []
const calls = needle => log().filter(line => line.includes('peer-message.py') && line.includes(needle)).length
const flag = name => { fs.writeFileSync(env[name], ''); return () => fs.rmSync(env[name], { force: true }) }
const makeWorld = (directory = process.cwd()) => {
  const w = { directory, info: {}, getCalls: {}, waitCalls: {}, prompts: [], sent: {}, hooks: {} }
  w.get = async sid => {
    w.getCalls[sid] = (w.getCalls[sid] || 0) + 1
    if (w.hooks.get) await w.hooks.get(sid)
    const info = typeof w.info[sid] === 'function' ? w.info[sid](w.getCalls[sid]) : w.info[sid]
    return info ?? { id: sid, projectID: 'p', title: 'Session', time: { created: 1, updated: 1 }, location: { directory: w.directory } }
  }
  w.wait = async sid => { w.waitCalls[sid] = (w.waitCalls[sid] || 0) + 1; if (w.hooks.wait) await w.hooks.wait(sid) }
  w.context = async sid => { if (w.hooks.context) await w.hooks.context(sid); return w.sent[sid] || [] }
  w.prompt = async (sid, text) => {
    if (w.hooks.prompt) await w.hooks.prompt(sid)
    w.prompts.push([sid, text])
    ;(w.sent[sid] ||= []).push({ type: 'user', id: 'msg_' + w.prompts.length, text, time: { created: Date.now() } })
  }
  return w
}
const start = async (w, tag = 'a') => {
  const mod = (await import(pathToFileURL(env.PLUGIN_PATH).href + '?' + tag)).default
  const queue = [], waiting = []
  const emit = event => { queue.push(event); waiting.splice(0).forEach(go => go()) }
  const noop = { hook: async () => {} }
  const ctx = { location: { directory: w.directory }, tool: noop, shell: noop, permission: noop,
    session: { hook: async () => {}, get: ({ sessionID }) => w.get(sessionID), wait: ({ sessionID }) => w.wait(sessionID),
      context: ({ sessionID }) => w.context(sessionID), prompt: ({ sessionID, text }) => w.prompt(sessionID, text) },
    event: { subscribe: async function* ({ signal }) {
      while (!signal.aborted) {
        if (queue.length) { yield queue.shift(); continue }
        await new Promise(resolve => { waiting.push(resolve); signal.addEventListener('abort', resolve, { once: true }) })
      } } } }
  const before = ticks.length
  const cleanup = await mod.setup(ctx)
  assert.equal(ticks.length, before + 1, 'the instance arms one timer at start')
  const tick = ticks[before]
  return { emit, cleanup, tick: () => tick() }
}
const quiet = async (...worlds) => {
  let last = '', still = 0
  for (let i = 0; i < 100 && still < 3; i++) {
    await sleep(300)
    const now = JSON.stringify([log().length, worlds.map(w => [w.prompts.length, w.getCalls, w.waitCalls])])
    still = now === last ? still + 1 : 0; last = now
  }
}
const step = async (instance, ...worlds) => { instance.tick(); await sleep(50); await quiet(...worlds) }
const until = async (check, what) => { for (let i = 0; i < 200; i++) { if (check()) return; await sleep(50) } assert.fail('timed out: ' + what) }
const done = out => console.log(JSON.stringify(out))
"""


class ResumedV2DeliveryTest(unittest.TestCase):
    """The real plugin (`setup`) with the real `peer-message.py`, as an install restarted it:
    each case is one order of events the review of PR 2006 found to send wrongly or to stall."""

    def run_scenario(self, body, *, timeout=150):
        node = shutil.which("node")
        self.assertIsNotNone(node, "node is required for the native plugin harness")
        with ExitStack() as stack:
            root = Path(fixture_tempdir(stack))
            (root / "harness" / "dispatch").mkdir(parents=True)
            (root / "harness" / "dispatch" / "jobs.log").touch()
            (root / "bin").mkdir()
            (root / "bin" / "python3").write_text(SCENARIO_SHIM)
            (root / "bin" / "python3").chmod(0o755)
            (root / "helper.py").write_text(SCENARIO_HELPER)
            env = {**BASE_ENV, "HOME": str(root / "home"), "XDG_STATE_HOME": str(root / "state"),
                   "XDG_CONFIG_HOME": str(root / "config"), "XDG_DATA_HOME": str(root / "data"),
                   "XDG_CACHE_HOME": str(root / "cache"), "AGENT_PEER_LEDGER_ROOT": str(root / "peer"),
                   "HARNESS_STATE_ROOT": str(root / "harness"),
                   "AGENT_DISPATCH_JOBS": str(root / "harness" / "dispatch" / "jobs.log"),
                   "AGENT_RUNTIME_ROOT": str(root / "runtime"), "AGENT_HOME": str(ROOT),
                   "PATH": f"{root / 'bin'}{os.pathsep}{os.environ['PATH']}", "REAL_PYTHON": sys.executable,
                   "HELPER": str(root / "helper.py"), "SHIM_LOG": str(root / "shim.log"),
                   "FAIL_BEGIN": str(root / "fail-begin"), "HOLD_LIST": str(root / "hold-list"),
                   "HELD_ONCE": str(root / "held-once"), "FAIL_READ": str(root / "fail-read"),
                   "PLUGIN_PATH": str(ROOT / "adapters/opencode/plugins/hearting-guards.js"),
                   "PYTHONDONTWRITEBYTECODE": "1"}
            (root / "scenario.mjs").write_text(SCENARIO_PRELUDE + body)
            run = subprocess.run([node, str(root / "scenario.mjs")], cwd=root, env=env,
                                 text=True, capture_output=True, timeout=timeout)
            self.assertEqual(run.returncode, 0, run.stdout[-3000:] + run.stderr[-3000:])
            return json.loads(run.stdout.strip().splitlines()[-1])

    def test_a_turn_that_starts_or_asks_after_the_idle_wait_is_not_sent_to(self):
        # The wait said idle; before the history answers the user starts a turn, or the
        # session opens a form: nothing may reserve or send (PRD R12). The control is sent.
        out = self.run_scenario(r"""
const w = makeWorld()
const [busy, asking, free] = post(['ses_afterwaitbusy'], ['ses_afterwaitform'], ['ses_afterwaitfree'])
const gates = {}                                          // each wait is held until its event was seen
w.hooks.wait = sid => sid === 'ses_afterwaitfree' ? undefined : new Promise(resolve => { gates[sid] = resolve })
const events = { ses_afterwaitbusy: sid => ({ type: 'session.execution.started', data: { sessionID: sid } }),
  ses_afterwaitform: sid => ({ type: 'form.created', data: { sessionID: sid, form: { id: 'form_1' } } }) }
const a = await start(w)
a.tick()
for (let n = 0; n < 2; n++) {
  await until(() => Object.keys(gates).length > n, 'a held wait')
  const sid = Object.keys(gates)[n]
  a.emit(events[sid](sid)); await sleep(500)
  gates[sid]()
}
await quiet(w)
done({ prompts: w.prompts.map(p => p[0]).sort(), reserves: calls('--reserve'), rows: [busy, asking, free].map(r => rowOf(r).state),
  claims: [busy, asking].map(r => rowOf(r).rpc_claim) })
await a.cleanup()
""")
        self.assertEqual(out["prompts"], ["ses_afterwaitfree"], out)
        self.assertEqual(out["rows"][:2], ["pending", "pending"], out)
        self.assertEqual(out["claims"], [None, None], out)

    def test_an_instance_disposed_while_listing_or_waiting_starts_nothing(self):
        out = self.run_scenario(r"""
const [sid] = ['ses_disposedlisting']
const [ref] = post([sid])
const wa = makeWorld(), wb = makeWorld()
const release = flag('HOLD_LIST')                       // the listing helper holds its answer
const a = await start(wa, 'old')
a.tick()
await until(() => calls('--recipients') === 1, 'the old listing')
await a.cleanup()                                        // reload: the old instance is disposed
const b = await start(wb, 'new')
b.tick()
await sleep(300); release()                              // the old listing now answers
await quiet(wa, wb)
const afterListing = { oldGets: wa.getCalls[sid] || 0, oldWaits: wa.waitCalls[sid] || 0, oldPrompts: wa.prompts.length,
  newPrompts: wb.prompts.length, reserves: calls('--reserve'), state: rowOf(ref).state }
// Disposed while the idle wait is open: no reservation follows.
const [ref2] = post(['ses_disposedwaiting'])
const wc = makeWorld(); let wake
wc.hooks.wait = () => new Promise(resolve => { wake = resolve })
const c = await start(wc, 'third')
c.tick()
await until(() => wc.waitCalls.ses_disposedwaiting, 'the wait')
await c.cleanup(); const before = calls('--reserve'); wake()
await quiet(wc)
const afterWait = { reserves: calls('--reserve') - before, prompts: wc.prompts.length, row: rowOf(ref2) }
// Disposed after the write began: the exact receipt is still taken.
const [ref3] = post(['ses_disposedsent'])
const wd = makeWorld(); let release3
wd.hooks.prompt = () => new Promise(resolve => { release3 = resolve })
const d = await start(wd, 'fourth')
d.tick()
await until(() => calls('--begin-write') >= 1 && release3, 'the write')
await d.cleanup(); release3()
await quiet(wd)
done({ afterListing, afterWait: { reserves: afterWait.reserves, prompts: afterWait.prompts, state: afterWait.row.state, claim: afterWait.row.rpc_claim ?? null },
  started: { prompts: wd.prompts.length, state: rowOf(ref3).state } })
await b.cleanup()
""")
        self.assertEqual(out["afterListing"], {"oldGets": 0, "oldWaits": 0, "oldPrompts": 0, "newPrompts": 1,
                                               "reserves": 1, "state": out["afterListing"]["state"]})
        self.assertIn(out["afterListing"]["state"], {"queued", "unverified"})
        self.assertEqual(out["afterWait"], {"reserves": 0, "prompts": 0, "state": "pending", "claim": None})
        self.assertEqual(out["started"], {"prompts": 1, "state": "queued"})

    def test_a_worker_a_child_and_a_root_in_one_list_only_the_root_is_sent_to(self):
        out = self.run_scenario(r"""
const w = makeWorld()
const root = { id: 'x', projectID: 'p', title: 'Session', time: { created: 1, updated: 1 }, location: { directory: w.directory } }
const sids = { root: 'ses_normalroot', fresh: 'ses_workerunseen', known: 'ses_workerclassified', child: 'ses_nativechild' }
w.info[sids.fresh] = { ...root, id: sids.fresh, title: 'hearting-worker-att-fixture' }
w.info[sids.child] = { ...root, id: sids.child, parentID: 'ses_normalroot' }
// Classified from its own event, as the event path does; later reads of it look ordinary.
w.info[sids.known] = n => ({ ...root, id: sids.known, title: n === 1 ? 'hearting-worker-att-known' : 'Session' })
const a = await start(w)
a.emit({ type: 'session.execution.started', data: { sessionID: sids.known } })
await until(() => w.getCalls[sids.known] >= 1, 'the worker event')
await sleep(300)
post(...Object.values(sids).map(sid => [sid]))
a.tick()
await quiet(w)
done({ prompts: w.prompts.map(p => p[0]), waits: w.waitCalls })
await a.cleanup()
""")
        self.assertEqual(out["prompts"], ["ses_normalroot"], out)
        self.assertEqual(sorted(out["waits"]), ["ses_normalroot"], out)

    def test_dead_sessions_filling_the_list_do_not_hide_a_live_one_beyond_it(self):
        # 33 waiting sessions: the 32 newest are gone (their read fails), the oldest is a live
        # resting root. No new message comes: the listing goes on past the sessions it tried.
        out = self.run_scenario(r"""
const w = makeWorld()
const live = 'ses_liveoldest', dead = Array.from({ length: 32 }, (_, i) => `ses_dead${String(i).padStart(2, 'a')}`)
const base = realNow() / 1000 - 1000
post([live, 'old', base], ...dead.map((sid, i) => [sid, 'new', base + 10 + i]))
for (const sid of dead) w.info[sid] = { error: { name: 'NotFoundError' } }
const a = await start(w)
for (let i = 0; i < 4; i++) { clock.off += 5000; await step(a, w) }
done({ prompts: w.prompts.map(p => p[0]), listings: calls('--recipients') })
await a.cleanup()
""")
        self.assertEqual(out["prompts"], ["ses_liveoldest"], out)
        self.assertLessEqual(out["listings"], 4, out)

    def test_a_retry_in_progress_survives_a_list_it_is_not_in(self):
        out = self.run_scenario(r"""
const w = makeWorld()
const target = 'ses_retrytarget'
let broken = true
w.hooks.context = async sid => { if (sid === target && broken) throw new Error('history unavailable') }
post([target, 'waiting'])
const a = await start(w)
a.tick(); await sleep(50); await quiet(w)
const first = w.getCalls[target]
const dead = Array.from({ length: 32 }, (_, i) => `ses_newerdead${String(i).padStart(2, 'a')}`)
for (const sid of dead) w.info[sid] = { error: { name: 'NotFoundError' } }
post(...dead.map(sid => [sid, 'newer']))
clock.off += 5000; await step(a, w)
broken = false
clock.off += 5000; await step(a, w)
done({ first, prompts: w.prompts.map(p => p[0]).filter(sid => sid === target) })
await a.cleanup()
""")
        self.assertEqual(out["first"], 1, out)
        self.assertEqual(out["prompts"], [ "ses_retrytarget"], out)

    def test_a_late_older_message_of_a_session_with_sixteen_is_a_new_message(self):
        out = self.run_scenario(r"""
const w = makeWorld()
const sid = 'ses_manyrefs', base = realNow() / 1000 - 1000
w.hooks.wait = async () => { throw new Error('native-idle-timeout') }   // the session is busy: the attempt ends
post(...Array.from({ length: 16 }, (_, i) => [sid, `m${i}`, base + 100 + i]))
const a = await start(w)
a.tick(); await sleep(50); await quiet(w)
const first = w.getCalls[sid]
post([sid, 'older', base])
clock.off += 5000; await step(a, w)
done({ first, second: w.getCalls[sid] })
await a.cleanup()
""")
        self.assertEqual(out["first"], 1, out)
        self.assertEqual(out["second"], 2, out)

    def test_a_transient_failure_is_tried_again_and_not_taken_for_an_end(self):
        out = self.run_scenario(r"""
const results = {}
const retried = async (name, sid, arrange, directory) => {
  const w = makeWorld(directory)
  const [ref] = post([sid])
  const finish = arrange(w, sid)
  const a = await start(w, name)
  const mine = () => w.prompts.filter(p => p[0] === sid).length
  for (let i = 0; i < 4; i++) { clock.off += 5000; await step(a, w); if (mine()) break; finish?.(i) }
  results[name] = { prompts: mine(), state: rowOf(ref).state }
  await a.cleanup()
}
await retried('get', 'ses_getfailsonce', (w, sid) => { let n = 0; w.hooks.get = async s => { if (s === sid && n++ === 0) throw new Error('unavailable') } })
await retried('incomplete', 'ses_getincomplete', (w, sid) => { w.info[sid] = n => n === 1 ? { id: sid } : undefined })
await retried('wait', 'ses_waitfailsonce', (w, sid) => { let n = 0; w.hooks.wait = async s => { if (s === sid && n++ === 0) throw new Error('execution error') } })
await retried('begin', 'ses_beginfailsonce', () => { flag('FAIL_BEGIN') })
const later = process.cwd() + '/later'
await retried('origin', 'ses_originlater', (w, sid) => { w.directory = later; return i => { if (i === 0) fs.mkdirSync(later) } }, later)
done(results)
""")
        for name, got in out.items():
            self.assertEqual(got["prompts"], 1, (name, out))

    def test_busy_stays_an_end_and_a_wrong_directory_stays_an_end(self):
        out = self.run_scenario(r"""
const w = makeWorld()
w.hooks.wait = async () => { throw new Error('native-idle-timeout') }
const other = { id: 'ses_otherdir', projectID: 'p', title: 'x', time: { created: 1, updated: 1 }, location: { directory: '/tmp' } }
w.info.ses_otherdir = other
post(['ses_busyonly'], ['ses_otherdir'])
const a = await start(w)
for (let i = 0; i < 4; i++) { clock.off += 5000; await step(a, w) }
done({ gets: w.getCalls, waits: w.waitCalls, prompts: w.prompts.length })
await a.cleanup()
""")
        self.assertEqual(out["gets"], {"ses_busyonly": 1, "ses_otherdir": 1}, out)
        self.assertEqual(out["waits"], {"ses_busyonly": 1}, out)
        self.assertEqual(out["prompts"], 0)

    def test_a_message_posted_while_the_first_list_runs_is_found_by_the_next_tick(self):
        out = self.run_scenario(r"""
const w = makeWorld()
post(['ses_firstlisted'])
const release = flag('HOLD_LIST')                       // the helper has read the folder; its answer waits
const a = await start(w)
a.tick()
await until(() => calls('--recipients') === 1 && fs.existsSync(env.HELD_ONCE), 'the first listing')
await sleep(200)
post(['ses_postedduring'])                              // lands after the helper read, before the answer
release()
await quiet(w)
const early = w.prompts.map(p => p[0]).sort()
for (let i = 0; i < 3; i++) { clock.off += 5000; await step(a, w) }
done({ early, prompts: w.prompts.map(p => p[0]).sort(), listings: calls('--recipients') })
await a.cleanup()
""")
        self.assertEqual(out["early"], ["ses_firstlisted"], out)
        self.assertEqual(out["prompts"], ["ses_firstlisted", "ses_postedduring"], out)
        self.assertLessEqual(out["listings"], 2, out)

    def test_a_stable_folder_runs_the_listing_helper_once_and_a_new_folder_is_found(self):
        out = self.run_scenario(r"""
const w = makeWorld()
const a = await start(w)
// No pending folder yet: the listing sees nothing; the folder appears with a message later.
for (let i = 0; i < 3; i++) { clock.off += 5000; await step(a, w) }
const empty = calls('--recipients')
post(['ses_folderappears'])
clock.off += 5000; await step(a, w)
const after = calls('--recipients')
for (let i = 0; i < 3; i++) { clock.off += 5000; await step(a, w) }
done({ empty, after, settled: calls('--recipients'), prompts: w.prompts.map(p => p[0]) })
await a.cleanup()
""")
        self.assertEqual(out["empty"], 1, out)
        self.assertEqual(out["after"], 2, out)
        self.assertEqual(out["settled"], 2, out)
        self.assertEqual(out["prompts"], ["ses_folderappears"], out)

    def test_other_sessions_new_messages_do_not_renew_a_targets_sixty_seconds(self):
        out = self.run_scenario(r"""
const w = makeWorld()
const target = 'ses_alwaysunreadable'
w.hooks.context = async sid => { if (sid === target) throw new Error('history unavailable') }
post([target])
const a = await start(w)
for (let i = 0; i < 18; i++) { clock.off += 5000; post([`ses_other${String.fromCharCode(97 + i)}`]); await step(a, w) }
const stopped = w.getCalls[target]
post([target, 'a new message to the target'])
clock.off += 5000; await step(a, w)
done({ stopped, renewed: w.getCalls[target] })
await a.cleanup()
""", timeout=300)
        self.assertLessEqual(out["stopped"], 14, out)
        self.assertGreater(out["renewed"], out["stopped"], out)

    def test_a_live_claim_holder_is_waited_for_without_reserving_and_each_ending_is_met(self):
        out = self.run_scenario(r"""
import { spawn } from 'node:child_process'
const result = {}
const holderOf = () => spawn('sleep', ['120'], { stdio: 'ignore' })
const scenario = async (name, sid, act) => {
  const w = makeWorld()
  const [ref] = post([sid])
  const holder = holderOf()
  assert.equal(helper('hold', ref, sid, String(holder.pid)), 'true')
  const a = await start(w, name)
  const base = calls('--reserve'), reserves = () => calls('--reserve') - base
  for (let i = 0; i < 3; i++) { clock.off += 5000; await step(a, w) }
  const held = { reserves: reserves(), prompts: w.prompts.length }
  await act(ref, holder, sid)
  for (let i = 0; i < 3; i++) { clock.off += 5000; await step(a, w); if (w.prompts.length) break }
  result[name] = { held, prompts: w.prompts.length, state: rowOf(ref).state }
  holder.kill(); await a.cleanup()
}
await scenario('released', 'ses_ownerreleases', ref => helper('release', ref))
await scenario('finished', 'ses_ownerfinishes', ref => helper('finish', ref))
await scenario('exited', 'ses_ownerexits', async (_ref, holder) => { holder.kill(); await sleep(300) })
const w = makeWorld(); const sid = 'ses_readfailswhileheld'
const [ref] = post([sid]); const holder = holderOf(); helper('hold', ref, sid, String(holder.pid))
const a = await start(w, 'readfail'); flag('FAIL_READ')
for (let i = 0; i < 2; i++) { clock.off += 5000; await step(a, w) }
helper('release', ref)
for (let i = 0; i < 3; i++) { clock.off += 5000; await step(a, w); if (w.prompts.length) break }
result.readfail = { prompts: w.prompts.length }
holder.kill(); await a.cleanup()
done(result)
""", timeout=300)
        for name in ("released", "finished", "exited"):
            self.assertEqual(out[name]["held"], {"reserves": 0, "prompts": 0}, (name, out))
        self.assertEqual(out["released"]["prompts"], 1, out)
        self.assertEqual(out["exited"]["prompts"], 1, out)
        self.assertEqual(out["finished"]["prompts"], 0, out)
        self.assertEqual(out["finished"]["state"], "queued", out)
        self.assertEqual(out["readfail"]["prompts"], 1, out)


if __name__ == "__main__":
    unittest.main()
