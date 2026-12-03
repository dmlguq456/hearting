#!/usr/bin/env python3
"""What the sender sees and when they get a notice for a held Codex message."""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
import contextlib
import importlib.util
import io
import json
import subprocess
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

_spec = importlib.util.spec_from_file_location(
    "peer_steward_retire_fixture", Path(__file__).with_name("peer_steward_retire.test.py"))
fixture = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(fixture)
steward = fixture.peer_steward
peer = steward.peer_message

import peer_request
import session_shell
from fleet import details, session_line, session_panel
from fleet.explorer import live, pages
from fleet.explorer.frame import draw
from fleet.explorer.state import NavState


_SID = "codex-thread"
_PREFIX = "native-queue-held-interrupted:"
_WORDS = {
    "ko": ("전달 대기", {
        "screen-unknown": "받는 창의 입력칸을 확인하지 못함 · 그 창을 확인하고 준비되면 새 차례 시작",
        "draft": "입력창에 글 있음 · 보내거나 지우면 받음",
        "form": "메뉴·질문 창 열림 · 닫으면 받음",
        "user-queue": "사람이 넣은 글이 큐에서 앞에 있음 · 받는 창에서 그 글을 먼저 보내거나 큐에서 빼기",
        "start-refused": "Codex가 새 차례를 열지 않음 · 받는 창에서 준비되면 새 차례 시작",
    }),
    "en": ("awaiting delivery", {
        "screen-unknown": "the receiving window's input could not be checked · check that window and start a new turn when ready",
        "draft": "text stands in its input · it goes in once that is sent or cleared",
        "form": "a menu or question is open · it goes in once that closes",
        "user-queue": "a message queued by a person is ahead · let it run or remove it in the receiving window",
        "start-refused": "Codex declined to start a new turn · start a new turn in the receiving window when ready",
    }),
}


class CodexQueueHeldNoticeTest(unittest.TestCase):
    def setUp(self):
        self.world = fixture.ReceiverStateRetentionCycleTest()
        self.addCleanup(self.world.doCleanups)
        self.world.setUp()
        self.world.server = self.world._AppServer()

    def _held(self):
        row = self._prompt("codex", _SID)
        self.assertEqual((row["state"], row["receipt"]), ("queued", _PREFIX + "screen-unknown"))
        return row

    def _prompt(self, harness, sid):
        previous = {record["transfer_ref"] for record in self.world._all_records()}
        self._command("prompt", harness + ":" + sid, f"[steer] synthetic message {len(previous)}")
        ref, = {record["transfer_ref"] for record in self.world._all_records()} - previous
        return peer._read_pending(ref)

    def _command(self, *argv):
        args = steward.build_parser().parse_args(argv)
        out = io.StringIO()
        with contextlib.redirect_stdout(out), mock.patch.dict(sys.modules, {steward.__name__: steward}):
            rc = args.func(args)
        self.assertEqual(rc, 0, out.getvalue())
        return out.getvalue()

    def _fleet(self, row, now):
        parties = [row["from"], row["to"]]
        observed = details._peer_requests(
            [SimpleNamespace(**party) for party in parties], self.world._all_records(), now)
        sessions = [{**party, "session_tag": tag, "liveness": "idle", "cwd": "/fixture",
                     "title": tag} for party, tag in zip(parties, ("f5", "a3"))]
        return live.build_view_model({"sessions": sessions, "resources": [], "observations": {
            "optional:peers": {"state": "success", "messages": observed}}}, now=now)

    def _sender_hook(self, row, stream=None):
        stream = io.StringIO() if stream is None else stream
        peer.emit_peer_context(row["from"], "UserPromptSubmit", stream=stream, native_delivery=True)
        return stream.getvalue()

    def _delay(self, row, count):
        store = steward.peer_obligations.ObligationStore()
        delay = store.get("delay-" + row["ref"])
        observed = int(delay is not None)
        self.assertEqual(observed, count, "age=%gs delay_duties=%d" % (
            time.time() - row["created"], observed))
        return delay

    def test_01_show_panel_and_fleet_request_agree(self):
        with self.world._codex_world("codex", _SID, empty=False):
            self._command("request", "codex:" + _SID, "Review the synthetic input", "--title", "Queue sample")
            sender = "sid-steward"
            now = time.time()
            views, _paths = session_shell._request_views("claude", sender, now)
            view, = views
            record = view["record"]
            ref = record["revisions"][0]["transfer_ref"]
            row = view["rows"][ref]
            self.assertEqual((row["state"], row["receipt"]), ("queued", _PREFIX + "screen-unknown"))
            for lang, (head, reasons) in _WORDS.items():
                with self.subTest(lang=lang), mock.patch.dict(os.environ, {"FLEET_NOW_LANG": lang}):
                    show = next(line for line in self._command("show", record["id"]).splitlines()
                                if line.startswith("revision=1 "))
                    panel, = session_panel.request_rows(views, now, lambda *_: None)
                    fleet = self._fleet(row, now)
                    request, = fleet.peer_edges["sessions"]["f5"]["requests"]
                    screen = draw(fleet, NavState(scope="session:f5"), 250, 48, beat=1).text_rows()
                    print(f"{lang} show: {show}")
                    print(f"{lang} panel: {panel['status']}")
                    print(f"{lang} fleet: {request['status']}")
                    expected = head + " · " + reasons["screen-unknown"]
                    self.assertEqual((show.split(" delivery=")[1], panel["status"], request["status"]),
                                     (expected, expected, expected))
                    self.assertIn(expected, [line[1] for line in panel["details"]])
                    self.assertTrue(any(expected in line for line in screen), screen)

    def test_02_reasons_and_fallback_in_both_languages_on_message_lines(self):
        with self.world._codex_world("codex", _SID, empty=False):
            row = self._held()
            sent, _paths = session_shell._sent_peer_messages(row["from"]["session_id"])
            self.assertEqual(sent[0]["status"], "unknown")
            now = time.time()
            for lang, (head, reasons) in _WORDS.items():
                fallback = reasons["screen-unknown"]
                for suffix, cause in (*reasons.items(), ("unrecognized", fallback), ("", fallback)):
                    with self.subTest(lang=lang, suffix=suffix), mock.patch.dict(
                            os.environ, {"FLEET_NOW_LANG": lang}):
                        peer._save_pending(dict(row, receipt=_PREFIX + suffix))
                        panel, = session_line.peer_message_rows(
                            [], sent, lambda *_: None, now=now, pending_of=peer._read_pending)
                        fleet, = self._fleet(row, now).peer_edges["sessions"]["f5"]["messages"]
                        expected = [head + " · " + cause, "dim", head]
                        self.assertEqual(panel["delivery"], expected)
                        self.assertEqual(list(fleet["delivery"]), expected)

    def test_03_held_notice_at_five_minutes_once(self):
        with self.world._codex_world("codex", _SID, empty=False), mock.patch.dict(
                os.environ, {"FLEET_NOW_LANG": "en"}):
            row = self._held()
            notice_ref = None
            for age, count in ((299, 0), (300, 1), (315, 1), (3600, 1)):
                with mock.patch.object(steward.time, "time", return_value=row["created"] + age):
                    self.world._pass()
                    delay = self._delay(row, count)
                if delay:
                    ref = delay["observation"].get("transfer_ref") or delay["observation"]["ref"]
                    self.assertEqual(ref, notice_ref or ref)
                    notice_ref = ref
            body = delay["intent"]["body"]
            self.assertIn(_WORDS["en"][1]["screen-unknown"], body)
            print("notice:", body.replace(row["ref"], "<ref>"))
            self.assertEqual(len(self.world.server.params("thread/queue/add")), 1)
            self.assertEqual(self.world.server.params("thread/queue/start"), [])
            self.assertEqual(self.world.sent, [])

    def test_04_exact_receipt_skips_notice_and_ordinary_waits_one_hour(self):
        with self.world._codex_world("codex", _SID, empty=False):
            for receive_at in (299, 3600):
                with self.subTest(receive_at=receive_at):
                    row = self._held()

                    def receive(*_args, **_kwargs):
                        self.world._receive(row["ref"], "codex", _SID)

                    with mock.patch.object(steward.time, "time", return_value=row["created"] + receive_at):
                        if receive_at < 300:
                            receive()
                        else:
                            # The runner has already read the original when the exact receipt lands.
                            with mock.patch.object(peer, "deliver_pending_codex", side_effect=receive):
                                self.world._pass()
                    self.assertEqual(peer._read_pending(row["ref"])["state"], "received")
                    with mock.patch.object(steward.time, "time", return_value=row["created"] + 3601):
                        self.world._pass()
                        self._delay(row, 0)
            row = self._held()
            self.world.host.status["empty"] = True
            with mock.patch.object(steward.time, "time", return_value=row["created"] + 300):
                self.world._pass()
                self.assertEqual(peer._read_pending(row["ref"])["receipt"], "native-queue-started")
                self._delay(row, 0)

        with self.world._world("claude", "sid-busy", empty=False):
            row = self._prompt("claude", "sid-busy")
            self.assertEqual(row["state"], "pending")
            for age, count in ((300, 0), (3599, 0), (3600, 1)):
                with mock.patch.object(steward.time, "time", return_value=row["created"] + age):
                    self.world._pass()
                    self._delay(row, count)

    def test_05_concurrent_sender_hook_and_runner_notify_once(self):
        for courier_first in (True, False):
            with self.subTest(courier_first=courier_first), self.world._codex_world("codex", _SID, empty=False):
                row = self._held()
                output = []
                with mock.patch.object(steward.time, "time", return_value=row["created"] + 3610):
                    if courier_first:
                        prepare = peer.prepare_peer_message

                        def during_prepare(*args, **kwargs):
                            output.append(self._sender_hook(row))
                            return prepare(*args, **kwargs)

                        with mock.patch.object(peer, "prepare_peer_message", side_effect=during_prepare):
                            self.world._pass()
                    else:
                        stream = io.StringIO()
                        # The hook has claimed the warning and has not yet finished flushing it.
                        with mock.patch.object(stream, "flush", side_effect=self.world._pass):
                            output.append(self._sender_hook(row, stream))
                    output.extend((self._sender_hook(row), self._sender_hook(row)))
                    notice = "[notice] Your peer message ref " + row["ref"]
                    warning = "[peer-message] ref " + row["ref"][:8]
                    joined = "\n".join(output)
                    self.assertEqual(joined.count(notice) + joined.count(warning), 1, joined)
                    self._delay(row, int(courier_first))

    def test_sender_claim_during_delay_lookup_skips_the_runner_lock(self):
        with self.world._codex_world("codex", _SID, empty=False):
            row = self._held()
            notice_id = "delay-" + row["ref"]
            store_type = steward.peer_obligations.ObligationStore
            read_duty = store_type.get
            output = []

            def lookup(store, duty_id):
                result = read_duty(store, duty_id)
                if duty_id == notice_id and not output:
                    # The hook reads the same empty duty while the runner's lookup is in flight.
                    with mock.patch.object(store_type, "get", read_duty):
                        output.append(self._sender_hook(row))
                    lock.reset_mock()
                return result

            with mock.patch.object(steward.time, "time", return_value=row["created"] + 3610), \
                    mock.patch.object(store_type, "get", lookup), \
                    mock.patch.object(peer, "pending_lock", wraps=peer.pending_lock) as lock:
                self.assertIsNone(steward._ensure_sender_delay_notice_if_due(row))
                lock.assert_not_called()
            self.assertEqual(len(output), 1)
            self.assertEqual(output[0].count("[peer-message] ref " + row["ref"][:8]), 1)
            self._delay(row, 0)

    def test_busy_warning_receipt_keeps_the_turn_record_and_watch_ack(self):
        run = subprocess.run
        path = Path(__file__).resolve().parents[1] / "hooks" / "peer-message-record.py"
        spec = importlib.util.spec_from_file_location("held_notice_prompt_hook", path)
        hook = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(hook)
        with self.world._codex_world("codex", _SID, empty=False), contextlib.ExitStack() as contention:
            row = self._held()
            sid = row["from"]["session_id"]
            _text, incoming = peer.prepare_peer_message(
                "[gate] Follow up this fixture.", row["to"], row["from"], defer=True)
            watch_id = "a" * 16
            watch = {"watch_id": watch_id, "receipt_state": "done", "target": "fixture"}
            paths = steward._watch_paths(watch_id)
            paths.arm.parent.mkdir(exist_ok=True)
            paths.arm.write_text(json.dumps({**watch, "steward": row["from"]}), encoding="utf-8")
            payload = {"session_id": sid, "prompt_id": "fixture-turn"}

            class Output(io.StringIO):
                def flush(self):
                    super().flush()
                    # A runner that already saw a stale row can get the lock after the flush.
                    contention.enter_context(peer.pending_lock(row["ref"]))

            def run_ack(argv, **kwargs):
                self.assertEqual(argv[1:3], ["-c", hook._ACK_SCRIPT])
                return run(argv, **kwargs)

            output = Output()
            with mock.patch.object(steward.time, "time", return_value=row["created"] + 3610), \
                    mock.patch.object(hook, "_read_stdin_json", return_value=payload), \
                    mock.patch.object(hook, "_peer_message_module", return_value=peer), \
                    mock.patch.object(hook, "sweep_undelivered", return_value=[watch]), \
                    mock.patch.object(hook.subprocess, "run", side_effect=run_ack), \
                    mock.patch.object(sys, "argv", [str(path), "prompt"]), \
                    contextlib.redirect_stdout(output):
                hook._STARTED = time.monotonic()
                hook.main()

            body = json.loads(output.getvalue())["hookSpecificOutput"]["additionalContext"]
            self.assertEqual(body.count("[peer-message] ref " + row["ref"][:8]), 1)
            self.assertIn("watch_id=" + watch_id, body)
            self.assertEqual(peer._read_pending(incoming)["state"], "received")
            turn = hook._carrier().read_state(sid, payload["prompt_id"], self.world.tmp_root)
            self.assertEqual(turn["owed"], [{"kind": "peer-report", "required_action": "follow-through"}])
            ack = json.loads(paths.ack.read_text(encoding="utf-8"))
            self.assertEqual((ack["watch_id"], ack["session_id"], ack["carrier"]),
                             (watch_id, sid, "userprompt-sweep"))
            self.assertEqual(peer._read_pending(row["ref"])["sender_notice_receipt"], "context-unverified")
            contention.close()
            with mock.patch.object(steward.time, "time", return_value=row["created"] + 3620):
                self.world._pass()
                self.assertEqual(self._sender_hook(row), "")
                self._delay(row, 0)

    def test_06_steward_check_counts_held_codex_delivery(self):
        with self.world._codex_world("codex", _SID, empty=False):
            self._held()
            owed = steward._steward_check_module()._pending_count(peer, "codex", _SID)
            self.assertEqual(owed, 1, "steward_check_owed=%d" % owed)

    def test_pruned_notice_is_not_recreated_or_emitted_again(self):
        with self.world._codex_world("codex", _SID, empty=False):
            row = self._held()
            notice = "[notice] Your peer message ref " + row["ref"]
            with mock.patch.object(steward.time, "time", return_value=row["created"] + 300):
                store = self.world._pass()
                delay = self._delay(row, 1)
                self.assertIn(notice, self._sender_hook(row))
                self.assertEqual(store.get(delay["id"])["state"], "complete")
                # The pre-notice snapshot has no stamp, but the existing duty is enough.
                with mock.patch.object(peer, "pending_lock", wraps=peer.pending_lock) as lock:
                    self.assertEqual(steward._ensure_sender_delay_notice_if_due(row)["id"], delay["id"])
                lock.assert_not_called()

            with mock.patch.object(steward.time, "time", return_value=row["created"] + 15 * 86400):
                store.prune_terminal_obligations(time_budget=5)
                self._delay(row, 0)
                self.world._pass()
                self.world._pass()
                self._delay(row, 0)
                self.assertEqual(self._sender_hook(row), "")
                current = peer._read_pending(row["ref"])
                with mock.patch.object(peer, "pending_lock", wraps=peer.pending_lock) as lock:
                    self.assertIsNone(steward._ensure_sender_delay_notice_if_due(current))
                lock.assert_not_called()

    def test_07_existing_delivered_words_are_unchanged(self):
        for lang, delivered, seen, work, failed in (
                ("ko", "전달됨", "보임", "열림", "전달 안 됨"),
                ("en", "delivered", "seen", "open", "not delivered")):
            for harness, state, receipt in (
                    ("claude", "queued", "shell-input-submitted"),
                    ("opencode", "queued", "shell-input-submitted"),
                    ("codex", "queued", "native-queue-started"),
                    ("codex", "queued", "native-steer-accepted"),
                    ("codex", "received", "exact-native-history")):
                with self.subTest(lang=lang, harness=harness, receipt=receipt), mock.patch.dict(
                        os.environ, {"FLEET_NOW_LANG": lang}):
                    row = {"to": {"harness": harness}, "state": state, "receipt": receipt}
                    record = {"id": "rq-sample", "state": "open", "recipient": row["to"],
                              "revisions": [{"n": 1, "state": "current", "transfer_ref": "ref"}]}
                    panel, = session_panel.request_rows(
                        [{"record": record, "side": "out", "rows": {"ref": row}}], time.time(), lambda *_: None)
                    received = state == "received"
                    self.assertEqual(peer_request.delivery_word(row), seen if received else delivered)
                    self.assertEqual(panel["status"], work if received else delivered)
                    self.assertIn(seen if received else delivered, [line[1] for line in panel["details"]])
                    self.assertEqual(pages.request_line_parts(dict(panel, state_text=work))[-1][0],
                                     " · " + work)
                    message = session_line._message_delivery(
                        "received" if received else "unknown", 0, 1, row)
                    self.assertEqual(message[0], delivered if received else failed)


if __name__ == "__main__":
    unittest.main()
