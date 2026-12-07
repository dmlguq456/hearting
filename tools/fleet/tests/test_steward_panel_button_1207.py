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
import json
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
const body=[STEWARD,cut('function openPopup(','// What a routes popup shows'),cut('function panelAction(','// Scroll the route box'),cut('let tableTail=','function exact(')].join('\n');
function host(model={}){
  const c={Buffer,setTimeout,clearTimeout,asked:[],answers:[],written:[],closed:0,panelView:view,cols:60,rows:30,table:null,settings:undefined,selection:1,
    epoch:0,empty:false,actionLines:[],panelModel:{tag:'[e9]',steward:false,labels:{},...model},child:{write:d=>c.written.push(String(d))},
    block:{focused:false,leave(){},enter(){},escaped(){}},heldStop(){},queueDisplay(){},queueProjection(){c.projections=(c.projections||0)+1;},
    label:(name,fallback)=>fallback,closePopup(){c.closed++;c.table=null;},popupBack:()=>false,boardOn:()=>false,
    readAction(extra,op){c.asked.push(JSON.parse(JSON.stringify({op,...extra})));return new Promise(done=>c.answers.push(done));}};   // (this realm's objects)
  vm.createContext(c);vm.runInContext(body,c);return c;}
const settle=()=>new Promise(done=>setTimeout(done,40));
// A key as the person types it: the popup takes it whole (nothing is left over for the native).
const press=(c,keys)=>{for(const k of keys){const rest=c.tableInput(Buffer.from(k,'latin1'));assert.equal(rest.length,0,JSON.stringify(k));}};
const text=row=>row.map(p=>p.text).join('');
const head=(o={})=>view.render({width:o.width||36,height:12,side:true,sid:'s',harness:'claude',configuration:{},state:'idle',frame:o.frame||0,
  model:{tag:'[e9]',steward:false,...(o.model||{})},questions:()=>[]});
const run=main=>main().then(()=>process.exit(0)).catch(error=>{console.error(error);process.exit(1);});
"""
LIST = [{"harness": "claude", "sid": A, "tag": "21", "held": True}, {"harness": "opencode", "sid": B, "tag": "34", "held": False},
        {"harness": "codex", "sid": C, "tag": "42", "held": False}]


def node(script, given=None):
    result = subprocess.run(["node", "-e", FIXTURE + script, str(HOST), str(VIEW), json.dumps(given or {})],
                            capture_output=True, text=True, timeout=60)
    if result.returncode:
        raise AssertionError(result.stdout + result.stderr)
    return result.stdout


class Relation:
    """A synthetic relation: the sessions open in this repository, the targets held and the role, and a stand-in for
    `peer-steward` that changes it (or, for a target in `refuse`, arms a watch whose grant is refused: exit code 0)."""

    def __init__(self, steward, held, open_, refuse=()):
        self.steward, self.held, self.open, self.refuse, self.calls = steward, set(held), list(open_), set(refuse), []
        harnesses = {A: "claude", B: "opencode", C: "codex", D: "claude"}
        self.key = {sid: (harnesses[sid], sid) for sid in harnesses}
        relation = self

        class Steward:
            @staticmethod
            def cmd_steward(args):
                relation.calls.append(("steward", args.state))
                relation.steward = args.state == "on"
                print("steward=%s harness=claude session_id=%s" % (args.state, ME))
                return 0

            @staticmethod
            def build_parser():
                return SimpleNamespace(parse_args=lambda argv: SimpleNamespace(cmd=argv[0], target=argv[1]))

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
            def release_steward_target(steward_harness, steward_sid, harness, sid):
                relation.calls.append(("release", "%s:%s" % (harness, sid)))
                relation.held.discard(sid)
                return {"status": "released", "watches": 1, "marker": "removed", "reason": None}

        self.module = Steward

    def choices(self, harness, sid):
        assert (harness, sid) == ("claude", ME)
        keys = [self.key[s] for s in dict.fromkeys([*self.open, *sorted(self.held)])]
        return {"steward": self.steward, "rows": [{"harness": h, "sid": s, "tag": s[-2:], "held": s in self.held} for h, s in keys]}

    def save(self, request, harness="claude"):
        with mock.patch.dict(sys.modules, {"hearting_shell_peer_steward": self.module}), \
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
 assert(!settings.hits.some(h=>h.action==='steward')&&text(settings.rows[0]).startsWith('┌ HEARTING ─'));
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
  results:[{harness:'claude',sid:input.list[0].sid,tag:'21',ok:true,reason:''},{harness:'opencode',sid:input.list[1].sid,tag:'34',ok:false,reason:'repository-limit'}]});
 await settle();
 const rows=c.stewardRows(c.table,40).map(text);
 assert(rows[0].endsWith('[ ] [21] claude  ✓')&&rows[1].endsWith('[ ] [34] opencode  ✕')&&!/[✓✕]/.test(rows[2])&&rows[4]==='✕ [34] opencode · repository-limit',rows.join('\n'));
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
        relation = Relation(False, set(), [B], refuse={B})
        relation.module.cmd_steward = staticmethod(lambda args: (relation.calls.append(("steward", args.state)),
                                                                 print("steward=limited repo=one holders=a,b limit=2", file=sys.stderr)))
        answer = relation.save({"step": "save", "changes": []})
        self.assertEqual((relation.calls, answer["steward"], answer["note"]), ([("steward", "on")], False, "limited"))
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
 press(c,['\x1b']);await settle();assert.equal(c.closed,1);assert.deepEqual(c.written,[]);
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
 press(c,['\x1b']);await settle();assert.equal(c.closed,1);
});
""", {"list": LIST})


if __name__ == "__main__":
    unittest.main()
