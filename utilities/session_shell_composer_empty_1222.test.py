"""A composer the person emptied reads empty, and one that holds anything does not (12-22).

A window where a key was typed and then cleared without an Enter or a delete key (`?` and Esc, a
draft and Ctrl-C) read "maybe a draft" until its next prompt: a booked retire and the messages
waiting for it stood for as long. Three parts: the host's key trace (`composer-keys.cjs`), the
judgment on the screens the real Claude 2.1.355, Codex 0.177.4 and OpenCode 2.0.32 drew for the
same keys (158 columns, cut), and one private window of each harness driven through its host.
"""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
import subprocess
import unittest
from unittest import mock
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import peer_steward_duties as duties  # noqa: E402
from peer_steward_base import _screen_lines  # noqa: E402
import session_shell  # noqa: E402
from fixtures.session_shell_rig import ROOT, SID, AnswerReachesIdleShellTest, ShellRig, _peer_module  # noqa: E402

ENTRY = ROOT / "utilities/session-shell/entry.py"
RULE = "─" * 60


class KeyTraceTest(unittest.TestCase):
    def test_only_blanks_a_moved_caret_may_stand_before_are_a_doubt(self):
        script = r"""
const a=require('node:assert/strict'),make=require(process.argv[1]);
// One key per item: a whole escape key, else its bytes. '\r' answers whether the Enter took a text.
const quiet=/^\x1b(?:\[5~|\[Z)?$/;
function run(...keys){
  const c=make();let taken;
  for(const key of keys){
    if(key==='\r')taken=c.enter();
    else if(key[0]==='\x1b')c.escape(key,quiet.test(key));
    else for(const byte of Buffer.from(key))c.byte(byte,false);
  }
  return {doubt:c.doubt(),taken,c};
}
const L='\x1b[D',R='\x1b[C',HOME='\x01',END='\x05',UP='\x1b[A',DOWN='\x1b[B',BS='\x7f';
for(const [want,...keys] of [
  // The caret stands after everything typed.
  ['','?','\x1b'],['','hello world'],['','  '],['','a\nb'],['','a','\x1b\r'],['','hello',BS,BS],['','ab c','\x15'],['','안녕 하세요','\x03'],
  // A caret moved with nothing typed moved over nothing; one taken back to the end is at the end.
  ['',L,HOME,'  '],['','a b',L,L,R,R,BS],['','a b',HOME,END,'\x15'],['','\x1b[<0;5;5M','x '],
  // It may stand before a text that would show: whatever emptied such a box took its blanks too.
  ['moved','a b',L],['moved','hello wrld',L,L,'o','\x03'],['moved',UP,'\x03'],['moved',DOWN,'\x1b'],['moved','a b',L,R,R],['moved','한 글',HOME],
  // A Backspace takes back the letter just typed and leaves what was there before it.
  ['moved',DOWN,'x',BS],['moved',DOWN,'ab c',BS,BS,BS,BS],['blanks','  ',HOME,'x',BS],['blanks','  ',HOME,'한',BS],['blanks',DOWN,'x',L,BS],
  ['blanks',DOWN,'x',BS,BS],
  // It may stand before blanks alone, which show as an empty box.
  ['blanks','  ',L],['blanks','  ',HOME],['blanks','  ',HOME,BS],['blanks','\u3000',HOME],['blanks','\u00a0',L],['blanks','a b',L,BS],['blanks',UP,BS],
  ['blanks','a b',HOME,'\x1b[3~'],['blanks','  ','\x1bb'],['blanks','  ','\x1b[<0;5;5M'],['blanks','\n\n',UP],['blanks','  ',HOME,'\x1b[F'],
  // Claude's Ctrl-S puts the draft away: no later key but a turn ends that doubt.
  ['odd','abc','\x13'],['odd','abc','\x13','x',BS],['odd','abc','\x13','/model','\r'],['odd','\x1bq'],['odd','\x1b[27u'],
]) a.equal(run(...keys).doubt,want,JSON.stringify(keys));
// A wheel turn, a pointer move and a page key move no caret.
a.equal(run('  ','\x1b[<64;5;5M','\x1b[<35;5;5M','\x1b[<0;5;5m','\x1b[5~','\x1b[Z').doubt,'');
// An Enter on blanks alone does nothing in any of the three; any other one took what was there.
for(const [want,...keys] of [[true],[true,'go'],[true,'go '],[true,'/model'],[true,UP],[true,'\t'],[false,'  '],[false,'  ',HOME],[false,'\n'],[false,'\u3000']])
  a.equal(run(...keys,'\r').taken,want,JSON.stringify(keys));
a.equal(run('a b',L,BS,'\r').doubt,'');
const put=run('abc','\x13').c;put.turn();a.equal(put.doubt(),'');
// A pasted byte is text whatever it is; a paste of blanks is blanks.
const paste=make();for(const byte of Buffer.from('\t\r\n\x13'))paste.byte(byte,true);paste.escape(L,false);a.equal(paste.doubt(),'moved');
paste.byte(0x7f,false);a.equal(paste.doubt(),'blanks');   // a pasted text goes as a whole
const blank=make();for(const byte of Buffer.from(' \r\n'))blank.byte(byte,true);blank.escape(L,false);a.equal(blank.doubt(),'blanks');
// A successor host goes on from it; keys only an older host saw may have left anything.
a.equal(make(JSON.parse(JSON.stringify(run('  ',HOME).c.seed()))).doubt(),'blanks');
a.equal(make({}).doubt(),'odd');a.equal(make(undefined).doubt(),'');
"""
        result = subprocess.run(["node", "-e", script, str(ROOT / "utilities/session-shell/composer-keys.cjs")],
                                text=True, capture_output=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)


def claude(*box, dim=""):
    return ["❯ go", "", "● OK 1", "", RULE, "❯ " + box[0] + (f"\x1b[2m{dim}\x1b[22m" if dim else ""),
            *("  " + row for row in box[1:]), RULE, "  workspace/ (master) │ context 0%", "  ⏵⏵ bypass permissions on"]


def codex(*box, dim=""):
    return ["› go", "", "• OK 1", "", "› " + box[0] + (f"\x1b[2m{dim}\x1b[22m" if dim else ""),
            *("  " + row for row in box[1:]), "", "  01a29d30 · go · master · Context 0% used"]


def opencode(*box, agent="Build · hearting-fixture Hearting fixture"):
    return ["     OK 1", "", "  ┃", *("  ┃  " + row for row in box), "  ┃", "  ┃  " + agent,
            "  ╹▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀▀", "  /tmp/workspace:master        ctrl+p commands"]


class ScreenJudgmentTest(unittest.TestCase):
    HOLDER = "Ask Codex to do anything"
    # Where each box's first cell is: (row, column) of the caret on an empty composer.
    FIRST = {"claude": (5, 2), "codex": (4, 2), "opencode": (3, 5)}

    def judge(self, harness, rows, down, right, doubt="", touched=True):
        row, column = self.FIRST[harness]
        caret = None if down is None else (column + right, row + down)
        return duties._draft_state(harness, _screen_lines("\n".join(rows)), touched=touched, caret=caret, doubt=doubt)

    def test_a_box_the_person_emptied_is_empty(self):
        for harness, rows in (("claude", claude("")), ("codex", codex("", dim=self.HOLDER)), ("opencode", opencode(""))):
            for doubt in ("", "moved"):
                with self.subTest(harness=harness, doubt=doubt):
                    self.assertEqual(self.judge(harness, rows, 0, 0, doubt), "empty")
            with self.subTest(harness=harness, case="nothing typed"):
                self.assertEqual(self.judge(harness, rows, 0, 0, touched=False), "empty")
                self.assertEqual(self.judge(harness, rows, None, 0, touched=False), "empty")
        # The native's own placeholder shows only in an empty box, whatever may stand by the caret.
        self.assertEqual(self.judge("codex", codex("", dim=self.HOLDER), 0, 0, "blanks"), "empty")
        self.assertEqual(self.judge("claude", claude("", dim='Try "fix lint errors"'), 0, 0, "blanks"), "empty")
        home = 'Ask anything… "What is the tech stack of this project?"'
        self.assertEqual(self.judge("opencode", opencode(home), 0, 0), "empty")

    def test_a_box_that_holds_anything_is_not(self):
        cases = {  # box, the caret from its first cell (down, right), the host's doubt
            "one letter": (("a",), 0, 1, ""), "one letter, caret before it": (("a",), 0, 0, "moved"),
            "blanks": (("",), 0, 3, ""), "blanks, caret before them": (("",), 0, 0, "blanks"),
            "a new line": (("", ""), 1, 0, ""), "new lines, caret up": (("", "", ""), 0, 0, "blanks"),
            "text under a blank line": (("", "abc"), 1, 3, ""), "text under two": (("", "", "ab"), 2, 2, ""),
            "text under two, caret up": (("", "", "abc"), 0, 0, "moved"),
            "a row like the closing rule": (("", "─" * 40), 1, 40, ""),
            "a row like the closing rule, caret up": (("", "─" * 40), 0, 0, "moved"),
            "a pasted text": (("[Pasted text #1 +6 lines]",), 0, 25, ""),
        }
        for name, (box, down, right, doubt) in cases.items():
            for harness, draw in (("claude", claude), ("codex", codex), ("opencode", opencode)):
                with self.subTest(case=name, harness=harness):
                    self.assertNotEqual(self.judge(harness, draw(*box), down, right, doubt), "empty")

    def test_text_that_reads_like_the_placeholder_is_a_draft(self):
        for harness, rows in (("claude", claude('Try "fix lint errors"')), ("codex", codex(self.HOLDER)), ("opencode", opencode("Ask anything"))):
            for right, doubt in ((12, ""), (0, "moved")):
                with self.subTest(harness=harness, right=right):
                    self.assertNotEqual(self.judge(harness, rows, 0, right, doubt), "empty")

    def test_a_key_of_unknown_effect_proves_nothing_even_after_an_enter(self):
        # Claude's Ctrl-S: the draft is put away and the box looks empty.
        for touched in (True, False):
            for harness, rows in (("claude", claude("")), ("claude", claude("", dim="Try this")), ("codex", codex("", dim=self.HOLDER)), ("opencode", opencode(""))):
                with self.subTest(harness=harness, touched=touched):
                    self.assertEqual(self.judge(harness, rows, 0, 0, "odd", touched), "unknown")

    def test_a_caret_that_is_elsewhere_or_hidden_proves_nothing(self):
        # An OpenCode dialog over the transcript: its composer below still looks empty.
        for down in (-3, None):
            self.assertEqual(self.judge("opencode", opencode(""), down, 0), "unknown")
        self.assertEqual(self.judge("opencode", opencode("", agent="Shell"), 0, 0), "unknown")
        for harness, rows in (("claude", claude("")), ("codex", codex("", dim=self.HOLDER))):
            self.assertEqual(self.judge(harness, rows, None, 0), "unknown")   # an older host sends none

    def test_the_backend_reads_the_hosts_caret_and_ignores_a_malformed_one(self):
        screen = [[[row, False]] if row else [] for row in opencode("")]
        binding = {"harness": "opencode", "sid": SID}
        request = {"screen": screen, "state": "idle", "composerTouched": True, "caretDoubt": ""}
        for caret, reason in (([5, 3], None), ([7, 3], "draft"), ([5], "draft-unknown"), (["5", 3], "draft-unknown"), (None, "draft-unknown")):
            with self.subTest(caret=caret), mock.patch.object(session_shell, "valid_binding", return_value=True):
                self.assertEqual(session_shell._input_readiness(binding, {**request, "caret": caret})["reason"], reason)


class LiveWindowTest(AnswerReachesIdleShellTest):
    """The host of each harness over a synthetic native whose Esc empties its composer."""

    def exit_keys(self, rig, ref):
        """A retire's first key, as the host checks and sends it; nothing here ends the native."""
        status = rig.status()
        return session_shell.control(rig.current_binding(), "retire-keys", ref=ref, epoch=status["epoch"],
                                     keys=[{"op": "send-text", "value": "\x1b[5~"}])

    def test_a_cleared_window_takes_the_exit_and_a_draft_keeps_it_out(self):
        for harness in session_shell.HARNESSES:
            with self.subTest(harness=harness):
                rig = ShellRig(self, ENTRY, "cleared-" + harness, harness, env={"ARI_NATIVE_ESC_CLEARS": "1"}).start()
                rig.type("  ")
                rig.wait(lambda: rig.status().get("hold") == "draft", "blanks were not read as a draft")
                self.assertEqual(self.exit_keys(rig, "retire:blanks").get("reason"), "not-idle-empty")
                rig.type("?")
                rig.wait_for("  ?".encode(), "the key never painted")
                rig.wait(lambda: rig.status().get("hold") == "draft", "the draft was not read")
                self.assertEqual(self.exit_keys(rig, "retire:draft").get("reason"), "not-idle-empty")
                rig.type("\x1b")
                rig.wait(rig.idle_empty, "the emptied window never read empty")
                self.assertTrue(self.exit_keys(rig, "retire:empty").get("ok"))
                rig.stop()

    def test_a_waiting_message_goes_in_once_the_person_clears_the_draft(self):
        rig = ShellRig(self, ENTRY, "waiting", env={"ARI_NATIVE_ESC_CLEARS": "1"}).start()
        rig.type("half typed")
        rig.wait_for(b"half typed", "the draft never painted")
        peer = _peer_module()
        _text, ref = peer.prepare_peer_message("PEER-WAITS-FOR-THE-DRAFT", {"harness": "codex", "session_id": "synthetic-sender"},
                                               {"harness": "claude", "session_id": SID}, defer=True)
        for _ in range(3):
            self.assertEqual(session_shell.deliver_pending(ref, "claude", SID).get("reason"), "not-idle-empty")
        self.assertEqual(rig.prompts(), [])
        rig.type("\x1b")
        rig.wait(lambda: session_shell.deliver_pending(ref, "claude", SID).get("ok"), "the message never went in")
        rig.wait(lambda: rig.prompts(), "the message never reached the native")
        self.assertIn("PEER-WAITS-FOR-THE-DRAFT", rig.prompts()[0]["prompt"])
        self.assertNotIn("half typed", rig.prompts()[0]["prompt"])


if __name__ == "__main__":
    unittest.main()
