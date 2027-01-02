import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
import hashlib
import json
import os
import shutil
import tempfile
import time
import unittest
import unittest.mock
from pathlib import Path

import artifact_directory_bundle as B

CLOCK_TICK = 0.02   # longer than a kernel clock tick: two changes within one leave the same file times


class DirectoryBundleTests(unittest.TestCase):
    def test_descriptor_closed_canonical_vector(self):
        body = {"schema": B.SCHEMA, "directory": {"kind": "cycle-relative", "path": "artifacts/raw-results"},
                "file_count": 1, "total_bytes": 0, "tree_digest": "sha256:" + "0" * 64,
                "digest_algorithm": B.ALGORITHM}
        data = B.canonical_descriptor_bytes(body)
        self.assertEqual(data, json.dumps(body, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode())
        self.assertEqual(B.parse_descriptor(data), body)
        for bad in (data[:-1] + b",\"extra\":1}", data[:-2] + b"}}",
                    data.replace(b'"file_count":1', b'"file_count":true')):
            with self.assertRaises(B.DirectoryBundleError):
                B.parse_descriptor(bad)
        with self.assertRaises(B.DirectoryBundleError):
            B.parse_descriptor(b'{"schema":"x","schema":"y"}')

    def test_descriptor_independent_wire_vector_and_closed_negative_cases(self):
        body = {"schema": B.SCHEMA, "directory": {"kind": "cycle-relative", "path": "artifacts/raw-results"},
                "file_count": 1, "total_bytes": 0, "tree_digest": "sha256:" + "0" * 64,
                "digest_algorithm": B.ALGORITHM}
        expected = (b'{"digest_algorithm":"sha256-canonical-leaf-list/v1","directory":{"kind":"cycle-relative",'
                    b'"path":"artifacts/raw-results"},"file_count":1,"schema":"hearting-directory-bundle/v1",'
                    b'"total_bytes":0,"tree_digest":"sha256:' + b'0' * 64 + b'"}')
        self.assertEqual(B.canonical_descriptor_bytes(body), expected)
        invalid = (
            expected.replace(b'"file_count":1', b'"file_count":1.0'),
            expected.replace(b'"file_count":1', b'"file_count":NaN'),
            expected.replace(b'"file_count":1', b'"file_count":true'),
            expected[:-1] + b',"unknown":0}',
            expected.replace(b'artifacts/raw-results', b'raw-results'),
            expected.replace(b'raw-results', b'../outside'),
        )
        for raw in invalid:
            with self.subTest(raw=raw), self.assertRaises(B.DirectoryBundleError):
                B.parse_descriptor(raw)

    def test_selector_outermost_hidden_empty_and_names(self):
        with tempfile.TemporaryDirectory() as tmp:
            a = Path(tmp) / "artifacts"
            (a / ".hidden" / "raw-results" / "nested" / "raw-results").mkdir(parents=True)
            (a / "raw-results").mkdir()
            (a / "raw-results-file").write_text("ordinary")
            got = B.select_outermost(a)
            self.assertEqual(got, ("artifacts/.hidden/raw-results", "artifacts/raw-results"))
            (a / "raw-results" / "x.txt").write_bytes(b"abc")
            tree = B.scan_tree(Path(tmp), "artifacts/raw-results")
            self.assertEqual(tree.body["file_count"], 1)
            self.assertEqual(tree.leaves[0].digest, "sha256:" + hashlib.sha256(b"abc").hexdigest())

    def test_selector_prunes_only_when_candidate_policy_is_supplied(self):
        with tempfile.TemporaryDirectory() as tmp:
            artifacts = Path(tmp) / "artifacts"
            excluded = artifacts / "cache"
            excluded.mkdir(parents=True)
            (excluded / "raw-results").symlink_to("missing-target", target_is_directory=True)
            sibling = artifacts / "run" / "raw-results"
            sibling.mkdir(parents=True)
            (sibling / "result.txt").write_text("kept")
            seen = []

            def prune(path):
                seen.append(path)
                return path == excluded

            self.assertEqual(B.select_outermost(artifacts, prune_directory=prune),
                             ("artifacts/run/raw-results",))
            self.assertNotIn(excluded / "raw-results", seen)
            # The descriptor verifier's default selection retains its historical behavior.
            with self.assertRaises(B.DirectoryBundleError):
                B.select_outermost(artifacts)
            self.assertEqual(B.select_outermost(artifacts, prune_directory=lambda _path: True), ())

    def test_candidate_bundle_is_not_selected_when_a_descendant_is_pruned(self):
        with tempfile.TemporaryDirectory() as tmp:
            artifacts = Path(tmp) / "artifacts"
            raw = artifacts / "raw-results"
            (raw / "cache").mkdir(parents=True)
            (raw / "cache" / "CACHEDIR.TAG").write_bytes(b"marker")
            (raw / "cache" / "raw-results").symlink_to("missing", target_is_directory=True)
            (raw / "result.csv").write_text("kept")
            cache = raw / "cache"
            self.assertEqual(B.select_outermost(artifacts,
                                                prune_directory=lambda path: path == cache), ())
            # Historical verification without a candidate callback is unchanged.
            self.assertEqual(B.select_outermost(artifacts), ("artifacts/raw-results",))

    def test_candidate_symlinks_fall_back_without_changing_historical_selection(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            artifacts = root / "artifacts"
            raw = artifacts / "raw-results"
            raw.mkdir(parents=True)
            (raw / "result.csv").write_bytes(b"kept\n")
            external = root / "external"
            external.mkdir()
            (raw / "cache").symlink_to(external, target_is_directory=True)
            (raw / "missing").symlink_to(root / "absent")
            self.assertEqual(B.select_outermost(artifacts, prune_directory=lambda _path: False), ())
            self.assertEqual(B.select_outermost(artifacts), ("artifacts/raw-results",))
            with self.assertRaises(B.DirectoryBundleError) as caught:
                B.scan_tree(root, "artifacts/raw-results")
            self.assertEqual(caught.exception.code, "tree-symlink-forbidden")

            (artifacts / "nested").mkdir()
            (artifacts / "nested" / "raw-results").symlink_to(external, target_is_directory=True)
            self.assertEqual(B.select_outermost(artifacts, prune_directory=lambda _path: False), ())
            with self.assertRaises(B.DirectoryBundleError) as caught:
                B.select_outermost(artifacts)
            self.assertEqual(caught.exception.code, "raw-results-symlink")

    def test_published_descriptor_still_rejects_a_later_symlink(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            raw = root / "artifacts" / "raw-results"
            raw.mkdir(parents=True)
            (raw / "result.csv").write_bytes(b"kept\n")
            tree = B.scan_tree(root, "artifacts/raw-results")
            descriptor = root / "artifacts" / "bundle.json"
            descriptor.write_bytes(tree.descriptor)
            row = {"media_type": B.MEDIA_TYPE, "byte_size": len(tree.descriptor),
                   "content_digest": tree.descriptor_digest}
            self.assertEqual(B.verify_coverage(root, "artifacts/bundle.json", row),
                             ("artifacts/raw-results/result.csv",))
            (raw / "cache").symlink_to(root / "absent")
            with self.assertRaises(B.DirectoryBundleError) as caught:
                B.verify_coverage(root, "artifacts/bundle.json", row)
            self.assertEqual(caught.exception.code, "tree-symlink-forbidden")
            self.assertEqual(descriptor.read_bytes(), tree.descriptor)

    def test_a_descriptor_may_name_any_real_folder_of_the_cycle_and_nothing_else(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            runs = root / "artifacts" / "dev_logs" / "runs"
            runs.mkdir(parents=True)
            (runs / ".lock").write_bytes(b"")
            (runs / "one.json").write_bytes(b"{}")
            tree = B.scan_tree(root, "artifacts/dev_logs/runs")
            descriptor = root / "artifacts" / "bundle.json"
            descriptor.write_bytes(tree.descriptor)
            row = {"media_type": B.MEDIA_TYPE, "byte_size": len(tree.descriptor),
                   "content_digest": tree.descriptor_digest}

            def refused():
                with self.assertRaises(B.DirectoryBundleError) as caught:
                    B.verify_coverage(root, "artifacts/bundle.json", row)
                return caught.exception.code

            self.assertEqual(B.verify_coverage(root, "artifacts/bundle.json", row),
                             ("artifacts/dev_logs/runs/.lock", "artifacts/dev_logs/runs/one.json"))
            runs.rename(root / "elsewhere")
            self.assertEqual(refused(), "tree-ancestor-unsafe")                  # gone
            runs.symlink_to(root / "elsewhere", target_is_directory=True)
            self.assertEqual(refused(), "tree-ancestor-unsafe")                  # a link to the same files
            runs.unlink()
            runs.write_bytes(b"{}")
            self.assertEqual(refused(), "tree-ancestor-unsafe")                  # a file

    def test_tree_digest_unicode_order_same_size_mutation(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp) / "artifacts" / "raw-results"
            base.mkdir(parents=True)
            (base / "é").write_bytes(b"a")
            (base / "z").write_bytes(b"b")
            one = B.scan_tree(Path(tmp), "artifacts/raw-results")
            (base / "z").write_bytes(b"c")
            two = B.scan_tree(Path(tmp), "artifacts/raw-results")
            self.assertNotEqual(one.body["tree_digest"], two.body["tree_digest"])
            self.assertEqual([x.path for x in one.leaves], ["z", "é"])

    def test_tree_race_refuses_unsealed(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp) / "artifacts" / "raw-results"
            base.mkdir(parents=True)
            (base / "empty").write_bytes(b"")
            with self.assertRaises(B.DirectoryBundleError):
                B.scan_tree(Path(tmp), "artifacts/raw-results/../raw-results")

    def test_scan_and_copy_reject_symlink_ancestor(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            real = root / "real"
            (real / "artifacts" / "raw-results").mkdir(parents=True)
            (real / "artifacts" / "raw-results" / "x").write_bytes(b"x")
            alias = root / "alias"
            alias.symlink_to(real, target_is_directory=True)
            with self.assertRaises(B.DirectoryBundleError):
                B.scan_tree(alias, "artifacts/raw-results")
            with self.assertRaises(B.DirectoryBundleError):
                B.copy_file_streaming(alias / "artifacts" / "raw-results" / "x", root / "copy")

    def test_tree_rejects_fifo_and_detects_same_size_read_race(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            raw = root / "artifacts" / "raw-results"
            raw.mkdir(parents=True)
            fifo = raw / "pipe"
            os.mkfifo(fifo)
            with self.assertRaises(B.DirectoryBundleError) as caught:
                B.scan_tree(root, "artifacts/raw-results")
            self.assertEqual(caught.exception.code, "tree-non-regular")
            fifo.unlink()
            target = raw / "mutable"
            target.write_bytes(b"first")
            original = B._hash_fd
            def mutate(fd, rel):
                facts = original(fd, rel)
                time.sleep(CLOCK_TICK)
                target.write_bytes(b"other")
                return facts
            B._hash_fd = mutate
            try:
                with self.assertRaises(B.DirectoryBundleError) as caught:
                    B.scan_tree(root, "artifacts/raw-results")
                self.assertIn(caught.exception.code, {"output-changed-while-reading"})
            finally:
                B._hash_fd = original

    def test_streaming_hash_and_copy_memory_bound(self):
        self.assertEqual(B.CHUNK_BYTES, 1024 * 1024)
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "source"
            dst = Path(tmp) / "destination"
            src.write_bytes(b"streamed payload")
            digest, size = B.copy_file_streaming(src, dst, expected_size=16)
            self.assertEqual(dst.read_bytes(), b"streamed payload")
            self.assertEqual(size, 16)
            self.assertEqual(digest, "sha256:" + hashlib.sha256(b"streamed payload").hexdigest())

    def test_selector_rejects_raw_symlink_and_tree_rejects_special(self):
        with tempfile.TemporaryDirectory() as tmp:
            artifacts = Path(tmp) / "artifacts"
            artifacts.mkdir()
            target = artifacts / "elsewhere"
            target.mkdir()
            (artifacts / "raw-results").symlink_to(target, target_is_directory=True)
            with self.assertRaises(B.DirectoryBundleError):
                B.select_outermost(artifacts)

    def test_bundle_cardinality_1_100_10000(self):
        # Descriptor has a constant artifact/revision/event cardinality independent of leaves.
        results = []
        for count in (1, 100, 10000):
            leaves = [[f"f{i:05d}", "sha256:" + "0" * 64, 1] for i in range(count)]
            body = {"schema": B.SCHEMA, "directory": {"kind": "cycle-relative", "path": "artifacts/raw-results"},
                    "file_count": count, "total_bytes": count,
                    "tree_digest": "sha256:" + hashlib.sha256(B._canonical(leaves)).hexdigest(),
                    "digest_algorithm": B.ALGORITHM}
            results.append((1, 1, 1, len(B.canonical_descriptor_bytes(body))))
        self.assertEqual([x[:3] for x in results], [(1, 1, 1)] * 3)


class ManyRowsTests(unittest.TestCase):
    """Folders bundled for the number of their files, counted from the innermost one out (§47 D-139)."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.artifacts = Path(self._tmp.name) / "artifacts"
        self.artifacts.mkdir()

    def fill(self, folder, count, start=0):
        (self.artifacts / folder).mkdir(parents=True, exist_ok=True)
        for number in range(start, start + count):
            (self.artifacts / folder / f"f{number:05d}.png").touch()

    def selected(self, keep=(), pruned=()):
        return B.select_outermost(self.artifacts, prune_directory=lambda path: path.name in pruned,
                                  takes_row=lambda rel: not rel.rsplit("/", 1)[-1].startswith("."),
                                  keep_rows=lambda rows: keep)

    def test_the_limit_is_two_thousand_rows(self):
        self.assertEqual(B.MANY_ROWS, 2000)
        self.fill("dev_logs/runs", 1999)
        (self.artifacts / "dev_logs/runs/.lock").touch()                  # takes no row and is not counted
        self.assertEqual(self.selected(), ())
        self.fill("dev_logs/runs", 1, start=1999)
        self.assertEqual(self.selected(), ("artifacts/dev_logs/runs",))
        # Without a rule for rows nothing is counted.
        self.assertEqual(B.select_outermost(self.artifacts, prune_directory=lambda _path: False), ())

    def test_a_bundle_below_a_folder_counts_as_one_row_in_it(self):
        with unittest.mock.patch.object(B, "MANY_ROWS", 10):
            self.fill("dev_logs/a/runs", 12)
            self.fill("dev_logs/b/runs", 40)
            self.fill("dev_logs", 7)
            self.assertEqual(self.selected(), ("artifacts/dev_logs/a/runs", "artifacts/dev_logs/b/runs"))
            self.fill("dev_logs/a", 1)                                     # 7 + (1 + the bundle) + the bundle = 10
            self.assertEqual(self.selected(), ("artifacts/dev_logs",))
            # A name that sorts between a folder and what is in it does not hide the nesting.
            self.fill("dev_logs-2/runs", 10)
            self.assertEqual(self.selected(), ("artifacts/dev_logs", "artifacts/dev_logs-2/runs"))

    def test_raw_results_keeps_a_bundle_of_its_own_in_a_folder_of_many_files(self):
        with unittest.mock.patch.object(B, "MANY_ROWS", 10):
            self.fill("dev_logs", 12)
            self.fill("dev_logs/x/raw-results", 3)
            self.fill("dev_logs/y", 12)
            self.assertEqual(self.selected(), ("artifacts/dev_logs/x/raw-results", "artifacts/dev_logs/y"))

    def test_the_payload_root_and_the_place_of_descriptors_are_never_a_bundle(self):
        with unittest.mock.patch.object(B, "MANY_ROWS", 10):
            for folder in (".", "_internal", "_internal/directory-bundles"):
                self.fill(folder, 12)
            self.assertEqual(self.selected(), ())
            self.fill("_internal/reviews", 12)
            self.assertEqual(self.selected(), ("artifacts/_internal/reviews",))

    def test_what_no_bundle_can_hold_keeps_only_the_folders_above_it_out(self):
        def link(path):
            path.symlink_to(self.artifacts / "absent")

        cases = {"link": link, "hidden link": lambda path: link(path.with_name(".link")),
                 "bad name": lambda path: path.with_name("bad|name").touch(),
                 "bad name in a hidden folder": lambda path: (
                     path.with_name(".cache").mkdir(), (path.with_name(".cache") / "bad|name").touch()),
                 "special file": os.mkfifo, "excluded folder": lambda path: path.with_name("self-excluded").mkdir()}
        for name, put in cases.items():
            with self.subTest(name), unittest.mock.patch.object(B, "MANY_ROWS", 10):
                shutil.rmtree(self.artifacts)
                self.fill("runs", 12)
                self.fill("runs/inner", 12)
                self.assertEqual(self.selected(), ("artifacts/runs",))
                put(self.artifacts / "runs/x")
                self.assertEqual(self.selected(pruned=("self-excluded",)), ("artifacts/runs/inner",))

    def test_a_file_that_stays_a_row_keeps_only_the_folders_above_it_out(self):
        with unittest.mock.patch.object(B, "MANY_ROWS", 10):
            self.fill("plans", 12)
            self.fill("plans/figures", 12)
            self.assertEqual(self.selected(keep=["artifacts/plans/f00003.png"]), ("artifacts/plans/figures",))
            self.assertEqual(self.selected(keep=["artifacts/plans/figures/f00003.png"]), ())


class ManyFoldersTests(unittest.TestCase):
    def test_the_number_of_folders_has_no_open_file_limit(self):
        import resource
        soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
        with tempfile.TemporaryDirectory(prefix="many-folders-") as tmp:
            root = Path(tmp).resolve()
            base = root / "artifacts/raw-results"
            for number in range(3000):                           # one folder per utterance, some below others
                folder = base / (f"spk{number % 50}/utt{number}" if number % 2 else f"utt{number}")
                folder.mkdir(parents=True)
                (folder / "out.bin").write_bytes(str(number).encode())
            open_now = len(os.listdir("/proc/self/fd")) if os.path.isdir("/proc/self/fd") else 64
            resource.setrlimit(resource.RLIMIT_NOFILE, (min(soft, open_now + 32) if soft > 0 else open_now + 32, hard))
            try:
                tree = B.scan_tree(root, "artifacts/raw-results")
                outside = B.read_outside(root, "artifacts/raw-results")
            finally:
                resource.setrlimit(resource.RLIMIT_NOFILE, (soft, hard))
            self.assertEqual(tree.body["file_count"], 3000)
            self.assertIsNone(outside.body["problem"])
            self.assertEqual(outside.body["tree_digest"], tree.body["tree_digest"])
            self.assertEqual(outside.listing.count(b"\n"), 3000)


class RetiredBundleTests(unittest.TestCase):
    """A sealed tree deleted in place after approval (§47 D-137)."""

    MARKER = B.DESCRIPTOR_DIRECTORY + "/raw-results" + B.RETIRED_SUFFIX

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.raw = self.root / "artifacts" / "raw-results"
        for name, data in (("chunks/a.npz", b"aaa"), ("chunks/b.npz", b"bb"), ("releases/v1.bin", b"release"), ("é.csv", b"")):
            (self.raw / name).parent.mkdir(parents=True, exist_ok=True)
            (self.raw / name).write_bytes(data)
        self.tree = B.scan_tree(self.root, "artifacts/raw-results")
        folder = self.root / B.DESCRIPTOR_DIRECTORY
        folder.mkdir(parents=True)
        (folder / "raw-results.json").write_bytes(self.tree.descriptor)
        self.row = {"media_type": B.MEDIA_TYPE, "byte_size": len(self.tree.descriptor),
                    "content_digest": self.tree.descriptor_digest}

    def verify(self):
        return B.verify_coverage(self.root, B.DESCRIPTOR_DIRECTORY + "/raw-results.json", self.row)

    def refused(self):
        with self.assertRaises(B.DirectoryBundleError) as caught:
            self.verify()
        return caught.exception.code

    def mark(self, kept=(), rows=None, **changed):
        rows = rows or [f"{leaf.path}\t{leaf.size}\t{leaf.digest[7:]}" for leaf in self.tree.leaves]
        listing = "".join(row + "\n" for row in rows).encode()
        path = B.DESCRIPTOR_DIRECTORY + "/raw-results.retired.files.tsv"
        (self.root / path).write_bytes(listing)
        body = {**self.tree.body, "schema": B.RETIRED_SCHEMA,
                "file_list": {"path": path, "sha256": hashlib.sha256(listing).hexdigest()}, "kept": list(kept),
                "reason": "끝남", "deleted_on": "2026-12-23", "approval": "R1 지워", "rebuild": "없음", "deleted_with": [],
                **changed}
        (self.root / self.MARKER).write_text(json.dumps(body, ensure_ascii=False), encoding="utf-8")

    def delete(self, *names):
        for leaf in self.tree.leaves:
            if not names or leaf.path in names:
                (self.raw / leaf.path).unlink()

    def test_a_deleted_tree_passes_on_a_marker_that_is_this_bundles(self):
        self.mark()
        self.assertEqual(len(self.verify()), 4)       # nothing is deleted yet: the tree itself is the proof
        self.delete()
        self.assertEqual(self.verify(), ())           # empty folders are left
        shutil.rmtree(self.raw)
        self.assertEqual(self.verify(), ())

    def test_without_a_marker_a_deleted_tree_fails_as_before(self):
        self.delete("chunks/a.npz")
        self.assertEqual(self.refused(), "bundle-tree-mismatch")
        self.delete("chunks/b.npz", "releases/v1.bin", "é.csv")
        self.assertEqual(self.refused(), "tree-empty")
        shutil.rmtree(self.raw)
        self.assertEqual(self.refused(), "tree-ancestor-unsafe")

    def test_a_marker_that_is_not_this_bundles_fails(self):
        self.delete()
        other = "sha256:" + "0" * 64
        cases = [("file_count", {"file_count": 3}), ("total_bytes", {"total_bytes": 1}), ("tree_digest", {"tree_digest": other}),
                 ("list hash", {"file_list": {"path": B.DESCRIPTOR_DIRECTORY + "/raw-results.retired.files.tsv", "sha256": "0" * 64}}),
                 ("list gone", {"file_list": {"path": "artifacts/none.tsv", "sha256": "0" * 64}}),
                 ("schema", {"schema": "x/v1"}), ("kept", {"kept": ["never/was.bin"]})]
        for name, changed in cases:
            with self.subTest(name):
                self.mark(**changed)
                self.assertTrue(self.refused().startswith("retired-"), name)
        # A marker that agrees with itself and its list but tells of another tree.
        rows = [f"{leaf.path}\t{leaf.size}\t{leaf.digest[7:]}" for leaf in self.tree.leaves[1:]]
        less = self.tree.leaves[1:]
        self.mark(rows=rows, file_count=len(less), total_bytes=sum(leaf.size for leaf in less),
                  tree_digest=B._tree_digest((leaf.path, leaf.digest, leaf.size) for leaf in less))
        self.assertEqual(self.refused(), "retired-marker-mismatch")
        # One that names another folder is not a marker of this one.
        self.mark(directory={"kind": "cycle-relative", "path": "artifacts/other/raw-results"})
        self.assertEqual(self.refused(), "tree-empty")

    def test_kept_files_are_there_with_their_bytes_and_are_all_that_is_left(self):
        self.mark(kept=["releases/v1.bin"])
        self.delete("chunks/a.npz", "chunks/b.npz")
        self.assertEqual(self.refused(), "retired-file-not-in-kept")      # é.csv is still there
        self.delete("é.csv")
        self.assertEqual(self.verify(), ("artifacts/raw-results/releases/v1.bin",))
        self.mark(kept=["artifacts/raw-results/releases/v1.bin"])         # written from the cycle, the same file
        self.assertEqual(self.verify(), ("artifacts/raw-results/releases/v1.bin",))
        (self.raw / "releases/v1.bin").write_bytes(b"RELEASE")
        self.assertEqual(self.refused(), "retired-kept-file-changed")
        (self.raw / "releases/v1.bin").unlink()
        self.assertEqual(self.refused(), "retired-kept-file-missing")

    def test_the_list_may_have_a_heading_and_cycle_paths_but_no_broken_or_double_line(self):
        rows = [f"artifacts/raw-results/{leaf.path}\t{leaf.size}\t{leaf.digest}" for leaf in self.tree.leaves]
        self.delete()
        self.mark(rows=["path\tbytes\tsha256", *rows])
        self.assertEqual(self.verify(), ())
        for bad in ([*rows, rows[0]], [*rows, "chunks/a.npz 3"]):
            self.mark(rows=bad)
            self.assertEqual(self.refused(), "retired-file-list-invalid")

    def test_a_path_written_wrong_makes_the_marker_wrong_and_raises_nothing_else(self):
        """A person writes the marker: whatever a path looks like, the answer is a reason and never another error."""
        shapes = ["", "/", ".", "..", "x", "raw-results.retired.files.tsv", "/" + self.MARKER, "artifacts", "artifacts/",
                  "artifacts/raw-results/", "artifacts//raw-results", "artifacts/../x", "./artifacts/x", "a\\b", "a\0b", None, 3, []]
        self.delete()
        for shape in shapes:
            for field, changed in (("file_list", {"file_list": {"path": shape, "sha256": "0" * 64}}),
                                   ("directory", {"directory": {"kind": "cycle-relative", "path": shape}}),
                                   ("kept", {"kept": [shape]})):
                with self.subTest(field=field, shape=shape):
                    self.mark(**changed)
                    with self.assertRaises(B.DirectoryBundleError) as caught:
                        B.read_retired(self.root, self.MARKER)
                    self.assertEqual(caught.exception.code, "retired-marker-invalid")
                    self.assertTrue(self.refused())
        good = [(leaf.path, leaf.digest, leaf.size) for leaf in self.tree.leaves]
        for shape in ("", "/chunks/a.npz", "./chunks/a.npz", "../a.npz", "chunks/../a.npz", "chunks/a.npz/", "chunks//a.npz",
                      "artifacts/raw-results/"):
            with self.subTest(field="a line of the list", shape=shape):
                rows = [(shape, *good[0][1:]), *good[1:]]       # the marker's numbers agree with the wrong list
                self.mark(rows=[f"{path}\t{size}\t{digest[7:]}" for path, digest, size in rows],
                          tree_digest=B._tree_digest((B._below("artifacts/raw-results", path), *rest) for path, *rest in rows))
                with self.assertRaises(B.DirectoryBundleError) as caught:
                    B.read_retired(self.root, self.MARKER)
                self.assertEqual(caught.exception.code, "retired-file-list-invalid")

    def test_a_marker_may_say_the_tree_was_moved_and_a_wrong_place_makes_it_wrong(self):
        self.delete()
        self.mark()
        self.assertIsNone(B.read_retired(self.root, self.MARKER).moved_to)
        for path in ("P/campaigns/c/y/raw-results", "P/legacy/.claude_reports/x", "P/재생 음원/표지음", "P/a\u3000b"):
            with self.subTest(path=path):
                place = {"kind": "raw-data-root", "path": path}
                self.mark(moved_to={**place, "note": "for people"})
                self.assertEqual(B.read_retired(self.root, self.MARKER).moved_to, place)
                self.assertEqual(self.verify(), ())
        good = {"kind": "raw-data-root", "path": "P/x"}
        for wrong in (None, "P/x", [], {}, {"path": "P/x"}, {**good, "kind": "cycle-relative"},
                      *({**good, "path": path} for path in (None, 3, "", "/", "/P/x", "P/x/", "P//x", "./x", "P/../x", "..", "P/a\nb", "P/\ud800",
                                                              "P/a\x85b", "P/a\x9fb", "P/a\u2028b", "P/a\u2029b"))):
            with self.subTest(wrong=wrong):
                self.mark()
                body = json.loads((self.root / self.MARKER).read_text(encoding="utf-8"))
                (self.root / self.MARKER).write_text(json.dumps({**body, "moved_to": wrong}), encoding="utf-8")
                with self.assertRaises(B.DirectoryBundleError) as caught:
                    B.read_retired(self.root, self.MARKER)
                self.assertEqual(caught.exception.code, "retired-marker-invalid")
                self.assertTrue(self.refused())

    def test_a_link_in_place_of_the_tree_is_not_a_deletion(self):
        self.mark()
        self.raw.rename(self.root / "moved")
        self.raw.symlink_to(self.root / "moved", target_is_directory=True)
        self.assertIsNone(B.retired_places(self.root, B.read_retired(self.root, self.MARKER)))
        with self.assertRaises(B.DirectoryBundleError):
            self.verify()

    def test_places_tell_when_the_deletion_is_over_and_when_something_came_back(self):
        self.mark(kept=["releases/v1.bin"])
        retired = B.read_retired(self.root, self.MARKER)
        self.delete("chunks/a.npz", "chunks/b.npz")
        self.assertIsNone(B.retired_places(self.root, retired))
        self.delete("é.csv")
        places = B.retired_places(self.root, retired)
        self.assertTrue(B.places_hold(self.root, places))
        time.sleep(CLOCK_TICK)
        (self.raw / "chunks/a.npz").write_bytes(b"aaa")
        self.assertFalse(B.places_hold(self.root, places))


if __name__ == "__main__":
    unittest.main()
