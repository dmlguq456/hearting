#!/usr/bin/env python3
"""A close reads what grows with the root before the admission lock, not under it.

Closing a cycle reads every finish slot (is this cycle's finish still running?) and every
cycle of its campaign (the index rows). Both are read with no lock held; under the lock only
what may have changed since is read again. `CloseLockReadsTest` counts the file opens made
while the lock is held; `WriteAfterTheReadTest` puts a write between the read and the lock
and expects the answer a full rescan gives.
"""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
import fcntl
import importlib.util
import json
import shutil
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import artifact_admission as adm  # noqa: E402
import artifact_locator as loc  # noqa: E402
import artifact_producer as P  # noqa: E402
import inline_finish  # noqa: E402

_spec = importlib.util.spec_from_file_location("close_lock_reads_producer_fixture",
                                               Path(__file__).with_name("artifact_producer.test.py"))
F = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = F
_spec.loader.exec_module(F)

_AUDIT = {"on": None}   # the open counter of the close being measured; an audit hook is never removed


def _audit(event, args):
    if event == "open" and _AUDIT["on"] is not None:
        _AUDIT["on"](args[0])


sys.addaudithook(_audit)


class CloseFixture(F.ProducerTestBase):
    def setUp(self):
        super().setUp()
        self.activate()
        self.root = self.root.resolve()
        self.n = 0
        self.slot_count = 0

    def begin(self, key="work"):
        self.n += 1
        gate = f"close-reads-{self.n}"
        route, route_file = self.route(slug=gate, gate_source=gate, campaign_key=key)
        result = P.begin(self.root, route_file=route_file, capability="autopilot-code", intensity="direct",
                         campaign_key=key, goal="fixture", _reconcile=False)
        return route, route_file, result

    def ready(self, key="work"):
        """A cycle whose route is closed: the next step is its first close."""
        route, route_file, result = self.begin(key)
        self.write_output(result)
        self.close(route, route_file)
        record = P.read_cycle_record(self.root, result["cycle_id"])
        binding = {name: record[name] for name in ("campaign_id", "cycle_id", "producer_id", "route_id",
                                                   "route_hash")}
        binding["cycle_record_digest"] = P.dispatch_terminal_commit.cycle_identity_digest(record)
        return result, binding

    def slot(self, name, cycle_id, state="finished"):
        """``cycle_id`` None is a journal finish, which names no cycle."""
        path = self.root / ".runtime/inline-finish/v1" / name / "finish.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        row = {"schema": "inline_finish_v1", "state": state, "intent": {"cycle_id": cycle_id}}
        if cycle_id is None:
            row = {"schema": "inline_finish_v2", "state": state, "intent": {"storage_kind": "journal"}}
        path.write_text(json.dumps(row), encoding="utf-8")
        return path

    def grow(self, *, cycles, slots):
        for _ in range(cycles):
            self.begin()
        for _ in range(slots):
            self.slot_count += 1
            self.slot(f"rt-{self.slot_count:016x}",
                      f"cyc_{self.slot_count:032x}" if self.slot_count % 3 else None)

    def close_exact(self, binding, *, between=None):
        """Close as `complete` does. ``between`` runs after what the close reads before the
        admission lock, just before it takes it. Returns the files opened and the campaign scans
        made while the lock was held."""
        opened, scans, ran = [], [], []
        root, routes = str(self.root), str(self.root / ".runtime/routes") + os.sep

        def count(path):
            # Route files are the route lineage check's, not what this file is about: it reads the
            # ones written since its own cache, one for each route this fixture just made.
            if (isinstance(path, (str, bytes)) and os.fsdecode(path).startswith(root)
                    and not os.fsdecode(path).startswith(routes) and adm.holds_lock(self.root)):
                opened.append(os.fsdecode(path))

        real_acquire, real_scan = adm._acquire_lock, loc.scan_campaign

        def acquire(*args, **kwargs):
            if between is not None and not ran:
                ran.append(True)
                _AUDIT["on"] = None
                between()
                _AUDIT["on"] = count
            return real_acquire(*args, **kwargs)

        def scan(*args, **kwargs):
            if adm.holds_lock(self.root) and _AUDIT["on"] is not None:
                scans.append(Path(args[1]).name)
            return real_scan(*args, **kwargs)

        with mock.patch.object(adm, "_acquire_lock", side_effect=acquire), \
                mock.patch.object(loc, "scan_campaign", side_effect=scan):
            _AUDIT["on"] = count
            try:
                sealed = P.finalize_exact_cycle(self.root, cycle_id=binding["cycle_id"], expected_binding=binding)
            finally:
                _AUDIT["on"] = None
        self.assertEqual(sealed["status"], "sealed")
        self.assertEqual(bool(ran), between is not None)
        return opened, scans

    def assert_index_matches_full_rescan(self):
        expected_json, expected_md = loc.expected_index_bytes(self.root)
        self.assertEqual((self.root / "campaigns/INDEX.json").read_bytes(), expected_json)
        self.assertEqual((self.root / "campaigns/INDEX.md").read_bytes(), expected_md)

    def status_of(self, cycle_id):
        return loc.parse_index_markdown((self.root / "campaigns/INDEX.md").read_bytes())[cycle_id]["status"]


class CloseLockReadsTest(CloseFixture):
    def _measure(self, between=lambda: None):
        """The same close in a small root and in one with many more cycles and finish slots."""
        counts, under_lock = [], []
        for cycles, slots in ((2, 3), (12, 30)):
            self.grow(cycles=cycles, slots=slots)
            write = between()
            result, binding = self.ready()
            opened, scans = self.close_exact(binding, between=write)
            self.assert_index_matches_full_rescan()
            self.assertEqual(self.status_of(result["cycle_id"]), "sealed")
            counts.append(len(opened))
            under_lock += scans
        small, big = counts
        self.assertLessEqual(big, small + 4, f"opens under the lock grew with the root: {counts}")
        self.assertEqual(under_lock, [], "a campaign was scanned under the lock")

    def test_opens_under_the_lock_do_not_grow_with_slots_and_cycles(self):
        self._measure()

    def test_another_start_in_the_campaign_after_the_read(self):
        self._measure(lambda: self.begin)

    def test_a_write_in_another_campaign_after_the_read(self):
        self._measure(lambda: lambda: self.begin("elsewhere"))

    def test_another_close_in_the_campaign_after_the_read(self):
        def between():
            result, binding = self.ready()

            def close_it():
                P.finalize_exact_cycle(self.root, cycle_id=result["cycle_id"], expected_binding=binding)
                self.assertEqual(self.status_of(result["cycle_id"]), "sealed")
            return close_it
        self._measure(between)

    def test_a_close_with_a_wait_limit_finds_the_lock_held_before_those_reads(self):
        """The background sweep never waits and a cancel waits briefly: held, both leave without them."""
        result, _binding = self.ready()

        def close(limit):
            with mock.patch.object(inline_finish, "settled_slots", wraps=inline_finish.settled_slots) as slots, \
                    mock.patch.object(loc, "scan_before_lock", wraps=loc.scan_before_lock) as scan:
                try:
                    status = P.finalize(self.root, cycle_id=result["cycle_id"], state="completed",
                                        lock_timeout=limit)["status"]
                except adm.AdmissionBusy:
                    status = "busy"
            return status, slots.call_count, scan.call_count

        path = adm._lock_file_path(self.root)
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a+b") as held:   # another process's lock: its own open file
            fcntl.flock(held, fcntl.LOCK_EX)
            for limit in (0, 0.2):
                self.assertEqual(close(limit), ("busy", 0, 0), limit)
        self.assertEqual(close(0), ("sealed", 1, 1))
        self.assertFalse(adm.holds_lock(self.root))


class StartKeepsItsScanTest(CloseFixture):
    def test_another_start_during_the_scan_does_not_scan_the_campaign_again(self):
        """A start scans its campaign with no lock held. Starts that join the campaign meanwhile
        make it ask again; it keeps that scan and reads only their cycles."""
        self.grow(cycles=4, slots=0)
        real_prepare, real_scan = loc.prepare_index_update, loc.scan_campaign
        joined, scans, inside = [], [], []

        def prepare(*args, **kwargs):
            update = real_prepare(*args, **kwargs)
            if not inside and len(joined) < 2:
                inside.append(True)
                joined.append(self.begin()[2]["cycle_id"])
                inside.pop()
            return update

        def scan(*args, **kwargs):
            if not inside:
                scans.append(Path(args[1]).name)
            return real_scan(*args, **kwargs)

        with mock.patch.object(loc, "prepare_index_update", side_effect=prepare), \
                mock.patch.object(loc, "scan_campaign", side_effect=scan):
            _route, _route_file, result = self.begin()
        self.assertEqual(len(joined), 2)
        self.assertEqual(len(scans), 1, scans)
        self.assert_index_matches_full_rescan()
        for cycle_id in (*joined, result["cycle_id"]):
            self.assertEqual(self.status_of(cycle_id), "open")


class WriteAfterTheReadTest(CloseFixture):
    def setUp(self):
        super().setUp()
        self.other = self.begin()[2]
        self.result, self.binding = self.ready()

    def _refused(self, write, error, reason):
        manifest = Path(self.result["cycle_dir"]) / "manifest.json"
        with self.assertRaisesRegex(error, reason):
            self.close_exact(self.binding, between=write)
        self.assertFalse(manifest.exists())
        self.assertEqual(P.read_cycle_record(self.root, self.result["cycle_id"])["state"], "open")

    # -- finish slots ---------------------------------------------------------------
    def test_a_finish_claimed_after_the_read_is_refused(self):
        self._refused(lambda: self.slot("rt-new", self.result["cycle_id"], "claimed"),
                      P.ProducerError, "finish-in-progress")

    def test_a_slot_that_had_no_record_is_read_again(self):
        (self.root / ".runtime/inline-finish/v1/rt-empty").mkdir(parents=True)
        self._refused(lambda: self.slot("rt-empty", self.result["cycle_id"], "claimed"),
                      P.ProducerError, "finish-in-progress")

    def test_this_cycles_slot_is_read_again(self):
        self.slot("rt-own", self.result["cycle_id"])
        self._refused(lambda: self.slot("rt-own", self.result["cycle_id"], "claimed"),
                      P.ProducerError, "finish-in-progress")

    def test_two_unfinished_finishes_are_ambiguous(self):
        self.slot("rt-one", self.result["cycle_id"])
        self._refused(lambda: [self.slot(name, self.result["cycle_id"], "claimed") for name in ("rt-one", "rt-two")],
                      inline_finish.InlineFinishError, "finish-cycle-ambiguous")

    def test_a_slot_folder_turned_into_a_link_is_unsafe(self):
        path = self.slot("rt-foreign", "cyc_" + "1" * 32)

        def link():
            away = self.root / ".runtime/away"
            path.parent.rename(away)
            path.parent.symlink_to(away, target_is_directory=True)
        self._refused(link, inline_finish.InlineFinishError, "finish-intent-unsafe")

    def test_a_record_corrupted_after_the_read_is_judged_under_the_lock(self):
        path = self.slot("rt-empty", "cyc_" + "1" * 32)
        path.unlink()
        self._refused(lambda: path.write_bytes(b"not-json"), inline_finish.InlineFinishError, "finish-intent-corrupt")

    # -- the campaign ---------------------------------------------------------------
    def _closes_as_a_full_rescan(self, write):
        self.close_exact(self.binding, between=write)
        self.assert_index_matches_full_rescan()

    def test_a_cycle_folder_renamed_by_hand(self):
        folder = Path(self.other["cycle_dir"])
        self._closes_as_a_full_rescan(lambda: folder.rename(folder.with_name("renamed-by-hand")))

    def test_a_cycle_folder_deleted_by_hand(self):
        self._closes_as_a_full_rescan(lambda: shutil.rmtree(self.other["cycle_dir"]))

    def test_a_cycle_folder_turned_into_a_link(self):
        folder = Path(self.other["cycle_dir"])

        def link():
            away = folder.with_name(".away")
            folder.rename(away)
            folder.symlink_to(away, target_is_directory=True)
        self._closes_as_a_full_rescan(link)

    def test_a_cycle_folder_moved_to_another_campaign(self):
        # A close looks at its own campaign only, so that campaign's lines are a full rescan's;
        # the campaign the folder went to is the next reconcile's.
        elsewhere = Path(self.begin("elsewhere")[2]["cycle_dir"]).parent
        folder = Path(self.other["cycle_dir"])
        self.close_exact(self.binding, between=lambda: folder.rename(elsewhere / folder.name))

        def lines(data):
            own = Path(self.result["cycle_dir"]).parent.relative_to(self.root).as_posix()
            return {key: row for key, row in loc.parse_index_markdown(data).items()
                    if row["path"] == own or row["path"].startswith(own + "/")}
        self.assertEqual(lines((self.root / "campaigns/INDEX.md").read_bytes()),
                         lines(loc.expected_index_bytes(self.root)[1]))

    def test_a_cycle_folder_copied_by_hand_is_refused(self):
        folder = Path(self.other["cycle_dir"])
        self._refused(lambda: shutil.copytree(folder, folder.with_name(folder.name + "-copy")),
                      loc.LocatorError, "locator-index-duplicate-id")

    def test_a_campaign_folder_copied_by_hand_is_refused(self):
        folder = Path(self.result["cycle_dir"]).parent
        self._refused(lambda: shutil.copytree(folder, folder.with_name(folder.name + "-copy")),
                      loc.LocatorError, "locator-index-duplicate-id")

    def test_a_folder_made_by_hand_beside_another_start(self):
        def write():
            self.begin()
            (Path(self.result["cycle_dir"]).parent / "made-by-hand" / "artifacts").mkdir(parents=True)
        self._closes_as_a_full_rescan(write)

    def test_a_title_changed_without_an_index_write(self):
        path = P.cycle_record_path(self.root, self.other["cycle_id"])

        def retitle():
            record = json.loads(path.read_text(encoding="utf-8"))
            spare = path.with_name(path.name + ".new")
            spare.write_text(json.dumps({**record, "title": "retitled after the read"}), encoding="utf-8")
            os.replace(spare, path)
        self._closes_as_a_full_rescan(retitle)


if __name__ == "__main__":
    unittest.main()
