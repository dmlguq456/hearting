#!/usr/bin/env python3
"""Read-only raw data audit: verdicts, aliases, hashes, move list, allow-listed remote reads."""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])

import gzip
import hashlib
import json
import stat
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import artifact_directory_bundle as B
import artifact_raw_audit as A

FAR_FUTURE = time.time() + 10_000_000   # `now` that makes every fixture file old


def wav_bytes(channels=1, rate=16000, frames=4):
    fmt = (1).to_bytes(2, "little") + channels.to_bytes(2, "little") + rate.to_bytes(4, "little") \
        + (rate * 2).to_bytes(4, "little") + (2).to_bytes(2, "little") + (16).to_bytes(2, "little")
    data = b"\x00\x00" * frames
    body = b"WAVE" + b"fmt " + len(fmt).to_bytes(4, "little") + fmt + b"data" + len(data).to_bytes(4, "little") + data
    return b"RIFF" + len(body).to_bytes(4, "little") + body


def tree_state(root):
    rows = []
    for current, dirs, files in os.walk(root, followlinks=False):
        for name in sorted(dirs + files):
            info = os.lstat(os.path.join(current, name))
            rows.append((os.path.join(current, name), info.st_size, info.st_mtime_ns, info.st_ino))
    return sorted(rows)


def read_gz(path):
    with gzip.open(path, "rt", encoding="utf-8") as stream:
        return [json.loads(line) for line in stream if line.strip()]


class Fixture(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.zoo = self.tmp / "NN_Archive"
        self.raw_out = self.tmp / "out" / "raw"
        self.report_out = self.tmp / "out" / "report"
        self.db = self.tmp / "DB" / "_agent_raw"

    def put(self, root, rel, data=b"x"):
        path = Path(root) / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return path

    def collect(self, root, th):
        events, cands = [], []
        totals = A.walk(root, th, event_sink=events.append, candidate_sink=cands.append, now=FAR_FUTURE)
        return totals, events, cands


class ClassifyTests(unittest.TestCase):
    def test_kinds_and_keep_and_jsonl(self):
        self.assertEqual(A.classify("a/b/x.wav"), "audio")
        self.assertEqual(A.classify("a/x.mat"), "array")
        self.assertEqual(A.classify("experiments/e/runs/r/ckpt/last.pt"), "weights")
        self.assertEqual(A.classify("experiments/e/runs/r/ckpt/config.json"), "checkpoint")
        self.assertEqual(A.classify("a/report.md"), "keep")
        self.assertEqual(A.classify("a/summary.json"), "keep")
        self.assertEqual(A.classify("a/log.jsonl"), "jsonl")
        self.assertIsNone(A.classify("a/notes"))
        self.assertFalse(A.is_candidate_kind("keep"))
        self.assertFalse(A.is_candidate_kind(None))

    def test_backup_eligibility_copies_the_wrapper_filters(self):
        outputs = "campaigns/c/y/artifacts/experiments/e/outputs/r/cond/wav/u1.wav"
        self.assertFalse(A.backup_eligible(outputs, 10))
        self.assertTrue(A.backup_eligible("campaigns/c/y/artifacts/experiments/e/outputs/r/cond/summary.json", 10))
        self.assertFalse(A.backup_eligible(".runtime/routes/x.json", 1))
        self.assertFalse(A.backup_eligible("a/__pycache__/m.pyc", 1))
        self.assertFalse(A.backup_eligible("a/scratch/pytest-1/f", 1))
        self.assertFalse(A.backup_eligible("a/x.lock", 1))
        self.assertFalse(A.backup_eligible("a/link", 1, is_link=True))
        self.assertFalse(A.backup_eligible("a/big", A.BACKUP_MAX_SIZE + 1))
        self.assertTrue(A.backup_eligible("a/big", A.BACKUP_MAX_SIZE))

    def test_warning_line_threshold_edges(self):
        th = A.Thresholds(large_file_bytes=100, group_files=5, group_bytes=1000)
        self.assertIsNone(A.warning_line(4, 999, None, 99, th))
        self.assertIn("5 files", A.warning_line(5, 10, "a/x.wav", 3, th))
        self.assertIn("1000 bytes", A.warning_line(1, 1000, "a/x.wav", 99, th))
        self.assertIn("a/big.pt", A.warning_line(1, 100, "a/big.pt", 100, th))
        self.assertIn("raw_data_dir", A.warning_line(1, 100, "a/big.pt", 100, th))


class WalkTests(Fixture):
    def test_single_large_file_boundary_is_measured_at_minus_one_and_plus_one(self):
        th = A.Thresholds(large_file_bytes=1000, group_files=100, group_bytes=10 ** 9)
        root = self.tmp / "r"
        for size, name in ((999, "below.pt"), (1000, "at.pt"), (1001, "above.pt")):
            path = self.put(root, f"ckpt/{name}")
            os.truncate(path, size)
        _totals, _events, cands = self.collect(root, th)
        files = {c["rel"] for c in cands if c["type"] == "file"}
        self.assertEqual(files, {"ckpt/at.pt", "ckpt/above.pt"})

    def test_small_file_accumulation_is_one_group_not_many_rows(self):
        th = A.Thresholds(large_file_bytes=10 ** 6, group_files=5, group_bytes=10 ** 9)
        root = self.tmp / "r"
        for i in range(4):
            self.put(root, f"four/wav/u{i}.wav", wav_bytes())
        for i in range(6):
            self.put(root, f"six/wav/u{i}.wav", wav_bytes())
        _totals, _events, cands = self.collect(root, th)
        groups = [c for c in cands if c["type"] == "group"]
        self.assertEqual([g["rel"] for g in groups], ["six/wav"])
        self.assertEqual(groups[0]["files"], 6)
        self.assertEqual(len(cands), 1)

    def test_group_by_bytes_and_child_groups_are_not_double_counted(self):
        th = A.Thresholds(large_file_bytes=10 ** 6, group_files=1000, group_bytes=100)
        root = self.tmp / "r"
        self.put(root, "a/wav/1.wav", b"x" * 60)
        self.put(root, "a/wav/2.wav", b"x" * 60)      # child dir crosses: group a/wav
        self.put(root, "a/other/3.wav", b"x" * 60)    # leftover 60 < 100, no group
        _totals, _events, cands = self.collect(root, th)
        self.assertEqual([c["rel"] for c in cands], ["a/wav"])

    def test_report_example_referenced_by_same_cycle_report_is_not_a_candidate(self):
        th = A.Thresholds(large_file_bytes=10, group_files=100, group_bytes=10 ** 9)
        root = self.tmp / "r"
        cycle = "campaigns/camp/cyc/artifacts"
        self.put(root, f"{cycle}/report.md", b"see examples/a.wav for the sample\n")
        self.put(root, f"{cycle}/examples/a.wav", wav_bytes(frames=40))
        self.put(root, f"{cycle}/examples/b.wav", wav_bytes(frames=40))   # not referenced
        totals, _events, cands = self.collect(root, th)
        self.assertEqual([c["rel"] for c in cands], [f"{cycle}/examples/b.wav"])
        self.assertEqual(totals["protected_examples"], 1)

    def test_unreadable_directory_is_listed_with_unknown_bytes(self):
        if os.getuid() == 0:
            self.skipTest("root reads mode 000 directories")
        th = A.Thresholds()
        root = self.tmp / "r"
        self.put(root, "ok/a.txt", b"abc")
        locked = root / "locked"
        locked.mkdir()
        (locked / "hidden.bin").write_bytes(b"1" * 50)
        locked.chmod(0)
        self.addCleanup(lambda: locked.chmod(0o755))
        totals, events, _cands = self.collect(root, th)
        self.assertEqual(totals["unreadable"], 1)
        self.assertEqual(totals["bytes"], 3)
        self.assertEqual([e["rel"] for e in events if e["t"] == "unreadable"], ["locked"])

    def test_links_are_not_followed_and_hardlinks_count_once(self):
        th = A.Thresholds()
        root = self.tmp / "r"
        outside = self.tmp / "outside"
        self.put(outside, "big.bin", b"z" * 500)
        self.put(root, "a/one.txt", b"12345")
        os.link(root / "a" / "one.txt", root / "a" / "two.txt")
        os.symlink(outside, root / "link")
        totals, events, _cands = self.collect(root, th)
        self.assertEqual((totals["files"], totals["bytes"]), (1, 5))
        self.assertEqual(totals["links"], 1)
        self.assertEqual(totals["hardlink_duplicates"], 1)
        self.assertEqual([e["rel"] for e in events if e["t"] == "link"], ["link"])

    def test_recent_files_are_flagged(self):
        th = A.Thresholds(large_file_bytes=1, recent_seconds=3600)
        root = self.tmp / "r"
        self.put(root, "ckpt/new.pt", b"abc")
        cands = []
        A.walk(root, th, candidate_sink=cands.append, now=time.time())
        self.assertTrue(cands[0]["recent"])

    def test_root_name_that_is_a_link_is_refused_by_the_walker(self):
        real = self.tmp / "real"
        real.mkdir()
        os.symlink(real, self.tmp / "alias")
        with self.assertRaises(OSError):
            A.walk(self.tmp / "alias", A.Thresholds(), now=FAR_FUTURE)


class AliasTests(Fixture):
    def test_root_level_link_is_one_physical_root_and_one_scan(self):
        real = self.zoo / "ProjA" / ".claude_reports"
        self.put(real, "ckpt/m.pt", b"w" * 40)
        os.symlink(".claude_reports", self.zoo / "ProjA" / ".agent_reports")
        groups = A.alias_map(A.discover_roots(self.zoo))
        self.assertEqual(len(groups), 1)
        self.assertEqual(groups[0]["physical"], str(real.resolve()))
        self.assertEqual(len(groups[0]["aliases"]), 2)
        th = A.Thresholds(large_file_bytes=10, group_files=100, group_bytes=10 ** 9)
        summary = A.scan(A.discover_roots(self.zoo), self.raw_out, self.report_out, th, nas_list=True, now=FAR_FUTURE)
        self.assertEqual(summary["alias_groups"], 1)
        self.assertEqual(summary["totals"]["files"], 1)
        self.assertEqual(len(read_gz(self.raw_out / "candidates.jsonl.gz")), 1)
        listing = gzip.open(self.raw_out / "nas-backup-list.tsv.gz", "rt").read().splitlines()
        self.assertEqual(len(listing), 2)   # one remote copy per name

    def test_project_level_link_resolves_to_the_physical_project_name(self):
        real = self.zoo / "TF-Refiner" / ".claude_reports"
        self.put(real, "ckpt/m.pt", b"w" * 40)
        os.symlink("TF-Refiner", self.zoo / "TF-Rehancer")
        roots = A.discover_roots(self.zoo)
        self.assertEqual(len(roots), 2)
        groups = A.alias_map(roots)
        self.assertEqual(len(groups), 1)
        self.assertEqual(groups[0]["project"], "TF-Refiner")
        summary = A.scan(roots, self.raw_out, self.report_out, A.Thresholds(large_file_bytes=10), now=FAR_FUTURE)
        self.assertEqual(summary["totals"]["files"], 1)
        self.assertEqual(summary["aliases"][0]["names"].__len__(), 2)


class WriteRootTests(Fixture):
    def test_write_roots_inside_audited_roots_or_destination_prefix_are_refused(self):
        root = self.zoo / "ProjA" / ".claude_reports"
        root.mkdir(parents=True)
        groups = A.alias_map([root])
        with self.assertRaises(A.AuditError):
            A.check_write_roots(root / "x", self.report_out, groups, self.db)
        with self.assertRaises(A.AuditError):
            A.check_write_roots(self.raw_out, self.db / "ProjA" / "inv", groups, self.db)
        # Hearting's own raw folder is another project: allowed.
        raw, report = A.check_write_roots(self.db / "hearting" / "inventory", self.report_out, groups, self.db)
        self.assertTrue(raw.endswith("hearting/inventory"))

    def test_scan_refuses_before_writing_anything(self):
        root = self.zoo / "ProjA" / ".claude_reports"
        self.put(root, "a.txt")
        with self.assertRaises(A.AuditError):
            A.scan([root], root / "out", self.report_out, A.Thresholds(), now=FAR_FUTURE)
        self.assertFalse((root / "out").exists())


class PipelineFixture(Fixture):
    """Two projects: cycle layout, declared output, raw-results, checkpoint, legacy, active cycle."""

    def build(self):
        root = self.zoo / "ProjA" / ".claude_reports"
        self.root = root
        sealed = "campaigns/camp1/cycSealed"
        for i in range(6):
            self.put(root, f"{sealed}/artifacts/experiments/e1/outputs/r1/c1/wav/u{i}.wav", wav_bytes(frames=i + 1))
        self.put(root, f"{sealed}/artifacts/report.md", b"# report\n")
        self.put(root, f"{sealed}/manifest.json", json.dumps({"routes": [{"route_id": "rt-aaa"}]}).encode())
        self.put(root, ".runtime/routes/rt-aaa.json",
                 json.dumps({"nodes": [{"outputs": ["experiments/e1/outputs/declared"]}]}).encode())
        for i in range(6):
            self.put(root, f"{sealed}/artifacts/experiments/e1/outputs/declared/u{i}.wav", wav_bytes())
        self.put(root, f"{sealed}/artifacts/raw-results/a.mat", b"MATLAB 5.0 MAT-file" + b"\0" * 140)
        self.put(root, "experiments/slug/runs/run1/ckpt/last.pt", b"PK\x03\x04" + b"w" * 3000)
        self.put(root, "legacy_dump/old/a.npy", b"\x93NUMPY\x01\x00" + (v := b"{'descr': '<f4', 'fortran_order': False, 'shape': (3,), }").__len__().to_bytes(2, "little") + v + b"\0" * 20)
        active = "campaigns/camp1/cycActive"
        for i in range(6):
            self.put(root, f"{active}/artifacts/out/wav{i}.wav", wav_bytes())
        self.th = A.Thresholds(large_file_bytes=2000, group_files=5, group_bytes=10 ** 9)
        return root

    def run_pipeline(self, root=None, *, on_chunk=None):
        root = root or self.build()
        A.scan([root], self.raw_out, self.report_out, self.th, db_root=self.db, now=FAR_FUTURE)
        counts = A.hash_candidates(self.raw_out / "candidates.jsonl.gz", self.raw_out / "hashes.jsonl.gz",
                                   thresholds=self.th, on_chunk=on_chunk)
        groups = A.alias_map([root])
        return counts, A.move_list(self.raw_out / "candidates.jsonl.gz", self.raw_out / "hashes.jsonl.gz",
                                   groups, self.db, self.th)


class MoveListTests(PipelineFixture):
    def rows_by_suffix(self, result):
        return {os.path.relpath(r["source"], self.root): r for r in result["rows"]}

    def test_rows_carry_sha_bytes_destination_rules_and_holds(self):
        counts, result = self.run_pipeline()
        self.assertEqual(counts, {"ok": len(result["rows"])})
        rows = self.rows_by_suffix(result)
        ckpt = rows["experiments/slug/runs/run1/ckpt/last.pt"]
        data = (self.root / "experiments/slug/runs/run1/ckpt/last.pt").read_bytes()
        self.assertEqual(ckpt["sha256"], hashlib.sha256(data).hexdigest())
        self.assertEqual(ckpt["bytes"], len(data))
        self.assertEqual(ckpt["destination"], str(self.db / "ProjA/experiments/slug/runs/run1/ckpt/last.pt"))
        # Held since rules 5: one file moved out of a folder a run resumes from leaves the rest behind.
        self.assertEqual((ckpt["layout"], ckpt["hold"]), ("checkpoint", ["checkpoint-folder"]))
        self.assertEqual((ckpt["release_kind"], ckpt["release"]),
                         ("approve", "이어 학습에 쓰는 폴더의 파일은 그 폴더째 묻는다; 읽는 쪽 없음: 묶음 승인 후보"))
        self.assertEqual(ckpt["bundle"]["path"], "experiments/slug/runs/run1/ckpt")
        self.assertEqual(ckpt["evidence"][0]["format"], "zip")
        group = rows["campaigns/camp1/cycSealed/artifacts/experiments/e1/outputs/r1/c1/wav"]
        self.assertEqual(group["destination"], str(
            self.db / "ProjA/campaigns/camp1/cycSealed/experiments/e1/outputs/r1/c1/wav"))
        self.assertEqual((group["layout"], group["type"], group["files"]), ("cycle", "group", 6))
        self.assertEqual(group["hold"], [])
        self.assertEqual(group["evidence"][0]["format"], "wav")
        self.assertEqual(group["evidence"][0]["sample_rate"], 16000)
        listing = read_gz(group["list_file"])
        self.assertEqual(len(listing), 6)
        self.assertEqual(group["sha256"], hashlib.sha256(Path(group["list_file"]).read_bytes()).hexdigest())
        self.assertEqual(group["bytes"], sum(row["bytes"] for row in listing))

    def test_declared_output_and_raw_results_and_active_cycle_are_held(self):
        _counts, result = self.run_pipeline()
        rows = self.rows_by_suffix(result)
        declared = rows["campaigns/camp1/cycSealed/artifacts/experiments/e1/outputs/declared"]
        self.assertIn("declared-output", declared["hold"])
        self.assertEqual(rows["campaigns/camp1/cycSealed/artifacts/experiments/e1/outputs/r1/c1/wav"]["hold"], [])
        active = rows["campaigns/camp1/cycActive/artifacts/out"]
        self.assertIn("active-run", active["hold"])
        self.assertEqual(result["summary"]["unresolved_routes"], 0)

    def test_raw_results_path_and_directory_bundle_descriptor_hold_candidates(self):
        root = self.zoo / "ProjA" / ".claude_reports"
        cycle = "campaigns/camp/cycB"
        self.put(root, f"{cycle}/manifest.json", b"{}")
        for i in range(6):
            self.put(root, f"{cycle}/artifacts/raw-results/m{i}.mat", b"MATLAB 5.0 MAT-file")
            self.put(root, f"{cycle}/artifacts/bundled/n{i}.mat", b"MATLAB 5.0 MAT-file")
            self.put(root, f"{cycle}/artifacts/plain/p{i}.mat", b"MATLAB 5.0 MAT-file")
        self.put(root, f"{cycle}/artifacts/_internal/directory-bundles/b.json",
                 json.dumps({"directory": {"kind": "cycle-relative", "path": "artifacts/bundled"}}).encode())
        th = A.Thresholds(large_file_bytes=2000, group_files=5, group_bytes=10 ** 9)
        A.scan([root], self.raw_out, self.report_out, th, now=FAR_FUTURE)
        A.hash_candidates(self.raw_out / "candidates.jsonl.gz", self.raw_out / "hashes.jsonl.gz")
        result = A.move_list(self.raw_out / "candidates.jsonl.gz", self.raw_out / "hashes.jsonl.gz",
                             A.alias_map([root]), self.db, th)
        holds = {os.path.basename(r["source"]): r["hold"] for r in result["rows"]}
        self.assertEqual(holds["raw-results"], ["raw-results-bundle"])
        self.assertEqual(holds["bundled"], ["raw-results-bundle"])
        self.assertEqual(holds["plain"], [])

    def _group_holds(self, root, th):
        A.scan([root], self.raw_out, self.report_out, th, now=FAR_FUTURE)
        A.hash_candidates(self.raw_out / "candidates.jsonl.gz", self.raw_out / "hashes.jsonl.gz")
        result = A.move_list(self.raw_out / "candidates.jsonl.gz", self.raw_out / "hashes.jsonl.gz",
                             A.alias_map([root]), self.db, th)
        return {os.path.basename(r["source"]): r for r in result["rows"]}

    def test_group_row_holding_a_raw_results_member_is_held(self):
        root = self.zoo / "ProjA" / ".claude_reports"
        cycle = "campaigns/camp/cycB"
        self.put(root, f"{cycle}/manifest.json", b"{}")
        for name in ("a.wav", "b.wav", "c.wav"):
            self.put(root, f"{cycle}/artifacts/gather/{name}", wav_bytes())
        self.put(root, f"{cycle}/artifacts/gather/raw-results/x.bin", b"x" * 40)
        self.put(root, f"{cycle}/artifacts/plain/p0.wav", wav_bytes())
        self.put(root, f"{cycle}/artifacts/plain/p1.wav", wav_bytes())
        self.put(root, f"{cycle}/artifacts/plain/p2.wav", wav_bytes())
        th = A.Thresholds(large_file_bytes=10 ** 6, group_files=3, group_bytes=10 ** 9)
        rows = self._group_holds(root, th)
        self.assertEqual(rows["gather"]["type"], "group")
        self.assertEqual(rows["gather"]["hold"], ["raw-results-bundle"])
        self.assertEqual(rows["plain"]["hold"], [])   # no raw-results below it: still a candidate

    def test_group_row_containing_a_declared_output_is_held(self):
        root = self.zoo / "ProjA" / ".claude_reports"
        cycle = "campaigns/camp/cycB"
        self.put(root, f"{cycle}/manifest.json", json.dumps({"routes": [{"route_id": "rt-d"}]}).encode())
        self.put(root, ".runtime/routes/rt-d.json",
                 json.dumps({"nodes": [{"outputs": ["gather/out/final.bin"]}]}).encode())
        for name in ("a.wav", "b.wav", "c.wav"):
            self.put(root, f"{cycle}/artifacts/gather/{name}", wav_bytes())
        self.put(root, f"{cycle}/artifacts/gather/out/final.bin", b"x" * 40)
        th = A.Thresholds(large_file_bytes=10 ** 6, group_files=3, group_bytes=10 ** 9)
        rows = self._group_holds(root, th)
        self.assertEqual(rows["gather"]["type"], "group")
        self.assertIn("declared-output", rows["gather"]["hold"])

    def test_unresolved_route_is_counted_and_recent_candidate_is_active(self):
        root = self.zoo / "ProjA" / ".claude_reports"
        cycle = "campaigns/camp/cycC"
        self.put(root, f"{cycle}/manifest.json", json.dumps({"routes": [{"route_id": "rt-missing"}]}).encode())
        self.put(root, f"{cycle}/artifacts/big.npz", b"w" * 3000)
        th = A.Thresholds(large_file_bytes=2000, group_files=5, group_bytes=10 ** 9)
        A.scan([root], self.raw_out, self.report_out, th, now=time.time())   # the fixture is brand new
        A.hash_candidates(self.raw_out / "candidates.jsonl.gz", self.raw_out / "hashes.jsonl.gz")
        result = A.move_list(self.raw_out / "candidates.jsonl.gz", self.raw_out / "hashes.jsonl.gz",
                             A.alias_map([root]), self.db, th)
        self.assertEqual(result["summary"]["unresolved_routes"], 1)
        self.assertEqual(result["rows"][0]["hold"], ["active-run"])

    def test_other_filesystem_destination_is_held(self):
        root = self.build()
        real = A._device_of_existing
        with mock.patch.object(A, "_device_of_existing",
                               side_effect=lambda path: -7 if str(path).startswith(str(self.db)) else real(path)):
            _counts, result = self.run_pipeline(root)
        self.assertTrue(all("cross-filesystem" in r["hold"] for r in result["rows"]))

    def test_legacy_layout_and_destination_conflict(self):
        self.build()
        conflict = self.db / "ProjA/experiments/slug/runs/run1/ckpt/last.pt"
        conflict.parent.mkdir(parents=True)
        conflict.write_bytes(b"already here")
        _counts, result = self.run_pipeline(self.root)
        rows = self.rows_by_suffix(result)
        self.assertIn("destination-conflict", rows["experiments/slug/runs/run1/ckpt/last.pt"]["hold"])
        self.assertEqual(conflict.read_bytes(), b"already here")

    def test_nothing_that_would_split_a_checkpoint_folder_is_movable(self):
        root = self.zoo / "ProjA" / ".claude_reports"
        cycle = "campaigns/c/y"
        self.put(root, f"{cycle}/manifest.json", b"{}")
        resume = f"{cycle}/artifacts/one/checkpoints-r3/exp/resume"
        self.put(root, f"{resume}/e1/state.json", b"s" * 3000)            # large: a row of its own
        for i in range(6):
            self.put(root, f"{resume}/e{i}/model.pt", b"w" * 10)          # a group inside the folder
            self.put(root, f"{cycle}/artifacts/two/plain{i}.npz", b"a" * 10)
            self.put(root, f"{cycle}/artifacts/three/plain{i}.npz", b"b" * 10)
        self.put(root, f"{cycle}/artifacts/two/ckpt/last.pt", b"w" * 10)  # a group above it that takes one file of it
        self.put(root, f"{cycle}/artifacts/three/ckpt.pt", b"w" * 10)     # a file of that name is no folder
        th = A.Thresholds(large_file_bytes=2000, group_files=5, group_bytes=10 ** 9)
        A.scan([root], self.raw_out, self.report_out, th, now=FAR_FUTURE)
        A.hash_candidates(self.raw_out / "candidates.jsonl.gz", self.raw_out / "hashes.jsonl.gz")
        result = A.move_list(self.raw_out / "candidates.jsonl.gz", self.raw_out / "hashes.jsonl.gz",
                             A.alias_map([root]), self.db, th)
        holds = {os.path.relpath(r["source"], root / cycle / "artifacts"): r["hold"] for r in result["rows"]}
        self.assertEqual(holds, {"one/checkpoints-r3/exp/resume/e1/state.json": ["checkpoint-folder"],
                                 "one/checkpoints-r3/exp/resume": ["checkpoint-folder"],
                                 "two": ["checkpoint-folder"], "three": []})
        self.assertEqual({r["bundle"]["path"] for r in result["rows"] if "one/" in r["source"]}, {"artifacts/one/checkpoints-r3"})

    def test_legacy_destination_names_the_physical_root(self):
        root = self.zoo / "ProjA" / ".claude_reports"
        self.put(root, "stray/ckpt/old.pt", b"w" * 3000)
        th = A.Thresholds(large_file_bytes=2000, group_files=5, group_bytes=10 ** 9)
        A.scan([root], self.raw_out, self.report_out, th, now=FAR_FUTURE)
        A.hash_candidates(self.raw_out / "candidates.jsonl.gz", self.raw_out / "hashes.jsonl.gz")
        result = A.move_list(self.raw_out / "candidates.jsonl.gz", self.raw_out / "hashes.jsonl.gz",
                             A.alias_map([root]), self.db, th)
        row = result["rows"][0]
        self.assertEqual(row["layout"], "legacy")
        self.assertEqual(row["destination"], str(self.db / "ProjA/legacy/.claude_reports/stray/ckpt/old.pt"))

    def test_referenced_candidate_is_held(self):
        root = self.zoo / "ProjA" / ".claude_reports"
        cycle = "campaigns/c/y"
        self.put(root, f"{cycle}/manifest.json", b"{}")
        self.put(root, f"{cycle}/artifacts/data/big.npz", b"w" * 3000)
        self.put(root, f"{cycle}/artifacts/summary.md", b"results come from data/big.npz\n")
        th = A.Thresholds(large_file_bytes=2000, group_files=5, group_bytes=10 ** 9)
        A.scan([root], self.raw_out, self.report_out, th, now=FAR_FUTURE)
        A.hash_candidates(self.raw_out / "candidates.jsonl.gz", self.raw_out / "hashes.jsonl.gz")
        result = A.move_list(self.raw_out / "candidates.jsonl.gz", self.raw_out / "hashes.jsonl.gz",
                             A.alias_map([root]), self.db, th)
        self.assertEqual(result["rows"][0]["hold"], ["referenced"])

    def test_file_changing_while_hashed_is_held_as_changing(self):
        root = self.build()
        target = root / "experiments/slug/runs/run1/ckpt/last.pt"
        state = {"done": False}

        def append_once(rel):
            if rel.endswith("last.pt") and not state["done"]:
                state["done"] = True
                with open(target, "ab") as stream:
                    stream.write(b"more")
        counts, result = self.run_pipeline(root, on_chunk=append_once)
        self.assertEqual(counts.get("changing"), 1)
        row = self.rows_by_suffix(result)["experiments/slug/runs/run1/ckpt/last.pt"]
        self.assertIn("changing", row["hold"])
        self.assertIsNone(row["sha256"])

    def test_deadline_marks_remaining_as_not_hashed_and_rerun_resumes(self):
        root = self.build()
        A.scan([root], self.raw_out, self.report_out, self.th, now=FAR_FUTURE)
        counts = A.hash_candidates(self.raw_out / "candidates.jsonl.gz", self.raw_out / "hashes.jsonl.gz",
                                   thresholds=self.th, deadline=time.monotonic() - 1)
        self.assertEqual(list(counts), ["not-hashed: deadline"])
        again = A.hash_candidates(self.raw_out / "candidates.jsonl.gz", self.raw_out / "hashes.jsonl.gz",
                                  thresholds=self.th, resume=True)
        self.assertEqual(again, {})   # every id already has a row; none is recomputed
        statuses = {r["status"] for r in read_gz(self.raw_out / "hashes.jsonl.gz")}
        self.assertEqual(statuses, {"not-hashed: deadline"})
        result = A.move_list(self.raw_out / "candidates.jsonl.gz", self.raw_out / "hashes.jsonl.gz",
                             A.alias_map([root]), self.db, self.th)
        self.assertTrue(all("not-hashed" in r["hold"] for r in result["rows"]))

    def test_resume_after_a_killed_writer_drops_the_cut_tail_and_move_list_still_runs(self):
        root = self.build()
        A.scan([root], self.raw_out, self.report_out, self.th, now=FAR_FUTURE)
        cands, out = self.raw_out / "candidates.jsonl.gz", self.raw_out / "hashes.jsonl.gz"
        A.hash_candidates(cands, out, thresholds=self.th)
        total = len(read_gz(out))
        data = out.read_bytes()
        out.write_bytes(data[:-12])                      # what a SIGKILL mid-write leaves behind
        groups = A.alias_map([root])
        cut = A.move_list(cands, out, groups, self.db, self.th)   # a cut tail must not stop the readers
        self.assertTrue(cut["rows"])
        self.assertIsInstance(A._hash_tally(out), dict)
        A.hash_candidates(cands, out, thresholds=self.th, resume=True)
        rows = read_gz(out)                              # strict read: the file is whole again
        self.assertEqual(len(rows), total)
        self.assertEqual({r["status"] for r in rows}, {"ok"})
        self.assertFalse(out.with_name(out.name + ".partial").exists())
        result = A.move_list(cands, out, groups, self.db, self.th)
        self.assertFalse(any("not-hashed" in r["hold"] for r in result["rows"]))

    def test_whole_pipeline_changes_nothing_and_creates_no_destination(self):
        root = self.build()
        before = tree_state(root)
        self.run_pipeline(root)
        self.assertEqual(tree_state(root), before)
        self.assertFalse(self.db.exists())
        # Only the two write roots were created.
        self.assertEqual({p.name for p in (self.tmp / "out").iterdir()}, {"raw", "report"})


class ReaderTests(Fixture):
    """Who reads a bundle, and what lets each held row go."""

    CAMP = "campaigns/camp"
    TH = A.Thresholds(large_file_bytes=2000, group_files=4, group_bytes=10 ** 9)

    def setUp(self):
        super().setUp()
        self.root = self.zoo / "ProjA" / ".claude_reports"

    def cycle(self, name, files=(), *, closed=True, raw=0):
        for rel, text in dict(files).items():
            self.put(self.root, f"{self.CAMP}/{name}/{rel}", text.encode() if isinstance(text, str) else text)
        for i in range(raw):
            self.put(self.root, f"{self.CAMP}/{name}/artifacts/raw-results/m{i}.mat", b"MATLAB 5.0 MAT-file" + bytes([i]))
        if closed:
            self.put(self.root, f"{self.CAMP}/{name}/manifest.json", b"{}")

    def audit(self, now=FAR_FUTURE, root=None):
        root = root or self.root
        A.scan([root], self.raw_out, self.report_out, self.TH, now=now)
        (self.raw_out / "hashes.jsonl.gz").unlink(missing_ok=True)
        A.hash_candidates(self.raw_out / "candidates.jsonl.gz", self.raw_out / "hashes.jsonl.gz", thresholds=self.TH)
        result = A.move_list(self.raw_out / "candidates.jsonl.gz", self.raw_out / "hashes.jsonl.gz",
                             A.alias_map([root]), self.db, self.TH, now=now)
        self.assertEqual([r["source"] for r in result["rows"] if r["hold"] and not r["release"]], [])
        self.assertEqual([r["source"] for r in result["rows"] if not r["hold"] and r["release"]], [])
        return result

    def bundle(self, result, cycle, path="artifacts/raw-results"):
        found = [b for b in result["bundles"] if (b["cycle"], b["path"]) == (f"{self.CAMP}/{cycle}", path)]
        self.assertEqual(len(found), 1, [(b["cycle"], b["path"]) for b in result["bundles"]])
        return found[0]

    def row(self, result, end):
        return next(r for r in result["rows"] if r["source"].endswith(end))

    def test_referenced_needs_the_whole_path_or_the_hash(self):
        big = b"w" * 3000
        cases = {"see best.npz for it": False, "see other/best.npz": False, "x/data/run/best.npz": False,
                 "../2026-01-02_other/artifacts/data/run/best.npz": False, "data/run/best.npz.bak": False,
                 "[a](data/run/best.npz).": True, "./data/run/best.npz": True,
                 "/any/2026-01-01_c/artifacts/data/run/best.npz": True, hashlib.sha256(big).hexdigest(): True}
        for text, held in cases.items():
            with self.subTest(text=text):
                self.cycle("2026-01-01_c", {"artifacts/data/run/best.npz": big, "artifacts/REPORT.md": text})
                self.assertEqual(self.row(self.audit(), "best.npz")["hold"], ["referenced"] if held else [])

    def test_a_one_word_folder_name_in_a_sentence_is_not_a_reference(self):
        files = {f"artifacts/logs/r{i}.wav": wav_bytes() for i in range(5)}
        self.cycle("2026-01-01_c", {**files, "artifacts/REPORT.md": "the logs are kept"})
        self.assertEqual(self.row(self.audit(), "/logs")["hold"], [])
        self.cycle("2026-01-01_c", {"artifacts/REPORT.md": "kept in logs/ for now"})
        self.assertEqual(self.row(self.audit(), "/logs")["hold"], ["referenced"])

    def test_other_cycles_that_name_a_bundle_are_its_readers_with_count_and_hash(self):
        self.cycle("2026-01-01_src", {"artifacts/REPORT.md": "own mention raw-results/m0.mat"}, raw=5)
        self.cycle("2026-01-02_next", {"artifacts/reuse.json": json.dumps(
            [{"path": f"/nas/x/{self.CAMP}/2026-01-01_src/artifacts/raw-results/m{i}.mat", "sha256": f"{i}" * 64}
             for i in range(3)])})
        self.cycle("2026-01-03_link", {"artifacts/REPORT.md": "[m](../../2026-01-01_src/artifacts/raw-results/m1.mat)"})
        self.cycle("2026-01-04_none", {"artifacts/REPORT.md": "m1.mat of an earlier run"})
        result = self.audit()
        row = self.row(result, "raw-results")
        self.assertEqual(row["readers"], [{"cycle": f"{self.CAMP}/2026-01-02_next", "count": 3, "with_hash": 3},
                                          {"cycle": f"{self.CAMP}/2026-01-03_link", "count": 1, "with_hash": 0}])
        self.assertIn("read-by-other-cycle", row["hold"])
        self.assertEqual(row["release_kind"], "ask-together")
        self.assertIn("읽는 사이클 2개", row["release"])
        self.assertEqual(self.bundle(result, "2026-01-01_src")["state"], "has-readers")

    def test_a_movable_file_that_another_cycle_reads_is_held_and_one_nobody_reads_is_not(self):
        self.cycle("2026-01-01_src", {"artifacts/a/one.npz": b"a" * 3000, "artifacts/b/two.npz": b"b" * 3000})
        self.cycle("2026-01-02_next", {"artifacts/n.md": f"{self.CAMP}/2026-01-01_src/artifacts/a/one.npz"})
        result = self.audit()
        self.assertEqual(self.row(result, "one.npz")["hold"], ["read-by-other-cycle"])
        self.assertEqual((self.row(result, "two.npz")["hold"], self.row(result, "two.npz")["readers"]), ([], []))
        self.assertEqual(result["summary"]["movable_bytes"] + result["summary"]["held_bytes"], 6000)

    def test_a_hash_without_a_path_is_a_reader_unless_the_reader_holds_its_own_copy(self):
        big = b"w" * 3000
        note = {"artifacts/n.md": f"input {hashlib.sha256(big).hexdigest()}"}
        self.cycle("2026-01-01_src", {"artifacts/a/one.npz": big})
        self.cycle("2026-01-02_hash", note)
        self.cycle("2026-01-03_copy", {**note, "artifacts/a/copy.npz": big})
        readers = self.row(self.audit(), "one.npz")["readers"]
        self.assertEqual(readers, [{"cycle": f"{self.CAMP}/2026-01-02_hash", "count": 1, "with_hash": 1}])

    def test_bundles_that_read_each_other_are_one_set_and_an_input_named_by_configs_stays(self):
        src = f"{self.CAMP}/2026-01-01_src/artifacts/raw-results"
        prep = f"{self.CAMP}/2026-01-01_prep/artifacts/raw-results"
        self.cycle("2026-01-01_src", raw=5)
        self.cycle("2026-01-01_prep", raw=5)
        self.cycle("2026-01-02_mid", {"artifacts/raw-results/reuse.json": f'"{src}/m0.mat" "{prep}/m1.mat"'}, raw=5)
        self.cycle("2026-01-03_end", {"artifacts/raw-results/reuse.json":
                                      f'"{self.CAMP}/2026-01-02_mid/artifacts/raw-results/m0.mat"',
                                      "artifacts/train.yaml": f"rows: {prep}/m0.mat"}, raw=5)
        self.cycle("2026-01-04_alone", raw=5)
        result = self.audit()
        self.assertEqual([c["bundles"] for c in result["chains"]],
                         [[f"{self.CAMP}/{name}/artifacts/raw-results"
                           for name in ("2026-01-01_src", "2026-01-02_mid", "2026-01-03_end")]])
        chain = result["chains"][0]["id"]
        self.assertEqual([self.bundle(result, n)["chain"] for n in ("2026-01-01_src", "2026-01-03_end", "2026-01-01_prep")],
                         [chain, chain, None])
        self.assertEqual(self.bundle(result, "2026-01-03_end")["release_kind"], "ask-together")
        self.assertEqual(self.bundle(result, "2026-01-01_prep")["release_kind"], "keep")
        self.assertEqual(self.bundle(result, "2026-01-01_prep")["state"], "has-readers")
        alone = self.bundle(result, "2026-01-04_alone")
        self.assertEqual((alone["state"], alone["release"]), ("no-readers", "읽는 쪽 없음: 묶음 승인 후보"))

    def test_a_cycle_without_a_manifest_is_unclosed_with_its_age_and_active_only_while_written(self):
        self.cycle("2026-01-01_open", closed=False, raw=5)
        written = time.time()
        row = self.row(self.audit(now=written + 9.5 * 86400), "raw-results")
        self.assertEqual(row["hold"], ["raw-results-bundle", "unclosed"])
        self.assertEqual(row["release_kind"], "close-cycle")
        self.assertIn("닫히지 않음(9일째)", row["release"])
        row = self.row(self.audit(now=written), "raw-results")
        self.assertIn("active-run", row["hold"])
        self.assertNotIn("unclosed", row["hold"])
        self.assertEqual(row["release_kind"], "wait")

    def test_a_bundle_line_has_the_descriptor_values_and_a_place_that_survives_a_move(self):
        digest = "sha256:" + "ab" * 32
        self.cycle("2026-01-01_src", {"artifacts/_internal/directory-bundles/raw.json": json.dumps(
            {"directory": {"kind": "cycle-relative", "path": "artifacts/raw-results"}, "tree_digest": digest,
             "file_count": 7, "total_bytes": 99})}, raw=5)
        self.cycle("2026-01-02_plain", raw=5)
        self.cycle("2026-01-03_hash", {"artifacts/n.md": f"bundle {'ab' * 32}"})
        result = self.audit()
        line = self.bundle(result, "2026-01-01_src")
        self.assertEqual((line["bundle_hash"], line["files"], line["bytes"]), (digest, 7, 99))
        self.assertEqual([r["cycle"] for r in line["readers"]], [f"{self.CAMP}/2026-01-03_hash"])
        plain = self.bundle(result, "2026-01-02_plain")
        self.assertEqual((plain["bundle_hash"], plain["files"], plain["bytes"]), (None, 5, 100))
        self.assertNotIn(str(self.tmp), json.dumps([result["bundles"], result["chains"]]))
        moved = self.tmp / "elsewhere" / "ProjA" / ".claude_reports"
        moved.parent.mkdir(parents=True)
        self.root.rename(moved)
        self.assertEqual(self.audit(root=moved)["bundles"], result["bundles"])

    def test_a_release_stays_and_a_campaign_wide_leftover_means_only_its_listed_files(self):
        self.cycle("2026-01-01_rel", {f"artifacts/raw-results/releases/v{i}.mat": b"MATLAB" for i in range(5)})
        row = self.row(self.audit(), "releases")
        self.assertEqual((row["release_kind"], row["release"]), ("keep", "배포본(releases/)이라 남김"))
        for i in range(5):
            self.cycle(f"2026-02-0{i + 1}_small", {"artifacts/x.wav": wav_bytes(), "artifacts/raw-results/y.wav": wav_bytes()})
        row = self.row(self.audit(), "/camp")
        self.assertEqual(row["bundle"], {"cycle": None, "path": self.CAMP})
        self.assertIn("폴더째가 아니라", row["release"])
        self.cycle("2026-03-01_use", {"artifacts/c.yaml": f"x: {self.CAMP}/2026-02-01_small/artifacts/x.wav"})
        row = self.row(self.audit(), "/camp")            # one file of it is an input; the scattered rest is not
        self.assertEqual(row["release_kind"], "ask-together")
        self.assertIn("설정 파일이 가리키는 파일은 입력이라 남김", row["release"])

    def test_only_the_head_of_a_large_text_is_read_and_the_output_counts_it(self):
        path = f"{self.CAMP}/2026-01-01_src/artifacts/raw-results/m0.mat"
        self.cycle("2026-01-01_src", raw=5)
        self.cycle("2026-01-02_head", {"artifacts/raw-results/list.json": f'"{path}"' + " " * 400})
        self.cycle("2026-01-03_tail", {"artifacts/raw-results/list.json": " " * 400 + f'"{path}"'})
        with mock.patch.object(A, "READER_RAW_FILE_BYTES", 300):
            result = self.audit()
        self.assertEqual([r["cycle"] for r in self.bundle(result, "2026-01-01_src")["readers"]],
                         [f"{self.CAMP}/2026-01-02_head"])
        self.assertEqual(result["readers_read"]["coverage"][0]["head_only_files"], 2)

    def test_without_the_scan_the_readers_are_unknown_never_none(self):
        self.cycle("2026-01-01_src", raw=5)
        self.audit()
        (self.raw_out / "scan-dirs.jsonl.gz").unlink()
        result = A.move_list(self.raw_out / "candidates.jsonl.gz", self.raw_out / "hashes.jsonl.gz",
                             A.alias_map([self.root]), self.db, self.TH, now=FAR_FUTURE)
        self.assertTrue(result["readers_read"]["problem"])
        self.assertIsNone(result["rows"][0]["readers"])
        self.assertEqual(result["rows"][0]["release_kind"], "unknown")

    def retire(self, name, *, kept=(), sealed=True, told=False, delete=True, **changed):
        """Seal the raw tree of a cycle as one bundle, write its marker and delete what the marker does not keep."""
        cycle = self.root / self.CAMP / name
        tree = B.scan_tree(cycle, "artifacts/raw-results")
        listing = "".join(f"{leaf.path}\t{leaf.size}\t{leaf.digest[7:]}\n" for leaf in tree.leaves).encode()
        path = f"{B.DESCRIPTOR_DIRECTORY}/raw-results.retired.files.tsv"
        self.put(cycle, path, listing)
        if sealed:
            self.put(cycle, f"{B.DESCRIPTOR_DIRECTORY}/raw-results.json", tree.descriptor)
        elif not told:
            self.put(cycle, "manifest.json", json.dumps({"artifact_revisions": [
                {"locator": {"path": f"artifacts/raw-results/{leaf.path}"}, "content_digest": leaf.digest, "byte_size": leaf.size}
                for leaf in tree.leaves]}).encode())
        else:                               # the refresh that retired it took the rows; the recording events stay
            self.put(cycle, "manifest.json", json.dumps({"artifact_revisions": [], "events": [
                {"event_type": "artifact.revision.recorded", "payload": {"locator": f"artifacts/raw-results/{leaf.path}"},
                 "provenance": {"source_digest": leaf.digest}} for leaf in tree.leaves]}).encode())
        self.put(cycle, f"{B.DESCRIPTOR_DIRECTORY}/raw-results.retired.json", json.dumps({
            **tree.body, "schema": B.RETIRED_SCHEMA, "kept": list(kept),
            "file_list": {"path": path, "sha256": hashlib.sha256(listing).hexdigest()}, "reason": "끝남",
            "deleted_on": "2026-12-23", "approval": "R1 지워", "rebuild": "없음", "deleted_with": [], **changed}).encode())
        for leaf in tree.leaves if delete else ():
            if leaf.path not in kept:
                (cycle / "artifacts/raw-results" / leaf.path).unlink()

    def again(self):
        """The move list made again from the scan and the hashes there already are."""
        return A.move_list(self.raw_out / "candidates.jsonl.gz", self.raw_out / "hashes.jsonl.gz",
                           A.alias_map([self.root]), self.db, self.TH, now=FAR_FUTURE)

    def test_a_bundle_deleted_after_approval_is_retired_neither_held_nor_missing(self):
        for sealed, told in ((True, False), (False, False), (False, True)):
            for fresh_scan in (True, False):
                with self.subTest(sealed=sealed, told=told, fresh_scan=fresh_scan):
                    name = f"2026-01-01_src{sealed:d}{told:d}{fresh_scan:d}"
                    self.cycle(name, raw=5)
                    self.cycle("2026-01-02_next", {"artifacts/n.md": f"{self.CAMP}/{name}/artifacts/raw-results/m0.mat"})
                    before = self.audit()
                    self.assertTrue(self.row(before, f"{name}/artifacts/raw-results")["hold"])
                    self.retire(name, sealed=sealed, told=told)
                    result = self.audit() if fresh_scan else self.again()
                    self.assertEqual([r["source"] for r in result["rows"] if name in r["source"]], [])
                    line = self.bundle(result, name)
                    self.assertEqual((line["state"], line["release_kind"], line["files"], line["bytes"]),
                                     ("retired", "retired", 5, 100))
                    self.assertEqual(line["release"], "물러남: 2026-12-23에 승인받아 지움(까닭 끝남), 파일 5개 100 B")
                    self.assertEqual(line["retirement"]["approval"], "R1 지워")
                    self.assertEqual(result["summary"]["retired"], {"rows": 0, "bytes": 0} if fresh_scan
                                     else {"rows": 1, "bytes": 100})
                    self.assertEqual(result["bundles"][-1]["state"], "retired")      # the ones still there come first

    def test_a_moved_bundle_says_where_it_went_and_is_not_called_deleted(self):
        place = {"kind": "raw-data-root", "path": "ProjA/campaigns/camp/2026-01-01_src/raw-results"}
        self.cycle("2026-01-01_src", {"artifacts/raw-results/keep.npz": b"k" * 3000}, raw=5)
        self.audit()
        self.retire("2026-01-01_src", kept=["keep.npz"], moved_to=place)
        for result, left in ((self.again(), {"rows": 1, "bytes": 100}), (self.audit(), {"rows": 0, "bytes": 0})):
            line = self.bundle(result, "2026-01-01_src")
            self.assertEqual((line["state"], line["release_kind"], line["retirement"]["moved_to"]), ("moved", "moved", place))
            self.assertEqual(line["release"], f"옮김: 2026-12-23에 원자료 자리로 옮김(새 자리 {place['path']}, 까닭 끝남), "
                                              "파일 5개 100 B, 남긴 파일 1개")
            self.assertEqual((result["summary"]["moved"], result["summary"]["retired"]), (left, {"rows": 0, "bytes": 0}))
            self.assertEqual(self.row(result, "keep.npz")["release"], "옮긴 묶음에서 남기기로 한 파일이라 그대로 둠")
        text = "\n".join(A._render_bundles({k: result[k] for k in ("bundles", "chains", "readers_read")}))
        self.assertIn("| 옮김 |", text)
        self.assertIn("옮긴 묶음 1개: 원자료 자리로 옮긴 파일 5개, 100 B", text)
        self.assertNotIn("물러난 묶음", text)
        self.assertNotIn("| 물러남 |", text)

    def test_the_files_a_retired_bundle_keeps_are_rows_that_stay(self):
        self.cycle("2026-01-01_src", {"artifacts/raw-results/keep.npz": b"k" * 3000}, raw=5)
        self.audit()
        self.retire("2026-01-01_src", kept=["keep.npz"])
        for result in (self.again(), self.audit()):
            row = self.row(result, "keep.npz")
            self.assertEqual((row["release_kind"], row["release"]), ("keep", "물러난 묶음에서 남기기로 한 파일이라 그대로 둠"))
            self.assertEqual([r["source"] for r in result["rows"]], [row["source"]])
            self.assertIn("남긴 파일 1개", self.bundle(result, "2026-01-01_src")["release"])

    def test_a_marker_that_does_not_hold_says_why_and_the_bundle_is_held_as_before(self):
        for name, changes, why in (("2026-01-01_count", {"file_count": 4}, "표지를 믿을 수 없음"),
                                   ("2026-01-02_kept", {"kept": ["m9.mat"]}, "표지를 믿을 수 없음"),
                                   ("2026-01-03_early", {"delete": False}, "지울 파일이 아직 남음"),
                                   ("2026-01-05_place", {"moved_to": {"kind": "raw-data-root", "path": "/P/x"}}, "표지를 믿을 수 없음"),
                                   ("2026-01-06_moving", {"moved_to": {"kind": "raw-data-root", "path": "P/x"}},
                                    "옮길 파일이 아직 남음, 맞추면 옮김으로 봄")):
            with self.subTest(name):
                self.cycle(name, raw=5)
                self.retire(name, **{"delete": False, **changes})
                result = self.audit()
                self.assertIn("raw-results-bundle", self.row(result, f"{name}/artifacts/raw-results")["hold"])
                line = self.bundle(result, name)
                self.assertEqual(line["state"], "no-readers")
                self.assertIn(why, line["release"])
        self.cycle("2026-01-04_other", raw=5)
        self.retire("2026-01-04_other")
        self.put(self.root, f"{self.CAMP}/2026-01-04_other/{B.DESCRIPTOR_DIRECTORY}/raw-results.json", json.dumps(
            {"directory": {"kind": "cycle-relative", "path": "artifacts/raw-results"}, "file_count": 6}).encode())
        self.assertIn("표지가 묶음과 안 맞음", self.bundle(self.audit(), "2026-01-04_other")["release"])

    def test_a_marker_written_wrong_is_a_line_of_its_own_and_stops_nothing(self):
        """It names no bundle rightly, so no folder is called retired or put forward for deletion on its word."""
        cases = {"list": ({"file_list": {"path": "raw-results.retired.files.tsv", "sha256": "0" * 64}}, "표지를 믿을 수 없음"),
                 "other": ({"directory": {"kind": "cycle-relative", "path": "artifacts/reports"}}, "봉인된 기록이 없음"),
                 "none": ({"directory": {"kind": "cycle-relative", "path": "artifacts/raw-result"}}, "봉인된 기록이 없음"),
                 "empty": ({"directory": {"kind": "cycle-relative", "path": ""}}, "표지를 믿을 수 없음"),
                 "up": ({"directory": {"kind": "cycle-relative", "path": "../../x"}}, "표지를 믿을 수 없음"),
                 "text": ({"directory": "artifacts/raw-results"}, "표지를 믿을 수 없음")}
        for sealed in (True, False):
            for case, (changed, why) in cases.items():
                with self.subTest(sealed=sealed, case=case):
                    name = f"2026-01-01_{case}{sealed:d}"
                    self.cycle(name, {"artifacts/reports/final.md": "report"}, raw=5)
                    self.retire(name, sealed=sealed, delete=False, **changed)
                    result = self.audit()
                    self.assertTrue(self.row(result, f"{name}/artifacts/raw-results")["hold"])
                    self.assertEqual(self.bundle(result, name)["state"], "no-readers")
                    mine = {b["path"]: b for b in result["bundles"] if name in b["cycle"]}
                    self.assertNotIn("retired", {b["state"] for b in mine.values()})
                    if case == "list" and sealed:       # it names the sealed bundle, only its list is wrong
                        said = mine["artifacts/raw-results"]
                    else:
                        said = mine.pop(f"{B.DESCRIPTOR_DIRECTORY}/raw-results.retired.json")
                        self.assertNotIn("승인 후보", said["release"])
                    self.assertIn(why, said["release"])
                    self.assertEqual(set(mine), {"artifacts/raw-results"})
                    A._render_bundles({k: result[k] for k in ("bundles", "chains", "readers_read")})

    def test_the_report_names_retired_bundles(self):
        self.cycle("2026-01-01_src", raw=5)
        self.cycle("2026-01-02_live", raw=5)
        self.retire("2026-01-01_src")
        result = self.audit()
        text = "\n".join(A._render_bundles({k: result[k] for k in ("bundles", "chains", "readers_read")}))
        self.assertIn("물러난 묶음 1개: 승인받아 지운 파일 5개, 100 B", text)
        self.assertIn("| 물러남 |", text)

    def test_finding_readers_hashes_nothing_and_changes_nothing(self):
        self.cycle("2026-01-01_src", raw=5)
        self.cycle("2026-01-02_next", {"artifacts/n.md": f"{self.CAMP}/2026-01-01_src/artifacts/raw-results/m0.mat"})
        self.audit()
        before = tree_state(self.zoo)
        with mock.patch.object(A, "hash_file", side_effect=AssertionError("hash_file")):
            A.move_list(self.raw_out / "candidates.jsonl.gz", self.raw_out / "hashes.jsonl.gz",
                        A.alias_map([self.root]), self.db, self.TH, now=FAR_FUTURE)
        self.assertEqual(tree_state(self.zoo), before)


class ProtectedMemberTests(Fixture):
    """A report example a same-cycle report names is no candidate; it is no group member either."""

    CYCLE = "campaigns/camp/cyc"
    TH = A.Thresholds(large_file_bytes=10 ** 6, group_files=3, group_bytes=10 ** 9)

    def build(self):
        root = self.zoo / "ProjA" / ".claude_reports"
        self.root = root
        art = f"{self.CYCLE}/artifacts"
        self.put(root, f"{self.CYCLE}/manifest.json", b"{}")
        self.put(root, f"{art}/report.md", b"see examples/a.wav for the sample\n")
        self.put(root, f"{art}/data/examples/a.wav", wav_bytes(frames=500))      # named by the report -> protected
        for i in range(4):
            self.put(root, f"{art}/data/c{i}.wav", wav_bytes(frames=100 + i))
        self.cands = self.raw_out / "candidates.jsonl.gz"
        self.hashes = self.raw_out / "hashes.jsonl.gz"
        return root

    def scan_and_hash(self):
        A.scan([self.root], self.raw_out, self.report_out, self.TH, now=FAR_FUTURE)
        A.hash_candidates(self.cands, self.hashes, thresholds=self.TH)

    def group_cand(self):
        return [c for c in read_gz(self.cands) if c["type"] == "group"][0]

    def old_style_hashes(self, include_only=None):
        """The hash result a build before this rule made: the member list holds the protected example too."""
        group = self.group_cand()
        members = []
        for path in sorted((self.root / group["rel"]).rglob("*.wav")):
            data = path.read_bytes()
            members.append({"rel": str(path.relative_to(self.root)), "sha256": hashlib.sha256(data).hexdigest(),
                            "bytes": len(data)})
        if include_only:
            members = [m for m in members if m["rel"].endswith(include_only)]
        old = self.raw_out / "old-lists" / "g.jsonl.gz"
        old.parent.mkdir(parents=True, exist_ok=True)
        with gzip.open(old, "wt", encoding="utf-8") as stream:
            for member in members:
                stream.write(json.dumps(member, sort_keys=True) + "\n")
        sha, size = A._file_sha256(old)
        row = {"id": group["id"], "root": group["root"], "type": "group", "status": "ok", "sha256": sha,
               "bytes": sum(m["bytes"] for m in members), "files": len(members), "list_file": str(old), "list_bytes": size}
        out = self.raw_out / "hashes-old.jsonl.gz"
        with gzip.open(out, "wt", encoding="utf-8") as stream:
            stream.write(json.dumps(row, sort_keys=True) + "\n")
        return out, old, members

    def test_a_new_hash_leaves_the_protected_example_out_of_the_member_list(self):
        self.build()
        self.scan_and_hash()
        group = self.group_cand()
        row = read_gz(self.hashes)[0]
        members = read_gz(row["list_file"])
        self.assertEqual(sorted(m["rel"] for m in members), sorted(f"{self.CYCLE}/artifacts/data/c{i}.wav" for i in range(4)))
        self.assertFalse(any(m["rel"].endswith("examples/a.wav") for m in members))
        self.assertEqual((row["files"], row["bytes"]), (group["files"], group["bytes"]))
        # the scanner never listed it on its own either
        self.assertFalse([c for c in read_gz(self.cands) if c["rel"].endswith("examples/a.wav")])

    def test_move_list_drops_protected_members_of_an_old_list_without_hashing_again(self):
        self.build()
        self.scan_and_hash()
        old_hashes, old_list, members = self.old_style_hashes()
        self.assertEqual(len(members), 5)
        old_sha = A._file_sha256(old_list)
        group = self.group_cand()
        with mock.patch.object(A, "hash_file", side_effect=AssertionError("hash")):
            result = A.move_list(self.cands, old_hashes, A.alias_map([self.root]), self.db, self.TH,
                                 lists_dir=self.raw_out / "group-lists")
        self.assertEqual(len(result["rows"]), 1)
        row = result["rows"][0]
        protected = [m for m in members if m["rel"].endswith("examples/a.wav")][0]
        self.assertEqual(row["protected_excluded"], {"files": 1, "bytes": protected["bytes"]})
        self.assertEqual((row["files"], row["bytes"]), (group["files"], group["bytes"]))   # the scanner's candidate
        self.assertEqual(A._file_sha256(old_list), old_sha)                                 # old list untouched
        self.assertNotEqual(row["list_file"], str(old_list))
        self.assertTrue(row["list_file"].endswith(".protected-excluded.jsonl.gz"))
        self.assertTrue(Path(row["list_file"]).is_relative_to(self.raw_out / "group-lists"))
        new_members = read_gz(row["list_file"])
        self.assertEqual(len(new_members), 4)
        self.assertFalse(any(m["rel"].endswith("examples/a.wav") for m in new_members))
        for member in new_members:                                                          # hashes carried over
            self.assertEqual(member, next(m for m in members if m["rel"] == member["rel"]))
        self.assertEqual(row["sha256"], hashlib.sha256(Path(row["list_file"]).read_bytes()).hexdigest())
        self.assertEqual(row["list_bytes"], Path(row["list_file"]).stat().st_size)
        self.assertEqual(row["bytes"], sum(m["bytes"] for m in new_members))
        excluded = result["summary"]["protected_excluded"]
        self.assertEqual((excluded["groups"], excluded["files"], excluded["bytes"], excluded["dropped_rows"]),
                         (1, 1, protected["bytes"], 0))

    def test_a_group_left_with_no_member_has_no_row_and_is_only_counted(self):
        self.build()
        self.scan_and_hash()
        old_hashes, _old, members = self.old_style_hashes(include_only="examples/a.wav")
        self.assertEqual(len(members), 1)
        result = A.move_list(self.cands, old_hashes, A.alias_map([self.root]), self.db, self.TH,
                             lists_dir=self.raw_out / "group-lists")
        self.assertEqual(result["rows"], [])
        excluded = result["summary"]["protected_excluded"]
        self.assertEqual((excluded["groups"], excluded["files"], excluded["dropped_rows"]), (1, 1, 1))
        self.assertTrue(excluded["items"][0]["row_dropped"])

    def test_a_list_without_protected_members_is_used_as_it_is(self):
        self.build()
        self.scan_and_hash()
        result = A.move_list(self.cands, self.hashes, A.alias_map([self.root]), self.db, self.TH)
        row = result["rows"][0]
        self.assertNotIn("protected_excluded", row)
        self.assertEqual(row["list_file"], read_gz(self.hashes)[0]["list_file"])
        self.assertEqual(result["summary"]["protected_excluded"]["files"], 0)


class ByteReconcileTests(Fixture):
    """Scan-time candidate bytes against hash-time row bytes: the items add up to the difference."""

    TH = A.Thresholds(large_file_bytes=10 ** 6, group_files=3, group_bytes=10 ** 9)

    def test_members_overwritten_and_deleted_after_the_scan_are_itemized_per_group(self):
        root = self.zoo / "ProjA" / ".claude_reports"
        art = "campaigns/camp/cyc/artifacts"
        self.put(root, "campaigns/camp/cyc/manifest.json", b"{}")
        self.put(root, f"{art}/report.md", b"see a.wav\n")
        self.put(root, f"{art}/g1/examples/a.wav", wav_bytes(frames=300))        # protected example inside g1
        for i in range(4):
            self.put(root, f"{art}/g1/x{i}.wav", wav_bytes(frames=50 + i))
            self.put(root, f"{art}/g2/y{i}.wav", wav_bytes(frames=60 + i))
        cands, hashes = self.raw_out / "candidates.jsonl.gz", self.raw_out / "hashes.jsonl.gz"
        A.scan([root], self.raw_out, self.report_out, self.TH, now=FAR_FUTURE)
        scanned = {c["rel"]: c for c in read_gz(cands)}
        self.assertEqual(sorted(scanned), [f"{art}/g1", f"{art}/g2"])
        # after the scan: g1 loses x2 and gets x1 overwritten (members removed), g2 gets y1 overwritten (sizes)
        removed = (root / art / "g1" / "x2.wav").stat().st_size
        (root / art / "g1" / "x2.wav").unlink()
        (root / art / "g1" / "x1.wav").write_bytes(wav_bytes(frames=500))
        (root / art / "g2" / "y1.wav").write_bytes(wav_bytes(frames=900))
        A.hash_candidates(cands, hashes, thresholds=self.TH)
        moved = A.move_list(cands, hashes, A.alias_map([root]), self.db, self.TH)
        rec = A._byte_reconcile(cands, moved)
        want_g1 = (len(wav_bytes(frames=500)) - len(wav_bytes(frames=51))) - removed
        want_g2 = len(wav_bytes(frames=900)) - len(wav_bytes(frames=61))
        self.assertEqual(rec["candidate_bytes"], sum(c["bytes"] for c in scanned.values()))
        self.assertEqual(rec["row_bytes"], sum(r["bytes"] for r in moved["rows"]))
        self.assertEqual(rec["difference_bytes"], want_g1 + want_g2)
        self.assertEqual(rec["by_change"]["members-removed"]["bytes"], want_g1)
        self.assertEqual(rec["by_change"]["members-removed"]["items"], 1)
        self.assertEqual(rec["by_change"]["member-sizes-changed"]["bytes"], want_g2)
        self.assertEqual(rec["explained_bytes"], rec["difference_bytes"])
        self.assertEqual(rec["unexplained_bytes"], 0)
        self.assertTrue(rec["all_explained"])
        changed = {i["source"]: i for i in rec["changed"]}
        g1 = changed[str(root / art / "g1")]
        self.assertEqual((g1["candidate_files"], g1["row_files"], g1["files_delta"]), (4, 3, -1))
        # the protected example never entered a row: it is a note, not an item of the difference
        self.assertEqual(rec["protected_members_left_out"]["files"], 0)
        # the report text and the summary carry the section
        summary = {"byte_reconcile": rec}
        text = "\n".join(A._render_byte_reconcile(rec))
        self.assertIn("모두 설명됨", text)
        self.assertEqual(json.loads(json.dumps(summary))["byte_reconcile"]["difference_bytes"], want_g1 + want_g2)

    def test_a_pair_the_items_do_not_cover_is_reported_unexplained_not_filled_in(self):
        root = self.zoo / "ProjA" / ".claude_reports"
        for i in range(4):
            self.put(root, f"campaigns/camp/cyc/artifacts/g/x{i}.wav", wav_bytes(frames=40 + i))
        self.put(root, "campaigns/camp/cyc/manifest.json", b"{}")
        cands, hashes = self.raw_out / "candidates.jsonl.gz", self.raw_out / "hashes.jsonl.gz"
        A.scan([root], self.raw_out, self.report_out, self.TH, now=FAR_FUTURE)
        A.hash_candidates(cands, hashes, thresholds=self.TH)
        moved = A.move_list(cands, hashes, A.alias_map([root]), self.db, self.TH)
        moved["rows"].append({**moved["rows"][0], "source": "/nowhere/else", "bytes": 7})     # a row twice under one key
        moved["rows"].append({**moved["rows"][0], "source": "/nowhere/else", "bytes": 5})
        rec = A._byte_reconcile(cands, moved)
        self.assertFalse(rec["all_explained"])
        self.assertNotEqual(rec["unexplained_bytes"], 0)
        self.assertIn("설명되지 않음", "\n".join(A._render_byte_reconcile(rec)))


class RemoteFixture(Fixture):
    FAKE_SSH = r"""#!/bin/sh
printf '%s\n' "$@" > "$FAKE_DIR/ssh-args"
while [ "$#" -gt 0 ]; do
  case "$1" in -o|-p|-F) shift 2 ;; -*) shift ;; *) shift; break ;; esac
done
case "$FAKE_SSH_MODE" in
  unreachable) echo "ssh: connect to host gpu-a.invalid port 1689: Connection refused" >&2; exit 255 ;;
  hang) exec sleep 30 ;;
esac
exec bash -c "$*"
"""
    FAKE_RCLONE = r"""#!/bin/sh
verb=$1
printf '%s\0' "$@" >> "$FAKE_DIR/rclone-args"
printf '\n' >> "$FAKE_DIR/rclone-args"
echo "$verb" >> "$FAKE_DIR/verbs"
case "$verb" in
  version) echo "rclone v1.99" ;;
  about)
    if [ "$FAKE_RCLONE_MODE" = "auth" ]; then echo "401 Unauthorized: token expired" >&2; exit 1; fi
    echo '{"total":1000,"used":600,"free":400}' ;;
  size) echo '{"count":3,"bytes":42}' ;;
  lsf)
    for last; do :; done
    case "$*" in
      *--dirs-only*) cat "$FAKE_DIR/dirs" ;;
      *) key=$(printf '%s' "$last" | tr '/: ' '___')
         [ "$FAKE_RCLONE_MODE" = "lsf-fail" ] && { echo "boom" >&2; exit 4; }
         [ -f "$FAKE_DIR/hang-$key" ] && { cat "$FAKE_DIR/lsf-$key"; exec sleep 30; }
         cat "$FAKE_DIR/lsf-$key" ;;
    esac ;;
  *) echo "unexpected verb $verb" >&2; exit 9 ;;
esac
"""

    def setUp(self):
        super().setUp()
        self.fake = self.tmp / "fake"
        (self.fake / "bin").mkdir(parents=True)
        (self.fake / "home").mkdir()
        for name, text in (("ssh", self.FAKE_SSH), ("rclone", self.FAKE_RCLONE)):
            path = self.fake / "bin" / name
            path.write_text(text)
            path.chmod(0o755)
        # PATH is only added by the login shell, like the real ~/.local/bin/rclone.
        (self.fake / "home" / ".bash_profile").write_text(f'export PATH="{self.fake}/bin:$PATH"\n')
        config = self.tmp / "hosts.yaml"
        config.write_text("schema_version: 1\nrun_root: /tmp/run-root\nhosts:\n  gpu-a:\n"
                          "    ssh_host: gpu-a.invalid\n    ssh_user: tester\n    ssh_port: 1689\n", encoding="utf-8")
        env = {"COMPUTE_HOSTS_CONFIG": str(config), "HOME": str(self.fake / "home"), "FAKE_DIR": str(self.fake),
               "PATH": f"{self.fake}/bin:{os.environ['PATH']}", "FAKE_SSH_MODE": "", "FAKE_RCLONE_MODE": ""}
        patcher = mock.patch.dict(os.environ, env)
        patcher.start()
        self.addCleanup(patcher.stop)
        (self.fake / "dirs").write_text("NN_Archive/\nNN_Archive/ProjA/\nNN_Archive/ProjB/\nOnlyRemote/\n")
        self.listing("onedrive:artifact_backup/NN_Archive/ProjA", "a/x.txt\t5\nb c/y\tz.wav\t7\n")
        self.listing("onedrive:artifact_backup/NN_Archive/ProjB", "q.md\t9\n")
        self.listing("onedrive:artifact_backup/OnlyRemote", "r.bin\t3\n")

    def listing(self, remote_path, text):
        key = remote_path.replace("/", "_").replace(":", "_").replace(" ", "_")
        (self.fake / f"lsf-{key}").write_text(text)

    def verbs(self):
        path = self.fake / "verbs"
        return path.read_text().split() if path.exists() else []


class RemoteTests(RemoteFixture):
    def test_only_allowed_verbs_build_a_script(self):
        for action in ("lsf-files", "lsf-dirs", "size", "about", "version"):
            self.assertTrue(A.build_remote_script(action, "onedrive:x").startswith("rclone "))
        for forbidden in ("sync", "delete", "purge", "copy", "move", "mkdir", "lsf-files; rm -rf /", "cleanup"):
            with self.assertRaises(A.AuditError):
                A.build_remote_script(forbidden, "onedrive:x")
        self.assertFalse(A.remote_verb_allowed("sync"))
        self.assertTrue(A.remote_verb_allowed("lsf"))

    def test_ssh_argv_comes_from_ssh_prefix_with_user_port_and_one_quoted_word(self):
        A.remote_json("gpu-a", "size", "onedrive:artifact_backup_trash")
        args = (self.fake / "ssh-args").read_text().splitlines()
        self.assertIn("BatchMode=yes", args)
        self.assertEqual(args[args.index("-p") + 1], "1689")
        self.assertIn("tester@gpu-a.invalid", args)
        self.assertTrue(args[-1].startswith("bash -lc "))
        self.assertEqual(sum(1 for word in args if word.startswith("bash -lc")), 1)

    def test_listing_carries_real_tabs_and_awkward_remote_paths_survive_the_second_shell(self):
        awkward = "onedrive:artifact_backup/NN_Archive/we ird\tname's \"x\""
        self.listing(awkward, "f g\t11\n")
        row = A.remote_list("gpu-a", awkward, self.tmp / "out" / "awkward.lsf.gz", timeout=60)
        args = (self.fake / "rclone-args").read_text().split("\0")
        self.assertIn(awkward, args)           # one intact argument
        self.assertIn("\t", args)              # --separator arrived as a real tab
        self.assertIn("lsf", args)
        self.assertEqual((row["status"], row["files"], row["bytes"]), ("measured", 1, 11))

    def test_probe_reasons(self):
        self.assertTrue(A.remote_probe("gpu-a")["ok"])
        with mock.patch.dict(os.environ, {"FAKE_SSH_MODE": "unreachable"}):
            self.assertEqual(A.remote_probe("gpu-a"), {"ok": False, "reason": "ssh-unreachable"})
        with mock.patch.dict(os.environ, {"FAKE_RCLONE_MODE": "auth"}):
            self.assertEqual(A.remote_probe("gpu-a"), {"ok": False, "reason": "auth-failed"})
        (self.fake / "bin" / "rclone").unlink()
        self.assertEqual(A.remote_probe("gpu-a"), {"ok": False, "reason": "rclone-missing"})

    def _remote_timing_out(self, marker):
        hosts = A._compute_hosts()
        real = hosts.remote

        def remote(host, script, **kwargs):
            if marker in script:
                raise subprocess.TimeoutExpired(cmd="ssh", timeout=kwargs.get("timeout") or 1)
            return real(host, script, **kwargs)
        hosts.remote = remote
        return mock.patch.object(A, "_compute_hosts", return_value=hosts)

    def test_probe_timeout_is_unmeasured_not_a_traceback(self):
        with self._remote_timing_out("rclone version"):
            self.assertEqual(A.remote_probe("gpu-a"), {"ok": False, "reason": "timeout"})
            result = A.remote_measure("gpu-a", self.raw_out, prefixes=["NN_Archive/ProjA"])
        self.assertEqual((result["status"], result["reason"]), ("unmeasured", "timeout"))

    def test_trash_timeout_leaves_prefix_results_intact(self):
        with self._remote_timing_out("rclone size"):
            result = A.remote_measure("gpu-a", self.raw_out, prefixes=["NN_Archive/ProjA", "NN_Archive/ProjB"])
        self.assertEqual(result["trash"], {"status": "unmeasured", "reason": "timeout"})
        self.assertEqual([(p["name"], p["status"]) for p in result["prefixes"]],
                         [("NN_Archive/ProjA", "measured"), ("NN_Archive/ProjB", "measured")])
        self.assertEqual(result["totals"]["files"], 3)
        self.assertEqual(result["status"], "measured")

    def test_measure_totals_only_complete_prefixes_and_names_remote_only_prefixes(self):
        result = A.remote_measure("gpu-a", self.raw_out, prefixes=None)
        names = [row["name"] for row in result["prefixes"]]
        self.assertEqual(names, ["NN_Archive/ProjA", "NN_Archive/ProjB", "OnlyRemote"])
        self.assertEqual(result["status"], "measured")
        self.assertEqual((result["totals"]["files"], result["totals"]["bytes"]), (4, 24))
        self.assertEqual(result["trash"]["value"], {"count": 3, "bytes": 42})
        self.assertEqual(result["host"], "gpu-a")
        self.assertNotIn("1689", json.dumps(result))
        self.assertNotIn("tester", json.dumps(result))
        self.assertLessEqual(set(self.verbs()), {"version", "about", "lsf", "size"})

    def test_failed_prefix_is_unmeasured_never_zero(self):
        with mock.patch.dict(os.environ, {"FAKE_RCLONE_MODE": "lsf-fail"}):
            result = A.remote_measure("gpu-a", self.raw_out, prefixes=["NN_Archive/ProjA"])
        row = result["prefixes"][0]
        self.assertEqual(row["status"], "unmeasured")
        self.assertIn("rclone-failed", row["reason"])
        self.assertNotIn("files", row)
        self.assertEqual(result["totals"]["files"], 0)
        self.assertEqual(result["status"], "partial")

    def test_prefix_timeout_is_partial_and_not_in_totals(self):
        with mock.patch.dict(os.environ, {"FAKE_SSH_MODE": "hang"}):
            row = A.remote_list("gpu-a", "onedrive:artifact_backup/NN_Archive/ProjA", self.tmp / "t.lsf.gz", timeout=1)
        self.assertEqual((row["status"], row["reason"]), ("partial", "timeout"))

    def test_probe_failure_leaves_the_whole_remote_stage_unmeasured(self):
        with mock.patch.dict(os.environ, {"FAKE_SSH_MODE": "unreachable"}):
            result = A.remote_measure("gpu-a", self.raw_out)
        self.assertEqual((result["status"], result["reason"]), ("unmeasured", "ssh-unreachable"))
        self.assertEqual(result["prefixes"], [])

    def test_unknown_host_is_refused(self):
        with self.assertRaises(A.AuditError):
            A.remote_probe("nope")


class CompareTests(Fixture):
    def gz(self, name, text):
        path = self.tmp / name
        with gzip.open(path, "wt", encoding="utf-8") as stream:
            stream.write(text)
        return path

    def test_missing_extra_and_size_difference_are_counted(self):
        nas = self.gz("nas.gz", "d/b\t2\nd/a\t1\nd/c\t3\nd/only-nas\t9\n")
        remote1 = self.gz("r1.gz", "d/a\t1\nd/c\t4\n")
        remote2 = self.gz("r2.gz", "d/b\t2\nd/only-remote\t5\n")
        counts = A.compare_lists(nas, [remote1, remote2], self.tmp / "work")
        self.assertEqual((counts["nas_only"], counts["remote_only"], counts["size_diff"], counts["same"]),
                         (1, 1, 1, 2))
        self.assertEqual(counts["nas_only_bytes"], 9)
        self.assertEqual(counts["samples"]["size_diff"], ["d/c"])


class InventoryTests(RemoteFixture):
    """`audit inventory`: five resumable stages and the six report files, against fake ssh/rclone."""

    TH = {"large_file_bytes": 2000, "group_files": 5, "group_bytes": 10 ** 9, "recent_seconds": -1}

    def setUp(self):
        super().setUp()
        PipelineFixture.build(self)            # ProjA/.claude_reports: cycles, ckpt, legacy, declared output
        self.put(self.zoo / "ProjB" / ".agent_reports", "experiments/s/runs/r/ckpt/m.pt", b"PK\x03\x04" + b"w" * 3000)
        (self.zoo / "ProjA" / ".agent_reports").symlink_to(".claude_reports")          # root-level alias
        (self.zoo / "ProjAlias").symlink_to("ProjA")                                    # project-level alias
        self.put(self.zoo / "ProjA_artifacts", "big/a.wav", wav_bytes(frames=3000))     # sized only
        self.put(self.zoo / "_artifact_scratch_archive", "x/b.bin", b"b" * 70)
        (self.fake / "dirs").write_text("NN_Archive/\nNN_Archive/ProjA/\nNN_Archive/ProjAlias/\nNN_Archive/ProjB/\nOnlyRemote/\n")
        self.listing("onedrive:artifact_backup/NN_Archive/ProjA",
                     ".claude_reports/campaigns/camp1/cycSealed/artifacts/report.md\t9\n.claude_reports/ghost.txt\t4\n"
                     ".agent_reports/campaigns/camp1/cycSealed/artifacts/report.md\t99\n")
        self.listing("onedrive:artifact_backup/NN_Archive/ProjAlias", ".claude_reports/ghost.txt\t4\n")
        self.spec_path = self.tmp / "spec.json"
        self.write_spec()

    def write_spec(self, **override):
        spec = {"schema": A.SPEC_SCHEMA, "nas_parent": str(self.zoo), "thresholds": self.TH,
                "root_globs": ["*/.agent_reports", "*/.claude_reports"],
                "size_only_globs": ["*_artifacts", "_artifact_scratch_archive"],
                "raw_out": str(self.raw_out), "report_out": str(self.report_out), "db_root": str(self.db),
                "remote": {"host": "gpu-a", "root": "onedrive:artifact_backup",
                           "trash_root": "onedrive:artifact_backup_trash", "prefix_timeout": 60,
                           "total_deadline": 120},
                "hash_deadline_seconds": 600}
        spec.update(override)
        self.spec_path.write_text(json.dumps(spec), encoding="utf-8")
        return spec

    def summary(self):
        return json.loads((self.report_out / "inventory-summary.json").read_text(encoding="utf-8"))

    def test_inventory_runs_end_to_end_and_changes_nothing(self):
        before = tree_state(self.zoo)
        self.assertEqual(A.main(["inventory", "--spec", str(self.spec_path)]), 0)
        self.assertEqual(tree_state(self.zoo), before)
        self.assertFalse(self.db.exists())
        for name in A.INVENTORY_FILES:
            self.assertTrue((self.report_out / name).is_file(), name)
        summary = self.summary()
        # totals equal an independent scan of the same roots
        roots = A.discover_roots(self.zoo)
        independent = A.scan(roots, self.tmp / "chk" / "raw", self.tmp / "chk" / "report",
                             A.Thresholds(**self.TH), now=FAR_FUTURE)
        nas = summary["nas"]["totals"]
        self.assertEqual((nas["files"], nas["bytes"]), (independent["totals"]["files"], independent["totals"]["bytes"]))
        self.assertEqual(len(summary["nas"]["physical_roots"]), 2)       # ProjA (one scan for 4 names) + ProjB
        self.assertEqual(len(summary["aliases"]), 1)
        self.assertEqual(len(summary["aliases"][0]["names"]), 4)
        archives = A.scan([str(self.zoo / "ProjA_artifacts"), str(self.zoo / "_artifact_scratch_archive")],
                          self.tmp / "chk2" / "raw", self.tmp / "chk2" / "report", A.Thresholds(**self.TH), now=FAR_FUTURE)
        self.assertEqual(summary["size_only"]["totals"]["bytes"], archives["totals"]["bytes"])
        self.assertEqual(summary["size_only"]["totals"]["files"], 2)
        # the size-only folders are not in the move list
        moves = [json.loads(line) for name in ("move-list.jsonl", "holds.jsonl")
                 for line in (self.report_out / name).read_text(encoding="utf-8").splitlines()]
        self.assertTrue(moves)
        self.assertFalse([m for m in moves if "_artifacts" in m["source"] or "_artifact_scratch" in m["source"]])
        self.assertEqual(summary["move_list"]["rows"], len(moves))
        for row in moves:
            self.assertTrue(row["sha256"])
            self.assertEqual(row["sha256"] if row["type"] == "file" else None,
                             hashlib.sha256(Path(row["source"]).read_bytes()).hexdigest() if row["type"] == "file" else None)
        # remote: every alias copy is counted separately, remote-only prefix named, trash and account apart
        remote = summary["remote"]
        kinds = {p["prefix"]: p["kind"] for p in remote["prefixes"]}
        self.assertEqual(kinds, {"NN_Archive/ProjA": "nas-physical", "NN_Archive/ProjAlias": "alias-copy",
                                 "NN_Archive/ProjB": "nas-physical", "OnlyRemote": "remote-only"})
        self.assertEqual(remote["status"], "measured")
        self.assertEqual(remote["trash"]["bytes"], 42)
        self.assertEqual(remote["account_usage"]["used"], 600)
        compare = summary["compare"]
        self.assertEqual(compare["status"], "measured")
        self.assertEqual(compare["size_diff"], 1)          # .agent_reports copy of report.md differs (99 vs 9)
        self.assertGreaterEqual(compare["remote_only"], 2)  # ghost.txt twice
        self.assertGreater(compare["nas_only"], 0)
        # reports: host name only, 11-month figures as baseline, header of the move list
        text = (self.report_out / "inventory-report.md").read_text(encoding="utf-8")
        self.assertIn("gpu-a", text)
        for secret in ("1689", "tester", "gpu-a.invalid"):
            self.assertNotIn(secret, text)
            self.assertNotIn(secret, json.dumps(summary))
        self.assertIn("비교 기준", text)
        self.assertIn("258.3", text)
        self.assertIn("원시 종류별(전체 원시 파일)", text)
        self.assertIn("이동 후보 집합(낱개", text)
        self.assertIn("## 측정 시각", text)
        ml = summary["move_list"]
        self.assertEqual(ml["hold_reason_total"], sum(ml["hold_reasons"].values()))
        self.assertEqual(sum(ml["held_rows_by_reason_count"].values()), ml["held_rows"])
        self.assertIn(f"보류 행 {ml['held_rows']}개, 보류 사유 합 {ml['hold_reason_total']}건", text)
        self.assertIn(f"보류 행 {ml['held_rows']}개, 보류 사유 합 {ml['hold_reason_total']}건",
                      (self.report_out / "move-list.md").read_text(encoding="utf-8"))
        md = (self.report_out / "move-list.md").read_text(encoding="utf-8")
        for needle in ("원격 보존 위험", "90일", "사용자 확인이 먼저", "이동·삭제하지 않았다", "같은 파일시스템", "SHA256"):
            self.assertIn(needle, md)
        # every held row says what lets it go, in the rows, in the counts and in the text
        held = [m for m in moves if m["hold"]]
        self.assertTrue(held and all(m["release"] and m["release_kind"] for m in held))
        self.assertEqual(sum(slot["rows"] for slot in ml["held_by_release"].values()), ml["held_rows"])
        self.assertEqual(sum(slot["bytes"] for slot in ml["held_by_release"].values()), ml["held_bytes"])
        self.assertIsNone(summary["readers_read"]["problem"])
        self.assertTrue(summary["bundles"])
        self.assertIn("## 묶음마다 누가 읽고 무엇이 되면 풀리나", md)
        self.assertEqual(md.count("- 풀리는 조건: "), len(held))
        self.assertIn("보류가 풀리는 조건별: ", text)
        # raw index lists every raw file with a matching SHA256
        index = json.loads((self.report_out / "raw-index.json").read_text(encoding="utf-8"))
        listed = {f["path"]: f for f in index["files"]}
        hashes = str(self.raw_out / "targets" / "hashes.jsonl.gz")
        self.assertIn(hashes, listed)
        self.assertEqual(listed[hashes]["sha256"], hashlib.sha256(Path(hashes).read_bytes()).hexdigest())
        on_disk = {str(p) for p in self.raw_out.rglob("*") if p.is_file()}
        self.assertEqual(set(listed), on_disk)

    def test_second_run_skips_finished_stages(self):
        first = A.inventory(A.load_spec(self.spec_path), now=FAR_FUTURE)
        self.assertEqual(first["skipped_stages"], [])
        verbs_before = len(self.verbs())
        second = A.inventory(A.load_spec(self.spec_path), now=FAR_FUTURE)
        self.assertEqual(set(second["skipped_stages"]),
                         {"scan-targets", "scan-archives", "hash", "move-list", "remote", "compare"})
        self.assertEqual(len(self.verbs()), verbs_before)          # no second remote call
        self.assertEqual(second["status"], "complete")

    def test_remote_failure_reads_as_incomplete_and_rerun_retries_only_the_remote(self):
        with mock.patch.dict(os.environ, {"FAKE_SSH_MODE": "unreachable"}):
            first = A.inventory(A.load_spec(self.spec_path), now=FAR_FUTURE)
        self.assertEqual(first["status"], "incomplete")
        self.assertTrue(first["nas_complete"])
        summary = self.summary()
        self.assertEqual(summary["remote"]["status"], "unmeasured")
        self.assertEqual(summary["remote"]["reason"], "ssh-unreachable")
        self.assertEqual(summary["compare"]["status"], "incomplete")
        text = (self.report_out / "inventory-report.md").read_text(encoding="utf-8")
        self.assertIn("미완료", text)
        self.assertIn("ssh-unreachable", text)
        self.assertNotIn("measured", summary["remote"]["prefixes"])
        second = A.inventory(A.load_spec(self.spec_path), now=FAR_FUTURE)
        self.assertEqual(second["status"], "complete")
        self.assertNotIn("remote", second["skipped_stages"])
        self.assertIn("hash", second["skipped_stages"])
        self.assertEqual(self.summary()["remote"]["status"], "measured")

    def test_hash_deadline_leaves_not_hashed_and_a_rerun_finishes_it(self):
        self.write_spec(remote=None)
        self.assertEqual(A.main(["inventory", "--spec", str(self.spec_path), "--deadline-seconds", "1e-9"]), 3)
        self.assertIn("not-hashed", (self.report_out / "move-list.md").read_text(encoding="utf-8"))
        held = [json.loads(line) for line in (self.report_out / "holds.jsonl").read_text(encoding="utf-8").splitlines()]
        self.assertTrue(held and all("not-hashed" in row["hold"] for row in held))
        self.assertEqual(A.main(["inventory", "--spec", str(self.spec_path)]), 0)
        rows = [json.loads(line) for name in ("move-list.jsonl", "holds.jsonl")
                for line in (self.report_out / name).read_text(encoding="utf-8").splitlines()]
        self.assertTrue(all(r["sha256"] for r in rows))
        self.assertFalse([r for r in rows if "not-hashed" in r["hold"]])

    def stage_row(self, summary, name):
        return next(r for r in summary["measurement"]["stages"] if r["stage"] == name)

    def test_report_names_each_stage_time_and_both_runs_after_a_deadline_then_a_resume(self):
        self.assertEqual(A.main(["inventory", "--spec", str(self.spec_path), "--deadline-seconds", "1e-9"]), 3)
        first = self.summary()
        self.assertTrue(self.stage_row(first, "hash")["this_call"])
        self.assertEqual(self.stage_row(first, "hash")["status"], "incomplete")
        self.assertEqual(A.main(["inventory", "--spec", str(self.spec_path)]), 0)
        summary = self.summary()
        scan, hash_row, remote = (self.stage_row(summary, n) for n in ("scan-targets", "hash", "remote"))
        self.assertTrue(scan["reused"] and not scan["this_call"])            # first call's scan
        self.assertTrue(scan["started_at"] and scan["finished_at"])
        self.assertTrue(hash_row["this_call"] and hash_row["finished_at"] and hash_row["started_at"])
        self.assertTrue(remote["reused"] and remote["finished_at"], remote)   # measured in the first call
        self.assertNotEqual(summary["measurement"]["this_call"]["run_id"], first["measurement"]["this_call"]["run_id"])
        runs = summary["measurement"]["runs"]
        self.assertEqual(len(runs), 2)
        self.assertEqual([r["status"] for r in runs], ["incomplete", "complete"])
        self.assertIn("scan-targets", runs[1]["skipped_stages"])
        lines = (self.raw_out / "stages" / "runs.jsonl").read_text(encoding="utf-8").splitlines()
        self.assertEqual([json.loads(line)["status"] for line in lines], ["running", "incomplete", "running", "complete"])
        text = (self.report_out / "inventory-report.md").read_text(encoding="utf-8")
        self.assertIn("## 측정 시각", text)
        self.assertIn("예(이전 호출)", text)
        self.assertIn(runs[0]["run_id"], text)
        self.assertIn(runs[1]["run_id"], text)
        self.assertIn("이번 호출", text)
        self.assertIn(f"NAS 목록 시각(scan-targets): {scan['started_at']} ~ {scan['finished_at']}", text)
        self.assertIn(f"해시 종료 시각: {hash_row['finished_at']}", text)

    def test_a_killed_call_leaves_a_running_row_and_a_failed_one_is_recorded(self):
        with mock.patch.object(A, "hash_candidates", side_effect=RuntimeError("boom")):
            with self.assertRaises(RuntimeError):
                A.inventory(A.load_spec(self.spec_path), now=FAR_FUTURE)
        rows = [json.loads(line) for line in (self.raw_out / "stages" / "runs.jsonl").read_text(encoding="utf-8").splitlines()]
        self.assertEqual([r["status"] for r in rows], ["running", "failed"])
        self.assertIn("boom", rows[1]["error"])
        self.assertEqual(rows[0]["run_id"], rows[1]["run_id"])

    def partial_remote(self):
        (self.fake / "hang-onedrive_artifact_backup_NN_Archive_ProjB").write_text("")
        spec = self.write_spec()
        spec["remote"]["prefix_timeout"] = 2
        self.spec_path.write_text(json.dumps(spec), encoding="utf-8")

    def test_partial_remote_compares_only_the_measured_prefixes_and_names_the_rest(self):
        full_raw, full_report = self.tmp / "full" / "raw", self.tmp / "full" / "report"
        self.write_spec(raw_out=str(full_raw), report_out=str(full_report))
        A.inventory(A.load_spec(self.spec_path), now=FAR_FUTURE)
        full = json.loads((full_report / "inventory-summary.json").read_text(encoding="utf-8"))["compare"]
        self.assertEqual(full["status"], "measured")
        self.write_spec()
        self.partial_remote()
        result = A.inventory(A.load_spec(self.spec_path), now=FAR_FUTURE)
        self.assertEqual(result["status"], "incomplete")
        self.assertTrue(result["nas_complete"])
        summary = self.summary()
        remote, compare = summary["remote"], summary["compare"]
        self.assertEqual(remote["status"], "partial")
        self.assertEqual((remote["measured_prefixes"], remote["total_prefixes"]), (3, 4))
        self.assertEqual([p["prefix"] for p in remote["unfinished_prefixes"]], ["NN_Archive/ProjB"])
        self.assertEqual(compare["status"], "partial")
        self.assertEqual(sorted(compare["compared_prefixes"]), ["NN_Archive/ProjA", "NN_Archive/ProjAlias", "OnlyRemote"])
        self.assertEqual([(e["prefix"], e["status"]) for e in compare["excluded_prefixes"]], [("NN_Archive/ProjB", "partial")])
        # ProjB's NAS-only file and its remote-only q.md are out of the counts, nothing was filled in
        self.assertEqual(compare["remote_only"], full["remote_only"] - 1)
        self.assertLess(compare["nas_only"], full["nas_only"])
        self.assertEqual((compare["size_diff"], compare["same"]), (full["size_diff"], full["same"]))
        text = (self.report_out / "inventory-report.md").read_text(encoding="utf-8")
        self.assertIn("일부 접두(3/4) 측정, 미완료 접두: NN_Archive/ProjB(partial: timeout)", text)
        self.assertIn("측정된 접두 3개만 비교, 미완료 접두 1개 제외", text)
        self.assertNotIn("미완료: unmeasured", text)
        self.assertIn("일부 접두(3/4) 측정", " ".join(summary["incomplete"]))
        self.assertEqual(sum(1 for item in summary["incomplete"] if item.startswith("원격")), 1)
        # a partial comparison is never marked, so it cannot be reused for a later full measure
        self.assertIsNone(A._Stages(self.raw_out).get("compare"))

    def raw_state(self):
        return {str(p): hashlib.sha256(p.read_bytes()).hexdigest() for p in self.raw_out.rglob("*")
                if p.is_file() and p.parent.name != "compare" and p.name != "runs.jsonl" and "work" not in p.parts}

    def test_render_only_rewrites_the_reports_without_walking_hashing_or_calling_the_remote(self):
        self.partial_remote()
        A.inventory(A.load_spec(self.spec_path), now=FAR_FUTURE)
        before_raw, before_zoo, verbs = self.raw_state(), tree_state(self.zoo), self.verbs()
        for name in A.INVENTORY_FILES:
            (self.report_out / name).unlink()
        guards = [mock.patch.object(A, name, side_effect=AssertionError(name))
                  for name in ("walk", "scan", "hash_candidates", "move_list", "remote_measure", "_start_remote", "_finish_remote")]
        for guard in guards:
            guard.start()
            self.addCleanup(guard.stop)
        with mock.patch.dict(os.environ, {"FAKE_SSH_MODE": "unreachable"}):
            self.assertEqual(A.main(["inventory", "--spec", str(self.spec_path), "--render-only"]), 0)
        self.assertEqual(self.verbs(), verbs)                      # no second rclone call, no ssh
        self.assertEqual(self.raw_state(), before_raw)             # hashes, lists, move-list rows untouched
        self.assertEqual(tree_state(self.zoo), before_zoo)
        for name in A.INVENTORY_FILES:
            self.assertTrue((self.report_out / name).is_file(), name)
        summary = self.summary()
        self.assertEqual(summary["remote"]["status"], "partial")
        self.assertEqual(summary["compare"]["status"], "partial")
        self.assertTrue(summary["measured"]["render_only"])
        runs = summary["measurement"]["runs"]
        self.assertEqual([bool(r["render_only"]) for r in runs], [False, True])
        for name in ("scan-targets", "hash", "move-list", "remote"):
            row = self.stage_row(summary, name)
            self.assertTrue(row["reused"] and not row["this_call"], name)
        self.assertTrue(self.stage_row(summary, "remote")["started_at"])
        text = (self.report_out / "inventory-report.md").read_text(encoding="utf-8")
        self.assertIn("--render-only", text)
        self.assertIn("일부 접두(3/4) 측정", text)

    def test_render_only_recomputes_a_move_list_of_an_older_rule_version_from_local_results_only(self):
        A.inventory(A.load_spec(self.spec_path), now=FAR_FUTURE)
        fresh = json.loads((self.raw_out / "targets" / "move-list-rows.json").read_text(encoding="utf-8"))
        marker = A._Stages(self.raw_out).get("move-list")
        self.assertEqual(marker["rules"], A.MOVE_LIST_RULES)
        # an older run: no version in the mark, stale rows on disk
        stale = {**fresh, "rows": fresh["rows"][:1]}
        (self.raw_out / "targets" / "move-list-rows.json").write_text(json.dumps(stale), encoding="utf-8")
        A._Stages(self.raw_out).mark("move-list", {"rows": 1, "finished_at": marker["finished_at"]})
        hashes_before = (self.raw_out / "targets" / "hashes.jsonl.gz").read_bytes()
        before_zoo, verbs = tree_state(self.zoo), self.verbs()
        guards = [mock.patch.object(A, name, side_effect=AssertionError(name))
                  for name in ("walk", "scan", "hash_candidates", "hash_file", "remote_measure", "_start_remote", "_finish_remote")]
        for guard in guards:
            guard.start()
            self.addCleanup(guard.stop)
        with mock.patch.object(A, "move_list", wraps=A.move_list) as spy, \
                mock.patch.dict(os.environ, {"FAKE_SSH_MODE": "unreachable"}):
            self.assertEqual(A.main(["inventory", "--spec", str(self.spec_path), "--render-only"]), 0)
        self.assertEqual(spy.call_count, 1)
        self.assertEqual(self.verbs(), verbs)
        self.assertEqual(tree_state(self.zoo), before_zoo)
        self.assertEqual((self.raw_out / "targets" / "hashes.jsonl.gz").read_bytes(), hashes_before)
        again = json.loads((self.raw_out / "targets" / "move-list-rows.json").read_text(encoding="utf-8"))
        self.assertEqual(len(again["rows"]), len(fresh["rows"]))
        self.assertEqual(A._Stages(self.raw_out).get("move-list")["rules"], A.MOVE_LIST_RULES)
        summary = self.summary()
        self.assertEqual(summary["move_list"]["rows"], len(fresh["rows"]))
        row = self.stage_row(summary, "move-list")
        self.assertTrue(row["this_call"] and not row["reused"])
        self.assertTrue(self.stage_row(summary, "hash")["reused"])
        self.assertTrue(summary["byte_reconcile"]["all_explained"])
        text = (self.report_out / "inventory-report.md").read_text(encoding="utf-8")
        self.assertIn("## 8. 바이트 대조", text)
        self.assertIn("모두 설명됨", text)
        # a current mark is reused: the next render-only does not compute it again
        with mock.patch.object(A, "move_list", side_effect=AssertionError("move_list")):
            self.assertEqual(A.main(["inventory", "--spec", str(self.spec_path), "--render-only"]), 0)

    def test_render_only_without_finished_stages_writes_nothing_and_exits_2(self):
        self.assertEqual(A.main(["inventory", "--spec", str(self.spec_path), "--render-only"]), 2)
        self.assertFalse(self.raw_out.exists())
        self.assertFalse(self.report_out.exists())
        # scan done but hash not finished: still refused, reports not written
        self.assertEqual(A.main(["inventory", "--spec", str(self.spec_path), "--deadline-seconds", "1e-9"]), 3)
        (self.report_out / "inventory-report.md").unlink()
        self.assertEqual(A.main(["inventory", "--spec", str(self.spec_path), "--render-only"]), 2)
        self.assertFalse((self.report_out / "inventory-report.md").exists())

    def test_write_root_inside_an_audited_root_is_refused_before_anything_is_written(self):
        self.write_spec(raw_out=str(self.zoo / "ProjB" / ".agent_reports" / "inv"))
        self.assertEqual(A.main(["inventory", "--spec", str(self.spec_path)]), 2)
        self.assertFalse((self.zoo / "ProjB" / ".agent_reports" / "inv").exists())
        self.assertFalse(self.report_out.exists())

    def test_spec_without_required_keys_is_refused(self):
        self.spec_path.write_text(json.dumps({"nas_parent": str(self.zoo)}), encoding="utf-8")
        self.assertEqual(A.main(["inventory", "--spec", str(self.spec_path)]), 2)


class CliTests(Fixture):
    def test_scan_and_move_list_commands_write_only_the_two_roots(self):
        root = self.zoo / "ProjA" / ".claude_reports"
        self.put(root, "experiments/s/runs/r/data/m.npz", b"w" * 50)
        common = ["--root", str(root), "--raw-out", str(self.raw_out), "--report-out", str(self.report_out),
                  "--db-root", str(self.db), "--large-file-bytes", "10", "--recent-seconds", "0"]
        self.assertEqual(A.main(["scan", *common]), 0)
        self.assertEqual(A.main(["hash", "--raw-out", str(self.raw_out), "--report-out", str(self.report_out),
                                 "--large-file-bytes", "10"]), 0)
        self.assertEqual(A.main(["move-list", *common]), 0)
        result = json.loads((self.report_out / "move-list.json").read_text())
        self.assertEqual(result["summary"]["movable"], 1)
        self.assertFalse(self.db.exists())

    def test_move_list_without_db_root_names_the_place_each_project_uses(self):
        flat, nested = self.zoo / "ProjA/.claude_reports", self.tmp / "Speech/code/repo-a/.agent_reports"
        (self.tmp / "Speech/assets").mkdir(parents=True)
        inner = "experiments/s/runs/r/ckpt/m.npz"
        for root in (flat, nested):
            self.put(root, inner, b"w" * 50)
        hosts = self.put(self.tmp, "hosts.yaml", f"raw_data_root: {self.db}\n".encode())
        roots = ["--root", str(flat), "--root", str(nested)]
        outs = ["--raw-out", str(self.raw_out), "--report-out", str(self.report_out), "--large-file-bytes", "10"]
        with mock.patch.dict(os.environ, {"COMPUTE_HOSTS_CONFIG": str(hosts)}):
            self.assertEqual(A.main(["scan", *roots, *outs, "--recent-seconds", "0"]), 0)
            self.assertEqual(A.main(["hash", *outs]), 0)
            for given, there in (([], self.tmp / "Speech/assets/raw/repo-a"), (["--db-root", str(self.db)], self.db / "repo-a")):
                self.assertEqual(A.main(["move-list", *roots, *outs, "--recent-seconds", "0", *given]), 0)
                rows = json.loads((self.report_out / "move-list.json").read_text())["rows"]
                self.assertEqual({row["destination"] for row in rows}, {str(self.db / "ProjA" / inner), str(there / inner)})
            inside = self.tmp / "Speech/assets/raw/repo-a/out"
            self.assertEqual(A.main(["move-list", *roots, "--raw-out", str(inside), "--report-out", str(inside)]), 2)

    def test_remote_compare_prefix_makes_a_listing_comparable_and_a_wrong_count_is_refused(self):
        def gz(name, text):
            path = self.tmp / name
            with gzip.open(path, "wt", encoding="utf-8") as stream:
                stream.write(text)
            return str(path)
        nas = gz("nas.gz", "NN_Archive/ProjA/a\t1\nNN_Archive/ProjA/b\t2\n")
        remote = gz("remote.gz", "a\t1\nb\t2\n")             # as `rclone lsf` prints it: relative to the prefix
        base = ["remote-compare", "--raw-out", str(self.raw_out), "--report-out", str(self.report_out),
                "--nas-list", nas, "--remote-list", remote]
        self.assertEqual(A.main(base + ["--remote-prefix", "NN_Archive/ProjA"]), 0)
        counts = json.loads((self.report_out / "remote-compare.json").read_text())
        self.assertEqual((counts["nas_only"], counts["remote_only"], counts["same"]), (0, 0, 2))
        self.assertEqual(A.main(base + ["--remote-prefix", "x", "--remote-prefix", "y"]), 2)

    def test_refused_write_root_exits_with_error(self):
        root = self.zoo / "ProjA" / ".claude_reports"
        self.put(root, "a.txt")
        code = A.main(["scan", "--root", str(root), "--raw-out", str(root / "o"), "--report-out", str(self.report_out)])
        self.assertEqual(code, 2)


if __name__ == "__main__":
    unittest.main()
