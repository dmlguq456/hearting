#!/usr/bin/env python3
"""Refreshing a closed cycle whose raw tree was deleted in place after approval, or moved (§47 D-137),
and the record a first close leaves of raw data kept outside the artifact root (§47 D-138).
A first close that was stopped goes on from the files it had read, outside and in the cycle's own bundles.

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
import tempfile
import unittest
from unittest import mock

import artifact_directory_bundle as B
import artifact_history as H
import artifact_lifecycle as L
import artifact_producer as P
import artifact_producer_manifest as M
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


LOCATION = B.DESCRIPTOR_DIRECTORY + "/raw-data.location.json"
FILES = B.DESCRIPTOR_DIRECTORY + "/raw-data.files.tsv"


class OutsideRawDataTests(F.ProducerTestBase):
    KEPT = {"outputs/a.npz": b"a" * 40, "outputs/음원 1.wav": b"wave", ".claude_reports/run.log": b"", "eval.bin": b"\0\1"}

    def setUp(self):
        super().setUp()
        interval = mock.patch.dict(os.environ, {P.CHECKPOINT_INTERVAL_ENV: "0"})
        interval.start()
        self.addCleanup(interval.stop)
        place = tempfile.TemporaryDirectory(prefix="raw-data-")
        self.addCleanup(place.cleanup)
        self.place = Path(place.name).resolve()
        self.raw = self.place / "first"
        self.raw.mkdir()
        self.set_root(self.raw)

    def set_root(self, path):
        config = Path(os.environ["XDG_CONFIG_HOME"]) / "hearting/compute-hosts.yaml"
        config.parent.mkdir(exist_ok=True)
        config.write_text(f"schema_version: 1\nraw_data_root: {path}\nhosts:\n", encoding="utf-8")

    def opened(self, kept=None, report=True):
        self.activate()
        route, route_file, result = self.begin()
        self.cycle_id, self.cycle = result["cycle_id"], Path(result["cycle_dir"]).resolve()
        if report:
            self.write_output(result, "reports/final_report.md", b"report\n")
        self.close(route, route_file)
        self.inner = self.cycle.relative_to(self.root.resolve()).as_posix()
        self.outside = self.raw / self.root.resolve().parent.name / self.inner
        for name, data in (self.KEPT if kept is None else kept).items():
            (self.outside / name).parent.mkdir(parents=True, exist_ok=True)
            (self.outside / name).write_bytes(data)

    def seal(self, **kwargs):
        self.sealed = P.finalize(self.root, cycle_id=self.cycle_id, **kwargs)
        self.document = json.loads((self.cycle / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(L.verify_artifact_revisions(self.document, self.cycle), ())
        return [row["locator"]["path"] for row in self.document["artifact_revisions"]]

    def location(self):
        return json.loads((self.cycle / LOCATION).read_text(encoding="utf-8"))

    def listed(self):
        rows = [line.split("\t") for line in (self.cycle / FILES).read_text(encoding="utf-8").splitlines()]
        return {path: (int(size), digest) for path, size, digest in rows}

    @staticmethod
    def on_disk(folder):
        return {path.relative_to(folder).as_posix(): (path.stat().st_size, hashlib.sha256(path.read_bytes()).hexdigest())
                for path in folder.rglob("*") if path.is_file() and not path.is_symlink()}

    def record_bytes(self):
        return {path.relative_to(self.cycle).as_posix(): (path.read_bytes(), path.stat().st_mtime_ns)
                for path in self.cycle.rglob("*") if path.is_file()}

    def test_a_first_close_lists_the_files_kept_outside(self):
        self.opened()
        self.assertEqual(self.seal(), ["artifacts/reports/final_report.md", LOCATION, FILES])
        self.assertEqual(self.sealed["raw_data_record"], LOCATION)
        self.assertEqual(self.listed(), self.on_disk(self.outside))
        self.assertEqual(len(self.listed()), len(self.KEPT))
        said = self.location()
        self.assertEqual(said["location"], {"kind": "raw-data-root",
                                            "path": f"{self.root.resolve().parent.name}/{self.inner}"})
        self.assertEqual((said["file_count"], said["total_bytes"], said["problem"]), (4, 46, None))
        self.assertEqual(said["file_list"], {
            "path": FILES, "sha256": hashlib.sha256((self.cycle / FILES).read_bytes()).hexdigest()})
        self.assertEqual(said["read_from"], {"path": str(self.outside), "host": os.uname().nodename})
        self.assertEqual(said["tree_digest"], B._tree_digest(
            (path, "sha256:" + digest, size) for path, (size, digest) in self.listed().items()))
        primary = [row["title"] for row in self.document["artifacts"] if row["role"] == "primary"]
        self.assertEqual(primary, ["reports/final_report.md"])
        # The raw data audit reads bundles from this folder: these two files are none.
        self.assertEqual(A._described_bundles(str(self.root), self.cycle.relative_to(self.root.resolve()).parts), [])

    def test_the_record_holds_after_the_raw_data_moved_and_one_setting_line_changed(self):
        self.opened()
        self.seal()
        before, history = self.record_bytes(), self.root / ".runtime/artifact-producer/v1/history"
        lines = sorted(history.rglob("hevt_*.jsonl"))
        second = self.place / "second/_agent_raw"
        shutil.copytree(self.raw, second)
        shutil.rmtree(self.raw)
        self.set_root(second)
        place = Path(self.setting()) / self.location()["location"]["path"]
        self.assertTrue(place.is_relative_to(second))
        self.assertEqual(self.on_disk(place), self.listed())
        again = B.read_outside(second, self.location()["location"]["path"])
        self.assertEqual(again.body["tree_digest"], self.location()["tree_digest"])
        self.assertEqual(again.listing, (self.cycle / FILES).read_bytes())
        P.finalize(self.root, cycle_id=self.cycle_id)
        P.refresh_cycle(self.root, self.cycle_id, trigger="explicit")
        self.assertEqual(self.record_bytes(), before)
        self.assertEqual(sorted(history.rglob("hevt_*.jsonl")), lines)

    def setting(self):
        import worker_bootstrap
        return worker_bootstrap.raw_data_root_setting()

    def in_assets(self):
        """Put this repository at `<home>/code/<repository>` beside `<home>/assets/`; its raw data folder there."""
        home = self.place / "Speech"
        repository = home / "code" / self.root.resolve().parent.name
        repository.parent.mkdir(parents=True)
        (home / "assets").mkdir()
        self.root.resolve().parent.rename(repository)
        self.addCleanup(lambda: repository.exists() and repository.rename(self.root.parent))
        self.old_root, self.root = self.root, repository / self.root.name
        self.addCleanup(setattr, self, "root", self.old_root)
        self.cycle = self.root / self.inner
        hosts = self.place / "hosts.yaml"                  # the fixture's own config moved with the repository
        hosts.write_text(f"raw_data_root: {self.raw}\n", encoding="utf-8")
        setting = mock.patch.dict(os.environ, {"COMPUTE_HOSTS_CONFIG": str(hosts)})
        setting.start()
        self.addCleanup(setting.stop)
        return home / "assets/raw" / repository.name

    def test_the_record_holds_after_the_folder_moved_whole_below_assets(self):
        import worker_bootstrap
        self.opened()
        self.seal()
        place, before = self.in_assets(), self.record_bytes()
        place.parent.mkdir()
        (self.raw / place.name).rename(place)
        found = Path(worker_bootstrap.raw_data_dir_resolution(self.root, "")[0])
        self.assertEqual(found, place)
        said = self.location()["location"]["path"]
        self.assertEqual(self.on_disk(found.parent / said), self.listed())
        again = B.read_outside(found.parent, said)
        self.assertEqual((again.body["tree_digest"], again.listing),
                         (self.location()["tree_digest"], (self.cycle / FILES).read_bytes()))
        self.assertEqual(self.record_bytes(), before)

    def test_a_first_close_lists_what_lies_below_assets_or_is_not_moved_there_yet(self):
        for moved in (True, False):
            with self.subTest(moved=moved):
                self.doCleanups()
                self.setUp()
                self.opened()
                place = self.in_assets()
                if moved:
                    place.parent.mkdir()
                    (self.raw / place.name).rename(place)
                    self.outside = place / self.inner
                prescan = mock.Mock(directory=self.cycle, cycle_id=self.cycle_id)
                import artifact_producer_manifest as M
                read = M._read_outside_raw_data(self.root, prescan)
                self.assertEqual(read.body["read_from"]["path"], str(self.outside))
                self.assertEqual(read.body["location"]["path"], f"{place.name}/{self.inner}")
                self.assertEqual((read.body["file_count"], read.body["problem"]), (4, None))
                shutil.rmtree(self.outside)
                self.assertIsNone(M._read_outside_raw_data(self.root, prescan))

    def test_a_closed_cycle_is_never_given_the_record_or_another_one(self):
        for kept, change in (({}, self.KEPT), (self.KEPT, {"outputs/a.npz": b"other", "late.bin": b"late"})):
            with self.subTest(kept=len(kept)):
                self.doCleanups()
                self.setUp()
                self.opened(kept=kept)
                self.seal()
                before = self.record_bytes()
                for name, data in change.items():
                    (self.outside / name).parent.mkdir(parents=True, exist_ok=True)
                    (self.outside / name).write_bytes(data)
                with mock.patch.object(B, "read_outside", side_effect=AssertionError("a closed cycle was looked at")):
                    P.refresh_cycle(self.root, self.cycle_id, trigger="explicit")
                    P.refresh_sweep(self.root, first_cycle_id=self.cycle_id)
                    P.checkpoint(self.root, cycle_id=self.cycle_id)
                    self.assertEqual(P.finalize(self.root, cycle_id=self.cycle_id)["status"], "already-sealed")
                self.assertEqual(self.record_bytes(), before)

    def test_without_raw_data_outside_the_manifest_is_as_it_was(self):
        for case in ("no setting", "nothing kept", "an empty folder"):
            with self.subTest(case):
                self.doCleanups()
                self.setUp()
                self.opened(kept={})
                if case == "no setting":
                    (Path(os.environ["XDG_CONFIG_HOME"]) / "hearting/compute-hosts.yaml").unlink()
                if case == "an empty folder":
                    (self.outside / "outputs").mkdir(parents=True)
                self.assertEqual(self.seal(), ["artifacts/reports/final_report.md"])
                self.assertNotIn("raw_data_record", self.sealed)
                self.assertFalse((self.cycle / B.DESCRIPTOR_DIRECTORY).exists())

    def test_a_close_ends_and_says_why_when_the_files_cannot_be_read(self):
        def gone():
            shutil.rmtree(self.raw)

        def closed_off():
            self.outside.chmod(0)
            self.addCleanup(lambda: self.outside.exists() and self.outside.chmod(0o755))

        def bad_name():
            (self.outside / "two\nlines.bin").write_bytes(b"x")

        def not_utf8():
            (self.outside / os.fsdecode(b"\xff.bin")).write_bytes(b"x")

        def linked_away():
            moved = self.place / "elsewhere"
            self.outside.rename(moved)
            self.outside.symlink_to(moved)

        cases = [(gone, "raw-data-unreadable"), (bad_name, "tree-locator-invalid"), (not_utf8, "raw-data-unreadable"),
                 (linked_away, "tree-ancestor-unsafe")]
        if os.geteuid():
            cases.append((closed_off, "tree-ancestor-unsafe"))
        for spoil, said in cases:
            with self.subTest(spoil.__name__):
                self.doCleanups()
                self.setUp()
                self.opened()
                spoil()
                self.assertEqual(self.seal(), ["artifacts/reports/final_report.md", LOCATION])
                record = self.location()
                self.assertTrue(record["problem"].startswith(said), record["problem"])
                self.assertEqual((record["file_count"], record["tree_digest"], record["file_list"]), (None, None, None))
                self.assertTrue(record["location"]["path"].endswith(self.inner))

    def test_a_link_is_left_out_and_named_and_the_other_files_are_listed(self):
        self.opened()
        (self.outside / "latest").symlink_to("outputs")
        self.assertIn(FILES, self.seal())
        self.assertEqual(self.location()["problem"], "symbolic links left out: 1, first latest")
        self.assertEqual(self.listed(), self.on_disk(self.outside))

    def test_the_files_are_read_with_no_lock_held(self):
        self.opened()
        real, seen = B.read_outside, []

        def look(*args, **kwargs):
            with P._refresh_lock(self.root, self.cycle_id, timeout=0), P._checkpoint_lock(self.root, self.cycle_id, timeout=0):
                P.artifact_admission._release_lock(self.root, P.artifact_admission._acquire_lock(self.root, 0))
            seen.append(args)
            return real(*args, **kwargs)

        with mock.patch.object(B, "read_outside", side_effect=look):
            self.assertIn(FILES, self.seal())
        self.assertEqual(len(seen), 1)

    def test_a_cycle_that_changes_meanwhile_does_not_have_the_raw_data_read_twice(self):
        self.opened()
        real, seen = B.read_outside, []

        def look(*args, **kwargs):
            seen.append(args)
            (self.cycle / "artifacts/reports/final_report.md").write_bytes(b"changed meanwhile\n")
            return real(*args, **kwargs)

        with mock.patch.object(B, "read_outside", side_effect=look):
            self.assertIn(FILES, self.seal())
        self.assertEqual(len(seen), 1)

    def test_a_background_close_reads_a_share_and_seals_without_the_list_past_it(self):
        for share, listed in ((64, True), (45, False)):
            with self.subTest(share=share):
                self.doCleanups()
                self.setUp()
                self.opened()                                    # 46 bytes
                budget = P.RefreshBudget(float("inf"), float("inf"), 20.0)
                with mock.patch.object(M, "BACKGROUND_RAW_DATA_BYTES", share):
                    self.assertEqual(FILES in self.seal(_scan_budget=budget), listed)
                self.assertEqual((self.location()["problem"] or "").startswith("tree-read-stopped"), not listed)

    def reads(self, wrong=None):
        """Every outside file hashed from here on, in order; `wrong(n)` runs before the n-th."""
        real, seen = B._hash_fd, []

        def hashed(fd, rel):
            seen.append(rel.rpartition(self.inner + "/")[2])
            if wrong is not None:
                wrong(len(seen))
            return real(fd, rel)

        patched = mock.patch.object(B, "_hash_fd", side_effect=hashed)
        patched.start()
        self.addCleanup(patched.stop)
        return seen

    def kept_outside(self):
        return sorted(path for path in P._read_refresh_state(self.root, self.cycle_id).get("files", {})
                      if path.startswith("/"))

    def test_a_background_close_out_of_time_is_put_off_and_the_next_ones_finish(self):
        import route_autoclose
        self.opened()
        seen = self.reads()
        for sweep in range(1, len(self.KEPT) + 1):               # storage so slow that each file outlasts the share
            budget, asked = P.RefreshBudget(float("inf"), float("inf"), 20.0), iter(range(0, 10_000, 100))
            with mock.patch.object(M, "time") as slow:
                slow.monotonic.side_effect = lambda: budget._started + next(asked)
                answer = P.finalize(self.root, cycle_id=self.cycle_id, _scan_budget=budget)
            self.assertEqual(len(seen), sweep, "each sweep reads one more file, none twice")
            if sweep < len(self.KEPT):
                self.assertEqual((answer["status"], answer["reason"]), ("deferred", "scan-budget"))
                self.assertEqual(P.read_cycle_record(self.root, self.cycle_id)["state"], "open")
                self.assertFalse((self.cycle / LOCATION).exists())
                self.assertEqual(len(self.kept_outside()), sweep)
        self.assertEqual(answer["status"], "sealed")
        self.assertEqual(self.listed(), self.on_disk(self.outside))
        self.assertIsNone(self.location()["problem"])
        self.assertEqual(self.kept_outside(), [])
        # The sweep itself leaves such a cycle open for its next pass, and never abandons it.
        with mock.patch.object(route_autoclose, "_closed_lineage", return_value=True), \
                mock.patch.object(P, "_finalize_route", return_value={"route_id": "rt-x"}), \
                mock.patch.object(P, "finalize", return_value={"status": "deferred"}) as asked:
            self.assertEqual(route_autoclose._seal_cycle(self.root, {"route_id": "rt-x"}, True, record={
                "cycle_id": self.cycle_id}, deadline=P.time.monotonic() + 20), "cycle-left-open:scan-in-progress")
            self.assertEqual(asked.call_count, 1)

    def test_a_stopped_close_goes_on_from_the_files_it_had_read(self):
        def killed(number):
            if number == 3:
                raise KeyboardInterrupt

        self.opened()
        seen = self.reads(killed)
        with mock.patch.object(M, "RAW_DATA_KEEP_SECONDS", 0), self.assertRaises(KeyboardInterrupt):
            P.finalize(self.root, cycle_id=self.cycle_id)
        self.assertEqual(len(self.kept_outside()), 2)
        changed = self.outside / seen[0]
        changed.write_bytes(b"written again since")
        first, seen[:] = list(seen), [None] * 3                  # past the kill
        self.assertIn(FILES, self.seal())
        self.assertEqual(sorted(seen[3:]), sorted(set(self.KEPT) - {first[1]}), "one read before is not read again")
        self.assertEqual(self.listed(), self.on_disk(self.outside))
        self.assertEqual(self.kept_outside(), [])

    def test_a_close_its_own_files_refuse_neither_reads_nor_writes(self):
        self.opened()
        (self.cycle / "stray.bin").write_bytes(b"outside artifacts/")
        with mock.patch.object(B, "read_outside", side_effect=AssertionError("read for a refused close")):
            with self.assertRaisesRegex(P.ProducerError, "output-invalid"):
                P.finalize(self.root, cycle_id=self.cycle_id)
        self.assertFalse((self.cycle / B.DESCRIPTOR_DIRECTORY).exists())
        (self.cycle / "stray.bin").rename(self.cycle / "final_report.md")      # a report there is adopted
        self.assertIn(FILES, self.seal())
        self.assertEqual(self.sealed["root_report_moves"][0]["to"], "artifacts/final_report.md")

    def test_a_cycle_with_only_raw_data_is_sealed_and_one_with_nothing_is_not(self):
        self.opened(report=False)
        self.assertEqual(self.seal(), [LOCATION, FILES])
        self.doCleanups()
        self.setUp()
        self.opened(kept={}, report=False)
        shutil.rmtree(self.raw)
        self.assertEqual(P.finalize(self.root, cycle_id=self.cycle_id)["status"], "no-lineage")

    def test_what_a_stopped_close_left_is_written_again_and_a_file_of_another_origin_is_kept(self):
        self.opened()
        folder = self.cycle / B.DESCRIPTOR_DIRECTORY
        folder.mkdir(parents=True)
        (self.cycle / LOCATION).write_text(json.dumps({"schema": B.LOCATION_SCHEMA}), encoding="utf-8")
        (self.cycle / FILES).write_text("old\n", encoding="utf-8")
        self.assertEqual(self.seal(), ["artifacts/reports/final_report.md", LOCATION, FILES])
        self.assertEqual(self.listed(), self.on_disk(self.outside))
        self.doCleanups()
        self.setUp()
        self.opened()
        (self.cycle / B.DESCRIPTOR_DIRECTORY).mkdir(parents=True)
        (self.cycle / FILES).write_text("someone's own\n", encoding="utf-8")
        second = [path.replace("raw-data.", "raw-data-2.") for path in (LOCATION, FILES)]
        self.assertEqual(sorted(self.seal()), sorted(["artifacts/reports/final_report.md", FILES, *second]))
        self.assertEqual((self.cycle / FILES).read_text(encoding="utf-8"), "someone's own\n")

    def test_a_record_that_cannot_be_written_does_not_stop_the_close(self):
        self.opened()
        with patch_split(P, "_write_atomic", side_effect=self.no_space(P._write_atomic)):
            self.assertEqual(self.seal(), ["artifacts/reports/final_report.md"])
        self.assertIn("no space", self.sealed["raw_data_record"])
        self.assertEqual(list((self.cycle / B.DESCRIPTOR_DIRECTORY).iterdir()), [])

    @staticmethod
    def no_space(real):
        def write(path, *args, **kwargs):
            if path.name.startswith("raw-data.files"):
                raise OSError("no space")
            return real(path, *args, **kwargs)
        return write

    def test_an_execution_cycle_of_the_request_records_its_own_files(self):
        self.opened()
        member = self.outside / "_internal/executions/cyc_x"
        member.mkdir(parents=True)
        (member / "big.bin").write_bytes(b"the execution's")
        self.seal()
        self.assertEqual(sorted(self.listed()), sorted(self.KEPT))


class ResumedBundleReadTests(F.ProducerTestBase):
    """The first close reads a tree of the cycle itself (`raw-results`) from where an earlier one stopped (§47 D-125)."""
    # Descriptor bytes of the 2,000 files below, as closed before a close could go on from an earlier one.
    DESCRIPTOR = "9bb9f0bf590af886f525c7257948809383af8aa2d39c7691bdf2ed31463d19d2"

    def opened(self, count):
        """An open cycle with a report and `count` raw files; `self.seen` gets each raw file as it is hashed."""
        self.activate()
        route, route_file, result = self.begin()
        self.cycle_id, self.cycle = result["cycle_id"], Path(result["cycle_dir"])
        for number in range(count):
            self.write_output(result, f"raw-results/d{number % 20:02d}/f{number:05d}.bin", b"payload %d\n" % number)
        self.write_output(result, "reports/final_report.md", b"report\n")
        self.close(route, route_file)
        self.seen, self.wrong = [], lambda number: None
        real = B._hash_fd

        def hashed(fd, rel):
            self.wrong(len(self.seen) + 1)
            self.seen.append(rel)
            return real(fd, rel)

        patched = mock.patch.object(B, "_hash_fd", side_effect=hashed)
        patched.start()
        self.addCleanup(patched.stop)

    def background(self, max_bytes=float("inf"), max_seconds=float("inf")):
        return P.finalize(self.root, cycle_id=self.cycle_id,
                          _scan_budget=P.RefreshBudget(float("inf"), max_bytes, max_seconds))

    def descriptor(self):
        return hashlib.sha256((self.cycle / B.DESCRIPTOR_DIRECTORY / "raw-results.json").read_bytes()).hexdigest()

    def kept(self):
        return sorted(path for path in P._read_refresh_state(self.root, self.cycle_id).get("files", {})
                      if path.startswith(RAW + "/"))

    def assert_sealed(self, answer):
        self.assertEqual(answer["status"], "sealed")
        document = json.loads((self.cycle / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(L.verify_artifact_revisions(document, self.cycle), ())
        self.assertEqual(self.kept(), [], "a sealed cycle's bundle is not read again")

    def test_a_background_close_stops_at_its_limit_and_the_next_ones_finish_the_tree(self):
        self.opened(2000)
        answers = []
        while not answers or answers[-1]["status"] == "deferred" and len(answers) < 20:
            answers.append(self.background(max_bytes=4000))
            if len(answers) == 1:
                self.assertEqual((answers[0]["status"], answers[0].get("reason")), ("deferred", "scan-budget"))
                self.assertEqual(P.read_cycle_record(self.root, self.cycle_id)["state"], "open")
                self.assertFalse((self.cycle / B.DESCRIPTOR_DIRECTORY).exists())
                self.assertEqual(self.kept(), sorted(self.seen))
        self.assertEqual((len(self.seen), len(set(self.seen))), (2000, 2000), "each file is hashed once in all")
        self.assertEqual(self.descriptor(), self.DESCRIPTOR)
        self.assert_sealed(answers[-1])

    def test_a_close_without_a_limit_reads_the_tree_at_once_into_the_same_descriptor(self):
        self.opened(2000)
        answer = P.finalize(self.root, cycle_id=self.cycle_id)
        self.assertEqual((len(self.seen), self.descriptor()), (2000, self.DESCRIPTOR))
        self.assert_sealed(answer)

    def test_a_background_close_with_no_time_left_still_reads_one_more_file(self):
        self.opened(4)
        for close in range(1, 5):
            answer = self.background(max_seconds=0.0)
            self.assertEqual((len(self.seen), answer["status"]), (close, "deferred"))
        answer = self.background(max_bytes=0)                    # the report was the one file left
        self.assertEqual(len(self.seen), 4)
        self.assert_sealed(answer)

    def test_a_stopped_close_goes_on_from_the_files_it_had_read(self):
        def interrupted(number):
            if number == 9:
                raise KeyboardInterrupt

        self.opened(12)
        self.wrong = interrupted
        with self.assertRaises(KeyboardInterrupt):
            P.finalize(self.root, cycle_id=self.cycle_id)
        first = list(self.seen)
        self.assertEqual((len(first), self.kept()), (8, sorted(first)))
        (self.cycle / first[0]).write_bytes(b"written again since")
        (self.cycle / first[1]).unlink()
        self.wrong = lambda number: None
        self.seen.clear()
        answer = P.finalize(self.root, cycle_id=self.cycle_id)
        self.assertEqual((len(self.seen), set(self.seen) & set(first)), (5, {first[0]}), "only what is left or changed")
        self.assert_sealed(answer)

    def test_a_killed_close_leaves_what_it_kept_on_the_way(self):
        self.opened(12)
        self.wrong = lambda number: os._exit(9) if number == 9 else None
        with mock.patch.object(M, "RAW_DATA_KEEP_SECONDS", 0):
            child = os.fork()
            if not child:
                try:
                    P.finalize(self.root, cycle_id=self.cycle_id)
                finally:
                    os._exit(1)
            self.assertEqual(os.waitstatus_to_exitcode(os.waitpid(child, 0)[1]), 9)
        kept = self.kept()
        self.assertEqual(len(kept), 8)
        self.wrong = lambda number: None
        answer = P.finalize(self.root, cycle_id=self.cycle_id)
        self.assertEqual((len(self.seen), set(self.seen) & set(kept)), (4, set()))
        self.assert_sealed(answer)


class ManyFilesFolderTests(F.ProducerTestBase):
    """A folder whose files would take 2,000 manifest rows is one bundle, whatever its name (§47 D-139)."""

    def opened(self, files, many=10, evidence=None):
        """An open cycle with a report and `files` (path below artifacts/ -> bytes), closed route and all.

        `evidence` is the one of them the route's last step is closed on."""
        patched = mock.patch.object(B, "MANY_ROWS", many)
        patched.start()
        self.addCleanup(patched.stop)
        if not hasattr(self, "cycle"):
            self.activate()
        route, route_file = self.route(slug=f"many-files-{getattr(self, 'number', 0)}")
        self.number = getattr(self, "number", 0) + 1
        result = P.begin(self.root, route_file=route_file, capability="autopilot-code", intensity="direct",
                         campaign_key=f"many-files-{self.number}")
        self.cycle_id, self.cycle = result["cycle_id"], Path(result["cycle_dir"])
        for name, data in {"report.md": b"report\n", **files}.items():
            self.write_output(result, name, data)
        self.route_ = route
        if evidence is None:
            return self.close(route, route_file)
        (node,) = [node for node in route["nodes"] if node.get("terminal") is True]
        self.assertEqual(node.get("dispatch_depth", 0), 0)
        F.R.write_completion_marker(route, node, node["id"], self.cycle / "artifacts" / evidence)
        F.R.close_route(route, route_file, commit="a" * 40, summary="evidence in the cycle")

    @staticmethod
    def flat(folder, count, suffix="png"):
        return {f"{folder}/f{number:05d}.{suffix}": b"%d" % number for number in range(count)}

    def finalize(self, **kwargs):
        return P.finalize(self.root, cycle_id=self.cycle_id, **kwargs)

    def document(self):
        return json.loads((self.cycle / "manifest.json").read_text(encoding="utf-8"))

    def sealed(self, **kwargs):
        """Close; (paths of the file rows, folders of the bundles), after the sealed files were verified."""
        self.assertEqual(self.finalize(**kwargs)["status"], "sealed")
        return self.recorded()

    def recorded(self):
        document = self.document()
        self.assertEqual(L.verify_artifact_revisions(document, self.cycle), ())
        bundles = {row["artifact_id"]: row["title"] for row in document["artifacts"] if row["type"] == "directory-bundle"}
        rows = {row["locator"]["path"][len("artifacts/"):] for row in document["artifact_revisions"]
                if row["artifact_id"] not in bundles}
        return rows, sorted(bundles.values())

    def test_a_test_run_of_nine_thousand_files_leaves_a_small_manifest(self):
        files = {}
        for name in ("browser-full", "baseline-full", "baseline-full-broken-env"):
            for number in range(3001):
                files[f"dev_logs/{name}/runs/r{number % 60:02d}/f{number:05d}.json"] = b"%d" % number
            files.update({f"dev_logs/{name}/runs/r00/.publication.lock": b"", f"dev_logs/{name}/runs/r01/page.html": b"<p>",
                          f"dev_logs/{name}/results.tsv": b"a\tb\n", f"dev_logs/{name}/run.log": b"log\n"})
        self.opened(files, many=B.MANY_ROWS)
        rows, bundles = self.sealed()
        self.assertEqual(bundles, sorted({name.partition("/runs/")[0] + "/runs" for name in files if "/runs/" in name}))
        self.assertEqual(rows, {"report.md", *(name for name in files if "/runs/" not in name)})
        self.assertLess((self.cycle / "manifest.json").stat().st_size, 100_000)

    def test_a_reader_s_document_keeps_its_folder_listed_and_not_the_pictures_beside_it(self):
        self.opened({**self.flat("plans", 12), **self.flat("plans/figures", 12), "plans/Guide.PDF": b"%PDF"})
        rows, bundles = self.sealed()
        self.assertEqual((rows, bundles), ({"report.md", "plans/Guide.PDF", *self.flat("plans", 12)}, ["plans/figures"]))
        # In a folder for what tests and runs leave behind, a document keeps nothing out.
        for folder in ("dev_logs", "x/evidence", "runs", "checkpoints-r3", "x/tmp"):
            with self.subTest(folder):
                self.opened({**self.flat(folder, 12), f"{folder}/deep/index.html": b"<p>"})
                self.assertEqual(self.sealed(), ({"report.md"}, [folder]))

    def test_the_primary_keeps_its_folder_listed_wherever_it_is(self):
        for folder, below in (("dev_logs", "{cycle}/artifacts/"), ("pictures", "")):
            with self.subTest(folder):
                self.opened({**self.flat(folder, 12), f"{folder}/summary.txt": b"what it means"})
                rows, bundles = self.sealed(primary=f"{below.format(cycle=self.cycle)}{folder}/summary.txt")
                self.assertEqual((rows, bundles), ({"report.md", f"{folder}/summary.txt", *self.flat(folder, 12)}, []))
                (self.cycle / f"artifacts/{folder}/summary.txt").write_bytes(b"corrected after the close")
                self.finalize()
                self.assertEqual(L.verify_artifact_revisions(self.document(), self.cycle), ())
        # raw-results keeps its one bundle, and the primary in it a row of its own.
        self.opened({**self.flat("raw-results", 12), "raw-results/summary.txt": b"what it means"})
        self.assertEqual(self.sealed(primary="artifacts/raw-results/summary.txt"),
                         ({"report.md", "raw-results/summary.txt"}, ["raw-results"]))

    def sealed_on_evidence_in_a_bundle(self):
        """A closed cycle whose evidence is in the bundle `test_logs`, with a row of its own there."""
        self.opened({"spec/prd.md": b"# v1\n", **self.flat("test_logs", 2000), "test_logs/test_report.md": b"ok\n"},
                    many=B.MANY_ROWS, evidence="test_logs/test_report.md")
        self.listed = {"report.md", "spec/prd.md", "test_logs/test_report.md"}
        self.assertEqual(self.sealed(), (self.listed, ["test_logs"]))

    def test_a_cycle_with_a_row_in_a_bundle_is_brought_up_to_date_when_it_is_closed_again(self):
        self.sealed_on_evidence_in_a_bundle()
        (self.cycle / "artifacts/spec/prd.md").write_bytes(b"# v2\n")
        answer = self.finalize()
        self.assertEqual((answer["refreshed"], answer["changes"]["modified"], answer["changes"]["removed"]),
                         (True, ["artifacts/spec/prd.md"], []))
        self.assertEqual(self.recorded(), (self.listed, ["test_logs"]))

    def test_a_cycle_with_a_row_in_a_bundle_can_publish_its_corrected_spec(self):
        self.sealed_on_evidence_in_a_bundle()
        (self.cycle / "artifacts/spec/prd.md").write_bytes(b"# v2\n")
        self.assertEqual(P.admit_shared(self.root, cycle_id=self.cycle_id, kind="spec", source="spec", key="many-files",
                                        allow_new_reference=True)["status"], "admitted")
        self.assertEqual(self.recorded(), (self.listed, ["test_logs"]))

    def test_a_route_that_continues_a_cycle_with_a_row_in_a_bundle_records_what_it_changed(self):
        self.sealed_on_evidence_in_a_bundle()
        follow = F.R.build_continuation_route(self.route_, resume_from_node="inline", requested_boundary="inline",
                                              reason="follow-up", artifact_root=self.root)
        follow_file = F.R.canonical_route_path(self.root, follow["route_id"])
        F.R.publish_continuation_route(follow, self.route_, follow_file)
        self.assertTrue(F.R.bind_continuation_cycle(self.root, self.route_, follow)["bound"])
        (self.cycle / "artifacts/report.md").write_bytes(b"corrected by the next route\n")
        self.close(follow, follow_file)
        self.assertTrue(self.finalize()["refreshed"])
        self.assertEqual(self.recorded(), (self.listed, ["test_logs"]))
        self.assertIn(follow["route_id"], [row["route_id"] for row in self.document()["routes"]])

    def test_a_primary_in_raw_results_does_not_keep_the_cycle_from_being_brought_up_to_date(self):
        self.opened({**self.flat("raw-results", 3), "raw-results/summary.txt": b"what it means"})
        self.sealed(primary="artifacts/raw-results/summary.txt")
        (self.cycle / "artifacts/report.md").write_bytes(b"corrected\n")
        self.assertTrue(self.finalize()["refreshed"])
        self.assertEqual(self.recorded(), ({"report.md", "raw-results/summary.txt"}, ["raw-results"]))

    def test_raw_results_in_a_folder_of_many_files_can_be_deleted_after_approval_alone(self):
        self.opened({**self.flat("dev_logs", 12), **self.flat("dev_logs/x/raw-results", 5, "npz")})
        rows, bundles = self.sealed()
        self.assertEqual((rows, bundles), ({"report.md", *self.flat("dev_logs", 12)}, ["dev_logs/x/raw-results"]))
        self.tree = B.scan_tree(self.cycle, "artifacts/dev_logs/x/raw-results")
        RetiredTreeRefreshTests.mark(self)
        shutil.rmtree(self.cycle / "artifacts/dev_logs/x")
        (retired,) = self.finalize()["changes"]["retired"]
        self.assertEqual((retired["path"], retired["files"]), ("artifacts/dev_logs/x/raw-results", 5))
        self.assertEqual(self.recorded()[1], ["dev_logs/x/raw-results"])

    def test_a_cycle_that_would_keep_no_row_lists_the_folder_of_the_primary_it_chooses(self):
        for files, listed, bundles in (
                (self.flat("tmp", 12), self.flat("tmp", 12), []),
                ({**self.flat("dev_logs", 12), "dev_logs/notes.md": b"n", **self.flat("dev_logs/runs", 12)},
                 {**self.flat("dev_logs", 12), "dev_logs/notes.md": b"n"}, ["dev_logs/runs"]),
                # Another file keeps a row, so the chosen primary may go into the bundle.
                ({**self.flat("dev_logs/runs", 12), "dev_logs/runs/notes.md": b"n", "dev_logs/run.log": b"l"},
                 {"dev_logs/run.log": b"l"}, ["dev_logs/runs"])):
            with self.subTest(sorted(files)[-1]):
                self.opened(files)
                (self.cycle / "artifacts/report.md").unlink()
                self.assertEqual(self.sealed(), (set(listed), bundles))

    def test_what_a_person_opens_is_a_document_and_a_table_is_not(self):
        for name, document in (("index.htm", True), ("final.docx", True), ("Slides.PPTX", True),
                               ("table.xlsx", False), ("table.csv", False)):
            with self.subTest(name):
                self.opened({**self.flat("deliver", 12), f"deliver/{name}": b"x"})
                rows, bundles = self.sealed()
                self.assertEqual((f"deliver/{name}" in rows, bundles), (document, [] if document else ["deliver"]))

    def test_a_folder_that_goes_away_before_the_lock_does_not_fail_the_close(self):
        self.opened(self.flat("tmp", 12))
        real, looks = P._prescan_cycle, []

        def looked(*args, **kwargs):
            scan = real(*args, **kwargs)
            looks.append(scan)
            if len(looks) == 1:
                self.assertEqual([tree.directory for tree in scan.bundles], ["artifacts/tmp"])
                shutil.rmtree(self.cycle / "artifacts/tmp")
            return scan

        with patch_split(P, "_prescan_cycle", side_effect=looked):
            self.assertEqual(self.sealed(), ({"report.md"}, []))
        self.assertEqual(len(looks), 2)

    def test_a_cycle_of_pictures_alone_keeps_the_ones_a_reader_can_open(self):
        self.opened({**self.flat("pictures", 12), **self.flat("tmp", 12)})
        (self.cycle / "artifacts/report.md").unlink()
        self.assertEqual(self.sealed(), (set(self.flat("pictures", 12)), ["tmp"]))
        self.assertEqual([row["title"] for row in self.document()["artifacts"] if row["role"] == "primary"],
                         ["pictures/f00000.png"])

    def test_rows_of_a_spec_source_stay_rows(self):
        files = self.flat("spec/part/_internal/versions", 12, "txt")
        self.opened(files)
        self.assertEqual(self.sealed(), ({"report.md", *files}, []))

    def test_no_close_is_refused_that_was_not_refused_before(self):
        def locked(folder):
            (folder / ".lock").write_bytes(b"x")
            (folder / ".lock").chmod(0)

        def hidden_name(folder):
            (folder / ".cache").mkdir()
            (folder / ".cache" / "bad|name").write_bytes(b"x")

        cases = {"hidden file": (lambda folder: (folder / ".lock").touch(), True),
                 "bad name in a hidden folder": (hidden_name, False), "link": (lambda folder: (folder / "l").symlink_to("x"), False),
                 "hidden pipe": (lambda folder: os.mkfifo(folder / ".pipe"), False),
                 "bad name": (lambda folder: (folder / "bad|name").touch(), None)}
        if os.geteuid():
            cases["hidden file nobody may read"] = (locked, False)
        for name, (put, bundled) in cases.items():
            for many in (float("inf"), 10):             # as before this rule, and now
                with self.subTest(name, many=many):
                    self.opened(self.flat("dev_logs/runs", 12), many=many)
                    put(self.cycle / "artifacts/dev_logs/runs")
                    if bundled is None:
                        with self.assertRaisesRegex(P.ProducerError, "output-invalid: .*bad\\|name"):
                            self.finalize()
                        continue
                    self.assertEqual(self.sealed(), (({"report.md"}, ["dev_logs/runs"]) if bundled and many == 10 else
                                                     ({"report.md", *self.flat("dev_logs/runs", 12)}, [])))

    def test_a_folder_that_moves_while_it_is_read_is_listed_and_no_file_is_read_twice(self):
        self.opened(self.flat("dev_logs/runs", 12))
        (self.cycle / "artifacts/dev_logs/runs/.beat").touch()
        read, real, real_plain = [], B._hash_fd, M._stream_file_facts

        def hashed(fd, rel):
            read.append(rel)
            (self.cycle / "artifacts/dev_logs/runs/.beat").write_text(str(len(read)))
            return real(fd, rel)

        def plain(path):
            read.append(Path(path).relative_to(self.cycle).as_posix())
            return real_plain(path)

        with mock.patch.object(B, "_hash_fd", side_effect=hashed), patch_split(P, "_stream_file_facts", side_effect=plain):
            self.assertEqual(self.sealed(), ({"report.md", *self.flat("dev_logs/runs", 12)}, []))
        read = [rel for rel in read if rel.endswith(".png")]
        self.assertEqual(sorted(read), sorted(set(read)))

    def test_files_that_moved_between_the_read_and_the_lock_are_all_in_the_record(self):
        self.opened(self.flat("dev_logs/runs", 12))
        folder = self.cycle / "artifacts/dev_logs/runs"
        record = P.read_cycle_record(self.root, self.cycle_id)
        real = B._hash_fd

        def moving(fd, rel):
            facts = real(fd, rel)
            (self.cycle / rel).write_bytes(b"moves while it is read again")
            return facts

        for name, change, hashed, bundles in (
                ("other bytes", lambda: (folder / "f00003.png").write_bytes(b"other bytes"), real, 1),
                ("moving on", lambda: (folder / "f00003.png").write_bytes(b"and other bytes"), moving, 0),
                ("fewer files", lambda: [(folder / f"f0000{number}.png").unlink() for number in range(4)], real, 0)):
            with self.subTest(name):
                scan = P._prescan_open_cycle(self.root, record, exclude_hidden=False, budget=None)
                self.assertEqual([tree.directory for tree in scan.bundles], ["artifacts/dev_logs/runs"])
                change()
                with mock.patch.object(B, "_hash_fd", side_effect=hashed):
                    P._reread_misses(scan, P._prescan_misses(self.cycle, scan, scan.paths))
                self.assertEqual(P._prescan_misses(self.cycle, scan, scan.paths), [])
                covered = {f"{tree.directory}/{leaf.path}" for tree in scan.bundles for leaf in tree.leaves}
                self.assertEqual(len(scan.bundles), bundles)
                self.assertEqual(covered | {rel for rel, _digest, _size in scan.facts},
                                 {"artifacts/report.md", *(f"artifacts/dev_logs/runs/{name}" for name in os.listdir(folder))})

    def test_a_refused_close_leaves_no_descriptor_behind_when_the_folder_is_listed_after_all(self):
        self.opened({**self.flat("dev_logs/runs", 12), **self.flat("dev_logs/x/raw-results", 2)})
        bundles = self.cycle / B.DESCRIPTOR_DIRECTORY
        with patch_split(P, "build_manifest", side_effect=P.ProducerError("manifest-invalid", "fixture")):
            with self.assertRaisesRegex(P.ProducerError, "manifest-invalid"):
                self.finalize()
        self.assertEqual(len(os.listdir(bundles)), 2)
        for number in range(4):
            (self.cycle / f"artifacts/dev_logs/runs/f0000{number}.png").unlink()
        self.assertEqual(self.sealed(), ({"report.md", *list(self.flat("dev_logs/runs", 12))[4:]}, ["dev_logs/x/raw-results"]))
        self.assertEqual(len(os.listdir(bundles)), 1)
        # The same with no bundle left at all.
        self.opened(self.flat("dev_logs/runs", 12))
        with patch_split(P, "build_manifest", side_effect=P.ProducerError("manifest-invalid", "fixture")):
            with self.assertRaisesRegex(P.ProducerError, "manifest-invalid"):
                self.finalize()
        shutil.rmtree(self.cycle / "artifacts/dev_logs")
        self.assertEqual(self.sealed(), ({"report.md"}, []))
        self.assertEqual(os.listdir(self.cycle / B.DESCRIPTOR_DIRECTORY), [])

    def test_files_an_open_cycle_had_published_one_by_one_go_into_the_bundle(self):
        marker = Path(os.environ["AGENT_HOME"]) / P.INTERIM_SUPPORT_MARKER      # the route's release publishes open cycles
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text("# fixture\n", encoding="utf-8")
        self.activate()
        route, route_file = self.route(slug="many-files-open")
        result = P.begin(self.root, route_file=route_file, capability="autopilot-code", intensity="direct",
                         campaign_key="many-files-open")
        self.cycle_id, self.cycle = result["cycle_id"], Path(result["cycle_dir"])
        for name, data in {"report.md": b"report\n", **self.flat("dev_logs/runs", 9, "json")}.items():
            self.write_output(result, name, data)
        with mock.patch.object(B, "MANY_ROWS", 10):
            self.assertEqual(P.checkpoint(self.root, cycle_id=self.cycle_id)["artifact_count"], 10)
            ledger = json.loads(P.reservation_path(self.root, self.cycle_id).read_text(encoding="utf-8"))["artifacts"]
            for number in range(9, 12):
                self.write_output(result, f"dev_logs/runs/f{number:05d}.json", b"later")
            self.close(route, route_file)
            self.assertEqual(self.sealed(), ({"report.md"}, ["dev_logs/runs"]))
        report = next(row for row in self.document()["artifact_revisions"] if row["locator"]["path"] == "artifacts/report.md")
        self.assertEqual(report["artifact_id"], ledger["artifacts/report.md"]["artifact_id"])

    def test_a_cycle_sealed_with_a_row_for_each_file_stays_as_it_is(self):
        files = self.flat("dev_logs/runs", 2005)
        self.opened(files, many=float("inf"))                 # what sealed it did not count
        self.assertEqual(self.sealed(), ({"report.md", *files}, []))
        before, rows = (self.cycle / "manifest.json").read_bytes(), self.document()["artifact_revisions"]
        with mock.patch.object(B, "MANY_ROWS", 2000), mock.patch.dict(os.environ, {P.CHECKPOINT_INTERVAL_ENV: "0"}):
            self.finalize()
            self.assertEqual((self.cycle / "manifest.json").read_bytes(), before)
            (self.cycle / "artifacts/report.md").write_bytes(b"corrected\n")
            self.finalize()
            self.assertNotEqual((self.cycle / "manifest.json").read_bytes(), before)
        after = self.document()["artifact_revisions"]
        self.assertEqual([row for row in after if "/runs/" in row["locator"]["path"]],
                         [row for row in rows if "/runs/" in row["locator"]["path"]])
        self.assertEqual(L.verify_artifact_revisions(self.document(), self.cycle), ())

    def test_a_background_close_reads_such_a_folder_from_where_it_stopped(self):
        self.opened(self.flat("dev_logs/runs", 12))
        read, real = [], B._hash_fd
        with mock.patch.object(B, "_hash_fd", side_effect=lambda fd, rel: read.append(rel) or real(fd, rel)):
            answers = []
            while "sealed" not in answers and len(answers) < 9:
                answers.append(self.finalize(_scan_budget=P.RefreshBudget(float("inf"), 5, float("inf")))["status"])
        self.assertEqual((answers[0], answers[-1], len(read), len(set(read))), ("deferred", "sealed", 12, 12))


if __name__ == "__main__":
    unittest.main()
