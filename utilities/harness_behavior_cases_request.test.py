#!/usr/bin/env python3
"""Offline checks of the peer-request scenarios: registration and the scripted model.

The real-TUI measurement is the scenarios' own run (host-run). These tests run the
scripted model against synthetic request records so a script that could never produce
the specified flow fails here, not in a 40-minute measurement.
"""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
import re
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

import harness_behavior_cases_request as cases
import harness_behavior_scenarios as hb

HERE = Path(__file__).resolve().parent


def show_output(rq, rev, body):
    """What B's `show <rq>` prints for revision ``rev``: the report commands carry that `--rev`."""
    base = f'python3 "$AGENT_HOME/utilities/peer-steward.py" report {rq} --rev {rev}'
    return (f"request={rq} state=open\nrevision={rev} state=current\n"
            f'report-final: {base} --result "<one line>"\n'
            f'report-partial: {base} --partial --result "<one line>"\n'
            f'report-reject: {base} --reject "<reason>"\n'
            f"--- revision {rev} (sealed body) ---\n{body}\n--- end ---")


def record(text, last, kind="user", reply=None, turn=None):
    found = {"text": text, "last_text": last, "last_kind": kind, "reply": reply or {}, "main_index": 0}
    if turn is not None:
        found["turn_text"] = turn
    return found


sys.path.insert(0, str(HERE.parent / "tools"))
from fleet.explorer.grid import _terminal_width  # noqa: E402  (the terminal's own width, as the reader counts)

SOURCE = HERE.parent   # what `panel_layout` reads as the scenario's source, for a run of this module's type
RIGHT = {"folded": False, "side": True, "left": False, "panelColumn": 160, "panelCols": 40}   # 200 x 50, the defaults


def cells(text):
    return sum(_terminal_width(char) for char in text)


def fill(text, width):
    return text + " " * max(0, width - cells(text))


def panel_of(*rows, width=40, label="ROUTE", under=()):
    """A side panel ``width`` cells wide as the shell draws it: its frame, a route box holding ``rows`` (box rows two
    cells in, the box's borders right inside the frame), then ``under`` (MESSAGES and the like) under the box."""
    assert all(cells(row) <= width - 8 for row in rows) and all(cells(row) <= width - 4 for row in under), (rows, under)
    return ["┌" + "─" * (width - 2) + "┐",
            f"│ ╭─ {label} " + "─" * (width - 12 - len(label)) + " ›─╮ │",
            *[f"│ │ {fill(row, width - 8)} │ │" for row in rows],
            "│ ╰" + "─" * (width - 6) + "╯ │",
            *[f"│ {fill(row, width - 4)} │" for row in under],
            "└" + "─" * (width - 2) + "┘"]


def on_screen(panel, talk=(), cols=200, left=False):
    """A whole terminal screen: the conversation and the panel two cells apart, the panel on the right (or the left)
    as ``native-display.cjs`` ``layout`` puts it; the bottom layout's panel (as wide as the window) under the talk."""
    width = cells(panel[0])
    if width >= cols:
        return "\n".join([*talk, *panel])
    native = cols - width - 2
    out = []
    for at in range(max(len(panel), len(talk))):
        said = talk[at] if at < len(talk) else ""
        shown = panel[at] if at < len(panel) else ""
        out.append((fill(shown, width) + "  " + said) if left else (fill(said, native) + "  " + shown))
    return "\n".join(row.rstrip() for row in out)


class RegistrationTest(unittest.TestCase):
    def test_the_scenarios_load_and_are_listed(self):
        hb._load_extra()
        for cls in cases.SCENARIOS:
            self.assertIn(cls.name, hb.SCENARIOS)
        listed = subprocess.run([sys.executable, str(HERE / "harness_behavior_scenarios.py"), "--list"],
                                capture_output=True, text=True, timeout=60,
                                env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"})
        self.assertEqual(listed.returncode, 0, listed.stderr)
        for cls in cases.SCENARIOS:
            self.assertIn(cls.name + "\t", listed.stdout)


class ScriptedModelTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        run = SimpleNamespace(home=SimpleNamespace(workspace=Path(self.tmp.name), env={}))
        self.scenario = cases.RequestFlowScenario()
        self.scenario.target_address = "%1@/tmp/socket"
        self.ctx = self.scenario.make_context(run)
        self.nonce = self.scenario.nonce
        self.rq = "rq-0a1b2c"

    def ask(self, text, last, kind="user", earlier=()):
        return cases.answer(self.ctx, record(text, last, kind), list(earlier))

    def test_a_sends_the_request_once_with_the_title_label_and_body_file(self):
        reply = self.ask("SCENARIO-REQ-A send the request", "SCENARIO-REQ-A send the request")
        self.assertIn("peer-steward.py\" request %1@/tmp/socket", reply.shell)
        self.assertIn("--title", reply.shell)
        self.assertIn("--body-file", reply.shell)
        again = self.ask("SCENARIO-REQ-A send the request", "SCENARIO-REQ-A send the request",
                         earlier=[record("SCENARIO-REQ-A send the request", "x", reply={"shell": reply.shell})])
        self.assertFalse(again.shell)

    def test_b_opens_the_body_only_through_its_own_show_call_then_reports(self):
        line = f"[요청 {self.rq}] [e9] → [e7] │ 검토 제목 {self.nonce} │ 열기: x show {self.rq}"
        shown = self.ask("SCENARIO-WATCH-TARGET INIT\n" + line, line)
        self.assertIn(f"show {self.rq}", shown.shell)
        self.assertNotIn(f"BODY-1-{self.nonce}", line)
        out = show_output(self.rq, 1, f"BODY-1-{self.nonce}")
        partial = self.ask("SCENARIO-WATCH-TARGET INIT\n" + line + out, out, kind="tool")
        # B uses the command `show` printed, `--rev 1` and all.
        self.assertIn("report %s --rev 1 --partial --result" % self.rq, partial.shell)
        self.assertIn("PARTIAL-" + self.nonce, partial.shell)
        done = f"report={self.rq} kind=partial revision=1 late=false state=partial"
        final = self.ask("SCENARIO-WATCH-TARGET " + out + done, done, kind="tool",
                         earlier=[record("SCENARIO-WATCH-TARGET INIT", "x", reply={"shell": partial.shell})])
        self.assertIn(f"report {self.rq} --rev 1 --result", final.shell)
        self.assertIn("FINAL-" + self.nonce, final.shell)

    def test_a_is_woken_by_a_report_line_without_acting(self):
        wake = f"[요청 답 {self.rq}] [e7] │ 검토 │ 일부 │ PARTIAL-{self.nonce} │ 3s │ 본문: show"
        reply = self.ask("SCENARIO-REQ-A send\n" + wake, wake)
        self.assertFalse(reply.shell)
        self.assertIn("saw the report", reply.text)

    def test_the_revision_script_holds_b_busy_then_reports_late_then_final(self):
        run = SimpleNamespace(home=SimpleNamespace(workspace=Path(self.tmp.name), env={}))
        scenario = cases.RequestRevisionCancelScenario()
        scenario.target_address = "%1@/tmp/socket"
        ctx = scenario.make_context(run)
        nonce = scenario.nonce
        out = show_output(self.rq, 1, f"BODY-REV1-{nonce}")
        busy = cases.answer(ctx, record("SCENARIO-WATCH-TARGET " + out, out, "tool"), [])
        self.assertIn("time.sleep", busy.shell)
        earlier = [record("SCENARIO-WATCH-TARGET " + out, out, reply={"shell": busy.shell})]
        # Revision 2's guidance (its own `--rev 2` command) reached B meanwhile, but B reports the
        # work it began with the command revision 1's `show` printed.
        arrived = f"{out}\nPeer request {self.rq} (revision 2): report {self.rq} --rev 2 --result \"<one line>\"\nB-WORK-DONE"
        late = cases.answer(ctx, record(f"SCENARIO-WATCH-TARGET {arrived}", "B-WORK-DONE", "tool"), earlier)
        self.assertIn("LATE-" + nonce, late.shell)
        self.assertIn(f"report {self.rq} --rev 1 --result", late.shell)
        self.assertNotIn("--rev 2", late.shell)
        out2 = show_output(self.rq, 2, f"BODY-REV2-{nonce}")
        final = cases.answer(ctx, record("SCENARIO-WATCH-TARGET " + out + out2, out2, "tool"), earlier)
        self.assertIn(f"report {self.rq} --rev 2 --result", final.shell)
        # Revision 2's line reaches the idle B: it opens the body and reports the final answer.
        line2 = f"[요청 {self.rq} 판2-{nonce}] [e9] │ 판 검토 │ 열기: show {self.rq}"
        shown2 = cases.answer(ctx, record("SCENARIO-WATCH-TARGET " + line2, line2), earlier)
        self.assertIn(f"show {self.rq}", shown2.shell)
        keep = f"request=rq-ffffff state=open\n(sealed body)\nBODY-KEEP-{nonce}"
        held = cases.answer(ctx, record("SCENARIO-WATCH-TARGET " + keep, keep, "tool"), earlier)
        self.assertFalse(held.shell)
        notice = f"[요청 취소 rq-ffffff] [e9] │ 세번째 │ 이유 취소 {nonce}"
        self.assertFalse(cases.answer(ctx, record("SCENARIO-WATCH-TARGET " + notice, notice), earlier).shell)
        step = cases.answer(ctx, record("SCENARIO-REQ-A cancel3 rq-ffffff request=rq-ffffff delivery=x",
                                        "SCENARIO-REQ-A cancel3 rq-ffffff"), [])
        self.assertIn("--cancel", step.shell)
        self.assertIn("rq-ffffff", step.shell)


class HostRunR2Test(ScriptedModelTest):
    """What host-run r2 showed in the scenarios themselves (S1~S7)."""

    BLOCKED_SLEEP = re.compile(r"(^|[;&|]\s*)sleep\s+\d")  # Claude: "Blocked: sleep 25 followed by: ..."

    def test_s1_b_sees_the_request_line_when_codex_puts_its_guidance_after_it(self):
        line = f"[요청 {self.rq}] [e9] → [e7] │ 검토 제목 {self.nonce} │ 열기: x show {self.rq}"
        guidance = f"Peer request {self.rq} from another session. Open its sealed body with this shell command"
        shown = self.ask("SCENARIO-WATCH-TARGET INIT\n" + line + "\n" + guidance, guidance, kind="developer")
        self.assertFalse(shown.shell, "the newest item alone is the guidance, not the line")
        reply = cases.answer(self.ctx, record("SCENARIO-WATCH-TARGET INIT\n" + line + "\n" + guidance, guidance,
                                              kind="developer", turn=line + "\n" + guidance), [])
        self.assertIn(f"show {self.rq}", reply.shell)
        notice = f"[요청 취소 {self.rq}] [e9] │ 제목"
        quiet = cases.answer(self.ctx, record("SCENARIO-WATCH-TARGET x", guidance, kind="developer",
                                              turn=notice + "\n" + guidance), [])
        self.assertIn("noted the cancel", quiet.text)

    def test_s1_a_is_woken_by_a_report_line_that_is_not_the_newest_item(self):
        wake = f"[요청 답 {self.rq}] [e7] │ 검토 │ 최종 │ FINAL-{self.nonce} │ 3s │ 본문: show"
        reply = cases.answer(self.ctx, record("SCENARIO-REQ-A send\n" + wake, "guidance", kind="developer",
                                              turn=wake + "\nguidance"), [])
        self.assertFalse(reply.shell)
        self.assertIn("saw the report", reply.text)

    def test_s3_the_busy_step_is_one_every_harness_runs(self):
        for seconds in (3, 25):
            for shell in (cases.busy_step(seconds), cases.pause(seconds)):
                self.assertFalse(self.BLOCKED_SLEEP.search(shell), shell)
                self.assertTrue(shell.startswith("python3 -c"), shell)
        self.assertIn("print('B-WORK-DONE')", cases.busy_step(25))
        done = subprocess.run(["python3", "-c", "import time; time.sleep(1); print('B-WORK-DONE')"],
                              capture_output=True, text=True, timeout=10)
        self.assertEqual(done.stdout.strip(), "B-WORK-DONE")
        run = SimpleNamespace(home=SimpleNamespace(workspace=Path(self.tmp.name), env={}))
        scenario = cases.RequestRevisionCancelScenario()
        scenario.target_address = "%1@/tmp/socket"
        ctx = scenario.make_context(run)
        out = show_output(self.rq, 1, f"BODY-REV1-{scenario.nonce}")
        busy = cases.answer(ctx, record("SCENARIO-WATCH-TARGET " + out, out, "tool"), [])
        self.assertFalse(self.BLOCKED_SLEEP.search(busy.shell), busy.shell)
        self.assertIn("B-WORK-DONE", busy.shell)
        partial = f"report={self.rq} kind=partial revision=1 late=false state=partial"
        final = cases.answer(self.ctx, record("SCENARIO-WATCH-TARGET " + out + partial, partial, "tool",
                                              reply={}), [record("x", "x", reply={"shell": "--partial"})])
        self.assertFalse(self.BLOCKED_SLEEP.search(final.shell), final.shell)

    def test_s2_the_second_revision_body_path_is_a_path_not_a_function(self):
        run = SimpleNamespace(home=SimpleNamespace(workspace=Path(self.tmp.name), env={}))
        scenario = cases.RequestRevisionCancelScenario()
        scenario.target_address = "%1@/tmp/socket"
        ctx = scenario.make_context(run)
        revise = cases.answer(ctx, record(f"SCENARIO-REQ-A revise {self.rq} request={self.rq}",
                                          f"SCENARIO-REQ-A revise {self.rq} request={self.rq}"), []).shell
        self.assertIn(f"request {self.rq} --rev", revise)
        self.assertIn(str(Path(self.tmp.name) / "rev-2.txt"), revise)
        self.assertNotIn("function", revise)
        self.assertNotIn("<", revise)
        parsed = subprocess.run(["bash", "-n", "-c", revise], capture_output=True, text=True)
        self.assertEqual(parsed.returncode, 0, parsed.stderr)

    def test_s4_the_cancel_before_delivery_is_one_shell_line_with_the_id_from_the_first_output(self):
        run = SimpleNamespace(home=SimpleNamespace(workspace=Path(self.tmp.name), env={}))
        scenario = cases.RequestRevisionCancelScenario()
        scenario.target_address = "%1@/tmp/socket"
        ctx = scenario.make_context(run)
        text = f"SCENARIO-REQ-A send2 {self.rq}"
        step = cases.answer(ctx, record(text, text), []).shell
        self.assertEqual(len(step.splitlines()), 1)
        self.assertIn("request %1@/tmp/socket", step)
        self.assertIn("rev-other.txt", step)
        self.assertIn('request "$rid" --cancel', step)
        self.assertIn("&&", step)
        parsed = subprocess.run(["bash", "-n", "-c", step], capture_output=True, text=True)
        self.assertEqual(parsed.returncode, 0, parsed.stderr)
        # The id extraction reads the first command's own output (`next:` lines and all).
        first_output = "next: nothing to resend\nrequest=rq-abcdef delivery=queued-not-delivered to=[?]\n"
        sed = step[step.index("sed -n"):step.index(") && test")]
        picked = subprocess.run(["bash", "-c", sed], input=first_output, capture_output=True, text=True)
        self.assertEqual(picked.stdout.strip(), "rq-abcdef")
        again = cases.answer(ctx, record(text, text), [record(text, text, reply={"shell": step})])
        self.assertFalse(again.shell)

    def test_s5_only_the_route_boxs_request_line_counts_not_messages_or_conversation(self):
        n = self.nonce
        panel = panel_of(f"→ [67] 검토 제목 {n} · open", "← [df] 다른 제목 · open", f"✓ [67] 검토 제목 {n} · final",
                         # 11-27: a received message wears the same `←` as a received request; MESSAGES is under the box.
                         under=["MESSAGES                         ›", f" ← [67] 검토 제목 {n} · open",
                                f" → [67] 검토 제목 {n} · final"])
        screen = on_screen(panel, [f"  [요청 rq-aaaaaa] [df] → [67] │ 검토 제목 {n} │ 판 1 │ 열기: show rq-aaaaaa",
                                   f"  conversation │ │ ← [67] 검토 제목 {n} · open │ │ quoted by the agent"])
        title = f"검토 제목 {n}"
        self.assertEqual(cases.panel_request_lines(screen, title, "→✓✕", layout=RIGHT),
                         [f"→ [67] 검토 제목 {n} · open", f"✓ [67] 검토 제목 {n} · final"])
        self.assertEqual(cases.panel_request_lines(screen, title, "←", layout=RIGHT), [])
        self.assertEqual(cases.panel_request_lines(screen, "zzzzzz", "→✓✕", layout=RIGHT), [])

    def test_s8_a_title_cut_on_a_narrow_panel_is_still_found_by_its_front_part(self):
        # The real r3 screens' request line (host-run r3, request-flow): the nonce is cut off with the title's end, so
        # the line is found by the recorded title's front part. The r3 panel stood at column 160 of 200.
        talk = ["  ▐▛███▛█   Claude Code"]
        screen = on_screen(panel_of("✓ 검토 제목 1c09… · final answer", "✓ 다른 제목 1c09… · final answer"), talk)
        self.assertEqual(cases.panel_request_lines(screen, ["검토 제목 1c09d3"], "→✓✕", layout=RIGHT),
                         ["✓ 검토 제목 1c09… · final answer"])
        self.assertEqual(cases.panel_request_lines(screen, "검토 제목 1c09d3", "←", layout=RIGHT), [])
        self.assertTrue(all(row[:160].strip() in ("", talk[0].strip()) for row in screen.splitlines()), screen)
        receiver = on_screen(panel_of("← 검토 제목 1c… · partial answer"))
        self.assertEqual(cases.panel_request_lines(receiver, ["검토 제목 1c0908"], "←", layout=RIGHT),
                         ["← 검토 제목 1c… · partial answer"])
        # With the other session's tag and a cut title: `← [b1] 검토 제목 9036… · open`.
        opened = on_screen(panel_of("← [b1] 검토 제목 9036… · open"))
        self.assertEqual(cases.panel_request_lines(opened, ["검토 제목 9036d9"], "←", layout=RIGHT),
                         ["← [b1] 검토 제목 9036… · open"])
        self.assertEqual(cases.panel_request_lines(opened, ["검토 제목 aaaaaa"], "←", layout=RIGHT), [])
        # A whole title and a state with a long word.
        whole = on_screen(panel_of("→ [6e] 짧은 일 · partial answer"))
        self.assertEqual(cases.panel_request_lines(whole, ["짧은 일"], "→", layout=RIGHT), ["→ [6e] 짧은 일 · partial answer"])
        # Outside a route box the same row is not a request line.
        boxless = on_screen(["┌" + "─" * 38 + "┐", "│ │ ✓ 검토 제목 1c09… · final answer │ │", "└" + "─" * 38 + "┘"])
        self.assertEqual(cases.panel_request_lines(boxless, ["검토 제목 1c09d3"], "→✓✕", layout=RIGHT), [])

    def test_s7_the_handoff_steward_runs_under_the_environment_the_shared_resolver_reads(self):
        import dispatch_parent_completion as parent
        for harness in ("claude", "codex", "opencode"):
            scenario = cases.RequestHandoffScenario()
            run = SimpleNamespace(harness=harness, home=SimpleNamespace(
                env={"HOME": "/h", "AGENT_SESSION_ID": "stale", "CLAUDE_CODE_SESSION_ID": "foreign"}))
            env = scenario.caller_env(run, "sid-successor-1")
            self.assertEqual(parent.interactive_parent_identity(env), (harness, "sid-successor-1"), harness)
            self.assertEqual(env["HOME"], "/h")
            # The steward itself reads the same identity (r2: `AGENT_SESSION_ID` alone gave
            # harness `unknown`, so every handoff report was `sender-unknown`).
            script = ("import importlib.util,sys;"
                      "s=importlib.util.spec_from_file_location('ps',sys.argv[1]);m=importlib.util.module_from_spec(s);"
                      "sys.modules['ps']=m;s.loader.exec_module(m);print(m._current_session_identity())")
            found = subprocess.run([sys.executable, "-I", "-c", script, str(HERE / "peer-steward.py")],
                                   env={**env, "PATH": os.environ["PATH"]}, capture_output=True, text=True, timeout=60)
            self.assertEqual(found.stdout.strip(), str(("sid-successor-1", harness)), found.stderr)


# The panel the session shell draws (`panel-view.cjs`), for the reader below: a request, a message with the
# same title and a route, at the sizes a scenario's terminal gives the panel. (12-01: beside the native area the panel is one of three
# tabs: a case's last item names its tab, `work` (the route box, one request in its zone) or `requests` (every request in one box, then MESSAGES).
# 12-02: the work tab shows no request, so beside the native area a request is read in the requests tab's box.)
PANEL_SCRIPT = r"""
const path=require('node:path'),view=require(process.argv[1]);
const cells=s=>[...s].reduce((n,c)=>n+(/[ᄀ-ᅟ⺀-꓏가-힣豈-﫿︰-﹏＀-｠￠-￦]/u.test(c)?2:1),0);
const t=text=>({text}),title='검토 제목 9c4f7d',paint={harness:t('codex'),model_text:t('GPT 5.5'),effort:t('high')};
// (11-27: a closed request keeps its direction after its result, so the requester's closed one is sent: `✓ →`.)
const req=(glyph,kind,status,id='rq-aaaaaa',way=glyph==='→'?'→':'←')=>({id,way,glyph,who:'[b2]',title,status,age:'2m',kind,paint,details:[],body:[]});
const route=(state,glyph)=>({id:'rt-a',title,state,kind:state,shape:'one-shot',kind_word:'code',role:'owner',elapsed:'3m',
  paint:{glyph:t(glyph),harness:t('claude')}});
const opus={harness:t('claude'),model_text:t('claude-opus-5-5'),effort:t('xhigh')};
const done=(name,repo,age,pt=paint)=>({id:'rq-dddddd',way:'→',glyph:'✓',who:'[c2]',...(repo?{repo}:{}),title:name,status:'final answer',age,kind:'request-done',paint:pt,details:[],body:[]});
const english={tab_work:'Work',tab_requests:'Requests',tab_records:'Records'};
const message={way:'←',who:'[b2]',harness:'codex',when:'09:01',kind:'reply',text:title+' · open'};
// A received message whose three lines quote a route box with the request in it (the review's screen, 72 cells).
const quoting=['│ ╭─ ROUTE ─────────── ›─╮ │','│ │ ← [b2] '+title+' · open │ │','│ ╰────────────────────╯ │']
  .map((text,i)=>({...message,when:'09:0'+i,text}));
const cases={
 'message-only':[44,40,true,[],[message],[],'requests'],
 'message-quotes-a-box':[72,40,true,[],quoting,[],'requests'],
 'request-and-message':[44,40,true,[req('←','request-in','open')],[message],[],'requests'],
 'request-and-message-work':[44,40,true,[req('←','request-in','open')],[message],[],'work'],
 // (12-02: on an English screen the tab row reads `Work │ Requests │ Records`, the backend's labels.)
 'request-and-message-en':[44,40,true,[req('←','request-in','open')],[message],[],'requests',english],
 'request-and-message-work-en':[44,40,true,[req('←','request-in','open')],[message],[],'work',english],
 'request-40':[40,40,true,[req('←','request-in','open')],[message],[],'requests'],
 'short-no-rule':[38,8,true,[req('←','request-in','open')],[message],[],'requests'],
 'narrow':[32,8,true,[req('←','request-in','open')],[message],[],'requests'],
 'short-bottom':[38,8,false,[req('←','request-in','open')],[message],[]],
 'bottom':[80,24,false,[req('←','request-in','open')],[message],[]],
 'requester':[44,40,true,[req('→','request-out','partial answer'),req('✓','request-done','final answer','rq-bbbbbb','→')],
   [{...message,way:'→'}],[route('done','✓')],'requests'],
 'requester-bottom':[80,24,false,[req('→','request-out','partial answer'),req('✓','request-done','final answer','rq-bbbbbb','→')],
   [{...message,way:'→'}],[route('done','✓')]],
 'requester-closed':[44,40,true,[req('✓','request-done','final answer','rq-bbbbbb','→')],[{...message,way:'→'}],[route('done','✓')],'requests'],
 'requester-no-request':[44,40,true,[],[{...message,way:'→'}],[route('done','✓')]],
 // (11-27, review of #1905: a closed request whose title begins with an arrow, an older record with no tag and no direction,
 // and a newer one that carries its direction; the bottom layout at 44 cells.)
 'arrow-title-old':[44,24,false,[{id:'rq-cccccc',glyph:'✓',title:'→ Move patch',status:'final answer',age:'2m',kind:'request-done',details:[],body:[]}],[],[]],
 'arrow-title-new':[44,24,false,[{id:'rq-cccccc',glyph:'✓',way:'→',title:'→ Move patch',status:'final answer',age:'2m',kind:'request-done',details:[],body:[]}],[],[]],
 // (11-30, second review of #2028: a finished request is its mark alone; the other session's repository, a `·` in the title and the
 // age a cell behind the title are all on the row.)
 'done-repo-bottom-38':[38,14,false,[done('Move patch','other-sample','2m')],[],[]],
 'done-repo-side-38':[38,11,true,[done('Move patch','other-sample','2m')],[],[],'requests'],
 'done-dot-80':[80,14,false,[done('Move patch · retest','','2m')],[],[]],
 // (12-01: the head is shorter by the model and effort, so the age's own threshold moved: at 42 it is gone, from 43 it stands.)
 'done-age-42':[42,14,false,[done(title,'','3m',opus)],[],[]],
 'done-age-43':[43,14,false,[done(title,'','3m',opus)],[],[]],
};
const out={};
for(const [name,[width,height,side,requests,messages,routes,tab,labels]] of Object.entries(cases)){
 const v=view.render({width,height,side,tab,model:{route_count:routes.length,routes,requests,messages,styles:{},...(labels?{labels}:{})},state:'working',
   frame:1000,since:990,cellWidth:cells,configuration:{side_width:width},background:''});
 out[name]=v.rows.map(r=>r.map(p=>p.text).join(''));
}
console.log(JSON.stringify(out));
"""


class PanelRequestLinesTest(unittest.TestCase):
    """The scenario reads the request lines from the panel the session shell draws: the screen cut to the panel's
    columns first, then the route box right inside the panel's frame (11-27: a received message in MESSAGES wears the
    same `←` as a received request, and a conversation or a message may quote a whole route box)."""

    TITLE = "검토 제목 9c4f7d"
    BOX = ["│ ╭─ ROUTE ─────────── ›─╮ │", f"│ │ ← [b2] {TITLE} · open │ │", "│ ╰────────────────────╯ │"]
    TALK = [f"  에이전트가 적은 줄: │ │ ← [b2] {TITLE} · open │ │", "  ▐▛███▛█   Claude Code"]

    @classmethod
    def setUpClass(cls):
        import json
        found = subprocess.run(["node", "-e", PANEL_SCRIPT, str(HERE / "session-shell" / "panel-view.cjs")],
                               capture_output=True, text=True, timeout=60)
        if found.returncode:
            raise AssertionError(found.stderr)
        cls.panels = json.loads(found.stdout)

    def lines(self, name, marks="←", *, talk=None, left=False, cols=200, folded=False):
        """The reader over ``name``'s panel on a whole screen ``cols`` wide beside ``talk`` (right of it, or left with
        ``left``), told where the host placed the panel (as ``native-display.cjs`` ``layout`` gives it)."""
        panel = self.panels[name]
        self.assertTrue(panel[0].startswith("┌") and panel[-1].startswith("└"), "\n".join(panel))
        width = cells(panel[0])
        screen = on_screen(panel, self.TALK if talk is None else talk, cols, left)
        layout = {"folded": folded, "panelColumn": 0 if left or width >= cols else cols - width, "panelCols": width}
        return cases.panel_request_lines(screen, [self.TITLE], marks, layout=layout)

    def test_a_received_message_with_the_request_title_is_not_a_request(self):
        # (The first review's screen: no request, a received message whose text reads like a request line.)
        self.assertTrue(any(f"← [b2] {self.TITLE} · open" in row for row in self.panels["message-only"]),
                        "\n".join(self.panels["message-only"]))
        self.assertEqual(self.lines("message-only"), [])

    def test_a_route_box_quoted_in_messages_or_the_conversation_is_not_the_panels(self):
        # (a) No request: three received messages in a 72-cell panel quote a route box with the request in it.
        rows = self.panels["message-quotes-a-box"]
        self.assertTrue(any("╭─ ROUTE" in row for row in rows) and not any(row.startswith("│ ╭─") for row in rows),
                        "\n".join(rows))
        self.assertEqual(self.lines("message-quotes-a-box"), [])
        # (b) No request: the conversation beside the panel quotes the same box.
        self.assertEqual(self.lines("message-only", talk=["  " + line for line in self.BOX]), [])
        # (c) A request: the conversation's quoted bottom border stands on the same screen row as the real box's
        # first inner row, which must not close the panel's box.
        panel = self.panels["request-and-message"]
        top = next(i for i, row in enumerate(panel) if row.startswith("│ ╭─ 1 REQUESTS "))
        talk = [""] * (top + 1) + ["  " + self.BOX[2]]
        self.assertEqual(self.lines("request-and-message", talk=talk), [f"← [b2] {self.TITLE} · open"])

    def test_the_request_is_counted_once_with_the_panel_on_either_side(self):
        # (12-01: the head names the harness alone, the paint's model and effort stand unused.)
        rows = self.panels["request-and-message"]
        self.assertTrue(any(row.startswith("│ │ ← [b2] codex") for row in rows), "\n".join(rows))
        self.assertEqual(self.lines("request-and-message"), [f"← [b2] {self.TITLE} · open"])
        self.assertEqual(self.lines("request-and-message", left=True, talk=self.TALK + ["  " + line for line in self.BOX]),
                         [f"← [b2] {self.TITLE} · open"])

    def test_a_short_or_narrow_panel_drops_the_rule_and_cuts_the_title(self):
        # (12-02: beside the native area the request stands in the requests tab's `1 REQUESTS` box, which has no rule, on its one row with the
        # title cut; under the native area, short of rows, the route box drops its request rule and the request takes the one row.)
        for name in ("short-no-rule", "narrow", "short-bottom"):
            rows = self.panels[name]
            top = next(i for i, row in enumerate(rows) if row.startswith("│ ╭─ "))
            bottom = next(i for i in range(top, len(rows)) if rows[i].startswith("│ ╰"))
            self.assertTrue(rows[top].startswith("│ ╭─ 1 REQUESTS " if name != "short-bottom" else "│ ╭─ route "), "\n".join(rows))
            self.assertEqual(bottom - top, 2, "\n".join(rows))   # the request alone, on one row: no rule above it
            self.assertFalse(any("─ request ─" in row for row in rows), "\n".join(rows))
            self.assertTrue("…" in rows[top + 1] and rows[top + 1].startswith("│ │ ← [b2]"), "\n".join(rows))
            found = self.lines(name, cols=38 if name == "short-bottom" else 200, talk=() if name == "short-bottom" else None)
            self.assertEqual(len(found), 1, (name, found, rows))
            self.assertTrue(found[0].startswith("← [b2] 검") and "…" in found[0] and found[0].endswith(" · open"),
                            (name, found))

    def test_a_title_that_begins_with_an_arrow_is_told_from_the_direction_after_the_result(self):
        # Review of #1905 (🔴4): the arrow after a closed request's result is its direction only where the words after it still
        # read as a recorded title; an older record drew none, and its title may begin with an arrow itself.
        title = ["→ Move patch"]
        old = on_screen(panel_of("✓ → Move patch · final answer"))
        self.assertEqual(cases.panel_request_lines(old, title, "→✓✕", layout=RIGHT), ["✓ → Move patch · final answer"])
        new = on_screen(panel_of("✓ → → Move patch · final answer"))
        self.assertEqual(cases.panel_request_lines(new, title, "→✓✕", layout=RIGHT), ["✓ → → Move patch · final answer"])
        tagged = on_screen(panel_of("✓ ← [b2] Move patch · final", "✓ [b2] Move patch · final"))
        self.assertEqual(cases.panel_request_lines(tagged, ["Move patch"], "→✓✕", layout=RIGHT),
                         ["✓ ← [b2] Move patch · final", "✓ [b2] Move patch · final"])
        # The rows the panel draws for them, read as the scenario reads them (44 cells, the bottom layout).
        for name, want in (("arrow-title-old", "✓ → Move patch"), ("arrow-title-new", "✓ → → Move patch")):   # (11-30: a finished request has no status word)
            panel = self.panels[name]
            self.assertTrue(any(want in row for row in panel), "\n".join(panel))
            layout = {"folded": False, "panelColumn": 0, "panelCols": cells(panel[0])}
            self.assertEqual(cases.panel_request_lines(on_screen(panel, (), 44), title, "→✓✕", layout=layout), [want], name)

    def test_a_finished_request_with_no_status_is_read_to_the_end_of_its_row(self):
        # Second review of #2028 (🔴4): each is the panel's own drawing of a finished request, read for its recorded title.
        for name, titles, cols in (("done-repo-bottom-38", ["Move patch"], 38), ("done-repo-side-38", ["Move patch"], 38),
                                   ("done-dot-80", ["Move patch · retest"], 80), ("done-age-42", [self.TITLE], 42),
                                   ("done-age-43", [self.TITLE], 43)):
            with self.subTest(name=name):
                panel = self.panels[name]
                self.assertTrue(any("✓ →" in row for row in panel), (name, "\n".join(panel)))
                layout = {"folded": False, "panelColumn": 0, "panelCols": cells(panel[0])}
                found = cases.panel_request_lines(on_screen(panel, (), cols), titles, "→✓✕", layout=layout)
                self.assertEqual(len(found), 1, (name, found, "\n".join(panel)))
                self.assertTrue(found[0].startswith("✓ → [c2]"), (name, found))
                # a title the request does not have reads nothing
                self.assertEqual(cases.panel_request_lines(on_screen(panel, (), cols), ["Other title"], "→✓✕", layout=layout), [], name)

    def test_the_bottom_layout_reads_the_one_row_form_under_the_conversation(self):
        # An 80-column window: the panel stands under the native area, as wide as the window.
        self.assertEqual(self.lines("bottom", cols=80, talk=["  " + line for line in self.BOX]),
                         [f"← [b2] {self.TITLE} · open"])

    def test_the_reviews_four_screens_read_only_what_the_host_placed(self):
        panel = self.panels["request-40"]
        head = next(i for i, row in enumerate(panel) if row.startswith("│ │ ← [b2]"))
        # (a) The default 200 x 50 window, a 40-cell panel on the right: the conversation on the request's head row
        # ends in a decomposed `가` (U+1100 U+1161: two cells for the terminal, three by East Asian width).
        decomposed = " " * 156 + "\u1100\u1161"
        self.assertEqual(cells(decomposed), 158)
        self.assertEqual(self.lines("request-40", talk=[""] * head + [decomposed]), [f"← [b2] {self.TITLE} · open"])
        # (b) The panel on the left, a short conversation: the screen's widest row is not the window.
        self.assertEqual(self.lines("request-40", left=True, talk=["hello"]), [f"← [b2] {self.TITLE} · open"])
        # (c) The panel folded to its strip, the conversation quoting a whole 40-cell panel from column 161.
        quoted = "\n".join([*(" " * 160 + row for row in panel), "  folded strip ▴"])
        folded = {"folded": True, "side": False, "left": False, "panelColumn": 0, "panelCols": 200}
        self.assertEqual(cases.panel_request_lines(quoted, [self.TITLE], "←", layout=folded), [])
        self.assertEqual(cases.panel_request_lines(quoted, [self.TITLE], "←", layout=RIGHT),
                         [f"← [b2] {self.TITLE} · open"])   # (the same screen, were the panel open there)
        # Folded, the panel's place is the whole window: a quote from the row's start is still the conversation's.
        at_start = "\n".join([*panel, "  folded strip ▴"])
        self.assertEqual(cases.panel_request_lines(at_start, [self.TITLE], "←", layout=folded), [])
        # (d) Without the host's placement the reader does not read.
        with self.assertRaises(TypeError):
            cases.panel_request_lines(quoted, [self.TITLE], "←")
        with self.assertRaises(KeyError):
            cases.panel_request_lines(quoted, [self.TITLE], "←", layout={"folded": False})

    def test_with_no_request_record_no_line_is_read_and_no_placement_asked(self):
        scenario = cases.RequestFlowScenario()
        scenario.records = lambda run: {}
        scenario.panel_layout = lambda *args: self.fail("asked the host for a placement with no request made")
        scenario.target_tui = SimpleNamespace(screen=lambda: "receiver screen")
        with tempfile.TemporaryDirectory() as out:
            run = SimpleNamespace(tui=SimpleNamespace(screen=lambda: "requester screen"), output=out, harness="claude")
            shown = scenario.panels(run, "open")
        self.assertEqual((shown["requester"], shown["receiver"]), ([], []))
        self.assertTrue(Path(shown["receiver_screen_file"]).name.startswith("panel-open-receiver"))

    def test_a_window_started_without_the_session_shell_has_no_panel_to_read(self):
        scenario = cases.RequestFlowScenario()
        record = {"title": "t", "requester": {"session_id": "sid-a"}, "recipient": {"session_id": "sid-b"}}
        scenario.records = lambda run: {"rq-aaaaaa": record}
        asked = []
        scenario.panel_layout = lambda run, tui, sid: asked.append(sid) or {"folded": True, "panelColumn": 0, "panelCols": 200}
        shell = ["/usr/bin/python3", "/src/utilities/session-shell/entry.py", "--", "/bin/claude"]
        scenario.target_tui = SimpleNamespace(screen=lambda: "native only", argv=["/bin/claude"])
        with tempfile.TemporaryDirectory() as out:
            run = SimpleNamespace(tui=SimpleNamespace(screen=lambda: "", argv=shell), output=out, harness="claude")
            shown = scenario.panels(run, "open")
        self.assertEqual((shown["requester"], shown["receiver"], asked), ([], [], ["sid-a"]))

    def test_the_scenario_passes_the_hosts_own_placement(self):
        """``panel_layout`` asks the window's host (its binding for the session, its ``status``) and tmux (the pane
        size), and hands them to the host's own ``native-display.cjs`` ``layout``; what it cannot get is an error."""
        from unittest import mock
        import session_shell
        import harness_behavior_cases_session_upgrade as upgrade
        scenario = cases.RequestFlowScenario()

        class Run:
            harness = "claude"
        run = Run()
        with tempfile.TemporaryDirectory() as home:
            run.home = SimpleNamespace(env={"HOME": home, "XDG_CONFIG_HOME": home})
            tui = SimpleNamespace(_tmux=lambda *args: SimpleNamespace(stdout="200 50\n"))
            seats = [{"sid": "sid-other"}, {"sid": "sid-a"}]
            for expanded, want in ((True, {"folded": False, "side": True, "panelColumn": 160, "panelCols": 40}),
                                   (False, {"folded": True, "side": False, "panelColumn": 0, "panelCols": 200})):
                answer = {"ok": True, "expanded": expanded}
                with mock.patch.object(upgrade, "bindings", lambda env, harness: seats), \
                        mock.patch.object(session_shell, "control", lambda binding, op: answer if binding["sid"] == "sid-a" else {}):
                    found = scenario.panel_layout(run, tui, "sid-a")
                self.assertEqual({key: found[key] for key in want}, want)
            with mock.patch.object(upgrade, "bindings", lambda env, harness: seats), \
                    mock.patch.object(session_shell, "control", lambda binding, op: {"ok": False, "reason": "control-unavailable"}):
                with self.assertRaises(RuntimeError):
                    scenario.panel_layout(run, tui, "sid-a")
            with mock.patch.object(upgrade, "bindings", lambda env, harness: seats), self.assertRaises(StopIteration):
                scenario.panel_layout(run, tui, "sid-unknown")
            with mock.patch.object(upgrade, "bindings", lambda env, harness: seats), \
                    mock.patch.object(session_shell, "control", lambda binding, op: {"ok": True, "expanded": True}), \
                    self.assertRaises(AttributeError):
                scenario.panel_layout(run, SimpleNamespace(), "sid-a")

    def test_a_finished_route_with_the_same_title_is_not_a_closed_request(self):
        # (12-02: beside the native area every request stands in the requests tab's `N REQUESTS` box, the open one first, and the
        # work tab shows none: the finished route there is read as nothing. Under the native area the route and both requests share the
        # route box, and only the requests are read.)
        self.assertEqual(self.lines("requester", "→✓✕"), [f"→ [b2] {self.TITLE} · partial answer", f"✓ → [b2] {self.TITLE}"])
        self.assertEqual(self.lines("requester-closed", "→✓✕"), [f"✓ → [b2] {self.TITLE}"])   # (11-30: a finished request has `✓` alone)
        rows = self.panels["requester-no-request"]
        self.assertTrue(any(row.startswith("│ │ ✓ ") for row in rows), "\n".join(rows))
        self.assertEqual(self.lines("requester-no-request", "→✓✕"), [])
        rows = self.panels["requester-bottom"]
        self.assertTrue(any(row.startswith("│ │ ✓ ") and self.TITLE in row and "[b2]" not in row for row in rows), "\n".join(rows))
        self.assertEqual(self.lines("requester-bottom", "→✓✕", cols=80, talk=()),
                         [f"→ [b2] {self.TITLE} · partial answer", f"✓ → [b2] {self.TITLE}"])

    def test_the_scenario_shows_the_requests_tab_before_it_reads(self):
        # 12-02: a window with the session shell is pressed on the requests tab's name in its tab row (an SGR press and release where the
        # name's first cell stands), in the screen language (Korean `요청`, English `Requests`: the catalog's names), and the screen read after
        # it; with no tab row (a window without a panel beside it) nothing is pressed.
        from unittest import mock
        for work_name, shown_name, word in (("request-and-message-work", "request-and-message", "│ 요청"),
                                            ("request-and-message-work-en", "request-and-message-en", "│ Requests")):
            with self.subTest(word=word):
                work, shown, pressed = on_screen(self.panels[work_name]), on_screen(self.panels[shown_name]), []
                self.assertFalse(any("[b2]" in row for row in self.panels[work_name]), "\n".join(self.panels[work_name]))
                screens = iter([work, shown])
                tui = SimpleNamespace(screen=lambda: next(screens), _tmux=lambda *argv: pressed.append(argv))
                width = cells(self.panels[shown_name][0])
                placed = {"folded": False, "side": True, "panelColumn": 200 - width, "panelCols": width}
                with mock.patch.object(cases.time, "sleep", lambda seconds: None):
                    self.assertEqual(cases.RequestFlowScenario.requests_tab(tui, placed), shown)
                row = next(i for i, line in enumerate(work.splitlines()) if word in line)
                line = work.splitlines()[row]
                column = cells(line[:line.index(word) + 2]) + 1
                self.assertEqual(pressed, [("send-keys", "-t", "scenario", "-l", f"\x1b[<0;{column};{row + 1}M\x1b[<0;{column};{row + 1}m")])
                self.assertEqual(cases.panel_request_lines(shown, [self.TITLE], "←", layout=placed), [f"← [b2] {self.TITLE} · open"])
                self.assertEqual(cases.panel_request_lines(work, [self.TITLE], "←", layout=placed), [])
        pressed = []
        bare = SimpleNamespace(screen=lambda: "only the conversation", _tmux=lambda *argv: pressed.append(argv))
        self.assertEqual(cases.RequestFlowScenario.requests_tab(bare, RIGHT), "only the conversation")
        self.assertEqual(pressed, [])

    def test_the_scenario_presses_the_tab_row_in_the_panel_alone(self):
        # 12-02 (the review of the work tab's boxes): the tab row is looked for in the panel's cells where its host placed it, so a
        # conversation row that reads the same words (`작업 1 │ 요청 1 │ 기록`, `Work 1 │ Requests 1 │ Records`), on every row beside the panel
        # and above its tab row, is never pressed: the press is the panel's tab row's, on either side of the conversation; under the
        # native area and folded the panel has no tab row and nothing is pressed.
        from unittest import mock
        for work_name, word in (("request-and-message-work", "│ 요청"), ("request-and-message-work-en", "│ Requests")):
            panel = self.panels[work_name]
            width, at = cells(panel[0]), next(i for i, row in enumerate(panel) if word in row)
            said = "  " + panel[at].strip("│ ")
            for left in (False, True):
                with self.subTest(word=word, left=left):
                    screen, pressed = on_screen(panel, [said] * (len(panel) + 2), left=left), []
                    self.assertTrue(all(word in row for row in screen.splitlines()), screen)
                    tui = SimpleNamespace(screen=lambda: screen, _tmux=lambda *argv: pressed.append(argv))
                    placed = {"folded": False, "side": True, "panelColumn": 0 if left else 200 - width, "panelCols": width}
                    with mock.patch.object(cases.time, "sleep", lambda seconds: None):
                        cases.RequestFlowScenario.requests_tab(tui, placed)
                    column = placed["panelColumn"] + cells(panel[at][:panel[at].index(word) + 2]) + 1
                    self.assertEqual(pressed, [("send-keys", "-t", "scenario", "-l", f"\x1b[<0;{column};{at + 1}M\x1b[<0;{column};{at + 1}m")])
            for placed in ({"folded": False, "side": False, "panelColumn": 0, "panelCols": 200},
                           {"folded": True, "side": False, "panelColumn": 0, "panelCols": 200}):
                screen, pressed = on_screen(panel, [said] * 3), []
                tui = SimpleNamespace(screen=lambda: screen, _tmux=lambda *argv: pressed.append(argv))
                self.assertEqual(cases.RequestFlowScenario.requests_tab(tui, placed), screen)
                self.assertEqual(pressed, [])


class FlowVerdictTest(unittest.TestCase):
    """The request-flow verdict, from scripted evidence (S6): declared limits are ``gap`` only
    outside the session shell for Claude and OpenCode; the body and the attribution never are."""

    def run_flow(self, harness, *, shell, line=True, consumed=True, wakes=(1, 1), kinds=("partial", "final"),
                 reporters=("B", "B"), body_in_line=False, panels=True):
        scenario = cases.RequestFlowScenario()
        scenario.target_tui = SimpleNamespace(screen=lambda: "")
        scenario.target_address = "%1@/tmp/socket"
        rid, body = "rq-0a1b2c", f"BODY-1-{scenario.nonce}"
        b_line = {"text": body if body_in_line else "x", "last_text": "", "turn_text": f"[요청 {rid}] x",
                  "main_index": 1, "last_kind": "user", "reply": {}}
        b_body = {"text": "", "last_text": "", "turn_text": f"(sealed body)\n{body}", "main_index": 2,
                  "last_kind": "tool", "reply": {}}
        a_wakes = ([{"text": "", "last_text": "", "turn_text": f"[요청 답 {rid}] │ 일부", "main_index": 3,
                     "last_kind": "user", "reply": {}}] * wakes[0]
                   + [{"text": "", "last_text": "", "turn_text": f"[요청 답 {rid}] │ 최종", "main_index": 4,
                       "last_kind": "user", "reply": {}}] * wakes[1])
        record_ = {"state": "final", "recipient": {"session_id": "B"},
                   "reports": [{"kind": kind, "reporter": {"session_id": who}} for kind, who in zip(kinds, reporters)]}
        scenario.records = lambda run: {rid: record_}
        scenario.b_requests = lambda run: ([b_line] if line else []) + ([b_body] if consumed else [])
        scenario.a_requests = lambda run: a_wakes
        scenario.start_a = lambda run, text: None
        scenario.wait_state = lambda run, request_id, state, timeout=90: True
        shown = {"requester": ["→ [67] x · open"], "receiver": ["← [df] x · open"]} if panels else {"requester": [], "receiver": []}
        scenario.panels = lambda run, tag: ({**shown, "requester": ["✓ [67] x · final"]} if tag == "closed" and panels else shown)
        run = SimpleNamespace(harness=harness, evidence={"session_shell": {}} if shell else {}, notes=[],
                              main_requests=lambda: [], note=lambda text: run.notes.append(text))
        saved = cases.wait_for, cases.time.sleep
        cases.wait_for, cases.time.sleep = (lambda predicate, timeout, step=0.5: predicate()), (lambda _s: None)
        try:
            return scenario.drive(run), run.notes
        finally:
            self.last_evidence = run.evidence
            cases.wait_for, cases.time.sleep = saved

    def test_a_complete_flow_passes(self):
        for harness in ("claude", "codex", "opencode"):
            self.assertEqual(self.run_flow(harness, shell=True)[0], "pass", harness)

    def test_a_receiver_at_rest_outside_the_shell_is_the_declared_limit_for_claude_and_opencode(self):
        verdict, notes = self.run_flow("claude", shell=False, line=False, consumed=False, wakes=(0, 0), kinds=())
        self.assertEqual(verdict, "gap")
        self.assertIn("PG-59 outside the session shell", " ".join(notes))
        self.assertEqual(self.run_flow("opencode", shell=False, line=False, consumed=False,
                                       wakes=(0, 0), kinds=())[0], "gap")

    def test_the_same_miss_is_a_fail_for_codex_and_on_the_shell(self):
        self.assertEqual(self.run_flow("codex", shell=False, line=False, consumed=False, wakes=(0, 0), kinds=())[0], "fail")
        self.assertEqual(self.run_flow("claude", shell=True, line=False, consumed=False, wakes=(0, 0), kinds=())[0], "fail")
        self.assertEqual(self.run_flow("opencode", shell=True, wakes=(1, 0))[0], "fail")

    def test_an_opencode_requester_not_woken_by_the_final_report_is_a_gap_outside_the_shell(self):
        self.assertEqual(self.run_flow("opencode", shell=False, wakes=(1, 0))[0], "gap")

    def test_the_body_and_the_attribution_are_never_a_declared_limit(self):
        self.assertEqual(self.run_flow("claude", shell=False, consumed=False)[0], "fail")
        self.assertEqual(self.run_flow("claude", shell=False, body_in_line=True)[0], "fail")
        self.assertEqual(self.run_flow("claude", shell=False, reporters=("B", "someone"))[0], "fail")
        self.assertEqual(self.run_flow("opencode", shell=False, wakes=(2, 1))[0], "fail")

    def test_a_flow_without_the_route_box_lines_is_a_gap(self):
        self.assertEqual(self.run_flow("codex", shell=True, panels=False)[0], "gap")


    def test_s13_no_session_shell_means_no_panel_assertion(self):
        # r5 tmux-noshim Codex: every flow assertion passed and only the (absent) panel line made it a gap.
        for harness in ("claude", "codex", "opencode"):
            verdict, notes = self.run_flow(harness, shell=False, panels=False)
            self.assertEqual(verdict, "pass", (harness, notes))
        verdict, _notes = self.run_flow("codex", shell=False, panels=False)
        self.assertEqual(verdict, "pass")
        self.assertEqual(self.last_evidence["panel"], "not-applicable (no session shell)")
        # With the shell, the panel is still asserted.
        self.assertEqual(self.run_flow("codex", shell=True, panels=False)[0], "gap")
        self.assertNotIn("panel", self.last_evidence)


class RevisionCancelVerdictTest(unittest.TestCase):
    """The cancel-before-delivery verdict (S9) and revision 2's body consumption (P5): Claude and
    OpenCode keep the strict form; Codex's native queue takes a line at once (PG-59), so its cancel
    is judged as a cancel after delivery."""

    def run_it(self, harness, notice, *, reached=False, cancel_line=True, stop_word=False, rev2=True,
               closed=True, other_state="cancelled"):
        scenario = cases.RequestRevisionCancelScenario()
        scenario.target_tui = SimpleNamespace(screen=lambda: "")
        scenario.target_address = "%1@/tmp/socket"
        first, other, third = "rq-111111", "rq-222222", "rq-333333"
        nonce = scenario.nonce
        index = iter(range(1, 100))

        def b(text, kind="user"):
            return {"text": "", "last_text": "", "turn_text": text, "main_index": next(index),
                    "last_kind": kind, "reply": {"shell": "time.sleep"} if "sleep" in text else {}}

        b_turns = [b("python3 time.sleep"), b(f"(sealed body)\nBODY-KEEP-{nonce}", "tool")]
        if rev2:
            b_turns.append(b(f"(sealed body)\nBODY-REV2-{nonce}", "tool"))
        if reached:
            b_turns.append(b(f"[요청 {other} 판1] x"))
        if reached and cancel_line:
            b_turns.append(b(f"[요청 취소 {other}] x" + (" 멈춰" if stop_word else "")))
        b_turns.append(b(f"[요청 취소 {third}] x"))
        records = {
            first: {"state": "open", "revisions": [{}, {}], "reports": [{"late": True, "revision": 1, "kind": "final"}]},
            other: {"state": other_state, "revisions": [{"transfer_ref": "r" * 32}]},
            third: {"state": "cancelled", "revisions": [{}]}}
        a_turns = [{"text": "", "last_text": "", "turn_text":
                    f"request={other} state=cancelled notice={notice}", "main_index": 90,
                    "last_kind": "tool", "reply": {}}]
        scenario.records = lambda run: records
        scenario.b_requests = lambda run: b_turns
        scenario.a_requests = lambda run: a_turns
        scenario.start_a = lambda run, text: None
        scenario.wait_state = lambda run, request_id, state, timeout=90: True
        scenario.panels = lambda run, tag: {}
        scenario.duty = lambda run, ref: {"observation": {"reason": "request-withdrawn" if closed else ""}}
        run = SimpleNamespace(harness=harness, evidence={}, notes=[], main_requests=lambda: [],
                              note=lambda text: run.notes.append(text))
        saved = cases.wait_for, cases.time.sleep
        cases.wait_for, cases.time.sleep = (lambda predicate, timeout, step=0.5: predicate()), (lambda _s: None)
        try:
            return scenario.drive(run), run.notes, run.evidence
        finally:
            cases.wait_for, cases.time.sleep = saved

    def test_claude_and_opencode_judge_a_cancel_before_delivery_strictly(self):
        for harness in ("claude", "opencode"):
            self.assertEqual(self.run_it(harness, "not-needed")[0], "pass", harness)
            self.assertEqual(self.run_it(harness, "queued-not-delivered", reached=True)[0], "fail", harness)
            self.assertEqual(self.run_it(harness, "not-needed", reached=True)[0], "fail", harness)

    def test_s9_codex_native_queue_makes_it_a_cancel_after_delivery(self):
        verdict, notes, ev = self.run_it("codex", "queued-not-delivered", reached=True)
        self.assertEqual(verdict, "pass", ev)
        self.assertIn("codex native queue accepted it at once (PG-59)", " ".join(notes))
        self.assertEqual(self.run_it("codex", "delivered", reached=True)[0], "pass")
        # The three assertions: the cancel line after the request line, `cancelled`, no "멈".
        self.assertEqual(self.run_it("codex", "queued-not-delivered", reached=True, cancel_line=False)[0], "fail")
        self.assertEqual(self.run_it("codex", "queued-not-delivered", reached=True, stop_word=True)[0], "fail")
        self.assertEqual(self.run_it("codex", "queued-not-delivered", reached=True, other_state="open")[0], "fail")
        # Codex that did withdraw it before delivery keeps the strict form too.
        self.assertEqual(self.run_it("codex", "not-needed")[0], "pass")

    def test_revision_2_body_must_be_consumed_after_the_late_report(self):
        verdict, _notes, ev = self.run_it("claude", "not-needed", rev2=False)
        self.assertEqual(verdict, "fail")
        self.assertFalse(ev["rev2_body_consumed"])


class HostRunR5Test(unittest.TestCase):
    """What host-run r5 showed in the scenarios themselves (S11~S13; S13 is in FlowVerdictTest)."""

    RQ = "rq-94a8a6"

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def context(self, harness="claude"):
        run = SimpleNamespace(harness=harness, home=SimpleNamespace(workspace=Path(self.tmp.name), env={}))
        scenario = cases.RequestRevisionCancelScenario()
        scenario.target_address = "%1@/tmp/socket"
        return scenario, scenario.make_context(run)

    def test_s11_b_opens_and_reports_the_revision_2_line_it_already_received(self):
        scenario, ctx = self.context()
        nonce, rq = scenario.nonce, self.RQ
        line1 = (f"[요청 {rq}] [c1] → [a0] │ 판 검토 {nonce} │ 판 1 판1-{nonce} │ 본문 1줄 │ 열기: python3 "
                 f'"$AGENT_HOME/utilities/peer-steward.py" show {rq}\n\n(peer-from: claude [c1] ; ref=1)')
        line2 = line1.replace("판 1 판1-", "판 2 판2-")
        out1 = show_output(rq, 1, f"BODY-REV1-{nonce}")
        mark = "SCENARIO-WATCH-TARGET\n"
        # r5 Claude, in its real order. [3] revision 1's line -> show.
        t3 = cases.answer(ctx, record(mark + line1, line1), [])
        self.assertIn(f"show {rq}", t3.shell)
        # [4] the show output -> the busy step.
        text4 = mark + line1 + "\n" + out1
        t4 = cases.answer(ctx, record(text4, "toolu\ntool_result\n" + out1, "tool"),
                          [record(mark + line1, line1, reply={"shell": t3.shell}, turn=line1)])
        self.assertIn("time.sleep", t4.shell)
        earlier = [record(mark + line1, line1, reply={"shell": t3.shell}, turn=line1),
                   record(text4, out1, "tool", reply={"shell": t4.shell}, turn=out1)]
        # [9] `B-WORK-DONE` comes with the revision 2 line (a hook context, outside the turn's tool
        # result): the late report on revision 1, with revision 1's own command.
        text9 = text4 + f"\nB-WORK-DONE\nPostToolUse:Bash hook additional context: {line2}"
        t9 = cases.answer(ctx, record(text9, "toolu\ntool_result\nB-WORK-DONE", "tool", turn="B-WORK-DONE"), earlier)
        self.assertIn(f"report {rq} --rev 1 --result", t9.shell)
        earlier.append(record(text9, "B-WORK-DONE", "tool", reply={"shell": t9.shell}, turn="B-WORK-DONE"))
        # [10] the late report's result: nothing opens revision 2 yet -> now B shows the request.
        done = f"report={rq} kind=final revision=1 late=true state=open delivery=queued-not-delivered"
        text10 = text9 + "\n" + done
        t10 = cases.answer(ctx, record(text10, done, "tool", turn=done), earlier)
        self.assertEqual(t10.shell, f'{cases.STEWARD} show {rq}')
        earlier.append(record(text10, done, "tool", reply={"shell": t10.shell}, turn=done))
        # The show prints revision 2: B reports it with `--rev 2`.
        out2 = show_output(rq, 2, f"BODY-REV2-{nonce}")
        text11 = text10 + "\n" + out2
        t11 = cases.answer(ctx, record(text11, out2, "tool", turn=out2), earlier)
        self.assertIn(f"report {rq} --rev 2 --result", t11.shell)
        self.assertNotIn("--rev 1", t11.shell)
        earlier.append(record(text11, out2, "tool", reply={"shell": t11.shell}, turn=out2))
        # Revision 2's report done: nothing is left to open, B stops.
        done2 = f"report={rq} kind=final revision=2 late=false state=final"
        t12 = cases.answer(ctx, record(text11 + "\n" + done2, done2, "tool", turn=done2), earlier)
        self.assertFalse(t12.shell)

    def test_s11_a_report_with_no_unopened_revision_does_not_show_again(self):
        scenario, ctx = self.context()
        nonce, rq = scenario.nonce, self.RQ
        line1 = f"[요청 {rq}] [c1] → [a0] │ 판 검토 {nonce} │ 판 1 판1-{nonce} │ 본문 1줄 │ 열기: show {rq}"
        out1 = show_output(rq, 1, f"BODY-REV1-{nonce}")
        done = f"report={rq} kind=final revision=1 late=false state=final"
        reply = cases.answer(ctx, record("SCENARIO-WATCH-TARGET\n" + line1 + "\n" + out1 + "\n" + done, done, "tool",
                                         turn=done), [])
        self.assertFalse(reply.shell)

    def test_s11_the_unopened_revisions_are_read_from_the_lines_and_the_show_outputs(self):
        line = lambda rq, n: f"[요청 {rq}] [c1] → [a0] │ 판 검토 x │ 판 {n} 판{n}-x │ 열기: show {rq}"  # noqa: E731
        inputs = "\n".join([line("rq-aaaaaa", 1), line("rq-aaaaaa", 2), show_output("rq-aaaaaa", 1, "b"),
                            f"[요청 rq-bbbbbb] [c1] → [a0] │ 세번째 │ 열기: show rq-bbbbbb"])
        self.assertEqual(cases.pending_revisions(inputs), {"rq-aaaaaa": [2]})
        self.assertEqual(cases.pending_revisions(inputs + "\n" + show_output("rq-aaaaaa", 2, "c")), {})

    def test_s12_the_busy_step_of_codex_ends_before_its_shell_tool_returns(self):
        for harness, seconds in (("claude", 25), ("opencode", 25), ("codex", 8)):
            _scenario, ctx = self.context(harness)
            self.assertEqual(ctx["hold"], seconds, harness)
            out = show_output(self.RQ, 1, "BODY")
            busy = cases.answer(ctx, record("SCENARIO-WATCH-TARGET " + out, out, "tool"), [])
            self.assertIn(f"time.sleep({seconds})", busy.shell, harness)
        self.assertLess(8, 10)  # Codex's shell tool answers `Process running with session ID …` at 10s

    def run_busy(self, created, ended_at, *, with_times=True):
        scenario, _ctx = self.context()
        records = {"rq-111111": {"revisions": [{"created": 100.0}, {"created": created}]}}
        busy = {"text": "", "last_text": "", "turn_text": "", "main_index": 4, "last_kind": "tool",
                "reply": {"shell": "python3 -c time.sleep(25)"}, "at": 101.0}
        end = {"text": "", "last_text": "", "turn_text": "B-WORK-DONE", "main_index": 9, "last_kind": "tool",
               "reply": {}, "at": ended_at}
        scenario.records = lambda run: records
        scenario.b_requests = lambda run: [busy, end] if ended_at is not None else [busy]
        return scenario.sent_while_busy(SimpleNamespace(), "rq-111111")

    def test_s12_revision_2_after_the_busy_step_ended_is_inconclusive_not_a_failure(self):
        self.assertTrue(self.run_busy(created=110.0, ended_at=126.0))   # sent while B worked
        self.assertTrue(self.run_busy(created=110.0, ended_at=None))    # B still in the step
        self.assertFalse(self.run_busy(created=130.0, ended_at=126.0))  # sent after the step ended

    def drive_revision(self, created):
        scenario = cases.RequestRevisionCancelScenario()
        scenario.target_tui = SimpleNamespace(screen=lambda: "")
        scenario.target_address = "%1@/tmp/socket"
        first = "rq-111111"
        records = {first: {"state": "open", "revisions": [{"created": 100.0}, {"created": created}]}}
        busy = {"text": "", "last_text": "", "turn_text": "", "main_index": 4, "last_kind": "tool",
                "reply": {"shell": "python3 -c time.sleep(8)"}, "at": 101.0}
        end = {"text": "", "last_text": "", "turn_text": "Process running with session ID 1", "main_index": 9,
               "last_kind": "tool", "reply": {}, "at": 111.0}
        scenario.records = lambda run: records
        scenario.b_requests = lambda run: [busy, end]
        scenario.a_requests = lambda run: []
        scenario.start_a = lambda run, text: None
        run = SimpleNamespace(harness="codex", evidence={}, notes=[], main_requests=lambda: [],
                              note=lambda text: run.notes.append(text))
        saved = cases.wait_for, cases.time.sleep
        cases.wait_for, cases.time.sleep = (lambda predicate, timeout, step=0.5: predicate()), (lambda _s: None)
        try:
            return scenario.drive(run), run.notes
        finally:
            cases.wait_for, cases.time.sleep = saved

    def test_s12_drive_returns_inconclusive_with_a_note_when_revision_2_came_too_late(self):
        verdict, notes = self.drive_revision(created=120.0)
        self.assertEqual(verdict, "inconclusive")
        self.assertIn("late-report path was not exercised", " ".join(notes))


class RunExecuteOrderTest(unittest.TestCase):
    """``Run.execute`` calls ``script(run)`` before the home exists and ``prepare(run)`` (which starts the
    receiving TUI and fixes ``target_address``) after it. The scenarios must work in that order."""

    ADDRESS = "%7@/tmp/receiver-socket"

    def run_in_execute_order(self, scenario, startup_probe):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        run = SimpleNamespace(evidence={})  # no home yet, as when ModelFixture(script(run)) is built
        script = scenario.script(run)  # must not touch run.home or target_address
        run.home = SimpleNamespace(workspace=Path(tmp.name), env={})

        def fake_watch_prepare(self_, run_):  # WatchWakeScenario.prepare without a real TUI
            startup_probe.append(script(record("SCENARIO-WATCH-TARGET INIT", "SCENARIO-WATCH-TARGET INIT"), []))
            self_.target_tui = SimpleNamespace(screen=lambda: "")
            self_.target_address = self.ADDRESS

        original = cases.WatchWakeScenario.prepare
        cases.WatchWakeScenario.prepare = fake_watch_prepare
        try:
            scenario.prepare(run)
        finally:
            cases.WatchWakeScenario.prepare = original
        return script, Path(tmp.name)

    def test_every_request_scenario_follows_the_execute_order(self):
        for cls in cases.SCENARIOS:
            with self.subTest(scenario=cls.name):
                scenario = cls()
                probe = []
                script, workspace = self.run_in_execute_order(scenario, probe)
                self.assertEqual(len(probe), 1)
                self.assertFalse(probe[0].shell)  # the receiver's start-up turn, answered before ctx exists
                reply = script(record("SCENARIO-REQ-A send the request", "SCENARIO-REQ-A send the request"), [])
                self.assertIn('peer-steward.py" request ' + self.ADDRESS, reply.shell)
                self.assertIn("--body-file " + str(workspace), reply.shell)
                self.assertTrue(any(workspace.glob("*.txt")))


# These subclasses reuse the parent's fixture for their own tests and override none of its
# setUp, tearDown, class attributes or helpers: the inherited tests would only run again.
for _klass, _parent in (
    (HostRunR2Test, ScriptedModelTest),
):
    for _name in dir(_parent):
        if _name.startswith("test") and callable(getattr(_parent, _name)) and _name not in _klass.__dict__:
            setattr(_klass, _name, None)
del _klass, _parent, _name  # a module-level class alias would be collected again


if __name__ == "__main__":
    unittest.main()
