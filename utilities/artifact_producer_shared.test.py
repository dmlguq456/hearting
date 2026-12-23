"""A spec publication reads its large files before the admission lock, and at most twice.

The read counts fail on a publication that reads under the lock; the interleaving and
interruption cases hold either way, so reading ahead changes no outcome.
"""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
import builtins
import contextlib
import contextvars
import importlib.util
import io
import unittest
from collections import Counter
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))


def _load(name, filename):
    spec = importlib.util.spec_from_file_location(name, str(HERE / filename))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


PT = _load("artifact_producer_test_base", "artifact_producer.test.py")
P = PT.P
import artifact_admission
import artifact_producer_shared

BIG = 1024 * 1024
PRD = b"# P\n## One\nfirst\n## Two\nsecond\n"


class Died(BaseException):
    """The process stops here; nothing after it runs."""


class SpecPublicationReadTest(PT.ProducerTestBase):
    _completed = PT.CompletedSpecPublicationTest._completed

    def setUp(self):
        super().setUp()
        self.activate()
        _, _, first = self._completed({"c/prd.md": PRD, "big/data.bin": os.urandom(BIG),
                                       "big/prd.md": b"# Big\nunchanged\n"})
        admitted = P.completed_spec_publication(self.root, cycle_id=first["cycle_id"], settle=True)
        self.assertEqual(admitted["status"], "admitted", admitted)
        self.ref = admitted["shared_reference_id"]
        self.first = admitted["shared_reference_revision_id"]
        self.transaction = _load("spec_transaction_reads", "spec-transaction.py")
        self.authored = 0

    def author(self, old, new):
        """A sealed code cycle that changed component `c` from the latest revision."""
        self.authored += 1
        route, path = self.route("direct", "autopilot-code", "dev", slug=f"reads-{self.authored}")
        cycle = P.begin(self.root, route_file=path, capability="autopilot-code", intensity="direct")
        spec_root = Path(cycle["cycle_dir"]) / "artifacts/spec"
        self.transaction.seed_cycle_spec(spec_root, self.root, spec_root / "c")
        prd = spec_root / "c/prd.md"
        prd.write_bytes(prd.read_bytes().replace(old, new))
        self.close(route, path)
        P.finalize(self.root, cycle_id=cycle["cycle_id"])
        return cycle

    def admit(self, cycle):
        return P.admit_shared(self.root, cycle_id=cycle["cycle_id"], kind="spec", source="spec",
                              reference_id=self.ref)

    def reference(self):
        return P._read_json(self.root / "shared/spec" / self.ref / "reference.json")

    def revision_dirs(self):
        return sorted(p.name for p in (self.root / "shared/spec" / self.ref / "revisions").iterdir())

    def latest_file(self, name):
        import artifact_spec_storage
        return artifact_spec_storage.read_file(self.root, self.ref, self.reference()["latest_revision_id"], name).data

    # -- reads -----------------------------------------------------------

    def count_reads(self, action):
        """`(bytes read under the admission lock, reads per file)` of spec files during `action`."""
        locked, reads, lock_depth = Counter(), Counter(), [0]
        acquire, release, real_open = artifact_admission._acquire_lock, artifact_admission._release_lock, io.open
        watched = [self.root / "shared/spec", self.root / "campaigns"]

        def spec_files():
            found = {}
            for top in watched:
                for path in top.rglob("*"):
                    relative = path.relative_to(self.root).as_posix()
                    if (path.is_file() and path.name not in {"revision.json", "reference.json"}
                            and (relative.startswith("shared/") or "/artifacts/spec/" in relative)):
                        info = path.stat()
                        found[info.st_dev, info.st_ino] = relative
            return found

        def counted_acquire(*args, **kwargs):
            fd = acquire(*args, **kwargs)
            lock_depth[0] += 1
            return fd

        def counted_release(*args, **kwargs):
            lock_depth[0] -= 1
            return release(*args, **kwargs)

        class Handle:
            def __init__(self, inner):
                self.inner, self.counted = inner, False
                info = os.fstat(inner.fileno())
                self.key = info.st_dev, info.st_ino

            def read(self, *args):
                data = self.inner.read(*args)
                if data:
                    reads[self.key] += not self.counted
                    self.counted = True
                    if lock_depth[0]:
                        locked[self.key] += len(data)
                return data

            def __getattr__(self, name):
                return getattr(self.inner, name)

            def __enter__(self):
                return self

            def __exit__(self, *error):
                return self.inner.__exit__(*error)

        def counted_open(file, mode="r", *args, **kwargs):
            handle = real_open(file, mode, *args, **kwargs)
            return handle if set(mode) & set("wax+") else Handle(handle)

        before = spec_files()
        with mock.patch.object(artifact_admission, "_acquire_lock", counted_acquire), \
                mock.patch.object(artifact_admission, "_release_lock", counted_release), \
                mock.patch.object(io, "open", counted_open), mock.patch.object(builtins, "open", counted_open):
            action()
        names = {**before, **spec_files()}
        return (sum(size for key, size in locked.items() if key in names),
                {names[key]: count for key, count in reads.items() if key in names})

    def settle(self, cycle):
        result = P.completed_spec_publication(self.root, cycle_id=cycle["cycle_id"], settle=True)
        self.assertEqual(result["status"], "admitted", result)

    def test_an_unchanged_large_file_is_not_read_under_the_admission_lock(self):
        cycle = self.author(b"first", b"changed")
        under_lock, reads = self.count_reads(lambda: self.settle(cycle))
        self.assertGreater(sum(reads.values()), 0)
        self.assertLess(under_lock, BIG, f"{under_lock} bytes of spec files read under the lock")

    def test_one_publication_reads_no_spec_file_more_than_twice(self):
        cycle = self.author(b"first", b"changed")
        _, reads = self.count_reads(lambda: self.settle(cycle))
        self.assertTrue(any(name.endswith("big/data.bin") for name in reads), reads)
        self.assertEqual({name: count for name, count in reads.items() if count > 2}, {})

    # -- what happens between the reading and the lock --------------------

    @contextlib.contextmanager
    def before_lock(self, action):
        """Run `action`, as another process would, after the reads and just before the lock."""
        acquire, fired = artifact_admission._acquire_lock, []

        def hooked(*args, **kwargs):
            if not fired:
                fired.append(True)
                contextvars.Context().run(action)
            return acquire(*args, **kwargs)

        with mock.patch.object(artifact_admission, "_acquire_lock", hooked):
            yield
        self.assertTrue(fired)

    def test_a_publication_that_lands_first_is_merged_under_this_one(self):
        cycle, other = self.author(b"first", b"mine"), self.author(b"second", b"theirs")
        with self.before_lock(lambda: self.admit(other)):
            admitted = self.admit(cycle)
        self.assertEqual(admitted["status"], "admitted", admitted)
        self.assertEqual(len(self.reference()["revisions"]), 3)
        self.assertEqual(self.latest_file("c/prd.md"), PRD.replace(b"first", b"mine").replace(b"second", b"theirs"))

    def test_a_conflicting_publication_that_lands_first_refuses_this_one(self):
        cycle, other = self.author(b"first", b"mine"), self.author(b"first", b"theirs")
        with self.before_lock(lambda: self.admit(other)), self.assertRaises(P.ProducerError) as caught:
            self.admit(cycle)
        self.assertEqual(caught.exception.code, "shared-spec-conflict")
        self.assertEqual(len(self.reference()["revisions"]), 2)
        self.assertEqual(self.latest_file("c/prd.md"), PRD.replace(b"first", b"theirs"))

    def assert_refused_after(self, change, code):
        cycle = self.author(b"first", b"changed")
        before = self.reference(), self.revision_dirs()
        with self.before_lock(change), self.assertRaises(P.ProducerError) as caught:
            self.admit(cycle)
        self.assertEqual(caught.exception.code, code, str(caught.exception))
        self.assertEqual((self.reference(), self.revision_dirs()), before)

    def stored_big(self):
        path = self.root / "shared/spec" / self.ref / "revisions" / self.first / "big/data.bin"
        for part in (path.parent, path):
            part.chmod(part.stat().st_mode | 0o200)
        return path

    def test_an_earlier_file_edited_after_the_read_is_refused(self):
        def edit():
            path = self.stored_big()
            path.write_bytes(os.urandom(BIG))
        self.assert_refused_after(edit, "shared-revision-integrity")

    def test_an_earlier_file_removed_after_the_read_is_refused(self):
        self.assert_refused_after(lambda: self.stored_big().unlink(), "shared-revision-integrity")

    def test_an_earlier_file_linked_elsewhere_after_the_read_is_refused(self):
        def link():
            path = self.stored_big()
            kept = self.root.parent / "kept-data"
            os.rename(path, kept)
            path.symlink_to(kept)
        self.assert_refused_after(link, "shared-revision-integrity")

    def test_an_earlier_folder_linked_elsewhere_after_the_read_is_refused(self):
        def link():
            folder = self.stored_big().parent
            folder.parent.chmod(folder.parent.stat().st_mode | 0o200)
            kept = self.root.parent / "kept-folder"
            os.rename(folder, kept)
            folder.symlink_to(kept, target_is_directory=True)
        self.assert_refused_after(link, "shared-revision-integrity")

    def test_a_source_edited_after_the_read_is_not_published(self):
        sources = lambda: sorted(self.root.glob("campaigns/*/*/artifacts/spec/c/prd.md"))
        def edit():
            for path in sources():
                if b"changed" in path.read_bytes():
                    path.write_bytes(PRD.replace(b"first", b"edited"))
        self.assert_refused_after(edit, "source-manifest-mismatch")

    # -- a process that stops part-way ------------------------------------

    def test_a_publication_stopped_before_its_commit_starts_again(self):
        cycle = self.author(b"first", b"changed")
        publish = artifact_admission.atomic_publish
        with mock.patch.object(publish, "rename_directory_locked", side_effect=Died), self.assertRaises(Died):
            self.admit(cycle)
        self.assertEqual(self.reference()["latest_revision_id"], self.first)
        self.assertEqual(self.admit(cycle)["status"], "admitted")
        self.assertEqual(len(self.reference()["revisions"]), 2)
        self.assertEqual(len(self.revision_dirs()), 2)
        self.assertEqual(self.latest_file("c/prd.md"), PRD.replace(b"first", b"changed"))

    def test_a_publication_stopped_after_its_revision_is_finished_by_the_next_call(self):
        cycle = self.author(b"first", b"changed")
        with mock.patch.object(artifact_producer_shared, "_commit_shared", side_effect=Died), \
                self.assertRaises(Died):
            self.admit(cycle)
        self.assertEqual(self.reference()["latest_revision_id"], self.first)
        again = self.admit(cycle)
        self.assertEqual(again["status"], "reused", again)
        self.assertEqual(again["shared_reference_revision_id"], self.reference()["latest_revision_id"])
        self.assertEqual(len(self.revision_dirs()), 2)
        repeat = self.admit(cycle)
        self.assertEqual(repeat["shared_reference_revision_id"], again["shared_reference_revision_id"])
        self.assertEqual(self.latest_file("c/prd.md"), PRD.replace(b"first", b"changed"))

    def test_a_publisher_killed_while_writing_its_journal_does_not_block_the_next_ones(self):
        killed, other = self.author(b"first", b"changed"), self.author(b"second", b"other")
        journals = P.shared_journal_path(self.root, "any").parent
        fdopen = os.fdopen
        def die_on_the_journal(*args, **kwargs):
            if any(journals.glob("*")):
                os._exit(9)     # created, nothing written, no handler runs
            return fdopen(*args, **kwargs)
        child = os.fork()
        if not child:
            try:
                with mock.patch.object(os, "fdopen", die_on_the_journal):
                    self.admit(killed)
            finally:
                os._exit(1)
        self.assertEqual(os.waitstatus_to_exitcode(os.waitpid(child, 0)[1]), 9)
        self.assertEqual(self.reference()["latest_revision_id"], self.first)
        for cycle in (other, killed):
            self.assertEqual(self.admit(cycle)["status"], "admitted")
        self.assertEqual(len(self.reference()["revisions"]), 3)
        self.assertEqual(self.latest_file("c/prd.md"),
                         PRD.replace(b"first", b"changed").replace(b"second", b"other"))


if __name__ == "__main__":
    unittest.main()
