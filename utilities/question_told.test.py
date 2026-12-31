#!/usr/bin/env python3
"""``questions ask --about``: Cairn hears how a question about a handed page stands (``cairn.told/v1``).

A stand-in ``cairn`` answers ``contracts`` and ``told`` and keeps what it was sent; ``cairn.json`` beside it says how it
answers. The process that tells is the real one (``cairn_register.py __told``); the pages are real registration records in
the fixture's own state folder. No real Cairn, window or question file is touched.
"""
from __future__ import annotations
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])

import contextlib
import fcntl
import io
import json
import subprocess
import time
import unittest
import warnings
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent / "tools"))
import cairn_register as C  # noqa: E402
import human_wait_state as state  # noqa: E402
import page_delivery as D  # noqa: E402
import questions  # noqa: E402

CAIRN = r'''#!@PYTHON@
import json, os, sys, time
BASE = os.path.dirname(os.path.abspath(__file__))
conf = json.load(open(os.path.join(BASE, 'cairn.json')))
command = sys.argv[1]
request = json.load(open(sys.argv[3])) if len(sys.argv) > 3 else None
with open(os.path.join(BASE, 'calls.log'), 'a') as log:
    log.write(json.dumps({'command': command, 'request': request}) + '\n')
time.sleep(conf.get('sleep', 0))
if conf.get('exit'):
    sys.exit(conf['exit'])
if command == 'contracts':
    print(json.dumps({'schema': 'cairn.contracts/v1', 'state': 'on', 'server_root': conf['root'], 'accepts': conf['accepts']}))
    sys.exit(0)
rid, question = request['registration_id'], request['question']
db_path = os.path.join(BASE, 'db.json')
db = json.load(open(db_path)) if os.path.exists(db_path) else {}
key = rid + ' ' + question['id']
prior = db.get(key)
status = 'unknown-registration' if rid in conf.get('unknown', []) else 'duplicate' if prior == question else 'stored'
if status == 'stored' and not (prior and prior['state'] != 'asked' and question['state'] == 'asked'):
    db[key] = question
    json.dump(db, open(db_path, 'w'))
print(json.dumps({'ok': True, 'status': status, 'registration_id': rid, 'question_id': question['id'],
                  **({'sequence': len(db)} if status == 'stored' else {})}))
'''


class Told(unittest.TestCase):
    def setUp(self):
        from fixtures.message_questions import MessageQuestionFixture
        fixture = MessageQuestionFixture()
        self.f = fixture.__enter__()
        self.addCleanup(fixture.__exit__, None, None, None)
        self.addCleanup(self.settle)
        self.cairn = self.f.root / "cairn"
        self.cairn.mkdir()
        (self.cairn / "cairn").write_text(CAIRN.replace("@PYTHON@", sys.executable))
        (self.cairn / "cairn").chmod(0o755)
        self.answers()
        self.config = self.f.root / "config" / "hearting" / "cairn-register.json"
        self.config.parent.mkdir(parents=True, exist_ok=True)
        self.set_way()
        self.first, self.second = self.page("first"), self.page("second")

    # -- fixtures -------------------------------------------------------
    def answers(self, **conf):
        (self.cairn / "cairn.json").write_text(json.dumps(
            {"root": str(self.cairn), "accepts": ["cairn.instant-registration/v1", "cairn.told/v1"], **conf}))

    def set_way(self, **way):
        self.config.write_text(json.dumps({"schema_version": 1, **(way or {
            "cairn_command": str(self.cairn / "cairn"), "server_root": str(self.cairn)})}))

    def page(self, folder, standing="accepted", name=None):
        """A page handed over with `hearting show`: its row there, its registration's record and the note between them."""
        shown, token = C.show_state(), C._h(folder, 16)
        artifact, version = "show_" + C._h(folder), C._h("v" + folder, 16)
        attention = C.attention_id("proj_x", "work_x", artifact, "select")
        store = C.Turn(shown).store
        rid = C.registration_id(artifact, version, attention, store.host)
        bundles = D._registry(shown)
        bundles[token] = {"id": D._bundle_id(token), "name": name or folder, "source": "/gone/" + folder,
                          "entry": "index.html", "updated": time.time(), "order": 1}
        shown.mkdir(parents=True, exist_ok=True)
        D._save_registry(shown, bundles)
        page = {"id": bundles[token]["id"], "token": token, "registration_id": rid, "artifact_id": artifact,
                "version_id": version, "attention_id": attention}
        self.stands(page, standing)
        store.point(token, {"root": store.key, "order": 1, "registration_id": rid, "artifact_id": artifact})
        return page

    def stands(self, page, standing):
        store = C.Turn(C.show_state()).store
        path = store.record_path(page["artifact_id"], page["registration_id"])
        C._write_private(path, json.dumps({
            "schema": C.RECORD_SCHEMA, **{key: page[key] for key in ("registration_id", "artifact_id", "version_id", "attention_id")},
            "label": "v1", "created_at": C._utc(), "request": "{}", "bundle_sha256": "0", "state": standing}))

    def about(self, *pages):
        return D.registrations_of([page["id"] for page in pages])

    def ask(self, *pages, **kwargs):
        signal, envelope = self.f.ask(about=self.about(*pages) if pages else None, **kwargs)
        return signal, envelope

    def settle(self):
        """Wait for the process that tells, if one runs."""
        with contextlib.suppress(FileNotFoundError), open(state.state_root() / "cairn-told.lock") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)

    def flush(self):
        state.flush_message_decisions()
        self.settle()

    def calls(self, command="told"):
        log = self.cairn / "calls.log"
        rows = [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []
        return [row["request"] for row in rows if row["command"] == command]

    def later(self, seconds):
        """The clock of the next passes, this much on."""
        real = time.time
        patch = mock.patch.object(state.time, "time", lambda: real() + seconds)
        patch.start()
        self.addCleanup(patch.stop)

    def row(self, signal):
        return state._find_message(signal["id"])

    def told(self, signal):
        return [page.get("told") for page in self.row(signal)["about"]]

    def record(self, signal, *extra):
        """The asking session records the answer itself (`questions answer`)."""
        board = {"complete": True, "items": [{"id": signal["id"], "owner": {
            "harness": signal["harness"], "session_id": signal["session_id"]}}]}
        out = io.StringIO()
        with mock.patch.object(questions, "load_board", return_value=board), contextlib.redirect_stdout(out), \
                mock.patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": signal["session_id"]}):
            self.assertEqual(questions.main(["answer", signal["id"], *extra]), 0)

    def panel(self, signal, envelope, *values):
        """The person picks in the panel, and the answer reaches the asking window."""
        self.assertEqual(self.f.submit_values(envelope, values)["state"], "submitted")
        wire, _, recipient = self.f.prepare(signal)
        self.f.peer.receive_peer_message(wire, recipient)
        self.settle()


class RequestTests(Told):
    """What goes for each way a question stands and ends."""

    def last(self, signal, page=None):
        request = self.calls()[-1]
        self.assertEqual((set(request), request["schema"], request["registration_id"]),
                         ({"schema", "registration_id", "question"}, "cairn.told/v1", (page or self.first)["registration_id"]))
        question = request["question"]
        self.assertEqual((question.pop("id"), question.pop("asked_at")),
                         (signal["id"], C._utc(int(signal["since"] * 1000))))
        if "ended_at" in question:
            self.assertEqual(question.pop("ended_at"), C._utc(int(state.stands_since(self.row(signal)) * 1000)))
        else:
            self.assertEqual(question["state"], "asked")
        return question

    def test_asked_then_answered_in_the_panel(self):
        signal, envelope = self.ask(self.first, choices=["가", "나"])
        self.flush()
        self.assertEqual(self.last(signal), {"state": "asked"})
        self.panel(signal, envelope, "나")
        self.assertEqual(self.last(signal), {"state": "answered", "where": "panel", "answer": "나"})
        self.assertEqual((len(self.calls()), self.told(signal)), (2, ["answered"]))
        self.flush()
        self.assertEqual(len(self.calls()), 2)          # the same state is not told twice

    def test_a_choice_and_the_note_beside_it(self):
        signal, envelope = self.ask(self.first, choices=["가", "나"])
        self.panel(signal, envelope, "가", "글은\n조금 줄여서")
        self.assertEqual(self.last(signal), {"state": "answered", "where": "panel", "answer": "가 — 글은 조금 줄여서"})

    def test_several_choices(self):
        signal, envelope = self.ask(self.first, choices=["가", "나", "다"], multi=True)
        self.panel(signal, envelope, "다", "가", "둘 다")
        self.assertEqual(self.last(signal)["answer"], "가 · 다 — 둘 다")

    def test_words_alone_are_cut_at_two_hundred_characters(self):
        signal, envelope = self.ask(self.first)
        self.panel(signal, envelope, "한" * 250)
        self.assertEqual(self.last(signal), {"state": "answered", "where": "panel", "answer": "한" * 200})

    def test_recorded_by_the_asking_window(self):
        signal, _ = self.ask(self.first, choices=["가", "나"])
        self.record(signal, "--choice", "1")            # (the command itself starts the telling)
        self.settle()
        self.assertEqual(self.last(signal), {"state": "answered", "where": "session", "answer": "가"})

    def test_typed_in_the_window_with_choices_and_without(self):
        signal, _ = self.ask(self.first, choices=["가", "나"])
        self.f.direct(signal, "2번")
        self.flush()
        self.assertEqual(self.last(signal), {"state": "answered", "where": "session", "answer": "나"})
        signal, _ = self.ask(self.first, sid="another-window", text="무엇을 고칠까요?")
        self.f.direct(signal, "그런데 다른 얘기인데")
        self.flush()
        self.assertEqual(self.last(signal), {"state": "answered", "where": "session"})

    def test_a_secret_question_never_sends_its_answer(self):
        signal, envelope = self.ask(self.first, choices=["가", "나"], secret=True)
        self.panel(signal, envelope, "가")
        self.assertEqual(self.last(signal), {"state": "answered", "where": "panel"})

    def test_withdrawn(self):
        signal, _ = self.ask(self.first)
        state.close_message(signal["harness"], signal["session_id"], signal["seat_key"], signal["id"])
        self.flush()
        self.assertEqual(self.last(signal), {"state": "withdrawn"})

    def test_two_pages_are_two_requests_and_no_page_is_none(self):
        signal, envelope = self.ask(self.first, self.second, choices=["가", "나"])
        self.panel(signal, envelope, "가")
        self.assertEqual(sorted(request["registration_id"] for request in self.calls()),
                         sorted((self.first["registration_id"], self.second["registration_id"])))
        self.assertEqual({request["question"]["answer"] for request in self.calls()}, {"가"})
        plain, envelope = self.ask(sid="plain-window", choices=["가", "나"])
        with mock.patch.object(state.subprocess, "Popen", side_effect=AssertionError("started")), \
                mock.patch.object(state, "_tell_cairn", side_effect=AssertionError("looked")):
            self.panel(plain, envelope, "가")
            state.flush_message_decisions()
        self.assertNotIn("about", self.row(plain))
        self.assertEqual(len(self.calls()), 2)


class WaitTests(Told):
    """Nobody waits for Cairn, and what did not go goes once, later."""

    def starts(self):
        """Every process that tells from here on, counted; each is the real one."""
        started, real = [], subprocess.Popen

        def popen(argv, *args, **kwargs):
            if "__told" in argv:
                started.append(argv)
            return real(argv, *args, **kwargs)
        patch = mock.patch.object(state.subprocess, "Popen", popen)
        patch.start()
        self.addCleanup(patch.stop)
        return started

    def test_a_cairn_that_does_not_answer_holds_nothing(self):
        signal, envelope = self.ask(self.first, choices=["가", "나"])
        self.answers(sleep=6)
        began = time.monotonic()
        state.flush_message_decisions()                                 # a hook
        self.assertEqual(self.f.submit_values(envelope, ["가"])["state"], "submitted")      # the panel
        state.flush_message_decisions()
        self.assertLess(time.monotonic() - began, 3)
        self.assertEqual((self.calls(), self.told(signal)), ([], [None]))
        self.answers()      # (for the rest of what that process does)

    def test_what_did_not_go_waits_and_then_goes_once(self):
        started = self.starts()
        for case, conf in (("not known yet", {"accepts": ["cairn.instant-registration/v1"]}), ("busy", {"exit": 75}),
                           ("off", {"exit": 1})):
            with self.subTest(case):
                del started[:]
                before = len(self.calls())
                self.answers(**conf)
                signal, _ = self.ask(self.first, sid="window-" + case.split()[0], text=case)
                for _ in range(100):
                    state.flush_message_decisions()
                self.settle()
                for _ in range(100):
                    state.flush_message_decisions()
                self.settle()
                self.assertEqual((len(started), self.told(signal)), (1, [None]))
                self.answers()
                self.flush()                                             # it is not its time yet
                self.assertEqual((len(started), len(self.calls())), (1, before))
                with mock.patch.object(state, "CAIRN_AGAIN_SECONDS", 0.0):
                    self.flush()
                self.flush()
                self.assertEqual((len(started), len(self.calls()), self.told(signal)), (2, before + 1, ["asked"]))

    def test_a_cairn_command_that_is_gone_waits(self):
        (self.cairn / "cairn").rename(self.cairn / "away")
        # (the setting names a command that is not there: nothing can be told, and nothing is broken)
        self.set_way(cairn_command=str(self.cairn / "away"), server_root=str(self.cairn))
        signal, _ = self.ask(self.first)
        self.set_way()
        self.flush()
        self.assertEqual(self.told(signal), [None])
        (self.cairn / "away").rename(self.cairn / "cairn")
        self.later(state.CAIRN_AGAIN_SECONDS + 1)
        self.flush()
        self.assertEqual(self.told(signal), ["asked"])

    def test_a_new_state_goes_at_once_while_an_earlier_one_waits(self):
        self.answers(accepts=[])
        signal, _ = self.ask(self.first, choices=["가", "나"])
        self.flush()
        self.answers()
        self.record(signal, "--choice", "1")
        self.settle()
        self.assertEqual([request["question"]["state"] for request in self.calls()], ["answered"])

    def test_a_week_is_enough(self):
        self.answers(accepts=[])
        signal, _ = self.ask(self.first)
        started = self.starts()
        self.later(state.CAIRN_GIVES_UP_SECONDS + 60)
        self.answers()
        self.flush()
        self.assertEqual((started, self.told(signal)), ([], [None]))

    def test_an_unknown_registration_is_told_no_more(self):
        self.answers(unknown=[self.first["registration_id"]])
        signal, envelope = self.ask(self.first, self.second, choices=["가", "나"])
        self.flush()
        self.assertEqual(self.told(signal), ["unknown", "asked"])
        self.panel(signal, envelope, "가")
        self.assertEqual(self.told(signal), ["unknown", "answered"])
        self.assertEqual([request["registration_id"] for request in self.calls()].count(self.first["registration_id"]), 1)

    def test_a_page_cairn_has_not_received_waits_for_it(self):
        page = self.page("later", standing="pending")
        signal, _ = self.ask(page)
        self.flush()
        self.assertEqual((self.calls(), self.told(signal)), ([], [None]))
        self.stands(page, "accepted")
        self.later(state.CAIRN_AGAIN_SECONDS + 1)
        self.flush()
        self.assertEqual((len(self.calls()), self.told(signal)), (1, ["asked"]))

    def test_cut_off_between_the_sending_and_the_note(self):
        signal, _ = self.ask(self.first, choices=["가", "나"])
        row = self.row(signal)
        request = self.cairn / "request.json"
        request.write_text(json.dumps({"schema": C.TOLD_SCHEMA, "registration_id": self.first["registration_id"],
                                       "question": C.question_words(row, "asked", state.stands_since(row))}))
        subprocess.run([str(self.cairn / "cairn"), "told", "--request", str(request)], check=True, stdout=subprocess.DEVNULL)
        kept = (self.cairn / "db.json").read_text()
        self.flush()                                                     # it went, and nothing here says so: it goes again
        self.assertEqual(((self.cairn / "db.json").read_text(), len(self.calls()), self.told(signal)), (kept, 2, ["asked"]))

    def test_a_teller_that_was_killed_is_followed_by_one_later(self):
        self.answers(sleep=20)
        signal, _ = self.ask(self.first)
        started, real, children = self.starts(), state.end_with_test, []
        with mock.patch.object(state, "end_with_test", lambda child: (children.append(child), real(child))):
            state.flush_message_decisions()
        children[0].kill()
        children[0].wait()
        self.answers()
        self.flush()
        self.assertEqual(len(started), 1)
        self.later(state.CAIRN_AGAIN_SECONDS + 1)
        self.flush()
        self.assertEqual((len(started), self.told(signal)), (2, ["asked"]))

    def test_what_ends_while_one_is_telling_goes_with_it(self):
        self.answers(sleep=1)
        signal, _ = self.ask(self.first, choices=["가", "나"])
        started = self.starts()
        state.flush_message_decisions()
        self.f.direct(signal, "1")
        self.flush()
        self.assertEqual((len(started), self.told(signal)), (1, ["answered"]))

    def test_an_ended_question_still_owed_is_not_pruned(self):
        signal, _ = self.ask(self.first)
        state.close_message(signal["harness"], signal["session_id"], signal["seat_key"], signal["id"])
        for number in range(state._TERMINAL_QUESTIONS_KEPT + 2):
            other, _ = self.f.ask(text=f"other {number}")
            state.close_message(other["harness"], other["session_id"], other["seat_key"], other["id"])
        self.assertIsNotNone(self.row(signal))
        self.flush()
        self.assertEqual(self.calls()[-1]["question"]["state"], "withdrawn")
        other, _ = self.f.ask(text="the last")
        self.assertIsNone(self.row(signal))

    def test_a_compacted_window_and_one_that_took_the_question_over_end_it(self):
        import session_tidy as tidy
        signal, envelope = self.ask(self.first, sid="compacted-window", choices=["가", "나"])
        tidy.run_hook("claude", "compact", signal["session_id"], cwd=str(self.f.root), emit=lambda text: None)
        self.settle()
        self.panel(signal, envelope, "가")
        self.assertEqual(self.calls()[-1]["question"]["answer"], "가")
        signal, envelope = self.ask(self.first, choices=["가", "나"])
        self.flush()
        # The asking window ended; the question is answered in its successor's: the row stays with the one that asked.
        with mock.patch.object(state, "message_holder", return_value=("claude", "successor-window")), \
                mock.patch.object(state, "message_way", return_value=[("claude", "successor-window")]):
            result = state._submit_message(envelope, {"answers": {"message-response": ["나"]}}, "successor-action",
                                           recorded_by=("claude", "successor-window"))
        self.assertEqual(result["state"], "applied")
        self.flush()
        self.assertEqual(self.calls()[-1]["question"]["answer"], "나")


class AboutTests(Told):
    """``--about`` at the command line."""

    def run_ask(self, *argv):
        import session_tidy as tidy
        from fleet import process_identity
        out, err = io.StringIO(), io.StringIO()
        with mock.patch("dispatch_parent_completion.interactive_parent_identity", return_value=("claude", "native-question-session")), \
                mock.patch.object(tidy, "resolve_seat", return_value=self.f.seat()), \
                mock.patch.object(process_identity, "current_launch_context", return_value=None), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err), warnings.catch_warnings():
            warnings.simplefilter("ignore", ResourceWarning)        # (the process that tells is left running on purpose)
            code = questions.main(["ask", *argv, "--json"])
        self.settle()
        return code, json.loads(out.getvalue())["id"] if out.getvalue() else None, err.getvalue()

    def kept(self, item):
        return [page["registration_id"] for page in state._find_message(item).get("about", ())]

    def test_an_id_as_printed_a_name_and_both(self):
        first, second = self.first["registration_id"], self.second["registration_id"]
        for argv, want in ((["--about", self.first["id"]], [first]), (["--about", f"[{self.first['id']}]"], [first]),
                           (["--about", "second"], [second]), (["--about", "first", "--about", "second"], [first, second]),
                           (["--about", "first", "--about", self.first["id"]], [first])):
            with self.subTest(argv):
                code, item, err = self.run_ask("about " + " ".join(argv), "--choice", "a", "--choice", "b", *argv)
                self.assertEqual((code, err, self.kept(item)), (0, "", want))
        self.assertEqual({request["question"]["state"] for request in self.calls()}, {"asked"})     # told by the command itself

    def test_what_is_not_found_asks_nothing(self):
        self.page("twin-a", name="twin")
        self.page("twin-b", name="twin")
        self.page("no-registration")
        next((C.show_state() / "cairn" / "pages").glob(C._h("no-registration", 16) + ".json")).unlink()
        for ref, said in (("nowhere", "nowhere: no page handed over"), ("twin", "twin: 2 pages handed over have that name"),
                          ("no-registration", "no registration on Cairn"), ("", "no page handed over")):
            with self.subTest(ref):
                code, item, err = self.run_ask("a question", "--about", "first", "--about", ref)
                self.assertEqual((code, item, len(err.splitlines())), (2, None, 1))
                self.assertIn(said, err)
        self.assertEqual((state.read_signals(), self.calls()), ([], []))

    def test_with_nowhere_to_tell_the_question_stands(self):
        ways = {"none": None, "broken": "{", "inbox": json.dumps(
            {"schema_version": 1, "inbox_path": str(self.f.root / "inbox"), "host": "here"})}
        for way, text in ways.items():
            with self.subTest(way):
                self.config.unlink(missing_ok=True)
                if text is not None:
                    self.config.write_text(text)
                code, item, err = self.run_ask("asked with " + way, "--choice", "a", "--choice", "b", "--about", "nowhere")
                self.assertEqual((code, err, "about" in state._find_message(item)), (0, "", False))
        self.assertEqual((self.calls(), self.calls("contracts")), ([], []))
        self.assertFalse((state.state_root() / "cairn-told.lock").exists())

    def test_the_same_open_question_takes_the_page_it_did_not_have(self):
        _, item, _ = self.run_ask("the same question")
        self.assertEqual(self.kept(item), [])
        self.assertEqual(self.run_ask("the same question", "--about", "first")[1], item)
        self.assertEqual(self.run_ask("the same question", "--about", "first", "--about", "second")[1], item)
        self.assertEqual(self.kept(item), [self.first["registration_id"], self.second["registration_id"]])
        self.assertEqual(len(self.calls()), 2)


if __name__ == "__main__":
    unittest.main()
