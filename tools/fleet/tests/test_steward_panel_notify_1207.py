"""Telling the agents what the steward popup changed (12-07, panel supervision piece E, its first half).

A SAVE or TURN OFF that changes the relation tells the steward once (what it took and what it let go) and each target taken
or let go once (who supervises it now, or no longer), by harness and session id: each target through `peer-steward prompt`'s
own path (`cmd_prompt`: sealed, recorded, its pending row handed to the delivery duty), the steward (12-11) by a Hearting
notice (`session_notice.notify`, see test_steward_panel_notice_1211). A row that failed or did not change is told nothing.
The six tests are the piece's six acceptance points, in order.

Tests 1 and 2 run the save against the recording stand-in for `peer-steward` (``Relation`` of the piece-D tests). Tests 3 to
6 run the real `peer-steward` `cmd_prompt` and the real pending store under a throwaway `AGENT_PEER_LEDGER_ROOT`, with the
relation still the stand-in's and every receiving end a recording fake: each window's shell host (`session_shell.control`:
its status, and an injection only into an idle, empty window) and Codex's native queue (`deliver_pending_codex`). The delivery
duty is created, its runner is not started. No harness, Herdr, model, window or real state is touched.
"""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../../run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
import contextlib
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[3]
for _path in (str(Path(__file__).resolve().parent), str(ROOT / "tools"), str(ROOT / "utilities")):
    if _path not in sys.path:
        sys.path.insert(0, _path)

from fleet import session_panel  # noqa: E402
import session_notice  # noqa: E402
import session_shell  # noqa: E402
from test_steward_panel_button_1207 import A, B, C, D, ME, Relation, labels, node, want  # noqa: E402

PANEL = "steward-panel"
STEWARD = {"harness": "claude", "session_id": ME}
# The notices' words, English and Korean (the panel's `ui_text`, the language the person declared). A number is Fleet's tag
# (the stand-in's: a session id's last two characters; this window's `e9`), then harness and session id to address it by.
# (12-11: each sentence names the person as its subject; the steward's own notice is a Hearting notice, `steward`.)
EN = {"steward": "The person changed, in the panel, which sessions this session ([e9]) supervises. {changes}",
      "on": "This session is a steward now.", "off": "This session is no longer a steward.",
      "took": "This session now supervises {targets}.", "let_go": "This session no longer supervises {targets}.",
      "next": "Next: run `peer-steward steward check` once now, read the state of the sessions this session supervises, and "
              "send each the instruction it needs.",
      "target_took": "[Supervision] The person, in the panel, made session [e9] claude:%s the steward of this session. That "
                     "session sends this session its instructions now." % ME,
      "target_let_go": "[Supervision] The person, in the panel, removed session [e9] claude:%s as the steward of this session. "
                       "That session no longer instructs this session." % ME}
KO = {"steward": "사람이 패널에서 이 세션([e9])이 감독하는 세션을 바꿨습니다. {changes}", "on": "이 세션은 이제 감독입니다.",
      "off": "이 세션은 이제 감독이 아닙니다.", "took": "이제 이 세션이 감독합니다: {targets}.",
      "let_go": "이 세션은 이제 감독하지 않습니다: {targets}.",
      "next": "다음: 지금 `peer-steward steward check`를 한 번 돌려 맡은 세션의 상태를 보고, 세션마다 필요한 지시를 보내세요.",
      "target_took": "[감독 지정] 사람이 패널에서 이 세션의 감독을 [e9] claude:%s 세션에게 맡겼습니다. 이제 그 세션이 이 세션에 "
                     "지시를 보냅니다." % ME,
      "target_let_go": "[감독 지정] 사람이 패널에서 [e9] claude:%s 세션에게 맡겼던 이 세션의 감독을 거두었습니다. 이제 그 세션은 "
                       "이 세션에 지시하지 않습니다." % ME}
NAME = {A: "[01] claude:" + A, B: "[02] opencode:" + B, C: "[03] codex:" + C, D: "[04] claude:" + D}
HARNESS = {A: "claude", B: "opencode", C: "codex", D: "claude", ME: "claude"}


def steward_text(words, role="", took=(), let_go=()):
    parts = [words[role]] if role else []
    parts += [words[key].format(targets=", ".join(NAME[s] for s in sids)) for key, sids in (("took", took), ("let_go", let_go)) if sids]
    return words["steward"].format(changes=" ".join(parts + ([words["next"]] if took else [])))


def told(relation):
    """The steward's own Hearting notices: ``(text, required_action)`` (each to this window's session, `claude:` ME)."""
    assert all(target == "claude:" + ME for target, *_rest in relation.told), relation.told
    return [(text, action) for _target, text, action, _subject in relation.told]


@contextlib.contextmanager
def language(lang):
    with mock.patch.dict(os.environ, {"FLEET_NOW_LANG": lang}), \
            mock.patch("fleet.session_tags.assigned_tag", lambda h, s: "e9" if s == ME else None):
        yield


def sent(relation):
    """What the stand-in's `cmd_prompt` was asked: ``(receiver session id, body)``, after checking each was by harness and
    session id with the panel's ref."""
    out = []
    for target, body, ref, recipient in relation.notices:
        harness, sid = target.split(":", 1)
        assert (ref, recipient) == (PANEL, {"harness": harness, "session_id": sid}) and HARNESS[sid] == harness, target
        out.append((sid, body))
    return out


class Ends:
    """The receiving ends. Each window's shell host answers `status` (``hold`` names why it keeps a message: a person's
    ``draft``, an open popup's ``form``) and takes an `inject` only into an idle, empty window; Codex has no shell here, so
    its thread's native queue takes the message. All recorded; nothing reaches a window or a model."""

    def __init__(self, hold=None):
        self.hold, self.asked, self.queued, self.pasted = dict(hold or {}), [], [], []

    def binding(self, harness, sid):
        return (None, "attachment-unavailable") if harness == "codex" else ({"harness": harness, "sid": sid, "host_pid": 1}, "")

    def control(self, binding, operation, **fields):
        self.asked.append((binding["sid"], operation, fields.get("ref")))
        if operation == "status":
            hold = self.hold.get(binding["sid"], "")
            return {"ok": True, "state": "idle", "empty": not hold, "hold": hold, "epoch": 3}
        if operation == "inject" and not self.hold.get(binding["sid"]):
            # As the host does: its backend's `payload` claim of the reserved row, then the paste into the idle, empty window.
            peer, recipient = session_shell._peer_message(), {"harness": binding["harness"], "session_id": binding["sid"]}
            row = peer._read_pending(fields["ref"])
            begun = peer.begin_pending_write(row, recipient=recipient, receipt="session-shell-inflight", claimant=fields["claim"])
            self.pasted.append(peer.pasted_text(row))
            return {"ok": begun is not None, "state": "transport-accepted"}
        return {"ok": False, "reason": "not-idle-empty", "not_started": True}

    def codex(self, ref, **_options):
        self.queued.append(ref)
        return {"status": "queued", "reason": "native-queue-accepted"}


class RealPrompt(unittest.TestCase):
    """The real `cmd_prompt` and pending store (a throwaway root); the relation is the stand-in's."""

    def setUp(self):
        scratch = tempfile.TemporaryDirectory(prefix="spn-")
        self.addCleanup(scratch.cleanup)
        # (One state root for the peer ledger and the steward's Hearting notices, as in a person's install.)
        for patch in (mock.patch.dict(os.environ, {"AGENT_PEER_LEDGER_ROOT": scratch.name,
                                                   "AGENT_DISPATCH_JOBS": os.path.join(scratch.name, "jobs.log")}), language("en")):
            patch.__enter__()
            self.addCleanup(patch.__exit__, None, None, None)
        self.steward = session_shell._peer_message("peer-steward.py")
        self.peer = self.steward.peer_message

    def save(self, relation, request, ends, patches=()):
        steward = self.steward
        with contextlib.ExitStack() as stack, \
                mock.patch.object(steward, "cmd_steward", relation.module.cmd_steward), \
                mock.patch.object(steward, "cmd_watch", relation.module.cmd_watch), \
                mock.patch.object(steward, "release_steward_target", relation.module.release_steward_target), \
                mock.patch.object(steward, "_current_session_identity", None), \
                mock.patch.object(steward, "_from_name", lambda harness, sid: "steward"), \
                mock.patch.object(steward, "_prompt_codex_native_owner", lambda sid: None), \
                mock.patch.object(steward, "_prompt_codex_owner_conflict", lambda sid: False), \
                mock.patch.object(steward, "_herdr_prompt", side_effect=AssertionError("no window input")), \
                mock.patch.object(steward, "_read_screen", side_effect=AssertionError("no window screen is read")), \
                mock.patch.object(steward.peer_obligations, "ensure_normal_runner") as runner, \
                mock.patch.object(session_notice, "notify", wraps=session_notice.notify) as notified, \
                mock.patch.object(self.peer, "deliver_pending_codex", side_effect=ends.codex), \
                mock.patch.object(session_shell, "exact_binding", side_effect=ends.binding), \
                mock.patch.object(session_shell, "control", side_effect=ends.control), \
                mock.patch.object(session_panel, "steward_choices", relation.choices):
            for patch in patches:
                stack.enter_context(mock.patch.object(*patch))
            answer = session_shell._panel_steward({"harness": "claude", "sid": ME}, request)
        self.runner = runner
        # The steward's Hearting notices this save gave: ``(receiver session id, text, required_action)``, each registered.
        self.notified = [(call.args[1], call.kwargs["text"], call.kwargs["required_action"]) for call in notified.call_args_list]
        return answer

    def rows(self):
        """Every panel notice not yet received: ``{receiver session id: [(ref, state, text)]}``."""
        out = {}
        for row in self.peer._pending_rows(ref=PANEL):
            assert row["from"]["session_id"] == ME and row["to"]["harness"] == HARNESS[row["to"]["session_id"]], row
            out.setdefault(row["to"]["session_id"], []).append((row["ref"], row["state"], row["text"]))
        return out

    def receive(self, sid):
        """The receiver's exact receipt, as its native callback records it."""
        for ref, _state, _text in self.rows()[sid]:
            with self.peer.pending_lock(ref):
                self.peer._save_pending(dict(self.peer._read_pending(ref), state="received", text=None, receipt="exact-native-history"))


POPUP = r"""
const lines=async(list,lang)=>{const c=host({steward:true,labels:input[lang]});c.panelAction('steward');
 c.answers.shift()(list);await settle();return c.stewardRows(c.table,40).map(text);};
"""


class StewardPanelNotify(RealPrompt):
    def test_1_a_save_tells_the_steward_once_and_each_target_changed_once(self):
        for lang, words in (("en", EN), ("ko", KO)):
            # [01] let go, [02] refused (✕), [03] taken, [04] checked again though held already (✓, unchanged).
            relation = Relation(True, {A, D}, [A, B, C, D], refuse={B})
            with language(lang):
                answer = relation.save({"step": "save", "changes": [want(A, False), want(B, True), want(C, True), want(D, True)]})
            self.assertEqual([(r["sid"], r["ok"]) for r in answer["results"]], [(A, True), (B, False), (C, True), (D, True)])
            self.assertEqual(sent(relation), [(C, words["target_took"]), (A, words["target_let_go"])])
            self.assertEqual(told(relation), [(steward_text(words, took=[C], let_go=[A]), "run-steward-check")])
            self.assertEqual(answer["note"], "")
        # Nothing changed: a save with no row, one whose every row failed, one that only checks again what is held.
        for changes, refuse in (([], ()), ([want(B, True)], {B}), ([want(D, True)], ())):
            relation = Relation(True, {A, D}, [A, B, D], refuse=refuse)
            relation.save({"step": "save", "changes": changes})
            self.assertEqual((relation.notices, relation.told), ([], []))
        # The role coming on is a change the steward is told (a first target, or none yet).
        relation = Relation(False, set(), [B])
        relation.save({"step": "save", "changes": [want(B, True)]})
        self.assertEqual((sent(relation), told(relation)), ([(B, EN["target_took"])], [(steward_text(EN, "on", took=[B]), "run-steward-check")]))

    def test_2_turn_off_tells_each_target_let_go_and_the_steward(self):
        for lang, words in (("en", EN), ("ko", KO)):
            relation = Relation(True, {A, D}, [A, B, D])
            with language(lang):
                answer = relation.save({"step": "off"})
            self.assertFalse(answer["steward"])
            self.assertEqual(sent(relation), [(A, words["target_let_go"]), (D, words["target_let_go"])])
            self.assertEqual(told(relation), [(steward_text(words, "off", let_go=[A, D]), "read-notice")])
        # A target not let go stops TURN OFF: the role stays and the failed row is told nothing.
        relation = Relation(True, {A, D}, [A, D], fail={D})
        answer = relation.save({"step": "off"})
        self.assertEqual((answer["steward"], answer["note"]), (True, "not-off"))
        self.assertEqual((sent(relation), told(relation)), ([(A, EN["target_let_go"])], [(steward_text(EN, let_go=[A]), "read-notice")]))

    def test_3_a_person_typing_keeps_the_notice_waiting_and_the_popup_says_so_until_it_is_received(self):
        # [02] (OpenCode) has a draft; this window's popup is open (`form`). Neither is typed into. (12-11: the steward's own
        # notice is a Hearting notice, kept for its session; the courier, not this save, carries it to its window.)
        # An OpenCode steward's peer text waits for its plugin: no window status, screen or input is asked of [02].
        ends = Ends({B: "draft", ME: "form"})
        relation = Relation(True, {A}, [A, B])
        answer = self.save(relation, {"step": "save", "changes": [want(B, True)]}, ends)
        self.assertEqual(sorted(ends.asked), [])
        self.assertEqual(self.notified, [(ME, steward_text(EN, took=[B]), "run-steward-check")])
        waiting = self.rows()
        self.assertEqual({sid: [state for _ref, state, _text in rows] for sid, rows in waiting.items()}, {B: ["pending"]})
        # Each waits on the delivery duty (its runner not started here).
        store = self.steward.peer_obligations.ObligationStore()
        self.assertTrue(all(store.get("message-" + rows[0][0]) for rows in waiting.values()))
        self.assertEqual([(r["sid"], r["notice"]) for r in answer["rows"]], [(A, False), (B, True)])
        read = self.save(relation, {"step": "read"}, ends)
        self.assertEqual([(r["sid"], r["notice"]) for r in read["rows"]], [(A, False), (B, True)])
        # Its receipt clears the mark on the next read.
        self.receive(B)
        again = self.save(relation, {"step": "read"}, ends)
        self.assertEqual([(r["sid"], r["notice"]) for r in again["rows"]], [(A, False), (B, False)])
        # The popup: one line under the buttons for the row still waiting, its number in its harness hue, whole at 36 columns.
        node(POPUP + r"""
run(async()=>{
 const en=await lines(input.read,'en'),ko=await lines(input.read,'ko');
 assert.equal(en.at(-1),'✉ [02] · notice waiting');assert.equal(ko.at(-1),'✉ [02] · 알림 대기');
 assert.equal(en.filter(l=>l.includes('✉')).length,1);
 const c=host({steward:true,labels:input.ko});c.panelAction('steward');c.answers.shift()(input.read);await settle();
 const frame=view.popup({cols:36,rows:14,kind:'table',title:[{text:'Supervision [e9]'}],body:c.stewardRows(c.table,28),model:c.panelModel}).rows;
 assert(frame.map(text).some(l=>l.includes('✉ [02] · 알림 대기 ')),frame.map(text).join('\n'));
 assert(!(await lines(input.again,'en')).some(l=>l.includes('✉')));
});
""", {"read": read, "again": again, "ko": labels("ko")})

    def test_4_the_same_change_saved_again_sends_no_second_notice(self):
        ends = Ends({B: "draft", ME: "form"})
        relation = Relation(True, set(), [A, B])
        self.save(relation, {"step": "save", "changes": [want(B, True)]}, ends)
        first = self.rows()
        self.assertEqual((sorted(first), len(self.notified)), ([B], 1))
        # The same change saved again from the list as it was read: the relation already shows it, nothing is sent.
        self.save(relation, {"step": "save", "changes": [want(B, True)]}, ends)
        self.assertEqual((self.rows(), self.notified), (first, []))
        # The same notice to the target through the same path while the first still waits: the pending one is reused, not sent
        # twice. (The steward's Hearting notice is one per change told, each under its own key: see _tell_runtime.)
        with mock.patch.object(session_shell, "exact_binding", side_effect=ends.binding), \
                mock.patch.object(session_shell, "control", side_effect=ends.control), \
                mock.patch.object(self.steward.peer_obligations, "ensure_normal_runner"), \
                mock.patch.object(self.steward, "_current_session_identity", lambda: (ME, "claude")):
            lost = session_shell._steward_notices(self.steward, "claude", ME, [("opencode", B, "02")], [], "")
        self.assertFalse(lost)
        self.assertEqual(self.rows(), first)
        self.assertEqual(len(self.peer._read_pending(first[B][0][0])["refs"]), 1)

    def test_5_a_notice_not_registered_leaves_the_relation_and_says_so_in_one_line(self):
        for failure in (OSError("disk full"), RuntimeError("anything")):
            relation = Relation(True, {A}, [A, B, C])
            answer = self.save(relation, {"step": "save", "changes": [want(A, False), want(C, True)]}, Ends(),
                               [(self.peer, "prepare_peer_message", mock.Mock(side_effect=failure))])
            self.assertEqual(([(r["sid"], r["ok"]) for r in answer["results"]], relation.held), ([(A, True), (C, True)], {C}))
            # (12-09: on its own, `lost`, never in place of the role's reason)
            self.assertEqual((answer["steward"], answer["note"], answer["lost"]), (True, "", True))
            self.assertEqual(self.rows(), {})
        node(POPUP + r"""
run(async()=>{
 for(const [lang,line] of [['en','✕ notice not sent · saved'],['ko','✕ 알림 못 보냄 · 저장은 됨']]){
  const c=host({steward:true,labels:input[lang]});c.panelAction('steward');c.answers.shift()({ok:true,steward:true,rows:input.answer.rows});await settle();
  c.stewardPress(c.table,0);c.stewardPress(c.table,3);c.answers.shift()(input.answer);await settle();
  const rows=c.stewardRows(c.table,40).map(text);
  assert.equal(rows.at(-1),line);assert.equal(rows.filter(l=>l.startsWith('✕')).length,1,rows.join('\n'));
 }
});
""", {"answer": answer, "ko": labels("ko")})

    def test_6_each_harness_receives_through_its_own_carrier(self):
        # Claude [01] idle and empty: its shell host takes it. OpenCode [02]: waits for its plugin (no window asked). Codex [03]: its thread's queue.
        ends = Ends({B: "draft", ME: "form"})
        relation = Relation(True, set(), [A, B, C])
        answer = self.save(relation, {"step": "save", "changes": [want(A, True), want(B, True), want(C, True)]}, ends)
        rows = self.rows()
        self.assertEqual(sorted(rows), sorted([A, B, C]))
        ref = {sid: found[0][0] for sid, found in rows.items()}
        self.assertEqual([asked for asked in ends.asked if asked[0] == A], [(A, "status", None), (A, "inject", ref[A])])
        self.assertEqual([asked for asked in ends.asked if asked[0] == B], [])
        self.assertEqual(ends.queued, [ref[C]])
        self.assertEqual(len(ends.pasted), 1)
        self.assertTrue(ends.pasted[0].startswith(EN["target_took"]), ends.pasted)
        self.assertEqual({sid: found[0][1] for sid, found in rows.items()}, {A: "queued", B: "pending", C: "pending"})
        for sid in (A, B, C):
            self.assertTrue(rows[sid][0][2].startswith(EN["target_took"] + "\n\n(peer-from: claude "), rows[sid][0][2])
        self.assertEqual(self.notified, [(ME, steward_text(EN, took=[A, B, C]), "run-steward-check")])
        store = self.steward.peer_obligations.ObligationStore()
        self.assertTrue(all(store.get("message-" + r) for r in ref.values()))
        self.assertEqual([(r["sid"], r["notice"]) for r in answer["rows"]], [(A, True), (B, True), (C, True)])
        # Each receipt clears its own mark only.
        self.receive(A)
        self.receive(C)
        read = self.save(relation, {"step": "read"}, ends)
        self.assertEqual([(r["sid"], r["notice"]) for r in read["rows"]], [(A, False), (B, True), (C, False)])


if __name__ == "__main__":
    unittest.main()
