"""The panel's steward button and its popup (12-07, panel supervision piece D).

The flag beside the session number on the panel's top border is the steward button (a dim ``⚐`` when the session supervises
nothing, a steward's blinking ``⚑``); a press opens a popup with this repository's open sessions and every target the
session holds, each with a check box; SAVE sends only what changed since the list was read, TURN OFF lets the role go, and
each row sent is told from the relation read again. The six tests are the piece's six acceptance points, in order.

Every session, marker and relation here is synthetic: the host's own code runs in a ``vm`` with recording stand-ins, the
backend's save runs against a recording stand-in for ``peer-steward``, and the list reader against stand-ins for Fleet's
readers over two throwaway Git repositories. No harness, Herdr, model or real state is touched.
"""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../../run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
import inspect
import io
import json
import re
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parents[3]
for _path in (str(ROOT / "tools"), str(ROOT / "utilities")):
    if _path not in sys.path:
        sys.path.insert(0, _path)

from fleet import session_panel  # noqa: E402
from fleet.collectors import herdr, steward as collector  # noqa: E402
import session_notice  # noqa: E402
import session_shell  # noqa: E402

HOST = ROOT / "utilities/session-shell/host.cjs"
VIEW = ROOT / "utilities/session-shell/panel-view.cjs"
ME, A, B, C, D = ("1111aaaa-0000-4000-8000-00000000000%d" % n for n in range(5))

# The host's own code (the steward popup, the panel's presses, opening a popup, the popup's keys) in a `vm` whose
# stand-ins record what it asks the backend (`asked`) and what it writes to the native (`written`).
FIXTURE = r"""
const fs=require('node:fs'),vm=require('node:vm'),assert=require('node:assert/strict');
const source=fs.readFileSync(process.argv[1],'utf8'),view=require(process.argv[2]),input=JSON.parse(process.argv[3]);
const cut=(from,to)=>{const a=source.indexOf(from),b=source.indexOf(to,a);assert(a>=0&&b>a,from);return source.slice(a,b);};
const STEWARD=cut('// 12-07 (panel supervision, piece D): the steward popup','// Opening a popup');
const body=[STEWARD,cut('function openPopup(','// What a routes popup shows'),cut('function panelAction(','// Scroll the route box'),cut('let tableTail=','function exact('),
  cut('function label(','// Key words packed')].join('\n');
const {EventEmitter}=require('node:events');
// `real`: the host's own `readAction`, its worker a stand-in (`workers`, answered by `reply`) and its timers recorded (`timers`, fired by hand).
function host(model={},real=false){
  const c={Buffer,clearTimeout,asked:[],answers:[],written:[],closed:0,panelView:view,cols:60,rows:30,table:null,settings:undefined,selection:1,
    epoch:0,empty:false,actionLines:[],panelModel:{tag:'[e9]',steward:false,labels:input.en,...model},   // (the panel's words, as the backend sends them)child:{write:d=>c.written.push(String(d))},
    block:{focused:false,leave(){},enter(){},escaped(){}},heldStop(){},queueDisplay(){},queueProjection(){c.projections=(c.projections||0)+1;},
    closePopup(){c.closed++;c.table=null;},popupBack:()=>false,boardOn:()=>false,listed:()=>false,expanded:true,
    readAction(extra,op){c.asked.push(JSON.parse(JSON.stringify({op,...extra})));return new Promise(done=>c.answers.push(done));},   // (this realm's objects)
    timers:[],setTimeout:(fn,ms)=>{c.timers.push({fn,ms});return c.timers.length;},workers:[],actionWorker:undefined,checkRelease(){},binding:()=>({}),
    process:{env:{HEARTING_SHELL_PYTHON:'python3'}},path:require('node:path'),__dirname:'/x',
    cp:{spawn(){const w=new EventEmitter();w.stdout=new EventEmitter();w.stdout.setEncoding=()=>{};w.stdin=new EventEmitter();
      w.stdin.end=line=>c.asked.push(JSON.parse(line));w.kill=()=>{w.killed=true;};c.workers.push(w);return w;}}};
  vm.createContext(c);vm.runInContext(body+(real?'\n'+cut('function readAction(',"// The popup's own reader"):''),c);return c;}
// The worker's answer, then its end (as the backend's one line and exit).
const reply=(c,i,value)=>{c.workers[i].stdout.emit('data',JSON.stringify(value)+'\n');c.workers[i].emit('close');};
const fire=(c,ms)=>{for(const t of c.timers.splice(0))if(t.ms===ms)t.fn();else c.timers.push(t);};
const settle=()=>new Promise(done=>global.setTimeout(done,40));
// A key as the person types it: the popup takes it whole (nothing is left over for the native).
const press=(c,keys)=>{for(const k of keys){const rest=c.tableInput(Buffer.from(k,'latin1'));assert.equal(rest.length,0,JSON.stringify(k));}};
const text=row=>row.map(p=>p.text).join('');
const head=(o={})=>view.render({width:o.width||36,height:12,side:true,sid:'s',harness:'claude',configuration:{},state:'idle',frame:o.frame||0,
  model:{tag:'[e9]',steward:false,...(o.model||{})},questions:()=>[]});
const run=main=>main().then(()=>process.exit(0)).catch(error=>{console.error(error);process.exit(1);});
"""
LIST = [{"harness": "claude", "sid": A, "tag": "21", "held": True}, {"harness": "opencode", "sid": B, "tag": "34", "held": False},
        {"harness": "codex", "sid": C, "tag": "42", "held": False}]


def labels(language):
    with mock.patch.dict(os.environ, {"FLEET_NOW_LANG": language}):
        return session_panel.presentation({}, {}, "claude", "", 40)["labels"]


def node(script, given=None):
    result = subprocess.run(["node", "-e", FIXTURE + script, str(HOST), str(VIEW), json.dumps({"en": labels("en"), **(given or {})})],
                            capture_output=True, text=True, timeout=60)
    if result.returncode:
        raise AssertionError(result.stdout + result.stderr)
    return result.stdout


class Relation:
    """A synthetic relation: the sessions open in this repository, the targets held and the role, and a stand-in for
    `peer-steward` that changes it (or, for a target in `refuse`, arms a watch whose grant is refused: exit code 0; for one in
    `fail`, a release that fails before the marker; `role=False` a `steward on` refused, `off=False` a `steward off` that fails)."""

    def __init__(self, steward, held, open_, refuse=(), fail=(), role=True, off=True):
        self.steward, self.held, self.open, self.refuse, self.calls = steward, set(held), list(open_), set(refuse), []
        self.fail, self.role, self.off, self.notices, self.told, self.keys = set(fail), role, off, [], [], set()
        harnesses = {A: "claude", B: "opencode", C: "codex", D: "claude"}
        self.key = {sid: (harnesses[sid], sid) for sid in harnesses}
        relation = self

        class Steward:
            @staticmethod
            def cmd_steward(args):
                relation.calls.append(("steward", args.state))
                if not (relation.role if args.state == "on" else relation.off):
                    print("steward=limited repo=one holders=a,b limit=2" if args.state == "on" else "steward-release=failed",
                          file=sys.stderr)
                    return 1
                relation.steward = args.state == "on"
                print("steward=%s harness=claude session_id=%s" % (args.state, ME))
                return 0

            @staticmethod
            def build_parser():
                return SimpleNamespace(parse_args=lambda argv: SimpleNamespace(cmd=argv[0], target=argv[1], text=argv[2:3], ref=argv[4:]))

            @staticmethod
            def cmd_prompt(args, resolved_recipient=None):
                # (Piece E's notices: `peer-steward prompt` by harness and session id; see test_steward_panel_notify_1207.)
                relation.notices.append((args.target, *args.text, *args.ref, resolved_recipient))
                print("prompted=queued target=%s ref=r%d" % (args.target, len(relation.notices)))
                return 0

            @staticmethod
            def cmd_watch(args):
                relation.calls.append(("watch", args.target))
                print("watch=armed watch_id=w-%d" % len(relation.calls))
                sid = args.target.split(":", 1)[1]
                if sid in relation.refuse:   # (`format_steward_limited`'s line and a census line with a holder's own reason)
                    print("steward=limited repo=one holders=claude:aaaa,codex:bbbb limit=2", file=sys.stderr)
                    print("holder=claude:aaaa liveness=live reason=active last_activity=- activity_basis=role-marker", file=sys.stderr)
                else:
                    relation.held.add(sid)
                return 0

            @staticmethod
            def release_steward_target(steward_harness, steward_sid, harness, sid, **_screens):
                relation.calls.append(("release", "%s:%s" % (harness, sid)))
                if sid in relation.fail:
                    return {"status": "failed", "watches": 0, "marker": "absent", "reason": "release-request-failed:OSError"}
                relation.held.discard(sid)
                return {"status": "released", "watches": 1, "marker": "removed", "reason": None}

        self.module = Steward

    def choices(self, harness, sid, _screen=None):
        assert (harness, sid) == ("claude", ME)
        keys = [self.key[s] for s in dict.fromkeys([*self.open, *sorted(self.held)])]
        return {"steward": self.steward, "rows": [{"harness": h, "sid": s, "tag": s[-2:], "held": s in self.held} for h, s in keys]}

    def notify(self, harness, sid, *, key, subject, text, required_action="read-notice", **_rest):
        """`session_notice.notify` (a steward's Hearting notice, 12-11), recorded: ``told`` gets ``(harness:sid, text, action,
        subject)``, each under its own key."""
        assert key.startswith("steward-panel:%s:%s:" % (harness, sid)) and key not in self.keys, key
        self.keys.add(key)
        self.told.append(("%s:%s" % (harness, sid), text, required_action, subject))
        return {"delivery_id": "delivery-" + "0" * 64}

    def save(self, request, harness="claude"):
        with mock.patch.dict(sys.modules, {"hearting_shell_peer_steward": self.module}), \
                mock.patch.object(session_notice, "notify", self.notify), \
                mock.patch.object(session_panel, "steward_choices", self.choices):
            answer = session_shell._panel_steward({"harness": harness, "sid": ME}, request)
        return answer


def want(sid, on):
    return {"harness": {A: "claude", B: "opencode", C: "codex", D: "claude"}[sid], "sid": sid, "want": on}


class StewardPanelButton(unittest.TestCase):
    def test_1_the_flag_beside_the_number_is_the_button_and_opens_the_list_at_36_and_32(self):
        node(r"""
run(async()=>{
 for(const width of [36,32])for(const [steward,flag] of [[false,'⚐'],[true,'⚑']]){
  const v=head({width,model:{steward}}),top=text(v.rows[0]);
  // Beside the number, one more cell after it (11-18), then the harness; nothing cut at 32 cells.
  assert(top.startsWith('┌ ● [e9] '+flag+'  claude ─')&&top.endsWith('─┐'),width+' '+top);
  const hit=v.hits.find(h=>h.action==='steward'),at=[...top].indexOf(flag);
  assert(hit&&hit.row===0&&hit.left===at&&hit.right===at+1,JSON.stringify([hit,at]));
  // The press opens the popup and asks for its list, whichever flag stands.
  const c=host({steward});c.panelAction(hit.action);
  assert.equal(c.table.kind,'STEWARD');assert.deepEqual(c.asked,[{op:'steward',step:'read'}]);
 }
 // A steward's flag still blinks (its two beats), the empty one does not; short of cells the harness goes first.
 const styles={tag_steward:{foreground:219,bold:true},tag_steward_dim:{foreground:219,dim:true}};
 const lit=head({model:{steward:true,styles}}).rows[0].find(p=>p.text==='⚑'),dark=head({frame:10,model:{steward:true,styles}}).rows[0].find(p=>p.text==='⚑');
 assert(lit.beat&&dark.beat&&lit.bold!==dark.bold,JSON.stringify([lit,dark]));
 assert(!head().rows[0].find(p=>p.text==='⚐').beat);
 for(const width of [20,14,13])assert(/^┌ (● )?\[e9\] ⚐  ─/.test(text(head({width}).rows[0])),width+' '+text(head({width}).rows[0]));
 // The settings screen keeps its own head, without the button.
 const settings=view.render({width:36,height:12,side:true,sid:'s',harness:'claude',configuration:{},state:'idle',model:{tag:'[e9]'},
  settings:{index:0,value:view.defaults},questions:()=>[]});
 assert(!settings.hits.some(h=>h.action==='steward')&&settings.rows.some(row=>text(row).includes('╭─ Settings ')));
});
""")

    def test_2_the_list_is_this_repositorys_open_sessions_and_every_target_held(self):
        with tempfile.TemporaryDirectory(prefix="spd-") as scratch:
            base = Path(scratch)
            git = ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "init.defaultBranch=main"]
            for name in ("one", "two"):
                subprocess.run([*git, "init", "-q", str(base / name)], check=True)
                subprocess.run([*git, "-C", str(base / name), "commit", "-q", "--allow-empty", "-m", "start"], check=True)
            subprocess.run([*git, "-C", str(base / "one"), "worktree", "add", "-q", str(base / "one-linked")], check=True)
            row = lambda harness, sid, cwd: SimpleNamespace(harness=harness, session_id=sid, cwd=str(base / cwd), session_aliases=[])
            rows = [row("claude", ME, "one"), row("codex", A, "one-linked"),   # this window, and a linked worktree of its repository
                    row("opencode", B, "one"),                                  # an ended session of the same repository
                    row("claude", C, "two"),                                    # another repository's session
                    row("codex", D, "two"),                                     # a target held whose folder is registered in another repository now
                    row("claude", "1111aaaa-0000-4000-8000-000000000009", "one")]   # a target held in this repository
            held = "1111aaaa-0000-4000-8000-000000000009"
            marker = {"targets": {D: {"harness": "codex", "session_id": D, "source": "watch"},
                                  "-": {"harness": "unknown", "session_id": None, "name": "-", "source": "explicit"}}}
            tags = {A: "2a", D: "3c", held: "1b"}
            with mock.patch.object(collector, "_projection_sessions", lambda: list(rows)), \
                    mock.patch.object(herdr, "list_agents", lambda *a, **k: []), \
                    mock.patch.object(collector, "session_liveness", lambda h, s, **k: "ended" if s == B else "live"), \
                    mock.patch.object(collector, "read_markers", lambda: {("claude", ME): marker}), \
                    mock.patch.object(collector, "_peer_message_module",
                                      lambda: SimpleNamespace(steward_evidence_targets=lambda m: list((m or {}).get("targets", {}).values()))), \
                    mock.patch.object(collector, "role_targets", lambda h, s, **k: [{"harness": "claude", "session_id": held, "source": "start"}]), \
                    mock.patch.object(collector, "role_flag", lambda h, s, **k: True), \
                    mock.patch("fleet.session_tags.assigned_tag", lambda h, s: tags.get(s)):
                got = session_panel.steward_choices("claude", ME)
        self.assertEqual(got, {"steward": True, "rows": [
            {"harness": "claude", "sid": held, "tag": "1b", "held": True},
            {"harness": "codex", "sid": A, "tag": "2a", "held": False},
            {"harness": "codex", "sid": D, "tag": "3c", "held": True}]})

    def test_3_save_sends_only_the_changes_checks_again_first_and_tells_each_row_from_the_relation(self):
        # The host: the rows whose check differs from the list as read, nothing else; then a ✓ or ✕ for each row sent.
        node(r"""
run(async()=>{
 const c=host({steward:true});c.panelAction('steward');c.answers.shift()({ok:true,steward:true,rows:input.list});await settle();
 c.stewardPress(c.table,1);c.stewardPress(c.table,2);c.stewardPress(c.table,2);c.stewardPress(c.table,0);c.stewardPress(c.table,1);c.stewardPress(c.table,1);
 c.stewardPress(c.table,3);
 assert.deepEqual(c.asked.at(-1),{op:'steward',step:'save',changes:[{harness:'claude',sid:input.list[0].sid,want:false},{harness:'opencode',sid:input.list[1].sid,want:true}]});
 c.answers.shift()({ok:true,steward:true,rows:input.list.map(x=>({...x,held:false})),
  results:[{harness:'claude',sid:input.list[0].sid,tag:'21',ok:true,reason:''},{harness:'opencode',sid:input.list[1].sid,tag:'34',ok:false,reason:'limited'}]});
 await settle();
 const rows=c.stewardRows(c.table,40).map(text);
 assert(rows[0].endsWith('[ ] [21] claude  ✓')&&rows[1].endsWith('[ ] [34] opencode  ✕')&&!/[✓✕]/.test(rows[2])&&rows[4]==='✕ [34] · steward limit',rows.join('\n'));
 // Nothing changed: SAVE sends no row.
 c.stewardPress(c.table,3);assert.deepEqual(c.asked.at(-1),{op:'steward',step:'save',changes:[]});
});
""", {"list": LIST})
        # The backend: this window's identity, the targets read again before anything changes, only the rows sent, in order,
        # and each row from the relation read afterwards (a watch whose exit code is 0 but whose grant is refused is a ✕).
        relation = Relation(True, {A, D}, [A, B, C, D], refuse={B})
        sent = [want(A, False), want(B, True), want(C, True)]
        relation.open.remove(C)   # C's window closed after the list was read
        answer = relation.save({"step": "save", "changes": sent})
        self.assertEqual(relation.calls, [("release", "claude:" + A), ("watch", "opencode:" + B)])
        self.assertEqual(relation.module._current_session_identity(), (ME, "claude"))
        self.assertEqual([(r["sid"], r["ok"], r["reason"]) for r in answer["results"]],
                         [(A, True, ""), (B, False, "limited"), (C, False, "target-gone")])
        self.assertEqual({r["sid"] for r in answer["rows"] if r["held"]}, {D})
        # Not a steward yet: `steward on` before the first watch; a role refused says why.
        relation = Relation(False, set(), [B])
        answer = relation.save({"step": "save", "changes": [want(B, True)]})
        self.assertEqual(relation.calls, [("steward", "on"), ("watch", "opencode:" + B)])
        self.assertTrue(answer["steward"] and answer["results"][0]["ok"] and answer["note"] == "")
        # A check taken off alone (the role not shown: its one target's folder is in another repository now) does not turn it on.
        relation = Relation(False, {D}, [B])
        answer = relation.save({"step": "save", "changes": [want(D, False)]})
        self.assertEqual((relation.calls, answer["steward"], answer["results"][0]["ok"]), ([("release", "claude:" + D)], False, True))
        # A Codex window that no longer shows this thread changes nothing; nor does a request out of shape.
        relation = Relation(True, {A}, [A])
        with mock.patch.object(session_shell, "answer_attachment_current", lambda binding: False):
            self.assertEqual(relation.save({"step": "save", "changes": [want(A, False)]}, harness="codex"),
                             {"ok": False, "reason": "current-session-unverified"})
        for bad in ({"step": "save", "changes": [{"harness": "claude", "sid": "x y", "want": True}]}, {"step": "save", "changes": "all"},
                    {"step": "drop"}):
            self.assertEqual(relation.save(bad), {"ok": False, "reason": "invalid-steward-request"})
        self.assertEqual(relation.calls, [])

    def test_4_turn_off_lets_every_target_go_and_the_flag_empties(self):
        relation = Relation(True, {A, D}, [A, B, D])
        answer = relation.save({"step": "off"})
        # Each target first (its open watch ends, so no `steward on` brings it back), then the role.
        self.assertEqual(relation.calls, [("release", "claude:" + A), ("release", "claude:" + D), ("steward", "off")])
        self.assertEqual((answer["steward"], [r["ok"] for r in answer["results"]], [r["held"] for r in answer["rows"]]),
                         (False, [True, True], [False, False, False]))
        node(r"""
run(async()=>{
 const c=host({steward:true});
 assert(text(head({model:c.panelModel}).rows[0]).startsWith('┌ ● [e9] ⚑  claude'));
 c.panelAction('steward');c.answers.shift()({ok:true,steward:true,rows:input.list});await settle();
 c.stewardInput(c.table,'\x1b[B');c.stewardInput(c.table,'\x1b[B');c.stewardInput(c.table,'\x1b[B');c.stewardInput(c.table,'\x1b[B');c.stewardInput(c.table,' ');
 assert.deepEqual(c.asked.at(-1),{op:'steward',step:'off'});
 c.answers.shift()({ok:true,steward:false,rows:input.list.map(x=>({...x,held:false})),results:[{harness:'claude',sid:input.list[0].sid,tag:'21',ok:true,reason:''}]});await settle();
 // The flag empties at once (and Fleet's reading is asked again); TURN OFF stands dim and does nothing more.
 assert.equal(c.panelModel.steward,false);assert(c.projections>=1);
 assert(text(head({model:c.panelModel}).rows[0]).startsWith('┌ ● [e9] ⚐  claude'));
 c.stewardPress(c.table,4);assert.equal(c.asked.length,2);
 assert(c.stewardRows(c.table,40).map(text).some(r=>r.includes('SAVE turns supervision on')));
});
""", {"list": LIST})

    def test_5_a_draft_in_the_window_is_never_touched(self):
        node(r"""
run(async()=>{
 const c=host({steward:true});c.panelAction('steward');c.answers.shift()({ok:true,steward:true,rows:input.list});await settle();
 // Letters, Enter, Space, arrows, Tab, a paste, a lone Esc: all the popup's; nothing reaches the native, the draft stays as typed.
 press(c,['a','b','c','\r','\n',' ','\x1b[A','\x1b[B','\x1b[C','\x1b[D','\t','\x1b[5~','\x1b[200~rm -rf ~\r\x1b[201~','\x1b[Z']);
 assert.deepEqual(c.written,[]);
 // SAVE goes to the one-shot worker (`readAction`), never to the window; its answer writes nothing to the native either.
 c.stewardPress(c.table,3);assert.equal(c.asked.at(-1).op,'steward');c.answers.shift()({ok:true,steward:true,rows:input.list,results:[]});await settle();
 press(c,['\x1b']);fire(c,25);assert.equal(c.closed,1);assert.deepEqual(c.written,[]);
 for(const word of ['child.write','emit(','inputOwner','payload','readiness'])assert(!STEWARD.includes(word),word);
});
""", {"list": LIST})
        # The backend's save runs the steward commands alone: no delivery, no window input.
        source = inspect.getsource(session_shell._panel_steward)
        for word in ("_input_readiness", "begin_pending_write", "pasted_text", "_herdr_prompt", "write("):
            self.assertNotIn(word, source)

    def test_6_keys_alone_check_save_and_close(self):
        node(r"""
run(async()=>{
 const c=host({steward:true});c.panelAction('steward');c.answers.shift()({ok:true,steward:true,rows:input.list});await settle();
 const rows=()=>c.stewardRows(c.table,40).map(text);
 assert(rows()[0].startsWith('▶ [x] [21] claude')&&rows()[1].startsWith('  [ ] [34] opencode')&&/\[SAVE\] +\[TURN OFF\]/.test(rows()[3]),rows().join('\n'));
 press(c,['\x1b[B',' ']);                 // [34]: checked with Space
 press(c,['\x1b[B','\r']);                // [42]: checked with Enter
 press(c,['\x1b[A','\x1b[A',' ']);        // [21]: unchecked
 assert(rows()[0].startsWith('▶ [ ] [21]')&&rows()[1].startsWith('  [x] [34]')&&rows()[2].startsWith('  [x] [42]'),rows().join('\n'));
 press(c,['\t','\t','\t']);               // Tab to SAVE
 assert(rows()[3].startsWith('▶ [SAVE]'),rows()[3]);
 press(c,['\r']);
 assert.deepEqual(c.asked.at(-1),{op:'steward',step:'save',changes:[{harness:'claude',sid:input.list[0].sid,want:false},
  {harness:'opencode',sid:input.list[1].sid,want:true},{harness:'codex',sid:input.list[2].sid,want:true}]});
 press(c,[' ','\r']);assert.equal(c.asked.length,2,'a key while saving sends nothing more');
 c.answers.shift()({ok:true,steward:true,rows:input.list,results:[]});await settle();
 press(c,['\x1b[B']);assert(rows()[3].includes('▶ [TURN OFF]'),rows()[3]);
 press(c,['\x1b']);fire(c,25);assert.equal(c.closed,1);
});
""", {"list": LIST})

    def test_7_a_save_past_12_seconds_keeps_saving_and_draws_the_relation_it_left(self):
        node(r"""
run(async()=>{
 const c=host({steward:true},true);c.panelAction('steward');
 assert(!c.timers.some(t=>t.ms===12000),'no 12-second end for the steward popup');reply(c,0,{ok:true,steward:true,rows:input.list});await settle();
 c.stewardPress(c.table,1);c.stewardPress(c.table,3);
 assert.deepEqual(c.asked.at(-1),{op:'steward',binding:{},step:'save',changes:[{harness:'opencode',sid:input.list[1].sid,want:true}]});
 fire(c,12000);await settle();   // (nothing to fire: the save is still under way)
 const rows=()=>c.stewardRows(c.table,40).map(text);
 assert(rows().at(-1)==='⠏ saving'&&!c.workers[1].killed,rows().join('\n'));
 c.stewardPress(c.table,3);press(c,[' ','\r']);assert.equal(c.workers.length,2,'nothing more is sent while it saves');
 // The work ends at last: the rows are the relation as it left it.
 reply(c,1,{ok:true,steward:true,rows:input.list.map(x=>({...x,held:x.tag!=='42'})),results:[{harness:'opencode',sid:input.list[1].sid,tag:'34',ok:true,reason:''}]});
 await settle();
 assert(rows()[1].endsWith('[x] [34] opencode  ✓')&&!rows().some(r=>/⠏|✕/.test(r)),rows().join('\n'));
 // Closed while it turns off, the popup stays closed; the flag still follows the answer.
 c.stewardPress(c.table,4);press(c,['\x1b']);fire(c,25);assert.equal(c.table,null);
 reply(c,2,{ok:true,steward:false,rows:[],results:[]});await settle();
 assert.equal(c.table,null);assert.equal(c.panelModel.steward,false);
 // Any other action still ends at 12 seconds.
 c.readAction({action:'r'});assert(c.timers.some(t=>t.ms===12000));
});
""", {"list": LIST})

    def test_8_a_refused_role_arms_no_watch_and_says_why(self):
        relation = Relation(False, set(), [B, C], role=False)
        answer = relation.save({"step": "save", "changes": [want(B, True), want(C, True)]})
        self.assertEqual(relation.calls, [("steward", "on")])
        self.assertEqual([(r["sid"], r["ok"], r["reason"]) for r in answer["results"]], [(B, False, "limited"), (C, False, "limited")])
        self.assertEqual((answer["steward"], answer["note"]), (False, "limited"))
        # With nothing checked the refusal is said too; the list as it is (nothing held) stands.
        relation = Relation(False, set(), [B], role=False)
        answer = relation.save({"step": "save", "changes": []})
        self.assertEqual((relation.calls, answer["note"], [r["held"] for r in answer["rows"]]), ([("steward", "on")], "limited", [False]))

    def test_9_turn_off_stops_at_a_target_not_let_go_and_says_why(self):
        relation = Relation(True, {A, D}, [A, B, D], fail={D})
        answer = relation.save({"step": "off"})
        self.assertEqual(relation.calls, [("release", "claude:" + A), ("release", "claude:" + D)])   # no `steward off`
        self.assertEqual([(r["sid"], r["ok"], r["reason"]) for r in answer["results"]], [(A, True, ""), (D, False, "not-released")])
        self.assertEqual((answer["steward"], answer["note"]), (True, "not-off"))
        # A release that failed is a ✕ even where the relation no longer shows the target.
        relation = Relation(True, {A}, [A], fail={A})
        relation.module.release_steward_target = staticmethod(
            lambda *a, **_screens: (relation.calls.append("release"), relation.held.clear(), {"status": "failed"})[-1])
        answer = relation.save({"step": "save", "changes": [want(A, False)]})
        self.assertEqual((answer["results"][0]["ok"], answer["results"][0]["reason"]), (False, "not-released"))
        # `steward off` itself failing says so; the flag stays.
        relation = Relation(True, {A}, [A], off=False)
        answer = relation.save({"step": "off"})
        self.assertEqual((relation.calls[-1], answer["steward"], answer["note"]), (("steward", "off"), True, "not-off"))
        node(r"""
run(async()=>{
 const c=host({steward:true});c.panelAction('steward');c.answers.shift()({ok:true,steward:true,rows:input.list});await settle();
 c.stewardPress(c.table,4);
 c.answers.shift()({ok:true,steward:true,rows:input.list,results:[{harness:'claude',sid:input.list[0].sid,tag:'21',ok:false,reason:'not-released'}],note:'not-off'});
 await settle();
 const rows=c.stewardRows(c.table,40).map(text);
 assert(rows.includes('✕ [21] · could not let go')&&rows.at(-1)==='✕ could not turn off'&&c.panelModel.steward===true,rows.join('\n'));
});
""", {"list": LIST})

    def test_10_a_korean_screen_reads_the_popup_in_korean(self):
        korean = labels("ko")
        messages = json.loads((ROOT / "tools/i18n/messages.json").read_text(encoding="utf-8"))["messages"]
        source = HOST.read_text(encoding="utf-8")
        block = source[source.index("// 12-07 (panel supervision, piece D): the steward popup"):source.index("// Opening a popup")]
        named = set(re.findall(r"label\('(\w+)',", block + source[source.index("if(kind==='STEWARD')return [label("):][:200]))
        named |= {"steward_" + why.replace("-", "_") for why in ("limited", "target-gone", "not-on", "not-watched", "not-released", "not-off",
                                                                 "action-pending", "action-unavailable")}
        for name in sorted(named - {"steward_title"}):   # (the title is a fixed word, as a section's name)
            entry = messages.get("fleet.session_panel." + name)
            self.assertTrue(entry and entry["en"] and re.search(r"[가-힣]", entry["ko"]), name)
            self.assertEqual(korean.get(name), entry["ko"], name)
        node(r"""
run(async()=>{
 const c=host({steward:false,labels:input.labels});c.panelAction('steward');
 c.answers.shift()({ok:true,steward:false,rows:[]});await settle();
 const rows=()=>[...c.stewardRows(c.table,40)].map(text);   // (this realm's array)
 assert(c.tableGuide('STEWARD')[0]==='↑↓ · Space/Enter 체크·누르기 · Esc 닫기',c.tableGuide('STEWARD')[0]);
 assert.deepEqual(rows(),['  같은 저장소에 다른 세션 없음','▶ [SAVE]    [TURN OFF]','SAVE를 누르면 감독이 켜짐']);
 c.stewardPress(c.table,0);assert.equal(rows().at(-1),'⠏ 저장 중');
 c.answers.shift()({ok:true,steward:false,rows:[],results:[{harness:'codex',sid:'x',tag:'42',ok:false,reason:'target-gone'}],note:'limited'});await settle();
 assert.deepEqual(rows().slice(2),['✕ [42] · 창이 닫힘','✕ 감독 수 한도']);
 c.stewardPress(c.table,0);c.answers.shift()({ok:false,reason:'action-pending'});await settle();
 assert.equal(rows().at(-1),'✕ 다른 작업이 진행 중');
 c.stewardPress(c.table,0);c.answers.shift()({ok:false,reason:'something-new'});await settle();
 assert.equal(rows().at(-1),'✕ 적용하지 못함');   // (a reason without its own words, never the code)
});
""", {"labels": korean})


# 12-09 (sian SIAN-STEWARD-PANEL-RESULT-1209): what SAVE and TURN OFF came to, under the buttons. The sian's five scenes (§3) as
# its appendix sets them, every number and ID made up, and the pictures it draws of them, kept in `fixtures/` as drawn there.
PICTURES = ROOT / "tools/fleet/tests/fixtures/steward_panel_result_1209.json"
S = {tag: {"harness": harness, "sid": "0000%s00-0000-4000-8000-00000000%s%s" % (tag, tag, tag), "tag": tag} for tag, harness in (
    ("1b", "codex"), ("2a", "opencode"), ("3c", "claude"), ("4f", "codex"), ("5d", "claude"), ("6e", "opencode"), ("7a", "codex"),
    ("8b", "claude"))}


def listed(held=(), notice=()):
    return [{**S[tag], "held": tag in held, "notice": tag in notice} for tag in ("1b", "2a", "3c", "4f", "5d", "6e")]


def result(tag, want, ok, reason="", **extra):
    return {**S[tag], "want": want, "ok": ok, "reason": reason, **extra}


def number(tag):
    return {"harness": S[tag]["harness"], "tag": tag}


SCENES = {
    # 3.1: [2a] [3c] [4f] checked anew: [2a] taken over from [1b], [3c] kept by [5d] (it chose [3c] again meanwhile), [4f] no one's.
    "partial": {"step": "save", "sel": 6, "steward": True, "before": listed(held={"6e"}), "answer": {
        "steward": True, "rows": listed(held={"2a", "3c", "4f", "6e"}, notice={"1b", "2a", "4f"}), "note": "",
        "results": [result("2a", True, True, why="took-over", **{"from": [number("1b")]}),
                    result("3c", True, False, "newer", why="newer", **{"from": [number("5d")]}), result("4f", True, True)]}},
    # 3.2: [2a] taken over, [4f] taken, [7a] closed before SAVE; [3c] let go, [8b] let go (closed meanwhile), [6e] not let go; a
    # notice not registered.
    "mixed": {"step": "save", "sel": 6, "steward": True, "before": listed(held={"3c", "6e"}), "answer": {
        "steward": True, "rows": listed(held={"2a", "4f", "6e"}, notice={"1b", "4f"}), "note": "", "lost": True,
        "results": [result("2a", True, True, why="took-over", **{"from": [number("1b")]}), result("4f", True, True),
                    result("7a", True, False, "target-gone"), result("3c", False, True), result("8b", False, True),
                    result("6e", False, False, "not-released")]}},
    # 3.3: TURN OFF as this window's old session just after its /clear: the role is the new session's (this window's [e9]).
    "handed": {"step": "off", "sel": 7, "steward": True, "before": listed(held={"2a", "3c"}), "answer": {
        "steward": False, "rows": listed(held={"2a", "3c"}), "note": "handed-over", "holder": {"harness": "claude", "tag": "e9"},
        "results": [result(tag, False, False, "not-released", why="handed-over") for tag in ("2a", "3c")]}},
    # 3.4: a first SAVE with [2a] [4f] checked; the repository has its two stewards ([1b] [5d]) already.
    "limited": {"step": "save", "sel": 6, "steward": False, "before": listed(), "answer": {
        "steward": False, "rows": listed(), "note": "limited", "limit": {"count": 2, "holders": [number("1b"), number("5d")]},
        "results": [result(tag, True, False, "limited") for tag in ("2a", "4f")]}},
    # 3.5: an ordinary TURN OFF with two targets, both notices still waiting for their sessions.
    "off": {"step": "off", "sel": 7, "steward": True, "before": listed(held={"2a", "3c"}), "answer": {
        "steward": False, "rows": listed(notice={"2a", "3c"}), "note": "", "role": "off",
        "results": [result(tag, False, True) for tag in ("2a", "3c")]}},
}
# The popup after a scene's answer, drawn as the sian draws it: the host's rows and keys in `panelView.popup`'s frame at popup
# width W, each line as its text (the one blank cell round the frame dropped).
DRAW = r"""
async function after(lang,scene,W){
 const c=host({steward:scene.steward,labels:input[lang]});c.cols=W+4;
 c.panelAction('steward');c.answers.shift()({ok:true,steward:scene.steward,rows:scene.before});await settle();
 c.table.sel=scene.sel;
 c.stewardAsk(c.table,scene.step,scene.step==='save'?{changes:scene.answer.results.map(d=>({harness:d.harness,sid:d.sid,want:d.want}))}:{});
 c.answers.shift()({ok:true,...scene.answer});await settle();
 return c;
}
function picture(c,W){
 const inner=W-4,keys=view.keyRows(c.tableGuide('STEWARD').flatMap(l=>String(l).split(' · ')),inner,{rows:3}).map(text=>[{text,dim:true}]);
 assert.equal(view.popupWidth(W+4,'table'),W);
 const out=view.popup({cols:W+4,rows:40,kind:'table',title:[{text:c.label('steward_title','Supervision')+' ',dim:true},{text:c.panelModel.tag}],
  body:[...c.stewardRows(c.table,inner),...keys],sections:[],model:{...c.panelModel,no_color:true},configuration:{}});
 return out.rows.map(r=>r.map(p=>p.text).join('')).filter(l=>l.trim()).map(l=>l.slice(1).replace(/\s+$/,''));
}
"""


class StewardPanelResult(unittest.TestCase):
    """The lines SAVE and TURN OFF leave under the buttons (sian 12-09 §2): words only where a row's check and ✓ do not say it, a
    reason of the role said once on the last line, the flag's own icon for the role, a lost notice on a line of its own, and none
    of the last answer's lines left after a request that failed."""

    def test_11_the_sians_five_scenes_draw_as_its_pictures_at_40_52_64_in_both_languages(self):
        pictures = json.loads(PICTURES.read_text(encoding="utf-8"))["pictures"]
        node(DRAW + r"""
run(async()=>{
 const wrong=[];
 for(const [name,scene] of Object.entries(input.scenes))for(const lang of ['ko','en'])for(const W of [40,52,64]){
  const key=name+'/'+lang+'/'+W,got=picture(await after(lang,scene,W),W);
  try{assert.deepEqual(got,input.pictures[key]);}catch{wrong.push(key+'\n'+got.join('\n'));}
 }
 assert.equal(Object.keys(input.pictures).length,30);assert.deepEqual(wrong,[],wrong.join('\n\n'));
});
""", {"scenes": SCENES, "pictures": pictures, "ko": labels("ko")})

    def test_12_f1_a_target_chosen_again_meanwhile_by_its_steward_is_a_cross_and_is_told_nothing(self):
        """A SAVE takes [B] over from D, while A chose [C] again as it ran (the release kept A's: an entry of A's since, `newer`, or a
        watch A armed since, `rewatched`): [B] is a ✓ taken over from D; [C] is a ✕ kept by A, and neither [C] nor the steward's own
        notice says this steward supervises [C]."""
        for kept in ("newer", "rewatched"):
            relation = Relation(True, set(), [A, B, C, D])
            release, asked = relation.module.release_steward_target, []

            def released(steward_harness, steward_sid, harness, sid, **options):
                if options.get("before") is None:
                    return release(steward_harness, steward_sid, harness, sid, **options)
                asked.append((steward_sid, sid, options["before"]))
                return ({"status": "released", "watches": 1, "marker": "removed", "reason": None} if steward_sid == D
                        else {"status": "none", "watches": 0, "marker": "kept", "reason": kept})
            relation.module.release_steward_target = staticmethod(released)

            def claims(harness, sid, sessions=None, include_native=False, _claims=None, **_reads):   # (Fleet's claim table: D's on B, A's on C)
                mine = (2.0, ("claude", ME), ("claude", ME), "2026-12-09T00:00:02Z")
                _claims[("opencode", B)] = [(1.0, ("claude", D), ("claude", D), "2026-12-09T00:00:01Z"), mine]
                _claims[("codex", C)] = [(1.0, ("claude", A), ("claude", A), "2026-12-09T00:00:01Z"), mine]
                return []
            with mock.patch.object(collector, "role_targets", claims), mock.patch("fleet.session_tags.assigned_tag", lambda h, s: s[-2:]):
                answer = relation.save({"step": "save", "changes": [want(B, True), want(C, True)]})
            self.assertEqual(asked, [(D, B, "2026-12-09T00:00:02Z"), (A, C, "2026-12-09T00:00:02Z")])
            self.assertEqual([(r["sid"], r["ok"], r["reason"], r.get("why"), r.get("from")) for r in answer["results"]], [
                (B, True, "", "took-over", [{"harness": "claude", "sid": D, "tag": D[-2:]}]),
                (C, False, "newer", "newer", [{"harness": "claude", "sid": A, "tag": A[-2:]}])], kept)
            # (12-11: the stewards, this one and D, by a Hearting notice; [B] by its steward)
            told = {target: body for target, body, *_rest in relation.notices + relation.told}
            self.assertEqual(([target for target, *_rest in relation.notices], sorted(target for target, *_rest in relation.told)),
                             (["opencode:" + B], sorted(["claude:" + ME, "claude:" + D])), kept)
            self.assertEqual(sorted(told), sorted(["claude:" + ME, "opencode:" + B, "claude:" + D]), kept)   # nothing to [C]
            self.assertIn(B, told["claude:" + ME])
            self.assertNotIn(C, told["claude:" + ME])
            self.assertIn(B, told["claude:" + D])

    def test_13_f3_a_notice_not_registered_has_its_own_line_beside_the_roles_reason(self):
        relation = Relation(True, {A, D}, [A, B, D], fail={D})
        relation.module.cmd_prompt = staticmethod(lambda args, resolved_recipient=None: 0)   # (no `ref=`: not registered)
        answer = relation.save({"step": "off"})
        self.assertEqual((answer["note"], answer["lost"]), ("not-off", True))
        node(r"""
run(async()=>{
 const c=host({steward:true});c.panelAction('steward');c.answers.shift()({ok:true,steward:true,rows:input.list});await settle();
 c.stewardPress(c.table,4);c.answers.shift()(input.answer);await settle();
 const rows=[...c.stewardRows(c.table,40)].map(text);
 assert.deepEqual(rows.slice(-3),['✕ [04] · could not let go','✕ could not turn off','✕ notice not sent · saved'],rows.join('\n'));
});
""", {"list": LIST, "answer": answer})

    def test_14_f4_a_request_that_failed_leaves_none_of_the_last_answers_lines(self):
        node(r"""
run(async()=>{
 const c=host({steward:true}),rows=()=>[...c.stewardRows(c.table,40)].map(text);
 c.panelAction('steward');c.answers.shift()({ok:true,steward:true,rows:input.list});await settle();
 c.stewardPress(c.table,1);c.stewardPress(c.table,3);
 c.answers.shift()({ok:true,steward:true,rows:input.list.map(x=>({...x,held:x.tag!=='42'})),results:[
  {harness:'opencode',sid:input.list[1].sid,tag:'34',want:true,ok:true,reason:''},{harness:'codex',sid:'gone',tag:'77',want:true,ok:false,reason:'target-gone'}]});
 await settle();
 assert(rows()[1].endsWith('[x] [34] opencode  ✓')&&rows().includes('✕ [77] · window closed'),rows().join('\n'));
 // Each SAVE after it that fails as a whole: the last answer's ✓ and lines go, and its own one line stands (A1–A5).
 for(const [reason,line] of [['action-pending','✕ another action is running'],['action-unavailable','✕ result unread · reopen to check'],
   ['source-unavailable','✕ result unread · reopen to check'],['current-session-unverified','✕ session changed · reopen'],
   ['invalid-steward-request','✕ not applied']]){
  c.stewardPress(c.table,3);c.answers.shift()({ok:false,reason});await settle();
  assert.deepEqual(rows().slice(4),[line],rows().join('\n'));assert(!rows().slice(0,3).some(r=>/[✓✕]/.test(r)),rows().join('\n'));
 }
 // The list opening without an answer says so as before.
 const d=host({steward:true});d.panelAction('steward');d.answers.shift()({ok:false,reason:'action-unavailable'});await settle();
 assert.deepEqual([...d.stewardRows(d.table,40)].map(text),['✕ no answer']);
});
""", {"list": LIST})

    def test_15_the_answer_carries_what_the_backend_already_holds(self):
        # J3: `steward on` refused at the limit leaves the stewards counted against it on its arguments (the real command).
        steward = session_shell._peer_message("peer-steward.py")
        limited = {"status": "limited", "written": False, "repository": "one", "limit": 2, "counted": 2, "reason": None,
                   "holders": [{"harness": "claude", "session_id": A, "counted": True}, {"harness": "codex", "session_id": C, "counted": True},
                               {"harness": "claude", "session_id": D, "counted": False}]}
        args = SimpleNamespace(state="on")
        with mock.patch.object(steward, "_current_session_identity", lambda: (ME, "claude")), \
                mock.patch.object(steward.peer_message, "grant_steward", lambda *a, **k: limited), \
                mock.patch("sys.stdout", new_callable=io.StringIO):
            self.assertEqual(steward.cmd_steward(args), 1)
        self.assertEqual(args.holders, limited["holders"][:2])
        # ... and the panel's answer names them with their numbers.
        relation = Relation(False, set(), [B, C], role=False)
        refuse = relation.module.cmd_steward
        relation.module.cmd_steward = staticmethod(lambda args: (setattr(args, "holders", limited["holders"][:2]), refuse(args))[1])
        with mock.patch("fleet.session_tags.assigned_tag", lambda h, s: s[-2:]):
            answer = relation.save({"step": "save", "changes": [want(B, True), want(C, True)]})
        self.assertEqual((answer["note"], answer["limit"]), ("limited", {"count": 2, "holders": [
            {"harness": "claude", "sid": A, "tag": A[-2:]}, {"harness": "codex", "sid": C, "tag": C[-2:]}]}))
        # The role's change (D1, D3) and each row's check.
        relation = Relation(False, set(), [B])
        answer = relation.save({"step": "save", "changes": [want(B, True)]})
        self.assertEqual((answer["role"], answer["results"][0]["want"], answer["lost"]), ("on", True, False))
        answer = Relation(True, {A, D}, [A, D]).save({"step": "off"})
        self.assertEqual((answer["role"], [r["want"] for r in answer["results"]]), ("off", [False, False]))
        # A release the role's state refuses, said once (C4, D5: before the /clear is confirmed; no `steward off` either).
        relation = Relation(True, {A, D}, [A, D])
        relation.module.release_steward_target = staticmethod(
            lambda *a, **k: {"status": "failed", "watches": 0, "marker": "kept", "reason": "clear-pending"})
        answer = relation.save({"step": "off"})
        self.assertEqual((relation.calls, answer["note"], [(r["ok"], r.get("why")) for r in answer["results"]]),
                         ([], "clear-pending", [(False, "clear-pending")] * 2))
        # C5, D6: the role is a newer session's (a /clear): the release's holder, or `steward off`'s for a role of no target.
        new = "1111aaaa-0000-4000-8000-0000000000e9"
        for held in ({A, D}, set()):
            relation = Relation(True, held, [A, D])
            relation.module.release_steward_target = staticmethod(
                lambda *a, **k: {"status": "none", "watches": 0, "marker": "kept", "reason": "handed-over holder=claude:" + new})
            relation.module.cmd_steward = staticmethod(lambda args: print("handed-over holder=claude:%s\nsteward=handed-over holder=claude:%s"
                                                                          % (new, new)) or 0)
            with mock.patch("fleet.session_tags.assigned_tag", lambda h, s: s[-2:]):
                answer = relation.save({"step": "off"})
            self.assertEqual((answer["note"], answer["holder"], [(r["ok"], r.get("why")) for r in answer["results"]]),
                             ("handed-over", {"harness": "claude", "sid": new, "tag": "e9"}, [(False, "handed-over")] * len(held)))
        # C6: a target this steward watched again meanwhile stays (its row says so).
        relation = Relation(True, {A}, [A])
        relation.module.release_steward_target = staticmethod(lambda *a, **k: {"status": "none", "watches": 0, "marker": "kept",
                                                                               "reason": "rewatched"})
        answer = relation.save({"step": "save", "changes": [want(A, False)]})
        self.assertEqual(([(r["ok"], r["reason"], r.get("why")) for r in answer["results"]], answer["note"]),
                         ([(False, "not-released", "rewatched")], ""))

    def test_16_the_words_past_the_scenes(self):
        node(r"""
run(async()=>{
 const S=input.list,c=host({steward:true}),rows=()=>[...c.stewardRows(c.table,40)].map(text),from=tags=>tags.map(tag=>({harness:'claude',tag}));
 c.panelAction('steward');c.answers.shift()({ok:true,steward:true,rows:S});await settle();
 // J1: three stewards or more taken from fold as PEERS does; a target taken or let go whose row is gone; one watched again; the role on.
 c.stewardPress(c.table,1);c.stewardPress(c.table,3);
 c.answers.shift()({ok:true,steward:true,rows:S,role:'on',results:[
  {harness:'opencode',sid:S[1].sid,tag:'34',want:true,ok:true,reason:'',why:'took-over',from:from(['1b','5d','7a'])},
  {harness:'codex',sid:'x',tag:'77',want:true,ok:true,reason:'',why:'took-over',from:from(['1b','5d'])},
  {harness:'codex',sid:'y',tag:'78',want:true,ok:true,reason:''},{harness:'claude',sid:'z',tag:'79',want:false,ok:true,reason:''},
  {harness:'claude',sid:S[0].sid,tag:'21',want:false,ok:false,reason:'not-released',why:'rewatched'}]});await settle();
 assert.deepEqual(rows().slice(4),['✓ [34] · taken over from [1b] +2','✓ [77] · taken over from [1b] [5d]','✓ [78] · now supervised',
  '✓ [79] · let go','✕ [21] · taken again meanwhile','⚑ supervision on'],rows().join('\n'));
 // D2: a SAVE with nothing changed; a limit whose stewards are not named says the limit alone.
 c.stewardPress(c.table,3);c.answers.shift()({ok:true,steward:true,rows:S,results:[]});await settle();
 assert.deepEqual(rows().slice(4),['nothing changed']);
 c.stewardPress(c.table,3);c.answers.shift()({ok:true,steward:false,rows:S,results:[],note:'limited',limit:{count:2,holders:[]}});await settle();
 assert.deepEqual(rows().slice(4),['✕ steward limit']);
 // The new session's number is this window's: bold, as PEERS draws it.
 const d=host({steward:true});d.panelAction('steward');d.answers.shift()({ok:true,steward:true,rows:S});await settle();
 d.stewardPress(d.table,4);d.answers.shift()({ok:true,steward:false,rows:S,results:[],note:'handed-over',holder:{harness:'claude',sid:'n',tag:'e9'}});
 await settle();
 const last=d.stewardRows(d.table,40).at(-1);
 assert.equal(text(last),'↪ now with new session [e9] · reopen');assert(last.find(p=>p.text==='[e9]').bold);
});
""", {"list": LIST})


if __name__ == "__main__":
    unittest.main()
