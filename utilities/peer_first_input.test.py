#!/usr/bin/env python3
"""First-input regressions over private peer records and a fake Codex app server."""
import os
import sys

if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):
    runner = os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py")
    os.execv(sys.executable, [sys.executable, runner, "--direct-run", sys.executable, *sys.orig_argv[1:]])

import contextlib
import errno
import importlib.util
import io
import json
from pathlib import Path
import re
import subprocess
import time
from types import SimpleNamespace
import unittest
from unittest import mock

SPEC = importlib.util.spec_from_file_location(
    "peer_steward_test_fixture", Path(__file__).with_name("peer_steward.test.py"))
fixture = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = fixture
SPEC.loader.exec_module(fixture)
steward = fixture.peer_steward
sys.modules.setdefault(steward.__name__, steward)
pm = steward.peer_message

import codex_queue_delivery as queue
import peer_address
import peer_request as pr
import session_shell
from fleet.collectors import codex, procscan

# The same scenes run against the review's main snapshot with its observed outcomes.
COMPARE_MAIN = False
PANE, OTHER_PANE = "w1:pX", "w1:pY"
SID, OTHER_SID = "01000013-0000-7000-8000-000000000030", "01000013-0000-7000-8000-000000000031"
SENDER = "review-fixture-sender"
OWNER = (44101, "123456")
REF = re.compile(r"(?<!\S)ref=([0-9a-f]{32})")
REQUEST = re.compile(r"^request=(rq-[0-9a-f]{6})\b")


class Fixture(fixture._TmpRootMixin, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.stack = self.enterContext(contextlib.ExitStack())
        self.sid = SID
        self.pane = PANE
        self.owner = OWNER
        self.caller = (SENDER, "claude")
        self.screen = fixture.CODEX_EMPTY
        self.records = []
        self.rpc_calls = []
        self.adds = []
        self.connections = []
        self.turns = {}
        self.materialized = set()
        self.history = False
        self.refusal = "thread/turns/list is unavailable before first user message"
        self.lose_reply = False
        self.server = "A"
        self.connect_error = False
        self.selected = True
        self.screen_effect = None
        self.endpoint = self.tmp_root / "fake-control.sock"
        self.endpoint.touch()
        self.patch(peer_address, "native_sessions", side_effect=self.native_sessions)
        self.patch(peer_address, "_registry_name", side_effect=lambda h, s: "worker" if (h, s) == ("codex", self.sid) else None)
        self.patch(steward, "_current_session_identity", side_effect=lambda: self.caller)
        self.patch(steward, "_from_name", return_value="sender")
        self.patch(steward, "_record", side_effect=lambda **row: self.records.append(row))
        self.patch(steward, "_prompt_codex_native_owner",
                   side_effect=lambda sid: self.owner if sid == self.sid else None)
        self.patch(steward, "_prompt_codex_owner_conflict", return_value=False)
        self.patch(steward, "_read_screen", side_effect=self.read_screen)
        self.patch(steward, "_retire_pane_info", side_effect=self.pane_info)
        self.patch(steward, "_proc_start_ticks", side_effect=lambda pid: self.owner[1] if pid == self.owner[0] else None)
        self.patch(session_shell, "exact_binding", return_value=(None, "attachment-unavailable"))
        self.patch(session_shell, "_codex_current_root",
                   side_effect=lambda pid, birth, sid: self.selected and (pid, birth, sid) == (*self.owner, self.sid))
        self.patch(codex, "process_for_thread", side_effect=self.process_for_thread)
        self.patch(queue, "_connect", side_effect=self.connect)
        self.patch(queue, "_observe_peer_message", side_effect=self.observe)
        self.stack.enter_context(mock.patch("codex_queue_dispatch.resolve_queue_socket", return_value=self.endpoint))
        self.stack.enter_context(mock.patch("peer_steward_native.native_lifetime", return_value="live"))

    def patch(self, module, attribute, **options):
        return self.stack.enter_context(mock.patch.object(module, attribute, **options))

    def native_sessions(self):
        return [{"harness": "codex", "sid": self.sid or "", "pid": self.owner[0], "binding": None,
                 "env": {**os.environ, "HERDR_PANE_ID": self.pane}}]

    def pane_info(self, pane, **_kwargs):
        if pane != self.pane:
            return None
        return {"pane_id": pane, "shell_pid": 501, "foreground_process_group_id": self.owner[0],
                "foreground_processes": [{"pid": self.owner[0], "argv": ["codex"]}]}

    def process_for_thread(self, sid, **_kwargs):
        try:
            client = self.connect(self.endpoint, 0.25)
            data = client.request("thread/read", {"threadId": sid, "includeTurns": False})
        except queue.QueueDeliveryError:
            return None
        return self.owner if data.get("thread", {}).get("id") == self.sid else None

    def read_screen(self, pane, **_kwargs):
        self.assertEqual(pane, self.pane)
        self.rpc_calls.append((self.server, None, "screen"))
        if self.screen_effect:
            self.screen_effect()
        return steward._screen_lines(self.screen)

    def connect(self, _path, _timeout, **_kwargs):
        if self.connect_error:
            raise queue.QueueDeliveryError("queue-endpoint-unavailable")
        server, conn_id = self.server, len(self.connections)
        self.connections.append(server)
        self.rpc_calls.append((server, conn_id, "initialize"))
        client = mock.Mock()
        info = self.endpoint.lstat()
        client.endpoint_stamp = (self.endpoint, info.st_dev, info.st_ino)
        client.request.side_effect = lambda method, params, **kw: self.rpc(server, conn_id, method, params)
        return client

    def rpc(self, server, conn, method, params):
        self.rpc_calls.append((server, conn, method))
        sid = params["threadId"]
        if method == "thread/read":
            self.assertIs(params["includeTurns"], False)
            if server == "B":
                raise queue.QueueDeliveryError("queue-rpc-refused:thread/read:-32600:read failed")
            return {"thread": {"id": sid, "threadSource": "user"}}
        if method == "thread/turns/list":
            if sid not in self.materialized:
                raise queue.QueueDeliveryError(
                    f"queue-rpc-refused:thread/turns/list:-32600:thread {sid} is not materialized yet; {self.refusal}")
            return {"data": [self.turns.get(sid, {"id": "human-turn", "status": "completed", "items": []})]}
        if method == "thread/queue/list":
            return {"data": []}
        self.assertEqual(method, "thread/queue/add")
        self.adds.append((server, sid, params["clientUserMessageId"]))
        self.materialized.add(sid)
        self.turns[sid] = {"id": "peer-turn", "status": "completed", "items": [
            {"type": "userMessage", "clientId": params["clientUserMessageId"], "content": params["input"]}]}
        if self.lose_reply:
            raise queue.QueueDeliveryError("queue-websocket-disconnected", ambiguous=True)
        return {"queuedSubmission": {"id": "first-item"}}

    def observe(self, _path, thread, client_id, **_kwargs):
        turn = self.turns.get(thread) if self.history else None
        if turn and turn["items"][0]["clientId"] == client_id:
            return queue._PeerObservation("matched", turn)
        return queue._PeerObservation("unknown")

    def command(self, *args):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            status = steward.main(list(args))
        return status, out.getvalue().strip()

    def request(self, body, *options, target=PANE):
        status, output = self.command("request", target, body, *options)
        match = REQUEST.match(output)
        self.assertIsNotNone(match, (status, output))
        self.last_request_line = output
        request_id = match[1]
        return request_id, pr.load(request_id)["revisions"][0]["transfer_ref"]

    def prompt(self, body, target=PANE):
        status, output = self.command("prompt", target, body)
        match = REF.search(output)
        self.assertEqual(status, 0, output)
        self.assertIsNotNone(match, output)
        return match[1]

    def mark_first(self, ref, *, received=False):
        # Use a retained row shaped like the previous version's first-input record,
        # including when the main snapshot cannot create one through its own sender.
        row = dict(pm._read_pending(ref), codex_first_input=True)
        if received:
            row.update(state="received", received_at=1, receipt="exact-native-history", text="")
        pm._save_pending(row)

    def retry_duty(self, ref):
        store = steward.peer_obligations.ObligationStore()
        duty = store.get("message-" + ref)
        self.assertIsNotNone(duty)
        steward._resume_message_obligation(duty, store)

    def assert_adds(self, *refs):
        self.assertEqual([message for _, _, message in self.adds], ["delivery-peer-" + ref for ref in refs])


class RetainedIntentTest(Fixture):
    def test_06_cancelled_request_can_be_sent_again_in_a_new_ref(self):
        self.refusal = "transient unrelated turns refusal"
        original, old_ref = self.request("same body after cancel")
        self.assertEqual(pm._read_pending(old_ref)["state"], "pending")
        self.assertEqual(self.command("request", original, "--cancel")[0], 0)
        self.materialized.add(SID)
        fresh, fresh_ref = self.request("same body after cancel")
        self.assertNotEqual(fresh, original)
        self.assert_adds(fresh_ref)

    def test_06_ordinary_pending_and_different_titles_or_revisions_are_distinct(self):
        self.refusal = "transient unrelated turns refusal"
        with self.subTest(case="ordinary pending"):
            ordinary, _ = self.request("ordinary pending body")
            another, _ = self.request("ordinary pending body")
            self.assertNotEqual(ordinary, another)
        for body, title, rev, later_title, later_rev in (
                ("new title body", "One", "one", "Two", "one"),
                ("new revision body", "One", "one", "One", "two"),
                ("new title and revision body", "One", "one", "Two", "two")):
            with self.subTest(title=later_title, rev=later_rev):
                original, ref = self.request(body, "--title", title, "--rev", rev)
                self.mark_first(ref)
                fresh, _ = self.request(body, "--title", later_title, "--rev", later_rev)
                self.assertNotEqual(fresh, original)
                record = pr.load(fresh)
                self.assertEqual((record["title"], record["revisions"][0]["label"]), (later_title, later_rev))
        with self.subTest(case="explicit follow-up"):
            original, ref = self.request("follow-up with the same body")
            self.mark_first(ref)
            self.assertEqual(self.command("request", original, "follow-up with the same body")[0], 0)
            followups = pr.load(original)["revisions"][0]["followups"]
            self.assertEqual(len(followups), 1)
            self.assertNotEqual(followups[0], ref)

    def test_06_superseded_or_closed_first_request_cannot_hide_a_new_request(self):
        self.refusal = "transient unrelated turns refusal"
        for state in ("superseded", "final", "rejected", "cancelled"):
            with self.subTest(state=state):
                body = "send after " + state
                original, ref = self.request(body)
                self.mark_first(ref, received=state != "superseded")
                record = pr.load(original)
                if state == "superseded":
                    self.assertEqual(self.command("request", original, "new revision", "--rev", "two")[0], 0)
                else:
                    pr._store(dict(record, state=state))
                fresh, fresh_ref = self.request(body)
                self.assertNotEqual((fresh, fresh_ref), (original, ref))

    def test_start_body_file_is_the_first_input_of_a_codex_thread(self):
        body = "first work\n\nwith a second paragraph"
        path = self.tmp_root / "first.md"
        path.write_text(body)

        def launched(args):
            args.pane = self.pane
            print(f"started=true agent=codex name=worker pane={args.pane} session_id={self.sid}")
            return 0

        self.patch(steward, "_start_request", side_effect=launched)
        self.patch(steward, "_FIRST_INPUT_RECEIPT_SECONDS", new=0)
        said = io.StringIO()
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(said):
            status = steward.main(["start", "worker", "--kind", "codex", "--beside", OTHER_PANE,
                                   "--body-file", str(path)])
        self.assertEqual(status, 0, said.getvalue())
        self.assertIn("first_input=waiting reason=", said.getvalue())
        ref = REF.search(said.getvalue())[1]
        self.assert_adds(ref)
        self.assertIn(body, self.turns[SID]["items"][0]["content"][0]["text"])

    def test_07_same_pane_new_recipient_has_a_new_ref(self):
        ref = self.prompt("same prompt at the same address")
        self.mark_first(ref, received=True)
        before = len(self.adds)
        self.sid = OTHER_SID
        self.materialized.add(OTHER_SID)
        ref2 = self.prompt("same prompt at the same address")
        self.assertNotEqual(ref2, ref)
        self.assertEqual(self.adds[before:], [("A", OTHER_SID, "delivery-peer-" + ref2)])

    def test_07_resent_first_input_says_whether_it_was_already_received(self):
        body = "same first prompt sent twice"
        ref = self.prompt(body)
        before = len(self.adds)
        status, waiting = self.command("prompt", PANE, body)
        self.assertEqual((status, REF.search(waiting)[1], len(self.adds)), (0, ref, before), waiting)
        self.assertIn("prompted=queued", waiting)
        self.assertIn("reason=awaiting-native-receiver", waiting)
        self.mark_first(ref, received=True)
        status, again = self.command("prompt", PANE, body)
        self.assertEqual((status, REF.search(again)[1], len(self.adds)), (0, ref, before), again)
        self.assertIn("prompted=true", again)
        self.assertIn("reason=already-received", again)
        self.assertEqual(self.records[-1]["receipt"], "native-process:already-received")

    def test_07_same_recipient_at_another_address_and_same_address_on_another_server(self):
        ref = self.prompt("same prompt after a window move")
        self.mark_first(ref, received=True)
        before = len(self.adds)
        self.pane = OTHER_PANE
        self.materialized.add(SID)
        ref2 = self.prompt("same prompt after a window move", OTHER_PANE)
        self.assertEqual(ref2 == ref, not COMPARE_MAIN)
        self.assertEqual(len(self.adds) - before, int(COMPARE_MAIN))
        self.sid = OTHER_SID
        self.pane = PANE
        self.materialized.add(OTHER_SID)
        with mock.patch.dict(os.environ, HERDR_SOCKET_PATH=str(self.tmp_root / "other-herdr.sock")):
            ref3 = self.prompt("same prompt after a window move")
        self.assertNotIn(ref3, (ref, ref2))
        self.assertEqual(self.adds[-1][1:], (OTHER_SID, "delivery-peer-" + ref3))

    def test_08_unreadable_origin_blocks_only_the_matching_first_input_retry(self):
        ref = self.prompt("first prompt with an unreadable receipt")
        self.mark_first(ref, received=True)
        original = pm._read_transfer_record

        def read(candidate, **kwargs):
            if candidate == ref:
                raise PermissionError(errno.EACCES, "unreadable transfer fixture")
            return original(candidate, **kwargs)

        with mock.patch.object(pm, "_read_transfer_record", side_effect=read):
            for target in ("claude:someone-else", "opencode:another-session", f"codex:{OTHER_SID}", PANE):
                with self.subTest(target=target):
                    self.assertNotEqual(self.prompt("unrelated body", target), ref)
            with self.subTest(sender="another sender"):
                self.caller = ("unrelated-fixture-sender", "claude")
                self.assertNotEqual(self.prompt("first prompt with an unreadable receipt"), ref)
            self.caller = (SENDER, "claude")
            before = len(self.adds)
            status, output = self.command("prompt", PANE, "first prompt with an unreadable receipt")
            if COMPARE_MAIN:
                self.assertEqual(status, 0, output)
                self.assertNotEqual(REF.search(output)[1], ref)
            else:
                self.assertEqual(status, 5, output)
                self.assertIn("peer-pending-unavailable", output)
            self.assertEqual(len(self.adds), before)

    def test_09_two_retries_use_the_verified_request_after_retention_prunes_the_row(self):
        body = "retry while the received row is pruned"
        request_id, ref = self.request(body)
        self.mark_first(ref, received=True)
        prepare = pm.prepare_peer_message
        second = []
        calls = []

        def after_selection(*args, **kwargs):
            result = prepare(*args, **kwargs)
            calls.append(result[1])
            if len(calls) == 1:
                second.append(self.request(body))
            else:
                self.assertEqual(steward._prune_received_peer_history()["removed"], 1)
            return result

        before = len(self.adds)
        with mock.patch.object(pm, "prepare_peer_message", side_effect=after_selection):
            first = self.request(body)
        if COMPARE_MAIN:
            self.assertNotIn(request_id, (first[0], second[0][0]))
            self.assertNotEqual(first, second[0])
        else:
            self.assertEqual(first, (request_id, ref))
            self.assertEqual(second, [(request_id, ref)])
            self.assertIn("delivery=delivered", self.last_request_line)
            self.assertEqual(len(self.adds), before)
        self.assertIsNone(pm._read_pending(ref))
        self.assertTrue(all(pr.load(path.stem)["state"] != "preparing"
                            for path in pr.requests_dir().glob("rq-*.json")))


class StartNameTest(Fixture):
    """The name `start` printed reaches that session by `prompt` and `request` alike (12-30).

    A session need not keep the name it was started under: Claude names its own sessions (the
    registry had another name 7 seconds after the start of the case this began with). The start's
    own record, shaped as that real one, is asked once no live session has the name."""
    NAME = "저장 체계 논의"
    HARNESSES = ("claude", "codex", "opencode")

    def setUp(self):
        super().setUp()
        self.seats, self.names, self.sent = {}, {}, 0
        self.patch(peer_address, "_registry_name", side_effect=lambda h, s: self.names.get(s, "its own title"))
        self.stack.enter_context(mock.patch("dispatch_contract.process_identity_disposition",
                                            side_effect=lambda pid, start: "live" if (pid, start) == self.owner else "dead"))

    def native_sessions(self):
        return [{"harness": harness, "sid": sid, "pid": self.owner[0] + i, "binding": None,
                 "env": {**os.environ, "HERDR_PANE_ID": pane}}
                for i, (sid, (harness, pane)) in enumerate(self.seats.items())]

    def scene(self, harness, live=(SID,), started=(), named=(), by=SENDER, name=None):
        self.seats = {sid: (harness, pane) for sid, pane in ((SID, PANE), (OTHER_SID, OTHER_PANE)) if sid in live}
        self.names = {sid: name or self.NAME for sid in named}
        for sender in (SENDER, "another-supervisor"):
            path = pm.steward_marker_path("claude", sender)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps({"schema_version": 2, "harness": "claude", "session_id": sender, "targets": {
                sid: {"harness": harness, "session_id": sid, "name": self.NAME, "kind": "start", "source": "start",
                      "ts": "2026-12-29T15:29:18Z", "start_ts": "2026-12-29T15:29:18Z",
                      "pane": PANE if sid == SID else OTHER_PANE, "server": "default"}
                for sid in started if sender == by}}))

    def reached(self, command, target=NAME):
        """The session a send of a new text is bound to, else the reason it is bound to none."""
        self.sent += 1
        _status, output = self.command(command, target, f"text {self.sent}")
        if command == "prompt":
            row = pm._read_pending(REF.search(output)[1])
            return row["to"]["session_id"] or row["receipt"]
        match = REQUEST.match(output)
        return pr.load(match[1])["recipient"]["session_id"] if match else re.search(r"reason=(\S+)", output)[1]

    def both(self, expected):
        for command in ("prompt", "request"):
            with self.subTest(command=command):
                self.assertEqual(self.reached(command), expected)

    def test_prompt_and_request_answer_a_name_alike(self):
        slug = steward._herdr_agent_name(self.NAME)
        cases = (
            ("one in the registry", dict(named=[SID]), SID),
            ("one in the registry under its slug", dict(named=[SID], name=slug), SID),
            ("two in the registry", dict(live=[SID, OTHER_SID], named=[SID, OTHER_SID]), "target-name-ambiguous"),
            ("two in the registry, one of them mine", dict(live=[SID, OTHER_SID], named=[SID, OTHER_SID], started=[SID]),
             "target-name-ambiguous"),
            ("the registry's goes before my start's", dict(live=[SID, OTHER_SID], named=[OTHER_SID], started=[SID]), OTHER_SID),
            ("the registry's slug too", dict(live=[SID, OTHER_SID], named=[OTHER_SID], started=[SID], name=slug), OTHER_SID),
            ("only my start's", dict(started=[SID]), SID),
            ("only another supervisor's start's", dict(started=[SID], by="another-supervisor"), "target-name-not-found"),
            ("my start's, ended", dict(live=[], started=[SID]), "target-name-not-found"),
            ("my start's, its window on another session now", dict(live=[OTHER_SID], started=[SID]), "target-name-not-found"),
            ("two of my starts, both live", dict(live=[SID, OTHER_SID], started=[SID, OTHER_SID]), "target-name-ambiguous"),
            ("two of my starts, one ended", dict(started=[SID, OTHER_SID]), SID))
        for harness in self.HARNESSES:
            for label, scene, expected in cases:
                self.scene(harness, **scene)
                self.sid = SID if SID in self.seats else None  # the fake app server's own thread
                with self.subTest(harness=harness, case=label):
                    self.both(expected)

    def start(self, harness, *sids):
        """The windows the sender started under NAME one after another, by the real writer of a start."""
        self.scene(harness, live=(SID, OTHER_SID))
        for sid in sids:
            args = SimpleNamespace(kind=harness, name=self.NAME, pane=self.seats[sid][1])
            steward._mark_started(args, sid, "bypass")

    def looked_at(self, by, harness, sid):
        """The sender's `watch` or `wait` answered about this window: the real command, its look at the window given."""
        seen = {"harness": harness, "session_id": sid, "pane_id": self.seats[sid][1], "name": "its own title",
                "agent_status": "idle", "server": "default"}
        if by == "wait":
            with mock.patch.object(steward.terminal_surface, "wait_native", return_value={"result": {"agent": seen}}):
                status, output = self.command("wait", f"{harness}:{sid}")
            self.assertEqual(status, 0, output)
        else:
            steward._mark_observed(harness, sid, seen["name"], pane=seen["pane_id"], server="default")
        entry = pm._steward_marker("claude", SENDER)["targets"][sid]
        self.assertEqual((entry["source"], entry["name"]), ("watch", "its own title"))
        return entry

    def test_a_watch_or_a_wait_leaves_the_start_name_on_its_window(self):
        for harness in self.HARNESSES:
            for by in ("watch", "wait"):
                self.sid = SID
                with self.subTest(harness=harness, by=by, windows="one"):
                    self.start(harness, SID)
                    self.both(SID)
                    self.looked_at(by, harness, SID)
                    self.both(SID)
                    self.looked_at(by, harness, SID)  # and again: the entry it renews is a watch's own
                    self.both(SID)
                with self.subTest(harness=harness, by=by, windows="two, the newer one looked at"):
                    self.start(harness, SID, OTHER_SID)
                    self.both("target-name-ambiguous")
                    self.looked_at(by, harness, OTHER_SID)
                    self.both("target-name-ambiguous")  # never the older window alone
                with self.subTest(harness=harness, by=by, windows="the registry's goes first"):
                    self.names = {OTHER_SID: self.NAME}
                    self.start(harness, SID)
                    self.names = {OTHER_SID: self.NAME}
                    self.looked_at(by, harness, SID)
                    self.both(OTHER_SID)

    def watched_after(self, harness, entries, *, older=False):
        """The sender's records of PANE, in this order, then a person's /clear there and a watch on the session it
        left: the real writer, by Fleet's real rule of what is one window's row. ``older``: another window started
        under NAME is still open. The entries: ``(session id | None, name, the minute of its start)``."""
        import session_tidy as tidy
        after = "01000013-0000-7000-8000-0000000000a3"
        self.scene(harness, started=[SID] if older else [])
        self.seats = {SID: (harness, OTHER_PANE), after: (harness, PANE)}
        path, minute = pm.steward_marker_path("claude", SENDER), "2026-12-29T15:%02d:00Z"
        marker = json.loads(path.read_text())
        for sid, name, at in entries:
            marker["targets"][sid or name] = {
                "harness": harness, "session_id": sid, "name": name, "kind": "start", "source": "start",
                "ts": minute % at, "start_ts": minute % at, "pane": PANE, "server": "default"}
        path.write_text(json.dumps(marker))
        opened = [(sid, "startup") for sid, _name, _at in sorted(entries, key=lambda one: one[2]) if sid]
        now, project = time.time(), self.tmp_root / "project"
        subprocess.run(["git", "init", "-q", str(project)], check=True)  # one window's row is told within one repository
        for back, (sid, source) in enumerate([*opened, (after, "clear")]):
            tidy._append_ledger_entry(tidy._pane_seat_of(PANE, endpoint=""), {
                "ts": now - 60 + 10 * back, "harness": harness, "sid": sid, "event": "start", "source": source,
                "cwd": str(project)})
        steward._mark_observed(harness, after, "its own title", pane=PANE, server="default")
        targets = pm._steward_marker("claude", SENDER)["targets"]
        self.assertEqual(set(targets), {after, SID} if older else {after})  # one entry for the window, as before
        return after, targets[after]

    def test_a_window_started_twice_keeps_the_later_start_name(self):
        twice = [("01000013-0000-7000-8000-0000000000a1", "옛 작업", 10), ("01000013-0000-7000-8000-0000000000a2", self.NAME, 20)]
        for harness in self.HARNESSES:
            self.sid = None
            for order in (twice, twice[::-1]):  # by the time of the start, whatever the order of the record
                for older in (False, True):
                    with self.subTest(harness=harness, first=order[0][1], older=older):
                        after, entry = self.watched_after(harness, order, older=older)
                        self.assertEqual(entry["start_name"], self.NAME)
                        self.both("target-name-ambiguous" if older else after)
                        for command in ("prompt", "request"):
                            self.assertEqual(self.reached(command, "옛 작업"), "target-name-not-found")

    def test_a_start_that_tells_no_session_and_no_process_gives_its_name_to_no_other(self):
        for harness in self.HARNESSES:
            with self.subTest(harness=harness):
                self.sid = None
                _after, entry = self.watched_after(harness, [(None, self.NAME, 10)])
                self.assertNotIn("start_name", entry)
                self.both("target-name-not-found")

    def test_an_entry_without_the_start_name_reads_as_before(self):
        for harness in self.HARNESSES:
            with self.subTest(harness=harness):
                self.start(harness, SID)
                self.looked_at("watch", harness, SID)
                path = pm.steward_marker_path("claude", SENDER)
                marker = json.loads(path.read_text())
                self.assertEqual(marker["targets"][SID].pop("start_name"), self.NAME)
                path.write_text(json.dumps(marker))
                self.both("target-name-not-found")
                self.looked_at("watch", harness, SID)  # a later look makes no name up
                self.assertNotIn("start_name", pm._steward_marker("claude", SENDER)["targets"][SID])

    def test_a_start_that_cannot_be_told_is_not_left_out(self):
        presence = peer_address.presence
        self.patch(peer_address, "presence", side_effect=lambda harness, sid, **options: (
            "unknown" if sid == OTHER_SID else presence(harness, sid, **options)))
        for harness in self.HARNESSES:
            for started in ([SID, OTHER_SID], [OTHER_SID]):
                with self.subTest(harness=harness, started=len(started)):
                    self.scene(harness, live=[SID, OTHER_SID], started=started)
                    self.both("target-observation-unavailable")
        # One that named no session: its process lives, its window does not show it (another server's, or read in part).
        path = pm.steward_marker_path("claude", SENDER)
        self.scene("codex", started=[SID])
        marker = json.loads(path.read_text())
        marker["targets"][self.NAME] = {"source": "start", "harness": "codex", "name": self.NAME, "session_id": None,
                                        "pane": OTHER_PANE, "server": "another", "start_process": [*OWNER]}
        path.write_text(json.dumps(marker))
        self.both("target-observation-unavailable")
        self.owner = (OWNER[0], "987654")  # that process ended
        self.both(SID)

    def test_a_discussion_finds_the_start_name_too(self):
        self.scene("claude", started=[SID])
        request_id, _ref = self.request("what do you think", "--discussion", target=self.NAME)
        self.assertEqual(pr.load(request_id)["recipient"]["session_id"], SID)

    def test_a_letter_held_before_is_not_sent_later_by_the_start_name(self):
        for harness in self.HARNESSES:
            with self.subTest(harness=harness):
                self.scene(harness)
                body = "the same words for " + harness
                _status, output = self.command("prompt", self.NAME, body)
                self.assertIn("prompted=unverified reason=target-name-not-found", output)
                held = REF.search(output)[1]
                sent = REF.search(self.command("prompt", PANE, body)[1])[1]
                self.assertNotEqual(sent, held)
                adds = len(self.adds)
                self.scene(harness, started=[SID])
                self.assertEqual(self.reached("prompt"), SID)  # the name is found from here on
                adds += harness == "codex"
                self.retry_duty(held)
                row = pm._read_pending(held)
                self.assertEqual((row["state"], row["receipt"], row.get("bound_to")),
                                 ("unverified", "target-name-not-found", None))
                self.assertIsNone(pm.pending_delivery_recipient(row))
                self.assertEqual(len(self.adds), adds)

    def test_a_start_that_named_no_session_is_its_window_while_the_same_process_holds_it(self):
        target = {}

        def capture(_harness, _sid, entry, *_args, **_kwargs):
            target.update(entry, source="start")
            return {"status": "granted", "written": True}

        self.scene("codex", live=[])
        self.seats = {"": ("codex", PANE)}
        with mock.patch.object(pm, "grant_steward", side_effect=capture):
            steward._mark_started(SimpleNamespace(kind="codex", name=self.NAME, pane=PANE), None, "bypass")
        self.assertEqual(target["start_process"], [*OWNER])
        self.patch(pm, "_steward_marker", return_value={"targets": {self.NAME: target}})
        self.both("target-session-unresolved")  # Codex has not named its session yet
        self.seats = {SID: ("codex", PANE)}
        self.both(SID)
        self.owner = (OWNER[0], "987654")  # another process has the window
        self.both("target-name-not-found")

    def test_a_start_that_named_no_session_is_read_on_its_own_server_and_socket(self):
        self.seats = {SID: ("codex", PANE)}
        tmux = str(self.tmp_root / "tmux.sock")
        marker = self.patch(pm, "_steward_marker")
        for env, window, expected in (
                (dict(HERDR_SOCKET_PATH=str(self.tmp_root / "A.sock")),
                 dict(pane=PANE, server="default", namespace=str(self.tmp_root / "A.sock")), SID),
                (dict(HERDR_SOCKET_PATH=str(self.tmp_root / "A.sock")),
                 dict(pane=PANE, server="default", namespace=str(self.tmp_root / "B.sock")),
                 "target-observation-unavailable"),  # its process lives, on a window that cannot be seen from here
                (dict(HERDR_SESSION="sandbox"), dict(pane=PANE, server="sandbox"), SID),
                (dict(TMUX=tmux + ",1,0", TMUX_PANE="%12"), dict(pane="%12@" + tmux, server="tmux:" + tmux), SID)):
            marker.return_value = {"targets": {self.NAME: {
                "source": "start", "harness": "codex", "name": self.NAME, "session_id": None,
                "start_process": [*OWNER], **window}}}
            with self.subTest(**window), mock.patch.dict(os.environ, env):
                self.both(expected)


class FirstInputRunnerTest(Fixture):
    def test_01_runner_submits_original_request_when_form_closes(self):
        self.screen = fixture.CODEX_FORM
        request_id, ref = self.request("send after approval")
        self.retry_duty(ref)
        self.assert_adds()
        self.screen = fixture.CODEX_EMPTY
        self.retry_duty(ref)
        self.retry_duty(ref)
        self.assert_adds(*(() if COMPARE_MAIN else (ref,)))
        self.assertEqual(pr.load(request_id)["revisions"][0]["transfer_ref"], ref)

    def test_01_runner_binds_and_submits_the_ref_when_the_sid_appears(self):
        self.sid = None
        status, output = self.command("prompt", PANE, "send when the native session has an ID")
        self.assertEqual(status, 5, output)
        ref = REF.search(output)[1]
        self.assertIsNone(pm.pending_delivery_recipient(pm._read_pending(ref)))
        self.sid = SID
        self.retry_duty(ref)
        self.retry_duty(ref)
        self.assertEqual(pm.pending_delivery_recipient(pm._read_pending(ref))["session_id"], SID)
        self.assert_adds(*(() if COMPARE_MAIN else (ref,)))

    def test_01_name_address_first_input_runner_adds_once(self):
        self.screen = fixture.CODEX_FORM
        ref = self.prompt("name-address first input", target="worker")
        self.assert_adds()
        self.assertEqual(pm._read_pending(ref)["state"], "pending")
        duty = steward.peer_obligations.ObligationStore().get("message-" + ref)
        self.assertEqual(duty["intent"]["identity"]["pane"], PANE)
        self.screen = fixture.CODEX_EMPTY
        self.retry_duty(ref)
        self.retry_duty(ref)
        self.assert_adds(ref)

    def test_01_legacy_name_address_first_input_runner_adds_once(self):
        sender = {"harness": "claude", "session_id": SENDER, "name": "sender"}
        recipient = {"harness": "codex", "session_id": SID, "name": "worker"}
        _text, ref = pm.prepare_peer_message(
            "legacy name-address first input", sender, recipient,
            defer=True, original_target="worker")
        row = pm._read_pending(ref)
        self.assertEqual(pm.pending_delivery_recipient(row)["session_id"], SID)
        store = steward.peer_obligations.ObligationStore()
        store.create("message-" + ref, "message",
                     {"server": "default", "pane": "", "harness": "codex", "session_id": SID},
                     {"ref": ref, "body_digest": row["body_sha256"], "target": "worker",
                      "from": sender, "to": row["to"], "refs": row["refs"]})
        self.screen = fixture.CODEX_FORM
        self.retry_duty(ref)
        self.assert_adds()
        self.assertEqual(pm._read_pending(ref)["state"], "pending")
        self.screen = fixture.CODEX_EMPTY
        self.retry_duty(ref)
        self.retry_duty(ref)
        self.assert_adds(ref)
        settled = steward.peer_obligations.ObligationStore().get("message-" + ref)
        self.assertEqual(settled["intent"]["identity"]["pane"], "")

    def test_01_route_assignment_keeps_pane_evidence_for_the_original_duty(self):
        import dispatch_seat_handover as handover
        self.caller = (SENDER, "codex")
        self.screen = fixture.CODEX_FORM
        with mock.patch.object(handover, "check_route_assignment", return_value=([], 0)), \
             mock.patch.object(handover, "record_route_assignment", return_value={"assigned": True}) as assign:
            request_id, ref = self.request("resume the transferred route", "--route", "rt-fixture")
            self.assert_adds()
            self.screen = fixture.CODEX_EMPTY
            self.retry_duty(ref)
            self.retry_duty(ref)
        assign.assert_called_once()
        self.assertEqual(assign.call_args.kwargs["request"], request_id)
        self.assert_adds(*(() if COMPARE_MAIN else (ref,)))

    def test_01_sender_and_runner_contending_for_the_claim_add_once(self):
        body = "sender retries while the runner checks the pane"
        self.screen = fixture.CODEX_FORM
        request_id, ref = self.request(body)
        self.screen = fixture.CODEX_EMPTY
        other = []

        def competing_sender():
            self.screen_effect = None
            other.append(self.request(body))

        self.screen_effect = competing_sender
        self.retry_duty(ref)
        self.retry_duty(ref)
        self.assert_adds(*(() if COMPARE_MAIN else (ref,)))
        self.assertEqual(other, [] if COMPARE_MAIN else [(request_id, ref)])

    def test_06_cancellation_at_the_first_add_boundary_withdraws_the_claim(self):
        body = "cancel the reserved first submission"
        self.screen = fixture.CODEX_FORM
        request_id, ref = self.request(body)
        self.mark_first(ref)
        self.screen = fixture.CODEX_EMPTY

        def cancel():
            self.screen_effect = None
            self.assertEqual(self.command("request", request_id, "--cancel")[0], 0)

        self.screen_effect = cancel
        self.retry_duty(ref)
        self.assert_adds()
        self.assertEqual(pr.load(request_id)["state"], "open" if COMPARE_MAIN else "cancelled")
        self.assertEqual(pm._read_pending(ref)["state"], "pending")


# A shell-wrapped window: its foreground group is the PTY owner (the broker) with the host and its
# backend; the Codex TUI runs on the inner PTY, never in that group.
BROKER, HOST, BACKEND = 44201, 44202, 44203
BIRTHS = {BROKER: "200001", HOST: "200002"}
REAL_NATIVE_OWNER = steward._prompt_codex_native_owner
REAL_OWNER_CONFLICT = steward._prompt_codex_owner_conflict
REAL_READ_SCREEN = steward._read_screen
REAL_CURRENT_ROOT = session_shell._codex_current_root


class WrappedNewWindowTest(Fixture):
    """A new Codex window inside the session shell, before its first message (12-13).

    Codex selects no thread before its first message, so the host has only the window's
    unselected seat (``-``) to publish: no attachment is chosen by the thread's SID, and the
    pane's foreground is the broker. The first input joins that seat, proves its native is the
    thread's owner and reads the seat's own screen. The bare-window scenes keep their check."""

    def setUp(self):
        super().setUp()
        self.seat_native = OWNER
        self.seat_published = True
        self.native_sid = None  # a new TUI may not prove its thread through its own record yet
        self.screen_seats = []
        self.patch(session_shell, "bindings", side_effect=self.bindings)
        self.patch(session_shell, "process", side_effect=self.process)
        self.patch(steward, "_read_screen", side_effect=self.seat_screen)
        # The real ownership reads over the seat, not the fixture's stand-ins.
        self.patch(steward, "_prompt_codex_native_owner", side_effect=REAL_NATIVE_OWNER)
        self.patch(steward, "_prompt_codex_owner_conflict", side_effect=REAL_OWNER_CONFLICT)
        self.patch(codex, "session_id_of_process",
                   side_effect=lambda pid, **_k: self.native_sid if pid == self.owner[0] else None)
        self.patch(procscan, "read_proc_start",
                   side_effect=lambda pid: self.owner[1] if pid == self.owner[0] else None)

    def seat(self):
        return {"schema": session_shell.SCHEMA, "harness": "codex", "sid": "-", "incarnation": "a" * 32,
                "socket": str(self.tmp_root / "seat.sock"), "host_pid": HOST, "host_start": BIRTHS[HOST],
                "native_pid": self.seat_native[0], "native_start": self.seat_native[1],
                "broker_pid": BROKER, "broker_start": BIRTHS[BROKER]}

    def bindings(self, harness=None, sid=None, **_kwargs):
        seat = self.seat()
        return [seat] if self.seat_published and harness in (None, "codex") and sid in (None, "-") else []

    def process(self, pid):
        start = BIRTHS.get(pid) or (self.seat_native[1] if pid == self.seat_native[0] else None)
        return {"pid": pid, "start": start, "parent": BROKER if pid != BROKER else 1} if start else None

    def pane_info(self, pane, **_kwargs):
        if pane != self.pane:
            return None
        return {"pane_id": pane, "shell_pid": 501, "foreground_process_group_id": BROKER,
                "foreground_processes": [
                    {"pid": BROKER, "argv": ["python3", "session-shell/entry.py", "codex"]},
                    {"pid": HOST, "argv": ["node", "session-shell/host.cjs", "codex"]},
                    {"pid": BACKEND, "argv": ["python3", "session_shell.py", "backend"]}]}

    def seat_screen(self, pane, *, seat=None, **_kwargs):
        self.screen_seats.append(seat)
        return self.read_screen(pane)

    def test_first_input_joins_the_unselected_seat_and_adds_once(self):
        refs = []
        for n, proves in enumerate((False, True)):
            with self.subTest(native_proof=proves):
                self.sid = f"01000013-0000-7000-8000-00000000006{n}"
                self.native_sid = self.sid if proves else None
                self.screen_seats.clear()
                status, output = self.command("request", PANE, f"first work for a new wrapped window, case {n}")
                if COMPARE_MAIN:
                    # Main: the '-' seat reads as another session's (target-identity-changed), and
                    # without it the broker in the foreground refuses every first add.
                    self.assert_adds()
                    continue
                self.assertEqual(status, 0, output)
                ref = pr.load(REQUEST.match(output)[1])["revisions"][0]["transfer_ref"]
                refs.append(ref)
                self.assertEqual(pm._read_pending(ref)["state"], "queued")  # the native queue took it
                self.assertEqual(self.screen_seats, [self.seat()])  # the seat's own cells, not the framed pane
                self.retry_duty(ref)
                self.assert_adds(*refs)

    def test_a_seat_whose_native_is_not_the_threads_owner_gets_no_add(self):
        self.seat_native = (44102, "222222")
        _request_id, ref = self.request("never to another native behind the same window")
        self.retry_duty(ref)
        self.assert_adds()
        self.assertEqual(pm._read_pending(ref)["state"], "pending")
        self.assertEqual(self.screen_seats, [])

    def test_a_wrapped_window_with_no_seat_keeps_the_foreground_check(self):
        # An older host publishes no seat before the first message: the broker in the
        # foreground proves nothing, and no ancestry guess replaces the join.
        self.seat_published = False
        _request_id, ref = self.request("no seat to join yet")
        self.retry_duty(ref)
        self.assert_adds()
        self.assertEqual(pm._read_pending(ref)["state"], "pending")

    def test_the_first_input_asks_the_seats_footer_through_the_real_current_root(self):
        # Joins this path to session_shell_selection: check_first asks the real current-root
        # reader about the '-' seat; only the host's footer answer for that seat is given.
        self.patch(session_shell, "_codex_current_root", side_effect=REAL_CURRENT_ROOT)
        cases = (("footer names the thread", "thread", False, True),
                 ("unjudged frame, native proves", None, True, True),
                 ("unjudged frame, nothing proves", None, False, False),
                 ("footer names another thread", OTHER_SID, False, False))
        refs = []
        for n, (label, footer, proves, adds) in enumerate(cases):
            with self.subTest(case=label):
                self.sid = f"01000013-0000-7000-8000-00000000007{n}"
                self.native_sid = self.sid if proves else None
                selected = {"selected_sid": self.sid if footer == "thread" else footer}
                with mock.patch.object(session_shell, "_codex_selected_root", return_value=selected) as asked:
                    _request_id, ref = self.request(f"first work through the seat footer, case {n}")
                self.assertTrue(asked.call_args_list)
                self.assertEqual({call.args[0]["sid"] for call in asked.call_args_list}, {"-"})
                if adds:
                    refs.append(ref)
                self.assert_adds(*(() if COMPARE_MAIN else refs))
                self.assertEqual(pm._read_pending(ref)["state"], "queued" if adds and not COMPARE_MAIN else "pending")

    def test_the_seat_screen_is_the_native_composer_not_the_framed_pane(self):
        # The host's `screen` answer for the seat: the native cells, faint placeholder included.
        native = [[["recap line", False]], [], [["› ", False], ["Ask Codex to do anything", True]], [],
                  [["  proj · master · Context 85% used", False]]]
        calls = []

        def control(binding, operation, **_fields):
            calls.append((binding["sid"], operation))
            return {"ok": True, "screen": native, "focused": False, "state": "unknown", "empty": False}

        with mock.patch.object(session_shell, "control", side_effect=control):
            lines = REAL_READ_SCREEN(PANE, seat=self.seat())
        self.assertEqual(calls, [("-", "screen")])
        self.assertIsNone(steward._screen_ready("codex", lines))
        # The same composer read off the framed pane, beside the shell's panel, is no empty box.
        framed = steward._screen_lines(
            "│ recap line                    │ ROUTES\n"
            "│ \x1b[1m›\x1b[0m \x1b[2mAsk Codex to do anything\x1b[0m │ rt-1 running\n"
            "│                               │ 2 messages\n")
        self.assertIsNotNone(steward._screen_ready("codex", framed))


class ProvenPaneTest(Fixture):
    def test_proven_pane_tmux_socket_is_qualified(self):
        socket_path = str(self.tmp_root / "tmux.sock")
        rows = [{"harness": "codex", "sid": SID, "pid": self.owner[0], "binding": None,
                 "env": {"TMUX": f"{socket_path},1,0", "TMUX_PANE": "%12"}}]
        with mock.patch.object(peer_address, "native_sessions", return_value=rows):
            self.assertEqual(steward._proven_pane("codex", SID), f"%12@{socket_path}")

    def test_proven_pane_rejects_foreign_server_and_ambiguous_candidates(self):
        foreign = [{"harness": "codex", "sid": SID, "pid": self.owner[0], "binding": None,
                    "env": {"HERDR_PANE_ID": PANE, "HERDR_SESSION": "other-server"}}]
        with mock.patch.object(peer_address, "native_sessions", return_value=foreign):
            self.assertIsNone(steward._proven_pane("codex", SID))
        ambiguous = [{"harness": "codex", "sid": SID, "pid": self.owner[0], "binding": None,
                      "env": {"HERDR_PANE_ID": PANE}},
                     {"harness": "codex", "sid": SID, "pid": 44102, "binding": None,
                      "env": {"HERDR_PANE_ID": OTHER_PANE}}]
        with mock.patch.object(peer_address, "native_sessions", return_value=ambiguous):
            self.assertIsNone(steward._proven_pane("codex", SID))


class ComposerAndConnectionTest(Fixture):
    def test_03_blank_lines_in_a_draft_and_clipped_composer_are_held(self):
        for n, screen in enumerate(("›\n\n  third draft line\n\n  repo footer", "›\n", fixture.CODEX_FORM)):
            with self.subTest(screen=n):
                self.sid = f"01000013-0000-7000-8000-00000000004{n}"
                self.screen = screen
                ref = self.prompt(f"wait while the composer is unready, case {n}")
                self.assertEqual(pm._read_pending(ref)["state"], "pending")
                self.assert_adds()

    def test_touched_layout_guess_empty_is_unknown_not_empty(self):
        # Designer A (2026-12-14): a draft row that mimics Claude's closing
        # rule reads empty by layout -- but when the host saw keys typed after
        # the last submit, that guess is unknown, never empty. Untouched, the
        # ordinary judgment stands. Codex shows a placeholder in every empty
        # box, so its arrow alone is never one, touched or not (12-22).
        lines = steward._screen_lines
        rule_draft = lines("❯\n────────────────\nstill in draft")
        self.assertEqual(steward._draft_state("claude", rule_draft), "empty")
        self.assertEqual(steward._draft_state("claude", rule_draft, touched=True), "unknown")
        self.assertEqual(steward._screen_ready("claude", rule_draft, touched=True), "draft-unknown")
        self.assertEqual(steward._draft_state("codex", lines("›\n")), "unknown")
        self.assertEqual(steward._draft_state("codex", lines("›\n"), touched=True), "unknown")
        self.assertEqual(steward._screen_ready("codex", lines("›\n"), touched=True), "draft-unknown")

    def test_03_empty_composer_admits_first_add_and_ordinary_layout_judgment_is_unchanged(self):
        lines = steward._screen_lines
        self.assertEqual(steward._draft_state("codex", lines(fixture.CODEX_EMPTY)), "empty")
        self.assertEqual(steward._screen_ready("codex", lines(fixture.CODEX_DRAFT)), "draft")
        self.assertEqual(steward._screen_ready("codex", lines(fixture.CODEX_FORM)), "form-open")
        ref = self.prompt("normal empty composer")
        self.assert_adds(*(() if COMPARE_MAIN else (ref,)))

    def test_04_connection_failure_before_add_keeps_the_ref_retryable(self):
        def disconnect():
            self.endpoint.unlink()
            self.connect_error = True
            self.screen_effect = None

        self.screen_effect = disconnect
        ref = self.prompt("retry after a connection failure")
        row = pm._read_pending(ref)
        self.assertEqual((row["state"], row["receipt"]), ("pending", "native-pending"))
        self.assertIsNone(row["rpc_claim"])
        self.assert_adds()
        self.endpoint.touch()
        self.connect_error = False
        self.retry_duty(ref)
        self.retry_duty(ref)
        self.assert_adds(*(() if COMPARE_MAIN else (ref,)))

    def test_04_reply_lost_after_add_is_held_for_exact_receipt(self):
        self.lose_reply = True
        body = "the server receives an add but its reply is lost"
        request_id, ref = self.request(body)
        self.retry_duty(ref)
        self.retry_duty(ref)
        self.assert_adds(*(() if COMPARE_MAIN else (ref,)))
        row = pm._read_pending(ref)
        self.assertEqual((row["state"], row["receipt"]),
                         ("pending", "native-pending") if COMPARE_MAIN else ("unverified", "native-queue-inflight"))
        if not COMPARE_MAIN:
            self.assertEqual(self.request(body), (request_id, ref))
            self.history = True
            self.assertEqual(pm.deliver_pending_codex(ref)["status"], "received")
            self.assertEqual(pm._read_pending(ref)["actual_message_id"], "delivery-peer-" + ref)
            self.assert_adds(ref)


class SubmissionBindingTest(Fixture):
    def test_02_replaced_app_server_gets_no_add_after_the_final_screen_read(self):
        def replace_server():
            self.endpoint.rename(self.endpoint.with_suffix(".old"))
            self.endpoint.touch()
            self.server = "B"

        self.screen_effect = replace_server
        self.prompt("the server changes after the screen was read")
        self.assert_adds()

    def test_02_two_roots_in_one_pid_require_the_current_selection(self):
        binding = {"sid": SID, "native_pid": OWNER[0], "native_start": OWNER[1]}
        with mock.patch.object(session_shell, "exact_binding", return_value=(binding, "")), \
             mock.patch.object(session_shell, "pane_seat", return_value=binding), \
             mock.patch.object(session_shell, "control", return_value={"ok": False}):
            self.selected = False  # Both daemon roots name this PID, but the shell has no current-root proof.
            self.prompt("never send to an unselected root")
        self.assert_adds()

    def test_02_pane_replacement_during_the_screen_read_gets_no_add(self):
        def replace_pane():
            self.owner = (44102, "222222")

        self.screen_effect = replace_pane
        self.prompt("the pane changes during the screen read")
        self.assert_adds()

    def test_02_turns_read_thread_read_and_add_share_the_connection(self):
        ref = self.prompt("verify the connection used for the first add")
        self.assert_adds(*(() if COMPARE_MAIN else (ref,)))
        if not COMPARE_MAIN:
            server, connection, _ = next(c for c in self.rpc_calls if c[2] == "thread/queue/add")
            self.assertIn((server, connection, "thread/turns/list"), self.rpc_calls)
            self.assertIn((server, connection, "thread/read"), self.rpc_calls)
            screen = next(i for i, c in enumerate(self.rpc_calls) if c[2] == "screen")
            self.assertNotIn("initialize", [c[2] for c in self.rpc_calls[screen + 1:]])


class RequestAddressTest(Fixture):
    def test_05_name_retry_after_lost_reply_and_runner_contention_uses_the_original_ref(self):
        self.lose_reply = True
        body = "one request even after the window gets a name"
        request_id, ref = self.request(body)
        self.retry_duty(ref)
        self.retry_duty(ref)
        same_pane = self.request(body)
        if COMPARE_MAIN:
            self.assert_adds()
            self.materialized.add(SID)  # A human opens the conversation on main.
        else:
            self.assertEqual(same_pane, (request_id, ref))
        prepare = pm.prepare_peer_message

        def with_runner(*args, **kwargs):
            result = prepare(*args, **kwargs)
            if not COMPARE_MAIN:
                self.retry_duty(ref)
            return result

        with mock.patch.object(pm, "prepare_peer_message", side_effect=with_runner):
            name_retry, name_ref = self.request(body, target="worker")
        if COMPARE_MAIN:
            self.assertNotEqual(name_retry, request_id)
            self.assert_adds(name_ref)
        else:
            self.assertEqual((name_retry, name_ref), (request_id, ref))
            self.assert_adds(ref)
            self.history = True
            self.assertEqual(pm.deliver_pending_codex(ref)["status"], "received")
            self.assertEqual(pm._read_pending(ref)["actual_message_id"], "delivery-peer-" + ref)
            self.assertEqual(self.request(body, target="worker"), (request_id, ref))

    def test_05_legacy_pending_alias_is_matched_from_the_original_request_address(self):
        body = "legacy pending request stored its alias"
        self.refusal = "transient unrelated turns refusal"
        original, ref = self.request(body)
        pending = pm._read_pending(ref)
        pm._save_pending(dict(pending, original_target="[ab]"))
        self.refusal = "thread/turns/list is unavailable before first user message"
        new_request, new_ref = self.request(body)
        self.retry_duty(ref)
        if COMPARE_MAIN:
            self.assertNotEqual((new_request, new_ref), (original, ref))
            self.assert_adds()
        else:
            self.assertEqual((new_request, new_ref), (original, ref))
            self.assert_adds(ref)

    def test_05_first_wait_survives_human_turn_before_a_lost_normal_add_reply(self):
        self.screen = fixture.CODEX_DRAFT
        body = "wait for the human's draft to become a turn"
        original, ref = self.request(body)
        self.assert_adds()
        self.materialized.add(SID)
        self.lose_reply = True
        self.retry_duty(ref)
        new_request, new_ref = self.request(body)
        if COMPARE_MAIN:
            self.assertNotEqual(new_request, original)
            self.assert_adds(ref, new_ref)
        else:
            self.assertEqual((new_request, new_ref), (original, ref))
            self.assert_adds(ref)


if __name__ == "__main__":
    unittest.main(verbosity=2)
