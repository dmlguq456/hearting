#!/usr/bin/env python3
"""Refreshing a closed cycle whose raw tree was deleted in place after approval, or moved (§47 D-137).

The history is read back from the recorder's own files: one line for each retired tree, whether the
cycle was sealed with a bundle descriptor or with one row per file."""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
import dataclasses
import hashlib
import importlib.util
import json
from pathlib import Path
import shutil
import unittest
from unittest import mock

import artifact_directory_bundle as B
import artifact_history as H
import artifact_lifecycle as L
import artifact_producer as P
import artifact_raw_audit as A
from split_module_fixture import patch_split

spec = importlib.util.spec_from_file_location(
    "refresh_producer_fixture", Path(__file__).with_name("artifact_producer.test.py"))
F = importlib.util.module_from_spec(spec)
spec.loader.exec_module(F)

RAW = "artifacts/raw-results"
MARKER = B.DESCRIPTOR_DIRECTORY + "/raw-results" + B.RETIRED_SUFFIX
LISTING = B.DESCRIPTOR_DIRECTORY + "/raw-results.retired.files.tsv"
PLACE = {"kind": "raw-data-root", "path": "ProjA/campaigns/camp/cycle/raw-results"}


class RetiredTreeRefreshTests(F.ProducerTestBase):
    FILES = {f"chunks/c{i}.npz": b"chunk %d" % i for i in range(6)} | {"releases/v1.bin": b"release"}

    def setUp(self):
        super().setUp()
        interval = mock.patch.dict(os.environ, {P.CHECKPOINT_INTERVAL_ENV: "0"})
        interval.start()
        self.addCleanup(interval.stop)

    def closed(self, *, bundled, primary=None):
        """A closed cycle with a report and a raw tree: one descriptor, or one row for each raw file."""
        self.activate()
        route, route_file, result = self.begin()
        self.write_output(result, "reports/final_report.md", b"report\n")
        for name, data in self.FILES.items():
            self.write_output(result, f"raw-results/{name}", data)
        self.close(route, route_file)
        if bundled:
            P.finalize(self.root, cycle_id=result["cycle_id"], primary=primary)
        else:
            with patch_split(P, "_scan_directory_bundles", return_value=[]):      # what an older producer sealed
                P.finalize(self.root, cycle_id=result["cycle_id"])
        self.cycle_id, self.cycle = result["cycle_id"], Path(result["cycle_dir"])
        self.assertEqual([path for path in self.rows() if path.startswith(RAW + "/")],
                         [primary] if primary else [] if bundled else sorted(f"{RAW}/{name}" for name in self.FILES))
        self.tree = B.scan_tree(self.cycle, RAW)
        self.before = set(self.history())

    def document(self):
        return json.loads((self.cycle / "manifest.json").read_text(encoding="utf-8"))

    def rows(self):
        return {row["locator"]["path"]: row for row in self.document()["artifact_revisions"]}

    def history(self):
        folder = self.root / ".runtime/artifact-producer/v1/history"
        events = [json.loads(path.read_text(encoding="utf-8")) for path in folder.rglob("hevt_*.jsonl")]
        return {event["event_id"]: event for event in events}

    def lines(self):
        """What the refreshes since the close wrote, as (operation, path below the cycle)."""
        prefix = self.cycle.relative_to(self.root).as_posix() + "/"
        return sorted((event["operation"], event["target"]["path"].removeprefix(prefix))
                      for key, event in self.history().items() if key not in self.before)

    def mark(self, kept=(), leaves=None, **changed):
        leaves = self.tree.leaves if leaves is None else leaves
        listing = "".join(f"{leaf.path}\t{leaf.size}\t{leaf.digest[7:]}\n" for leaf in leaves).encode()
        (self.cycle / B.DESCRIPTOR_DIRECTORY).mkdir(parents=True, exist_ok=True)
        (self.cycle / LISTING).write_bytes(listing)
        (self.cycle / MARKER).write_text(json.dumps({
            **self.tree.body, "schema": B.RETIRED_SCHEMA, "kept": list(kept),
            "file_list": {"path": LISTING, "sha256": hashlib.sha256(listing).hexdigest()},
            "reason": "끝남", "deleted_on": "2026-12-23", "approval": "R1 지워", "rebuild": "없음", "deleted_with": [],
            **changed}, ensure_ascii=False), encoding="utf-8")

    def delete(self, *names):
        for name in names or [leaf.path for leaf in self.tree.leaves]:
            (self.cycle / RAW / name).unlink()

    def refresh(self, **kwargs):
        return P.refresh_cycle(self.root, self.cycle_id, **{"trigger": "explicit", **kwargs})

    def audited(self):
        """The folders of the cycle the raw data audit calls retired."""
        parts = self.cycle.relative_to(self.root).parts
        return [line["path"].removeprefix("/".join(parts) + "/") for line in A._described_bundles(str(self.root), parts)
                if line.get("retired")]

    def chunks(self):
        return [name for name in self.FILES if name.startswith("chunks/")]

    def test_a_retired_tree_is_one_history_line_in_either_kind_of_cycle(self):
        for bundled in (True, False):
            for publish in ("refresh", "finalize"):
                with self.subTest(bundled=bundled, publish=publish):
                    self.doCleanups()
                    self.setUp()
                    self.closed(bundled=bundled)
                    self.mark()
                    shutil.rmtree(self.cycle / RAW)
                    self.assertEqual(self.audited(), [RAW])       # by the rows, still there
                    if publish == "refresh":
                        self.assertEqual(self.refresh()["status"], "emitted")
                    else:
                        self.assertTrue(P.finalize(self.root, cycle_id=self.cycle_id)["refreshed"])
                    self.assertEqual(self.lines(), [("delete", RAW)])
                    (line,) = [event for key, event in self.history().items() if key not in self.before]
                    self.assertEqual(line["before"], {"digest": self.tree.body["tree_digest"],
                                                      "bytes": self.tree.body["total_bytes"]})
                    self.assertEqual(line["after"], {"value": {"retired": MARKER, "files": 7, "kept": 0}})
                    rows = self.rows()
                    self.assertEqual([path for path in rows if path.startswith(RAW + "/")], [])
                    self.assertTrue({MARKER, LISTING, "artifacts/reports/final_report.md"} <= rows.keys())
                    self.assertEqual(B.DESCRIPTOR_DIRECTORY + "/raw-results.json" in rows, bundled)
                    self.assertEqual(L.verify_artifact_revisions(self.document(), self.cycle), ())
                    self.assertEqual(self.audited(), [RAW])       # and by what is left once they have gone
                    # Nothing more to say the next time, by either way in.
                    self.assertEqual(self.refresh()["status"], "unchanged")
                    self.assertFalse(P.finalize(self.root, cycle_id=self.cycle_id)["refreshed"])
                    self.assertEqual(self.lines(), [("delete", RAW)])

    def new_lines(self):
        return [event for key, event in self.history().items() if key not in self.before]

    def test_a_moved_tree_is_one_move_line_with_its_new_place(self):
        for bundled in (True, False):
            for publish in ("refresh", "finalize"):
                with self.subTest(bundled=bundled, publish=publish):
                    self.doCleanups()
                    self.setUp()
                    self.closed(bundled=bundled)
                    self.mark(moved_to=PLACE)
                    self.assertEqual(self.refresh()["retiring"], [RAW])       # the marker first, nothing moved yet
                    self.assertEqual(self.lines(), [])
                    away = Path(self.root).parent / "_agent_raw" / PLACE["path"]
                    away.parent.mkdir(parents=True)
                    shutil.move(str(self.cycle / RAW), str(away))
                    if publish == "refresh":
                        self.assertEqual(self.refresh()["changes"]["retired"][0]["moved_to"], PLACE)
                    else:
                        self.assertTrue(P.finalize(self.root, cycle_id=self.cycle_id)["refreshed"])
                    self.assertEqual(self.lines(), [("move", RAW)])
                    (line,) = self.new_lines()
                    self.assertEqual(line["before"], {"digest": self.tree.body["tree_digest"],
                                                      "bytes": self.tree.body["total_bytes"]})
                    self.assertEqual(line["after"], {"value": {"retired": MARKER, "files": 7, "kept": 0, "moved_to": PLACE}})
                    self.assertIn(line, list(H.iter_events(self.root)))       # what reads the lines back takes it
                    self.assertEqual(L.verify_artifact_revisions(self.document(), self.cycle), ())
                    self.assertEqual(self.audited(), [RAW])
                    self.assertEqual(self.refresh()["status"], "unchanged")
                    self.assertFalse(P.finalize(self.root, cycle_id=self.cycle_id)["refreshed"])
                    self.assertEqual(self.lines(), [("move", RAW)])

    def test_a_whole_checkpoint_folder_moves_in_one_line_and_says_what_stayed(self):
        folder = "artifacts/experiments/e1/checkpoints-r3"
        self.activate()
        route, route_file, result = self.begin()
        self.write_output(result, "reports/final_report.md", b"report\n")
        names = ("best.pt", "resume/a/model.pt", "resume/a/state.json")
        for name in names:
            self.write_output(result, f"experiments/e1/checkpoints-r3/{name}", name.encode())
        self.close(route, route_file)
        P.finalize(self.root, cycle_id=result["cycle_id"])
        self.cycle_id, self.cycle = result["cycle_id"], Path(result["cycle_dir"])
        self.before = set(self.history())
        leaves = tuple(B.Leaf(name, "sha256:" + hashlib.sha256(name.encode()).hexdigest(), len(name), ()) for name in names)
        self.tree = B.Tree(folder, leaves, (), {
            "directory": {"kind": "cycle-relative", "path": folder}, "file_count": 3, "total_bytes": sum(map(len, names)),
            "tree_digest": B._tree_digest((leaf.path, leaf.digest, leaf.size) for leaf in leaves),
            "digest_algorithm": B.ALGORITHM}, b"", "")
        self.mark(kept=["best.pt"], moved_to=PLACE)
        shutil.rmtree(self.cycle / folder / "resume")
        self.assertEqual(self.refresh()["status"], "emitted")
        self.assertEqual(self.lines(), [("move", folder)])
        self.assertEqual(self.new_lines()[0]["after"]["value"], {"retired": MARKER, "files": 2, "kept": 1, "moved_to": PLACE})
        self.assertEqual([path for path in self.rows() if path.startswith(folder)], [folder + "/best.pt"])

    def test_a_place_too_long_for_the_line_is_kept_before_the_rest_and_never_loses_the_line(self):
        """The recorder drops a line whose value is over its limit; the marker has whatever the line cannot hold."""
        for length, whole in ((420, True), (900, False)):
            with self.subTest(length=length):
                self.doCleanups()
                self.setUp()
                self.closed(bundled=True)
                place = {**PLACE, "path": "ProjA/" + "가" * ((length - 6) // 3)}
                self.mark(moved_to=place)
                self.delete()
                self.refresh()
                self.assertEqual(self.lines(), [("move", RAW)])
                after = self.new_lines()[0]["after"]
                self.assertEqual(after if whole else set(after), {"value": {"moved_to": place}} if whole else {"digest", "bytes"})
                self.assertEqual(self.new_lines()[0]["target"]["id"], self.rows()[MARKER]["artifact_id"])

    def test_a_release_that_does_not_know_moves_says_deleted_once_and_the_marker_keeps_the_place(self):
        """Servers update at different times: such a release reads the marker as a deletion (it skips the unknown key)."""
        read = B.read_retired
        for bundled in (True, False):
            with self.subTest(bundled=bundled):
                self.doCleanups()
                self.setUp()
                self.closed(bundled=bundled)
                self.mark(moved_to=PLACE)
                self.delete()
                with mock.patch.object(B, "read_retired", side_effect=lambda *a: dataclasses.replace(read(*a), moved_to=None)):
                    self.assertEqual(self.refresh()["status"], "emitted")
                self.assertEqual(self.refresh()["status"], "unchanged")
                self.assertEqual(self.lines(), [("delete", RAW)])
                self.assertEqual(L.verify_artifact_revisions(self.document(), self.cycle), ())
                parts = self.cycle.relative_to(self.root).parts
                (line,) = [row for row in A._described_bundles(str(self.root), parts) if row.get("retired")]
                self.assertEqual(line["retirement"]["moved_to"], PLACE)

    def test_the_row_of_its_own_a_bundled_file_has_leaves_in_the_same_line(self):
        self.FILES = {**self.FILES, "evidence.md": b"evidence"}
        self.closed(bundled=True, primary=RAW + "/evidence.md")
        self.mark()
        self.delete()
        self.assertEqual(self.refresh()["status"], "emitted")
        self.assertEqual(self.lines(), [("delete", RAW)])
        self.assertNotIn(RAW + "/evidence.md", self.rows())
        self.assertEqual(L.verify_artifact_revisions(self.document(), self.cycle), ())

    def test_kept_files_stay_as_they_were(self):
        for bundled in (True, False):
            with self.subTest(bundled=bundled):
                self.doCleanups()
                self.setUp()
                self.closed(bundled=bundled)
                kept = self.rows().get(RAW + "/releases/v1.bin")
                self.mark(kept=["releases/v1.bin"])
                self.delete(*self.chunks())
                self.assertEqual(self.refresh()["changes"]["retired"][0]["kept"], 1)
                self.assertEqual(self.lines(), [("delete", RAW)])
                self.assertEqual(self.rows().get(RAW + "/releases/v1.bin"), kept)
                self.assertEqual(L.verify_artifact_revisions(self.document(), self.cycle), ())

    def test_while_files_are_still_being_deleted_nothing_is_written(self):
        for bundled in (True, False):
            with self.subTest(bundled=bundled):
                self.doCleanups()
                self.setUp()
                self.closed(bundled=bundled)
                first = (self.cycle / "manifest.json").read_bytes()
                self.mark()
                for names in ((), self.chunks()[:3]):
                    if names:
                        self.delete(*names)
                    result = self.refresh()
                    self.assertEqual((result["status"], result["retiring"]), ("unchanged", [RAW]))
                    self.assertFalse(P.finalize(self.root, cycle_id=self.cycle_id)["refreshed"])
                self.assertEqual((self.cycle / "manifest.json").read_bytes(), first)
                self.assertEqual(self.lines(), [])
                self.delete(*self.chunks()[3:], "releases/v1.bin")
                self.assertEqual(self.refresh()["status"], "emitted")
                self.assertEqual(self.lines(), [("delete", RAW)])

    def test_a_marker_already_recorded_as_an_ordinary_file_still_retires_its_tree(self):
        for bundled in (True, False):
            with self.subTest(bundled=bundled):
                self.doCleanups()
                self.setUp()
                self.closed(bundled=bundled)
                self.mark()
                listing = (self.cycle / LISTING).read_bytes()
                (self.cycle / LISTING).unlink()           # the marker was written before its list
                self.refresh()
                self.assertEqual(self.lines(), [("add", MARKER)])
                (self.cycle / LISTING).write_bytes(listing)
                self.assertEqual(self.refresh()["status"], "unchanged")
                self.delete()
                self.assertEqual(self.refresh()["status"], "emitted")
                self.assertEqual(self.lines(), [("add", MARKER), ("delete", RAW)])
                self.assertEqual(self.refresh()["status"], "unchanged")
        with self.subTest("a release that did not know markers recorded both"):
            self.doCleanups()
            self.setUp()
            self.closed(bundled=False)
            self.mark()
            with patch_split(P, "_observe_retired", return_value=[]):
                self.refresh()
            self.delete()
            self.refresh()
            self.assertEqual(self.lines(), [("add", LISTING), ("add", MARKER), ("delete", RAW)])

    def test_a_run_that_ends_before_the_marker_still_writes_one_line(self):
        self.closed(bundled=False)
        self.mark()
        self.delete()
        for _ in range(12):
            result = self.refresh(trigger="turn-end", budget=P.RefreshBudget(max_walk_entries=1))
            if result["status"] == "unchanged" and result["complete"]:
                break
        self.assertEqual(self.lines(), [("delete", RAW)])

    def test_a_list_path_without_its_folder_stops_nothing_else_of_the_cycle(self):
        for bundled in (True, False):
            with self.subTest(bundled=bundled):
                self.doCleanups()
                self.setUp()
                self.closed(bundled=bundled)
                self.mark()
                body = json.loads((self.cycle / MARKER).read_text(encoding="utf-8"))
                body["file_list"]["path"] = LISTING.rsplit("/", 1)[1]
                (self.cycle / MARKER).write_text(json.dumps(body), encoding="utf-8")
                (self.cycle / "artifacts/reports/new.md").write_bytes(b"new\n")
                self.assertEqual(self.refresh()["status"], "emitted")
                self.assertEqual(self.lines(), [("add", LISTING), ("add", MARKER), ("add", "artifacts/reports/new.md")])
                (self.cycle / "artifacts/reports/new.md").write_bytes(b"newer\n")
                again = P.finalize(self.root, cycle_id=self.cycle_id)
                self.assertEqual((again["refreshed"], again.get("deferred")), (True, None))
                self.assertEqual(L.verify_artifact_revisions(self.document(), self.cycle), ())
                # Deleted on that marker all the same, the check says which file is wrong.
                self.delete()
                self.refresh()
                self.assertNotIn(("delete", RAW), self.lines())
                if bundled:
                    self.assertEqual(L.verify_artifact_revisions(self.document(), self.cycle), (f"retired-marker-invalid:{MARKER}",))

    def test_a_marker_of_a_folder_with_nothing_sealed_in_it_retires_nothing(self):
        for bundled in (True, False):
            with self.subTest(bundled=bundled):
                self.doCleanups()
                self.setUp()
                self.closed(bundled=bundled)
                for folder in ("artifacts/reports", "artifacts/raw-result", RAW + "/chunks"):
                    self.mark(directory={"kind": "cycle-relative", "path": folder})
                    result = self.refresh()
                    self.assertEqual((result.get("retiring"), result["changes"].get("retired")), (None, None), folder)
                    self.assertEqual(self.audited(), [], folder)
                    self.assertFalse(P.finalize(self.root, cycle_id=self.cycle_id)["refreshed"])
                self.assertEqual({operation for operation, _path in self.lines()}, {"add", "update"})
                self.assertEqual({path for _operation, path in self.lines()}, {MARKER, LISTING})
                # The marker put right: it is understood before anything is deleted, and one line follows.
                self.mark()
                self.assertEqual(P.finalize(self.root, cycle_id=self.cycle_id)["retiring"], [RAW])
                before = self.lines()
                self.delete()
                self.refresh()
                self.assertEqual(self.lines(), sorted([*before, ("delete", RAW)]))

    def test_without_a_marker_or_with_a_wrong_one_every_file_is_a_line_as_before(self):
        deleted = sorted(("delete", f"{RAW}/{name}") for name in self.FILES)
        for name, wrong, extra in (("none", None, []),
                                   ("wrong", {"file_count": 6}, [("add", LISTING), ("add", MARKER)]),
                                   ("place", {"moved_to": {**PLACE, "path": "/" + PLACE["path"]}},
                                    [("add", LISTING), ("add", MARKER)])):
            with self.subTest(name):
                self.doCleanups()
                self.setUp()
                self.closed(bundled=False)
                if wrong:
                    self.mark(**wrong)
                self.delete()
                self.assertNotIn("retired", self.refresh()["changes"])
                self.assertEqual(self.lines(), extra + deleted)

    def test_a_marker_that_is_not_the_sealed_bundles_does_not_retire_it(self):
        self.closed(bundled=True)
        less = self.tree.leaves[1:]
        self.mark(leaves=less, file_count=len(less), total_bytes=sum(leaf.size for leaf in less),
                  tree_digest=B._tree_digest((leaf.path, leaf.digest, leaf.size) for leaf in less))
        self.delete()
        self.assertNotIn("retired", self.refresh()["changes"])
        self.assertEqual(self.lines(), [("add", LISTING), ("add", MARKER)])
        self.assertEqual(L.verify_artifact_revisions(self.document(), self.cycle), (f"retired-marker-mismatch:{MARKER}",))

    def test_a_file_the_list_has_with_other_bytes_is_a_line_of_its_own(self):
        """The list is of what was deleted; a file that had changed since the seal is not the sealed one."""
        self.closed(bundled=False)
        (self.cycle / RAW / "chunks/c0.npz").write_bytes(b"rewritten")
        self.tree = B.scan_tree(self.cycle, RAW)
        self.mark()
        self.delete()
        self.refresh()
        self.assertEqual(self.lines(), [("delete", RAW), ("delete", f"{RAW}/chunks/c0.npz")])

    def test_a_folder_of_another_name_with_rows_of_its_own_can_retire_too(self):
        self.closed(bundled=False)
        self.mark(leaves=[leaf for leaf in self.tree.leaves if leaf.path.startswith("chunks/")])
        rows = [(leaf.path.removeprefix("chunks/"), leaf.digest, leaf.size) for leaf in self.tree.leaves
                if leaf.path.startswith("chunks/")]
        listing = "".join(f"{path}\t{size}\t{digest[7:]}\n" for path, digest, size in rows).encode()
        (self.cycle / LISTING).write_bytes(listing)
        body = json.loads((self.cycle / MARKER).read_text(encoding="utf-8"))
        body.update(directory={"kind": "cycle-relative", "path": RAW + "/chunks"}, file_count=len(rows),
                    total_bytes=sum(row[2] for row in rows), tree_digest=B._tree_digest(rows),
                    file_list={"path": LISTING, "sha256": hashlib.sha256(listing).hexdigest()})
        (self.cycle / MARKER).write_text(json.dumps(body), encoding="utf-8")
        shutil.rmtree(self.cycle / RAW / "chunks")
        self.assertEqual(self.refresh()["status"], "emitted")
        self.assertEqual(self.lines(), [("delete", RAW + "/chunks")])
        self.assertIn(RAW + "/releases/v1.bin", self.rows())


if __name__ == "__main__":
    unittest.main()
