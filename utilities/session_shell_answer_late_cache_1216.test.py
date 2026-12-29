"""12-16: an Enter that sends an answer is not refused while the shared publication is only late.

A producer pass longer than about 60 seconds puts the last publication past ``_DISPLAY_TTL`` (180 s)
for tens of seconds each cycle. The panel still shows the question as answerable there, but
``_block_answer`` read the publication as missing and refused (the person: "질문 답변 엔터쳐도
씹힐때가 있더라"). While a producer holds ``.projection.lock``, a marked question (S4) is now found in
the last publication up to 600 seconds old; its own file still says whether it can be answered. The
refusal line under the choices is drawn in the warning color with words, never a machine reason.

A private state folder holds the real publication and question files; the test holds the lock where
a producer would, and ``_request_producer`` is replaced, so no producer process is ever started.
"""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
import copy
import fcntl
from pathlib import Path
import subprocess
import time
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "utilities"), str(ROOT / "tools")]
import session_shell as shell  # noqa: E402
import human_wait_state as waits  # noqa: E402
import questions  # noqa: E402
from fixtures.message_questions import MessageQuestionFixture  # noqa: E402

SID = "00000000-0000-4000-8000-000000001216"
SHELL = ROOT / "utilities/session-shell"


class LateCacheAnswer(unittest.TestCase):
    def setUp(self):
        self.fx = MessageQuestionFixture().__enter__()
        self.addCleanup(self.fx.__exit__, None, None, None)
        self.binding = {"harness": "claude", "sid": SID}

    def hold_lock(self):
        """Where the producer would be: an exclusive hold on ``.projection.lock`` for the test's life."""
        root = waits.state_root()
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd = os.open(root / ".projection.lock", os.O_CREAT | os.O_RDWR, 0o600)
        self.addCleanup(os.close, fd)
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def ask(self):
        self.signal, self.envelope = self.fx.ask("claude", SID)
        return waits._read_cache_file()

    def age(self, publication, seconds):
        value = copy.deepcopy(publication)
        value.update(observed_at=time.time() - seconds, complete=True)
        waits._write(waits._cache_path(), value)

    def enter(self, wanted=None):
        return shell._block_answer(self.binding, {
            "question_id": wanted or self.signal["id"],
            "revision": questions.request_revision(self.envelope),
            "answers": {"message-response": ["Owned answer"]}})

    def waits_unread(self):
        shell.registry_root()
        from fleet.config import ui_text
        return ui_text("fleet.session_block.waits_unread")

    def assert_not_sent(self, result, reason=None):
        self.assertFalse(result["ok"], result)
        self.assertIsNone(self.fx.record(self.signal))
        if reason is not None:
            self.assertEqual(result["reason"], reason)

    def test_one_enter_sends_while_a_live_producer_is_late(self):
        self.age(self.ask(), 200)
        self.hold_lock()
        self.assertIsNone(waits.cached_view(request=False))     # the display TTL itself is unchanged
        result = self.enter()
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["state"], "submitted")
        self.assertIsNotNone(self.fx.record(self.signal))

    def test_without_a_producer_it_is_refused_as_before(self):
        self.age(self.ask(), 200)
        self.assert_not_sent(self.enter(), self.waits_unread())
        (waits.state_root() / ".projection.lock").touch(mode=0o600)   # a lock file nobody holds
        self.assert_not_sent(self.enter(), self.waits_unread())

    def test_a_publication_older_than_the_idle_cut_is_refused(self):
        self.age(self.ask(), 700)
        self.hold_lock()
        self.assert_not_sent(self.enter(), self.waits_unread())

    def test_a_question_closed_since_the_late_publication_is_refused(self):
        published = self.ask()
        waits.close_message("claude", SID, self.signal["seat_key"], self.signal["id"])
        self.age(published, 200)                                # the old publication still lists it
        self.hold_lock()
        self.assertIn(self.signal["id"], [row["id"] for row in published["items"]])
        result = self.enter()
        self.assert_not_sent(result)
        self.assertNotEqual(result["reason"], self.waits_unread())

    def test_an_id_the_late_publication_lacks_is_unread_rather_than_changed(self):
        self.age(self.ask(), 200)
        self.hold_lock()
        self.assert_not_sent(self.enter("S4:not-in-that-publication"), self.waits_unread())

    def test_the_command_waits_for_a_question_asked_after_the_late_publication(self):
        self.age(self.ask(), 200)
        self.hold_lock()
        # The late publication cannot say such a question does not exist: no board, so the command
        # keeps waiting for the next publication and then says the waits are not available yet.
        self.assertIsNone(questions.load_board(wait=0, wanted="S4:asked-after-that-publication"))

    def test_a_blocked_owner_question_waits_for_a_fresh_publication(self):
        published = self.ask()
        published["items"].append({
            "id": "S3:owner", "source": "S3", "kind": "decision", "since": time.time(),
            "stale": False, "owner": {"harness": "claude", "session_id": SID}})
        self.age(published, 200)
        self.hold_lock()
        self.assertIsNone(questions.load_board(wait=0, wanted="S3:owner"))
        self.assert_not_sent(self.enter("S3:owner"), self.waits_unread())

    def test_the_command_finds_it_without_waiting_and_listing_stays_fresh_only(self):
        self.age(self.ask(), 200)
        self.hold_lock()
        started = time.monotonic()
        late = questions.load_board(wanted=self.signal["id"])
        self.assertLess(time.monotonic() - started, 5)
        self.assertEqual([row["id"] for row in late["items"]], [self.signal["id"]])
        self.assertFalse(late["complete"])                      # it cannot show that a question left
        self.assertIsNone(questions.load_board(wait=0))


NOTICE = r"""
const assert=require('node:assert/strict'),path=require('node:path'),dir=process.argv[1];
const create=require(path.join(dir,'block-input.cjs'));
const cells=s=>[...s].reduce((n,c)=>n+(c.codePointAt(0)>=0x2e80?2:1),0);
const labels={changed:'CHANGED-WORDS',action_pending:'PENDING-WORDS'};
const styles={dim:{dim:true},lvl_y:{fg:'warn'},lvl_r:{fg:'alarm'}};
(async()=>{
  for(const [reason,shown] of [['action-pending','PENDING-WORDS'],['question-changed','CHANGED-WORDS'],['not sent · READING','not sent · READING']]){
    const b=create({cellWidth:cells,changed(){},action(){},answer:async()=>({ok:false,reason})});
    b.update([{id:'x',revision:'r',answerable:true,questions:[{id:'q',question:'Which?',choices:['a','b']}]}],'',{labels,styles});
    b.enter();b.input(Buffer.from('1'));b.input(Buffer.from('\r'));
    await new Promise(r=>setTimeout(r,50));
    const parts=b.detail({columns:200,budget:40}).flat();
    const line=parts.find(p=>p.text===shown);
    assert.ok(line,`${reason}: ${JSON.stringify(parts.map(p=>p.text))}`);
    assert.equal(line.fg,'warn',reason);
    assert.ok(!line.dim,reason);
    assert.ok(!parts.some(p=>p.text===reason&&reason!==shown),reason);
  }
})().catch(e=>{console.error(e);process.exit(1);});
"""


class RefusalLine(unittest.TestCase):
    def test_the_refusal_line_is_the_warning_color_with_words(self):
        done = subprocess.run(["node", "-e", NOTICE, str(SHELL)], capture_output=True, text=True, timeout=60)
        self.assertEqual(done.returncode, 0, done.stderr)

    def test_the_popup_receives_the_words_and_the_color(self):
        with MessageQuestionFixture():
            block = shell.panel_projection("claude", SID, columns=100, rows=30)["block"]
        self.assertTrue(block["labels"]["action_pending"])
        self.assertTrue(block["labels"]["changed"])
        self.assertTrue(block["styles"]["lvl_y"])


if __name__ == "__main__":
    unittest.main()
