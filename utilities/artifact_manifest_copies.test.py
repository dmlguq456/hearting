#!/usr/bin/env python3
"""What a closed cycle's refresh, receipts and index rebuild read of its earlier documents (§45 D-124)."""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
import gzip
import importlib.util
import json
from pathlib import Path
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import artifact_manifest as M
import artifact_manifest_copies as C
import artifact_producer_cycle_ops as OPS

spec = importlib.util.spec_from_file_location("copies_fixture", Path(__file__).with_name("artifact_producer.test.py"))
FX = importlib.util.module_from_spec(spec)
spec.loader.exec_module(FX)
P = FX.P
L = P.artifact_lifecycle
CYCLE = "cyc_" + "c" * 32


def pack(path):
    """Keep a copy the compressed way, in place of the plain file."""
    packed = path.with_name(path.name + ".gz")
    packed.write_bytes(gzip.compress(path.read_bytes()))
    os.utime(packed, ns=(path.stat().st_atime_ns, path.stat().st_mtime_ns))
    path.unlink()
    return packed


class CopiesTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)

    def copy(self, number, *, canonical=True, cycle=CYCLE):
        document = {"manifest_revision_id": f"mrev_{number:032x}", "cycle": {"cycle_id": cycle}, "n": number}
        path = self.folder / f"{document['manifest_revision_id']}.json"
        path.write_bytes(M.canonical_bytes(document) if canonical else json.dumps(document, indent=2).encode())
        os.utime(path, ns=(number, number))
        return path, document

    def numbers(self, **kwargs):
        return [document["n"] for document in C.Copies(self.folder, CYCLE, **kwargs)]

    def test_copies_come_latest_first_and_each_revision_once(self):
        paths = [self.copy(number)[0] for number in (1, 3, 2)]
        self.assertEqual(self.numbers(), [3, 2, 1])
        self.assertEqual(self.numbers(by_name=True), [1, 2, 3])
        self.assertEqual(self.numbers(without=["mrev_%032x" % 3]), [2, 1])
        plain = paths[1].read_bytes()
        packed = pack(paths[1])
        self.assertEqual(self.numbers(), [3, 2, 1])
        self.assertEqual(C.read(packed, CYCLE)[0], plain)  # the published bytes, not the stored ones
        paths[1].write_bytes(plain)
        self.assertEqual([C.revision_of(path) for path in C.files(self.folder)].count("mrev_%032x" % 3), 1)

    def test_what_is_not_this_cycles_document_is_skipped(self):
        path, _document = self.copy(1)
        self.copy(2, cycle="cyc_" + "d" * 32)
        (self.folder / "mrev_broken.json").write_text("{")
        (self.folder / "mrev_cut.json.gz").write_bytes(gzip.compress(b"{}" * 5000)[:-20])
        (self.folder / "mrev_noise.json.gz").write_bytes(b"not gzip")
        (self.folder / "renamed.json").write_bytes(path.read_bytes())
        (self.folder / "note.txt").write_text("x")
        (self.folder / ("mrev_%032x.json" % 9)).symlink_to(path)
        self.assertEqual(self.numbers(), [1])
        self.assertTrue(C.Copies(self.folder, CYCLE))
        self.assertFalse(C.Copies(self.folder, CYCLE, without=["mrev_%032x" % 1]))
        self.assertFalse(C.Copies(self.folder / "absent", CYCLE))

    def test_a_canonical_copy_is_found_without_parsing_the_others(self):
        documents = {number: self.copy(number, canonical=number != 1)[1] for number in range(1, 6)}
        with mock.patch.object(C, "_document", wraps=C._document) as parse:
            self.assertEqual(C.find(self.folder, CYCLE, M.manifest_digest(documents[2]))["n"], 2)
            self.assertEqual(parse.call_count, 1)
        self.assertEqual(C.find(self.folder, CYCLE, M.manifest_digest(documents[1]))["n"], 1)  # another formatting
        self.assertIsNone(C.find(self.folder, CYCLE, "sha256:" + "0" * 64))

    def test_a_replaced_copy_returns_the_bytes_that_matched_the_digest(self):
        path, document = self.copy(1)
        replacement = path.with_suffix(".next")
        replacement.write_bytes(M.canonical_bytes(dict(document, n=2)))
        read_bytes = C.read_bytes

        def read_then_replace(candidate):
            raw = read_bytes(candidate)
            if replacement.exists():
                replacement.replace(path)
            return raw

        with mock.patch.object(C, "read_bytes", side_effect=read_then_replace) as read:
            self.assertEqual(C.find(self.folder, CYCLE, M.manifest_digest(document)), document)
            read.assert_called_once_with(path)

    def names(self):
        return sorted(path.name for path in self.folder.iterdir())

    def test_packing_keeps_the_bytes_and_the_order_and_leaves_one_file(self):
        paths = [self.copy(number)[0] for number in (1, 2, 3)]
        paths[1].chmod(0o600)
        plain = paths[1].read_bytes()
        self.assertTrue(C.pack(paths[1]))
        packed = C.packed_path(paths[1])
        self.assertEqual(self.names(), sorted([paths[0].name, packed.name, paths[2].name]))
        self.assertEqual((packed.stat().st_mtime_ns, packed.stat().st_mode & 0o777), (2, 0o600))
        self.assertEqual(self.numbers(), [3, 2, 1])
        self.assertEqual(C.read_bytes(paths[1]), plain)  # a reader that listed the plain file before it went
        self.assertFalse(C.pack(paths[1]))
        self.assertFalse(C.pack(packed))
        self.assertEqual(C.read_bytes(packed), plain)
        with self.assertRaises(FileNotFoundError):
            C.read_bytes(self.folder / ("mrev_%032x.json" % 9))

    def test_a_copy_that_does_not_read_back_the_same_stays_plain(self):
        path = self.copy(1)[0]
        digest = C._packed_sha256
        for wrong in (None, "0" * 64):
            def readback(candidate):
                return digest(candidate) if candidate == C.packed_path(path) else wrong

            with mock.patch.object(C, "_packed_sha256", side_effect=readback):
                self.assertFalse(C.pack(path))
            self.assertEqual(self.names(), [path.name])
        with mock.patch.object(C.os, "replace", side_effect=OSError("disk full")):
            self.assertFalse(C.pack(path))
        self.assertEqual(self.names(), [path.name])

    def test_an_interrupted_packing_is_finished_and_a_bad_packed_file_replaced(self):
        path = self.copy(1)[0]
        plain = path.read_bytes()
        with mock.patch.object(C.Path, "unlink", side_effect=OSError("stopped here")):
            self.assertFalse(C.pack(path))
        self.assertEqual(self.names(), [path.name, C.packed_path(path).name])
        with mock.patch.object(C.gzip, "GzipFile", side_effect=AssertionError("packed again")) as write, \
                mock.patch.object(C, "_packed_sha256", return_value=C.hashlib.sha256(plain).hexdigest()):
            self.assertTrue(C.pack(path))
            write.assert_not_called()
        for broken in (gzip.compress(plain)[:-9], b""):
            with self.subTest(stored_size=len(broken)):
                path.write_bytes(plain)
                C.packed_path(path).write_bytes(broken)
                self.assertTrue(C.pack(path))
                self.assertEqual((self.names(), C.read_bytes(path)), ([C.packed_path(path).name], plain))

    def test_a_copy_changed_while_it_is_packed_stays(self):
        path = self.copy(1)[0]
        replace = os.replace

        def change(source, target):
            replace(source, target)
            path.write_bytes(b"{}")

        with mock.patch.object(C.os, "replace", side_effect=change):
            self.assertFalse(C.pack(path))
        self.assertEqual(path.read_bytes(), b"{}")

    def test_published_copy_must_still_match_the_plain_bytes_before_unlink(self):
        for changed in ("plain-same-mtime", "plain-new-mtime", "packed"):
            with self.subTest(changed=changed):
                path = self.folder / changed / ("mrev_%032x.json" % 1)
                path.parent.mkdir()
                packed = C.packed_path(path)
                raw = json.dumps({"cycle": {"cycle_id": "cyc_" + "1" * 32}, "manifest_revision_id": path.stem,
                                  "fixture": "a" * (1024 * 1024)}).encode()
                other = raw.replace(b"aaaa", b"bbbb", 1)
                path.write_bytes(raw)
                os.utime(path, (1, 1))
                before = path.stat()
                sync = C._sync_directory
                published = []

                def change_after_publication(directory):
                    sync(directory)
                    if published:
                        return
                    published.append(True)
                    self.assertEqual(gzip.decompress(packed.read_bytes()), raw)
                    if changed == "packed":
                        packed.write_bytes(gzip.compress(other))
                    else:
                        path.write_bytes(other)
                        if changed == "plain-same-mtime":
                            os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
                            self.assertEqual(path.stat().st_mtime_ns, before.st_mtime_ns)

                with mock.patch.object(C, "_sync_directory", side_effect=change_after_publication):
                    removed = C.pack(path)
                self.assertTrue(published)
                self.assertFalse(removed)
                self.assertEqual(path.read_bytes(), raw if changed == "packed" else other)
                self.assertEqual(gzip.decompress(packed.read_bytes()), other if changed == "packed" else raw)

    def test_revision_lookup_when_packing_finishes_after_listing(self):
        root = self.folder
        self.folder = L.manifest_snapshot_dir(root, CYCLE)
        self.folder.mkdir(parents=True)
        earlier, document = self.copy(1)
        self.copy(2)
        iterdir = Path.iterdir
        packed = False

        def interleave(directory):
            nonlocal packed
            yield from iterdir(directory)
            if directory == earlier.parent and not packed:
                packed = True
                self.assertTrue(C.pack(earlier))

        with mock.patch.object(Path, "iterdir", interleave):
            during = L.find_manifest_snapshot(root, CYCLE, manifest_revision_id=earlier.stem)
        self.assertTrue(packed)
        self.assertEqual(during, document)
        self.assertEqual(L.find_manifest_snapshot(root, CYCLE, manifest_revision_id=earlier.stem), document)

    def test_only_a_killed_packings_old_temporary_is_removed(self):
        path = self.copy(1)[0]
        old, young = self.folder / ".pack-old", self.folder / ".pack-young"
        old.write_text("x"), young.write_text("x")
        os.utime(old, (1, 1))
        self.assertTrue(C.pack(path))
        self.assertEqual(self.names(), [".pack-young", C.packed_path(path).name])

    def test_the_latest_a_small_and_a_packed_copy_are_not_worth_packing(self):
        paths = [self.copy(number)[0] for number in (1, 2, 3, 4)]
        pack(paths[1])
        self.assertEqual(C.superseded(self.folder), [])
        with mock.patch.object(C, "PACK_MIN_BYTES", 1):
            self.assertEqual(C.superseded(self.folder), [paths[0], paths[2]])
            self.assertEqual(C.superseded(self.folder / "absent"), [])


class ClosedCycleTest(FX.ProducerTestBase):
    def setUp(self):
        super().setUp()
        self.activate()
        route, route_file = self.route(slug="copies", campaign_key="copies")
        self.begun = P.begin(self.root, route_file=route_file, capability="autopilot-code", intensity="direct")
        self.cycle_id, self.folder = self.begun["cycle_id"], Path(self.begun["cycle_dir"])
        for name in ("REPORT.md", "a.md", "b.md", "c.md"):
            self.write_output(self.begun, "plans/cycle/" + name, name.encode())
        self.close(route, route_file)
        P.finalize(self.root, cycle_id=self.cycle_id)
        self.first = self.document()

    def document(self):
        return json.loads((self.folder / "manifest.json").read_text(encoding="utf-8"))

    def refresh(self, name, trigger="explicit"):
        """Delete one file and let the runtime publish the next document."""
        (self.folder / "artifacts/plans/cycle" / name).unlink()
        result = P.refresh_cycle(self.root, self.cycle_id, trigger=trigger)
        self.assertEqual(result["status"], "emitted", result)
        return self.document()

    def copy_files(self):
        return C.files(L.manifest_snapshot_dir(self.root, self.cycle_id))

    def test_a_refresh_does_not_read_the_copies_older_than_the_current_document(self):
        second = self.refresh("a.md")
        with mock.patch.object(C, "read", side_effect=AssertionError("an older copy was read")):
            self.refresh("b.md")
        (self.folder / "artifacts/plans/cycle/c.md").unlink()
        self.assertTrue(P.finalize(self.root, cycle_id=self.cycle_id)["refreshed"])
        self.assertEqual(len(self.copy_files()), 4)
        self.assertEqual(second["events"], self.document()["events"][:len(second["events"])])

    def test_a_lost_copy_does_not_stop_the_next_refresh(self):
        self.refresh("a.md")
        self.refresh("b.md")
        L.manifest_snapshot_path(self.root, self.cycle_id, self.first["manifest_revision_id"]).unlink()
        third = self.refresh("c.md")
        self.assertEqual(P.read_cycle_record(self.root, self.cycle_id)["manifest_digest"], M.manifest_digest(third))

    def test_compressed_copies_answer_as_the_plain_ones_do(self):
        self.refresh("a.md")
        current = self.refresh("b.md")
        before = P.artifact_admission.rebuild_index(self.root)
        plain = L.read_manifest_snapshots(self.root, self.cycle_id)
        for path in self.copy_files():
            if C.revision_of(path) != current["manifest_revision_id"]:
                pack(path)
        self.assertEqual(L.read_manifest_snapshots(self.root, self.cycle_id), plain)
        self.assertEqual(P.artifact_admission.rebuild_index(self.root), before)
        found = L.find_manifest_snapshot(
            self.root, self.cycle_id, manifest_revision_id=self.first["manifest_revision_id"])
        self.assertEqual(found, self.first)
        self.assertEqual(L.find_manifest_snapshot(
            self.root, self.cycle_id, manifest_digest=M.manifest_digest(self.first)), self.first)
        self.refresh("c.md")

    def stored(self):
        """How each document of the cycle is kept, in the order they were published."""
        return ["packed" if path.name.endswith(C.PACKED_SUFFIX) else "plain" for path in self.copy_files()[::-1]]

    def test_a_sweep_packs_what_was_superseded_but_not_the_completed_document(self):
        for name in ("a.md", "b.md", "c.md"):
            self.refresh(name)
        self.assertEqual(P.read_cycle_record(self.root, self.cycle_id)["completion"]["revision_id"],
                         self.first["manifest_revision_id"])
        before = P.artifact_admission.rebuild_index(self.root)
        self.assertEqual(P.refresh_sweep(self.root)["packed"], 0)  # these are small
        with mock.patch.object(C, "PACK_MIN_BYTES", 1):
            self.assertEqual(P.pack_superseded_copies(self.root, max_seconds=0), 0)
            journal = P.journal_path(self.root, self.cycle_id)
            journal.parent.mkdir(parents=True, exist_ok=True)
            journal.write_text("{}")
            self.assertEqual(P.pack_superseded_copies(self.root), 0)
            journal.unlink()
            self.assertEqual(P.pack_superseded_copies(self.root), 2)
            self.assertEqual(P.pack_superseded_copies(self.root), 0)
        self.assertEqual(self.stored(), ["plain", "packed", "packed", "plain"])
        self.assertEqual(P.artifact_admission.rebuild_index(self.root), before)
        import deliverables
        self.assertIsNotNone(deliverables.completion_snapshot(
            self.root, P.read_cycle_record(self.root, self.cycle_id))[0])

    def test_a_document_already_kept_packed_is_not_kept_again(self):
        second = self.refresh("a.md")
        self.refresh("b.md")
        path = L.manifest_snapshot_path(self.root, self.cycle_id, second["manifest_revision_id"])
        raw = path.read_bytes()
        self.assertTrue(C.pack(path))
        packed = C.packed_path(path)
        self.assertEqual(L.preserve_manifest_snapshot(self.root, self.cycle_id, raw), packed)
        self.assertFalse(path.exists())
        other = json.dumps(second, indent=2).encode()
        with self.assertRaises(L.LifecycleError) as refused:
            L.preserve_manifest_snapshot(self.root, self.cycle_id, other)
        self.assertEqual(refused.exception.code, "manifest-snapshot-conflict")
        OPS._keep_snapshot(self.root, self.cycle_id, other, second)  # the same document in another formatting
        with self.assertRaises(OPS.ProducerError):
            OPS._keep_snapshot(self.root, self.cycle_id, M.canonical_bytes(dict(second, routes=[])),
                             dict(second, routes=[]))
        packed.write_bytes(b"not gzip")
        self.assertEqual(L.preserve_manifest_snapshot(self.root, self.cycle_id, raw), path)
        self.assertEqual(path.read_bytes(), raw)

    def test_missing_stored_completion_record_protects_its_copy(self):
        import deliverables

        record_path = P.cycle_record_path(self.root, self.cycle_id)
        record = P.read_cycle_record(self.root, self.cycle_id)
        bound = L.manifest_snapshot_path(self.root, self.cycle_id, record["completion"]["revision_id"])
        expected = bound.read_bytes()
        self.assertEqual(deliverables.completion_snapshot(self.root, record), (self.first, None))
        self.write_output(self.begun, "plans/cycle/later.md", b"newer output\n")
        self.assertEqual(P.refresh_cycle(self.root, self.cycle_id, trigger="explicit")["status"], "emitted")
        self.assertNotEqual(self.document()["manifest_revision_id"], bound.stem)
        other = "other-cycle-for-root-sweep"
        _, route_path = self.route(slug=other, campaign_key=other)
        P.begin(self.root, route_file=route_path, capability="autopilot-code", intensity="direct")

        saved = record_path.with_suffix(".saved")
        record_path.replace(saved)
        try:
            reconstructed = P.read_cycle_record(self.root, self.cycle_id)
            self.assertEqual(reconstructed["state"], "sealed")
            self.assertNotIn("completion", reconstructed)
            with mock.patch.object(C, "PACK_MIN_BYTES", 1):
                self.assertEqual(P.refresh_sweep(self.root, trigger="turn-end")["status"], "swept")
        finally:
            saved.replace(record_path)

        self.assertEqual(C.read_bytes(bound), expected)
        self.assertTrue(bound.is_file())
        self.assertFalse(C.packed_path(bound).exists())
        self.assertEqual(deliverables.completion_snapshot(self.root, record), (self.first, None))

    def test_already_packed_completion_copy_answers_the_same_query(self):
        import deliverables

        record = P.read_cycle_record(self.root, self.cycle_id)
        revision = record["completion"]["revision_id"]
        bound = L.manifest_snapshot_path(self.root, self.cycle_id, revision)
        work = {"completion_revision_id": revision,
                "completion_link": f"__hearting_completion__/{self.cycle_id}/{revision}"}
        self.assertTrue(C.pack(bound))
        self.assertEqual(deliverables.completion_snapshot(self.root, record), (self.first, None))
        self.assertEqual(deliverables._completion_work_status(self.root, work), "verified")


if __name__ == "__main__":
    unittest.main()
