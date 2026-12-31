#!/usr/bin/env python3
"""One handover file (``session-tidy/handover/<seat>.json``) that cannot be read leaves unknown only what its own
seat may have handed on.

The file books a hand-over; the ledger of the same seat records it, once the next session starts there. Every lineage
reader checked every such file, so an empty one -- a machine that stopped while writing leaves that -- stopped every
start, delivery and automatic close (2026-12-22). `route_handover.test.py` and `route_autoclose.test.py` drive the
commands; this is the judgment itself, for every reader.
"""
from __future__ import annotations
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])

import json
from pathlib import Path
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import dispatch_seat_handover as handover  # noqa: E402
import session_tidy as tidy  # noqa: E402
import session_tidy_clear  # noqa: E402
from peer_read_context import PeerReadContext  # noqa: E402

OTHER = {"claude": "codex", "codex": "opencode", "opencode": "claude"}


class UnreadHandoverFileTest(unittest.TestCase):
    harness = "claude"

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        environment = mock.patch.dict(os.environ, {"XDG_STATE_HOME": str(self.root / "state"),
                                                   "AGENT_DISPATCH_JOBS": str(self.root / "dispatch" / "jobs.log")})
        environment.start()
        self.addCleanup(environment.stop)
        self.assertTrue(tidy.state_root().is_relative_to(self.root))
        handover._LINEAGE_GRAPH_CACHE.clear()
        self.addCleanup(handover._LINEAGE_GRAPH_CACHE.clear)
        self.jobs = self.root / "dispatch" / "jobs.log"
        self.jobs.parent.mkdir()
        self.write("elsewhere", self.edge("other-A", "other-B"))
        self.book("elsewhere", "other-A")

    def row(self, sid, ts, harness=None, **extra):
        return dict({"ts": ts, "first_seen": ts, "harness": harness or self.harness, "sid": sid, "event": "start",
                     "source": "clear"}, **extra)

    def edge(self, origin, sid, ts=1, **extra):
        return dict({"ts": ts, "harness": self.harness, "sid": sid, "event": "handover", "source": "clear",
                     "from": origin, "bindings": []}, **extra)

    def write(self, key, *rows):
        path = tidy._ledger_path(tidy.Seat("pane", key))
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("".join(json.dumps(row) + "\n" for row in rows))

    def book(self, key, sid, raw=None):
        path = handover._snapshot_path(key)
        path.parent.mkdir(parents=True, exist_ok=True)
        whole = json.dumps({"schema": handover.SCHEMA, "seat": {"kind": "pane", "key": key}, "at": 1,
                            "from": {"harness": self.harness, "sid": sid}, "bindings": []}).encode()
        path.write_bytes(whole if raw is None else raw)
        return path

    def meta(self, parent):
        return dict(attempt_id="att-" + parent, worker_type="owner", dispatch_depth="1", parent_sid=parent,
                    parent_harness=self.harness, route_id="rt-" + parent, route_hash="sha256:" + "a" * 64,
                    route_node="owner")

    def answers(self, *sids):
        """Who answers for the job each of ``sids`` launched ("" = unknown): the same from every lineage reader."""
        readers = {"full": lambda: None, "pass": PeerReadContext, "compact": lambda: PeerReadContext(compact_lineage=True)}
        found = {}
        for published in (False, True):
            if published:
                handover.publish_lineage_rows(self.jobs.parent)
            for name, context in readers.items():
                found[name, published] = {
                    sid: (handover.effective_parent(self.meta(sid), self.jobs, read_context=context()),
                          handover.resolve_recipient("seat-successor", session=sid, harness=self.harness,
                                                     read_context=context()).session_id) for sid in sids}
        first = found["full", False]
        for reader, got in found.items():
            self.assertEqual(got, first, reader)
        self.assertEqual(handover.effective_parent(self.meta("other-A"), self.jobs), "other-B", "another seat")
        self.assertEqual({job == seat for job, seat in first.values()}, {True}, first)
        return {sid: job for sid, (job, _seat) in first.items()}

    def test_only_a_session_followed_without_a_record_is_unknown(self):
        foreign = OTHER[self.harness]
        cases = {
            "nobody followed": ([self.row("A", 1)], {"A": "A"}),
            "followed, nothing recorded": ([self.row("A", 1), self.row("B", 2)], {"A": "", "B": "B"}),
            "recorded": ([self.row("A", 1), self.row("B", 2), self.edge("A", "B", 2)], {"A": "B", "B": "B"}),
            "recorded, then followed": ([self.row("A", 1), self.row("B", 2), self.edge("A", "B", 2), self.row("C", 3)],
                                        {"A": "", "B": "", "C": "C"}),
            "recorded as a succession": ([self.row("A", 1), self.row("B", 2), self.edge(
                "A", "B", 2, event="succession", source="tidy-clear")], {"A": "B"}),
            "another harness followed": ([self.row("A", 1), self.row("B", 2, harness=foreign)], {"A": "A"}),
            "a fold wrote the later session first": ([self.row("B", 2, event="summary"), self.row("A", 1)],
                                                    {"A": "", "B": "B"}),
        }
        # (4th: when the file was last written; the rest are written now, long after these rows.)
        prompted = self.row("A", 9, event="prompt")
        cases.update({
            "a visitor came and went before A booked": ([self.row("A", 1), self.row("B", 2), prompted], {"A": "A", "B": "B"}, 5),
            "A came back after what it had booked": ([self.row("A", 1), self.row("B", 5), prompted], {"A": "", "B": "B"}, 3),
            "A came after the file was written": ([self.row("A", 4), self.row("B", 5)], {"A": "A", "B": "B"}, 3),
            "only a card was written for A later": ([self.row("A", 1), self.row("B", 2), dict(prompted, event="card")],
                                                    {"A": "", "B": "B"}, 5),
            "a seat without a ledger": ([], {"A": "A"}),
        })
        for name, (rows, expected, *written) in cases.items():
            with self.subTest(case=name):
                self.write("seat", *rows)
                if not rows:
                    tidy._ledger_path(tidy.Seat("pane", "seat")).unlink()
                self.book("seat", "A")
                healthy = self.answers(*expected)
                path = self.book("seat", "A", b"")
                if written:
                    os.utime(path, (written[0], written[0]))
                self.assertEqual(self.answers(*expected), expected)
                self.assertEqual({sid: healthy[sid] for sid, holder in expected.items() if holder},
                                 {sid: holder for sid, holder in expected.items() if holder}, "what is known is unchanged")

    def test_every_way_a_file_cannot_be_read_names_the_file(self):
        self.write("seat", self.row("A", 1), self.row("B", 2))
        path = self.book("seat", "A")
        whole = path.read_bytes()
        def linked():
            path.unlink()
            path.symlink_to(self.root / "elsewhere.json")
        ways = {"empty": lambda: path.write_bytes(b""), "zero bytes": lambda: path.write_bytes(b"\0" * len(whole)),
                "half": lambda: path.write_bytes(whole[:len(whole) // 2]), "not a record": lambda: path.write_bytes(b"[]"),
                "a field missing": lambda: path.write_bytes(whole.replace(b'"kind"', b'"kin"')),
                "refused": lambda: path.chmod(0), "a link": linked, "a folder": lambda: (path.unlink(), path.mkdir())}
        for way, damage in ways.items():
            with self.subTest(way=way):
                damage()
                self.assertEqual(self.answers("A", "B"), {"A": "", "B": "B"})
                for question in ("job-holder", "seat-successor", "steward-target", "cross-harness-successor"):
                    answer = handover.resolve_recipient(question, metadata=self.meta("A"), jobs=self.jobs)
                    self.assertEqual((answer.state, answer.reason), (
                        "unreadable", "handover-unreadable:handover-file-unreadable:handover/seat.json"), question)
                unnamed = dict(self.meta("A"), parent_harness="")
                self.assertEqual(handover.effective_parent(unnamed, self.jobs), "", "a row without its harness")
                self.assertIsNone(handover.owns(self.meta("A"), "A", self.jobs))
                self.assertIsNone(handover.owns(self.meta("A"), "B", self.jobs))
                self.assertEqual(handover._snapshot_seat_keys(), {"elsewhere", "seat"})
                self.assertEqual([name for name, *_rest in handover.build_lineage_rows_payload()["snapshots"]],
                                 ["elsewhere.json"], "a reader looks at the unread one itself")
                path.rmdir() if path.is_dir() and not path.is_symlink() else path.unlink()
                self.assertEqual(self.answers("A"), {"A": "A"}, "without the file only the ledger answers")
                path.write_bytes(whole)
        self.assertEqual(self.answers("A", "B"), {"A": "A", "B": "B"})

    def test_a_kept_graph_looks_at_the_unread_file_again(self):
        self.write("seat", self.row("A", 1), self.row("B", 2))
        path = self.book("seat", "A")
        handover.publish_lineage_rows(self.jobs.parent)
        real = handover.read_snapshot
        token = handover._TRUST_LEDGER_GENERATIONS.set(True)
        self.addCleanup(handover._TRUST_LEDGER_GENERATIONS.reset, token)
        holder = lambda: handover._chain_end(handover._pass_lineage_graph(  # noqa: E731
            PeerReadContext(compact_lineage=True), reuse_compact=True), self.harness, "A")
        with path.open("ab") as handle:
            handle.write(b" ")                          # not the incarnation the publication read
        with mock.patch.object(handover, "read_snapshot", side_effect=lambda key: None if key == "seat" else real(key)):
            self.assertEqual([holder(), holder()], [("A", "unresolved")] * 2)
        self.assertEqual(holder(), ("A", "self"), "the file itself never changed: one read of it failed")

    def test_the_folder_itself_unreadable_still_answers_nobody(self):
        self.write("seat", self.row("A", 1))
        folder = handover._snapshot_dir()
        folder.chmod(0)
        self.addCleanup(folder.chmod, 0o700)
        with self.assertRaises(OSError):
            handover.lineage_graph()
        self.assertEqual(handover.effective_parent(self.meta("other-A"), self.jobs), "")

    def test_the_clear_booking_still_records_the_next_session(self):
        """The other record of a clear needs no handover file: written, it settles who took over."""
        seat = tidy.Seat("pane", "seat", "w1:p1", harness=self.harness)
        self.write("seat", self.row("A", 1), self.row("B", 2))
        self.book("seat", "A", b"")
        booking = {"harness": self.harness, "sid": "A", "observed": {"harness": self.harness, "sid": "B"}}
        with mock.patch.object(session_tidy_clear, "read_reservation", return_value=booking):
            self.assertTrue(tidy._record_tidy_clear_succession_locked(seat, self.harness, "B", 3))
            self.assertFalse(tidy._record_tidy_clear_succession_locked(seat, self.harness, "B", 4))
        self.assertEqual(self.answers("A", "B"), {"A": "B", "B": "B"})

    def test_a_session_moved_to_another_harness_is_not_unknown(self):
        self.write("seat", self.row("A", 1), self.row("B", 2))
        self.write("beside", self.edge("A", "X", 3, harness=OTHER[self.harness], source="retire",
                                       **{"from": {"harness": self.harness, "sid": "A"}}))
        self.book("seat", "A", b"")
        answer = handover.resolve_recipient("seat-successor", session="A", harness=self.harness)
        self.assertEqual((answer.session_id, answer.harness), ("X", OTHER[self.harness]))


class CodexTest(UnreadHandoverFileTest):
    harness = "codex"


class OpenCodeTest(UnreadHandoverFileTest):
    harness = "opencode"


if __name__ == "__main__":
    unittest.main(verbosity=2)
