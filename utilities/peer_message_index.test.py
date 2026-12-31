#!/usr/bin/env python3
"""Recipient-index and Stop-header contracts for the peer-message Stop path.

The Stop hook must answer "what is pending for this exact session?" without
opening every retained row, and it must draw one pane header without listing
every live agent. These tests pin:

* index accuracy against the existing full scan (same rows, same order);
* a current index means a recipient-only scan, and the context hook's
  received-or-sent scan of one session, open only that session's own rows;
* every other call site (strict intent reuse, sender-only or mixed-session
  scans, full scans) keeps the existing full scan;
* partial, corrupt and stale indexes are never current;
* the one-shot write hook keeps an existing session index current (its
  received and sent lists), starts an uncertified one for a recipient that has
  none, and never refreshes one past a write it did not observe;
* a message boundary reads its session's list and no other row, however many
  writes the list has not seen; a row whose list write never ran reaches it
  after the runner's next rebuild, also past a row that cannot be read;
* a recorded move of a session lists for the new one only the rows that follow
  it (`MovedSessionBoundaryTest` in `peer_request.test.py` holds the arrivals);
* `retry_receiver_idle` reuses the caller's `may_report` answer and loads the
  steward module once;
* the real Stop hook reports the header with one `may_report` call, one
  `read_markers`, no `_projection_sessions`, and reaches the idle callback.
"""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
import contextlib
import fcntl
import importlib.util
import io
import json
import os
import re
import stat
import subprocess
import sys
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from tools import fixture_processes

WORKTREE = Path(__file__).resolve().parent.parent
_TOOLS = str(WORKTREE / "tools")
_UTILITIES = str(WORKTREE / "utilities")
for _path in (_TOOLS, _UTILITIES):
    if _path not in sys.path:
        sys.path.insert(0, _path)


def _load_peer_message():
    spec = importlib.util.spec_from_file_location(
        "peer_message_index_subject", WORKTREE / "utilities" / "peer-message.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


peer_message = _load_peer_message()

from fleet import herdr_projection  # noqa: E402
from fleet.collectors import steward  # noqa: E402


class _OpenMeter:
    """Count successful and refused opens issued inside one call."""

    def __init__(self):
        self.calls = 0
        self._os_open = None
        self._builtin_open = None

    def __enter__(self):
        import builtins
        self._os_open = os.open
        self._builtin_open = builtins.open

        def counting_os_open(*args, **kwargs):
            self.calls += 1
            return self._os_open(*args, **kwargs)

        def counting_open(*args, **kwargs):
            self.calls += 1
            return self._builtin_open(*args, **kwargs)

        os.open = counting_os_open
        builtins.open = counting_open
        return self

    def __exit__(self, *_exc):
        import builtins
        os.open = self._os_open
        builtins.open = self._builtin_open
        return False


class _PendingRowOpens:
    """Record every open of a ``pending/<ref>.json`` row inside one call."""

    def __init__(self):
        self.names = []
        self._os_open = None
        self._builtin_open = None

    def _note(self, path):
        try:
            path = Path(os.fsdecode(path))
        except TypeError:
            return  # A file descriptor, not a pending row path.
        if (path.parent.name == "pending" and path.parent.parent.name == "peer-messages"
                and re.fullmatch(r"[0-9a-f]{32}\.json", path.name)):
            self.names.append(path.name)

    def __enter__(self):
        import builtins
        self._os_open = os.open
        self._builtin_open = builtins.open

        def counting_os_open(path, *args, **kwargs):
            self._note(path)
            return self._os_open(path, *args, **kwargs)

        def counting_open(file, *args, **kwargs):
            self._note(file)
            return self._builtin_open(file, *args, **kwargs)

        os.open = counting_os_open
        builtins.open = counting_open
        return self

    def __exit__(self, *_exc):
        import builtins
        os.open = self._os_open
        builtins.open = self._builtin_open
        return False


class IndexTestCase(unittest.TestCase):
    sender = {"harness": "codex", "session_id": "index-sender"}
    recipient = {"harness": "codex", "session_id": "index-recipient"}
    other = {"harness": "claude", "session_id": "index-other"}

    def setUp(self):
        self._tmp = fixture_processes.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp_root = Path(self._tmp.name)
        state = self.tmp_root / "state"
        dispatch = state / "dispatch"
        dispatch.mkdir(parents=True)
        jobs = dispatch / "jobs.log"
        jobs.touch()
        self._old_environ = dict(os.environ)
        for key in tuple(os.environ):
            if (key.startswith(("AGENT_DISPATCH_", "AGENT_ARTIFACT_", "AGENT_RUNTIME_",
                                "AGENT_SESSION_", "AGENT_THREAD_", "HERDR_"))
                    or key in {"AGENT_HOME", "CLAUDE_HOME", "AGENT_SERVICE_CURRENT",
                               "HEARTING_SERVICE_CURRENT", "SERVICE_CURRENT"}):
                os.environ.pop(key, None)
        os.environ["AGENT_DISPATCH_JOBS"] = str(jobs)
        # The production layout keeps the peer ledger and dispatch registry in
        # the same canonical root; the split-root case has its own test below.
        os.environ["AGENT_PEER_LEDGER_ROOT"] = str(dispatch)
        os.environ["HOME"] = str(self.tmp_root / "home")
        os.environ["XDG_STATE_HOME"] = str(state)
        os.environ["XDG_CONFIG_HOME"] = str(self.tmp_root / "xdg-config")
        os.environ["XDG_DATA_HOME"] = str(self.tmp_root / "xdg-data")
        os.environ["HARNESS_STATE_ROOT"] = str(self.tmp_root / "harness-state")
        os.environ["HARNESS_DATA_ROOT"] = str(self.tmp_root / "harness-data")
        os.environ["AGENT_RUNTIME_ROOT"] = str(self.tmp_root / "runtime")
        os.environ["CODEX_HOME"] = str(self.tmp_root / "home" / ".codex")
        os.environ["CLAUDE_CONFIG_DIR"] = str(self.tmp_root / "home" / ".claude")
        os.environ.pop("AGENT_HOME", None)
        self.addCleanup(self._restore_environ)
        self.dispatch_root = dispatch

    def _restore_environ(self):
        os.environ.clear()
        os.environ.update(self._old_environ)

    # -- fixtures ---------------------------------------------------------
    def pending(self, body="index peer body", *, sender=None, recipient=None):
        return peer_message.prepare_peer_message(
            body, sender or self.sender, recipient or self.recipient, defer=True)

    def received_history(self, count, start=0):
        pending = peer_message._pending_dir()
        for index in range(start, start + count):
            ref = f"{index:032x}"
            path = pending / (ref + ".json")
            path.write_text(json.dumps({"schema_version": 1, "state": "received",
                                        "ref": ref}, sort_keys=True) + "\n",
                            encoding="utf-8")
            path.chmod(0o600)

    def index_path(self, recipient=None):
        recipient = recipient or self.recipient
        return peer_message.recipient_index_path(
            self.dispatch_root, recipient["harness"], recipient["session_id"])

    def certified(self, recipient=None, root=None):
        """Whether this session's index may stand in for the full scan."""
        recipient = recipient or self.recipient
        return peer_message.read_recipient_index(
            root or self.dispatch_root, recipient["harness"], recipient["session_id"]).complete

    def listed(self, recipient=None):
        """The refs a message boundary reads for this session."""
        recipient = recipient or self.recipient
        return [entry["ref"] for entry in peer_message.read_recipient_index(
            self.dispatch_root, recipient["harness"], recipient["session_id"], candidates=True)]

    def scan(self, **kwargs):
        return list(peer_message.pending_messages(kwargs.pop("recipient", self.recipient)))


class RecipientIndexTest(IndexTestCase):
    def test_rebuild_publishes_the_exact_rows_the_full_scan_returns(self):
        _text, first = self.pending("first")
        _text, second = self.pending("second")
        self.received_history(30)
        self.assertFalse(self.certified())
        full = peer_message.pending_messages(self.recipient)
        self.assertEqual([row["ref"] for row in full], sorted([first, second]))

        result = peer_message.rebuild_recipient_index(self.dispatch_root, time_budget_s=5.0)
        self.assertTrue(result["complete"])
        self.assertEqual(result["recipients"], 1)
        self.assertEqual(result["rows"], 2)

        payload = json.loads(self.index_path().read_text(encoding="utf-8"))
        self.assertEqual(payload["schema"], peer_message._RECIPIENT_INDEX_SCHEMA)
        self.assertEqual(payload["harness"], self.recipient["harness"])
        self.assertEqual(payload["session_id"], self.recipient["session_id"])
        self.assertIs(payload["complete"], True)
        self.assertEqual(payload["file_count"], 32)
        self.assertEqual([row["ref"] for row in payload["rows"]], sorted([first, second]))
        self.assertEqual([row["state"] for row in payload["rows"]], ["pending", "pending"])

        indexed = peer_message.read_recipient_index(
            self.dispatch_root, self.recipient["harness"], self.recipient["session_id"])
        self.assertIsInstance(indexed, list)
        self.assertTrue(indexed.complete)
        self.assertEqual([row["ref"] for row in peer_message.pending_messages(self.recipient)],
                         [row["ref"] for row in full])

    def test_only_recipient_only_non_strict_scan_opens_the_index(self):
        _text, ref = self.pending()
        self.received_history(240)
        with _OpenMeter() as full_meter:
            rows = peer_message.pending_messages(self.recipient)
        self.assertEqual([row["ref"] for row in rows], [ref])
        self.assertGreaterEqual(full_meter.calls, 240)

        with _OpenMeter() as warm_meter:
            rows = peer_message.pending_messages(self.recipient)
        self.assertEqual([row["ref"] for row in rows], [ref])
        # The index, the named row, its transfer record and the directory scan.
        self.assertLessEqual(warm_meter.calls, 15, warm_meter.calls)

    def test_current_index_never_hides_a_temporary_read_failure(self):
        _text, ref = self.pending()
        self.assertEqual([row["ref"] for row in peer_message.pending_messages(self.recipient)],
                         [ref])
        self.assertTrue(self.index_path().exists())
        with mock.patch.object(peer_message, "_read_transfer_record",
                               side_effect=OSError(5, "temporary")):
            self.assertEqual(peer_message.pending_messages(self.recipient), [])
        self.assertEqual([row["ref"] for row in peer_message.pending_messages(self.recipient)],
                         [ref])

    def test_stale_corrupt_and_partial_indexes_fall_back_to_the_full_scan(self):
        _text, ref = self.pending()
        peer_message.rebuild_recipient_index(self.dispatch_root, time_budget_s=5.0)
        self.assertTrue(peer_message.read_recipient_index(
            self.dispatch_root, "codex", "index-recipient").complete)

        # A row that appeared without the write hook stales the recorded name set.
        extra = peer_message._pending_dir() / ("e" * 32 + ".json")
        extra.write_text(json.dumps({"schema_version": 1, "state": "received",
                                     "ref": "e" * 32}) + "\n", encoding="utf-8")
        extra.chmod(0o600)
        self.assertFalse(peer_message.read_recipient_index(
            self.dispatch_root, "codex", "index-recipient").complete)
        self.assertEqual([row["ref"] for row in peer_message.pending_messages(self.recipient)],
                         [ref])
        self.assertTrue(peer_message.read_recipient_index(
            self.dispatch_root, "codex", "index-recipient").complete)

        # Corrupt bytes are not current.
        self.index_path().write_text("{not-json", encoding="utf-8")
        self.assertFalse(peer_message.read_recipient_index(
            self.dispatch_root, "codex", "index-recipient").complete)
        self.assertEqual([row["ref"] for row in peer_message.pending_messages(self.recipient)],
                         [ref])

        # A partial publication is explicitly not current.
        payload = json.loads(self.index_path().read_text(encoding="utf-8"))
        payload["complete"] = False
        self.index_path().write_text(json.dumps(payload), encoding="utf-8")
        self.assertFalse(peer_message.read_recipient_index(
            self.dispatch_root, "codex", "index-recipient").complete)
        self.assertEqual([row["ref"] for row in peer_message.pending_messages(self.recipient)],
                         [ref])

        # A changed row mtime stales the index even when the name set is unchanged.
        row_path = peer_message._pending_path(ref)
        later = row_path.stat().st_mtime_ns + 1
        os.utime(row_path, ns=(later, later))
        self.assertFalse(peer_message.read_recipient_index(
            self.dispatch_root, "codex", "index-recipient").complete)
        self.assertEqual([row["ref"] for row in peer_message.pending_messages(self.recipient)],
                         [ref])

    def test_existing_index_is_updated_by_the_single_write_hook(self):
        _text, first = self.pending("first")
        peer_message.rebuild_recipient_index(self.dispatch_root, time_budget_s=5.0)
        self.assertEqual([row["ref"] for row in peer_message.read_recipient_index(
            self.dispatch_root, "codex", "index-recipient")], [first])

        _text, second = self.pending("second")
        indexed = peer_message.read_recipient_index(
            self.dispatch_root, "codex", "index-recipient")
        self.assertTrue(indexed.complete)
        self.assertEqual([row["ref"] for row in indexed], sorted([first, second]))

        row = peer_message._read_pending(second)
        peer_message._save_pending(dict(row, state="received"))
        indexed = peer_message.read_recipient_index(
            self.dispatch_root, "codex", "index-recipient")
        self.assertTrue(indexed.complete)
        self.assertEqual([row["ref"] for row in indexed], [first])
        self.assertEqual([row["ref"] for row in peer_message.pending_messages(self.recipient)],
                         [first])

    def test_a_write_starts_an_uncertified_list_for_both_of_its_sessions(self):
        _text, ref = self.pending()
        self.assertFalse(self.certified())
        self.assertFalse(self.certified(self.sender))
        self.assertEqual(self.listed(), [ref])
        self.assertEqual([entry["ref"] for entry in peer_message.read_recipient_index(
            self.dispatch_root, "codex", "index-sender", sent=True, candidates=True).sent], [ref])
        peer_message._save_pending(dict(peer_message._read_pending(ref), state="received"))
        self.assertEqual(self.listed(), [])

    def test_implicit_publish_never_leaves_the_pending_rows_tree(self):
        peer_root = self.tmp_root / "split-peer"
        other_dispatch = self.tmp_root / "other-dispatch"
        other_dispatch.mkdir()
        with mock.patch.dict(os.environ, {"AGENT_PEER_LEDGER_ROOT": str(peer_root),
                                          "AGENT_DISPATCH_JOBS":
                                              str(other_dispatch / "jobs.log")}):
            _text, ref = self.pending()
            self.assertEqual([row["ref"] for row in peer_message.pending_messages(
                self.recipient)], [ref])
            published = peer_message.recipient_index_path(
                peer_root, "codex", "index-recipient")
            self.assertTrue(published.exists())
            self.assertFalse((other_dispatch / "peer-messages" / "index").exists())
            self.assertTrue(peer_message.read_recipient_index(
                peer_root, "codex", "index-recipient").complete)

    def test_other_recipients_keep_their_own_rows(self):
        _text, mine = self.pending("mine")
        _text, theirs = self.pending("theirs", recipient=self.other)
        peer_message.rebuild_recipient_index(self.dispatch_root, time_budget_s=5.0)
        self.assertEqual([row["ref"] for row in peer_message.pending_messages(self.recipient)],
                         [mine])
        self.assertEqual([row["ref"] for row in peer_message.pending_messages(self.other)],
                         [theirs])
        self.assertEqual(peer_message.read_recipient_index(
            self.dispatch_root, "claude", "not-indexed").complete, False)
        self.assertEqual(peer_message.read_recipient_index(
            self.dispatch_root, "codex", "index-recipient").complete, True)

    def test_rebuild_honors_the_explicit_root_the_runner_observed(self):
        peer_root = self.tmp_root / "split-peer-runner"
        explicit = self.tmp_root / "explicit-root"
        explicit.mkdir()
        with mock.patch.dict(os.environ, {"AGENT_PEER_LEDGER_ROOT": str(peer_root)}):
            _text, _ref = self.pending()
            result = peer_message.rebuild_recipient_index(explicit, time_budget_s=5.0)
            self.assertTrue(result["complete"])
            published = (explicit / "peer-messages" / "index" / "codex"
                         / "index-recipient.json")
            self.assertTrue(published.exists())
            # The rows' own tree holds only the list the write started there.
            self.assertFalse(self.certified(root=peer_root))
            self.assertTrue(self.certified(root=explicit))

    def test_a_new_row_for_another_recipient_retires_a_bound_index(self):
        _text, mine = self.pending("mine")
        peer_message.rebuild_recipient_index(self.dispatch_root, time_budget_s=5.0)
        self.assertTrue(peer_message.read_recipient_index(
            self.dispatch_root, "codex", "index-recipient").complete)
        _text, theirs = self.pending("theirs", recipient=self.other)
        # The name set grew in a way this recipient's index did not observe.
        self.assertFalse(peer_message.read_recipient_index(
            self.dispatch_root, "codex", "index-recipient").complete)
        self.assertEqual([row["ref"] for row in peer_message.pending_messages(self.recipient)],
                         [mine])
        self.assertTrue(peer_message.read_recipient_index(
            self.dispatch_root, "codex", "index-recipient").complete)

    def test_budget_and_unreadable_rows_certify_nothing(self):
        _text, _ref = self.pending()
        result = peer_message.rebuild_recipient_index(self.dispatch_root, time_budget_s=0.0)
        self.assertFalse(result["complete"])
        self.assertFalse(self.certified())

        if os.geteuid() != 0:
            locked = peer_message._pending_dir() / ("a" * 32 + ".json")
            locked.write_text("{}", encoding="utf-8")
            locked.chmod(0)
            try:
                result = peer_message.rebuild_recipient_index(self.dispatch_root,
                                                              time_budget_s=5.0)
                self.assertFalse(result["complete"])
                self.assertFalse(self.certified())
            finally:
                locked.chmod(0o600)

    def _pause_rebuild_after_first_row(self):
        elapsed = 0.0
        raw_read = peer_message._raw_pending_row

        def read(path):
            nonlocal elapsed
            elapsed += 1.1
            return raw_read(path)

        clock = SimpleNamespace(**{**vars(time), "monotonic": lambda: elapsed})
        with mock.patch.object(peer_message, "_raw_pending_row", read), \
                mock.patch.object(peer_message, "time", clock):
            first = peer_message.rebuild_recipient_index(self.dispatch_root)
        self.assertFalse(first["complete"])
        self.assertEqual(first["scanned"], 1)
        return first["resume"]

    def test_a_new_name_behind_the_cursor_does_not_make_the_snapshot_current(self):
        self.received_history(1, start=1)
        with mock.patch.object(peer_message.secrets, "token_hex", return_value="f" * 32):
            _, original = self.pending(recipient=self.other)
        resume = self._pause_rebuild_after_first_row()
        with mock.patch.object(peer_message.secrets, "token_hex", return_value="0" * 32), \
                mock.patch.object(peer_message, "_update_recipient_index"):
            _, added = self.pending("added behind the cursor", recipient=self.other)

        observed = peer_message.rebuild_recipient_index(self.dispatch_root, resume=resume)
        self.assertEqual(observed["scanned"], 2)
        self.assertFalse(observed["complete"])
        self.assertNotIn("resume", observed)
        session = self.dispatch_root, self.other["harness"], self.other["session_id"]
        self.assertFalse(peer_message.read_recipient_index(*session).complete)
        self.assertEqual([entry["ref"] for entry in
                          peer_message.read_recipient_index(*session, candidates=True)], [original])

        self.assertTrue(peer_message.rebuild_recipient_index(self.dispatch_root)["complete"])
        self.assertEqual([entry["ref"] for entry in peer_message.read_recipient_index(*session)],
                         [added, original])

    def test_a_write_between_slices_cannot_certify_the_old_observation(self):
        with mock.patch.object(peer_message.secrets, "token_hex", return_value="0" * 32):
            _, bound = peer_message.prepare_peer_message(
                "addressed by name", self.other, {"name": "fixture-name"}, defer=True)
        self.pending()
        resume = self._pause_rebuild_after_first_row()
        self.assertIsNotNone(peer_message.bind_unresolved_pending_recipient(bound, self.recipient))

        peer_message.rebuild_recipient_index(self.dispatch_root, resume=resume)
        self.assertFalse(self.certified())
        self.assertIn(bound, self.listed())
        self.assertIn(bound, [row["ref"] for row in self.scan()])


class CallSitePinTest(IndexTestCase):
    def test_sender_only_and_mixed_session_scans_keep_reading_every_row(self):
        _text, _ref = self.pending()
        self.received_history(120)
        peer_message.rebuild_recipient_index(self.dispatch_root, time_budget_s=5.0)
        with _OpenMeter() as meter:
            list(peer_message._pending_rows(recipient=self.recipient, sender=self.other))
        self.assertGreaterEqual(meter.calls, 120)
        with _OpenMeter() as meter:
            list(peer_message._pending_rows(sender=self.recipient))
        self.assertGreaterEqual(meter.calls, 120)
        # One session's own received-or-sent read (the context hook's) is indexed.
        with _OpenMeter() as meter:
            list(peer_message._pending_rows(recipient=self.recipient, sender=self.recipient))
        self.assertLess(meter.calls, 30, meter.calls)

    def test_strict_scan_keeps_raising_instead_of_using_the_index(self):
        _text, _ref = self.pending()
        peer_message.rebuild_recipient_index(self.dispatch_root, time_budget_s=5.0)
        if os.geteuid() == 0:
            self.skipTest("permission denial needs an unprivileged user")
        blocked = peer_message._pending_dir() / ("b" * 32 + ".json")
        blocked.write_text("{}", encoding="utf-8")
        blocked.chmod(0)
        try:
            with self.assertRaises(OSError):
                list(peer_message._pending_rows(recipient=self.recipient, strict=True))
            # The ordinary (non-strict) recipient read stays soft and indexed.
            self.assertEqual(len(peer_message.pending_messages(self.recipient)), 1)
        finally:
            blocked.chmod(0o600)

    def test_idle_callback_still_receives_pending_messages_unchanged(self):
        _text, ref = self.pending()
        full = peer_message.pending_messages(self.recipient)
        peer_message.rebuild_recipient_index(self.dispatch_root, time_budget_s=5.0)
        indexed = peer_message.pending_messages(self.recipient)
        self.assertEqual([row["ref"] for row in indexed], [row["ref"] for row in full])
        self.assertEqual(indexed, full)

    def test_retry_receiver_idle_reuses_the_given_permission(self):
        # The callback runs only for a booked tidy continuation of this harness.
        import session_tidy_clear
        clear = self.tmp_root / "tidy-clear"
        clear.mkdir()
        (clear / "seat-pin.json").write_text("{}", encoding="utf-8")
        booked = {"harness": "claude", "status": "cleared", "continued": {"state": "pending"}}
        with mock.patch.dict(os.environ, {"HERDR_PANE_ID": "w1:pPin"}), \
             mock.patch.object(session_tidy_clear, "clear_dir", return_value=clear), \
             mock.patch.object(session_tidy_clear, "read_reservation", return_value=booked), \
             mock.patch.object(peer_message, "_peer_steward_module") as loaded, \
             mock.patch("fleet.herdr_projection.may_report",
                        side_effect=AssertionError("must not re-walk identity")):
            claude = {"harness": "claude", "session_id": "idle-recipient"}
            peer_message.retry_receiver_idle(claude, permission=False)
            loaded.assert_not_called()
            peer_message.retry_receiver_idle(claude, permission=True)
            loaded.assert_called_once()
            self.assertEqual(loaded.return_value.receiver_idle.call_args.args[0], claude)


class RequestLineagePassTest(IndexTestCase):
    """One `pending` read follows every open request row through one lineage graph (12-14).

    A fresh session has no index, so its list reads every row carrying a `peer-request:` ref in
    full and follows each request's recipient. Each follow built the lineage graph again (on the
    account's state: 50 open rows x every session ledger, 3.1 s past the plugin's 1.5 s bound)."""

    def test_a_scan_of_its_own_observes_the_ledgers_as_often_for_twelve_rows_as_for_three(self):
        # A caller that brings no pass (a window's letters before it closes, a repeated send): each
        # open request row stated every ledger again, 88 times and 2 s on the account's state (12-30).
        import dispatch_seat_handover as handover
        counts, opened = [], 0
        for total in (3, 12):
            for index in range(opened, total):
                peer_message.prepare_peer_message(
                    f"open request {index}", self.sender,
                    {"harness": "claude", "session_id": f"request-recipient-{index}"},
                    defer=True, refs=[f"peer-request:rq-{index:06x}:1:request"])
            opened = total
            list(peer_message._pending_rows())      # settles the caches a first scan fills
            with mock.patch.object(handover, "_lineage_signature",
                                   wraps=handover._lineage_signature) as observed:
                self.assertEqual(len(list(peer_message._pending_rows())), total)
            counts.append(observed.call_count)
        self.assertEqual(counts[0], counts[1])

    def test_a_fresh_sessions_list_builds_the_lineage_graph_once(self):
        import dispatch_seat_handover as handover
        import peer_request
        opened = [peer_message.prepare_peer_message(
            f"open request {index}", self.sender,
            {"harness": "claude", "session_id": f"request-recipient-{index}"},
            defer=True, refs=[f"peer-request:rq-{index:06x}:1:request"])[1] for index in range(12)]
        _text, mine = self.pending("mine")
        fresh = {"harness": "opencode", "session_id": "ses_fresh_list"}
        builds, follows, observed = [], [], []
        real_build, real_follow = handover._build_lineage_graph, peer_request.follow
        real_observe = handover._lineage_signature

        def build(*args, **kwargs):
            builds.append(kwargs.get("read_context", args[0] if args else None))
            return real_build(*args, **kwargs)

        def follow(*args, **kwargs):
            follows.append(args[0])
            return real_follow(*args, **kwargs)

        def observe(*args, **kwargs):
            observed.append(args[0])
            return real_observe(*args, **kwargs)

        # The look at moved seats, kept a few seconds for the whole process, is not one of these reads:
        # on a slow machine it ran out between the sends above and them.
        with mock.patch.object(peer_message, "_MOVED_MEMO_SECONDS", 3600.0), \
             mock.patch.object(handover, "_build_lineage_graph", side_effect=build), \
             mock.patch.object(handover, "_lineage_signature", side_effect=observe), \
             mock.patch.object(peer_request, "follow", side_effect=follow):
            self.assertEqual(peer_message.pending_messages(fresh), [])
            self.assertEqual([row["ref"] for row in peer_message.pending_messages(self.recipient)], [mine])
        self.assertEqual(len(opened), 12)
        self.assertEqual(len(follows), 24, follows)  # every open request row is still followed
        self.assertEqual(len(builds), 2, builds)     # once per read, not once per row
        # The session ledgers are stated a fixed few times per read (the pass's observation and
        # the build's own), not again for each row.
        self.assertLessEqual(len(observed), 2 * 3, len(observed))

    def test_a_request_listing_reads_the_seat_ledgers_no_more_for_more_requests(self):
        """`peer-steward show` follows both ends of every request: one lineage observation
        answers them all (264 requests x ~1,370 ledgers took 16 s)."""
        import dispatch_seat_handover as handover
        import peer_request
        directory = handover._st().state_root() / "sessions"
        self.assertTrue(directory.is_relative_to(self.tmp_root), directory)
        directory.mkdir(parents=True, exist_ok=True)
        moved = dict(event="succession", source="tidy-clear", harness="codex", sid="new-seat",
                     **{"from": "old-seat"})
        (directory / "seat-moved.jsonl").write_text(json.dumps(moved) + "\n")
        (directory / "seat-other.jsonl").write_text(
            json.dumps(dict(event="start", harness="claude", sid="unrelated")) + "\n")
        old = {"harness": "codex", "session_id": "old-seat"}
        real_read = handover._observed_ledger_bytes
        requests, counts = [], []
        for total in (1, 12):
            while len(requests) < total:
                requests.append(peer_request.reserve(self.sender, old, title="open"))
            with mock.patch.object(handover, "_observed_ledger_bytes", side_effect=real_read) as reads:
                listed = peer_request.session_requests("codex", "new-seat")
            # The successor still inherits every one of them.
            self.assertEqual({record["id"] for record in listed["in"]}, set(requests))
            self.assertEqual(listed["out"], [])
            counts.append(reads.call_count)
        self.assertGreater(counts[0], 0, counts)
        self.assertEqual(counts[0], counts[1], counts)


class ContextHookIndexTest(IndexTestCase):
    """The per-tool-call context hook opens only the session's own rows."""

    target = {"harness": "opencode", "session_id": "context-target"}

    def unrelated(self, count, start):
        """Delivered history plus a few live rows between other sessions."""
        live = count // 20
        for index in range(start, start + live):
            self.pending(f"unrelated {index}", sender=self.other,
                         recipient={"harness": "codex", "session_id": f"far-{index}"})
        self.received_history(count - live, start=start)

    def target_index(self, **kwargs):
        return peer_message.read_recipient_index(
            self.dispatch_root, self.target["harness"], self.target["session_id"], **kwargs)

    def test_context_hook_opens_only_its_own_rows_however_many_others_exist(self):
        _text, inbound = self.pending("to the target", sender=self.other, recipient=self.target)
        _text, outbound = self.pending("from the target", sender=self.target,
                                       recipient=self.other)
        own = {inbound + ".json", outbound + ".json"}
        counts = []
        for start in (0, 1000):  # 200 unrelated rows, then twice as many
            self.unrelated(200, start)
            result = peer_message.rebuild_recipient_index(self.dispatch_root,
                                                          time_budget_s=60.0)
            self.assertTrue(result["complete"], result)
            out = io.StringIO()
            with _PendingRowOpens() as meter:
                peer_message.emit_peer_context(self.target, stream=out)
            self.assertEqual(out.getvalue(), "")
            foreign = set(meter.names) - own
            self.assertFalse(foreign, f"{len(meter.names)} row opens, {len(foreign)} foreign")
            counts.append(len(meter.names))
        self.assertLessEqual(counts[0], len(own) + 2, counts)
        self.assertEqual(counts[0], counts[1], counts)

    def test_hour_old_sender_notice_is_emitted_once_through_the_index(self):
        _text, outbound = self.pending("from the target", sender=self.target,
                                       recipient=self.other)
        self.unrelated(100, 0)
        peer_message.rebuild_recipient_index(self.dispatch_root, time_budget_s=60.0)
        with peer_message.pending_lock(outbound):
            row = peer_message._read_pending(outbound)
            peer_message._save_pending(dict(row, created=time.time() - 7200))
        # The write itself kept the sender list current: no full scan follows.
        self.assertEqual([entry["ref"] for entry in self.target_index(sent=True).sent],
                         [outbound])
        out = io.StringIO()
        with _PendingRowOpens() as meter:
            peer_message.emit_peer_context(self.target, stream=out)
        self.assertIn(outbound[:8], out.getvalue())
        self.assertIn("1시간 이상 전달 미확인", out.getvalue())
        self.assertEqual(set(meter.names), {outbound + ".json"}, meter.names)
        self.assertTrue(self.target_index(sent=True).complete)
        again = io.StringIO()
        peer_message.emit_peer_context(self.target, stream=again)
        self.assertEqual(again.getvalue(), "")

    def test_only_an_earlier_releases_own_watch_notice_is_an_old_watch_notice(self):
        ref, letter = "peer-watch:" + "b" * 16, lambda to, refs: {"from": self.target, "to": to, "refs": refs}
        self.assertTrue(peer_message._old_watch_notice(letter(self.target, [ref])))
        for row in (letter(self.other, [ref]), letter(self.target, ["peer-watch:"]), letter(self.target, []),
                    {"from": {}, "to": {}, "refs": [ref]}):
            self.assertFalse(peer_message._old_watch_notice(row), row)

    def test_hour_old_notice_of_an_earlier_releases_watch_gets_no_sender_warning(self):
        _text, own = peer_message.prepare_peer_message(
            "[peer-steward] watch receipt", self.target, self.target, defer=True, refs=["peer-watch:" + "b" * 16])
        peer_message.rebuild_recipient_index(self.dispatch_root, time_budget_s=60.0)
        with peer_message.pending_lock(own):
            peer_message._save_pending(dict(peer_message._read_pending(own), created=time.time() - 7200))
        for _again in range(2):
            out = io.StringIO()
            peer_message.emit_peer_context(self.target, stream=out)
            self.assertEqual(out.getvalue(), "")
        after = peer_message._read_pending(own)
        self.assertEqual((after["state"], after.get("sender_notice_at")), ("pending", None))

    def test_indexed_read_returns_the_full_scans_rows_in_its_order(self):
        _text, inbound = self.pending("in", sender=self.other, recipient=self.target)
        _text, outbound = self.pending("out", sender=self.target, recipient=self.other)
        _text, own = self.pending("self", sender=self.target, recipient=self.target)
        self.unrelated(40, 0)
        with mock.patch.object(peer_message, "_indexed_pending_rows", return_value=None):
            full = list(peer_message._pending_rows(recipient=self.target, sender=self.target))
        self.assertTrue(self.target_index(sent=True).complete)
        with _PendingRowOpens() as meter:
            indexed = list(peer_message._pending_rows(recipient=self.target, sender=self.target))
        self.assertEqual(sorted(row["ref"] for row in full), sorted([inbound, outbound, own]))
        self.assertEqual(indexed, full)
        self.assertLessEqual(set(meter.names), {ref + ".json" for ref in (inbound, outbound, own)})

    def _bind_during_publish(self, publish):
        """RV-HOOK-LATENCY-1201: another process binds a row to the target after
        the pass read it unbound and before that pass publishes the target's index."""
        _text, bound = peer_message.prepare_peer_message(
            "addressed by name", self.other, {"name": "race-name"}, defer=True)
        original = peer_message._publish_recipient_index
        fired = []

        def racing(pending, recipient, *args, **kwargs):
            if not fired and recipient.get("session_id") == self.target["session_id"]:
                fired.append(peer_message.bind_unresolved_pending_recipient(
                    bound, dict(self.target)))
            return original(pending, recipient, *args, **kwargs)

        with mock.patch.object(peer_message, "_publish_recipient_index", racing):
            publish()
        self.assertTrue(fired and fired[0], fired)
        return bound

    def _assert_bound_row_is_seen(self, bound):
        indexed = self.target_index(sent=True)
        if indexed.complete:
            self.assertIn(bound, [entry["ref"] for entry in indexed])
        hook = [row["ref"] for row in peer_message._pending_rows(
            recipient=self.target, sender=self.target)]
        stop = [row["ref"] for row in peer_message.pending_messages(self.target)]
        self.assertIn(bound, hook)
        self.assertIn(bound, stop)

    def test_a_row_bound_during_a_full_scan_is_not_hidden_by_its_publish(self):
        self.pending("unrelated", sender=self.other,
                     recipient={"harness": "codex", "session_id": "far-away"})
        bound = self._bind_during_publish(lambda: list(peer_message._pending_rows(
            recipient=self.target, sender=self.target)))
        self._assert_bound_row_is_seen(bound)

    def test_a_row_bound_during_the_runner_rebuild_is_not_hidden_by_its_publish(self):
        self.pending("to the target", sender=self.other, recipient=self.target)
        bound = self._bind_during_publish(lambda: peer_message.rebuild_recipient_index(
            self.dispatch_root, time_budget_s=60.0))
        self._assert_bound_row_is_seen(bound)

    def test_an_index_without_a_sender_list_falls_back_and_is_republished(self):
        _text, outbound = self.pending("from the target", sender=self.target,
                                       recipient=self.other)
        peer_message.rebuild_recipient_index(self.dispatch_root, time_budget_s=60.0)
        path = peer_message.recipient_index_path(
            self.dispatch_root, self.target["harness"], self.target["session_id"])
        payload = json.loads(path.read_text(encoding="utf-8"))
        payload.pop("sent")  # As an older writer publishes it.
        path.write_text(json.dumps(payload), encoding="utf-8")
        self.assertTrue(self.target_index().complete)
        self.assertFalse(self.target_index(sent=True).complete)
        rows = list(peer_message._pending_rows(recipient=self.target, sender=self.target))
        self.assertEqual([row["ref"] for row in rows], [outbound])
        self.assertEqual([entry["ref"] for entry in self.target_index(sent=True).sent],
                         [outbound])

    def test_a_transition_after_an_unobserved_write_retires_the_sender_list_too(self):
        _text, first = self.pending("first")
        peer_message.rebuild_recipient_index(self.dispatch_root, time_budget_s=60.0)
        self.assertTrue(peer_message.read_recipient_index(
            self.dispatch_root, "codex", "index-sender", sent=True).complete)
        # A writer that keeps no index (an older release) adds a second row.
        with mock.patch.object(peer_message, "_update_recipient_index"):
            _text, second = self.pending("second")
        with peer_message.pending_lock(first):
            row = peer_message._read_pending(first)
            peer_message._save_pending(dict(row, state="queued"))
        self.assertFalse(peer_message.read_recipient_index(
            self.dispatch_root, "codex", "index-sender", sent=True).complete)
        rows = list(peer_message._pending_rows(recipient=self.sender, sender=self.sender))
        self.assertEqual(sorted(row["ref"] for row in rows), sorted([first, second]))


class BusyClaudeHookTest(IndexTestCase):
    target = {"harness": "claude", "session_id": "busy-claude-target"}

    def test_busy_hook_uses_oldest_indexed_peers_during_unrelated_writes(self):
        refs = sorted((self.pending(f"indexed peer {i}", recipient=self.target)[1] for i in range(3)),
                      reverse=True)
        now = time.time()
        for i, ref in enumerate(refs):
            peer_message._save_pending(dict(peer_message._read_pending(ref), created=now - 120 + i))
        self.received_history(2300)
        self.assertTrue(peer_message.rebuild_recipient_index(self.dispatch_root, time_budget_s=30)["complete"])
        raw_read = peer_message._raw_pending_row
        read = peer_message._read_pending
        elapsed = 0.0

        def slow_history(path):
            nonlocal elapsed
            elapsed += 0.20
            return raw_read(path)

        def read_candidate(*args, **kwargs):
            nonlocal elapsed
            elapsed += 0.02
            return read(*args, **kwargs)

        clock = SimpleNamespace(**{**vars(time), "monotonic": lambda: elapsed})
        timings = []
        for i, ref in enumerate(refs):
            self.received_history(20, start=3000 + 20 * i)
            self.pending(f"unrelated pending {i}", sender=self.other,
                         recipient={"harness": "codex", "session_id": f"unrelated-{i}"})
            # This receiver's next write must preserve its known refs too.
            newer = self.pending(f"new arrival {i}", recipient=self.target)[1]
            start = time.perf_counter()
            elapsed = 0.0
            with mock.patch.object(peer_message, "_raw_pending_row", side_effect=slow_history) as scan, \
                    mock.patch.object(peer_message, "_read_pending", side_effect=read_candidate), \
                    mock.patch.object(peer_message, "time", clock):
                shown = peer_message.emit_peer_context(
                    self.target, "PostToolUse", native_delivery=True, stream=io.StringIO(), deadline=0.9)
            timings.append(round(time.perf_counter() - start, 3))
            self.assertEqual([row["ref"] for row in shown or ()], [ref])
            self.assertEqual(read(ref)["state"], "received")
            self.assertEqual(read(newer)["state"], "pending")
            self.assertEqual(scan.call_count, 0)
            self.assertLess(elapsed, 0.9)
        print(f"busy Claude hook: 2300+ retained rows, 3 receipts, seconds per hook {timings}")

    def test_discovery_leaves_time_to_claim_and_flush_its_candidate(self):
        _, ref = self.pending("known just as discovery ends", recipient=self.target)
        row = peer_message._read_pending(ref)
        elapsed = 0.0

        def scan(*, deadline, **_):
            nonlocal elapsed
            yield row
            elapsed = deadline

        clock = SimpleNamespace(**{**vars(time), "monotonic": lambda: elapsed})
        out = io.StringIO()
        with mock.patch.object(peer_message, "_pending_rows", scan), mock.patch.object(peer_message, "time", clock):
            shown = peer_message.emit_peer_context(self.target, "PostToolUse", native_delivery=True,
                                                   stream=out, deadline=2.5)
        self.assertEqual([entry["ref"] for entry in shown or ()], [ref])
        self.assertIn("known just as discovery ends", out.getvalue())
        self.assertEqual(peer_message._read_pending(ref)["state"], "received")

    def test_hook_finds_rebound_rows_and_a_row_missing_from_the_list_waits_for_the_rebuild(self):
        _, first = self.pending("already indexed", recipient=self.target)
        self.assertTrue(peer_message.rebuild_recipient_index(self.dispatch_root, time_budget_s=5)["complete"])
        _, rebound = peer_message.prepare_peer_message(
            "addressed by name", self.sender, {"name": "busy-claude"}, defer=True)
        self.assertIsNotNone(peer_message.bind_unresolved_pending_recipient(rebound, self.target))

        shown = peer_message.emit_peer_context(self.target, "PostToolUse", native_delivery=True, stream=io.StringIO())
        self.assertEqual([entry["ref"] for entry in shown], [first, rebound])
        with mock.patch.object(peer_message, "_update_recipient_index"):
            _, unindexed = self.pending("saved before the index could update", recipient=self.target)
        self.assertIsNone(peer_message.emit_peer_context(
            self.target, "PostToolUse", native_delivery=True, stream=io.StringIO()))
        self.assertTrue(peer_message.rebuild_recipient_index(self.dispatch_root, time_budget_s=30)["complete"])
        shown = peer_message.emit_peer_context(self.target, "PostToolUse", native_delivery=True, stream=io.StringIO())
        self.assertEqual([entry["ref"] for entry in shown], [unindexed])
        self.assertEqual(peer_message._read_pending(unindexed)["state"], "received")

    def test_a_new_send_indexes_a_predecessor_whose_index_write_was_interrupted(self):
        _, known = self.pending("already indexed", recipient=self.target)
        with mock.patch.object(peer_message, "_update_recipient_index"):
            _, earlier = self.pending("not yet indexed", recipient=self.target)
        _, fresh = self.pending("new report", recipient=self.target)
        indexed = peer_message.read_recipient_index(
            self.dispatch_root, "claude", self.target["session_id"], candidates=True)
        self.assertEqual({entry["ref"] for entry in indexed}, {known, earlier, fresh})
        shown = peer_message.emit_peer_context(
            self.target, "PostToolUse", native_delivery=True, stream=io.StringIO())
        self.assertEqual([row["ref"] for row in shown], [known, earlier, fresh])

    def test_an_expired_write_hint_cannot_hide_a_released_predecessor(self):
        _, first = self.pending("retryable predecessor", recipient=self.target)
        _, second = self.pending("new report", recipient=self.target)
        row = peer_message._read_pending(first)
        peer_message._save_pending(dict(row, state="unverified", receipt="session-shell-inflight",
                                        handed_over_at=time.time() - 120, rpc_claim={
                                            "pid": 999_999_999, "start": "1", "recipient": self.target}))
        with mock.patch.object(peer_message, "_update_recipient_index"):
            # The write was released, then its index update was interrupted.
            peer_message._save_pending(row)
        shown = peer_message.emit_peer_context(
            self.target, "PostToolUse", native_delivery=True, stream=io.StringIO())
        self.assertEqual([entry["ref"] for entry in shown], [first, second])


class SupervisorWindowBoundaryTest(IndexTestCase):
    """A window that keeps working takes a new message at its next tool boundary (12-24).

    The shape is a supervisor's: delay notices whose message has long arrived, many messages it
    sent to other windows, and one new message for it. None of 89 messages reached that window
    between its tools, although it ran 103 tools in 40 minutes: each boundary spent its whole
    budget on rows with nothing left to do, and the new message is the newest of them all."""

    target = {"harness": "claude", "session_id": "supervisor-window"}
    ENDED, SENT = 30, 50
    # What one step cost on that window's records: following another window's row to its session
    # without a shared reading, loading this module again for a duty store, one durable row write.
    FOLLOW_S, RELOAD_S, WRITE_S = 0.030, 0.048, 0.0005

    def setUp(self):
        super().setUp()
        import peer_obligations
        self.duties = peer_obligations.ObligationStore()

    def delay_notice(self, number, *, recipient=None):
        original = "%032x" % (0xde1a << 32 | number)
        return peer_message.prepare_peer_message(
            "[notice] Your peer message ref %s is still pending delivery." % original,
            self.sender, recipient or self.target, defer=True, receipt="sender-delay-notice",
            refs=["delay-notice:" + original, original])[1]

    def end_duty(self, ref, *, state="complete", reason="delay-original-settled"):
        """End the message's own delivery duty without a delivery, as the runner does."""
        row = peer_message._read_pending(ref)
        duty = self.duties.create("message-" + ref, "message", {"server": "default"}, {
            "ref": ref, "body_digest": row["body_sha256"], "refs": row["refs"],
            "from": row["from"], "to": row["to"]})
        self.duties.update_message_checkpoint(
            duty["id"], expected_revision=duty["revision"], state=state,
            delivery="not-required" if state == "complete" else "failed", cleanup="complete",
            observation={"ref": ref, "reason": reason})
        self.assertTrue(self.duties.message_delivery_terminal(row))

    def sent_away(self, number):
        """A request this window sent to another one: its receiver is read through the lineage."""
        return peer_message.prepare_peer_message(
            f"to another window {number}", self.target, {"harness": "claude", "session_id": f"window-{number}"},
            defer=True, refs=["peer-request:rq-%06x:1:request" % number])[1]

    def rebuild(self):
        self.assertTrue(peer_message.rebuild_recipient_index(self.dispatch_root, time_budget_s=60)["complete"])

    def supervisor_rows(self, recipient=None):
        """The rows end after the runner's last index pass: only a boundary can find that out."""
        ended = [self.delay_notice(number, recipient=recipient) for number in range(self.ENDED)]
        sent = [self.sent_away(number) for number in range(self.SENT)]
        self.rebuild()
        for ref in ended:
            self.end_duty(ref)
        return ended, sent, self.pending("the new message", recipient=recipient or self.target)[1]

    @contextlib.contextmanager
    def measured_costs(self):
        """Boundary time counted from the steps it takes, not from this machine's load."""
        import importlib.machinery
        import peer_request
        spent = SimpleNamespace(seconds=0.0)
        follow, save = peer_request.follow, peer_message._save_pending
        load = importlib.machinery.SourceFileLoader.exec_module

        def charged_follow(endpoint, *, read_context=None):
            spent.seconds += 0 if read_context is not None else self.FOLLOW_S
            return follow(endpoint, read_context=read_context)

        def charged_save(*args, **kwargs):
            spent.seconds += self.WRITE_S
            return save(*args, **kwargs)

        def charged_load(loader, module):
            spent.seconds += self.RELOAD_S if loader.path.endswith("peer-message.py") else 0
            return load(loader, module)

        clock = SimpleNamespace(**{**vars(time), "monotonic": lambda: spent.seconds})
        with mock.patch.object(peer_request, "follow", charged_follow), \
                mock.patch.object(peer_message, "_save_pending", charged_save), \
                mock.patch.object(importlib.machinery.SourceFileLoader, "exec_module", charged_load), \
                mock.patch.object(peer_message, "time", clock):
            yield spent

    def boundary(self, recipient=None, *, deadline=None):
        out = io.StringIO()
        shown = peer_message.emit_peer_context(recipient or self.target, "PostToolUse", native_delivery=True,
                                               stream=out, deadline=deadline)
        return [row["ref"] for row in shown or ()], out.getvalue()

    def ended_entries(self, recipient=None):
        recipient = recipient or self.target
        entries = json.loads(self.index_path(recipient).read_text(encoding="utf-8"))["rows"]
        return {entry["ref"] for entry in entries if entry.get("ended")}

    def test_one_tool_boundary_carries_a_new_message_past_ended_and_sent_rows(self):
        # Each boundary's own budget: the hook's, and the OpenCode plugin's `context` child's.
        for harness, budget in (("claude", 2.5), ("opencode", peer_message._CONTEXT_CLI_BUDGET_S)):
            with self.subTest(harness=harness):
                recipient = {"harness": harness, "session_id": harness + "-supervisor-window"}
                ended, _sent, new = self.supervisor_rows(recipient)
                before = {ref: peer_message._pending_path(ref).read_bytes() for ref in ended}
                with self.measured_costs() as spent:
                    shown, text = self.boundary(recipient, deadline=budget)
                print(f"supervisor window boundary ({harness}): {spent.seconds:.3f}s of its measured steps")
                self.assertEqual(shown, [new])
                self.assertIn("the new message", text)
                self.assertEqual(peer_message._read_pending(new)["receipt"], "exact-peer-ref")
                self.assertLess(spent.seconds, budget / 4)
                # An ended row is no receipt: it is passed by, never rewritten as received.
                self.assertEqual({ref: peer_message._pending_path(ref).read_bytes() for ref in ended}, before)
                for ref in ended:
                    self.duties._record_path("message-" + ref).unlink()
                    peer_message._pending_path(ref).unlink()

    def test_an_ended_row_leaves_the_candidates_once_a_boundary_has_passed_it(self):
        cases = [("claude", [self.target]), ("opencode", [{"harness": "opencode", "session_id": "oc-window"}]),
                 ("codex", [{"harness": "codex", "session_id": "cx-window"}])]
        for harness, (recipient,) in cases:
            with self.subTest(harness=harness):
                ended = {self.delay_notice(100 + number, recipient=recipient) for number in range(4)}
                self.rebuild()
                self.assertEqual(self.ended_entries(recipient), set())
                for ref in ended:
                    self.end_duty(ref)
                with mock.patch.object(peer_message, "deliver_pending_codex") as sent_to_codex:
                    self.assertEqual(self.boundary(recipient), ([], ""))
                    self.assertEqual(self.ended_entries(recipient), ended)
                    with _PendingRowOpens() as meter:
                        self.assertEqual(self.boundary(recipient), ([], ""))
                self.assertEqual(meter.names, [])
                sent_to_codex.assert_not_called()

    def test_the_runners_index_pass_marks_what_was_already_over(self):
        ended, sent = self.delay_notice(1), self.sent_away(1)
        own = self.delay_notice(2, recipient=self.sender)  # over for its recipient, sent by the same session
        for ref in (ended, own):
            self.end_duty(ref)
        live = self.pending("still wanted", recipient=self.target)[1]
        self.rebuild()
        self.assertEqual(self.ended_entries(), {ended})
        payload = json.loads(self.index_path(self.sender).read_text(encoding="utf-8"))
        self.assertEqual([entry["ref"] for entry in payload["rows"] if entry.get("ended")], [own])
        self.assertFalse(any(entry.get("ended") for entry in payload["sent"]), "the sender's list keeps its rows")
        with _PendingRowOpens() as meter:
            self.assertEqual(self.boundary()[0], [live])
        self.assertNotIn(ended + ".json", meter.names)
        self.assertIn(sent + ".json", meter.names)

    def test_a_row_written_after_its_mark_is_looked_at_again(self):
        for number, interrupted in enumerate((False, True)):
            with self.subTest(index_write_interrupted=interrupted):
                ref = self.delay_notice(number)
                self.end_duty(ref)
                self.assertEqual(self.boundary()[0], [])
                self.assertIn(ref, self.ended_entries())
                self.duties._record_path("message-" + ref).unlink()  # nothing says it is over any more
                guard = (mock.patch.object(peer_message, "_update_recipient_index") if interrupted
                         else contextlib.nullcontext())
                with guard, peer_message.pending_lock(ref):
                    peer_message._save_pending(dict(peer_message._read_pending(ref), receipt="written-again"))
                self.assertEqual(self.boundary()[0], [ref])

    def test_what_it_sent_is_read_after_the_claims_in_the_time_left(self):
        _ended, sent, new = self.supervisor_rows()
        late = sent[0]
        with peer_message.pending_lock(late):
            peer_message._save_pending(dict(peer_message._read_pending(late), created=time.time() - 7200))
        steps = []
        read, reserve = peer_message._read_pending, peer_message.reserve_pending_herdr

        def reading(ref, **kwargs):
            steps.extend(["sent"] if ref in sent else [])
            return read(ref, **kwargs)

        def reserving(*args, **kwargs):
            steps.append("claim")
            return reserve(*args, **kwargs)

        with mock.patch.object(peer_message, "_read_pending", reading), \
                mock.patch.object(peer_message, "reserve_pending_herdr", reserving):
            shown, text = self.boundary()
        self.assertEqual(shown, [new])
        self.assertEqual(steps[:2], ["claim", "sent"])
        self.assertEqual(steps.count("claim"), 1)
        self.assertIn(f"ref {late[:8]}", text)
        self.assertIn("1시간 이상 전달 미확인", text)

    def test_no_time_left_after_the_claims_keeps_the_late_notice_for_the_next_boundary(self):
        late = self.sent_away(1)
        with peer_message.pending_lock(late):
            peer_message._save_pending(dict(peer_message._read_pending(late), created=time.time() - 7200))
        new = self.pending("the new message", recipient=self.target)[1]
        self.rebuild()
        reserve = peer_message.reserve_pending_herdr
        with self.measured_costs() as spent:
            def slow_claim(*args, **kwargs):
                claimed = reserve(*args, **kwargs)
                spent.seconds = 2.5
                return claimed

            with mock.patch.object(peer_message, "reserve_pending_herdr", slow_claim):
                shown, text = self.boundary(deadline=2.5)
        self.assertEqual(shown, [new])
        self.assertNotIn("1시간 이상 전달 미확인", text)
        self.assertNotIn("sender_notice_at", peer_message._read_pending(late))
        self.assertIn(f"ref {late[:8]}", self.boundary()[1])

    def test_ended_rows_between_one_senders_messages_keep_their_order(self):
        first = self.pending("first", recipient=self.target)[1]
        for number in range(3):
            self.end_duty(self.delay_notice(number))
        second = self.pending("second", recipient=self.target)[1]
        self.assertEqual(self.boundary()[0], [first, second])
        self.assertEqual(self.boundary(), ([], ""))

    def test_a_message_cancelled_while_its_own_window_was_closed_waits_for_its_return(self):
        for harness in ("claude", "opencode"):
            with self.subTest(harness=harness):
                recipient = {"harness": harness, "session_id": "closed-window"}
                ref = self.pending("sent before the window closed", recipient=recipient)[1]
                row, identity = peer_message._read_pending(ref), {"server": "default", **recipient}
                duty = self.duties.create("message-" + ref, "message", identity, {
                    "ref": ref, "body_digest": row["body_sha256"], "from": row["from"], "to": row["to"]})
                with mock.patch.object(steward, "session_liveness", return_value="ended"), \
                        mock.patch("dispatch_seat_handover._chain_end", return_value=("closed-window", "self")):
                    self.duties.cancel_message_delivery(
                        duty["id"], expected_revision=duty["revision"], ref=ref, body_digest=row["body_sha256"],
                        identity=identity, message=row,
                        evidence={"kind": "recipient-session-ended", "lifetime": "ended", **identity})
                self.assertTrue(self.duties.message_delivery_terminal(row))
                self.rebuild()
                self.assertEqual(self.ended_entries(recipient), set())
                # A mark an earlier release left goes with the runner's next index pass.
                peer_message._mark_ended_entries(
                    recipient, {ref: peer_message._pending_path(ref).stat().st_mtime_ns})
                self.assertEqual(self.ended_entries(recipient), {ref})
                self.rebuild()
                self.assertEqual(self.ended_entries(recipient), set())
                self.assertEqual(self.boundary(recipient)[0], [ref])

    def test_ended_rows_hold_none_of_a_codex_callbacks_three_places(self):
        recipient = {"harness": "codex", "session_id": "cx-window"}
        for number in range(3):
            self.end_duty(self.delay_notice(number, recipient=recipient))
        withdrawn = [self.pending(f"withdrawn {number}", recipient=recipient)[1] for number in range(3)]
        # Its session had ended and was opened again: the queue still takes this one, as before.
        reopened = self.pending("cancelled while the session was closed", recipient=recipient)[1]
        self.end_duty(reopened, state="cancelled", reason="recipient-session-ended")
        new = self.pending("the new message", recipient=recipient)[1]
        with mock.patch.object(peer_message, "_request_withdrawn", lambda row: row["ref"] in withdrawn), \
                mock.patch.object(peer_message, "deliver_pending_codex") as deliver:
            peer_message.retry_pending_codex(recipient)
        self.assertEqual({call.args[0] for call in deliver.call_args_list}, {reopened, new})

    def test_a_duty_store_per_row_loads_this_module_once(self):
        import importlib.machinery
        import peer_obligations
        load, loaded = importlib.machinery.SourceFileLoader.exec_module, []

        def counted(loader, module):
            loaded.append(Path(loader.path).name)
            return load(loader, module)

        with mock.patch.dict(sys.modules), \
                mock.patch.object(importlib.machinery.SourceFileLoader, "exec_module", counted):
            sys.modules.pop("_peer_obligations_session_notice", None)
            roots = {peer_obligations.ObligationStore().state_root for _ in range(5)}
        self.assertEqual(roots, {self.dispatch_root.resolve()})
        self.assertEqual(loaded.count("peer-message.py"), 1)


class BoundaryReadsOnlyItsListTest(IndexTestCase):
    """A window with no new message reads no history at its boundaries (12-24).

    Any write anywhere made every window's index stale, and a boundary with nothing to hand over
    then opened every retained row until its time ran out, at each tool again."""

    HISTORY = 5000
    TOOL = {"native_delivery": True}

    def boundaries(self):
        """Each message boundary of the three harnesses, without its deadline so that only the
        rows it chooses to read bound it."""
        def emit(event, **keywords):
            def run(recipient):
                return [row["ref"] for row in peer_message.emit_peer_context(
                    recipient, event, stream=io.StringIO(), **keywords) or ()]
            return run

        def codex_prompt(recipient):
            with mock.patch.object(peer_message, "deliver_pending_codex") as deliver:
                peer_message.retry_pending_codex(recipient)
            return [call.args[0] for call in deliver.call_args_list]

        def opencode_idle(recipient):
            with mock.patch.object(sys, "stdout", io.StringIO()) as out:
                peer_message.cmd_pending(SimpleNamespace(
                    to_harness=recipient["harness"], to_session_id=recipient["session_id"]))
            return [row["ref"] for row in json.loads(out.getvalue())]

        def codex_tool(recipient):
            with mock.patch.object(peer_message, "deliver_pending_codex") as deliver:
                peer_message.emit_peer_context(recipient, "PostToolUse", stream=io.StringIO())
            return [call.args[0] for call in deliver.call_args_list]

        return (("claude", "tool", emit("PostToolUse", **self.TOOL)),
                ("claude", "prompt", emit("UserPromptSubmit", **self.TOOL)),
                ("opencode", "tool", emit("PostToolUse", **self.TOOL)),
                ("opencode", "idle", opencode_idle),
                ("codex", "tool", codex_tool),
                ("codex", "prompt", codex_prompt))

    def test_a_stale_or_missing_index_with_nothing_to_hand_over_opens_no_history(self):
        self.received_history(self.HISTORY)
        cases = []
        for harness, name, boundary in self.boundaries():
            # One window that has had a message, one that never got any.
            had = {"harness": harness, "session_id": f"{harness}-{name}-had"}
            _text, old = self.pending("already read", recipient=had)
            peer_message._save_pending(dict(peer_message._read_pending(old), state="received"))
            never = {"harness": harness, "session_id": f"{harness}-{name}-never"}
            cases.append((harness, name, boundary, had, never))
        self.assertTrue(peer_message.rebuild_recipient_index(self.dispatch_root, time_budget_s=120)["complete"])
        self.pending("to another window", recipient={"harness": "codex", "session_id": "elsewhere"})
        for harness, name, boundary, had, never in cases:
            for recipient in (had, never):
                with self.subTest(harness=harness, boundary=name, window=recipient["session_id"]):
                    self.assertFalse(self.certified(recipient))
                    with _PendingRowOpens() as opens:
                        self.assertEqual(boundary(recipient), [])
                    self.assertEqual(opens.names, [])

    def test_a_new_message_still_arrives_at_the_next_boundary(self):
        self.received_history(self.HISTORY)
        for harness, name, boundary in self.boundaries():
            with self.subTest(harness=harness, boundary=name):
                recipient = {"harness": harness, "session_id": f"{harness}-{name}-window"}
                _text, ref = self.pending("the new message", recipient=recipient)
                self.pending("to another window",
                             recipient={"harness": "codex", "session_id": f"after-{harness}-{name}"})
                with _PendingRowOpens() as opens:
                    self.assertEqual(boundary(recipient), [ref])
                self.assertEqual(set(opens.names), {ref + ".json"})

    def test_a_row_its_write_could_not_list_arrives_after_the_runners_rebuild(self):
        for harness, name, boundary in self.boundaries():
            with self.subTest(harness=harness, boundary=name):
                recipient = {"harness": harness, "session_id": f"{harness}-{name}-window"}
                with mock.patch.object(peer_message, "_update_recipient_index"):
                    _text, ref = self.pending("never listed", recipient=recipient)
                self.assertEqual(boundary(recipient), [])
                self.assertTrue(peer_message.rebuild_recipient_index(
                    self.dispatch_root, time_budget_s=120)["complete"])
                self.assertEqual(boundary(recipient), [ref])

    def test_a_window_written_to_during_the_rebuild_still_gets_the_missed_row(self):
        with mock.patch.object(peer_message.secrets, "token_hex", return_value="0" * 32), \
                mock.patch.object(peer_message, "_update_recipient_index"):
            _text, missed = self.pending("never listed")
        with mock.patch.object(peer_message.secrets, "token_hex", return_value="1" * 32):
            _text, gone = self.pending("received during the walk")
        elapsed, raw_read = 0.0, peer_message._raw_pending_row

        def slow(path):
            nonlocal elapsed
            elapsed += 0.4  # the walk's slice ends after both rows were read
            return raw_read(path)

        self.received_history(1, start=1 << 100)
        clock = SimpleNamespace(**{**vars(time), "monotonic": lambda: elapsed})
        with mock.patch.object(peer_message, "_raw_pending_row", slow), \
                mock.patch.object(peer_message, "time", clock):
            first = peer_message.rebuild_recipient_index(self.dispatch_root, time_budget_s=0.7)
        self.assertEqual(first["scanned"], 2)
        peer_message._save_pending(dict(peer_message._read_pending(gone), state="received"))
        _text, later = self.pending("written during the walk")
        peer_message.rebuild_recipient_index(self.dispatch_root, resume=first["resume"])
        self.assertFalse(self.certified())
        self.assertEqual(sorted(self.listed()), sorted([missed, later]))

    def test_one_unreadable_row_does_not_hold_back_the_rows_the_rebuild_can_read(self):
        if os.geteuid() == 0:
            self.skipTest("root reads every file")
        locked = peer_message._pending_dir() / ("a" * 32 + ".json")
        for harness, name, boundary in self.boundaries():
            with self.subTest(harness=harness, boundary=name):
                recipient = {"harness": harness, "session_id": f"{harness}-{name}-window"}
                with mock.patch.object(peer_message, "_update_recipient_index"):
                    _text, ref = self.pending("never listed", recipient=recipient)
                locked.write_text("{}", encoding="utf-8")
                locked.chmod(0)
                try:
                    walk = peer_message.rebuild_recipient_index(self.dispatch_root, time_budget_s=120)
                    self.assertFalse(walk["complete"])
                    self.assertFalse(self.certified(recipient))
                    self.assertEqual(self.listed(recipient), [ref])
                    self.assertEqual(boundary(recipient), [ref])
                finally:
                    locked.chmod(0o600)
                    locked.unlink()

    def test_a_large_list_left_by_the_predecessor_costs_the_new_window_nothing(self):
        """A recorded move carries only the rows that follow the session; its plain messages stay
        with the id they name (the largest real list holds 456)."""
        import dispatch_seat_handover as handover
        import session_tidy as tidy

        old, new = ({"harness": "claude", "session_id": sid} for sid in ("big-window", "next-window"))
        _text, ref = peer_message.prepare_peer_message(
            "a question", self.sender, old, defer=True, refs=["peer-request:rq-000000:1:request"])
        _text, plain = self.pending("plain", recipient=old)
        row = peer_message._read_pending(plain)
        for number in range(1, 456):  # the same waiting message under further refs
            peer_message._save_pending(dict(row, ref=f"{(1 << 64) + number:032x}"))
        self.received_history(self.HISTORY)
        self.assertEqual(len(self.listed(old)), 457)
        self.assertIsNotNone(handover.record_retire_handover(
            old["session_id"], "claude", new["session_id"], "claude",
            successor_seat=tidy.Seat("pane", "next-seat")))
        self.assertEqual(self.listed(new), [ref])
        with _PendingRowOpens() as opens:
            shown = peer_message.emit_peer_context(new, "PostToolUse", native_delivery=True,
                                                   stream=io.StringIO())
        self.assertEqual([row["ref"] for row in shown], [ref])
        self.assertEqual(set(opens.names), {ref + ".json"})
        self.assertTrue(peer_message._pending_path(f"{(1 << 64) + 455:032x}").exists())

    def test_a_background_session_reads_what_its_window_was_still_addressed(self):
        window = {"harness": "claude", "session_id": "held-window"}
        held = {"harness": "claude", "session_id": "background-session"}
        self.received_history(self.HISTORY)
        _text, ref = self.pending("sent to the window", recipient=window)  # listed under the old id
        links = {"successor": {window["session_id"]: {"session_id": held["session_id"], "started_at": 0}},
                 "origin": {held["session_id"]: {"viewer_sid": window["session_id"]}}}
        with mock.patch.object(peer_message, "_parked_link",
                               side_effect=lambda key, sid: links[key].get(sid)), \
                _PendingRowOpens() as opens:
            shown = peer_message.emit_peer_context(
                held, "PostToolUse", native_delivery=True, stream=io.StringIO())
        self.assertEqual([row["ref"] for row in shown], [ref])
        self.assertEqual(set(opens.names), {ref + ".json"})

    def test_the_first_list_a_send_leaves_holds_what_names_another_session(self):
        """A background session's window, and the request that followed a seat: the send reads those too."""
        import dispatch_seat_handover as handover
        import session_tidy as tidy

        window, held, old, new = ({"harness": "claude", "session_id": sid} for sid in (
            "held-window", "background-session", "asked-window", "next-window"))
        _text, kept = self.pending("sent to the window", recipient=window)
        _text, asked = peer_message.prepare_peer_message(
            "a question", self.sender, old, defer=True, refs=["peer-request:rq-000000:1:request"])
        self.assertIsNotNone(handover.record_retire_handover(
            old["session_id"], "claude", new["session_id"], "claude", successor_seat=tidy.Seat("pane", "next-seat")))
        links = {"successor": {window["session_id"]: {"session_id": held["session_id"], "started_at": 0}},
                 "origin": {held["session_id"]: {"viewer_sid": window["session_id"]}}}
        with mock.patch.object(peer_message, "_parked_link", side_effect=lambda key, sid: links[key].get(sid)):
            for receiver, earlier in ((held, kept), (new, asked)):
                self.index_path(receiver).unlink(missing_ok=True)
                _text, sent = self.pending("another letter", recipient=receiver)
                self.assertEqual(set(self.listed(receiver)), {earlier, sent})


class BoundedScanTest(IndexTestCase):
    """What a hook boundary may read: rows naming its endpoints, until its deadline."""

    def _validated(self, call):
        seen = []
        original = peer_message._read_pending

        def counting(ref, **kwargs):
            seen.append(ref)
            return original(ref, **kwargs)

        with mock.patch.object(peer_message, "_read_pending", side_effect=counting):
            rows = list(call())
        return rows, seen

    def test_a_passed_deadline_reads_nothing_and_publishes_no_index(self):
        _text, ref = self.pending()
        self.received_history(20)
        with _OpenMeter() as meter:
            rows = list(peer_message._pending_rows(
                recipient=self.recipient, deadline=time.monotonic() - 1))
        self.assertEqual(rows, [])
        self.assertLess(meter.calls, 5, meter.calls)
        self.assertFalse(self.certified())
        # The row is untouched, so the next unbounded read still finds it.
        self.assertEqual([row["ref"] for row in peer_message.pending_messages(self.recipient)],
                         [ref])

    def test_filtered_scan_validates_only_rows_naming_an_endpoint(self):
        _text, mine = self.pending("mine")
        _text, sent = self.pending("sent", sender=self.recipient, recipient=self.other)
        foreign = [self.pending(f"foreign {index}", sender=self.other,
                                recipient={"harness": "claude", "session_id": f"far-{index}"})[1]
                   for index in range(5)]
        rows, validated = self._validated(lambda: peer_message._pending_rows(
            recipient=self.recipient, sender=self.recipient))
        self.assertEqual(sorted(row["ref"] for row in rows), sorted([mine, sent]))
        self.assertEqual(sorted(validated), sorted([mine, sent]))
        self.assertTrue(set(foreign).isdisjoint(validated))

    def test_a_send_reads_no_other_sessions_letters_in_full(self):
        """12-30: 1,826 open letters of 480 sessions were judged one by one before each send, nine seconds of it."""
        far = {"harness": "claude", "session_id": "far-sid"}
        foreign = {self.pending(f"foreign {index}", sender=self.other, recipient=far)[1] for index in range(5)}
        _text, waiting = self.pending("waiting for the same window", sender=self.other)
        same_words, elsewhere = "the same words", self.pending("the same words", recipient=far)[1]
        (first,), validated = self._validated(lambda: [peer_message.prepare_peer_message(
            same_words, self.sender, self.recipient, defer=True)])
        self.assertTrue(foreign.isdisjoint(validated), validated)
        self.assertNotEqual(first[1], elsewhere)        # those words for another window are another letter
        (again,), validated = self._validated(lambda: [peer_message.prepare_peer_message(
            same_words, self.sender, self.recipient, defer=True)])
        self.assertEqual(again, first)                  # sent again, the open one is that letter
        self.assertTrue(foreign.isdisjoint(validated), validated)
        self.assertEqual({row["ref"] for row in peer_message.pending_messages(self.recipient)}, {waiting, first[1]})

    def test_ref_scan_returns_only_rows_carrying_the_ref(self):
        _text, other = self.pending("plain")
        _text, watched = peer_message.prepare_peer_message(
            "the one that carries it", self.sender, self.recipient,
            defer=True, refs=["fixture-ref:abc123"])
        rows, validated = self._validated(
            lambda: peer_message._pending_rows(ref="fixture-ref:abc123"))
        self.assertEqual([row["ref"] for row in rows], [watched])
        self.assertNotIn(other, validated)

    def test_a_write_whose_index_update_never_ran_is_never_hidden(self):
        """RV-BC-1186: a row created without its index update (a writer that
        skipped it, an older release, a crash) must not be certified away by
        the next transition update, which used to republish the current names."""
        _text, first = self.pending("first")
        self.assertEqual([row["ref"] for row in peer_message.pending_messages(self.recipient)],
                         [first])
        self.assertTrue(self.index_path().exists())
        with mock.patch.object(peer_message, "_update_recipient_index"):
            _text, second = self.pending("second")
        row = peer_message._read_pending(first)
        with peer_message.pending_lock(first):
            peer_message._save_pending(dict(row, receipt="later-transition"))
        self.assertEqual(sorted(row["ref"] for row in peer_message.pending_messages(self.recipient)),
                         sorted([first, second]))

    def test_a_row_rebound_to_this_recipient_leaves_its_index_uncertified(self):
        _text, mine = self.pending("mine")
        _text, moved = self.pending("moved", recipient=self.other)
        self.assertEqual([row["ref"] for row in peer_message.pending_messages(self.recipient)],
                         [mine])
        self.assertTrue(self.index_path().exists())
        row = peer_message._read_pending(moved)
        with mock.patch.object(peer_message, "pending_delivery_recipient",
                               return_value=dict(self.recipient)):
            with peer_message.pending_lock(moved):
                peer_message._save_pending(dict(row, receipt="rebound"))
        self.assertFalse(self.certified())
        self.assertEqual(sorted(self.listed()), sorted([mine, moved]))

    def test_the_update_waits_for_the_index_lock_like_every_installed_release(self):
        _text, first = self.pending()
        peer_message.pending_messages(self.recipient)
        path = self.index_path()
        lock = path.with_name(path.name + ".lock")
        fd = os.open(lock, os.O_RDWR | os.O_CREAT, 0o600)
        fcntl.flock(fd, fcntl.LOCK_EX)
        waited = []
        original = fcntl.flock

        def observed(handle, operation):
            waited.append(operation)
            if handle != fd and operation == fcntl.LOCK_EX:
                os.close(fd)  # the other writer finishes while this one waits
            return original(handle, operation)

        with mock.patch.object(peer_message.fcntl, "flock", side_effect=observed):
            row = peer_message._read_pending(first)
            with peer_message.pending_lock(first):
                peer_message._save_pending(dict(row, receipt="after-wait"))
        self.assertIn(fcntl.LOCK_EX, waited)

    def test_a_held_index_lock_skips_the_publish_instead_of_waiting(self):
        _text, ref = self.pending()
        path = self.index_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        lock = path.with_name(path.name + ".lock")
        fd = os.open(lock, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            started = time.monotonic()
            rows = peer_message.pending_messages(self.recipient)
            self.assertLess(time.monotonic() - started, 2.0)
            self.assertEqual([row["ref"] for row in rows], [ref])
            self.assertFalse(self.certified())
        finally:
            os.close(fd)
        # Once the lock is free the same read publishes it.
        peer_message.pending_messages(self.recipient)
        self.assertTrue(self.certified())


class StopHeaderTest(IndexTestCase):
    def test_non_steward_header_never_enumerates_every_agent(self):
        with mock.patch.object(steward, "read_markers", return_value={}), \
             mock.patch.object(steward, "read_relations", return_value=[]) as relations, \
             mock.patch("fleet.collectors.herdr._clear_gpu_session_aliases",
                               return_value=[]), \
             mock.patch.object(steward, "_projection_sessions",
                               side_effect=AssertionError("global agent enumeration")):
            self.assertFalse(herdr_projection.is_steward("claude", "quiet-session"))
        # No marker is the restored early return: no relation walk at all.
        relations.assert_not_called()

    def test_possible_steward_still_uses_the_full_role_resolution(self):
        markers = {("codex", "marked"): {
            "harness": "codex", "session_id": "marked",
            "targets": {"child": {"harness": "codex", "session_id": "child",
                                  "kind": "watch", "source": "watch"}},
        }}
        sessions = []
        with mock.patch.object(steward, "read_markers", return_value=markers), \
             mock.patch.object(steward, "read_relations", return_value=[]) as relations, \
             mock.patch("fleet.collectors.herdr._clear_gpu_session_aliases",
                               return_value=[]), \
             mock.patch.object(steward, "_projection_sessions",
                               return_value=sessions) as projection, \
             mock.patch.object(steward, "role_targets", return_value=[]) as targets, \
             mock.patch.object(steward, "role_flag", return_value=True) as flag:
            self.assertTrue(herdr_projection.is_steward("codex", "marked"))
        projection.assert_called_once()
        self.assertIs(targets.call_args.kwargs["_relations"], relations.return_value)
        self.assertIs(flag.call_args.kwargs["_relations"], relations.return_value)


class StopHookSubprocessTest(IndexTestCase):
    """Run the real Stop hook with only `may_report` forced true (test shim)."""

    def _isolation(self):
        root = self.tmp_root / "hook"
        shim = root / "shim"
        bin_dir = root / "bin"
        for directory in (shim, bin_dir):
            directory.mkdir(parents=True)
        audit = root / "audit.jsonl"
        herdr_log = root / "herdr.log"
        fake_herdr = bin_dir / "herdr"
        fake_herdr.write_text(
            "#!/bin/sh\n"
            'printf "%s\\n" "$*" >> "$STOP_HERDR_LOG"\n'
            'case "$1 $2" in\n'
            '  "agent list") printf \'{"result":{"agents":[]}}\' ;;\n'
            '  "agent get") printf \'{"result":{"agent":null}}\' ;;\n'
            'esac\n'
            "exit 0\n", encoding="utf-8")
        fake_herdr.chmod(0o755)
        (shim / "sitecustomize.py").write_text(
            "import json, os, sys\n"
            'sys.path.insert(0, os.environ["STOP_TOOLS_DIR"])\n'
            "import fleet.herdr_projection as _hp\n"
            "import fleet.collectors.steward as _steward\n"
            "def _record(event):\n"
            '    with open(os.environ["STOP_AUDIT_PATH"], "a", encoding="utf-8") as fh:\n'
            "        fh.write(json.dumps({\"event\": event}) + \"\\n\")\n"
            "def _may_report(*args, **kwargs):\n"
            "    _record('may_report')\n"
            "    return True\n"
            "_hp.may_report = _may_report\n"
            "def _wrap(module, name):\n"
            "    original = getattr(module, name)\n"
            "    def wrapper(*args, **kwargs):\n"
            "        _record(name)\n"
            "        return original(*args, **kwargs)\n"
            "    setattr(module, name, wrapper)\n"
            "for _name in ('read_markers', 'read_relations', '_projection_sessions'):\n"
            "    _wrap(_steward, _name)\n", encoding="utf-8")
        return root, shim, audit, herdr_log

    def test_stop_hook_reports_once_and_stays_on_the_per_pane_path(self):
        # One owed peer row for this exact session: the idle callback never types
        # peer rows, so without a booked tidy continuation it reads no window.
        self.pending("stop body", recipient={"harness": "claude",
                                             "session_id": "stop-session"})
        # One unrelated steward marker keeps the live-read fallback reachable;
        # the published relation file is absent in this fixture.
        marker_dir = self.dispatch_root / "peer-steward" / "claude"
        marker_dir.mkdir(parents=True, exist_ok=True)
        (marker_dir / "other.json").write_text(json.dumps({
            "schema_version": 1, "harness": "claude", "session_id": "other-steward",
            "targets": {"other-steward": {"harness": "claude",
                                          "session_id": "other-steward",
                                          "kind": "watch", "ts": "1"}},
        }), encoding="utf-8")
        root, shim, audit, herdr_log = self._isolation()
        env = {key: value for key, value in os.environ.items()
               if not key.startswith(("AGENT_", "HERDR_"))}
        env.update({
            "HOME": str(self.tmp_root / "home"),
            "XDG_STATE_HOME": str(self.tmp_root / "state"),
            "AGENT_DISPATCH_JOBS": str(self.dispatch_root / "jobs.log"),
            "AGENT_PEER_LEDGER_ROOT": str(self.dispatch_root),
            "AGENT_HOME": str(WORKTREE),
            "AGENT_SESSION_ROLE": "worker",
            "HERDR_PANE_ID": "w1:pStop",
            "HERDR_SOCKET_PATH": str(root / "no-socket"),
            "PATH": str(root / "bin") + ":" + env.get("PATH", "/usr/bin:/bin"),
            "PYTHONPATH": str(shim),
            "STOP_AUDIT_PATH": str(audit),
            "STOP_HERDR_LOG": str(herdr_log),
            "STOP_TOOLS_DIR": str(WORKTREE / "tools"),
        })
        payload = json.dumps({"session_id": "stop-session", "hook_event_name": "Stop"})
        proc = subprocess.run(
            [sys.executable, "-B", str(WORKTREE / "hooks" / "herdr-session-projection.py")],
            input=payload, text=True, capture_output=True, env=env, timeout=60)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        events = [json.loads(line)["event"]
                  for line in audit.read_text(encoding="utf-8").splitlines() if line.strip()]
        self.assertEqual(events.count("may_report"), 1, events)
        self.assertEqual(events.count("read_markers"), 1, events)
        self.assertEqual(events.count("read_relations"), 1, events)
        self.assertNotIn("_projection_sessions", events)
        log = herdr_log.read_text(encoding="utf-8")
        self.assertIn("pane report-metadata", log)
        self.assertIn("--title", log)
        # A peer row alone never makes the idle callback read the window.
        self.assertNotIn("agent get", log)


if __name__ == "__main__":
    unittest.main(verbosity=2)
