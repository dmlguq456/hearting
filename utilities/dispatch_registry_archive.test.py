#!/usr/bin/env python3
"""Tests for moving settled registry rows to the dispatch archive (`dispatch_registry_archive.py`)."""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
from collections import Counter
import fcntl
import json
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import dispatch_registry_archive as A  # noqa: E402
import dispatch_registry_inventory as I  # noqa: E402
from split_module_fixture import patch_split  # noqa: E402

DAY = 86400 * 1_000_000_000
NOW = 1_800_000_000 * 1_000_000_000


def stamp(days_ago):
    return time.strftime("%Y-%m-%dT%H:%M:%S.000000Z", time.gmtime((NOW - days_ago * DAY) / 1e9))


def row(attempt, *, days_ago=30, status="done", route="rt-00000000000000a1", **extra):
    meta = {"attempt_schema_version": "2", "attempt_id": attempt, "route_id": route,
            "route_file": f"/routes/{route}.json", "route_hash": "h-" + route,
            "log_file": f"/nonexistent-p3b/logs/{attempt}.log", **extra}
    pipe = ",".join(f"{key}={value}" for key, value in meta.items())
    return f"{stamp(days_ago)}\t{status}\t/repo\t/repo\tslug-{attempt}\t{pipe}"


class Fixture(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "dispatch"
        self.root.mkdir()
        self.jobs = self.root / "jobs.log"
        # Route closure age and owed deliveries, by route id / attempt id.
        self.closed_days = {"rt-00000000000000a1": 20, "rt-00000000000000b2": 20,
                            "rt-00000000000000d4": 20, "rt-00000000000000e5": 20,
                            "rt-00000000000000f6": 5}
        self.delivery_owed = {"att-e1"}
        for route in ("rt-00000000000000a1", "rt-00000000000000b2", "rt-00000000000000d4",
                      "rt-00000000000000e5", "rt-00000000000000f6", "rt-00000000000000a7"):
            markers = self.root / "completion" / route
            markers.mkdir(parents=True)
            (markers / "execute.marker.json").write_text("{}")
        closure = mock.patch.object(A, "_route_closure", side_effect=self._closure)
        delivery = mock.patch.object(A, "_delivery_settled", side_effect=self._delivery)
        closure.start(), delivery.start()
        self.addCleanup(closure.stop), self.addCleanup(delivery.stop)

    def _closure(self, jobs, proven):
        seen = {}

        def closed(meta):
            days = self.closed_days.get(meta.get("route_id"))
            seen[meta["route_id"] + ":k"] = None if days is None else NOW - days * DAY
            return seen[meta["route_id"] + ":k"]
        return closed, seen

    def _delivery(self, root):
        return lambda meta: meta.get("attempt_id") not in self.delivery_owed

    def write(self, lines):
        self.jobs.write_text("".join(line + "\n" for line in lines), encoding="utf-8")

    def live(self):
        return self.jobs.read_text(encoding="utf-8").split("\n")[:-1]

    def archived(self):
        raws = []
        for segment in sorted((self.root / "archive").glob(A.SEGMENT_PREFIX + "*")):
            raws += [json.loads(line)["raw"] for line in (segment / "rows.jsonl").read_text().splitlines()]
        return raws


class SelectionAndLosslessTest(Fixture):
    def setUp(self):
        super().setUp()
        self.closed_days["rt-00000000000000a7"] = 20
        self.log = self.root / "logs" / "att-g1.log"
        self.log.parent.mkdir()
        self.log.write_text("worker log\n")

    def registry(self):
        return {
            # A: a settled owner and its child -> moves together
            "a_owner": row("att-a1", route="rt-00000000000000a1", worker_type="owner"),
            "a_child": row("att-a2", route="rt-00000000000000a1", parent_attempt_id="att-a1"),
            # B: same closed age, but one row ended three days ago -> the whole route stays
            "b_old": row("att-b1", route="rt-00000000000000b2"),
            "b_recent": row("att-b2", days_ago=3, route="rt-00000000000000b2"),
            # C: route still open (no closure) -> stays
            "c_open_route": row("att-c1", route="rt-00000000000000c3"),
            # D: settled itself, but a live row names it -> stays with that row
            "d_settled": row("att-d1", route="rt-00000000000000d4"),
            "d_live_child": row("att-d2", days_ago=0, status="running", route="rt-00000000000000zz",
                                parent_attempt_id="att-d1"),
            # E: a parent delivery still owed -> stays
            "e_owed": row("att-e1", route="rt-00000000000000e5", delivery_intent="1"),
            # F: route closed only five days ago -> stays
            "f_recent_close": row("att-f1", route="rt-00000000000000f6"),
            # G: its attempt log is not retired yet (log retention still needs the row) -> stays
            "g_log_left": row("att-g1", route="rt-00000000000000a7", log_file=str(self.log)),
            "malformed": "not\ta\trow",
        }

    def test_only_whole_settled_groups_move_and_every_byte_is_kept(self):
        rows = self.registry()
        original = list(rows.values()) + [rows["c_open_route"]]   # a duplicate line stays too
        self.write(original)
        result = A.sweep(self.jobs, now_ns=NOW, force=True)
        self.assertEqual(result["removed"], 2, result)
        self.assertEqual(sorted(self.archived()), sorted([rows["a_owner"], rows["a_child"]]))
        self.assertEqual(self.live(), [line for line in original if line not in (rows["a_owner"], rows["a_child"])])
        self.assertEqual(Counter(original), Counter(self.live()) + Counter(self.archived()))

    def test_the_registry_inventory_reads_the_moved_rows_as_history(self):
        rows = self.registry()
        self.write(list(rows.values()))
        A.sweep(self.jobs, now_ns=NOW, force=True)
        history = I.inventory_query(self.root, include_archive=True).rows
        self.assertEqual(sorted(item["raw"] for item in history), sorted([rows["a_owner"], rows["a_child"]]))
        self.assertTrue(all(item["source"] == "archive" for item in history))
        self.assertEqual(A.archived_rows(self.jobs, "rt-00000000000000a1"), [rows["a_owner"], rows["a_child"]])
        self.assertEqual(A.archived_rows(self.jobs, "att-a2"), [rows["a_child"]])

    def test_restore_puts_moved_rows_back_byte_exact_in_time_order(self):
        rows = self.registry()
        original = list(rows.values())
        self.write(original)
        A.sweep(self.jobs, now_ns=NOW, force=True)
        self.assertEqual(A.restore(self.jobs, "att-a2"), 2)   # the whole group that names it
        self.assertEqual(self.live(), original)
        self.assertEqual(A.restore(self.jobs), 0)             # nothing is doubled
        A.sweep(self.jobs, now_ns=NOW + DAY, force=True)       # still qualifies: moves again, archived once
        self.assertNotIn(rows["a_owner"], self.live())
        self.assertEqual(sorted(self.archived()), sorted([rows["a_owner"], rows["a_child"]]))
        out = __import__("io").StringIO()
        with mock.patch("sys.stdout", out):
            self.assertEqual(A._main(["restore", "--jobs", str(self.jobs)]), 0)
        self.assertEqual(out.getvalue().strip(), "restored=2")
        self.assertEqual(self.live(), original)

    def test_a_closed_route_replay_reads_its_rows_from_the_registry_again(self):
        import work_start as W
        rows = self.registry()
        self.write(list(rows.values()))
        A.sweep(self.jobs, now_ns=NOW, force=True)
        self.assertNotIn("att-a1", W._rows(self.jobs))
        W._restore_archived_route(self.jobs, "rt-00000000000000a1")
        self.assertEqual(W._rows(self.jobs)["att-a1"][1]["worker_type"], "owner")
        before = self.jobs.read_bytes()
        W._restore_archived_route(self.jobs, "rt-00000000000000a1")   # already live: untouched
        self.assertEqual(self.jobs.read_bytes(), before)

    def test_the_end_is_the_last_log_write_remembered_while_the_log_existed(self):
        late = row("att-l1", route="rt-00000000000000a1", log_file=str(self.log))
        os.utime(self.log, ns=(NOW - 5 * DAY, NOW - 5 * DAY))   # written 25 days after registration
        self.write([late, row("att-k1", days_ago=0, status="open", route="rt-00000000000000k9")])
        A.sweep(self.jobs, now_ns=NOW, force=True)
        self.log.unlink()                                      # the log retention retires it
        self.assertEqual(A.sweep(self.jobs, now_ns=NOW + DAY, force=True)["removed"], 0)
        self.assertEqual(A.sweep(self.jobs, now_ns=NOW + 10 * DAY, force=True)["removed"], 1)

    def test_a_started_route_without_completion_markers_moves_and_still_reads_as_started(self):
        from artifact_producer_routes import _unexecuted_continuation
        self.closed_days["rt-00000000000000a8"] = 20
        started = row("att-s1", route="rt-00000000000000a8", launch_started="1")
        keep = row("att-k1", days_ago=0, status="open", route="rt-00000000000000k9")
        self.write([started, keep])

        def never_ran(route_id):
            return _unexecuted_continuation(self.root.parent, {
                "route_id": route_id, "route_hash": "h-" + route_id,
                "launch_compatibility_tuple": {"jobs_path": {"path": str(self.jobs)}}})
        self.assertFalse(never_ran("rt-00000000000000a8"))
        self.assertEqual(A.sweep(self.jobs, now_ns=NOW, force=True)["removed"], 1)   # no marker needed
        self.assertEqual((self.live(), self.archived()), ([keep], [started]))
        self.assertFalse(never_ran("rt-00000000000000a8"))
        self.assertTrue(never_ran("rt-00000000000000a9"))        # no row anywhere: it never started

    def test_an_archive_that_cannot_be_read_is_named_and_restore_never_answers_zero(self):
        import work_start as W
        moved = row("att-a1")
        self.write([moved, row("att-k1", days_ago=0, status="open", route="rt-00000000000000k9")])
        self.assertTrue(W._restore_archived_route(self.jobs, "rt-00000000000000a1"))   # nothing archived yet
        A.sweep(self.jobs, now_ns=NOW, force=True)
        segment, = (self.root / "archive").glob(A.SEGMENT_PREFIX + "*")
        rows = segment / "rows.jsonl"
        saved = rows.read_bytes()
        rows.unlink()
        rows.mkdir()                                                # reading it is an OSError
        unreadable = []
        self.assertEqual(A.archived_rows(self.jobs, "att-a1", unreadable=unreadable), [])
        self.assertEqual(unreadable, [segment])
        with self.assertRaisesRegex(OSError, "registry-archive-unreadable"):
            A.restore(self.jobs, "att-a1")
        self.assertFalse(W._restore_archived_route(self.jobs, "rt-00000000000000a1"))
        rows.rmdir()
        rows.write_bytes(saved)
        self.assertTrue(W._restore_archived_route(self.jobs, "rt-00000000000000a1"))
        self.assertIn(moved, self.live())

    def test_moved_rows_are_the_history_of_routes_no_live_line_names(self):
        first, later = row("att-a1", days_ago=40), row("att-a2", days_ago=30)
        marked = first + ",parent_completion_harvested=1"
        keep = row("att-c1", days_ago=0, status="open", route="rt-00000000000000c3")
        A._archive(self.root, self.jobs, [later, first], NOW)
        A._archive(self.root, self.jobs, [marked], NOW)           # restored, marked and moved again
        routes = {"rt-00000000000000a1", "rt-00000000000000c3", None}
        self.assertEqual(A.moved_rows(self.jobs, [keep], routes), [marked, later])   # once each, in time order
        with mock.patch.object(A, "archived_rows") as read:
            self.assertEqual(A.moved_rows(self.jobs, [later, keep], routes), [])     # a live line names each route
            self.assertEqual(A.moved_rows(self.jobs, [keep], [None]), [])
        read.assert_not_called()

    def test_a_day_old_claim_temp_is_removed_and_nothing_else(self):
        self.write(list(self.registry().values()))
        def make(name, age_s, data=b"x" * 10):
            path = self.root / name
            path.write_bytes(data)
            os.utime(path, ns=(NOW - age_s * 1_000_000_000,) * 2)
            return path
        old = make(".jobs.log.claim-old", 2 * 86400)
        fresh = make(".jobs.log.claim-fresh", 60)
        other = make(".jobs.log.other", 9 * 86400)
        target = make("target", 9 * 86400)
        link = self.root / ".jobs.log.claim-link"
        link.symlink_to(target)
        result = A.sweep(self.jobs, now_ns=NOW, force=True)
        self.assertEqual((result["claim_temps_removed"], result["claim_temps_bytes"]), (1, 10))
        self.assertFalse(old.exists())
        self.assertTrue(fresh.exists() and other.exists() and target.exists() and link.is_symlink())

    def test_a_pass_runs_once_per_due_window(self):
        self.write(list(self.registry().values()))
        A.sweep(self.jobs, now_ns=NOW, force=True)
        self.assertEqual(A.sweep(self.jobs, now_ns=NOW + 60 * 1_000_000_000), {"skipped": "not-due"})


class RaceAndCrashTest(Fixture):
    def test_a_row_written_during_the_pass_keeps_the_group_it_names(self):
        settled = [row("att-a1"), row("att-a2", parent_attempt_id="att-a1")]
        other = row("att-b1", route="rt-00000000000000b2")
        self.write(settled + [other])
        later = row("att-n1", days_ago=0, status="open", route="rt-00000000000000nn", parent_attempt_id="att-a2")
        unrelated = row("att-n2", days_ago=0, status="open", route="rt-00000000000000mm")
        real_archive = A._archive

        def archive_then_register(*args, **kwargs):
            written = real_archive(*args, **kwargs)
            with self.jobs.open("a", encoding="utf-8") as handle:   # registrations racing the pass
                handle.write(later + "\n" + unrelated + "\n")
            return written
        with mock.patch.object(A, "_archive", side_effect=archive_then_register):
            result = A.sweep(self.jobs, now_ns=NOW, force=True)
        self.assertEqual(result["removed"], 1, result)   # only the group no new row names
        self.assertEqual(self.live(), settled + [later, unrelated])
        self.assertEqual(sorted(self.archived()), sorted(settled + [other]))   # a copy, never a loss

    def test_a_crash_before_the_rewrite_loses_nothing_and_never_archives_twice(self):
        settled = [row("att-a1"), row("att-a2", parent_attempt_id="att-a1")]
        keep = row("att-c1", route="rt-00000000000000c3")
        self.write(settled + [keep])
        with mock.patch.object(A, "_remove", side_effect=OSError("crash")):
            failed = {"skipped": "error", "error": "OSError", "detail": "crash"}
            self.assertEqual(A.sweep(self.jobs, now_ns=NOW, force=True), failed)
            with mock.patch.object(A.time, "time_ns", return_value=NOW + DAY):
                self.assertEqual(A.sweep_best_effort(self.jobs), failed)   # the reap-watch tail goes on
        state = json.loads((self.root / A.STATE_NAME).read_text())
        self.assertEqual(state["last_result"], failed)   # the failure stays where a later look finds it
        self.assertEqual(self.live(), settled + [keep])
        self.assertEqual(sorted(self.archived()), sorted(settled))
        A.sweep(self.jobs, now_ns=NOW, force=True)
        self.assertEqual(self.live(), [keep])
        self.assertEqual(sorted(self.archived()), sorted(settled))

    def test_a_later_pass_appends_to_the_same_month_segment(self):
        first = row("att-a1")
        later = row("att-b1", route="rt-00000000000000b2")
        keep = row("att-c1", days_ago=0, status="open", route="rt-00000000000000c3")
        self.write([first, later, keep])
        del self.closed_days["rt-00000000000000b2"]   # still open at the first pass
        self.assertEqual(A.sweep(self.jobs, now_ns=NOW, force=True)["removed"], 1)
        self.closed_days["rt-00000000000000b2"] = 20   # its route closed meanwhile
        self.assertEqual(A.sweep(self.jobs, now_ns=NOW, force=True),
                         {"archived": 1, "rows": 2, "removed": 1})
        self.assertEqual(self.archived(), [first, later])   # one segment, both appends
        self.assertEqual(len(list((self.root / "archive").glob(A.SEGMENT_PREFIX + "*"))), 1)
        self.assertEqual(self.live(), [keep])

    def test_restore_never_doubles_an_attempt_and_brings_back_its_last_version(self):
        first = row("att-a1")
        keep = row("att-c1", days_ago=0, status="open", route="rt-00000000000000c3")
        self.write([first, keep])
        A.sweep(self.jobs, now_ns=NOW, force=True)
        self.assertEqual(A.restore(self.jobs, "rt-00000000000000a1"), 1)   # a closed-route replay
        marked = first + ",parent_completion_harvested=1"                  # e.g. dispatch-harvest --mark-done
        self.write([marked, keep])
        self.assertEqual(A.restore(self.jobs), 0)                            # att-a1 is live: not again
        self.assertEqual(A.restore(self.jobs, "att-a1"), 0)
        self.assertEqual(self.live(), [marked, keep])
        A.sweep(self.jobs, now_ns=NOW, force=True)                           # the marked version moves too
        self.assertEqual(self.archived(), [first, marked])
        self.assertEqual(self.live(), [keep])
        self.assertEqual(A.restore(self.jobs, "rt-00000000000000a1"), 1)
        self.assertEqual(self.live(), [marked, keep])                        # only its last version

    def test_a_registration_whose_preparation_spans_a_move_is_not_refused(self):
        import dispatch_contract as D
        repo = str(self.root.parent)
        old = [line.replace("\t/repo\t/repo\t", f"\t{repo}\t{repo}\t")
               for line in (row("att-a1"), row("att-a2", parent_attempt_id="att-a1"))]
        other = row("att-c1", days_ago=0, status="open", route="rt-00000000000000c3")
        self.write(old + [other])
        # A registration without a route pins every row of its worktree, these old ones included.
        new = (f"now\topen\t{repo}\t{repo}\tno-route\tattempt_schema_version=2,dispatch_depth=2,"
               "transport=headless,execution_surface=registered-headless,registered_worker=1,"
               "fallback_hop=same-harness-headless,attempt_id=att-new")
        real = D._launch_cancellation_routes

        def prepare_then_archive(*args, **kwargs):
            routes = real(*args, **kwargs)
            self.assertEqual(A.sweep(self.jobs, now_ns=NOW, force=True)["removed"], 2)
            return routes
        with patch_split(D, "_launch_cancellation_routes", side_effect=prepare_then_archive):
            self.assertTrue(D.claim_attempt_row(self.jobs, "att-new", new))
        self.assertEqual([line.split("\t")[4] for line in self.live()], ["slug-att-c1", "no-route"])
        # Only moved settled rows are forgiven: any other change still refuses.
        prepared = (old[0], old[1])
        self.assertTrue(A.moved_only(self.jobs, prepared, (old[0],)))
        self.assertFalse(A.moved_only(self.jobs, prepared, (old[0], old[1] + ",note=x")))
        self.assertFalse(A.moved_only(self.jobs, (old[0], row("att-z9", status="open")), (old[0],)))

    def test_the_live_rewrite_only_runs_under_the_registry_lock(self):
        settled = [row("att-a1"), row("att-c1", days_ago=0, status="open", route="rt-00000000000000c3")]
        self.write(settled)
        with open(f"{self.jobs}.lock", "a") as held:
            fcntl.flock(held.fileno(), fcntl.LOCK_EX)
            with mock.patch.object(A, "LOCK_WAIT_SECONDS", 0.2):
                result = A.sweep(self.jobs, now_ns=NOW, force=True)
        self.assertEqual(result.get("skipped"), "registry-busy", result)
        self.assertEqual(self.live(), settled)
        self.assertEqual(A.sweep(self.jobs, now_ns=NOW, force=True)["removed"], 1)

    def test_a_registry_that_is_not_whole_utf8_rows_is_left_alone(self):
        self.jobs.write_bytes(row("att-a1").encode() + b"\n" + row("att-a2").encode() + b"\xff\n")
        before = self.jobs.read_bytes()
        self.assertEqual(A.sweep(self.jobs, now_ns=NOW, force=True), {"skipped": "registry-not-whole-utf8"})
        self.assertEqual(self.jobs.read_bytes(), before)
        self.jobs.write_bytes(row("att-a1").encode() + b"\n" + row("att-a2").encode())   # torn last row
        self.assertEqual(A.sweep(self.jobs, now_ns=NOW, force=True), {"skipped": "registry-not-whole-utf8"})


class RetentionPassesTest(unittest.TestCase):
    def test_every_pass_runs_in_order_and_one_failure_never_stops_the_next(self):
        import importlib
        calls = []

        def module(name, fail=False):
            def sweep(jobs):
                calls.append((name, jobs))
                if fail:
                    raise OSError("broken")
            return mock.Mock(sweep_best_effort=sweep)
        modules = {name: module(name, fail=(name == "dispatch_log_retention")) for name in A.RETENTION_PASSES}
        with mock.patch.object(importlib, "import_module", side_effect=lambda name: modules[name]), \
                mock.patch.object(A.os, "fork", return_value=0) as fork, \
                mock.patch.object(A.os, "nice") as nice:
            A.retention_passes("/state/jobs.log")
            self.assertEqual(A._main(["retention", "--jobs", "/state/jobs.log"]), 0)   # the grandchild
        fork.assert_called_once_with()
        nice.assert_called_once_with(10)
        expected = [(name, "/state/jobs.log") for name in A.RETENTION_PASSES]
        self.assertEqual(calls, expected * 2)


class RouteLessRowTest(unittest.TestCase):
    """The real `_route_closure` and `_delivery_settled` run: a row with no route keys has no closure to wait for."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "dispatch"
        self.root.mkdir()
        self.jobs = self.root / "jobs.log"

    def bare(self, attempt, *, days_ago=30, status="done", **extra):
        meta = {"attempt_schema_version": "2", "attempt_id": attempt,
                "log_file": f"/nonexistent-p3b/logs/{attempt}.log", **extra}
        pipe = ",".join(f"{key}={value}" for key, value in meta.items())
        return f"{stamp(days_ago)}\t{status}\t/repo\t/repo\tslug-{attempt}\t{pipe}"

    def sweep(self, lines):
        self.jobs.write_text("".join(line + "\n" for line in lines), encoding="utf-8")
        return A.sweep(self.jobs, now_ns=NOW, force=True)

    def live(self):
        return self.jobs.read_text(encoding="utf-8").split("\n")[:-1]

    def test_a_row_bound_to_no_route_moves_once_it_settled(self):
        settled = self.bare("att-n1")
        keep = self.bare("att-n0", days_ago=0, status="running")   # a rewrite never empties the registry
        self.assertEqual(self.sweep([settled, keep])["removed"], 1)
        self.assertEqual(self.live(), [keep])
        self.assertEqual(A.archived_rows(self.jobs, "att-n1"), [settled])

    def test_a_route_less_row_that_ended_recently_stays(self):
        recent = self.bare("att-n2", days_ago=3)
        self.assertEqual(self.sweep([recent])["removed"], 0)
        self.assertEqual(self.live(), [recent])

    def test_a_route_less_row_with_an_unproven_delivery_stays(self):
        owed = self.bare("att-n3", delivery_intent="1")   # no recipient digest or record: unknown
        self.assertEqual(self.sweep([owed])["removed"], 0)
        self.assertEqual(self.live(), [owed])

    def test_a_route_less_row_does_not_settle_later_rows_with_route_keys(self):
        # Same pass, route-less row first: an empty route binding is unknown evidence and a
        # batch-only binding has no proven closure, so both stay.
        settled = self.bare("att-n6")
        empty = self.bare("att-n7", route_id="")
        batch = self.bare("att-n8", batch_route_id="rt-00000000deadbeef")
        keep = self.bare("att-n0", days_ago=0, status="running")
        self.assertEqual(self.sweep([settled, empty, batch, keep])["removed"], 1)
        self.assertEqual(self.live(), [empty, batch, keep])
        # And the other order: an unknown row first does not hold the route-less row back.
        self.assertEqual(self.sweep([empty, batch, self.bare("att-n6"), keep])["removed"], 1)
        self.assertEqual(self.live(), [empty, batch, keep])

    def test_an_owner_that_bound_a_route_after_launch_stays(self):
        from owner_route_binding import OWNER_ROUTE_ATTACHMENT_DIR, _attachment_key
        owner = self.bare("att-n9", worker_type="owner")
        keep = self.bare("att-n0", days_ago=0, status="running")
        records = self.root / OWNER_ROUTE_ATTACHMENT_DIR
        records.mkdir()
        (records / _attachment_key("att-n9")).write_text("{}", encoding="utf-8")
        self.assertEqual(self.sweep([owner, keep])["removed"], 0)
        self.assertEqual(self.live(), [owner, keep])

    def test_a_route_less_row_linked_to_an_open_row_stays_with_it(self):
        settled = self.bare("att-n4")
        open_child = self.bare("att-n5", days_ago=0, status="running", parent_attempt_id="att-n4")
        self.assertEqual(self.sweep([settled, open_child])["removed"], 0)
        self.assertEqual(self.live(), [settled, open_child])


class ReaderCompatibilityTest(Fixture):
    def test_ids_of_moved_rows_still_resolve_and_are_not_copied_back(self):
        import importlib.util
        import dispatch_contract as D
        route_file = self.root.parent / "rt-00000000000000a1.json"
        route_file.write_text("{}")
        moved = row("att-a1", route_file=str(route_file), dispatch_depth="2", transport="headless",
                    execution_surface="registered-headless", registered_worker="1",
                    fallback_hop="same-harness-headless")
        keep = row("att-c1", days_ago=0, status="open", route="rt-00000000000000c3")
        self.write([moved, keep])
        spec = importlib.util.spec_from_file_location("capability_route_archive", HERE / "capability-route.py")
        route = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(route)
        listed = route.route_attempts("rt-00000000000000a1", self.jobs)
        self.assertEqual([(item["attempt_id"], item["status"]) for item in listed], [("att-a1", "done")])
        self.assertEqual(A.sweep(self.jobs, now_ns=NOW, force=True)["removed"], 1)
        with patch_split(route, "_route_chain_module", return_value=None):
            self.assertEqual(route.resolve_route_argument("rt-00000000000000a1", self.jobs), route_file)
            self.assertEqual(route.attempt_route_file("att-a1", self.jobs), route_file)
        self.assertEqual(route.route_attempts("rt-00000000000000a1", self.jobs), listed)   # `status` still lists it
        local = self.root.parent / "local-jobs.log"
        local.write_text(moved + "\n")
        self.assertEqual(D.reconcile_local_registry(self.jobs, local), (0, 0))
        self.assertEqual(self.live(), [keep])

    def test_registry_readers_see_exactly_the_kept_rows_after_the_rewrite(self):
        import dispatch_registry_cache as C
        from dispatch_contract import parse_registry_metadata
        keep = [row("att-c1", route="rt-00000000000000c3"), row("att-c2", days_ago=0, status="open",
                                                               route="rt-00000000000000c3")]
        self.write([row("att-a1"), row("att-a2", parent_attempt_id="att-a1")] + keep)
        before = C.registry_view(self.jobs)
        self.assertEqual(len(before.lines), 4)
        A.sweep(self.jobs, now_ns=NOW, force=True)
        after = C.registry_view(self.jobs)   # the same process's cached view notices the rewrite
        self.assertEqual(list(after.lines), keep)
        # A plain reader (what an older release does) parses the same rows.
        plain = [parse_registry_metadata(line.split("\t")[5])["attempt_id"]
                 for line in self.jobs.read_text().splitlines()]
        self.assertEqual(plain, ["att-c1", "att-c2"])
        self.assertEqual(os.stat(self.jobs).st_mode & 0o777, 0o600)


if __name__ == "__main__":
    unittest.main()
