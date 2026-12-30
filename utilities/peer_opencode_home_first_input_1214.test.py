#!/usr/bin/env python3
"""A window OpenCode opened on its home route takes a supervisor's first request or prompt (12-14).

`peer-steward start --kind opencode` opens OpenCode on its home route: no session until a first
input makes one, and its seat is published as '-'. Before, that window's address was refused
(`request` -> `target-session-unresolved`) or kept as an unknown row a later pass bound to
whichever session the window held then (`prompt` -> `unverified`), and its start name was never
found (`target-name-not-found`). Now the window resolves to itself and its native's birth; the
row sealed for it is submitted once by that native's host, and the native's own receipt binds it
(and the window's other rows, and a request's record) to the session it made.

Real live children and birth-bound attachments (the wrapped-pane fixture); only the window value
and the host socket answers are synthetic. The native's receipt runs as OpenCode 2.0 runs it: in its
shared service, a process that is not the native's descendant (here, this test process), and its
proof is the native's own TUI selection record, written as OpenCode's TUI plugin writes it. No user
terminal, model or queue is touched.
"""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
import contextlib
import importlib.util
import io
import json
import re
from pathlib import Path
import time
from types import SimpleNamespace
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "utilities"), str(ROOT / "tools")]
import peer_address
import process_row
import session_shell
from dispatch_contract import process_namespace_identity
from fleet import process_identity

READ_IDENTITY = process_identity.process_identity  # the real reader: the fixture replaces it per test

spec = importlib.util.spec_from_file_location("opencode_home_fixture", ROOT / "utilities/peer_shell_resolution.test.py")
fixture = importlib.util.module_from_spec(spec)
spec.loader.exec_module(fixture)
peer = fixture.peer
sys.modules.setdefault(peer.__name__, peer)  # `cmd_request` hands itself on by module name
pm = peer.peer_message
_FIXTURE = vars(fixture.WrappedPaneResolutionTest)  # its setUp and helpers, not its tests
SCHEDULE = peer._schedule_message_obligation  # the real one: the fixture replaces it per test
REF = re.compile(r"(?<!\S)ref=([0-9a-f]{32})")
REQUEST = re.compile(r"^request=(rq-[0-9a-f]{6})\b")
MADE = "ses_0a1b2c3d4e5f6a7b8c9d0e1f2a"  # the session the first input makes
AGAIN = "ses_0a1b2c3d4e5f6a7b8c9d0e1f2b"  # the session a later home round's first input makes


class _Home(unittest.TestCase):
    """The wrapped-pane fixture with an OpenCode native on its home route ('-' seat)."""
    close_children, publish = _FIXTURE["close_children"], _FIXTURE["publish"]

    def setUp(self):
        _FIXTURE["setUp"](self)
        self.server = peer._HERDR_SESSION or peer_address._server_name(os.environ)
        # The native's own window value, as procfs gives it; the Herdr namespace is the caller's.
        self.env = {"HERDR_PANE_ID": self.pane, "HERDR_SESSION": self.server,
                    **{key: os.environ[key] for key in ("HOME", "XDG_CONFIG_HOME", "HERDR_CONFIG_PATH",
                                                        "HERDR_SOCKET_PATH") if key in os.environ}}
        mock.patch.object(peer_address, "_environ",
                          side_effect=lambda pid: dict(self.env) if pid in (
                              self.native["pid"], self.host["pid"]) else None).start()
        # The account's own processes are no part of this window: no census beyond the attachments.
        mock.patch("pane_ownership._runtime", return_value=(None, None)).start()
        mock.patch("pane_ownership._registered_worker", return_value=False).start()
        self.ops, self.payloads = [], []
        self.window = {"state": "idle", "empty": True}
        mock.patch.object(session_shell, "control", side_effect=self.control).start()
        # Notices are sealed and their duties written; no detached runner starts, and the
        # requester is a live session.
        import peer_obligations
        import peer_request_cmd
        mock.patch.object(peer_obligations, "ensure_normal_runner", return_value=False).start()
        mock.patch.object(peer_request_cmd, "_recipient_ended", return_value=False).start()
        # An OpenCode process proves its session by its TUI's own selection record (`select`), read
        # for real; the fixture's other harnesses stay unproven.
        mock.patch("fleet.process_identity.process_identity",
                   side_effect=lambda pid, harness, **kw: READ_IDENTITY(pid, harness, **kw) if harness == "opencode"
                   else SimpleNamespace(confidence="unknown", session_id="")).start()
        self.publish("opencode", sid="-")

    def control(self, binding, op, **fields):
        """The window's host: its status reading, and an inject that asks its backend for the payload."""
        self.ops.append((op, binding["sid"], binding["native_pid"]))
        if op == "status":
            return {"ok": True, "epoch": 1, "hold": "" if self.window["empty"] else "draft", **self.window}
        if op == "inject":
            with mock.patch.object(session_shell.os, "getppid", return_value=binding["host_pid"]), \
                 mock.patch.object(session_shell, "_input_readiness", return_value={"ok": True, "ready": True}):
                data = session_shell._backend_operation({
                    "op": "payload", "binding": binding, "ref": fields["ref"], "claim": fields["claim"],
                    "screen": [], "state": "idle"})
            self.payloads.append(data)
            return ({"ok": True, "state": "transport-accepted"} if data.get("ok")
                    else {"ok": False, "reason": data.get("reason"), "not_started": True})
        return {"ok": False, "reason": "unsupported-operation", "not_started": True}

    def injects(self):
        return [op for op in self.ops if op[0] == "inject"]

    def prompt(self, body, target=None):
        args = peer.build_parser().parse_args(["prompt", target or self.pane, body])
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = peer.cmd_prompt(args)
        return code, out.getvalue().strip()

    def request(self, body, target=None):
        args = peer.build_parser().parse_args(["request", target or self.pane, body])
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = peer.cmd_request(args)
        return code, out.getvalue().strip()

    def rows(self):
        return [pm._read_pending(path.stem) for path in sorted(pm._pending_dir().glob("*.json"))]

    def proof(self):
        return {"schema": "peer-first-input-process-v1", "harness": "opencode",
                "pid": self.native["pid"], "start": self.native["start"],
                "pid_namespace": process_namespace_identity(self.native["pid"]), "pane_id": self.pane}

    def made(self):
        """The first input made a session: the native's selection republishes its seat."""
        self.publish("opencode", sid=MADE)

    def select(self, session, start=None):
        """OpenCode's TUI identity record for the native (by its pid and ``start``, its birth): the
        session its route shows; ``None`` is the home route, which removes the record."""
        start = self.native["start"] if start is None else start
        folder = Path(os.environ["XDG_STATE_HOME"]) / "hearting" / "tui-identity"
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / ("%d-%s.json" % (self.native["pid"], start))
        if session is None:
            path.unlink(missing_ok=True)
            return
        path.write_text(json.dumps({"schema": "hearting-tui-selection-v1", "sessionID": session,
                                    "pid": self.native["pid"], "start": start,
                                    "writtenAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}))
        path.chmod(0o600)

    def receive(self, text, session=MADE, selected=None):
        """The native's own receipt of the submitted text: its plugin's `chat.message` → receive.

        OpenCode 2.0 runs that plugin in its shared service, so the receipt runs here, in this test
        process (the native's parent, never its descendant), after the native's TUI selected
        ``selected`` (default: the session received)."""
        self.select(session if selected is None else selected)
        return pm.receive_peer_message(text, {"harness": "opencode", "session_id": session})

    def home_again(self):
        """The person's `/new`: the same native is on its home route again (its record removed)."""
        self.select(None)
        self.publish("opencode", sid="-")

    def notices(self):
        """Rows sealed to the requester (``_current_session_identity`` of the fixture: codex/sender)."""
        return [row for row in self.rows() if (row.get("to") or {}).get("session_id") == "sender"]

    def start_entry(self, **changes):
        return {"source": "start", "harness": "opencode", "name": "fresh", "pane": self.pane,
                "server": self.server, "session_id": None, "ts": "2026-12-14T00:00:00Z",
                "start_process": [self.native["pid"], self.native["start"]], **changes}


class WindowAddressTest(_Home):
    """(a) The window address of an OpenCode home seat is the window itself, with the seat's birth."""

    def test_an_opencode_home_seat_resolves_to_its_window_for_a_first_input(self):
        found, reason = peer_address.resolve(self.pane, server=self.server, unselected=True)
        self.assertIsNone(reason)
        self.assertEqual(found, {"harness": "opencode", "session_id": None, "pane": self.pane,
                                 "seat": [self.native["pid"], self.native["start"]]})
        # Every other reader keeps the window refused, as before.
        self.assertEqual(peer_address.resolve(self.pane, server=self.server),
                         (None, "target-session-unresolved"))

    def test_codex_claude_and_selected_opencode_seats_resolve_as_before(self):
        for harness in ("codex", "claude"):
            with self.subTest(harness=harness):
                session_shell.binding_path("opencode", self.host["pid"]).unlink(missing_ok=True)
                self.publish(harness, sid="-")
                self.assertEqual(peer_address.resolve(self.pane, server=self.server, unselected=True),
                                 peer_address.resolve(self.pane, server=self.server))
                session_shell.binding_path(harness, self.host["pid"]).unlink()
        self.made()
        self.assertEqual(peer_address.resolve(self.pane, server=self.server, unselected=True),
                         ({"harness": "opencode", "session_id": MADE, "pane": self.pane}, None))

    def test_a_window_with_no_shell_seat_has_no_host_to_take_a_first_input(self):
        row = {"harness": "opencode", "sid": "", "pid": self.native["pid"], "env": dict(self.env), "binding": None}
        with mock.patch.object(peer_address, "native_sessions", return_value=[row]):
            self.assertEqual(peer_address.resolve(self.pane, server=self.server, unselected=True),
                             (None, "target-session-unresolved"))


class AdmissionTest(_Home):
    """(b) A request or a prompt to the home window leaves one row bound to the window and its native."""

    def test_a_prompt_seals_one_window_row_with_the_seats_birth(self):
        self.window["empty"] = False  # a draft holds it: this is the admission alone
        code, line = self.prompt("first look")
        self.assertEqual(code, 0, line)
        self.assertIn("prompted=queued", line)
        self.assertIn(f"to_alias={self.pane}", line)
        rows = self.rows()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["to"], {"harness": "opencode", "session_id": None, "name": self.pane,
                                         "pane_id": self.pane})
        self.assertEqual(rows[0]["first_input_process"], self.proof())
        self.assertEqual((rows[0]["state"], rows[0]["held"]["reason"]), ("pending", "draft"))
        self.assertFalse(self.injects())

    def test_a_request_is_recorded_for_the_window_until_its_first_receipt(self):
        self.window["empty"] = False
        code, line = self.request("please look")
        self.assertEqual(code, 0, line)
        self.assertIn(f"to={self.pane} harness=opencode", line)
        import peer_request as pr
        record = pr.load(REQUEST.match(line)[1])
        self.assertEqual(record["recipient"], {"harness": "opencode", "session_id": pr.UNBOUND, "name": self.pane})
        self.assertEqual(record["state"], "open")
        (row,) = self.rows()
        self.assertEqual(row["request"]["id"], record["id"])
        self.assertEqual(row["to"]["pane_id"], self.pane)
        self.assertEqual(row["first_input_process"], self.proof())

    def test_a_route_hand_off_to_the_home_window_is_still_refused(self):
        args = peer.build_parser().parse_args(["request", self.pane, "take it", "--route", "rt-0000000000000000"])
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = peer.cmd_request(args)
        self.assertEqual(code, 5)
        self.assertIn("reason=target-session-unresolved", out.getvalue())
        self.assertEqual(self.rows(), [])


class FirstInputDeliveryTest(_Home):
    """(c) The host submits the window's first row once, only into the same native, only when free."""

    def test_the_same_native_on_its_home_route_takes_one_first_input(self):
        code, line = self.prompt("first look")
        self.assertEqual(code, 0, line)
        self.assertEqual(len(self.injects()), 1)
        self.assertTrue(self.payloads[0]["ok"])
        (row,) = self.rows()
        self.assertEqual((row["state"], row["receipt"]), ("queued", "native-first-input-submitted"))
        self.assertIsNone(row.get("rpc_claim"))
        self.assertIsNone(row.get("bound_to"))
        # Submitted is not received: the plugin lists nothing for any session yet.
        self.assertEqual(pm.pending_messages({"harness": "opencode", "session_id": MADE}), [])

    def test_a_draft_holds_it_and_the_next_pass_after_the_draft_takes_it(self):
        self.window["empty"] = False
        _code, line = self.prompt("first look")
        ref = REF.search(line)[1]
        self.assertFalse(self.injects())
        store = peer.peer_obligations.ObligationStore()
        duty = store.create("message-" + ref, "message",
                            {"server": "default", "pane": self.pane, "harness": "opencode", "session_id": ""},
                            {"ref": ref, "target": self.pane, "to": self.rows()[0]["to"], "from": self.rows()[0]["from"]})
        peer._resume_message_obligation(duty, store)
        self.assertFalse(self.injects())
        self.assertEqual(pm._read_pending(ref)["held"]["reason"], "draft")
        self.window["empty"] = True  # the person erased the draft
        peer._resume_message_obligation(store.get(duty["id"]), store)
        self.assertEqual(len(self.injects()), 1)
        self.assertEqual(pm._read_pending(ref)["state"], "queued")
        peer._resume_message_obligation(store.get(duty["id"]), store)
        self.assertEqual(len(self.injects()), 1)  # a submitted first input is never typed again

    def test_another_native_in_the_window_never_takes_it(self):
        self.window["empty"] = False
        _code, line = self.prompt("first look")
        ref = REF.search(line)[1]
        # The window now holds another process (a reused window id): its own '-' seat.
        session_shell.binding_path("opencode", self.host["pid"]).unlink()
        self.publish("opencode", sid="-", host_pid=self.native["pid"], host_start=self.native["start"],
                     native_pid=self.host["pid"], native_start=self.host["start"])
        self.window["empty"] = True
        self.ops.clear()
        result = session_shell.deliver_pending(ref, "opencode", None)
        self.assertEqual(result["reason"], "target-process-changed")
        self.assertFalse([op for op in self.ops if op[0] in ("status", "inject")])
        self.assertEqual(pm._read_pending(ref)["state"], "pending")

    def test_a_session_the_first_input_did_not_make_closes_the_row(self):
        self.window["empty"] = False
        _code, line = self.prompt("first look")
        ref = REF.search(line)[1]
        # The person typed first (or picked a session): the same native holds one now.
        self.made()
        self.window["empty"] = True
        result = session_shell.deliver_pending(ref, "opencode", None)
        self.assertEqual(result["reason"], session_shell.FIRST_INPUT_CLOSED)
        self.assertFalse(self.injects())
        row = pm._read_pending(ref)
        self.assertEqual((row["state"], row.get("bound_to")), ("pending", None))
        self.assertEqual(row["first_input_closed"]["session_id"], MADE)
        (notice,) = self.notices()
        self.assertIn("opencode:" + MADE, notice["text"])

    def test_one_first_input_per_window(self):
        self.prompt("first look")
        _code, line = self.prompt("second look")
        self.assertEqual(len(self.injects()), 1)
        self.assertIn(f"reason={session_shell.FIRST_INPUT_WAIT}", line)


class FirstReceiptTest(_Home):
    """(d) The native's receipt binds the row to the session it made; the next row goes once by plugin."""

    def test_the_receipt_binds_the_window_and_the_next_row_leaves_by_the_plugin_once(self):
        _code, first = self.prompt("first look")
        _code, second = self.prompt("second look")
        first_ref, second_ref = REF.search(first)[1], REF.search(second)[1]
        self.made()
        self.assertEqual(self.receive(self.payloads[0]["text"]), 0)
        received = pm._read_pending(first_ref)
        self.assertEqual(received["state"], "received")
        self.assertEqual(received["bound_to"], {"harness": "opencode", "session_id": MADE, "pane_id": self.pane})
        # The second row is now that session's: its plugin lists it, once; the first is not again.
        listed = pm.pending_messages({"harness": "opencode", "session_id": MADE})
        self.assertEqual([(row["ref"], row["state"]) for row in listed], [(second_ref, "pending")])
        result = session_shell.deliver_pending(second_ref, "opencode", None)
        self.assertEqual(result["reason"], "awaiting-native-callback")
        self.assertEqual(len(self.injects()), 1)

    def test_a_request_takes_the_receiving_session_at_its_first_receipt(self):
        import peer_request as pr
        _code, line = self.request("please look")
        request_id = REQUEST.match(line)[1]
        self.assertEqual(pr.session_requests("opencode", MADE)["in"], [])
        self.made()
        self.assertEqual(self.receive(self.payloads[0]["text"]), 0)
        record = pr.load(request_id)
        self.assertEqual((record["recipient"]["harness"], record["recipient"]["session_id"]), ("opencode", MADE))
        self.assertEqual([item["id"] for item in pr.session_requests("opencode", MADE)["in"]], [request_id])

    def test_a_submitted_row_is_bound_only_by_the_natives_receipt(self):
        # Until the native's own receipt binds it, the submitted row is no session's: the plugin
        # never lists it (it would resume a persisted message), and no pass binds it in its place.
        _code, line = self.prompt("first look")
        ref = REF.search(line)[1]
        self.made()
        result = session_shell.deliver_pending(ref, "opencode", None)
        self.assertEqual(result["reason"], session_shell.FIRST_INPUT_WAIT)
        row = pm._read_pending(ref)
        self.assertEqual((row["state"], row.get("bound_to")), ("queued", None))
        self.assertEqual(pm.pending_messages({"harness": "opencode", "session_id": MADE}), [])
        self.assertEqual(len(self.injects()), 1)

    def test_a_request_takes_its_session_at_the_next_read_after_the_receipt(self):
        # The receipt stands even if its own follow-up was cut short: the request's next ordinary
        # read (show, report, the runner's pass) takes the session from the received row.
        import peer_request as pr
        _code, line = self.request("please look")
        request_id = REQUEST.match(line)[1]
        self.made()
        with mock.patch.object(pm, "_settle_window_receipt"):
            self.assertEqual(self.receive(self.payloads[0]["text"]), 0)
        self.assertEqual(pr.load(request_id)["recipient"]["session_id"], pr.UNBOUND)
        self.assertEqual(pr.load_settled(request_id)["recipient"]["session_id"], MADE)
        self.assertEqual([item["id"] for item in pr.session_requests("opencode", MADE)["in"]], [request_id])


class ServiceReceiptTest(_Home):
    """The receipt runs outside the native's process tree and still binds, by the sealed native's own proof.

    OpenCode 2.0.32 runs every window's plugin in one shared `opencode serve` service, so the
    `chat.message` → receive of a window's first input is that service's child, never its TUI's
    (12-14 field check ③: the row stayed `queued` with no receipt and the receiving session read
    `not-a-party`). The proof is read for the pid and birth the row was sealed with."""

    def setUp(self):
        super().setUp()
        _code, line = self.request("please look")
        self.request_id = REQUEST.match(line)[1]
        (self.row,) = self.rows()
        self.made()
        # As in the field, the receiving process is not under the native: the native is its child.
        pid, chain = os.getpid(), []
        while pid > 1:
            chain.append(pid)
            pid = (process_row.row(pid) or {}).get("parent", 0)
        self.assertNotIn(self.native["pid"], chain)

    def assert_unbound(self):
        import peer_request as pr
        row = pm._read_pending(self.row["ref"])
        self.assertEqual((row["state"], row["receipt"], row.get("bound_to")),
                         ("queued", "native-first-input-submitted", None))
        self.assertEqual(pr.load(self.request_id)["recipient"]["session_id"], pr.UNBOUND)
        self.assertEqual(pr.session_requests("opencode", MADE)["in"], [])

    def test_the_receipt_binds_the_row_and_the_request_to_the_session_the_native_selected(self):
        import peer_request as pr
        self.assertEqual(self.receive(self.payloads[0]["text"]), 0)
        row = pm._read_pending(self.row["ref"])
        self.assertEqual((row["state"], row["receipt"]), ("received", "exact-peer-ref"))
        self.assertEqual(row["bound_to"], {"harness": "opencode", "session_id": MADE, "pane_id": self.pane})
        record = pr.load(self.request_id)
        self.assertEqual((record["recipient"]["harness"], record["recipient"]["session_id"]), ("opencode", MADE))
        # The receiving session is the request's party (its `show` no longer reads not-a-party).
        self.assertEqual([item["id"] for item in pr.session_requests("opencode", MADE)["in"]], [self.request_id])

    def test_a_native_showing_another_session_binds_nothing(self):
        self.assertEqual(self.receive(self.payloads[0]["text"], selected=AGAIN), 0)
        self.assert_unbound()

    def test_another_birth_binds_nothing(self):
        # A record an earlier process with the same pid left (another birth) proves nothing.
        self.select(MADE, start=str(int(self.native["start"]) + 1))
        self.assertEqual(pm.receive_peer_message(self.payloads[0]["text"],
                                                 {"harness": "opencode", "session_id": MADE}), 0)
        self.assert_unbound()
        # Nor does the live process's own record when the row was sealed for another birth.
        proof = dict(self.row["first_input_process"], start=str(int(self.native["start"]) + 1))
        pm._save_pending(dict(pm._read_pending(self.row["ref"]), first_input_process=proof))
        self.assertEqual(self.receive(self.payloads[0]["text"]), 0)
        self.assert_unbound()

    def test_a_handoff_to_the_home_window_binds_its_successor_by_the_same_proof(self):
        # `bind_pending_recipient`'s hand-off branch asks the same question of the native.
        proof = self.proof()
        foreground = {"pid": self.native["pid"], "start": self.native["start"]}
        context = {"card_id": "home-card", "target": "private:p0",
                   "predecessor": {"harness": "codex", "session_id": "sender", "pane": "private:p0",
                                   "server": self.server, "foreground": {"pid": 11, "start": "101"}},
                   "successor": {"harness": "opencode", "session_id": None, "pane": self.pane,
                                 "server": self.server, "foreground": foreground},
                   "requester": {"harness": "opencode", "session_id": None, "pane": self.pane,
                                 "server": self.server}}
        _text, ref = pm.prepare_peer_message(
            "[handoff] home card", {"harness": "codex", "session_id": "sender"},
            {"harness": "opencode", "session_id": None, "name": self.pane, "pane_id": self.pane},
            defer=True, first_input_process=proof, handoff=context)
        made = {"harness": "opencode", "session_id": MADE, "pane_id": self.pane}
        self.select(AGAIN)
        self.assertIsNone(pm.bind_pending_recipient(ref, made, process_proof=proof))
        self.select(MADE)
        bound = pm.bind_pending_recipient(ref, made, process_proof=proof)
        self.assertIsNotNone(bound)
        self.assertEqual(bound["bound_to"], made)
        self.assertEqual((bound["handoff"]["successor"]["session_id"], bound["handoff"]["requester"]["session_id"]),
                         (MADE, MADE))


class PluginPromptReceiveTest(_Home):
    """The plugin's `chat.message` starts the receive for every peer text; the receive tells its rows.

    No session list decides first any more (12-14 field check ③: that list outlived its 1.5 s bound
    on the account's retained rows, so the window's first input was never received). The receive
    reads the one row its trailer's ref names: the plugin's own pending send into the session keeps
    its receipt at the idle observation of the persisted text; a window's first input is bound and
    received."""

    def setUp(self):
        super().setUp()
        _code, first = self.prompt("first look")
        _code, second = self.prompt("second look")
        self.first_ref, self.second_ref = REF.search(first)[1], REF.search(second)[1]
        self.made()
        self.session = {"harness": "opencode", "session_id": MADE}

    def plugin_send(self):
        """The plugin's own transport of the window's next row (`pending --reserve`, `--begin-write`)."""
        reserved = pm.reserve_pending_herdr(self.second_ref, self.session, receipt="opencode-prompt-inflight")
        self.assertIsNotNone(reserved)
        written = pm.begin_pending_write(reserved, recipient=self.session, receipt="opencode-prompt-inflight")
        self.assertEqual((written["state"], written["receipt"]), ("unverified", "opencode-prompt-inflight"))
        return written["text"]

    def pending(self, **flags):
        return pm.cmd_pending(SimpleNamespace(to_harness="opencode", to_session_id=MADE, **flags))

    def test_the_windows_first_input_is_bound_and_received_by_the_receive(self):
        self.assertEqual(self.receive(self.payloads[0]["text"]), 0)
        row = pm._read_pending(self.first_ref)
        self.assertEqual((row["state"], row["receipt"]), ("received", "exact-peer-ref"))
        self.assertEqual(row["bound_to"], {**self.session, "pane_id": self.pane})
        self.assertTrue(pm._peer_notice_exists(self.first_ref, self.session))

    def test_the_plugins_own_send_keeps_its_receipt_for_the_idle_observation(self):
        self.assertEqual(self.receive(self.payloads[0]["text"]), 0)  # binds the window's rows
        text = self.plugin_send()
        # Its prompt callback receives the text it just wrote: the row stays the plugin's.
        self.assertEqual(self.receive(text), 0)
        row = pm._read_pending(self.second_ref)
        self.assertEqual((row["state"], row["receipt"]), ("unverified", "opencode-prompt-inflight"))
        self.assertFalse(pm._received_notice_exists(self.second_ref, self.session))
        self.assertEqual(self.pending(queued=self.second_ref, message_id="msg_saved"), 0)
        self.assertEqual(self.receive(text), 0)
        self.assertEqual(pm._read_pending(self.second_ref)["state"], "queued")
        # The idle observation of the persisted text receives it; a late callback changes nothing.
        self.assertEqual(self.pending(received=self.second_ref, message_id="msg_saved"), 0)
        self.assertEqual(self.receive(text), 0)
        row = pm._read_pending(self.second_ref)
        self.assertEqual((row["state"], row["receipt"], row["actual_message_id"]),
                         ("received", "exact-native-history", "msg_saved"))
        self.assertFalse(pm._peer_notice_exists(self.second_ref, self.session))

    def test_the_same_text_for_another_session_or_harness_is_not_the_plugins(self):
        self.assertEqual(self.receive(self.payloads[0]["text"]), 0)
        row = dict(pm._read_pending(self.second_ref), state="unverified", receipt="opencode-prompt-inflight")
        self.assertTrue(pm._opencode_transport_owns_receipt(row, self.session))
        self.assertFalse(pm._opencode_transport_owns_receipt(row, {"harness": "opencode", "session_id": AGAIN}))
        self.assertFalse(pm._opencode_transport_owns_receipt(row, {"harness": "claude", "session_id": MADE}))
        # A row no transport of the plugin's holds is received by the receive, as before.
        self.assertFalse(pm._opencode_transport_owns_receipt(pm._read_pending(self.second_ref), self.session))


class StartNameTest(_Home):
    """(e) The name a supervisor started the window under finds that window while its native holds it."""

    def test_the_start_name_resolves_to_the_window_with_the_same_native(self):
        self.assertEqual(peer_address.resolve("fresh", server=self.server),
                         (None, "target-name-not-found"))
        found, reason = peer_address.resolve("fresh", server=self.server, unselected=True,
                                             started=[self.start_entry()])
        self.assertIsNone(reason)
        self.assertEqual((found["session_id"], found["pane"]), (None, self.pane))
        self.made()
        self.assertEqual(peer_address.resolve("fresh", server=self.server, started=[self.start_entry()]),
                         ({"harness": "opencode", "session_id": MADE, "pane": self.pane}, None))

    def test_another_birth_another_harness_or_an_ended_session_is_not_the_window(self):
        for entry, reason in ((self.start_entry(start_process=[self.native["pid"], "1"]), "target-name-not-found"),
                              # The process lives, and is not seen as the harness it was started as.
                              (self.start_entry(harness="codex"), "target-observation-unavailable"),
                              # The record names its session: never the window's next one.
                              (self.start_entry(session_id=AGAIN), "target-name-not-found")):
            with self.subTest(entry=entry["harness"], reason=reason):
                self.assertEqual(peer_address.resolve("fresh", server=self.server, unselected=True,
                                                      started=[entry]), (None, reason))

    def test_a_request_by_start_name_reaches_the_window(self):
        self.window["empty"] = False
        with mock.patch.object(peer, "_own_start_entries", return_value=[self.start_entry()]):
            code, line = self.request("please look", target="fresh")
        self.assertEqual(code, 0, line)
        (row,) = self.rows()
        self.assertEqual((row["to"]["pane_id"], row["original_target"]), (self.pane, self.pane))


    def test_a_window_started_under_a_name_like_a_number_takes_its_first_input_beside_ended_owners(self):
        """`ab` reads like a session's number, and this window has no session yet: it is no owner's (12-31, review D3)."""
        import dispatch_owner_input
        jobs = Path(self.home.name) / "dispatch" / "jobs.log"
        (jobs.parent / "supervisor-state").mkdir(parents=True)
        jobs.write_text("2026-12-31T00:00:00Z\tdone\t/repo\t/wt\towner\tattempt_schema_version=2,dispatch_depth=1,"
                        "worker_type=owner,harness=opencode,attempt_id=att-never-had-a-session\n")
        self.assertEqual(dispatch_owner_input.index_owner_sessions(jobs), [("att-never-had-a-session", None)])
        self.window["empty"] = False
        exact = session_shell.exact_binding
        with mock.patch.dict(os.environ, {"AGENT_DISPATCH_JOBS": str(jobs)}), \
             mock.patch.object(session_shell, "exact_binding", side_effect=lambda harness, sid: (    # two shells are open
                 exact(harness, sid) if sid else (None, "attachment-ambiguous"))), \
             mock.patch.object(peer, "_own_start_entries", return_value=[self.start_entry(name="ab")]):
            code, line = self.prompt("first look", target="ab")
        self.assertEqual((code, line.split()[0]), (0, "prompted=queued"), line)
        (row,) = self.rows()
        self.assertEqual((row["to"]["pane_id"], row["first_input_process"]), (self.pane, self.proof()))


class SecondHomeRoundTest(_Home):
    """After `/new` the same native is on its home route again: that round has its own first input."""

    def first_round(self):
        self.prompt("first look")
        self.made()
        self.assertEqual(self.receive(self.payloads[0]["text"]), 0)
        self.home_again()

    def test_a_session_picked_again_never_takes_the_later_rounds_row(self):
        import peer_request as pr
        self.first_round()
        self.window["empty"] = False  # held (a draft, or the keys that typed `/new`)
        code, line = self.request("round two")
        self.assertEqual(code, 0, line)
        (row,) = [item for item in self.rows() if item.get("request")]
        self.made()  # the person picks the first round's session again (`/sessions`)
        self.window["empty"] = True
        result = session_shell.deliver_pending(row["ref"], "opencode", None)
        self.assertEqual(result["reason"], session_shell.FIRST_INPUT_CLOSED)
        self.assertIsNone(pm._read_pending(row["ref"]).get("bound_to"))
        self.assertEqual(pr.load(REQUEST.match(line)[1])["state"], "cancelled")
        self.assertNotIn(row["ref"], [item["ref"] for item in
                                      pm.pending_messages({"harness": "opencode", "session_id": MADE})])
        self.assertEqual(len(self.injects()), 1)

    def test_the_later_round_takes_its_own_first_input(self):
        self.first_round()
        _code, line = self.prompt("round two")
        ref = REF.search(line)[1]
        self.assertEqual(len(self.injects()), 2)
        self.publish("opencode", sid=AGAIN)
        self.assertEqual(self.receive(self.payloads[1]["text"], AGAIN), 0)
        self.assertEqual(pm._read_pending(ref)["bound_to"]["session_id"], AGAIN)


class UnreceivedWindowRequestTest(_Home):
    """A window request no session received does not stay open: its clock or its window's end closes it."""

    def held_request(self):
        import peer_request as pr
        self.window["empty"] = False
        _code, line = self.request("please look")
        request_id = REQUEST.match(line)[1]
        return pr, request_id

    def test_it_expires_on_the_ordinary_clock_and_its_requester_is_told(self):
        import steward_check
        pr, request_id = self.held_request()
        since = pr.load(request_id)["updated"]
        with mock.patch.object(steward_check, "_session_liveness", return_value="unknown"):
            self.assertEqual(steward_check._sent_open_requests([request_id], "codex", "sender"), {request_id})
        rows = len(self.rows())
        pr.maintain(now=since + pr.REASK_AFTER_SECONDS + 1)
        record = pr.load(request_id)
        self.assertEqual((record["state"], bool(record.get("reask"))), ("open", True))
        self.assertEqual(len(self.rows()), rows)  # no session to remind: nothing is sent
        pr.maintain(now=since + pr.REASK_AFTER_SECONDS + pr.EXPIRE_AFTER_REASK_SECONDS + 2)
        record = pr.load(request_id)
        self.assertEqual((record["state"], record["cancel"]["reason"]), ("cancelled", pr.UNRECEIVED_EXPIRY))
        notice = pm._read_pending(record["cancel"]["notice_ref"])
        self.assertEqual((notice["to"]["harness"], notice["to"]["session_id"]), ("codex", "sender"))
        self.assertEqual(notice["from"], {"harness": "opencode", "session_id": None, "name": self.pane})
        with mock.patch.object(steward_check, "_session_liveness", return_value="unknown"):
            self.assertEqual(steward_check._sent_open_requests([request_id], "codex", "sender"), set())

    def test_a_window_whose_native_ended_closes_its_duty_and_its_request(self):
        pr, request_id = self.held_request()
        (row,) = self.rows()
        SCHEDULE(row, self.pane, pane=self.pane)  # the duty the send left with the runner
        store = peer.peer_obligations.ObligationStore()
        duty = store.get("message-" + row["ref"])
        self.children[1].stdin.close()  # the native ends (its window closed) before any first input
        self.children[1].wait(timeout=5)
        self.ops.clear()
        peer._resume_message_obligation(duty, store)
        self.assertEqual(store.get(duty["id"])["state"], "cancelled")
        self.assertEqual(store.get(duty["id"])["observation"]["reason"], "first-input-process-dead")
        record = pr.load(request_id)
        self.assertEqual((record["state"], record["cancel"]["reason"]), ("cancelled", pr.WINDOW_ENDED))
        self.assertTrue(record["cancel"]["notice_ref"])
        self.assertFalse(self.injects())

        # Both paths see the pending original after the requester was told.
        ref = row["ref"]
        original = pm._read_pending(ref)
        self.assertEqual(original["state"], "pending")
        with mock.patch.object(time, "time", return_value=original["created"] + 3600):
            self.assertIsNone(peer._ensure_sender_delay_notice_if_due(original))
            stream = io.StringIO()
            with mock.patch.object(pm, "_pending_rows", return_value=[original]):
                pm.emit_peer_context({"harness": "codex", "session_id": "sender"}, stream=stream)
            self.assertNotIn(ref[:8], stream.getvalue())
        self.assertEqual(pm._read_pending(ref), original)
        self.assertEqual(len(self.notices()), 1)

    def test_a_submitted_first_input_whose_native_ended_tells_its_sender_once(self):
        code, line = self.prompt("first look")
        self.assertEqual(code, 0, line)
        (row,) = self.rows()
        ref = row["ref"]
        self.assertEqual(row["state"], "queued")
        self.assertIn("handed_over_at", row)
        SCHEDULE(row, self.pane, pane=self.pane)
        store = peer.peer_obligations.ObligationStore()
        duty = store.get("message-" + ref)
        self.children[1].stdin.close()  # the native ends before its receipt
        self.children[1].wait(timeout=5)
        with mock.patch.object(peer, "_schedule_message_obligation", SCHEDULE):
            peer._resume_message_obligation(duty, store)
        self.assertEqual(store.get(duty["id"])["observation"]["reason"], "first-input-process-dead")
        (notice,) = self.notices()
        self.assertEqual(notice["refs"], ["delay-notice:" + ref, ref])
        # The runner's next pass finds the original cancelled; this notice is still owed.
        with mock.patch.object(pm, "deliver_pending_codex", return_value=None):
            for duty_id in ("delay-" + ref, "message-" + notice["ref"]):
                peer._resume_message_obligation(store.get(duty_id), store)
                self.assertNotIn(store.get(duty_id)["state"], ("complete", "cancelled"), duty_id)
        self.assertIsNone(peer._ensure_sender_delay_notice_if_due(pm._read_pending(ref)))
        self.assertEqual(len(self.notices()), 1)

    def test_failed_close_notice_keeps_the_original_warning(self):
        pr, request_id = self.held_request()
        (row,) = self.rows()
        with mock.patch.object(pr, "_age_send", side_effect=OSError("synthetic failure")):
            pr.close_unreceived(request_id)
        record = pr.load(request_id)
        self.assertEqual(record["state"], "cancelled")
        self.assertIsNone(record["cancel"]["notice_ref"])
        with mock.patch.object(time, "time", return_value=row["created"] + 3600):
            self.assertIsNotNone(peer._ensure_sender_delay_notice_if_due(row))
        self.assertEqual(len(self.notices()), 1)


class FirstInputGuardsTest(_Home):
    """The backend's own birth check, the order of a window's first input, and the narrowed scan."""

    def payload(self, binding, ref, claim):
        with mock.patch.object(session_shell.os, "getppid", return_value=binding["host_pid"]), \
             mock.patch.object(session_shell, "_input_readiness", return_value={"ok": True, "ready": True}):
            return session_shell._backend_operation({"op": "payload", "binding": binding, "ref": ref,
                                                     "claim": claim, "screen": [], "state": "idle"})

    def test_the_backend_takes_a_first_input_only_for_the_rows_own_native(self):
        self.window["empty"] = False
        _code, line = self.prompt("first look")
        ref = REF.search(line)[1]
        reserved = pm.reserve_pending_first_input(ref, {"harness": "opencode", "pane_id": self.pane}, self.proof())
        own = session_shell.read_binding(session_shell.binding_path("opencode", self.host["pid"]))
        # Another home seat in the same account (its own native) presents the same claim.
        other = self.publish("opencode", sid="-", host_pid=self.native["pid"], host_start=self.native["start"],
                             native_pid=self.host["pid"], native_start=self.host["start"])
        self.assertEqual(self.payload(other, ref, reserved["rpc_claim"]), {"ok": False, "reason": "peer-claim-changed"})
        self.assertEqual(pm._read_pending(ref)["state"], "pending")
        self.assertTrue(self.payload(own, ref, reserved["rpc_claim"])["ok"])
        self.assertEqual(pm._read_pending(ref)["state"], "unverified")

    def test_the_earliest_sealed_row_is_the_windows_first_input(self):
        self.window["empty"] = False
        self.request("please look")  # sent first
        _code, line = self.prompt("and this")
        later = REF.search(line)[1]
        (earlier,) = [row["ref"] for row in self.rows() if row.get("request")]
        self.window["empty"] = True
        self.assertEqual(session_shell.deliver_pending(later, "opencode", None)["reason"],
                         session_shell.FIRST_INPUT_WAIT)
        self.assertFalse(self.injects())
        self.assertTrue(session_shell.deliver_pending(earlier, "opencode", None)["ok"])
        self.assertEqual(len(self.injects()), 1)
        self.assertEqual(pm._read_pending(earlier)["state"], "queued")

    def test_only_rows_naming_the_window_are_parsed(self):
        sender = {"harness": "codex", "session_id": "sender"}
        for number in range(12):
            pm.prepare_peer_message("unrelated %d" % number, sender,
                                    {"harness": "claude", "session_id": "other-%d" % number}, defer=True)
        self.window["empty"] = False
        self.prompt("first look")
        parsed, real = [], pm.json.loads
        with mock.patch.object(pm.json, "loads", side_effect=lambda *a, **k: parsed.append(1) or real(*a, **k)):
            rows = pm.window_first_input_rows(self.proof())
        self.assertEqual(len(rows), 1)
        self.assertLess(len(parsed), 12)

    def test_a_start_that_named_its_session_is_that_session_on_every_harness(self):
        session_shell.binding_path("opencode", self.host["pid"]).unlink()
        for harness in ("claude", "codex", "opencode"):
            with self.subTest(harness=harness):
                self.publish(harness, sid=self.sid)  # a real attachment of a live native
                entry = self.start_entry(harness=harness, session_id=self.sid, start_process=None)
                self.assertEqual(peer_address.resolve("fresh", server=self.server, started=[entry]),
                                 ({"harness": harness, "session_id": self.sid}, None))
                self.assertEqual(peer_address.resolve("fresh", server=self.server),
                                 (None, "target-name-not-found"))
                session_shell.binding_path(harness, self.host["pid"]).unlink()


class HomeRoundTest(_Home):
    """A window row is the first input only of the home round it was sealed in; else it is closed."""

    def setUp(self):
        super().setUp()
        self.publish("opencode", sid="-", round=0)  # the host names the home round it is in

    def new_round(self, number):
        self.select(None)
        self.publish("opencode", sid="-", round=number)  # `/new`: home again, the next round

    def test_a_row_held_while_the_person_opened_a_session_is_closed_and_never_enters_a_later_round(self):
        import peer_request as pr
        self.window["empty"] = False  # held
        _code, prompted = self.prompt("supervisor prompt")
        _code, requested = self.request("supervisor request")
        prompt_ref, request_id = REF.search(prompted)[1], REQUEST.match(requested)[1]
        self.publish("opencode", sid=MADE)  # the person's own first prompt made a session
        self.window["empty"] = True
        for ref in [prompt_ref] + [row["ref"] for row in self.rows() if row.get("request")]:
            self.assertEqual(session_shell.deliver_pending(ref, "opencode", None).get("reason"),
                             session_shell.FIRST_INPUT_CLOSED)
        record = pr.load(request_id)
        self.assertEqual(record["state"], "cancelled")
        self.assertIn("opencode:" + MADE, record["cancel"]["reason"])
        notices = self.notices()
        self.assertEqual(len(notices), 2)  # the prompt's notice and the request's, once each
        self.new_round(2)
        pr.maintain(now=pr.time.time() + 30 * 86400)
        for ref in [prompt_ref] + [row["ref"] for row in self.rows() if row.get("request")]:
            self.assertEqual(session_shell.deliver_pending(ref, "opencode", None).get("reason"),
                             session_shell.FIRST_INPUT_CLOSED)
        self.assertFalse(self.injects())
        self.assertEqual(len(self.notices()), 2)

    def test_a_round_that_ended_unseen_still_closes_the_row(self):
        # The person typed a prompt and went `/new` again before any pass saw the session: the seat
        # is home, in a later round.
        self.window["empty"] = False
        _code, line = self.prompt("supervisor prompt")
        ref = REF.search(line)[1]
        self.new_round(2)
        self.window["empty"] = True
        self.assertEqual(session_shell.deliver_pending(ref, "opencode", None).get("reason"),
                         session_shell.FIRST_INPUT_CLOSED)
        self.assertFalse(self.injects())
        (notice,) = self.notices()
        self.assertIn("다음 홈 회차", notice["text"])

    def test_a_row_sealed_between_the_receipt_and_the_seats_session_is_closed(self):
        self.prompt("first look")
        self.assertEqual(self.receive(self.payloads[0]["text"]), 0)  # received; the seat is still '-'
        self.window["empty"] = False  # the window is busy with that first input
        _code, line = self.prompt("second")
        ref = REF.search(line)[1]
        self.made()
        self.window["empty"] = True
        self.assertEqual(session_shell.deliver_pending(ref, "opencode", None).get("reason"),
                         session_shell.FIRST_INPUT_CLOSED)
        self.assertIsNone(pm._read_pending(ref).get("bound_to"))
        self.assertEqual(len(self.injects()), 1)
        (notice,) = self.notices()
        # The window's own first input made that session: the notice says so, not that a person typed.
        self.assertIn("다른 첫 입력", notice["text"])
        self.assertNotIn("사람이 먼저", notice["text"])

    def test_the_runner_closes_the_rows_duty(self):
        self.window["empty"] = False
        _code, line = self.prompt("supervisor prompt")
        ref = REF.search(line)[1]
        row = pm._read_pending(ref)
        SCHEDULE(row, self.pane, pane=self.pane)
        store = peer.peer_obligations.ObligationStore()
        duty = store.get("message-" + ref)
        self.publish("opencode", sid=MADE)
        peer._resume_message_obligation(duty, store)
        self.assertEqual((store.get(duty["id"])["state"], store.get(duty["id"])["observation"]["reason"]),
                         ("cancelled", session_shell.FIRST_INPUT_CLOSED))
        self.assertEqual(len(self.notices()), 1)

    def duty(self, ref):
        SCHEDULE(pm._read_pending(ref), self.pane, pane=self.pane)  # the duty the send left
        store = peer.peer_obligations.ObligationStore()
        return store, store.get("message-" + ref)

    def test_an_earlier_rounds_held_row_is_not_bound_at_a_later_rounds_receipt(self):
        self.window["empty"] = False
        _code, line = self.prompt("round 0, held")
        held = REF.search(line)[1]
        self.publish("opencode", sid=MADE)  # the person's own prompt; no pass sees it
        self.new_round(2)
        self.window["empty"] = True
        _code, line = self.prompt("round 2, first")
        self.assertEqual(len(self.injects()), 1)
        self.publish("opencode", sid=AGAIN)
        self.assertEqual(self.receive(self.payloads[-1]["text"], AGAIN), 0)
        self.assertIsNone(pm._read_pending(held).get("bound_to"))
        self.assertNotIn(held, [item["ref"] for item in pm.pending_messages({"harness": "opencode", "session_id": AGAIN})])
        self.assertEqual(session_shell.deliver_pending(held, "opencode", None).get("reason"),
                         session_shell.FIRST_INPUT_CLOSED)
        self.assertEqual(len(self.injects()), 1)
        (notice,) = self.notices()
        self.assertIn("opencode:" + AGAIN, notice["text"])

    def test_a_mate_waits_while_its_rounds_first_input_is_in_flight(self):
        _code, line = self.prompt("first")
        first = REF.search(line)[1]
        self.window["empty"] = False
        _code, line = self.prompt("second")
        mate = REF.search(line)[1]
        self.assertEqual(pm._read_pending(first)["state"], "queued")
        self.made()  # the seat takes the session before the first input's receipt
        self.window["empty"] = True
        self.assertEqual(session_shell.deliver_pending(mate, "opencode", None).get("reason"),
                         session_shell.FIRST_INPUT_WAIT)
        self.assertFalse(pm._read_pending(mate).get("first_input_closed"))
        self.assertEqual(self.receive(self.payloads[0]["text"]), 0)
        self.assertEqual((pm._read_pending(mate).get("bound_to") or {}).get("session_id"), MADE)
        self.assertEqual(self.notices(), [])

    def test_a_told_closed_row_owes_no_delay_notice(self):
        self.window["empty"] = False
        _code, line = self.prompt("held")
        ref = REF.search(line)[1]
        self.publish("opencode", sid=MADE)
        self.assertEqual(session_shell.deliver_pending(ref, "opencode", None).get("reason"),
                         session_shell.FIRST_INPUT_CLOSED)
        row = pm._read_pending(ref)
        pm._save_pending(dict(row, created=row["created"] - 2 * 3600))  # long overdue
        self.assertIsNone(peer._ensure_sender_delay_notice_if_due(pm._read_pending(ref)))
        self.assertIsNone(peer.peer_obligations.ObligationStore().get("delay-" + ref))
        self.assertEqual(len(self.notices()), 1)

    def test_a_row_another_pass_holds_is_not_closed_and_its_duty_stays(self):
        self.window["empty"] = False
        _code, line = self.prompt("held")
        ref = REF.search(line)[1]
        store, duty = self.duty(ref)
        # Another pass reserved it just before this one looks (its claim is live).
        self.assertIsNotNone(pm.reserve_pending_first_input(ref, {"harness": "opencode", "pane_id": self.pane},
                                                            self.proof()))
        self.publish("opencode", sid=MADE)
        self.assertEqual(session_shell.deliver_pending(ref, "opencode", None).get("reason"),
                         "peer-delivery-already-claimed")
        self.assertFalse(pm._read_pending(ref).get("first_input_closed"))
        peer._resume_message_obligation(duty, store)
        self.assertNotEqual(store.get(duty["id"])["state"], "cancelled")
        self.assertEqual(self.notices(), [])

    def test_a_notice_that_did_not_go_is_recorded_and_tried_again(self):
        import peer_request
        self.window["empty"] = False
        _code, line = self.prompt("held")
        ref = REF.search(line)[1]
        store, duty = self.duty(ref)
        self.publish("opencode", sid=MADE)
        with mock.patch.object(peer_request, "send_notice", side_effect=OSError("disk")):
            self.assertEqual(session_shell.deliver_pending(ref, "opencode", None).get("reason"),
                             session_shell.FIRST_INPUT_CLOSED)
            row = pm._read_pending(ref)
            self.assertEqual(row["first_input_closed"]["notice"], "send-failed")
            self.assertFalse(row.get("sender_notice_at"))  # the delay notice is not shut by it
            peer._resume_message_obligation(duty, store)
            self.assertEqual((store.get(duty["id"])["state"], store.get(duty["id"])["observation"]["reason"]),
                             ("pending", "first-input-close-untold"))
        self.assertEqual(self.notices(), [])
        peer._resume_message_obligation(store.get(duty["id"]), store)
        self.assertEqual(store.get(duty["id"])["state"], "cancelled")
        row = pm._read_pending(ref)
        self.assertEqual((row["first_input_closed"]["notice"], bool(row.get("sender_notice_at"))), ("sent", True))
        self.assertEqual(len(self.notices()), 1)


class ReceivedAfterReminderClaimTest(_Home):
    """A window request received after its unbound reminder was claimed gets the ordinary clock."""

    def at(self, moment):
        import peer_request as pr
        return mock.patch.object(pr.time, "time", return_value=moment)

    def test_its_session_gets_three_days_one_reminder_and_two_more(self):
        import peer_request as pr
        day = 86400
        self.window["empty"] = False
        _code, line = self.request("please look")
        request_id = REQUEST.match(line)[1]
        since = pr.load(request_id)["updated"]
        with self.at(since + 3 * day + 1):
            pr.maintain(now=since + 3 * day + 1)  # unbound: the reminder is only claimed
        self.assertTrue(pr.load(request_id).get("reask"))
        (row,) = [item for item in self.rows() if item.get("request")]
        self.window["empty"] = True
        received = since + 3.5 * day
        with self.at(received):
            self.assertTrue(session_shell.deliver_pending(row["ref"], "opencode", None)["ok"])
            self.made()
            self.assertEqual(self.receive(self.payloads[0]["text"]), 0)
        record = pr.load(request_id)
        self.assertEqual((record["recipient"]["session_id"], record.get("reask")), (MADE, None))
        with self.at(since + 5 * day + 2):
            pr.maintain(now=since + 5 * day + 2)
        self.assertEqual(pr.load(request_id)["state"], "open")
        reminders = lambda: [item for item in self.rows() if (item.get("to") or {}).get("session_id") == MADE  # noqa: E731
                             and pr.ref_for(request_id, 1, "followup") in item.get("refs", [])]
        self.assertEqual(reminders(), [])
        with self.at(received + 3 * day + 1):
            pr.maintain(now=received + 3 * day + 1)
        self.assertEqual((pr.load(request_id)["state"], len(reminders())), ("open", 1))
        with self.at(received + 5 * day + 2):
            pr.maintain(now=received + 5 * day + 2)
        record = pr.load(request_id)
        self.assertEqual((record["state"], record["cancel"]["reason"]), ("cancelled", "만료: 되묻기 뒤에도 답 없음"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
