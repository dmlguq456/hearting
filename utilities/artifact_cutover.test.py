#!/usr/bin/env python3
"""Read-side tests for `artifact_cutover.py` on a synthetic migrated root."""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
import contextlib
import hashlib
import io
import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import artifact_cutover as C  # noqa: E402

REF = "ref_" + "7" * 32
RREV_OLD, RREV_NEW = "rrev_" + "7" * 32, "rrev_" + "8" * 32
OLD_FILE = "plans/2026-01-01_a/old.md"
FIRST = "campaigns/camp_x/cycles/cyc_x/artifacts/plans/2026-01-01_a"
SECOND = "campaigns/camp_y/cycles/cyc_y/artifacts/plans/2026-01-01_a"


class ReadSideTest(unittest.TestCase):
    """`compat.json` and its maps are what the finished migration left; nothing here writes them but the fixture."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = (Path(self._tmp.name) / "artifact-root").resolve()
        self.w(f"{FIRST}/old.md", "old\n")
        self.w(f"{SECOND}/old.md", "old\n")
        self.w("spec/prd.md", "# prd v2\n")
        self.w(f"shared/spec/{REF}/revisions/{RREV_OLD}/prd.md", "# prd v1\n")
        self.w(f"shared/spec/{REF}/revisions/{RREV_NEW}/prd.md", "# prd v2\n")
        self.w(f"shared/spec/{REF}/revisions/{RREV_NEW}/comp/prd.md", "# comp prd\n")
        self.w(f"shared/spec/{REF}/reference.json", json.dumps({
            "latest_revision_id": RREV_NEW, "revisions": [RREV_OLD, RREV_NEW], "updated_on": "2026-09-05T00:00:00Z"}))
        self.first = self.map("first", [(OLD_FILE, f"{FIRST}/old.md"), ("plans/2026-01-01_a", FIRST),
                                        ("spec/prd.md", f"shared/spec/{REF}/revisions/{RREV_NEW}/prd.md")])
        self.second = self.map("second", [(OLD_FILE, f"{SECOND}/old.md")])
        self.compat(self.first)

    def w(self, rel, text):
        path = self.root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return path

    def map(self, name, pairs):
        return self.w(f".runtime/artifact-producer/v1/migrations/{name}/compatibility-map.jsonl", "".join(
            json.dumps({"kind": "file", "source_locator": source, "target_locator": target}) + "\n"
            for source, target in pairs))

    def compat(self, *maps):
        self.w(".runtime/artifact-producer/v1/compat.json", json.dumps({
            "schema_version": 1, "compatibility_window": "closed",
            "maps": [{"path": str(path), "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
                      "rows": len(path.read_text().splitlines())} for path in maps]}))

    def tree(self):
        return {path.relative_to(self.root).as_posix(): path.read_bytes()
                for path in self.root.rglob("*") if path.is_file()}

    def test_resolve_legacy_answers_present_mapped_ancestor_and_unresolved(self):
        self.assertEqual(C.resolve_legacy(self.root, "spec/prd.md")["resolution"], "present")
        (self.root / "spec/prd.md").unlink()
        mapped = C.resolve_legacy(self.root, "spec/prd.md")
        self.assertEqual(mapped["resolution"], "mapped")
        self.assertTrue(mapped["absolute"].endswith("/prd.md") and "/shared/spec/" in mapped["absolute"])
        self.assertEqual(C.resolve_legacy(self.root, OLD_FILE)["target"], f"{FIRST}/old.md")
        self.w(f"{FIRST}/beside.md", "beside\n")   # no row of its own: found through its folder's row
        beside = C.resolve_legacy(self.root, "plans/2026-01-01_a/beside.md")
        self.assertEqual((beside["resolution"], beside["target"]), ("mapped-ancestor", f"{FIRST}/beside.md"))
        self.assertEqual(C.resolve_legacy(self.root, "plans/none.md")["resolution"], "unresolved")

    def test_a16_4_resolve_legacy_prefers_new_map(self):
        self.compat(self.first, self.second)
        resolved = C.resolve_legacy(self.root, OLD_FILE)
        self.assertEqual(resolved["resolution"], "mapped")
        self.assertEqual(resolved["target"], f"{SECOND}/old.md")
        shutil.rmtree(self.root / "campaigns/camp_y")   # a target that is gone falls back to the older map
        self.assertEqual(C.resolve_legacy(self.root, OLD_FILE)["target"], f"{FIRST}/old.md")

    def test_a_missing_or_changed_map_is_reported_and_reading_goes_on(self):
        self.compat(self.first, self.second)
        self.second.unlink()
        self.first.write_text(self.first.read_text() + "\n")
        state = C.load_map_state(self.root)
        self.assertEqual((state["missing"], state["drifted"]), ([str(self.second)], [str(self.first)]))
        self.assertEqual(C.resolve_legacy(self.root, OLD_FILE)["target"], f"{FIRST}/old.md")

    def test_a_root_without_maps_answers_from_its_own_files(self):
        (self.root / ".runtime/artifact-producer/v1/compat.json").unlink()
        self.assertEqual(C.load_map_state(self.root), {"maps": [], "missing": [], "drifted": []})
        self.assertEqual(C.resolve_legacy(self.root, "spec/prd.md")["resolution"], "present")
        self.assertEqual(C.resolve_legacy(self.root, OLD_FILE)["resolution"], "unresolved")

    def test_prd_candidates_prefer_latest_shared_revision_over_legacy(self):
        # Defect K: while the legacy bucket still exists, the shared revision governs.
        shared = self.root / "shared/spec" / REF / "revisions" / RREV_NEW
        expected = [str(shared / "prd.md"), str(shared / "comp/prd.md")]
        self.assertEqual(C.latest_shared_revision(self.root, "spec"), shared)
        self.assertEqual(C.prd_candidates(self.root), expected)
        shutil.rmtree(self.root / "shared")
        self.assertEqual(C.prd_candidates(self.root), [str(self.root / "spec/prd.md")])

    def test_the_command_reads_and_writes_nothing(self):
        def run(*argv):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                code = C.main(["resolve-legacy", "--artifact-root", str(self.root), *argv])
            return code, out.getvalue()
        before = self.tree()
        code, out = run("--path", OLD_FILE)
        self.assertEqual((code, json.loads(out)["target"]), (C.OK, f"{FIRST}/old.md"))
        code, out = run("--path", "plans/none.md")
        self.assertEqual((code, json.loads(out)["resolution"]), (C.BLOCKED, "unresolved"))
        code, out = run("--prd-candidates")
        self.assertEqual((code, out.splitlines()), (C.OK, C.prd_candidates(self.root)))
        self.assertEqual(self.tree(), before)


class CurrentOwnerRouteTest(unittest.TestCase):
    """The verified route an open owner moved on to; conflicting or tampered
    advance evidence is reported as a conflict, not as a route."""

    SEALED = {"owner_route_file": "/r0.json", "owner_route_id": "rt-r0", "owner_route_hash": "sha256:r0"}

    def ask(self, metadata, **answer):
        with mock.patch.object(C, "resolve_owner_route_lifecycle", **answer):
            return C._current_owner_route_id("att-owner", metadata, "/jobs.log")

    def test_verified_successor_is_the_route(self):
        current = C.OwnerRouteBinding("/r1.json", "rt-r1", "sha256:r1")
        self.assertEqual(self.ask(self.SEALED, return_value=(current, "owner-route-advance-current")), ("rt-r1", False))

    def test_post_launch_attachment_needs_no_launch_tuple(self):
        current = C.OwnerRouteBinding("/r0.json", "rt-r0", "sha256:r0")
        self.assertEqual(self.ask({}, return_value=(current, "owner-route-post-launch-attachment")), ("rt-r0", False))

    def test_conflicting_advance_is_a_conflict(self):
        error = C.OwnerRouteBindingError("owner-route-advance-target-invalid")
        self.assertEqual(self.ask(self.SEALED, side_effect=error), (None, True))
        self.assertEqual(self.ask(self.SEALED, return_value=(None, "owner-route-advance-loop")), (None, True))

    def test_absent_advance_record_keeps_the_launch_route(self):
        anchor = C.OwnerRouteBinding("/r0.json", "rt-r0", "sha256:r0")
        self.assertEqual(self.ask(self.SEALED, return_value=(anchor, "owner-route-launch-binding")), ("rt-r0", False))


class RelocatedPointerTest(unittest.TestCase):
    """`resolve_legacy` follows sibling `<name>.RELOCATED.json` payload pointers.

    Bare synthetic root (no cutover maps): the pointer phase runs on the
    direct candidate alone. Read-only: fixtures only create files, resolve
    never writes.
    """

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name) / "artifact-root"
        self.root.mkdir()
        self.addCleanup(self._tmp.cleanup)

    def _pointer(self, directory, new_path, schema="fleet-payload-pointer.v1",
                 raw=None):
        directory = Path(directory)
        directory.parent.mkdir(parents=True, exist_ok=True)
        if raw is None:
            record = {"schema": schema, "old_path": str(directory),
                      "new_path": new_path}
        else:
            record = raw
        (directory.parent / (directory.name + ".RELOCATED.json")).write_text(
            record if isinstance(record, str) else json.dumps(record))

    def _moved_dir(self, rel, files=("sub/file.txt",)):
        target = self.root / rel
        for name in files:
            path = target / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("payload\n")
        return target

    def test_single_hop_preserves_tail(self):
        new_base = self._moved_dir("store/v3")
        self._pointer(self.root / "legacy/releases/v3", str(new_base))
        result = C.resolve_legacy(self.root, "legacy/releases/v3/sub/file.txt")
        self.assertEqual(result["resolution"], "relocated")
        self.assertEqual(result["target"], "store/v3/sub/file.txt")
        self.assertEqual(result["absolute"], str(new_base / "sub/file.txt"))
        self.assertTrue(result["pointer"].endswith("v3.RELOCATED.json"))
        self.assertNotIn("chain", result)

    def test_two_hop_chain_reports_evidence(self):
        final_base = self._moved_dir("final/c")
        mid = self.root / "_stage/b"
        self._pointer(self.root / "a", str(mid))
        self._pointer(mid, str(final_base))
        result = C.resolve_legacy(self.root, "a/sub/file.txt")
        self.assertEqual(result["resolution"], "relocated")
        self.assertEqual(result["absolute"], str(final_base / "sub/file.txt"))
        self.assertEqual(len(result["chain"]), 2)
        self.assertTrue(result["chain"][0].endswith("a.RELOCATED.json"))
        self.assertTrue(result["chain"][1].endswith("b.RELOCATED.json"))

    def test_broken_pointer_stays_unresolved(self):
        new_base = self._moved_dir("store/v3")
        cases = [
            ("wrong-schema", {"schema": "other.v9",
                              "old_path": "/x", "new_path": str(new_base)}),
            ("missing-field", {"schema": "fleet-payload-pointer.v1"}),
            ("missing-target", {"schema": "fleet-payload-pointer.v1",
                                "old_path": "/x",
                                "new_path": str(self.root / "nowhere")}),
            ("relative-target", {"schema": "fleet-payload-pointer.v1",
                                 "old_path": "/x", "new_path": "store/v3"}),
            ("not-json", "this is not json{{{"),
            ("not-dict", [1, 2, 3]),
        ]
        for name, raw in cases:
            with self.subTest(case=name):
                slot = self.root / ("gone-%s" % name)
                self._pointer(slot, str(new_base), raw=raw)
                result = C.resolve_legacy(
                    self.root, "gone-%s/sub/file.txt" % name)
                self.assertEqual(result["resolution"], "unresolved")
                self.assertIsNone(result["absolute"])

    def test_live_outer_pointer_beats_stale_deep_pointer(self):
        live = self._moved_dir("live/releases", files=("X/sub/file.txt",))
        self._pointer(self.root / "gone/releases/X", str(self.root / "void"))
        self._pointer(self.root / "gone/releases", str(self.root / "live/releases"))
        result = C.resolve_legacy(self.root, "gone/releases/X/sub/file.txt")
        self.assertEqual(result["resolution"], "relocated")
        self.assertEqual(result["absolute"], str(live / "X/sub/file.txt"))
        self.assertNotIn("chain", result)

    def test_cycle_stays_unresolved(self):
        self._pointer(self.root / "a", str(self.root / "b"))
        self._pointer(self.root / "b", str(self.root / "a"))
        result = C.resolve_legacy(self.root, "a/x.txt")
        self.assertEqual(result["resolution"], "unresolved")
        self.assertIsNone(result["absolute"])

    def test_outside_root_target_gives_exact_absolute(self):
        outside = Path(self._tmp.name) / "outside-store"
        (outside / "sub").mkdir(parents=True)
        (outside / "sub/file.txt").write_text("payload\n")
        self._pointer(self.root / "legacy/v3", str(outside))
        result = C.resolve_legacy(self.root, "legacy/v3/sub/file.txt")
        self.assertEqual(result["resolution"], "relocated")
        self.assertEqual(result["absolute"], str(outside / "sub/file.txt"))
        self.assertEqual(result["target"], result["absolute"])
        self.assertTrue(os.path.isabs(result["target"]))


if __name__ == "__main__":
    unittest.main()
