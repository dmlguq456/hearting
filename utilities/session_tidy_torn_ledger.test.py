#!/usr/bin/env python3
"""A seat-ledger record a stopped machine left torn loses only itself.

2026-12-22: the machine stopped mid-append and left zero bytes (209 and 512) at the end of two seat
ledgers; the next start record was appended behind them on the same line. One unreadable line made
the lineage of every session in every project unreadable, so no route could continue or start.
"""

from __future__ import annotations
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])

import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import dispatch_seat_handover as handover  # noqa: E402
import session_tidy as tidy  # noqa: E402
from peer_read_context import PeerReadContext  # noqa: E402


def line(**row):
    return (json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n").encode("utf-8")


FIRST = dict(ts=1, harness="claude", sid="session-A", event="start", source="startup", cwd="/repo/한글")
AFTER = dict(ts=3, harness="claude", sid="session-A", event="start", source="resume", cwd="/repo",
             launch_process=None, prompt_seq=4227)
# One of every token a record can stop inside, and nested objects it can stop behind.
EVERY_TOKEN = dict(ts=1797918050.7975526, harness="claude", sid="session-A", event="handover", source="assign",
                   **{"from": {"harness": "claude", "sid": "session-0"}},
                   bindings=[{"jobs": "/j", "route": "r", "hash": "h", "node": "한글 \"n\" \\ \x1b"}],
                   low=-1.5e-07, high=1e22, yes=True, no=False, none=None)
DAMAGED = (b"{bad}\n", b"{bad\n", b"not json\n", b"[]\n", b"5\n", b'{"ts": 1, "sid": "x"}}\n',
           b'{"ts": 1, "sid": "\xff"}\n', b'{"ts": 1, "sid": "\xff\n',
           b"junk" + line(**AFTER),
           line(ts=2, harness="claude", sid="B", event="succession", source="tidy-clear"),
           line(ts=2, harness="claude", sid="B", event="handover", source="retire", bindings=[{"jobs": "/j"}],
                **{"from": "session-A"}))


class TornLedgerTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        environment = mock.patch.dict(os.environ, {"XDG_STATE_HOME": str(root / "state"),
                                                   "AGENT_DISPATCH_JOBS": str(root / "dispatch" / "jobs.log")})
        environment.start()
        self.addCleanup(environment.stop)
        self.assertTrue(tidy.state_root().is_relative_to(root))
        handover._LINEAGE_GRAPH_CACHE.clear()
        self.jobs = root / "dispatch" / "jobs.log"
        self.seat = tidy.Seat("pane", "torn-seat")
        self.path = tidy._ledger_path(self.seat)
        self.path.parent.mkdir(parents=True)
        # Another project's session, handed over in a ledger of its own.
        self.meta = dict(attempt_id="att-other", worker_type="owner", dispatch_depth="1", parent_sid="other-A",
                         parent_harness="claude", route_id="rt-other", route_hash="sha256:" + "a" * 64,
                         route_node="owner")
        tidy._append_ledger_entry(tidy.Seat("pane", "other-seat"), dict(
            ts=1, harness="claude", sid="other-B", event="handover", source="clear", **{"from": "other-A"},
            bindings=[handover.binding_of(self.jobs, self.meta)]))

    def rows(self):
        return tidy._parse_ledger_lines(self.path.read_bytes())

    def assert_lineage_reads(self):
        """Every lineage reader: the other session's holder is found, and this ledger's rows are in it."""
        for context in (None, PeerReadContext(), PeerReadContext(compact_lineage=True)):
            graph = handover.lineage_graph(read_context=context)
            self.assertIn(("claude", "other-A", "other-B"), graph.edges)
        self.assertEqual(handover.effective_parent(self.meta, self.jobs), "other-B")
        self.assertIs(handover.owns(self.meta, "other-A", self.jobs), False)
        self.assertEqual(handover.build_lineage_rows_payload()["skipped"], [])
        tidy._read_ledger_lines(self.seat, strict=True)
        return [dict(row) for row in graph.ledger_rows["torn-seat"]]

    def test_zero_bytes_before_a_whole_record_lose_only_themselves(self):
        cut = line(**EVERY_TOKEN)[:60]
        for size in (1, 209, 512):
            for torn in (b"\0" * size, cut + b"\0" * size, b"\0" * size + cut[20:] + b"\0"):
                for after in (line(**AFTER), b"\n" + line(**AFTER)):
                    with self.subTest(size=size, torn=torn[:8], after=after[:1]):
                        self.path.write_bytes(line(**FIRST) + torn + after)
                        self.assertEqual(self.rows(), [FIRST, AFTER])
                        self.assertEqual(self.assert_lineage_reads()[0], FIRST)
        # The ledger still ends on the zero bytes: nothing was appended since the stop.
        self.path.write_bytes(line(**FIRST) + b"\0" * 209)
        self.assertEqual(self.rows(), [FIRST])
        self.assert_lineage_reads()

    def test_a_record_cut_off_anywhere_loses_only_itself(self):
        whole = line(**EVERY_TOKEN)[:-1]
        for end in range(1, len(whole)):
            for after in (b"", b"\n" + line(**AFTER), line(**AFTER)):  # at the end; behind it; joined to it
                parsed = tidy._parse_ledger_lines(line(**FIRST) + whole[:end] + after)
                self.assertTrue(parsed.usable, whole[:end] + after)
                self.assertEqual(parsed, [FIRST] + ([AFTER] if after else []), whole[:end])
        self.path.write_bytes(line(**FIRST) + whole[:70])
        self.assert_lineage_reads()

    def test_the_next_record_starts_its_own_line_in_one_write(self):
        whole = line(**EVERY_TOKEN)
        for tail, kept in ((whole[:70], []), (b"\0" * 209, []), (whole[:-1], [EVERY_TOKEN]), (whole, [EVERY_TOKEN])):
            for entry in (AFTER, dict(ts=4, harness="claude", sid="session-B", event="succession",
                                      source="tidy-clear", **{"from": "session-A"})):
                with self.subTest(tail=tail[-8:], event=entry["event"]):
                    before = line(**FIRST) + tail
                    self.path.write_bytes(before)
                    with mock.patch.object(tidy.os, "write", wraps=os.write) as write:
                        tidy._append_ledger_entry(self.seat, entry)
                    gap = b"" if tail.endswith(b"\n") else b"\n"
                    self.assertIn(gap + line(**entry), [call.args[1] for call in write.call_args_list])
                    self.assertEqual(self.path.read_bytes(), before + gap + line(**entry))
                    self.assertEqual(self.rows(), [FIRST, *kept, entry])
                    self.assertTrue(self.rows().usable)

    def test_a_transition_row_keeps_a_whole_record_that_lost_only_its_newline(self):
        moved = dict(ts=4, harness="claude", sid="session-B", event="handover", source="clear", bindings=[],
                     **{"from": "session-A"})
        for tail, kept in ((line(**AFTER)[:-1], [AFTER]), (line(**AFTER)[:40], []), (b"\0" * 209, []),
                           (b"\0" * 209 + line(**AFTER)[:-1], [AFTER]), (b"junk", [])):
            with self.subTest(tail=tail[:8]):
                self.path.write_bytes(line(**FIRST) + tail)
                handover._append_transition_row(self.seat, moved)
                self.assertEqual(self.path.read_bytes(), b"".join(line(**row) for row in (FIRST, *kept, moved)))

    def test_a_damaged_line_still_leaves_the_lineage_unreadable(self):
        for bad in DAMAGED:
            with self.subTest(bad=bad):
                self.path.write_bytes(line(**FIRST) + bad + line(**AFTER))
                rows = self.rows()
                self.assertFalse(rows.usable)
                self.assertEqual((rows[0], rows[-1]), (FIRST, AFTER))
                for context in (None, PeerReadContext(compact_lineage=True)):
                    with self.assertRaisesRegex(OSError, "lineage-ledger-unavailable"):
                        handover.lineage_graph(read_context=context)
                self.assertIsNone(handover.owns(self.meta, "other-B", self.jobs))
                self.assertEqual(handover.build_lineage_rows_payload()["skipped"], ["torn-seat"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
