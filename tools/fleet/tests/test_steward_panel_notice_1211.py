"""What the panel tells a steward and its targets when the person sets or lets go supervision there (12-11).

A steward set in the panel got one line, `[감독 지정] 패널에서 감독을 바꿨습니다: 맡음 [bf] …`, and read it backwards: no subject
(so "[bf] became the steward"), its own session as the sender (`peer-from: claude [9e]`, an echo, not the person), no next step,
and nothing said whether the sessions it was given got their notice. The four tests are the four points, in order:

1. Each sentence names the person as its subject and this session or the target as its object, in both languages; a session
   is Fleet's number, its address and its pane header's short summary. The same for a takeover's earlier steward.
2. A steward is told as a Hearting notice (`session_notice.notify`, the path a person's answer and the periodic steward check
   take): its window reads `runtime-from: … Hearting runtime`, never its own session, and its next step rides as
   `required_action=run-steward-check` and in the text. Only a target is told by its steward (`peer-steward prompt`).
3. Each target, by harness (Claude, OpenCode, Codex) and by state (idle in a shell, a person typing, no shell): its notice is
   kept for it and handed to its carrier, and its session's receipt clears the panel's mark.
4. A target whose notice cannot be kept for it (its window shows another session now, two windows claim it): the save stands
   and the panel says the notice was not sent.

The relation is the stand-in of the piece-D tests (``Relation``); tests 2 to 4 run the real `peer-steward` `cmd_prompt`, the real
pending stores and the real notice courier under throwaway roots, every receiving end a recording fake (``Ends``). No harness,
Herdr, model, window or real state is touched.
"""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../../run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
import contextlib
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[3]
for _path in (str(Path(__file__).resolve().parent), str(ROOT / "tools"), str(ROOT / "utilities")):
    if _path not in sys.path:
        sys.path.insert(0, _path)

from fleet.collectors import steward as collector  # noqa: E402
from fleet.config import ui_text  # noqa: E402
import session_notice  # noqa: E402
import session_shell  # noqa: E402
from test_steward_panel_button_1207 import A, B, C, D, ME, Relation, labels, node, want  # noqa: E402
from test_steward_panel_notify_1207 import POPUP, Ends, RealPrompt  # noqa: E402

TAG = {ME: "e9", A: "01", B: "02", C: "03", D: "04"}
SUMMARY = {B: "로그인 고침", C: 'a "quoted" fix that runs past twenty-four cells'}
NAME = {A: "[01] claude:" + A, B: '[02] opencode:%s "로그인 고침"' % B, C: "[03] codex:%s \"a 'quoted' fix that run…\"" % C,
        D: "[04] claude:" + D}
STEWARD_NAME = "[e9] claude:" + ME
NEXT = {"en": "Next: run `peer-steward steward check` once now, read the state of the sessions this session supervises, and send "
              "each the instruction it needs.",
        "ko": "다음: 지금 `peer-steward steward check`를 한 번 돌려 맡은 세션의 상태를 보고, 세션마다 필요한 지시를 보내세요."}
WORDS = {
    "en": {"subject": "Supervision",
           "steward": "The person changed this session's supervision in the panel (this session is [e9]). {changes}",
           "on": "This session is a steward now.", "off": "This session is no longer a steward.",
           "took": "This session now supervises {targets}.", "let_go": "This session no longer supervises {targets}.",
           "target_took": "[Supervision] The person, in the panel, made session %s the steward of this session. That session sends "
                          "this session its instructions now." % STEWARD_NAME,
           "target_let_go": "[Supervision] The person, in the panel, took this session off the supervision of session %s. That "
                            "session no longer instructs this session." % STEWARD_NAME,
           "taken_over": "The person moved {targets} from this session's supervision to session %s in the panel. This session no "
                         "longer instructs the sessions moved." % STEWARD_NAME},
    "ko": {"subject": "감독 지정",
           "steward": "사람이 패널에서 이 세션([e9])의 감독을 바꿨습니다. {changes}",
           "on": "이 세션은 이제 감독입니다.", "off": "이 세션은 이제 감독이 아닙니다.",
           "took": "이제 이 세션이 {targets}을(를) 감독합니다.", "let_go": "이 세션은 이제 {targets}을(를) 감독하지 않습니다.",
           "target_took": "[감독 지정] 사람이 패널에서 이 세션의 감독을 %s 세션에게 맡겼습니다. 이제 그 세션이 이 세션에 지시를 "
                          "보냅니다." % STEWARD_NAME,
           "target_let_go": "[감독 지정] 사람이 패널에서 이 세션을 %s 세션의 감독에서 뺐습니다. 이제 그 세션은 이 세션에 지시하지 "
                            "않습니다." % STEWARD_NAME,
           "taken_over": "사람이 패널에서 {targets}의 감독을 이 세션에서 %s 세션으로 옮겼습니다. 이 세션은 이제 옮겨 간 세션에 "
                         "지시하지 않습니다." % STEWARD_NAME},
}


def steward_text(lang, role="", took=(), let_go=()):
    words = WORDS[lang]
    parts = [words[role]] if role else []
    parts += [words[key].format(targets=", ".join(NAME[s] for s in sids)) for key, sids in (("took", took), ("let_go", let_go)) if sids]
    return words["steward"].format(changes=" ".join(parts + ([NEXT[lang]] if took else [])))


@contextlib.contextmanager
def named(lang):
    """The person's declared language, Fleet's numbers and the pane headers' short summaries (a session with none: none)."""
    with mock.patch.dict(os.environ, {"FLEET_NOW_LANG": lang}), \
            mock.patch("fleet.session_tags.assigned_tag", lambda h, s: TAG.get(s)), \
            mock.patch("fleet.herdr_projection.session_title", lambda h, s: SUMMARY.get(s, "")):
        yield


def told_by_steward(relation):
    """What the steward told its targets through `peer-steward prompt`: ``(receiver session id, body)``."""
    return [(target.split(":", 1)[1], body) for target, body, *_rest in relation.notices]


class Words(unittest.TestCase):
    def save(self, relation, request, lang):
        """The save, and each Hearting notice it gave: ``(receiver session id, subject, text, required_action)``."""
        with named(lang):
            answer = relation.save(request)
        return answer, [(target.split(":", 1)[1], subject, text, action) for target, text, action, subject in relation.told]

    def test_1_each_sentence_says_the_person_did_it_and_who_supervises_whom(self):
        for lang in ("en", "ko"):
            words = WORDS[lang]
            with self.subTest(lang):
                # [01] let go; [02] and [03] taken (their summaries beside them, one with quotes and too long, clipped).
                relation = Relation(True, {A}, [A, B, C])
                answer, notices = self.save(relation, {"step": "save", "changes": [want(A, False), want(B, True), want(C, True)]}, lang)
                self.assertEqual([(r["sid"], r["ok"]) for r in answer["results"]], [(A, True), (B, True), (C, True)])
                self.assertEqual(notices, [(ME, words["subject"], steward_text(lang, took=[B, C], let_go=[A]), "run-steward-check")])
                self.assertEqual(told_by_steward(relation), [(B, words["target_took"]), (C, words["target_took"]),
                                                             (A, words["target_let_go"])])
                self.assertFalse(answer["lost"])
                # TURN OFF: let go of each, the role off; nothing to run next.
                relation = Relation(True, {A, D}, [A, D])
                answer, notices = self.save(relation, {"step": "off"}, lang)
                self.assertEqual(notices, [(ME, words["subject"], steward_text(lang, "off", let_go=[A, D]), "read-notice")])
                self.assertEqual(told_by_steward(relation), [(A, words["target_let_go"]), (D, words["target_let_go"])])
                # The role on with its first target; the role on with none yet.
                relation = Relation(False, set(), [B])
                answer, notices = self.save(relation, {"step": "save", "changes": [want(B, True)]}, lang)
                self.assertEqual(notices, [(ME, words["subject"], steward_text(lang, "on", took=[B]), "run-steward-check")])
                relation = Relation(False, set(), [B])
                answer, notices = self.save(relation, {"step": "save", "changes": []}, lang)
                self.assertEqual((notices, relation.notices), ([(ME, words["subject"], steward_text(lang, "on"), "read-notice")], []))
        # Seven or more sessions in one sentence: the first six, then how many more.
        many = [("claude", "1111aaaa-0000-4000-8000-0000000000%02d" % n, None) for n in range(10, 18)]
        with named("ko"):
            line = session_shell._notice_names(many, ui_text)
        self.assertEqual(line, ", ".join("claude:" + sid for _h, sid, _t in many[:6]) + " 외 2개")

    def test_1b_a_takeover_tells_the_earlier_steward_that_the_person_moved_its_target(self):
        for lang in ("en", "ko"):
            with self.subTest(lang):
                relation = Relation(True, set(), [A, B, D])
                release = relation.module.release_steward_target

                def released(steward_harness, steward_sid, harness, sid, **options):
                    if options.get("before") is None:
                        return release(steward_harness, steward_sid, harness, sid, **options)
                    return {"status": "released", "watches": 1, "marker": "removed", "reason": None}
                relation.module.release_steward_target = staticmethod(released)

                def claims(harness, sid, sessions=None, include_native=False, _claims=None, **_reads):   # (D's claim on [02])
                    _claims[("opencode", B)] = [(1.0, ("claude", D), ("claude", D), "2026-12-11T00:00:01Z"),
                                                (2.0, ("claude", ME), ("claude", ME), "2026-12-11T00:00:02Z")]
                    return []
                with mock.patch.object(collector, "role_targets", claims):
                    answer, notices = self.save(relation, {"step": "save", "changes": [want(B, True)]}, lang)
                self.assertEqual([(r["sid"], r["ok"], r.get("why")) for r in answer["results"]], [(B, True, "took-over")])
                words = WORDS[lang]
                self.assertEqual(notices, [(ME, words["subject"], steward_text(lang, took=[B]), "run-steward-check"),
                                           (D, words["subject"], words["taken_over"].format(targets=NAME[B]), "read-notice")])
                self.assertEqual(told_by_steward(relation), [(B, words["target_took"])])


class Reach(RealPrompt):
    """The real `cmd_prompt`, pending stores and notice courier; the relation is the stand-in's."""

    def setUp(self):
        super().setUp()
        for patch in (mock.patch("fleet.herdr_projection.session_title", lambda h, s: SUMMARY.get(s, "")),
                      mock.patch("fleet.session_tags.assigned_tag", lambda h, s: TAG.get(s))):
            patch.start()
            self.addCleanup(patch.stop)

    def rows(self):
        """Every notice the panel had a steward send, not yet received: ``{receiver session id: [(ref, state, text)]}``."""
        out = {}
        for row in self.peer._pending_rows(ref="steward-panel"):
            self.assertEqual(row["from"]["session_id"], ME)
            out.setdefault((row.get("bound_to") or row["to"]).get("session_id"), []).append((row["ref"], row["state"], row["text"]))
        return out

    def courier(self, ends):
        """One pass of the normal runner's notice courier over every Hearting notice waiting (its runner is not started)."""
        store = self.steward.peer_obligations.ObligationStore(session_notice._registry(None).resolve().parent)
        self.assertEqual(Path(store.state_root).resolve(), Path(os.environ["AGENT_PEER_LEDGER_ROOT"]).resolve())
        with mock.patch.object(session_shell, "exact_binding", side_effect=ends.binding), \
                mock.patch.object(session_shell, "control", side_effect=ends.control), \
                mock.patch.object(self.peer, "deliver_pending_codex", side_effect=ends.codex), \
                mock.patch.object(self.steward, "_herdr_prompt", side_effect=AssertionError("no window input")):
            self.steward._resume_session_notice_obligations(store.list(kinds={"run-notice"}), store)

    def test_2_the_steward_reads_a_hearting_notice_with_its_next_step_never_its_own_echo(self):
        seen = set()
        for lang in ("en", "ko"):
            words = WORDS[lang]
            with self.subTest(lang), mock.patch.dict(os.environ, {"FLEET_NOW_LANG": lang}):
                ends = Ends({B: "draft"})
                relation = Relation(True, set(), [A, B, C])
                answer = self.save(relation, {"step": "save", "changes": [want(A, True), want(B, True), want(C, True)]}, ends)
                self.assertFalse(answer["lost"])
                # Nothing from this window's session to itself; each target's notice is its steward's, by harness and session id.
                rows = {sid: new for sid, found in self.rows().items() if (new := [row for row in found if row[0] not in seen])}
                seen.update(row[0] for found in rows.values() for row in found)
                self.assertEqual(sorted(rows), sorted([A, B, C]))
                for found in rows.values():
                    self.assertTrue(found[0][2].startswith(words["target_took"] + "\n\n(peer-from: claude "), found[0][2])
                # The steward's own notice, which the courier hands into its idle, empty window.
                self.assertEqual(ends.pasted[1:], [])   # (at the save: [01]'s alone)
                self.courier(ends)
                (pasted,) = [text for text in ends.pasted if words["subject"] + ": " in text]
                self.assertIn("%s: %s (required_action=run-steward-check)" % (words["subject"], steward_text(lang, took=[A, B, C])), pasted)
                self.assertRegex(pasted, r"\(runtime-from: runtime \[\?\] Hearting runtime ; ref=[0-9a-f]{32}\)")
                self.assertNotIn("peer-from:", pasted)
                # The steward's own receipt settles it (the next notice to it waits until then, as any courier's does).
                store = self.steward.peer_obligations.ObligationStore(session_notice._registry(None).resolve().parent)
                (duty,) = store.list(kinds={"run-notice"})
                self.peer.receive_peer_message(pasted, {"harness": "claude", "session_id": ME})
                self.courier(ends)
                self.assertEqual((store.get(duty["id"])["state"], store.list(kinds={"run-notice"})), ("complete", []))

    def test_3_each_harness_has_its_notice_kept_and_handed_over_and_its_receipt_clears_the_mark(self):
        # Claude [01] and OpenCode [02] idle in a shell; Claude [04] with a person's draft; Codex [03] by its thread's queue;
        # OpenCode and Claude sessions with no shell (their next native callback takes it).
        E, F = "1111aaaa-0000-4000-8000-000000000005", "1111aaaa-0000-4000-8000-000000000006"
        harness = {A: "claude", B: "opencode", C: "codex", D: "claude", E: "opencode", F: "claude"}
        ends = Ends({D: "draft"})
        bare = ends.binding
        ends.binding = lambda h, s: (None, "attachment-unavailable") if s in (E, F) else bare(h, s)
        relation = Relation(True, set(), [A, B, C, D, E, F])
        relation.key.update({E: ("opencode", E), F: ("claude", F)})
        changes = [{"harness": harness[s], "sid": s, "want": True} for s in harness]
        answer = self.save(relation, {"step": "save", "changes": changes}, ends)
        self.assertEqual(([(r["sid"], r["ok"]) for r in answer["results"]], answer["lost"]), ([(s, True) for s in harness], False))
        rows = self.rows()
        self.assertEqual({sid: [state for _ref, state, _text in found] for sid, found in rows.items()},
                         {A: ["queued"], B: ["queued"], C: ["pending"], D: ["pending"], E: ["pending"], F: ["pending"]})
        ref = {sid: found[0][0] for sid, found in rows.items()}
        self.assertEqual(ends.queued, [ref[C]])                                             # Codex: its thread's exact queue
        self.assertEqual(sorted(sid for sid, operation, _ref in ends.asked if operation == "inject"), sorted([A, B]))
        self.assertFalse({E, F} & {sid for sid, *_rest in ends.asked})                     # no shell: none asked of one
        store = self.steward.peer_obligations.ObligationStore()
        self.assertTrue(all(store.get("message-" + r) for r in ref.values()))               # each kept by its delivery duty
        self.assertEqual([(r["sid"], r["notice"]) for r in answer["rows"]], [(s, True) for s in harness])
        # Each session's own receipt (of the text its carrier gave it) clears its mark, and only its own.
        for sid in (A, B, C, E, F):
            text = next(t for t in ends.pasted if ref[sid] in t) if sid in (A, B) else rows[sid][0][2]
            self.peer.receive_peer_message(text, {"harness": harness[sid], "session_id": sid})
        read = self.save(relation, {"step": "read"}, ends)
        self.assertEqual([(r["sid"], r["notice"]) for r in read["rows"]], [(s, s == D) for s in harness])

    def test_4_a_notice_kept_for_no_session_says_not_sent_and_the_save_stands(self):
        for reason in ("target-identity-changed", "attachment-ambiguous"):
            with self.subTest(reason):
                ends = Ends()
                bare = ends.binding
                ends.binding = lambda h, s: (None, reason) if s == C else bare(h, s)
                relation = Relation(True, set(), [A, C])
                answer = self.save(relation, {"step": "save", "changes": [want(A, True), want(C, True)]}, ends)
                self.assertEqual(([(r["sid"], r["ok"]) for r in answer["results"]], relation.held), ([(A, True), (C, True)], {A, C}))
                self.assertEqual((answer["note"], answer["lost"]), ("", True))
                self.assertNotIn(C, self.rows())    # nothing is kept for [03]: its refusal is sealed to no session
        node(POPUP + r"""
run(async()=>{
 for(const [lang,line] of [['en','✕ notice not sent · saved'],['ko','✕ 알림 못 보냄 · 저장은 됨']]){
  const c=host({steward:true,labels:input[lang]});c.panelAction('steward');c.answers.shift()({ok:true,steward:true,rows:input.answer.rows});await settle();
  c.stewardPress(c.table,0);c.stewardPress(c.table,1);c.stewardPress(c.table,2);c.answers.shift()(input.answer);await settle();
  const rows=c.stewardRows(c.table,40).map(text);
  assert.equal(rows.filter(l=>l===line).length,1,rows.join('\n'));
 }
});
""", {"answer": answer, "ko": labels("ko")})


if __name__ == "__main__":
    unittest.main()
