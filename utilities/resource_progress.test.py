#!/usr/bin/env python3
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
import copy
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

import resource_progress as progress
import resource_metric_sources as metric_sources
from split_module_fixture import patch_split


def _cairn_problems(record_path):
    """Python port of the Cairn run-discovery constraints (read-only reference:
    cairn/lib/experiments/run-discovery.ts, file size :76/:275, schema_version :566,
    output_dir :571-573, metrics :354-413, epoch-json-files folders :385-397)."""
    import re
    problems = []
    raw = Path(record_path).read_bytes()
    if len(raw) > 16 * 1024:
        problems.append(f"size {len(raw)} > 16384")
    try:
        record = json.loads(raw.decode("utf-8"))
    except ValueError:
        return problems + ["not-json"]
    if record.get("schema_version") not in (None, 1):
        problems.append("schema_version")
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", str(record.get("run_id"))):
        problems.append("run_id")
    output_dir = record.get("output_dir")
    if not (isinstance(output_dir, str) and os.path.isabs(output_dir) and os.path.isdir(output_dir)):
        problems.append("output_dir")
    metrics = record.get("metrics")
    if not isinstance(metrics, list) or len(metrics) > 128:
        return problems + ["metrics"]
    merged, normalized = set(), 0
    for item in metrics:
        if item.get("format") not in {"epochs-jsonl", "epoch-json-files", "tfevents"}:
            problems.append("format")
        for key in item.get("keys") or []:
            if not isinstance(key, str) or not 1 <= len(key) <= 128:
                problems.append("key")
        path = item.get("path")
        if isinstance(path, list):
            if len(path) > 1024:
                problems.append("path-array")
            merged.add((item.get("format"), output_dir))
            continue
        normalized += 1
        if not isinstance(path, str) or not os.path.exists(path):
            problems.append("path-missing:" + str(path))
        elif item["format"] == "epoch-json-files":
            if not os.path.isdir(path) or not any(
                    re.fullmatch(r"(train|valid)-epoch-\d+\.json", name) for name in os.listdir(path)):
                problems.append("epoch-folder:" + str(path))
        elif item["format"] == "epochs-jsonl" and not os.path.isfile(path):
            problems.append("jsonl-not-file")
    if normalized + len(merged) > 16:
        problems.append("normalized>16")
    return problems


def _legacy_epoch_run(base, name_pad=100):
    """A run folder with 170 epoch files and a tensorboard folder."""
    run = Path(base) / ("run-" + "x" * name_pad)
    (run / "tensorboard").mkdir(parents=True)
    for epoch in range(1, 171):
        for split in ("train", "valid"):
            (run / f"{split}-epoch-{epoch:04d}.json").write_text(json.dumps(
                {"epoch": epoch, "losses": {"L_se": -epoch / 10, "SISNRi": epoch / 5},
                 "seconds": 3.0}))
    (run / "tensorboard" / "events.out.tfevents.1.host").write_bytes(b"x")
    return run


class ResourceProgressTest(unittest.TestCase):
    @unittest.skipUnless(hasattr(os, 'O_PATH'), 'requires directory descriptors')
    def test_passive_public_reads_reuse_safe_directory_and_close_it(self):
        import resource_run_registry as registry
        root = self.root / 'public-artifacts'
        directory = root / 'resource-runs'
        directory.mkdir(parents=True)
        path = directory / 'run-a.json'
        path.write_text(json.dumps({'run_id': 'run-a', 'value': 1}))
        cache = registry.ResourceReadCache()
        with registry.passive_read_scope(cache), \
                mock.patch.object(progress, '_json', wraps=progress._json) as parse:
            self.assertEqual(progress.read_public_run_record(root, 'run-a')['value'], 1)
            self.assertEqual(progress.read_public_run_record(root, 'run-a')['value'], 1)
            self.assertEqual(parse.call_count, 1)
            held = registry.passive_handle(('public-directory', str(root)), lambda: None)
            fd = held.fd
            replacement = directory / 'replacement.json'
            replacement.write_text(json.dumps({'run_id': 'run-a', 'value': 2}))
            os.replace(replacement, path)
            self.assertEqual(progress.read_public_run_record(root, 'run-a')['value'], 2)
            self.assertEqual(parse.call_count, 2)
            foreign = self.root / 'foreign-public'
            foreign.mkdir()
            (foreign / 'run-b.json').write_text(json.dumps({'run_id': 'run-b', 'value': 'foreign'}))
            directory.rename(root / 'old-resource-runs')
            directory.symlink_to(foreign, target_is_directory=True)
            self.assertIsNone(progress.read_public_run_record(root, 'run-b'))
        with self.assertRaises(OSError):
            os.fstat(fd)
        with registry.passive_read_scope(cache):
            self.assertIsNone(progress.read_public_run_record(root, 'run-a'))

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.repo = self.root / "repo"
        (self.repo / "configs").mkdir(parents=True)
        self.config = self.repo / "configs" / "a.json"
        self.config.write_text(json.dumps({"training": {"attempts": 400000}}))
        self.digest = hashlib.sha256(self.config.read_bytes()).hexdigest()
        self.directory = self.root / "runs" / "first"
        self.directory.mkdir(parents=True)
        self.path = self.directory / "progress.json"
        self.counter = {"attempt": 27346, "successful": 27342, "skipped": 4,
                        "last": {"attempt": 27346, "metrics": {"loss": 0.0048248}}}
        self.path.write_text(json.dumps(self.counter))
        self.now = time.time()
        os.utime(self.path, (self.now - 600, self.now - 600))
        self.wrapper = {"pid": 4, "starttime": "10", "command_hash": "a" * 64,
                        "process_group": 4, "cwd": str(self.repo), "argv": ["wrapper"]}
        self.child = {"pid": 42, "starttime": "11", "command_hash": "b" * 64,
                      "process_group": 4, "cwd": str(self.repo),
                      "argv": ["python", "run.py", "--config", str(self.config)]}
        self.run = dict(self.wrapper)
        self.arm = {"name": "first", "state": "training-updates", "directory": str(self.directory),
                    "config_sha256": self.digest, "process_identity": {
                        "pid": 42, "starttime": 11, "cmdline_sha256": "b" * 64}}
        self.metadata = {"arms": [self.arm]}
        self.write_metadata()

    def write_metadata(self):
        (self.root / "run.json").write_text(json.dumps(self.metadata))

    def reader(self, pid):
        return copy.deepcopy({4: self.wrapper, 42: self.child}.get(pid))

    def collect(self, reader=None):
        return progress.collect(self.run, self.root / "resource-runs.json", self.now,
                                process_reader=reader or self.reader)

    def set_training(self, training):
        self.config.write_text(json.dumps({"training": training}))
        self.arm["config_sha256"] = hashlib.sha256(self.config.read_bytes()).hexdigest()
        self.write_metadata()

    def test_explicit_schedule_keeps_attempt_success_skip_loss_and_json_precision(self):
        self.set_training({"attempts": 400000, "epochs": 20,
                           "blocks_per_epoch": 1000, "updates_per_block": 20})
        loss = 0.00711713331369082
        self.counter = {"attempt": 59415, "successful": 59397, "skipped": 18,
                        "last": {"attempt": 59415, "metrics": {"loss": loss}}}
        self.path.write_text(json.dumps(self.counter))
        value = self.collect()
        self.assertEqual(value["schedule_epoch"], {
            "current": 3, "total": 20, "attempts_per_epoch": 20000,
            "completed": 2, "attempt_in_epoch": 19415, "state": "partial"})
        self.assertEqual((value["attempt"], value["successful"], value["skipped"]),
                         (59415, 59397, 18))
        self.assertEqual(json.loads(json.dumps(value))["loss"], loss)
        self.assertEqual(value["loss_kind"], "last-batch")
        self.assertEqual(value["config_sha256"], self.arm["config_sha256"])

    def test_schedule_start_partial_boundaries_and_complete(self):
        self.set_training({"attempts": 400000, "epochs": 20,
                           "blocks_per_epoch": 1000, "updates_per_block": 20})
        cases = ((0, 0, 0, 0, "start"), (1, 1, 0, 1, "partial"),
                 (19999, 1, 0, 19999, "partial"), (20000, 1, 1, 0, "boundary"),
                 (20001, 2, 1, 1, "partial"), (400000, 20, 20, 0, "complete"))
        for attempt, current, completed, position, state in cases:
            with self.subTest(attempt=attempt):
                self.counter.update(attempt=attempt, successful=attempt, skipped=0,
                                    last={"attempt": attempt, "metrics": {"loss": .001}})
                self.path.write_text(json.dumps(self.counter))
                epoch = self.collect()["schedule_epoch"]
                self.assertEqual((epoch["current"], epoch["completed"],
                                  epoch["attempt_in_epoch"], epoch["state"]),
                                 (current, completed, position, state))

    def test_missing_ambiguous_and_mismatched_cadence_keeps_step_and_loss(self):
        exact = {"attempts": 400000, "epochs": 20,
                 "blocks_per_epoch": 1000, "updates_per_block": 20}
        cases = [{key: value for key, value in exact.items() if key != missing}
                 for missing in ("epochs", "blocks_per_epoch", "updates_per_block")]
        cases += [{**exact, key: value} for key in ("epochs", "blocks_per_epoch", "updates_per_block")
                  for value in (0, -1, True, "20", 20.0, 2**63)]
        cases.append({**exact, "epochs": 21})
        for training in cases:
            with self.subTest(training=training):
                self.set_training(training)
                value = self.collect()
                self.assertIsNotNone(value)
                self.assertNotIn("schedule_epoch", value)
                self.assertEqual((value["attempt"], value["attempt_total"], value["loss"]),
                                 (27346, 400000, .0048248))

    def test_attempt_denominator_last_batch_and_stale_progress_are_independent(self):
        value = self.collect()
        self.assertEqual((value["attempt"], value["attempt_total"], value["successful"], value["skipped"]),
                         (27346, 400000, 27342, 4))
        self.assertAlmostEqual(value["percent"], 6.8365)
        self.assertEqual((value["loss"], value["loss_kind"]), (0.0048248, "last-batch"))
        self.assertAlmostEqual(value["progress_age_s"], 600, places=4)
        self.assertLess(self.now - value["metadata_updated_at"], 2)
        self.assertEqual(value["config_sha256"], self.digest)
        self.assertEqual(value["config_ref"], "config:a.json")
        self.assertNotIn("eta", value)
        self.assertNotIn("epoch", value)

    def test_next_arm_uses_its_actual_config_instead_of_registered_baseline(self):
        other = self.repo / "configs" / "next.json"
        other.write_text(json.dumps({"training": {"attempts": 90000}}))
        self.child["argv"] = ["python", "run.py", "--config=" + str(other)]
        self.arm["config_sha256"] = hashlib.sha256(other.read_bytes()).hexdigest()
        self.arm["name"] = "next"
        self.write_metadata()
        value = self.collect()
        self.assertEqual((value["arm"], value["attempt_total"], value["config_ref"]),
                         ("next", 90000, "config:next.json"))

    def test_hash_mismatch_and_unbound_config_fail_soft(self):
        self.config.write_text(json.dumps({"training": {"attempts": 800000}}))
        self.assertIsNone(self.collect())
        self.child["argv"] = ["python", "run.py"]
        self.assertIsNone(self.collect())
        self.child["argv"] = ["python", "run.py", "--config", str(self.config), "--config=a.json"]
        self.assertIsNone(self.collect())

    def test_config_outside_normal_resolver_root_is_not_read(self):
        outside = self.root / "outside.json"
        outside.write_text(json.dumps({"training": {"attempts": 123}}))
        self.child["argv"][-1] = str(outside)
        self.arm["config_sha256"] = hashlib.sha256(outside.read_bytes()).hexdigest()
        self.write_metadata()
        self.assertIsNone(self.collect())

    def test_successful_target_is_not_an_attempt_target(self):
        for training in ({"successful_updates": 400000}, {"epochs": 20, "updates_per_block": 20},
                         {"attempts": True}, {"attempts": 2}):
            with self.subTest(training=training):
                self.config.write_text(json.dumps({"training": training}))
                self.arm["config_sha256"] = hashlib.sha256(self.config.read_bytes()).hexdigest()
                self.write_metadata()
                self.assertIsNone(self.collect())

    def test_loss_from_a_different_attempt_is_omitted(self):
        self.counter["last"]["attempt"] -= 1
        self.path.write_text(json.dumps(self.counter))
        value = self.collect()
        self.assertIsNotNone(value)
        self.assertIsNone(value["loss"])
        self.assertIsNone(value["loss_kind"])

    def test_contradictory_counter_and_nonfinite_json_are_unsupported(self):
        self.counter["successful"] += 1
        self.path.write_text(json.dumps(self.counter))
        self.assertIsNone(self.collect())
        self.counter["successful"] -= 1
        self.counter["last"]["metrics"]["loss"] = float("nan")
        self.path.write_text(json.dumps(self.counter))
        self.assertIsNone(self.collect())

    def test_reused_child_changed_group_and_wrapper_change_do_not_attach(self):
        for key, value in (("starttime", "12"), ("command_hash", "c" * 64), ("process_group", 5)):
            old = self.child[key]
            self.child[key] = value
            self.assertIsNone(self.collect())
            self.child[key] = old
        calls = 0
        def raced(pid):
            nonlocal calls
            if pid == 4:
                calls += 1
                if calls > 1:
                    return {**self.wrapper, "starttime": "20"}
            return self.reader(pid)
        self.assertIsNone(self.collect(raced))

    def test_symlink_oversize_and_duplicate_metadata_do_not_attach(self):
        raw = self.path.read_bytes()
        self.path.unlink()
        other = self.root / "other.json"
        other.write_bytes(raw)
        self.path.symlink_to(other)
        self.assertIsNone(self.collect())
        self.path.unlink()
        self.path.write_bytes(b" " * (progress.MAX_BYTES + 1))
        self.assertIsNone(self.collect())
        self.path.write_bytes(raw)
        (self.root / "run.json").write_text('{"arms":[],"arms":[]}')
        self.assertIsNone(self.collect())

    def test_foreign_progress_directory_and_ambiguous_arms_fail_soft(self):
        self.arm["directory"] = str(self.repo.parent / ".." / "other")
        self.write_metadata()
        self.assertIsNone(self.collect())
        self.arm["directory"] = str(self.directory)
        self.metadata["arms"].append(copy.deepcopy(self.arm))
        self.write_metadata()
        self.assertIsNone(self.collect())


class ResourceProgressProductionTest(unittest.TestCase):
    """Bridge arms[].production: local unwrap vs remote-origin guard.

    Mirrors project-c.canonical-resource-bridge/v1 (gpu T/B arms): child
    identity/directory/config live inside arm["production"] with an explicit
    host. Remote-origin arms must never be resolved in local /proc and their
    metadata alone never proves live/done.
    """

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.repo = self.root / "repo"
        (self.repo / "configs").mkdir(parents=True)
        self.config = self.repo / "configs" / "a.json"
        self.config.write_text(json.dumps({"training": {"attempts": 400000}}))
        self.digest = hashlib.sha256(self.config.read_bytes()).hexdigest()
        self.directory = self.root / "runs" / "first"
        self.directory.mkdir(parents=True)
        self.path = self.directory / "progress.json"
        self.path.write_text(json.dumps({
            "attempt": 27346, "successful": 27342, "skipped": 4,
            "last": {"attempt": 27346, "metrics": {"loss": 0.0048248}}}))
        self.now = time.time()
        os.utime(self.path, (self.now - 600, self.now - 600))
        self.wrapper = {"pid": 4, "starttime": "10", "command_hash": "a" * 64,
                        "process_group": 4, "cwd": str(self.repo), "argv": ["wrapper"]}
        self.child = {"pid": 42, "starttime": "11", "command_hash": "b" * 64,
                      "process_group": 4, "cwd": str(self.repo),
                      "argv": ["python", "run.py", "--config", str(self.config)]}
        self.run = dict(self.wrapper)
        self.lookups = []

    def write_metadata(self, metadata):
        (self.root / "run.json").write_text(json.dumps(metadata))

    def reader(self, pid):
        self.lookups.append(pid)
        return copy.deepcopy({4: self.wrapper, 42: self.child}.get(pid))

    def collect(self, metadata):
        self.lookups = []
        self.write_metadata(metadata)
        return progress.collect(self.run, self.root / "resource-runs.json", self.now,
                                process_reader=self.reader)

    def local_nested(self):
        return {"capacity": "T", "state": "training-updates",
                "run_id": "local-20261006-t",
                "production": {
                    "schema": "project-c.gpu-production/v1",
                    "capacity": "T", "gpu_index": 0,
                    "directory": str(self.directory),
                    "config_sha256": self.digest, "state": "training-updates",
                    "run_name": "t_local",
                    "compute_run_id": "local-20261006-t",
                    "process_identity": {"pid": 42, "starttime": 11,
                                         "cmdline_sha256": "b" * 64}}}

    def remote_arm(self, pid=3945450, start=565464077, capacity="T", gpu=0,
                   run="t_baseline_20261006", receipt_host="gpu"):
        return {"capacity": capacity, "state": "training-updates",
                "run_id": "gpu-20261006-015922-tf-canonical-%s-scratch400k-a1"
                          % capacity.lower(),
                "compute_host_receipt": {
                    "host": receipt_host, "gpus": str(gpu),
                    "run_id": "gpu-20261006-015922-tf-canonical-%s-scratch400k-a1"
                              % capacity.lower()},
                "production": {
                    "schema": "project-c.gpu-production/v1", "host": "gpu",
                    "capacity": capacity, "gpu_index": gpu,
                    "directory": "/home/example/projects/Project-C_artifacts"
                                 "/gpu_canonical_20261006/recovery-a1/%s/runs/%s"
                                 % (capacity.lower(), run),
                    "config_sha256": "9" * 64, "state": "training-updates",
                    "run_name": run,
                    "compute_run_id": "gpu-20261006-015922-tf-canonical-%s-scratch400k-a1"
                                      % capacity.lower(),
                    "wrapper_identity": {"pid": 3945423, "starttime": 565463952,
                                         "cmdline_sha256": "c" * 64},
                    "process_identity": {"pid": pid, "starttime": start,
                                         "cmdline_sha256": "d" * 64},
                    "progress": {"attempt": 43915, "successful": 43904,
                                 "skipped": 11}}}

    def test_local_nested_production_unwraps_with_origin(self):
        value = self.collect({"arms": [self.local_nested()]})
        self.assertIsNotNone(value)
        self.assertEqual((value["arm"], value["attempt"], value["config_sha256"]),
                         ("t_local", 27346, self.digest))
        origin = value.get("production_origin")
        self.assertIsNotNone(origin)
        self.assertEqual(origin.get("compute_run_id"), "local-20261006-t")
        self.assertNotIn("host", origin)
        self.assertEqual(set(self.lookups), {4, 42})

    def test_remote_nested_production_never_looked_up(self):
        arm = self.remote_arm()
        self.assertIsNone(self.collect({"arms": [arm]}))
        self.assertEqual(self.lookups, [4])
        self.assertNotIn(3945450, self.lookups)
        self.assertNotIn(3945423, self.lookups)
        # Receipt-only host marks remote origin too.
        arm = self.local_nested()
        arm["compute_host_receipt"] = {"host": "gpu"}
        arm["production"] = {**arm["production"],
                             "process_identity": {"pid": 3945450, "starttime": 565464077,
                                                  "cmdline_sha256": "d" * 64}}
        self.assertIsNone(self.collect({"arms": [arm]}))
        self.assertNotIn(3945450, self.lookups)

    def test_two_remote_arms_fail_soft_without_lookup(self):
        metadata = {"arms": [self.remote_arm(pid=3945450, start=565464077,
                                             capacity="T", gpu=0,
                                             run="t_baseline_20261006"),
                             self.remote_arm(pid=3945451, start=565464078,
                                             capacity="B", gpu=1,
                                             run="b_baseline_20261006")]}
        self.assertIsNone(self.collect(metadata))
        self.assertEqual(self.lookups, [4])
        self.assertNotIn(3945450, self.lookups)
        self.assertNotIn(3945451, self.lookups)

    def test_mixed_local_and_remote_attaches_local_only(self):
        plain = {"name": "first", "state": "training-updates",
                 "directory": str(self.directory), "config_sha256": self.digest,
                 "process_identity": {"pid": 42, "starttime": 11,
                                      "cmdline_sha256": "b" * 64}}
        value = self.collect({"arms": [plain, self.remote_arm()]})
        self.assertIsNotNone(value)
        self.assertEqual(value["arm"], "first")
        self.assertNotIn("production_origin", value)
        self.assertNotIn(3945450, self.lookups)

    def test_plain_arm_with_remote_receipt_never_looked_up(self):
        arm = {"name": "foreign-receipt-arm", "state": "training-updates",
               "directory": str(self.directory), "config_sha256": self.digest,
               "process_identity": {"pid": 42, "starttime": 11,
                                    "cmdline_sha256": "b" * 64},
               "compute_host_receipt": {"host": "gpu", "gpus": "0"}}
        self.assertIsNone(self.collect({"arms": [arm]}))
        self.assertEqual(self.lookups, [4])
        self.assertNotIn(42, self.lookups)

    def test_duplicate_local_nested_arms_stay_ambiguous(self):
        arm = self.local_nested()
        self.assertIsNone(self.collect({"arms": [arm, copy.deepcopy(arm)]}))


class RemoteCandidatesTest(unittest.TestCase):
    """Display-only remote arms: multi-arm join input, never liveness proof.

    Mirrors the gpu T/B bridge: producer identity/directory/config live in
    arm["production"] with an explicit host, progress/config files stay
    hash-checked, and no local /proc lookup can occur (no reader exists).
    """

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.repo = self.root / "repo"
        (self.repo / "configs").mkdir(parents=True)
        self.cfg = self.root / "outside-cfg"
        self.cfg.mkdir()
        self.config = self.cfg / "scratch_t.json"
        self.config.write_text(json.dumps({"training": {"attempts": 400000, "epochs": 20,
                                                         "blocks_per_epoch": 1000,
                                                         "updates_per_block": 20}}))
        self.digest = hashlib.sha256(self.config.read_bytes()).hexdigest()
        self.now = time.time()
        self.run = {"pid": 4, "starttime": "10", "command_hash": "a" * 64,
                    "process_group": 4, "cwd": str(self.repo)}

    def arm(self, capacity="T", pid=3945450, start=565464077, host="gpu",
            run="t_baseline_20261006", gpu=0, attempt=67117, successful=67096,
            skipped=21, loss=0.00985, set_config=True):
        directory = self.root / ("runs-%s" % capacity.lower()) / run
        directory.mkdir(parents=True, exist_ok=True)
        (directory / "progress.json").write_text(json.dumps({
            "attempt": attempt, "successful": successful, "skipped": skipped,
            "last": {"attempt": attempt, "metrics": {"loss": loss}}}))
        os.utime(directory / "progress.json", (self.now - 600, self.now - 600))
        config_sha = self.digest if set_config else "0" * 64
        return {"capacity": capacity, "state": "training-updates",
                "run_id": "gpu-20261006-%s" % capacity.lower(),
                "compute_host_receipt": {"host": host},
                "production": {
                    "schema": "project-c.gpu-production/v1", "host": host,
                    "capacity": capacity, "gpu_index": gpu,
                    "directory": str(directory), "config_sha256": config_sha,
                    "state": "training-updates", "run_name": run,
                    "compute_run_id": "gpu-20261006-%s" % capacity.lower(),
                    "command": ["/bin/project-c-train", "--config", str(self.config)],
                    "process_identity": {"pid": pid, "starttime": start,
                                         "cmdline_sha256": "d" * 64}}}

    def collect_remote(self, metadata):
        (self.root / "run.json").write_text(json.dumps(metadata))
        return progress.remote_candidates(self.run, self.root / "resource-runs.json",
                                          self.now)

    def test_two_remote_arms_yield_two_display_candidates(self):
        found = self.collect_remote({"arms": [self.arm("T"), self.arm(
            "B", pid=3945451, start=565464078, run="b_baseline_20261006", gpu=1,
            successful=67100, skipped=17)]})
        self.assertEqual(len(found), 2)
        by_cap = {item["capacity"]: item for item in found}
        self.assertEqual((by_cap["T"]["attempt"], by_cap["T"]["attempt_total"],
                          by_cap["T"]["successful"], by_cap["T"]["skipped"]),
                         (67117, 400000, 67096, 21))
        self.assertEqual(by_cap["T"]["schedule_epoch"]["current"], 4)
        self.assertEqual(by_cap["T"]["loss_kind"], "last-batch")
        for item in found:
            self.assertTrue(item["remote"])
            self.assertEqual(item["host"], "gpu")
            self.assertEqual(item["config_ref"], "config:scratch_t.json")
            self.assertIsNotNone(item["production_origin"])

    def test_counter_config_and_local_shapes_fail_soft(self):
        good = self.arm("T")
        bad_counter = self.arm("B", pid=3945451, start=565464078,
                               run="b_baseline_20261006", gpu=1,
                               successful=67100, skipped=18)
        bad_config = self.arm("T", pid=3945452, start=565464079)
        bad_config["production"] = {**bad_config["production"]}
        bad_config["production"]["config_sha256"] = "0" * 64
        plain = {"name": "first", "state": "training-updates",
                 "directory": str(self.root), "config_sha256": self.digest,
                 "process_identity": {"pid": 42, "starttime": 11,
                                      "cmdline_sha256": "b" * 64}}
        found = self.collect_remote({"arms": [good, bad_counter, bad_config, plain]})
        self.assertEqual(len(found), 1)
        self.assertEqual(found[0]["capacity"], "T")

    def test_same_pid_on_other_hosts_stays_host_qualified(self):
        first = self.arm("T", pid=42, start=11)
        second = self.arm("B", pid=42, start=11, host="mgpu-a1",
                          run="b_baseline_20261006", gpu=1)
        found = self.collect_remote({"arms": [first, second]})
        self.assertEqual([(item["host"], item["pid"]) for item in found],
                         [("gpu", 42), ("mgpu-a1", 42)])


class DeclaredResourceProgressTest(unittest.TestCase):
    def test_passive_parents_are_shared_but_leaf_and_closing_checks_stay_fresh(self):
        import resource_run_registry as registry
        self.assertTrue(self.write())
        second = self.path.with_name('second.progress.json')
        second.write_bytes(self.path.read_bytes())
        original = Path.lstat
        parents = []
        def observe(path, *args, **kwargs):
            if path == self.path.parent:
                parents.append(path)
            return original(path, *args, **kwargs)
        with mock.patch.object(Path, 'lstat', observe):
            with registry.passive_read_scope(registry.ResourceReadCache()):
                first, _ = progress._read(self.path, Path(self.path.anchor))
                other, _ = progress._read(second, Path(second.anchor))
                self.assertEqual(first, other)
                # One initial observation plus both independent closing checks.
                self.assertEqual(len(parents), 3)
                second.write_text('changed')
                self.assertEqual(progress._read(second, Path(second.anchor))[0], b'changed')
            with registry.passive_read_scope(registry.ResourceReadCache()):
                self.assertEqual(progress._read(second, Path(second.anchor))[0], b'changed')
        self.assertEqual(len(parents), 6)

    def test_passive_parent_replacement_is_rejected_and_next_pass_reobserves(self):
        import resource_run_registry as registry
        self.assertTrue(self.write())
        parent = self.path.parent
        with registry.passive_read_scope(registry.ResourceReadCache()):
            progress._read(self.path, Path(self.path.anchor))
            parent.rename(parent.with_name('previous'))
            parent.mkdir()
            self.path.write_text('new generation')
            with self.assertRaisesRegex(ValueError, 'progress-path-changed'):
                progress._read(self.path, Path(self.path.anchor))
        with registry.passive_read_scope(registry.ResourceReadCache()):
            self.assertEqual(progress._read(self.path, Path(self.path.anchor))[0], b'new generation')

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.path = self.root / "logs" / "eval.log.progress.json"
        self.run = {"run_id": "eval-1", "node": "eval-run", "progress_file": str(self.path)}
        self.env = progress.environment(self.run)

    def write(self, completed=12, total=50, unit="epoch", detail=None):
        with mock.patch.dict(os.environ, self.env), mock.patch.object(progress.time, "time", return_value=100.0):
            return progress.write_progress(completed, unit, total=total, detail=detail)

    def test_atomic_roundtrip_and_old_update_age(self):
        self.assertTrue(self.write(detail="validation"))
        value = progress.read_progress(self.run, 220.0)
        self.assertEqual((value["run_id"], value["node"], value["completed"], value["total"], value["unit"]),
                         ("eval-1", "eval-run", 12, 50, "epoch"))
        self.assertEqual((value["updated_at"], value["age_s"], value["detail"]), (100.0, 120.0, "validation"))
        self.assertEqual(list(self.path.parent.glob("*.tmp")), [])
        self.assertTrue(self.write(13, total=None))
        self.assertNotIn("total", progress.read_progress(self.run, 10000.0))
        self.assertEqual(progress.read_progress(self.run, 10000.0)["age_s"], 9900.0)

    def test_absent_partial_and_broken_json_are_only_unavailable(self):
        self.assertIsNone(progress.read_progress(self.run, 220))
        self.path.parent.mkdir()
        for raw in (b"", b"{", b'{"completed": 12,', b"not json", b"[]", b"\xff",
                    b'{"nested":' + b"[" * 2000 + b"0" + b"]" * 2000 + b"}"):
            with self.subTest(raw=raw):
                self.path.write_bytes(raw)
                self.assertIsNone(progress.read_progress(self.run, 220))

    def test_wrong_run_or_node_is_not_attributed(self):
        self.assertTrue(self.write())
        for wrong in ({**self.run, "run_id": "other"}, {**self.run, "node": "full-run"}):
            self.assertIsNone(progress.read_progress(wrong, 220))

    def test_invalid_numbers_or_multiline_text_are_unavailable(self):
        self.assertTrue(self.write())
        valid = json.loads(self.path.read_text())
        for key, bad in (("completed", True), ("completed", -1), ("completed", 1.5),
                         ("completed", 2**63), ("total", 1), ("total", False),
                         ("updated_at", float("nan")), ("updated_at", float("inf")),
                         ("updated_at", -1), ("unit", "epoch\nnext"), ("unit", "epoch\u2028next"),
                         ("detail", "x" * 241), ("schema_version", True)):
            with self.subTest(key=key, bad=bad):
                self.path.write_text(json.dumps({**valid, key: bad}))
                self.assertIsNone(progress.read_progress(self.run, 220))

    def test_declared_file_only_bounded_and_regular(self):
        self.assertTrue(self.write())
        with mock.patch.object(progress, "_read", wraps=progress._read) as reader:
            self.assertIsNotNone(progress.read_progress(self.run, 220))
            reader.assert_called_once_with(self.path, Path(self.path.anchor))
        self.path.write_bytes(b" " * (progress.MAX_BYTES + 1))
        self.assertIsNone(progress.read_progress(self.run, 220))
        self.path.unlink()
        os.mkfifo(self.path)
        self.assertIsNone(progress.read_progress(self.run, 220))
        self.path.unlink()
        target = self.root / "other.json"
        target.write_text("{}")
        self.path.symlink_to(target)
        self.assertIsNone(progress.read_progress(self.run, 220))

    def test_missing_environment_and_failed_replace_do_not_interrupt_workload(self):
        with mock.patch.dict(os.environ, {key: "" for key in self.env}):
            self.assertFalse(progress.write_progress(1, "item"))
        self.assertFalse(self.path.parent.exists())
        self.assertTrue(self.write())
        before = self.path.read_bytes()
        with mock.patch.object(progress.os, "replace", side_effect=OSError("unwritable")):
            self.assertFalse(self.write(13))
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(list(self.path.parent.glob("*.tmp")), [])
        self.assertFalse(self.write(-1))
        self.assertEqual(self.path.read_bytes(), before)

    def test_progress_never_changes_liveness_or_completion(self):
        import resource_run_registry as registry
        identity = {"pid": 99999999, "starttime": "1", "command_hash": "a" * 64}
        run = {**self.run, **identity, "process_group": identity["pid"], "status": "running"}
        self.assertTrue(self.write(50))  # a complete counter is not a successful exit
        with mock.patch.object(progress, "collect", return_value=None), \
             mock.patch.object(progress, "remote_candidates", return_value=[]):
            observed = registry.normalize_run("eval-1", run, self.root / "runs.json",
                                             identity_reader=lambda _pid: identity, now=10000)
        self.assertEqual((observed["liveness"], observed["registry_status"], observed["exit_code"]),
                         ("working", "running", None))
        self.assertEqual(observed["progress"]["age_s"], 9900)
        self.path.write_text("{")
        exited = registry.normalize_run("eval-1", {**run, "status": "succeeded", "exit_code": 0},
                                        self.root / "runs.json", identity_reader=lambda _pid: None, now=10000)
        self.assertEqual((exited["progress"], exited["liveness"], exited["exit_code"]), (None, "exited", 0))

    def test_observer_production_budget_advances_through_large_changing_bundle(self):
        base = self.root / "production-admission-continuation"
        bundle = base / "bundle"
        bundle.mkdir(parents=True)
        registry = base / "resource-runs.json"
        registry.write_text("{}\n")
        state_path = self.root / "production-admission-state" / "observation.json"
        state_path.parent.mkdir()
        run_id = "production-budget-exact-run"
        expected = {"admitted": 0, "denied": 0}

        def write_decision(path, sample_index, stamp, admitted):
            document = {"admitted": admitted, "sample_index": sample_index,
                "snapshot": {"t": stamp}, "padding": "x" * 2200}
            path.write_text(json.dumps(document))
            expected["admitted" if admitted else "denied"] += 1

        for index in range(500):
            write_decision(bundle / f"decision-{index:04d}.json",
                index, 100 + index, index % 10 != 0)
        identity = bundle / "zzzz-exact-identity.json"
        identity.write_text(json.dumps({"run_id": run_id, "started_at": 1}))
        sample_size = (bundle / "decision-0000.json").stat().st_size
        self.assertGreater(sample_size * 500,
                           metric_sources.MAX_ADMISSION_BYTES_PER_PASS)
        self.assertEqual(metric_sources.MAX_ADMISSION_BYTES_PER_PASS, 1024 * 1024)
        self.assertEqual(metric_sources.MAX_ADMISSION_ENTRIES, 4096)
        self.assertEqual(metric_sources.ADMISSION_TIME_BUDGET_SECONDS, 0.250)
        registry_before = registry.read_bytes()
        run = {"run_id": run_id, "started_at": 1}
        summaries = []
        foreign_path = bundle / "!foreign-identity.json"
        foreign_seen = False
        foreign_injected = False

        def observe(poll):
            return progress.observe_experiment(run, registry, 5000 + 60 * poll,
                row_key="run", started_at=1, notify_events=False)

        def current_binding():
            if not state_path.exists():
                return {}
            saved = progress._read_observation_state(state_path)
            cursor = saved.get("admission_cursor", {})
            scan = cursor.get("scan", {}).get(str(base), {})
            return scan.get("bundle_cursors", {}).get("bundle", {}).get(
                "binding_state", {})

        with mock.patch.object(progress, "_observation_state_path",
                                return_value=state_path):
            for poll in range(30):
                write_decision(bundle / f"!decision-before-{poll:03d}.json",
                    1000 + poll * 2, 700 + poll * 2, poll % 2 == 0)
                write_decision(bundle / f"decision-z-after-{poll:03d}.json",
                    1001 + poll * 2, 701 + poll * 2, poll % 2 != 0)
                if poll == 4:
                    identity.unlink()
                elif poll == 5:
                    identity.write_text(json.dumps({"run_id": run_id, "started_at": 1}))
                if foreign_seen:
                    foreign_path.unlink()
                    foreign_seen = False
                elif (poll >= 6 and not foreign_injected and not foreign_path.exists()
                      and current_binding().get("phase") == "decisions"
                      and current_binding().get("binding_complete") is True):
                    foreign_path.write_text(json.dumps({
                        "run_id": "foreign-budget-sibling", "started_at": 1}))
                    foreign_seen = True
                    foreign_injected = True
                result = observe(poll)
                self.assertTrue(result["available"])
                if poll == 4:
                    self.assertNotEqual(result["admission"]["coverage"], "observed")
                    self.assertEqual(result["admission"]["state"], "unknown")
                    invalidated = progress._read_observation_state(state_path)
                    self.assertTrue(invalidated["admission_cursor"][
                        "generation_revalidation_required"])
                    self.assertTrue(any("admission-bundle-generation-changed" in warning
                                        for warning in result["warnings"]))
                if foreign_seen:
                    self.assertEqual(result["admission"]["state"], "unknown")
                    conflicted = progress._read_observation_state(state_path)
                    conflict_binding = conflicted["admission_cursor"]["scan"][
                        str(base)]["bundle_cursors"]["bundle"]["binding_state"]
                    self.assertTrue(conflict_binding["foreign_seen"])
                summaries.append(result["admission"])

            final = summaries[-1]
            for poll in range(30, 60):
                if (final["coverage"] == "observed"
                        and final["sample_count"] == sum(expected.values())):
                    break
                result = observe(poll)
                final = result["admission"]
                summaries.append(final)

            state = progress._read_observation_state(state_path)
            cursor = state["admission_cursor"]
            root_state = cursor["scan"][str(base)]
            bundle_state = root_state["bundle_cursors"]["bundle"]
            binding = bundle_state["binding_state"]
            self.assertEqual(final["coverage"], "observed")
            self.assertEqual(final["sample_count"], sum(expected.values()))
            self.assertEqual(final["admitted_samples"], expected["admitted"],
                             f"summary={final!r} expected={expected!r} "
                             f"persisted={state.get('admission_counts')!r} "
                             f"history={[(row['coverage'], row['sample_count'], row['admitted_samples'], row['denied_samples'], row['unknown_samples']) for row in summaries]!r}")
            self.assertEqual(final["denied_samples"], expected["denied"],
                             f"summary={final!r} expected={expected!r} "
                             f"persisted={state.get('admission_counts')!r} "
                             f"history={[(row['coverage'], row['sample_count'], row['admitted_samples'], row['denied_samples'], row['unknown_samples']) for row in summaries]!r}")
            self.assertEqual(final["unknown_samples"], 0)
            self.assertTrue(binding["target_seen"])
            self.assertFalse(binding["foreign_seen"])
            self.assertEqual(binding["phase"], "decisions")
            self.assertTrue(binding["binding_complete"])
            self.assertGreater(final["sample_count"], summaries[0]["sample_count"])

            stable_ids = list(cursor["sample_ids"])
            replay = observe(len(summaries) + 20)
            replay_state = progress._read_observation_state(state_path)
            self.assertEqual(replay["admission"]["sample_count"], final["sample_count"])
            self.assertEqual(replay["admission"]["admitted_samples"], expected["admitted"])
            self.assertEqual(replay["admission"]["denied_samples"], expected["denied"])
            self.assertEqual(replay_state["admission_cursor"]["sample_ids"], stable_ids)

        self.assertEqual(registry.read_bytes(), registry_before)


class ExperimentObservationTest(unittest.TestCase):
    def test_consecutive_validation_events_change_unit_and_keep_the_clock(self):
        def sample(n):
            return {"epoch": n, "unit": "step", "split": "valid", "format": "tfevents",
                    "metrics": {"loss": 1.0}, "source_generation": "source"}
        first = progress._progress_signal(None, [sample(1)], None, {}, "loss", 100)
        tracker, _, _ = progress._advance_progress_tracker(None, first, 100)
        later = progress._progress_signal(None, [sample(1), sample(2), sample(3)], None, {}, "loss", 9000)
        self.assertEqual((first["unit"], later["unit"]), ("step", "epoch"))
        tracker, _, result = progress._advance_progress_tracker(tracker, later, 9000)
        self.assertIsNone(result["stagnation"])
        self.assertEqual((tracker["unit"], tracker["first_observed_at"], tracker["last_increase_at"],
                          tracker["longest_quiet_seconds"]), ("epoch", 100, 9000, 8900))    # the same stream, better named
        counter = {"completed": 5, "total": None, "unit": "step", "stream_id": "counter", "generation": "g"}
        other, _, _ = progress._advance_progress_tracker(
            progress._advance_progress_tracker(None, counter, 100)[0], {**counter, "completed": 6, "unit": "epoch"}, 9000)
        self.assertIsNone(other["last_increase_at"])                                       # a counter that counts something else
        gaps = progress._progress_signal(None, [sample(1), sample(3)], None, {}, "loss", 9000)
        self.assertEqual(gaps["unit"], "step")
        huge = progress._progress_signal(None, [sample(1), sample(2 ** 60)], None, {}, "loss", 9000)
        self.assertEqual(huge["unit"], "step")
        for first in (0, 7):      # a count from zero, and a folder whose first values are gone
            run_on = progress._progress_signal(None, [sample(first), sample(first + 1)], None, {}, "loss", 9000)
            self.assertEqual(run_on["unit"], "epoch", first)

    def test_a_resumed_run_counts_epochs_with_what_its_earlier_attempt_wrote(self):
        def sample(n, at):
            return {"epoch": n, "unit": "step", "split": "valid", "format": "tfevents",
                    "metrics": {"loss": 1.0}, "source_generation": "source", "source_updated_at": at}
        signal = progress._progress_signal(
            None, [sample(1, 500.0), sample(2, 500.0), sample(3, 8990.0)], None, {"started_at": 8000.0}, "loss", 9000)
        self.assertEqual((signal["completed"], signal["recorded"], signal["unit"]), (3, 1, "epoch"))

    def test_a_comparison_that_began_in_mid_epoch_does_not_take_the_rest_of_it_for_an_epoch(self):
        epoch = 128 * 60
        # A metric file says how many values it holds, a counter only how many it did.
        for stream, recorded in (("tfevents|valid|step|loss", ("completed", "recorded")), ("counter", ("completed",))):
            signal = lambda value: {**dict.fromkeys(recorded, value), "total": None, "unit": "epoch",  # noqa: E731,B023
                                    "stream_id": stream, "generation": "g"}  # noqa: B023
            tracker, _, _ = progress._advance_progress_tracker(None, signal(41), 41.9 * epoch, None, 0.0)
            tracker, _, _ = progress._advance_progress_tracker(tracker, signal(42), 42 * epoch, None, 0.0)
            stopped = lambda minutes: progress._advance_progress_tracker(  # noqa: E731
                tracker, signal(42), 42 * epoch + minutes * 60, None, 0.0)[2]["stagnation"]  # noqa: B023
            with self.subTest(stream=stream):
                self.assertIsNone(stopped(125))                 # the next epoch is still running
                self.assertIsNotNone(stopped(200))              # half an epoch late: it stopped

    def test_a_followed_training_stream_counts_epochs_when_validation_numbers_them_alike(self):
        def rows(split, last):
            return [{"epoch": n, "unit": "step", "split": split, "format": "tfevents",
                     "metrics": {"loss": 1.0}, "source_generation": "source"} for n in range(1, last + 1)]
        def unit(trained, validated):
            signal = progress._progress_signal(None, rows("train", trained) + rows("valid", validated), None, {},
                                               None, 9000, "tfevents|train|step|loss")
            self.assertEqual(signal["stream_id"], "tfevents|train|step|loss")     # the stream itself stays
            return signal["unit"]
        self.assertEqual([unit(4, 4), unit(5, 4), unit(400, 4), unit(5, 0)], ["epoch", "epoch", "step", "step"])

    def test_samples_kept_from_before_a_split_was_read_at_the_end_of_a_tag_still_count(self):
        kept = [{"epoch": n, "unit": "step", "split": "", "format": "tfevents",
                 "metrics": {"Loss/valid": 1 / n, "Loss/train": 9.0, "LR": 0.1}} for n in (1, 2, 4)]
        fresh = [{"epoch": 5, "unit": "step", "split": "valid", "format": "tfevents", "metrics": {"Loss": 0.2}}]
        self.assertIsNone(progress.metric_summary(kept)["latest"])
        summary = progress.metric_summary(progress._merge_samples(kept, fresh))
        self.assertEqual((summary["metric"], summary["latest"]["epoch"], summary["best"]["value"], summary["trend"]),
                         ("Loss", 5, 0.2, "개선"))
        self.assertEqual(list(summary["latest_metrics"]), ["Loss"])

    def test_the_stream_a_run_is_followed_by_stays_while_it_is_as_far(self):
        def row(epoch, split, name):
            return {"epoch": epoch, "unit": "step", "split": split, "format": "tfevents", "metrics": {name: 1.0}}

        def stream(samples, followed=None):
            return progress._progress_signal(None, samples, None, {}, None, 100, followed)["stream_id"]
        samples, rate, loss = [row(7, "", "LR"), row(7, "valid", "Loss")], "tfevents|unknown|step|LR", "tfevents|valid|step|Loss"
        self.assertEqual((stream(samples), stream(samples, rate), stream(samples, "gone")), (loss, rate, loss))
        self.assertEqual(stream([*samples, row(8, "valid", "Loss")], rate), loss)   # it stopped before the run did

    def test_first_selected_population_drops_unbound_unknown_accumulation(self):
        previous = {"admission_counts": {"admitted": 0, "denied": 0, "unknown": 223},
            "admission_generation": None, "admission_from_at": 10,
            "admission_to_at": 90, "admission_current_state": "unknown"}
        decoded = {"generation": "selected-source", "coverage": "partial",
            "samples": [{"state": "denied", "at": 100, "sample_id": "new-page"}],
            "latest": {"state": "denied", "at": 100, "sample_id": "new-page"},
            "cursor": {"schema_version": 5}, "warnings": []}
        summary, state = progress._admission_summary(previous, decoded, 110,
            "run-a", "run", 0)
        self.assertEqual((summary["admitted_samples"], summary["denied_samples"],
                          summary["unknown_samples"]), (0, 1, 0))
        self.assertEqual((summary["observed_from_at"], summary["observed_to_at"]),
                         (100, 100))
        self.assertEqual(state["admission_generation"], "selected-source")

    def test_admission_generation_replacement_resets_counts_and_survives_unknown_gap(self):
        previous = {"admission_counts": {"admitted": 4, "denied": 6, "unknown": 1},
            "admission_generation": "generation-a", "admission_from_at": 10,
            "admission_to_at": 90, "admission_current_state": "waiting",
            "admission_wait_episode_id": "old-episode"}
        decoded = {"generation": "generation-b", "coverage": "observed",
            "samples": [{"state": "admitted", "at": 1000, "sample_id": "b1"}],
            "latest": {"state": "admitted", "at": 1000, "sample_id": "b1"},
            "cursor": {"schema_version": 4}, "warnings": []}
        summary, state = progress._admission_summary(previous, decoded, 1000,
            "run-a", "row-a", 0)
        self.assertEqual((summary["admitted_samples"], summary["denied_samples"],
                          summary["unknown_samples"]), (1, 0, 0))
        self.assertEqual(state["admission_generation"], "generation-b")
        missing_summary, missing_state = progress._admission_summary(state,
            {"generation": None, "coverage": "partial", "samples": [],
             "latest": None, "cursor": state["admission_cursor"], "warnings": []},
            1001, "run-a", "row-a", 0)
        self.assertEqual(missing_summary["state"], "unknown")
        self.assertEqual(missing_state["admission_generation"], "generation-b")
        next_summary, next_state = progress._admission_summary(missing_state,
            {"generation": "generation-c", "coverage": "observed",
             "samples": [{"state": "denied", "at": 1002, "sample_id": "c1"}],
             "latest": {"state": "denied", "at": 1002, "sample_id": "c1"},
             "cursor": {"schema_version": 4}, "warnings": []},
            1002, "run-a", "row-a", 0)
        self.assertEqual((next_summary["admitted_samples"], next_summary["denied_samples"]),
                         (0, 1))
        self.assertEqual(next_state["admission_generation"], "generation-c")

    def test_total_less_counter_rate_stays_separate_from_eta(self):
        no_total = progress.evaluate_observation(now=300, started_at=0,
            progress={"completed": 3, "unit": "item", "age_s": 0},
            previous_progress={"completed": 2, "total": None, "unit": "item"},
            previous_progress_at=60)
        self.assertEqual(no_total["rate_per_second"], 1 / 240)
        self.assertIsNone(no_total["eta_seconds"])
        self.assertIsNone(no_total["predicted_total_seconds"])
        with_total = progress.evaluate_observation(now=300, started_at=0,
            progress={"completed": 3, "total": 10, "unit": "item", "age_s": 0},
            previous_progress={"completed": 2, "total": 10, "unit": "item"},
            previous_progress_at=60)
        self.assertEqual(with_total["eta_seconds"], 7 * 240)
        stale_pair = progress.evaluate_observation(now=900, started_at=0,
            progress={"completed": 3, "unit": "item", "age_s": 0},
            previous_progress={"completed": 2, "total": None, "unit": "item"},
            previous_progress_at=100)
        self.assertIsNone(stale_pair["rate_per_second"])
        for now, completed, previous_at in ((60, 3, 60), (59, 3, 60), (300, 2, 60)):
            with self.subTest(now=now, completed=completed):
                invalid_pair = progress.evaluate_observation(now=now, started_at=0,
                    progress={"completed": completed, "unit": "item", "age_s": 0},
                    previous_progress={"completed": 2, "total": None, "unit": "item"},
                    previous_progress_at=previous_at)
                self.assertIsNone(invalid_pair["rate_per_second"])

    def test_virtual_progress_tracker_preserves_last_increase_and_starts_new_episodes(self):
        signal = {"completed": 4, "total": 20, "unit": "item",
                  "stream_id": "counter", "generation": "generation-a"}
        tracker, _, _ = progress._advance_progress_tracker(None, signal, 0)
        tracker, _, first_increase = progress._advance_progress_tracker(
            tracker, {**signal, "completed": 5}, 100)
        self.assertIsNone(first_increase["stagnation"])
        self.assertEqual(tracker["last_increase_at"], 100)
        tracker, _, before = progress._advance_progress_tracker(
            tracker, {**signal, "completed": 5}, 7299)
        self.assertEqual(tracker["last_increase_at"], 100)
        self.assertIsNone(before["stagnation"])
        tracker, _, due = progress._advance_progress_tracker(
            tracker, {**signal, "completed": 5}, 7300)
        episode = due["stagnation"]["episode_id"]
        self.assertEqual(due["stagnation"]["since"], "last-increase")
        # The episode is made from the same material as before the threshold followed the step.
        material = f"{('counter', 'generation-a', 'item', 20)!r}|last-increase|{100.0:.6f}|None"
        self.assertEqual(episode, hashlib.sha256(material.encode()).hexdigest()[:20])
        tracker, _, repeated = progress._advance_progress_tracker(
            tracker, {**signal, "completed": 5}, 7400)
        self.assertEqual(repeated["stagnation"]["episode_id"], episode)
        tracker, _, recovered = progress._advance_progress_tracker(
            tracker, {**signal, "completed": 6}, 7401)
        self.assertIsNone(tracker["active_episode_id"])
        # The 7301 s that ended in that increase is a step this run takes: 1.5x of it, not two hours.
        self.assertEqual(tracker["longest_quiet_seconds"], 7301)
        tracker, _, within_step = progress._advance_progress_tracker(
            tracker, {**signal, "completed": 6}, 14601)
        self.assertIsNone(within_step["stagnation"])
        tracker, _, restalled = progress._advance_progress_tracker(
            tracker, {**signal, "completed": 6}, 7401 + 1.5 * 7301)
        self.assertNotEqual(restalled["stagnation"]["episode_id"], episode)
        reset, _, reset_state = progress._advance_progress_tracker(
            tracker, {**signal, "completed": 2}, 18400)
        self.assertIsNone(reset["last_increase_at"])
        self.assertIsNone(reset_state["stagnation"])
        changed, _, _ = progress._advance_progress_tracker(
            tracker, {**signal, "generation": "generation-b", "completed": 6}, 18401)
        self.assertIsNone(changed["last_increase_at"])
        changed_total, _, _ = progress._advance_progress_tracker(
            tracker, {**signal, "total": 21, "completed": 6}, 18402)
        self.assertIsNone(changed_total["last_increase_at"])
        changed_unit, _, _ = progress._advance_progress_tracker(
            tracker, {**signal, "unit": "epoch", "completed": 6}, 18403)
        self.assertIsNone(changed_unit["last_increase_at"])
        first, _, _ = progress._advance_progress_tracker(None,
            {**signal, "completed": 1}, 1000)
        first, _, before_first = progress._advance_progress_tracker(
            first, {**signal, "completed": 1}, 8199)
        self.assertIsNone(before_first["stagnation"])
        first, _, after_first = progress._advance_progress_tracker(
            first, {**signal, "completed": 1}, 8200)
        self.assertEqual(after_first["stagnation"]["since"], "first-observation")

    def test_metric_stream_uses_step_increase_and_ignores_value_plateau(self):
        def sample(step, loss, accuracy, stamp):
            return {"epoch": step, "unit": "step", "split": "valid",
                "format": "epochs-jsonl", "metrics": {"loss": loss, "accuracy": accuracy},
                "source_updated_at": stamp, "source_generation": "source-a"}
        run = {"run_id": "metric-stream"}
        first = progress._progress_signal(None, [sample(1, 4.0, 0.5, 100)], None,
                                          run, "loss", 100)
        tracker, _, _ = progress._advance_progress_tracker(None, first, 100)
        rewritten = progress._progress_signal(None, [sample(1, 3.0, 0.8, 200)], None,
                                              run, "loss", 200)
        tracker, _, unchanged = progress._advance_progress_tracker(tracker, rewritten, 200)
        self.assertIsNone(tracker["last_increase_at"])
        self.assertIsNone(unchanged["stagnation"])
        advanced = progress._progress_signal(None, [sample(2, 3.0, 0.8, 300)], None,
                                             run, "loss", 300)
        tracker, _, increased = progress._advance_progress_tracker(tracker, advanced, 300)
        self.assertEqual(tracker["last_increase_at"], 300)
        self.assertEqual(increased["rate_per_second"], 1 / 100)
        selected = progress._progress_signal(None,
            [sample(9, 4.0, 0.5, 400), {**sample(3, 2.0, 0.8, 400),
             "unit": "epoch", "source_generation": "other-source"}],
            None, run, None, 400)
        self.assertEqual((selected["completed"], selected["unit"]), (3, "epoch"))

    def test_rootless_admission_updates_public_record_and_notice_without_progress(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            artifact = base / "artifact"
            artifact.mkdir()
            registry_dir = base / "registry"
            bundle = registry_dir / "arbitrary-child"
            bundle.mkdir(parents=True)
            registry = registry_dir / "resource-runs.json"
            registry.write_text("{}\n")
            (bundle / "execution-record.json").write_text(json.dumps({
                "run_id": "generic-run"}))
            admission_path = bundle / "any-file-name.json"
            admission_path.write_text(json.dumps({"admitted": False,
                "snapshot": {"t": 900}, "first_snapshot": {"t": 800},
                "reasons": ["capacity"],
                "preceding_evaluation_leases": [{"task": "evaluation", "host": "h1"}]}))
            state = base / "runtime" / "state.json"
            state.parent.mkdir()
            run = {"run_id": "generic-run", "started_at": 0,
                "artifact_root": str(artifact), "route_id": "route-a", "node": "run",
                "owner_wait": {"harness": "codex", "session_id": "owner-session"}}
            notices = []
            def notify(*args, **kwargs):
                notices.append(kwargs)
                return {"state": "pending"}
            with mock.patch.object(progress, "_observation_state_path", return_value=state), \
                    mock.patch("session_notice.notify", side_effect=notify):
                first = progress.observe_experiment(run, registry, 1000, row_key="run",
                    started_at=0)
                first_state = progress._read_observation_state(state)
                first_public = progress.read_public_run_record(artifact, "generic-run")
                first_episode = first["admission"]["episode_id"]
                first_event = first_state["outbox"][0]["key"]
                self.assertEqual(first_state["admission_counts"],
                    {"admitted": 0, "denied": 1, "unknown": 0})
                self.assertEqual(first_public["admission"]["denied_samples"], 1)
                self.assertIsNone(first_public["progress"]["reached"])
                self.assertEqual(len(first_state["outbox"]), 1)
                second = progress.observe_experiment(run, registry, 1061, row_key="run",
                    started_at=0)
                self.assertEqual(second["admission"]["denied_samples"], 1)
                self.assertEqual(second["admission"]["episode_id"], first_episode)
                self.assertEqual(notices[0]["key"], notices[-1]["key"])
                self.assertIn("sample ratio=1.0", notices[0]["text"])
                self.assertIn("admission=waiting", notices[0]["text"])
                admission_path.write_text(json.dumps({"admitted": False,
                    "snapshot": {"t": 1200}, "first_snapshot": {"t": 800},
                    "reasons": ["capacity"],
                    "preceding_evaluation_leases": [{"task": "evaluation", "host": "h1"}]}))
                repeated = progress.observe_experiment(run, registry, 1201, row_key="run",
                    started_at=0)
                self.assertEqual(repeated["admission"]["denied_samples"], 2)
                self.assertEqual(repeated["admission"]["episode_id"], first_episode)
                self.assertEqual(progress._read_observation_state(state)["outbox"][0]["key"], first_event)
                admission_path.write_text(json.dumps({"admitted": True,
                    "snapshot": {"t": 1260}, "first_snapshot": {"t": 800}}))
                admitted = progress.observe_experiment(run, registry, 1261, row_key="run",
                    started_at=0)
                admitted_public = progress.read_public_run_record(artifact, "generic-run")
                stale = progress.observe_experiment(run, registry, 1861, row_key="run",
                    started_at=0)
            observation = first["observation"]
            self.assertIsNone(observation["reached"])
            self.assertIsNone(observation["rate_per_second"])
            self.assertIsNone(observation["eta_seconds"])
            self.assertEqual(first["admission"]["state"], "waiting")
            self.assertEqual(first["admission"]["valid_samples"], 1)
            self.assertEqual(first["admission"]["denied_sample_ratio"], 1.0)
            self.assertIsNone(first["admission"]["wait_duration_seconds"])
            self.assertIsNone(first["admission"]["time_ratio"])
            self.assertEqual(admitted["admission"]["state"], "admitted")
            self.assertEqual(admitted["admission"]["denied_samples"], 2)
            self.assertEqual(admitted["admission"]["admitted_samples"], 1)
            self.assertAlmostEqual(admitted["admission"]["denied_sample_ratio"], 2 / 3)
            self.assertIsNone(admitted["admission"]["episode_id"])
            self.assertEqual(admitted_public["admission"]["state"], "admitted")
            self.assertEqual(stale["admission"]["state"], "unknown")
            public = progress.read_public_run_record(artifact, "generic-run")
            self.assertEqual(public["admission"]["state"], "unknown")
            self.assertEqual(public["rows"][0]["admission"]["denied_samples"], 2)
            self.assertIsNone(public["output_dir"])

    @mock.patch.dict(os.environ, {"FLEET_NOW_LANG": "Korean"})   # Korean notice words
    def test_independent_raw_counter_binding_persists_without_canonical_progress(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            artifact = base / "artifact"
            artifact.mkdir()
            registry = base / "registry.json"
            registry.write_text("{}\n")
            source = base / "writer" / "observation.json"
            source.parent.mkdir()
            source.write_text(json.dumps({"observed_at": 950, "finished_cells": 21}))
            proof = base / "proof" / "writer-registration.json"
            proof.parent.mkdir()
            proof.write_text(json.dumps({"target": "target-run", "writer": "writer-run",
                "argv": ["writer", "--target", "target-run"]}))
            script_proof = base / "proof" / "writer.py"
            script_proof.write_bytes(b"def write_observation():\n    return True\n")
            proof_hash = hashlib.sha256(proof.read_bytes()).hexdigest()
            script_hash = hashlib.sha256(script_proof.read_bytes()).hexdigest()
            binding = {"target_run_id": "target-run", "row_key": "run",
                "path": "/nas/writer/observation.json", "writer_run_id": "writer-run",
                "timestamp_pointer": "/observed_at", "scope": "shared-results",
                "counters": [{"name": "finished_cells", "pointer": "/finished_cells",
                              "comparison_eligible": False}],
                "proofs": [{"path": "/nas/proof/writer-registration.json",
                    "sha256": proof_hash,
                    "assertions": [{"pointer": "/target", "equals": "target-run"},
                                   {"pointer": "/writer", "equals": "writer-run"},
                                   {"pointer": "/argv/2", "equals": "target-run"}]},
                    {"path": "/nas/proof/writer.py", "sha256": script_hash,
                     "assertions": []}]}
            state = base / "runtime" / "state.json"
            state.parent.mkdir()
            registry_row = {"run_id": "target-run", "started_at": 100,
                "status": "running", "artifact_root": str(artifact), "route_id": "route-a"}
            registry.write_text(json.dumps({"schema_version": 1,
                "runs": {"target-run": registry_row}}, sort_keys=True))
            registry_before = registry.read_bytes()
            run = {**registry_row,
                "path_namespace": {"/nas": str(base)},
                "observation": {"source_bindings": [binding]},
                "owner_wait": {"harness": "codex", "session_id": "owner-session"}}
            with mock.patch.object(progress, "_observation_state_path", return_value=state), \
                    mock.patch("session_notice.notify", return_value={"state": "pending"}):
                first = progress.observe_experiment(run, registry, 1000,
                    row_key="run", started_at=100)
                first_state = progress._read_observation_state(state)
                self.assertEqual(first["observation"]["source_observations"][0]["value"], 21)
                self.assertEqual(first["observation"]["source_observations"][0]["writer_run_id"],
                                 "writer-run")
                self.assertEqual(first["observation"]["source_observations"][0]["target_run_id"],
                                 "target-run")
                self.assertIsNone(first["observation"]["reached"])
                self.assertIsNone(first["observation"]["total"])
                self.assertIsNone(first["observation"]["unit"])
                self.assertIsNone(first["observation"]["rate_per_second"])
                self.assertIsNone(first["observation"]["eta_seconds"])
                self.assertIsNone(first["observation"]["predicted_total_seconds"])
                self.assertEqual(first["observation"]["stagnation"], {"state": "unknown"})
                self.assertFalse(first["observation"]["final"])
                self.assertEqual(first_state["source_bindings"], [binding])
                persisted = progress.read_public_run_record(artifact, "target-run")
                self.assertEqual(persisted["progress"]["observed_counters"][0]["value"], 21)
                self.assertEqual(persisted["progress"]["reached"], None)
                self.assertEqual(persisted["progress"]["total"], None)
                self.assertEqual(persisted["progress"]["unit"], None)
                self.assertIsNone(persisted["progress"].get("rate_per_second"))
                self.assertIsNone(persisted["progress"].get("eta_seconds"))
                self.assertNotIn("completed", persisted["progress"])
                self.assertEqual(persisted["status"], "running")
                self.assertIsNone(persisted["eta"])
                self.assertEqual(persisted["stagnation"]["state"], "unknown")
                self.assertEqual(persisted["rows"][0]["observed_counters"][0]["name"],
                                 "finished_cells")
                self.assertEqual(persisted["sources"][0]["format"], "independent-counter")
                self.assertEqual(persisted["sources"][0]["writer_run_id"], "writer-run")
                self.assertEqual(persisted["progress"]["observed_counters"][0]["source_path"],
                                 "/nas/writer/observation.json")
                self.assertIn("raw counter=finished_cells:21 scope=shared-results",
                              first_state["outbox"][0]["text"])
                self.assertIn("writer=writer-run target=target-run",
                              first_state["outbox"][0]["text"])
                self.assertIn("ETA 총 미상", first_state["outbox"][0]["text"])
                resumed = progress.observe_experiment({**registry_row,
                    "path_namespace": {"/nas": str(base)}}, registry, 1061,
                    row_key="run", started_at=100)
                self.assertEqual(resumed["observation"]["source_observations"][0]["value"], 21)
                self.assertEqual(registry.read_bytes(), registry_before)
                script_proof.write_bytes(script_proof.read_bytes() + b"# changed\n")
                withdrawn = progress.observe_experiment({**registry_row,
                    "path_namespace": {"/nas": str(base)}}, registry, 1122,
                    row_key="run", started_at=100)
                self.assertEqual(withdrawn["observation"]["source_observations"][0]["state"],
                                 "unknown")
                self.assertIsNone(withdrawn["observation"]["reached"])
                self.assertIsNone(withdrawn["observation"]["eta_seconds"])
                self.assertEqual(registry.read_bytes(), registry_before)

    def test_raw_counter_requires_both_verified_identity_assertions(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            artifact = base / "artifact"
            artifact.mkdir()
            registry = base / "registry.json"
            registry.write_text("{}\n")
            runtime = base / "runtime"
            runtime.mkdir()
            source = base / "source" / "observation.json"
            source.parent.mkdir()
            source.write_text(json.dumps({"observed_at": 950, "progress_token": 19}))
            proof_dir = base / "proofs"
            proof_dir.mkdir()

            for index, case in enumerate(("empty", "omitted", "non-identity",
                    "target-only", "writer-only", "opaque-with-assertions")):
                with self.subTest(case=case):
                    target, writer = f"target-{index}", f"writer-{index}"
                    identity_doc = json.dumps({"target": target, "writer": writer,
                        "note": "ordinary"}).encode()
                    identity_assertions = [
                        {"pointer": "/target", "equals": target},
                        {"pointer": "/writer", "equals": writer}]
                    if case == "empty":
                        proof_specs = [(identity_doc, [])]
                    elif case == "omitted":
                        proof_specs = [(identity_doc, None)]
                    elif case == "non-identity":
                        proof_specs = [(identity_doc,
                            [{"pointer": "/note", "equals": "ordinary"}])]
                    elif case == "target-only":
                        proof_specs = [(identity_doc, [identity_assertions[0]])]
                    elif case == "writer-only":
                        proof_specs = [(identity_doc, [identity_assertions[1]])]
                    else:
                        proof_specs = [(identity_doc, identity_assertions),
                            (b"def write_observation():\n    return True\n",
                             [{"pointer": "/target", "equals": target}])]

                    proofs = []
                    for proof_index, (raw, assertions) in enumerate(proof_specs):
                        proof_path = proof_dir / f"{index}-{proof_index}.proof"
                        proof_path.write_bytes(raw)
                        proof = {"path": str(proof_path),
                            "sha256": hashlib.sha256(raw).hexdigest()}
                        if assertions is not None:
                            proof["assertions"] = assertions
                        proofs.append(proof)
                    binding = {"target_run_id": target, "row_key": "run",
                        "path": str(source), "writer_run_id": writer,
                        "timestamp_pointer": "/observed_at", "scope": "shared-results",
                        "counters": [{"name": "sample_count", "pointer": "/progress_token",
                                      "comparison_eligible": False}],
                        "proofs": proofs}
                    run = {"run_id": target, "started_at": 100, "status": "running",
                        "artifact_root": str(artifact),
                        "observation": {"source_bindings": [binding]},
                        "owner_wait": {"harness": "codex", "session_id": "fixture"}}
                    state_path = runtime / f"{target}.json"

                    with mock.patch.object(progress, "_observation_state_path",
                            return_value=state_path), \
                            mock.patch("session_notice.notify", return_value={"state": "pending"}):
                        result = progress.observe_experiment(run, registry, 1000,
                            row_key="run", started_at=100)
                        state = progress._read_observation_state(state_path)
                        public = progress.read_public_run_record(artifact, target)

                    observed = result["observation"]["source_observations"][0]
                    self.assertEqual(observed["state"], "unknown")
                    self.assertIsNone(observed["value"])
                    counters = public["progress"]["observed_counters"]
                    self.assertTrue(counters)
                    self.assertTrue(all(item["state"] != "observed"
                                        and item.get("value") is None for item in counters))
                    row_counters = public["rows"][0]["observed_counters"]
                    self.assertTrue(all(item["state"] != "observed"
                                        and item.get("value") is None for item in row_counters))
                    notice_text = "\n".join(item["text"] for item in state["outbox"])
                    self.assertIn("raw counter=sample_count:unknown", notice_text)
                    self.assertNotIn("raw counter=sample_count:19", notice_text)

    def test_admission_recovery_starts_a_new_stagnation_grace(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            artifact = base / "artifact"
            artifact.mkdir()
            registry_dir = base / "registry"
            bundle = registry_dir / "bundle"
            bundle.mkdir(parents=True)
            registry = registry_dir / "index.json"
            registry.write_text("{}\n")
            (bundle / "run-record.json").write_text(json.dumps({
                "run_id": "grace-run", "started_at": 0}))
            decision = bundle / "decision.json"
            decision.write_text(json.dumps({"admitted": False,
                "snapshot": {"t": 0}, "first_snapshot": {"t": 0}}))
            state = base / "runtime" / "state.json"
            state.parent.mkdir()
            run = {"run_id": "grace-run", "started_at": 0,
                   "artifact_root": str(artifact), "status": "running"}
            with mock.patch.object(progress, "_observation_state_path", return_value=state):
                progress.observe_experiment(run, registry, 0, row_key="run", started_at=0,
                    progress={"completed": 4, "total": 20, "unit": "item",
                              "updated_at": 0, "age_s": 0}, notify_events=False)
                decision.write_text(json.dumps({"admitted": False,
                    "snapshot": {"t": 100}, "first_snapshot": {"t": 0}}))
                progress.observe_experiment(run, registry, 100, row_key="run", started_at=0,
                    progress={"completed": 5, "total": 20, "unit": "item",
                              "updated_at": 100, "age_s": 0}, notify_events=False)
                decision.write_text(json.dumps({"admitted": False,
                    "snapshot": {"t": 7300}, "first_snapshot": {"t": 0}}))
                waiting = progress.observe_experiment(run, registry, 7300, row_key="run", started_at=0,
                    progress={"completed": 5, "total": 20, "unit": "item",
                              "updated_at": 7300, "age_s": 0}, notify_events=False)
                decision.write_text(json.dumps({"admitted": True,
                    "snapshot": {"t": 7400}, "first_snapshot": {"t": 0}}))
                recovered = progress.observe_experiment(run, registry, 7400, row_key="run", started_at=0,
                    progress={"completed": 5, "total": 20, "unit": "item",
                              "updated_at": 7400, "age_s": 0}, notify_events=False)
                self.assertEqual(waiting["admission"]["state"], "waiting")
                self.assertNotIn("progress-stagnation",
                    {item["kind"] for item in waiting["observation"]["attention"]})
                self.assertEqual(recovered["admission"]["state"], "admitted")
                self.assertEqual(recovered["observation"]["stagnation"]["state"], "observing")
                after_grace = progress.observe_experiment(run, registry, 14600, row_key="run", started_at=0,
                    progress={"completed": 5, "total": 20, "unit": "item",
                              "updated_at": 14600, "age_s": 0}, notify_events=False)
            self.assertEqual(after_grace["observation"]["stagnation"]["state"], "stagnant")
            self.assertEqual(after_grace["admission"]["state"], "unknown")
            self.assertIn("progress-stagnation",
                {item["kind"] for item in after_grace["observation"]["attention"]})

    def _stall_notices(self, *, increases, until, planned=None, waits=(), poll=300, total=10,
                       base=None, start=0, pad=("artifact",)):
        """One fake run's real observer on a virtual clock: its counter (the `write_progress` shape,
        no metric source) rises at each time in `increases`, and admission waits in each
        `(start, end)` of `waits`. Returns `(time, receipt sizes, text)` of each waking notice that
        told a stall, its receipts passing `session_notice.validate` before a stand-in store and ACK.
        `base` keeps the observer's state across calls (a later call takes it over)."""
        import session_notice
        told, clock = {}, [0]

        def notify(harness, session_id, **kw):
            key = kw["key"].split(":")
            receipt = session_notice.validate({"schema_version": 1, "kind": session_notice.KIND,
                "subject": kw["subject"], "text": " ".join(kw["text"].split())[:session_notice.MAX_TEXT],
                "required_action": kw["required_action"], "key": kw["key"]})
            if key[2] == "attention":
                told.setdefault(":".join(key[:5]), [clock[0], []])[1].append(receipt)
            return {"state": "acked"}

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(base or tmp)
            artifact = base.joinpath(*pad)
            artifact.mkdir(parents=True, exist_ok=True)
            bundle = base / "registry" / "bundle"
            bundle.mkdir(parents=True, exist_ok=True)
            registry = base / "registry" / "index.json"
            registry.write_text("{}\n")
            (bundle / "run-record.json").write_text(json.dumps({"run_id": "step-run", "started_at": 0}))
            run = {"run_id": "step-run", "started_at": 0, "artifact_root": str(artifact),
                   "status": "running", "session": {"harness": "claude", "id": "fixture-session"},
                   **({"planned_seconds": planned} if planned else {})}
            with mock.patch.object(progress, "_observation_state_path", return_value=base / "state.json"), \
                    mock.patch("session_notice.notify", side_effect=notify):
                for now in range(start, until + 1, poll):
                    clock[0] = now
                    if waits:
                        (bundle / "decision.json").write_text(json.dumps({
                            "admitted": not any(begin <= now < end for begin, end in waits),
                            "snapshot": {"t": now}, "first_snapshot": {"t": 0}}))
                    written = max([0, *(at for at in increases if at <= now)])
                    progress.observe_experiment(run, registry, now, row_key="run", started_at=0,
                        status="running", alive=True,
                        progress={"completed": sum(at <= now for at in increases), "total": total,
                                  "unit": "epoch", "updated_at": written, "age_s": now - written})
        size = lambda receipt: len(json.dumps(receipt, sort_keys=True, separators=(",", ":")).encode())
        return [(at, [size(item) for item in receipts], " ".join(item["text"] for item in receipts))
                for at, receipts in told.values() if any("progress-stagnation" in item["text"] for item in receipts)]

    def _stall_notice_times(self, **kwargs):
        return [at for at, _, _ in self._stall_notices(**kwargs)]

    def test_a_step_longer_than_two_hours_is_told_only_when_the_counter_stops(self):
        step = 130 * 60
        increases = [step * index for index in range(1, 5)]
        last = increases[-1]
        # No plan: the first step, not yet seen, is told at the two hours; the three later 130-minute
        # steps are not; the stop after them is told once, 1.5x the step after the last increase.
        self.assertEqual(self._stall_notice_times(increases=increases, until=last + 4 * 3600),
                         [7200, last + 1.5 * step])
        # A plan of ten such steps gives the first one its time before any step is seen.
        self.assertEqual(self._stall_notice_times(increases=increases, until=last + 4 * 3600,
                                                  planned=10 * step), [last + 1.5 * step])

    def test_the_time_to_the_first_value_is_the_step_until_a_second_one_comes(self):
        # Metrics written once per epoch of two and a half hours: nothing new for two hours is no stop.
        epoch = 150 * 60

        def told_at(written, started_at=0, first_look=0):
            tracker = None
            for now in range(first_look, written[-1] + 4 * epoch, 300):
                samples = [{"epoch": 21 + n, "unit": "step", "split": "valid", "format": "tfevents",
                            "metrics": {"Loss": 1.0}} for n, at in enumerate(written) if at <= now]
                signal = progress._progress_signal(None, samples, None, {}, None, now)
                tracker, _, result = progress._advance_progress_tracker(tracker, signal, now, None, started_at)
                if result and result["stagnation"]:
                    return now
        self.assertEqual(told_at([epoch, 2 * epoch, 3 * epoch]), 3 * epoch + 1.5 * epoch)
        self.assertEqual(told_at([epoch]), epoch + 1.5 * epoch)             # one that did stop is told
        self.assertEqual(told_at([epoch], started_at=None), epoch + 7200)   # its start is not known
        # Seen first after three epochs, it is judged by their mean, not by all the time it ran before.
        self.assertEqual(told_at([epoch, 2 * epoch, 3 * epoch], first_look=3 * epoch), 3 * epoch + 1.5 * epoch)
        # A counter says how many it did; one still at zero has shown no step, however long it ran.
        for rises, told in (((epoch,), epoch + 1.5 * epoch), ((), epoch + 300)):
            looks = self._epoch_run(rises=rises, total=None, start=epoch, until=3 * epoch, poll=300)
            self.assertEqual(next(now for now, look in looks.items() if look["stagnation"]["state"] == "stagnant"), told)
        # The longer of the plan's step and this one stands, and a step seen replaces both.
        threshold = progress._stagnation_seconds
        self.assertEqual([threshold({"total": 10}, 78000, 9000), threshold({"total": 10}, 78000, 60),
                          threshold({"total": 10, "longest_quiet_seconds": 7800}, None, 20000)], [13500, 11700, 11700])

    def test_admission_waits_keep_the_two_hour_grace_and_the_episode_they_had(self):
        # Only the threshold changed: the grace after an admission wait is still two hours and still
        # makes a new episode, so these notices come when the observer before this change sent them.
        self.assertEqual(self._stall_notice_times(increases=[], until=350 * 60), [7200])
        self.assertEqual(self._stall_notice_times(increases=[], until=540 * 60,
                                                  waits=[(150 * 60, 160 * 60), (350 * 60, 380 * 60)]),
                         [7200, 160 * 60 + 7200, 380 * 60 + 7200])
        # One 130-minute step, then a stop with a one-minute wait every three hours: told at 6h01m,
        # the end of the first two-hour grace, already past the 195-minute threshold.  The stall
        # stands first at the read where the six-hour attention does, so the next read, which hides
        # that attention, says the stall alone once more (an accepted limit: the notice key counts
        # what the notice says, and no key is carried over from another).
        self.assertEqual(self._stall_notice_times(increases=[130 * 60], until=420 * 60, poll=60,
            waits=[(minute * 60, minute * 60 + 60) for minute in range(240, 421, 180)]),
            [7200, 361 * 60, 362 * 60])
        # A state that told the first step at two hours is taken over by an observer that now knows a
        # plan (a longer threshold): the same stretch keeps its episode and is not told again.
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(self._stall_notice_times(increases=[], until=7500, base=tmp), [7200])
            self.assertEqual(self._stall_notice_times(increases=[], until=350 * 60, base=tmp, start=7800,
                                                      planned=10 * 130 * 60), [])

    def test_the_threshold_is_finite_and_never_below_two_hours(self):
        threshold = progress._stagnation_seconds
        self.assertEqual(threshold({"total": 10}, 10 * 7800), 11700)
        self.assertEqual(threshold({"total": 10, "longest_quiet_seconds": 7800}), 11700)
        self.assertEqual(threshold({"total": 1}, 1.2e308), 7200)  # 1.5x a finite plan overflows
        self.assertEqual(threshold({"total": 10 ** 400}, 1e6), 7200)
        for bad in (10 ** 309, float("nan"), float("inf"), -5, 0, "7800", True, None, [7800]):
            with self.subTest(bad=bad):
                self.assertIsNone(progress._step_seconds(bad))
                self.assertEqual(threshold({"total": 10, "longest_quiet_seconds": bad}), 7200)
                signal = {"completed": 1, "total": 10, "unit": "epoch", "stream_id": "counter",
                          "generation": "generation-a"}
                tracker = {"stream_id": "counter", "generation": "generation-a", "unit": "epoch",
                           "total": 10, "first_observed_at": 0.0, "last_sample": 1, "last_sample_at": 0.0,
                           "last_increase_at": None, "active_episode_id": None, "longest_quiet_seconds": bad}
                _, _, stalled = progress._advance_progress_tracker(tracker, signal, 7200)
                self.assertEqual(stalled["stagnation"]["state"], "stagnant")
                learned, _, _ = progress._advance_progress_tracker(tracker, {**signal, "completed": 2}, 600)
                self.assertEqual(learned["longest_quiet_seconds"], 600)
                # An increase at time 0 is the stretch's start, not a missing one.
                zero, _, _ = progress._advance_progress_tracker(
                    {**tracker, "first_observed_at": -60.0, "last_increase_at": 0.0}, {**signal, "completed": 2}, 7800)
                self.assertEqual(zero["longest_quiet_seconds"], 7800)
        self.assertEqual(self._stall_notice_times(increases=[], until=350 * 60, planned=1.2e308, total=1),
                         [7200])

    def test_a_stop_after_a_longer_step_is_told_in_the_notice_the_two_hour_rule_sent(self):
        # Only when changes: one 130-minute step, then a stop told at 5h25m (1.5x the step) with the same
        # receipts, byte for byte in size, as the two-hour rule's stop at 4h10m, even through a record
        # path of wide characters near the 2,048-byte receipt limit.
        for language, pad in (("English", ("\U0001f9ea" * 55, "\U0001f9ea" * 55 + "\uac00" * 7)),
                              ("Korean", ("\uac00" * 80, "\uac00" * 85))):  # under 255 bytes per name
            with self.subTest(language=language), mock.patch.dict(os.environ, {"FLEET_NOW_LANG": language}):
                step = self._stall_notices(increases=[130 * 60], until=325 * 60, pad=pad)[-1]
                with mock.patch.object(progress, "_stagnation_seconds", return_value=7200.0):
                    two_hours = self._stall_notices(increases=[130 * 60], until=325 * 60, pad=pad)[-1]
                self.assertEqual((step[0], two_hours[0]), (325 * 60, 250 * 60))
                self.assertEqual(step[1], two_hours[1])
                self.assertTrue(all(size <= 2048 for size in step[1]))

    def test_an_increase_an_older_reader_wrote_still_teaches_the_step(self):
        # An older reader of the same record writes each increase and no step: this one then sees the
        # same counter (delta 0), and must learn the step from how far the last-increase time moved.
        step, signal = 130 * 60, {"total": 50, "unit": "epoch", "stream_id": "counter",
                                  "generation": "generation-a"}
        increases = [600 + step * index for index in range(3)]
        tracker, _, _ = progress._advance_progress_tracker(None, {**signal, "completed": 1}, 0)
        stagnant_at = None
        for now in range(60, increases[-1] + 4 * 3600, 60):
            if now in increases:  # the older reader's increase branch, as it was before the step was learned
                value = increases.index(now) + 2
                tracker = {**tracker, "last_sample": value, "last_sample_at": now,
                           "last_increase_at": now, "active_episode_id": None}
            completed = sum(at <= now for at in increases) + 1
            tracker, _, result = progress._advance_progress_tracker(
                tracker, {**signal, "completed": completed}, now)
            if now > increases[-1] and stagnant_at is None and result["stagnation"] is not None:
                stagnant_at = now
        self.assertEqual(stagnant_at, increases[-1] + 1.5 * step)  # not at two hours
        self.assertEqual(tracker["longest_quiet_seconds"], step)
        self.assertEqual(tracker["unit_seconds"], step)  # and the time per unit the ETA is made of

    def test_a_count_with_a_new_total_or_source_keeps_how_long_the_run_was_once_quiet(self):
        # Epochs of 130 minutes and scoring counted together: a scoring added raises the total, and the
        # next epoch, 121 minutes after a scoring that came at 70, is no stop.
        minute, base = 60, {"unit": "epochs and scorings", "stream_id": "counter"}
        for changed in ({"total": 131}, {"generation": "b"}, {"unit": "epoch"}):
            with self.subTest(changed=changed):
                before = {**base, "total": 130, "generation": "a"}
                tracker, told = None, []
                rises = [130 * minute, 260 * minute, 330 * minute, 451 * minute]
                for now in range(0, rises[-1] + 5 * 3600, minute):
                    signal = {**before, **(changed if now >= 260 * minute else {}),
                              "completed": 100 + sum(at <= now for at in rises)}
                    tracker, _, result = progress._advance_progress_tracker(tracker, signal, now)
                    if result["stagnation"] and now >= 260 * minute:
                        told.append(now)
                self.assertEqual(told[:1], [rises[-1] + 1.5 * 130 * minute])   # the stop after them still is

    def _epoch_run(self, *, step=None, total, first=0, until, poll=600, planned=None, unit="epoch", stop=None,
                   rises=None, start=None, each=1):
        """The real observer on a virtual clock for a run whose counter rises by `each` every `step` seconds
        (or at each of `rises`) from `first`; returns `{time: observation}` for every look, the
        first at `start` (default: one poll in)."""
        looks = {}
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            (base / "artifact").mkdir()
            (base / "registry" / "bundle").mkdir(parents=True)
            registry = base / "registry" / "index.json"
            registry.write_text("{}\n")
            (base / "registry" / "bundle" / "run-record.json").write_text(
                json.dumps({"run_id": "eta-run", "started_at": 0}))
            run = {"run_id": "eta-run", "started_at": 0, "artifact_root": str(base / "artifact"),
                   "status": "running", **({"planned_seconds": planned} if planned else {})}
            with mock.patch.object(progress, "_observation_state_path", return_value=base / "state.json"):
                for now in range(poll if start is None else start, until + 1, poll):
                    if rises is None:
                        done = int(min(now, stop or now) // step)
                        written = done * step
                    else:
                        done = len([at for at in rises if at <= now])
                        written = max([at for at in rises if at <= now], default=0)
                    looks[now] = progress.observe_experiment(run, registry, now, row_key="run",
                        started_at=0, status="running", alive=True, notify_events=False,
                        poll_interval_seconds=min(poll, 60),
                        progress={"completed": first + done * each, "total": total, "unit": unit,
                                  "updated_at": written, "age_s": now - written})["observation"]
        return looks

    def test_a_twenty_second_reader_judges_only_where_the_minute_reader_does(self):
        # Between its minute looks the observer only marks its claim, so each look that judges, with
        # every rate, step, ETA, quiet time and stop it tells, is the one-minute reader's at the same
        # instant, and the looks in between give that look back. Even rises (130 min with a stop, 60 s)
        # and uneven ones that once split the two readers (6001, 6041, 15081 s).
        cases = ((dict(step=130 * 60, total=50, stop=6 * 130 * 60), 10 * 130 * 60 + 4 * 3600),
                 (dict(step=60, total=1000, unit="step"), 4 * 3600),
                 (dict(rises=(6001, 6041, 15081), total=70, unit="step"), 20000))
        between = lambda look: {key: value for key, value in look.items()
                                if key not in ("checkpoint_due", "due_checkpoint_at")}
        for case, until in cases:
            twenty = self._epoch_run(poll=20, start=0, until=until, **case)
            minute = self._epoch_run(poll=60, start=0, until=until, **case)
            for now, look in twenty.items():
                with self.subTest(case=case, now=now):
                    if now % 60 == 0:
                        self.assertEqual(look, minute[now])
                    else:
                        self.assertEqual(between(look), between(minute[now - now % 60]))
            if "stop" in case:  # the comparison covers a stop being told
                self.assertIn("stagnant", {(look.get("stagnation") or {}).get("state") for look in twenty.values()})

    def test_a_damaged_last_judgment_is_judged_again_rather_than_stopping_every_look(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            (base / "artifact").mkdir()
            registry = base / "index.json"
            registry.write_text("{}\n")
            state = base / "state.json"
            progress._write_observation_state(state, {"observation": "damaged", "public_status": "working"})
            run = {"run_id": "damaged-run", "started_at": 0, "artifact_root": str(base / "artifact"),
                   "status": "running"}
            with mock.patch.object(progress, "_observation_state_path", return_value=state):
                look = progress.observe_experiment(run, registry, 100, row_key="run", started_at=0,
                    status="working", alive=True, notify_events=False, poll_interval_seconds=20,
                    progress={"completed": 1, "total": 10, "unit": "epoch", "updated_at": 90, "age_s": 10})
            self.assertEqual(look["observation"]["reached"], 1)
            self.assertEqual(progress._read_observation_state(state)["observation"]["at"], 100)
            public = progress.read_public_run_record(base / "artifact", "damaged-run")
            self.assertEqual((public["status"], public["progress"]["reached"]), ("working", 1))

    def test_a_twenty_second_reader_still_retries_an_unconfirmed_notice_once_a_minute(self):
        # The observer looks every 20 s; re-offering a notice no session confirmed waits 60 s.
        import session_notice
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            (base / "artifact").mkdir()
            registry = base / "index.json"
            registry.write_text("{}\n")
            run = {"run_id": "retry-run", "started_at": 0, "artifact_root": str(base / "artifact"),
                   "status": "running", "planned_seconds": 400, "session": {"harness": "claude", "id": "owner"}}
            offered, clock = {}, [0]
            def notify(_harness, _session, **kw):
                offered.setdefault(clock[0], set()).add(kw["key"])
                return {"state": "sent-ambiguous"}
            with mock.patch.object(progress, "_observation_state_path", return_value=base / "state.json"), \
                 mock.patch.object(session_notice, "notify", side_effect=notify):
                for clock[0] in range(20, 1001, 20):
                    progress.observe_experiment(run, registry, clock[0], row_key="run", started_at=0,
                        status="working", alive=True, poll_interval_seconds=20,
                        progress={"completed": 1, "total": 10, "unit": "epoch",
                                  "updated_at": clock[0], "age_s": 0})
        seen, previous, retries = set(), None, 0
        for at in sorted(offered):
            if offered[at] <= seen:  # only a retry: no new notice to tell
                retries += 1
                self.assertGreaterEqual(at - previous, 60, at)
            seen |= offered[at]
            previous = at
        self.assertGreater(retries, 3)

    def test_eta_total_follows_the_runs_own_step_from_any_look(self):
        step = 130 * 60
        looks = self._epoch_run(step=step, total=50, until=20 * step + 6000)
        for epochs in (3, 13, 20):
            for lag in (30 * 60, 60 * 60, 90 * 60):  # in the epoch, not just at the instant of its increase
                now = epochs * step + lag
                now -= now % 600
                with self.subTest(epochs=epochs, lag=lag):
                    seen = looks[now]
                    self.assertEqual(seen["predicted_total_seconds"], 50 * step)
                    self.assertEqual(seen["eta_seconds"], 50 * step - now)

    def test_the_end_stays_put_between_increases_and_is_never_a_moment_already_gone(self):
        # Epochs of two hours; the fifth one lasts three, and the last one never ends.
        hour = 3600
        looks = self._epoch_run(rises=[2 * hour, 4 * hour, 6 * hour, 8 * hour, 11 * hour], total=6, until=17 * hour)
        end = {now: now + seen["eta_seconds"] for now, seen in looks.items() if now >= 4 * hour}
        self.assertEqual({end[now] for now in end if now <= 10 * hour}, {12 * hour})
        self.assertEqual(end[11 * hour - 600], 13 * hour - 600)     # over its time: an epoch is still to come after it
        self.assertEqual({end[now] - now for now in end if now >= 14 * hour}, {0})      # all used up, and no less
        # Counted five at a time: what is taken off is as long as five of them take.
        looks = self._epoch_run(step=10 * hour, each=5, total=50, until=29 * hour)
        self.assertEqual({now + looks[now]["eta_seconds"] for now in looks if now >= 20 * hour}, {100 * hour})

    def test_eta_total_of_a_fine_step_run_is_what_the_observed_rate_gave(self):
        looks = self._epoch_run(step=60, total=1000, until=3600, poll=60, unit="step")
        seen = looks[1800]
        self.assertAlmostEqual(seen["predicted_total_seconds"], 1000 * 60, delta=0.01 * 1000 * 60)
        self.assertAlmostEqual(seen["rate_per_second"], 1 / 60)

    def test_eta_of_a_resumed_run_does_not_divide_the_earlier_steps_by_this_elapsed(self):
        step = 130 * 60
        looks = self._epoch_run(step=step, total=50, first=30, until=5 * step + 3600)
        seen = looks[4 * step + 1800 - (4 * step + 1800) % 600]
        self.assertEqual(seen["reached"], 34)
        self.assertEqual(seen["eta_seconds"], 20 * step - seen["elapsed_seconds"])
        self.assertEqual(seen["predicted_total_seconds"], 20 * step)

    def test_eta_stays_unknown_until_the_step_is_known(self):
        step = 130 * 60
        looks = self._epoch_run(step=step, total=50, until=2 * step + 1200)
        for now in (3600, step - 600):  # no increase yet
            self.assertIsNone(looks[now]["eta_seconds"])
            self.assertIsNone(looks[now]["predicted_total_seconds"])
        self.assertIsNone(looks[step + 3600]["predicted_total_seconds"])  # one increase: no interval yet
        self.assertIsNotNone(looks[2 * step + 600]["predicted_total_seconds"])

    def test_virtual_checkpoint_schedule_and_independent_matrix_rows(self):
        rows = []
        for index in range(13):
            started = index * 17
            result = progress.evaluate_observation(
                now=started + 7200, started_at=started, planned_seconds=None,
                progress={"completed": 1, "total": 10, "unit": "epoch"})
            rows.append(result)
        self.assertEqual(len(rows), 13)
        self.assertTrue(all(row["checkpoint_due"] for row in rows))
        self.assertEqual([row["started_at"] for row in rows], [i * 17 for i in range(13)])
        planned = progress.evaluate_observation(
            now=3600, started_at=0, planned_seconds=36000)
        self.assertTrue(planned["checkpoint_due"])
        self.assertEqual(planned["next_checkpoint_at"], 9000)

    def test_ami_thirteen_rows_keep_independent_clocks_and_metric_sources(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            artifact = base / "artifact"
            artifact.mkdir()
            runtime = base / "runtime"
            def state_path(_run, _registry, row_key):
                runtime.mkdir(exist_ok=True)
                return runtime / (str(row_key) + ".json")
            rows = []
            with mock.patch.object(progress, "_observation_state_path", side_effect=state_path):
                for index in range(13):
                    output = base / f"row-{index:02d}"
                    (output / "logs").mkdir(parents=True)
                    (output / "logs" / "epochs.jsonl").write_text(
                        json.dumps({"epoch": 1, "split": "valid",
                                    "losses": {"L_se": -10.0 + index}}) + "\n")
                    started = index * 37
                    run = {"run_id": "ami-13", "route_id": "ami-route", "node": "train",
                           "artifact_root": str(artifact), "started_at": started}
                    result = progress.observe_experiment(run, base / "registry.json",
                        started + 7200, root=str(output), row_key=f"arm-{index:02d}",
                        started_at=started)
                    rows.append(result["observation"])
            self.assertTrue(all(item["checkpoint_due"] for item in rows))
            self.assertEqual([item["started_at"] for item in rows], [index * 37 for index in range(13)])
            record = progress.read_public_run_record(artifact, "ami-13")
            self.assertEqual({row["row_id"] for row in record["rows"]},
                             {f"arm-{index:02d}" for index in range(13)})
            self.assertEqual(len(record["metrics"]), 13)

    def test_dataset_nine_epoch_json_runs_identify_five_eta_over_plan(self):
        outcomes = []
        for index in range(9):
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                (root / "valid-epoch-0003.json").write_text(json.dumps({
                    "epoch": 3, "losses": {"L_se": -8.77, "SISNRi": 14.62}, "seconds": 848.9}))
                (root / "progress.json").write_text(
                    '{"reached_epoch":3,"total_epochs":100,"best_updated":true}')
                decoded = metric_sources.read_sources(root)
                progress_value = {"completed": decoded["progress"]["reached_epoch"],
                                  "total": decoded["progress"]["total_epochs"],
                                  "unit": "epoch", "age_s": 0}
                increment = 1 if index < 5 else 5
                previous = {"completed": 3 - increment, "total": 100, "unit": "epoch"}
                result = progress.evaluate_observation(now=300, started_at=0,
                    planned_seconds=4 * 3600, progress=progress_value,
                    previous_progress=previous, previous_progress_at=60,
                    samples=decoded["samples"])
                outcomes.append(result)
                self.assertEqual(decoded["sources"][0]["format"], "epoch-json-files")
                self.assertEqual(decoded["progress"]["total_epochs"], 100)
        self.assertEqual(sum(any(item["kind"] == "eta-over-plan" for item in row["attention"])
                             for row in outcomes), 5)

    def test_optional_observation_keys_criteria_and_time_budget_are_not_required(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            artifact = root / "artifact"
            artifact.mkdir()
            output = root / "run"
            (output / "logs").mkdir(parents=True)
            (output / "logs" / "epochs.jsonl").write_text(
                '{"epoch":1,"split":"valid","losses":{"L_se":-8.0,"SISNRi":12.0}}\n')
            state = root / "runtime" / "state.json"
            state.parent.mkdir()
            run = {"run_id": "optional-run", "started_at": 0,
                   "artifact_root": str(artifact), "route_id": "route-optional",
                   "observation": {"keys": {"valid": ["SISNRi"]},
                       "decision_metric": {"key": "SISNRi", "direction": "max"},
                       "proxy": {"key": "L_se", "direction": "min"},
                       "time_budget": {"seconds": 14400}, "comparable_group": "ami"}}
            with mock.patch.object(progress, "_observation_state_path", return_value=state):
                result = progress.observe_experiment(run, root / "registry.json", 60,
                    root=str(output), row_key="row-a")
            record = progress.read_public_run_record(artifact, "optional-run")
            self.assertEqual(record["planned_seconds"], 14400)
            self.assertEqual(record["decision_metric"], {"key": "SISNRi", "direction": "max"})
            self.assertEqual(record["proxy"], {"key": "L_se", "direction": "min"})
            self.assertEqual(record["comparable_group"], "ami")
            self.assertEqual(record["metrics"][0]["keys"], ["SISNRi"])
            self.assertEqual(result["observation"]["summary"]["metric"], "SISNRi")

    def test_a_declared_metric_keeps_the_name_its_event_file_has(self):
        names = ["LR", "Loss", "Loss/train", "Loss/valid", "SISNRi", "SISNRi/valid"]
        _, kept = progress._apply_declared_metric_keys(
            {"observation": {"keys": {"valid": ["SISNRi"]}}}, [], [{"format": "tfevents", "path": "x", "keys": names}])
        self.assertEqual(kept[0]["keys"], ["SISNRi", "SISNRi/valid"])

    def test_valid_l_se_worsening_uses_distinct_epoch_transitions(self):
        samples = [{"epoch": epoch, "split": "valid", "metrics": {"L_se": value}}
                   for epoch, value in enumerate((-10.0, -9.0, -8.0, -7.0), 1)]
        result = progress.evaluate_observation(now=600, started_at=0, samples=samples)
        self.assertEqual(result["summary"]["direction"], "min")
        self.assertEqual(result["summary"]["worsening_transitions"], 3)
        self.assertEqual(result["summary"]["trend"], "악화")
        self.assertEqual(result["attention"][0]["kind"], "validation-worsening")
        replayed = progress.metric_summary(samples + [samples[-1]])
        self.assertEqual(replayed["worsening_transitions"], 3)

    def test_finite_loss_divergence_and_baseline_delta_are_reported(self):
        samples = [{"epoch": 1, "split": "valid", "metrics": {"loss": -1.0}},
                   {"epoch": 2, "split": "valid", "metrics": {"loss": 100.0}}]
        result = progress.evaluate_observation(now=100, started_at=0, samples=samples,
                                               baseline=0.5)
        self.assertIn("metric-divergence", {item["kind"] for item in result["attention"]})
        self.assertEqual(result["summary"]["baseline_delta"], 99.5)

    def test_long_run_and_source_paths_use_bounded_notice_parts(self):
        record_path = "/nas/" + "run-directory-" * 70 + "/resource-runs/run-long.json"
        source_path = "/nas/" + "epoch-output-" * 70 + "/valid-epoch-0001.json"
        text_parts = progress._notice_texts(
            {"run_id": "long-run", "row_id": "arm-01"}, "final",
            {"summary": {"metric": "L_se", "latest": {"epoch": 1, "value": -8.7},
                          "best": {"epoch": 1, "value": -8.7}, "trend": "판정 불가"},
             "elapsed_seconds": 7200, "planned_seconds": None, "attention": []},
            record_path, [{"format": "epoch-json-files", "path": [source_path], "keys": ["L_se"]}])
        self.assertGreater(len(text_parts), 1)
        self.assertTrue(all(len(part) <= 600 for part in text_parts))
        joined = "".join(part.partition(": ")[2] if part.startswith("part ") else part
                         for part in text_parts)
        self.assertIn("resource-runs/run-long.json", joined)
        self.assertIn("valid-epoch-0001.json", joined)

    def test_early_counter_eta_and_elapsed_fallback_boundaries(self):
        early = progress.evaluate_observation(
            now=300, started_at=0, progress={"completed": 3, "total": 1000, "unit": "item"},
            previous_progress={"completed": 2, "total": 1000, "unit": "item"},
            previous_progress_at=60)
        # One increase seen: the step is unlearned, so the look-to-look fallback
        # rate must not raise eta-over-six-hours (its estimate swings with the
        # poll/step alignment); the estimate itself still displays.
        self.assertFalse(early["early_eta_attention"])
        self.assertEqual(early["attention"], [])
        self.assertIsNotNone(early["predicted_total_seconds"])
        learned = progress.evaluate_observation(
            now=300, started_at=0, progress={"completed": 3, "total": 1000, "unit": "item"},
            previous_progress={"completed": 2, "total": 1000, "unit": "item"},
            previous_progress_at=60, step_seconds=240)
        self.assertTrue(learned["early_eta_attention"])
        self.assertEqual(learned["attention"][0]["kind"], "eta-over-six-hours")
        exact = progress.evaluate_observation(now=21600, started_at=0)
        over = progress.evaluate_observation(now=21601, started_at=0)
        self.assertFalse(exact["attention"])
        self.assertEqual(over["attention"][0]["kind"], "elapsed-over-six-hours")
        planned = progress.evaluate_observation(now=601, started_at=0, planned_seconds=400)
        self.assertEqual(planned["attention"][0]["kind"], "elapsed-over-plan")
        stale = progress.evaluate_observation(
            now=300, started_at=0,
            progress={"completed": 3, "total": 1000, "unit": "item", "age_s": 601},
            previous_progress={"completed": 2, "total": 1000, "unit": "item"},
            previous_progress_at=60)
        self.assertIsNone(stale["rate_per_second"])
        self.assertFalse(stale["early_eta_attention"])
        reset = progress.evaluate_observation(
            now=300, started_at=0,
            progress={"completed": 3, "total": 999, "unit": "item"},
            previous_progress={"completed": 2, "total": 1000, "unit": "item"},
            previous_progress_at=60)
        self.assertIsNone(reset["rate_per_second"])

    def test_unlearned_step_poll_alignment_never_raises_six_hours(self):
        # The 11-30 review's reproductions: a 26s step read every 50s (and a 35s
        # step every 60s) sees a delta of 1 or 2 between looks, so the fallback
        # estimate doubles or halves on alignment alone. Before the step is
        # learned (two increases) neither reading may raise eta-over-six-hours.
        for step, poll, total in ((26, 50, 800), (35, 60, 600)):
            for delta in (1, 2):
                seen = progress.evaluate_observation(
                    now=poll, started_at=0,
                    progress={"completed": delta, "total": total, "unit": "epoch"},
                    previous_progress={"completed": 0, "total": total, "unit": "epoch"},
                    previous_progress_at=0)
                self.assertNotIn("eta-over-six-hours",
                                 [row["kind"] for row in seen["attention"]], (step, poll, delta))
                self.assertFalse(seen["early_eta_attention"], (step, poll, delta))
            # Once learned, the same run's true total is honestly under six hours.
            learned = progress.evaluate_observation(
                now=poll, started_at=0, step_seconds=step,
                progress={"completed": 2, "total": total, "unit": "epoch"})
            self.assertEqual(learned["attention"], [], (step, poll))
            self.assertLess(learned["predicted_total_seconds"], 21600, (step, poll))
        # A genuinely over-six-hours run still raises once its step is learned.
        over = progress.evaluate_observation(
            now=52, started_at=0, step_seconds=26,
            progress={"completed": 3, "total": 1000, "unit": "epoch"})
        self.assertEqual([row["kind"] for row in over["attention"]], ["eta-over-six-hours"])
        self.assertTrue(over["early_eta_attention"])

    def test_a_skipped_metric_round_keeps_the_last_progress_and_its_read_time(self):
        # A full look that does not read the metric files this time (here: the
        # status changed inside the minute, so the claim-only cache is bypassed)
        # keeps showing the last read progress and when it was read, without
        # feeding it to the tracker as a new sample or raising ETA attention.
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            artifact = base / "artifacts"
            artifact.mkdir()
            state = base / "state.json"
            run = {"run_id": "carry-run", "started_at": 0, "artifact_root": str(artifact)}
            with mock.patch.object(progress, "_observation_state_path", return_value=state):
                def look(now, completed, status):
                    kwargs = {"row_key": "run", "started_at": 0, "status": status,
                              "notify_events": False}
                    if completed is not None:
                        kwargs["progress"] = {"completed": completed, "total": 1000,
                                              "unit": "epoch", "updated_at": now}
                    return progress.observe_experiment(run, base / "registry.json", now, **kwargs)
                look(1000, 5, "running")
                look(1060, 6, "running")
                third = look(1120, 7, "running")
                self.assertEqual(third["observation"]["reached"], 7)
                skipped = look(1140, None, "working")
            observation = skipped["observation"]
            self.assertEqual(observation["reached"], 7)
            self.assertEqual(observation["total"], 1000)
            self.assertEqual(observation["source_updated_at"], 1120)
            # The six-hour attention already standing at the last real read is
            # kept verbatim on the carried round, not dropped or re-raised.
            self.assertEqual([row["kind"] for row in observation["attention"]
                              if row["kind"].startswith("eta-")], ["eta-over-six-hours"])
            saved = progress._read_observation_state(state)
            self.assertEqual(saved["progress_sample"]["completed"], 7)
            self.assertEqual(saved["progress_tracker"]["last_sample_at"], 1120)

    def test_a_declared_total_completes_an_epoch_count_and_leaves_the_stop_comparison_alone(self):
        # Epochs of 100 minutes with no total of their own; 50 is declared during the third one. The two
        # runs are replayed minute by minute, through the fourth increase and three hours without one.
        minute, step = 60, 100 * 60
        rises = [step * number for number in range(1, 5)]
        declared_at = 2 * step + 40 * minute
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)

            def replay(name, declare):
                (base / name).mkdir()
                run = {"run_id": "long", "started_at": 0, "artifact_root": str(base / name)}
                state, looks, told, seen = base / f"{name}.json", [], [], set()
                with mock.patch.object(progress, "_observation_state_path", return_value=state):
                    for now in range(minute, rises[-1] + 3 * 3600, minute):
                        if declare and now >= declared_at:
                            run["total_epochs"] = 50
                        completed = 41 + sum(at <= now for at in rises)
                        result = progress.observe_experiment(
                            run, base / "registry.json", now, row_key="run", started_at=0, status="running",
                            progress={"completed": completed, "unit": "epoch",
                                      "updated_at": max([at for at in (0, *rises) if at <= now])})
                        saved = progress._read_observation_state(state)
                        tracker = dict(saved["progress_tracker"])
                        tracker.pop("active_episode_id")
                        stop = dict(saved["observation"]["stagnation"])
                        stop.pop("episode_id", None)
                        looks.append((now, tracker, stop, result["observation"]))
                        for event in saved["outbox"]:
                            if event["key"] not in seen:
                                seen.add(event["key"])
                                told.append((now, event["kind"], event["text"]))
                record = progress.read_public_run_record(base / name, "long")
                return looks, told, record

            bare, bare_told, bare_record = replay("bare", False)
            with_total, total_told, record = replay("declared", True)
            self.assertEqual([(now, tracker, stop) for now, tracker, stop, _ in with_total],
                             [(now, tracker, stop) for now, tracker, stop, _ in bare])
            self.assertLessEqual(len(total_told), len(bare_told) + 1)
            before = [row for row in total_told if row[0] < declared_at]
            self.assertEqual([row[:2] for row in before], [row[:2] for row in bare_told if row[0] < declared_at])
            first = next(look for now, _, _, look in with_total if now == declared_at)
            # The step learned before the total was written gives the time left at once.
            self.assertEqual((first["reached"], first["total"], first["eta_seconds"]), (43, 50, 9 * step - declared_at))
            self.assertEqual((bare[-1][3]["total"], bare[-1][3]["eta_seconds"]), (None, None))
            self.assertEqual((record["progress"]["reached"], record["progress"]["total"]), (45, 50))
            self.assertEqual(record["eta"], 4 * step)     # three hours without an increase: one epoch of them counts
            # A catalog that links the run by its row reads the row entry.
            self.assertEqual(record["rows"][0]["progress"], {"reached": 45, "total": 50, "unit": "epoch"})
            self.assertNotIn("progress", bare_record["rows"][0])
            self.assertEqual((bare_record["progress"]["total"], bare_record["eta"]), (None, None))
            self.assertTrue(any("45/50" in text for _, _, text in total_told))

    def test_a_declared_total_is_not_put_on_another_unit_its_own_total_or_a_passed_count(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            cases = {"scorings": ({"completed": 5, "unit": "epochs and scorings"}, None),
                     "own": ({"completed": 5, "total": 40, "unit": "epoch"}, 40),
                     "passed": ({"completed": 51, "unit": "epoch"}, None),
                     "reached": ({"completed": 50, "unit": "epoch"}, 50)}
            for name, (value, total) in cases.items():
                with self.subTest(name=name), mock.patch.object(
                        progress, "_observation_state_path", return_value=base / f"{name}.json"):
                    result = progress.observe_experiment(
                        {"run_id": name, "started_at": 0, "total_epochs": 50}, base / "registry.json", 100,
                        progress=value, notify_events=False)
                    self.assertEqual(result["observation"]["total"], total)

    def test_a_carried_round_keeps_a_standing_eta_attention(self):
        # A real read raised eta-over-plan; the carried round after it keeps
        # that item in the observation and the public record (no flicker), and
        # the next real read still shows it.
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            artifact = base / "artifacts"
            artifact.mkdir()
            state = base / "state.json"
            run = {"run_id": "eta-carry-run", "started_at": 0, "artifact_root": str(artifact)}
            with mock.patch.object(progress, "_observation_state_path", return_value=state):
                def look(now, completed, status):
                    kwargs = {"row_key": "run", "started_at": 0, "status": status,
                              "notify_events": False, "planned_seconds": 3600}
                    if completed is not None:
                        kwargs["progress"] = {"completed": completed, "total": 1000,
                                              "unit": "epoch", "updated_at": now}
                    return progress.observe_experiment(run, base / "registry.json", now, **kwargs)
                look(1000, 5, "running")
                real = look(1060, 6, "running")
                self.assertIn("eta-over-plan", [item["kind"] for item in real["observation"]["attention"]])
                carried = look(1080, None, "working")
                self.assertIn("eta-over-plan", [item["kind"] for item in carried["observation"]["attention"]])
                public = progress.read_public_run_record(artifact, "eta-carry-run")
                self.assertIn("eta-over-plan", [item["kind"] for item in public["last_checkpoint"]["rule_fired"]])
                again = look(1120, 7, "working")
                self.assertIn("eta-over-plan", [item["kind"] for item in again["observation"]["attention"]])

    def test_nan_rules_final_summary_and_atomic_public_record(self):
        samples = [{"epoch": 1, "split": "valid", "metrics": {"loss": float("nan")}},
                   {"epoch": 2, "split": "valid", "metrics": {"score": 0.2}}]
        result = progress.evaluate_observation(
            now=100, started_at=0, samples=samples,
            optional_rules=[{"metric": "score", "op": "lt", "threshold": 0.3}], final=True)
        self.assertTrue(result["checkpoint_due"])
        self.assertEqual({row["kind"] for row in result["attention"]},
                         {"nonfinite-metric", "declared-rule"})
        run = {"run_id": "run-observation-1", "route_id": "route-1", "node": "eval"}
        record = progress.public_run_record(run, status="running", observation=result,
                                            metrics=[{"format": "epoch-json-files",
                                                      "path": ["/nas/run/valid-epoch-0001.json"],
                                                      "keys": ["loss"]}])
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = progress.write_public_run_record(root, run["run_id"], record)
            self.assertEqual(path, root / "resource-runs" / "run-observation-1.json")
            self.assertEqual(progress.read_public_run_record(root, run["run_id"]), record)
            replacement = {**record, "status": "finished", "ended_at": 100}
            self.assertEqual(progress.write_public_run_record(root, run["run_id"], replacement), path)
            self.assertEqual(progress.read_public_run_record(root, run["run_id"])["status"], "finished")
            self.assertEqual(len(list(path.parent.glob("*.json"))), 1)
            self.assertFalse(list(path.parent.glob("*.tmp")))

    def test_resource_runner_json_command_matches_stable_public_record(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            artifact = root / "nas-artifacts"
            artifact.mkdir()
            run_id = "cli-run-1"
            run = {"run_id": run_id, "campaign_id": "campaign-a", "cycle_id": "cycle-a",
                   "route_id": "route-a", "node": "eval", "host": None,
                   "output_dir": None, "status": "running", "started_at": None}
            record = progress.public_run_record(run)
            record["metrics"] = [{"format": "epoch-json-files",
                                  "path": ["/nas/exp/valid-epoch-0001.json"],
                                  "keys": ["L_se"]}]
            path = progress.write_public_run_record(artifact, run_id, record)
            registry = root / "resource-runs.json"
            registry.write_text(json.dumps({"runs": {run_id: {
                "run_id": run_id, "artifact_root": str(artifact)}}}))
            command = [sys.executable, str(Path(__file__).with_name("resource-runner.py")),
                       "--registry", str(registry), "observation", "--run-id", run_id, "--json"]
            result = subprocess.run(command, capture_output=True, text=True, check=False,
                                    env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1", "TMPDIR": "/tmp"})
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(json.loads(result.stdout), progress.read_public_run_record(artifact, run_id))
            self.assertEqual(path, artifact / "resource-runs" / f"{run_id}.json")

    def test_config_output_root_requires_one_exact_hash_checked_directory(self):
        with tempfile.TemporaryDirectory() as tmp:
            project = Path(tmp)
            output = project / "out"
            output.mkdir()
            (project / "configs").mkdir()
            config = project / "configs" / "config.json"
            config.write_text(json.dumps({"output_dir": "out", "training": {}}))
            run = {"cwd": str(project), "command": ["python", "train.py", "--config", "configs/config.json"],
                   "config_sha256": hashlib.sha256(config.read_bytes()).hexdigest()}
            self.assertEqual(progress.discover_output_binding(run)[0], str(output))
            self.assertIsNone(progress.discover_output_binding({**run, "config_sha256": "0" * 64})[0])
            config.write_text(json.dumps({"output_dir": "out", "save_dir": "other"}))
            self.assertIsNone(progress.discover_output_binding({**run,
                "config_sha256": hashlib.sha256(config.read_bytes()).hexdigest()})[0])

    def test_remote_config_root_needs_an_explicit_path_namespace_map(self):
        with tempfile.TemporaryDirectory() as tmp:
            nas = Path(tmp) / "nas"
            project = nas / "project"
            (project / "configs").mkdir(parents=True)
            output = project / "out"
            output.mkdir()
            config = project / "configs" / "run.json"
            config.write_text(json.dumps({"output_dir": "/host-ns/project/out"}))
            run = {"cwd": "/host-ns/project", "run_root": "/host-ns/runs",
                   "path_namespace": {"/host-ns": str(nas)},
                   "command": ["python", "train.py", "--config", "configs/run.json"],
                   "config_sha256": hashlib.sha256(config.read_bytes()).hexdigest()}
            self.assertEqual(progress.discover_output_binding(run)[0], str(output))
            self.assertIsNone(progress.discover_output_binding({**run, "path_namespace": None})[0])

    def test_persisted_observation_keeps_nan_and_suppresses_duplicate_checkpoint(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            logs = root / "logs"
            logs.mkdir()
            (logs / "epochs.jsonl").write_text(
                '{"epoch":1,"split":"valid","losses":{"loss":NaN}}\n')
            artifact = root / "artifact"
            artifact.mkdir()
            state = root / "runtime" / "state.json"
            state.parent.mkdir()
            run = {"run_id": "persisted-run", "started_at": 0,
                   "artifact_root": str(artifact), "route_id": "route-a",
                   "node": "train", "status": "running"}
            with mock.patch.object(progress, "_observation_state_path", return_value=state):
                first = progress.observe_experiment(run, root / "registry.json", 7200,
                    root=str(root), row_key="arm-1", started_at=0)
                second = progress.observe_experiment(run, root / "registry.json", 7201,
                    root=str(root), row_key="arm-1", started_at=0)
                third = progress.observe_experiment(run, root / "registry.json", 7202,
                    root=str(root), row_key="arm-2", started_at=0)
            self.assertTrue(first["observation"]["checkpoint_due"])
            self.assertTrue(first["observation"]["attention"])
            self.assertFalse(second["observation"]["checkpoint_due"])
            self.assertNotEqual(
                progress._observation_state_path(run, root / "registry.json", "arm-1"),
                progress._observation_state_path(run, root / "registry.json", "arm-2"))
            self.assertTrue(state.exists())
            record = progress.read_public_run_record(artifact, "persisted-run")
            self.assertEqual(record["route_id"], "route-a")
            self.assertTrue(record["metrics"])

    def test_unknown_arm_birth_does_not_inherit_the_wrapper_clock(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            artifact = root / "artifact"
            artifact.mkdir()
            output = root / "run"
            (output / "logs").mkdir(parents=True)
            (output / "logs" / "epochs.jsonl").write_text(
                '{"epoch":1,"split":"valid","losses":{"L_se":-8.0}}\n')
            state = root / "runtime" / "state.json"
            state.parent.mkdir()
            run = {"run_id": "unknown-arm", "started_at": 0,
                   "artifact_root": str(artifact), "route_id": "route-a"}
            with mock.patch.object(progress, "_observation_state_path", return_value=state):
                observed = progress.observe_experiment(run, root / "registry.json", 7200,
                    root=str(output), row_key="arm-reused-label")
            self.assertIn("row-start-unknown", observed["warnings"])
            self.assertIsNone(observed["observation"]["elapsed_seconds"])
            record = progress.read_public_run_record(artifact, "unknown-arm")
            row, = record["rows"]
            self.assertIsNone(row["started_at"])
            self.assertEqual(row["clock_scope"], "unknown")

    def test_checkpoint_uses_existing_notice_queue_for_exact_owner_and_supervisor(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            artifact = root / "artifact"
            artifact.mkdir()
            state = root / "runtime" / "state.json"
            state.parent.mkdir()
            run = {"run_id": "fanout-run", "started_at": 0,
                   "artifact_root": str(artifact), "route_id": "route-a", "node": "eval",
                   "owner_wait": {"harness": "codex", "session_id": "owner-thread"},
                   "session": {"harness": "claude", "id": "worker-session"}}
            with mock.patch.object(progress, "_observation_state_path", return_value=state), \
                    mock.patch("session_notice.notify", return_value={"state": "pending"}) as notify:
                first = progress.observe_experiment(run, root / "registry.json", 7200)
                first_keys = [call.kwargs["key"] for call in notify.call_args_list]
                notify.reset_mock()
                second = progress.observe_experiment(run, root / "registry.json", 7261)
                second_keys = [call.kwargs["key"] for call in notify.call_args_list]
            self.assertEqual(len(first["delivery"][0]["recipients"]), 2)
            self.assertEqual(len(first_keys), 2)
            self.assertEqual(first_keys, second_keys)
            self.assertTrue(all(call.kwargs["text"].find("record=") >= 0
                                for call in notify.call_args_list))

    def test_checkpoint_notice_records_are_bound_to_both_exact_sessions(self):
        import dispatch_session_sweep as sweep
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            artifact = root / "artifact"
            artifact.mkdir()
            jobs = root / "jobs.log"
            jobs.write_text("")
            run = {"run_id": "carrier-run", "started_at": 0,
                   "artifact_root": str(artifact), "route_id": "route-a", "node": "eval",
                   "jobs": str(jobs),
                   "owner_wait": {"harness": "codex", "session_id": "owner-thread"},
                   "session": {"harness": "claude", "id": "worker-session"}}
            state = root / "runtime" / "state.json"
            state.parent.mkdir()
            with mock.patch.object(progress, "_observation_state_path", return_value=state):
                result = progress.observe_experiment(run, root / "registry.json", 7200)
                progress.observe_experiment(run, root / "registry.json", 7261)
            self.assertEqual({tuple((item["harness"], item["state"]))
                              for item in result["delivery"][0]["recipients"]},
                             {("codex", "pending"), ("claude", "pending")})
            for harness, carrier, session_id in (
                    ("codex", "codex-native-queue", "owner-thread"),
                    ("claude", "claude-parent-runtime", "worker-session")):
                records, _ = sweep.addressed_records(root, carrier, session_id)
                self.assertEqual(len(records), 1)
                receipt = records[0]["receipt"]
                self.assertIn("run=carrier-run", receipt["text"])
                self.assertIn("record=" + str(artifact / "resource-runs" / "carrier-run.json"),
                              receipt["text"])

    def test_notice_targets_keep_the_start_binding_and_exact_supervisor_parent_row(self):
        import dispatch_contract
        import dispatch_resource_wait
        with tempfile.TemporaryDirectory() as tmp:
            jobs = Path(tmp) / "jobs.log"
            meta = ",".join(("attempt_schema_version=2", "attempt_id=att-owner",
                "dispatch_depth=1", "worker_type=owner", "harness=codex",
                "parent_sid=sid-supervisor", "parent_completion_delivery=claude-parent-runtime"))
            stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
            jobs.write_text("\t".join((stamp, "open", "/repo", "/wt", "owner", meta)) + "\n")
            state = dispatch_contract.dispatch_state_root(jobs) / "supervisor-state" / "att-owner.json"
            state.parent.mkdir(parents=True)
            dispatch_resource_wait._write(state, "att-owner", set(),
                {"session_id": "sid-owner", "delivered": [], "outbox": None}, "running-turn")
            run = {"jobs": str(jobs), "parent_attempt_id": "att-owner",
                   "owner_wait": {"parent_attempt_id": "att-owner", "session_id": "sid-owner"},
                   "session": {"harness": "codex", "id": "sid-owner"}}
            targets = progress._notice_targets(run)
            by_session = {item["session_id"]: item for item in targets}
            self.assertEqual(len(targets), 2, "owner and supervisor sessions are deduplicated")
            self.assertEqual(by_session["sid-owner"], {
                "harness": "codex", "session_id": "sid-owner",
                "lineage": {"kind": "owner-session", "attempt_id": "att-owner",
                            "harness": "codex", "session_id": "sid-owner"}})
            self.assertEqual(by_session["sid-supervisor"], {
                "harness": "claude", "session_id": "sid-supervisor",
                "lineage": {"kind": "attempt-parent", "attempt_id": "att-owner",
                            "harness": "claude", "session_id": "sid-supervisor"}})
            from peer_obligations import _ordinary_notice_target
            self.assertEqual(_ordinary_notice_target({"jobs": str(jobs),
                "storage_recipient": "sid-owner", "lineage": by_session["sid-owner"]["lineage"]},
                "codex-native-queue"), ("codex", "sid-owner", "sid-owner"))
            self.assertEqual(_ordinary_notice_target({"jobs": str(jobs),
                "storage_recipient": "sid-supervisor",
                "lineage": by_session["sid-supervisor"]["lineage"]},
                "claude-parent-runtime"), ("claude", "sid-supervisor", "sid-supervisor"))

    def test_provenance_notice_follows_the_seat_successor_across_harnesses(self):
        """The real ledger reader preserves provenance across a harness handoff."""
        import dispatch_seat_handover as handover
        import session_tidy as tidy
        from peer_obligations import _ordinary_notice_target
        with tempfile.TemporaryDirectory() as temporary, patch_split(tidy, "state_root", return_value=Path(temporary)):
            identity = {"jobs": str(Path(temporary) / "jobs.log"), "storage_recipient": "sid-codex",
                        "lineage": {"kind": "provenance", "harness": "codex", "session_id": "sid-codex"}}
            self.assertEqual(handover.session_successor("sid-codex"), ("", ""))
            self.assertEqual(_ordinary_notice_target(identity, "codex-native-queue"),
                             ("codex", "sid-codex", "sid-codex"))
            for row in ({"event": "handover", "from": {"harness": "codex", "sid": "sid-codex"},
                         "sid": "sid-claude", "harness": "claude", "source": "retire", "bindings": [], "ts": 10.0},
                        {"event": "handover", "from": "sid-claude", "sid": "sid-claude-2",
                         "harness": "claude", "source": "clear", "bindings": [], "ts": 20.0}):
                tidy._append_ledger_entry(tidy.Seat("pane", row["sid"]), row)
            self.assertEqual(handover.session_successor("sid-codex"), ("sid-claude-2", "claude"))
            self.assertEqual(_ordinary_notice_target(identity, "codex-native-queue"),
                             ("claude", "sid-claude-2", "sid-codex"))
            with mock.patch.object(handover, "_readable_lineage_signature", side_effect=OSError("ledger")):
                self.assertIsNone(_ordinary_notice_target(identity, "codex-native-queue"))
    def test_notice_text_survives_a_missing_catalog(self):
        run = {"run_id": "r1", "status": "succeeded", "exit_code": 0}
        observation = {"summary": {"metric": "loss", "trend": "개선"}, "elapsed_seconds": 60}
        with mock.patch("importlib.util.spec_from_file_location", side_effect=FileNotFoundError("gone")):
            text = "; ".join(progress._notice_texts(run, "final", observation, None, []))
        self.assertIn("status=succeeded; exit=0; latest=no metrics; best=no metrics; trend=improving", text)
        self.assertIn("actual=1m; plan=unknown duration", text)

    @mock.patch.dict(os.environ, {"FLEET_NOW_LANG": "Korean"})   # Korean notice words
    def test_a_run_with_nothing_declared_says_so_in_one_phrase(self):
        # Observation 3: "마지막 지표 없음; 최고 지표 없음; 추세 판정 불가; ETA 미상; source metrics
        # unavailable" said one thing five times. Nothing declared is said once.
        run = {"run_id": "r1", "status": "succeeded", "exit_code": 0}
        bare = {"summary": {}, "elapsed_seconds": 3720, "planned_seconds": None}
        final = "; ".join(progress._notice_texts(run, "final", {**bare, "undeclared": "not-declared"}, None, []))
        self.assertIn("상태=succeeded; 종료 코드=0; 실제=1h02m; 진행 파일 선언 없음", final)
        checkpoint = "; ".join(progress._notice_texts(run, "checkpoint", {**bare, "undeclared": "not-declared"},
                                                      None, []))
        self.assertIn("경과 1h02m; 진행 파일 선언 없음", checkpoint)
        unmapped = "; ".join(progress._notice_texts(run, "checkpoint", {**bare, "undeclared": "remote-unmapped"},
                                                    None, []))
        self.assertIn("선언한 진행 폴더 — 여기서 안 보임", unmapped)
        for text in (final, checkpoint, unmapped):
            self.assertNotIn("지표 없음", text)
            self.assertNotIn("판정 불가", text)
            self.assertNotIn("ETA", text)
            self.assertNotIn("지표 출처 없음", text)
        # A declared folder that has not produced anything yet keeps the full form.
        declared = "; ".join(progress._notice_texts(run, "final", {**bare, "undeclared": None}, None, []))
        self.assertIn("마지막=지표 없음", declared)

    def test_the_next_action_of_a_no_source_notice_is_added_only_while_it_stays_one_part(self):
        run = {"run_id": "r1", "status": "running"}
        observation = {"summary": {}, "elapsed_seconds": 3720, "planned_seconds": None, "undeclared": None}
        for lang, word in (("Korean", "tensorboard/ 바로 아래 이벤트 파일"),
                           ("English", "event file directly under tensorboard/")):
            with mock.patch.dict(os.environ, {"FLEET_NOW_LANG": lang}):
                roomy = progress._notice_texts(run, "checkpoint", observation, None, [])
                self.assertEqual(len(roomy), 1)
                self.assertIn(word, roomy[0])
                self.assertIn("logs/epochs.jsonl", roomy[0])
                self.assertIn("valid-epoch-NNNN.json", roomy[0])
                real = progress._ui_translator()
                old = lambda key, **kw: "" if key == "resource.source_unavailable_next" else real(key, **kw)
                added = skipped = 0
                for size in range(0, 700, 7):   # the record path takes the room, edge to edge
                    now = progress._notice_texts(run, "checkpoint", observation, "r" * size, [])
                    with mock.patch.object(progress, "_ui_translator", return_value=old):
                        before = progress._notice_texts(run, "checkpoint", observation, "r" * size, [])
                    self.assertEqual(len(now), len(before), size)   # never one more part than the short phrase
                    if len(now) == 1:
                        added += word in now[0]
                        skipped += word not in now[0]
                self.assertTrue(added and skipped, (added, skipped))

    @mock.patch.dict(os.environ, {"FLEET_NOW_LANG": "Korean"})
    def test_a_declared_run_carries_its_step_loss_and_the_time_since_its_last_update(self):
        run = {"run_id": "r1", "status": "running"}
        observation = {"summary": {"metric": "loss", "latest": {"value": 0.42, "epoch": 12},
                                   "latest_metrics": {"loss": {"value": 0.42, "epoch": 12}},
                                   "best": {"value": 0.40, "epoch": 11}, "trend": "개선"},
                       "reached": 12, "total": 60, "unit": "epoch", "at": 10_000.0,
                       "source_updated_at": 10_000.0 - 1500, "elapsed_seconds": 7200}
        text = "; ".join(progress._notice_texts(run, "checkpoint", observation, None,
                                                [{"format": "jsonl", "path": "/o/log.jsonl"}]))
        self.assertIn("최근=loss=0.42@12", text)
        self.assertIn("진행 12/60 epoch", text)
        self.assertIn("마지막 갱신 25m 전", text)
        self.assertIn("출처 jsonl=/o/log.jsonl", text)

    def test_the_last_update_is_the_newest_source_change_this_observer_saw(self):
        samples = [{"source_updated_at": 100.0}, {"source_updated_at": 400.0}, {"epoch": 3}]
        self.assertEqual(progress._latest_source_update(samples, None, 1000), 400.0)
        self.assertEqual(progress._latest_source_update(samples, {"age_s": 30}, 1000), 970.0)
        self.assertIsNone(progress._latest_source_update([], None, 1000))
        self.assertEqual(progress._latest_source_update([{"source_updated_at": 5000.0}], None, 1000), None)

    def test_a_launch_without_a_declared_folder_gets_one_note_and_is_never_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            cwd = Path(tmp)
            (cwd / "cfg.json").write_text(json.dumps({"output_dir": "out/run-1"}))
            bare = {"command": ["python", "train.py"], "cwd": str(cwd)}
            self.assertIn("--output-dir", progress.declaration_note(bare))
            for declared in ({**bare, "command": ["python", "train.py", "--config", "./cfg.json"]},
                             {**bare, "output_dir": "/somewhere"},
                             {**bare, "observation": {"source_bindings": [{"path": "/c.json"}]}}):
                with self.subTest(declared=declared):
                    self.assertIsNone(progress.declaration_note(declared))
            with mock.patch.object(progress, "discover_output_binding", side_effect=RuntimeError("x")):
                self.assertIsNone(progress.declaration_note(bare))

    @mock.patch.dict(os.environ, {"FLEET_NOW_LANG": "Korean"})
    def test_a_declared_progress_file_is_a_declaration_however_old_its_value(self):
        # RV-PR1619-1114 required fix 3: a readable progress file 25 minutes old was told
        # "진행 파일 선언 없음". Declared is not the same as fresh: the old value and its age are shown.
        with tempfile.TemporaryDirectory() as tmp:
            base, now = Path(tmp), 1_800_000_000.0
            counter = base / "counter.json"
            run = {"run_id": "counter-run", "node": "train", "status": "running",
                   "progress_file": str(counter), "started_at": now - 3600}
            counter.write_text(json.dumps({"schema_version": 1, "run_id": "counter-run", "node": "train",
                                           "updated_at": now - 1500, "completed": 12, "total": 60,
                                           "unit": "epoch"}))
            read = progress.read_progress(run, now)
            self.assertEqual((read["completed"], read["age_s"]), (12, 1500.0))
            self.assertIsNone(progress.declaration_note(run))
            with mock.patch.object(progress, "_observation_state_path", return_value=base / "state.json"):
                result = progress.observe_experiment(run, base / "registry.json", now, progress=read,
                                                     alive=True, status="running", notify_events=False)
            observation = result["observation"]
            self.assertIsNone(observation["undeclared"])
            self.assertEqual((observation["reached"], observation["total"], observation["unit"]), (12, 60, "epoch"))
            self.assertIsNone(observation["rate_per_second"])            # an old value gives no rate or ETA
            text = "; ".join(progress._notice_texts(run, "checkpoint", observation, None, result["metrics"]))
            self.assertIn("진행 12/60 epoch", text)
            self.assertIn("마지막 갱신 25m 전", text)
            self.assertNotIn("선언 없음", text)
            self.assertNotIn("stagnation=unknown", text)
            # Nothing declared at all is still said in one phrase.
            bare = {"run_id": "bare-run", "status": "running", "started_at": now - 3600}
            with mock.patch.object(progress, "_observation_state_path", return_value=base / "bare.json"):
                nothing = progress.observe_experiment(bare, base / "registry.json", now, alive=True,
                                                      status="running", notify_events=False)
            self.assertEqual(nothing["observation"]["undeclared"], "not-declared")
            self.assertIn("진행 파일 선언 없음", "; ".join(progress._notice_texts(
                bare, "checkpoint", nothing["observation"], None, nothing["metrics"])))

    @mock.patch.dict(os.environ, {"FLEET_NOW_LANG": "Korean"})
    def test_a_progress_file_the_run_names_is_declared_before_it_is_there_or_readable(self):
        # RV-PR1619-R2-1114 required fix 2: the launch note counted a named progress file as a
        # declaration, the run's notices only after a first successful read. One judgment now.
        # The place the runner gives every run (log + ".progress.json") stays no declaration.
        not_visible = "선언한 진행 파일 — 여기서 안 보임"   # a file was declared: say file
        with tempfile.TemporaryDirectory() as tmp:
            base, now = Path(tmp), 1_800_000_000.0

            def told(run, name, read=None, at=now):
                with mock.patch.object(progress, "_observation_state_path", return_value=base / f"{name}.json"):
                    result = progress.observe_experiment(run, base / "registry.json", at, progress=read,
                                                         alive=True, status="running", notify_events=False)
                observation = result["observation"]
                return observation, "; ".join(progress._notice_texts(
                    run, "checkpoint", observation, None, result["metrics"]))

            def declared(name, **extra):
                return {"run_id": f"{name}-run", "node": "train", "status": "running",
                        "started_at": now - 3600, "progress_file": str(base / f"{name}.progress.json"), **extra}

            # Named, not there yet.
            run = declared("missing")
            self.assertIsNone(progress.declaration_note(run))
            observation, text = told(run, "missing")
            self.assertEqual(observation["undeclared"], "declared-unresolved")
            self.assertIn(not_visible, text)
            self.assertNotIn("진행 파일 선언 없음", text)
            # Named, broken from the first read.
            run = declared("broken")
            Path(run["progress_file"]).write_text("{not json")
            observation, text = told(run, "broken", progress.read_progress(run, now))
            self.assertEqual(observation["undeclared"], "declared-unresolved")
            self.assertIn(not_visible, text)
            self.assertNotIn("진행 파일 선언 없음", text)
            # Named, not there at first, written later: the value and its age.
            run = declared("later")
            self.assertEqual(told(run, "later")[0]["undeclared"], "declared-unresolved")
            Path(run["progress_file"]).write_text(json.dumps({
                "schema_version": 1, "run_id": run["run_id"], "node": "train",
                "updated_at": now + 540, "completed": 12, "total": 60, "unit": "epoch"}))
            observation, text = told(run, "later", progress.read_progress(run, now + 600), now + 600)
            self.assertIsNone(observation["undeclared"])
            self.assertIn("진행 12/60 epoch", text)
            self.assertIn("마지막 갱신", text)
            self.assertNotIn(not_visible, text)
            self.assertNotIn("진행 파일 선언 없음", text)
            # Read, then broken: it stays a declaration (the tracked source is simply not vouched for).
            run = declared("lost")
            Path(run["progress_file"]).write_text(json.dumps({
                "schema_version": 1, "run_id": run["run_id"], "node": "train",
                "updated_at": now, "completed": 12, "total": 60, "unit": "epoch"}))
            told(run, "lost", progress.read_progress(run, now))
            Path(run["progress_file"]).write_text("{not json")
            observation, text = told(run, "lost", progress.read_progress(run, now + 1500), now + 1500)
            self.assertIsNone(observation["undeclared"])
            self.assertEqual(observation["stagnation"], {"state": "unknown"})
            self.assertNotIn(not_visible, text)
            self.assertNotIn("진행 파일 선언 없음", text)
            # Only the runner's own place, never written, and nothing at all: still no declaration.
            log = str(base / "run.log")
            for name, run in (("default", {"run_id": "default-run", "status": "running", "log": log,
                                           "progress_file": log + ".progress.json", "started_at": now - 3600}),
                              ("nothing", {"run_id": "nothing-run", "status": "running",
                                           "started_at": now - 3600})):
                observation, text = told(run, name)
                self.assertEqual(observation["undeclared"], "not-declared")
                self.assertIn("진행 파일 선언 없음", text)
                self.assertNotIn(not_visible, text)

    def test_a_declared_file_and_a_declared_folder_are_named_by_their_own_word(self):
        # RV-PR1619-R3-1114: a declared progress FILE not there yet was told "folder not visible".
        bare = {"summary": {}, "elapsed_seconds": 60, "planned_seconds": None, "undeclared": "declared-unresolved"}
        for lang, file_text, folder_text in (
                ("Korean", "선언한 진행 파일 — 여기서 안 보임", "선언한 진행 폴더 — 여기서 안 보임"),
                ("English", "declared progress file not visible here", "declared progress folder not visible here")):
            with mock.patch.dict(os.environ, {"FLEET_NOW_LANG": lang}):
                for name, run, wanted, other in (
                        ("file", {"run_id": "r", "progress_file": "/data/mine/counter.json"}, file_text, folder_text),
                        ("folder", {"run_id": "r", "output_dir": "/data/out"}, folder_text, file_text),
                        ("both", {"run_id": "r", "output_dir": "/data/out",
                                  "progress_file": "/data/mine/counter.json"}, folder_text, file_text),
                        ("runner place", {"run_id": "r", "log": "/data/run.log",
                                          "progress_file": "/data/run.log.progress.json"}, folder_text, file_text)):
                    with self.subTest(lang=lang, run=name):
                        text = "; ".join(progress._notice_texts(run, "checkpoint", bare, None, []))
                        self.assertIn(wanted, text)
                        self.assertNotIn(other, text)

    def test_the_runners_own_progress_place_is_told_from_a_declaration_by_the_file_not_its_spelling(self):
        with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
            base = Path(tmp).resolve()
            (base / "real").mkdir()
            (base / "link").symlink_to(base / "real")
            log = base / "real" / "run.log"
            place = str(log) + ".progress.json"
            (base / "link-file.json").symlink_to(place)        # a link to the file itself
            Path(place).write_text("{}")
            os.link(place, base / "hard.json")
            other = base / "real" / "other.json"
            other.write_text("{}")
            relative = os.path.relpath(place, base / "work")
            (base / "work").mkdir()
            cases = (
                ("same string", {"log": str(log), "progress_file": place}, False),
                ("a dotted spelling", {"log": str(log), "progress_file": str(base / "real" / "." / "run.log.progress.json")}, False),
                ("through a linked folder", {"log": str(log), "progress_file": str(base / "link" / "run.log.progress.json")}, False),
                ("log through the link", {"log": str(base / "link" / "run.log"), "progress_file": place}, False),
                ("a link to the file", {"log": str(log), "progress_file": str(base / "link-file.json")}, False),
                ("a hard link", {"log": str(log), "progress_file": str(base / "hard.json")}, False),
                ("relative to the run's folder", {"log": str(log), "progress_file": relative,
                                                  "cwd": str(base / "work")}, False),
                ("relative log", {"log": os.path.relpath(log, base / "work"), "progress_file": place,
                                  "cwd": str(base / "work")}, False),
                ("another file", {"log": str(log), "progress_file": str(other)}, True),
                ("relative to nowhere", {"log": str(log), "progress_file": relative}, True),
            )
            for name, run, declared in cases:
                with self.subTest(case=name):
                    self.assertEqual(bool(progress._declared_progress_file(dict(run))), declared)
            # A run on another host: its paths are not this machine's disk, so only spelling counts.
            remote = {"log": str(log), "progress_file": str(base / "link" / "run.log.progress.json")}
            self.assertTrue(progress._declared_progress_file({**remote, "host_is_local": False}))
            self.assertTrue(progress._declared_progress_file({**remote, "path_namespace": {"/r": "/l"}}))
            self.assertIsNone(progress._declared_progress_file({**remote, "host_is_local": True}))

    @mock.patch.dict(os.environ, {"FLEET_NOW_LANG": "Korean"})
    def test_the_launch_note_and_the_notice_come_from_the_same_undeclared_result(self):
        # RV-PR1619-R3-1114: a run that writes progress at the runner's own place was told by the
        # launch note that its notices carry no step or epoch, while its notice showed 12/60.
        # The note speaks only when the notice's `undeclared` is set, and states facts, no prediction.
        with tempfile.TemporaryDirectory() as tmp:
            base, now = Path(tmp), 1_800_000_000.0
            log = str(base / "run.log")
            default = log + ".progress.json"
            run = {"run_id": "default-run", "node": "train", "status": "running", "log": log,
                   "progress_file": default, "started_at": now - 3600}

            def notice(name):
                with mock.patch.object(progress, "_observation_state_path", return_value=base / f"{name}.json"):
                    result = progress.observe_experiment(run, base / "registry.json", now,
                                                         progress=progress.read_progress(run, now),
                                                         alive=True, status="running", notify_events=False)
                return result["observation"], "; ".join(progress._notice_texts(
                    run, "checkpoint", result["observation"], None, result["metrics"]))

            # Launch time: the place is empty. One note, no claim, the place shown; the notice says so too.
            note = progress.declaration_note(run)
            self.assertIn(default, note)
            self.assertIn("--output-dir", note)
            self.assertNotIn("실리지 않습니다", note)
            self.assertEqual(note.count("\n"), 0)
            observation, text = notice("empty")
            self.assertEqual(observation["undeclared"], "not-declared")
            self.assertIn("진행 파일 선언 없음", text)
            with mock.patch.dict(os.environ, {"FLEET_NOW_LANG": "English"}):
                english = progress.declaration_note(run)
            self.assertIn(default, english)
            self.assertNotIn("carry no", english)
            # The workload writes 12/60 at that place afterwards: the notice carries it, and the note's
            # "or the run writes progress there" still holds. The note opens no file (a value written
            # earlier changes nothing in it: the same line).
            Path(default).write_text(json.dumps({"schema_version": 1, "run_id": "default-run", "node": "train",
                                                 "updated_at": now - 60, "completed": 12, "total": 60,
                                                 "unit": "epoch"}))
            self.assertEqual(progress.declaration_note(run), note)
            observation, text = notice("written")
            self.assertIsNone(observation["undeclared"])
            self.assertIn("진행 12/60 epoch", text)
            # A declaration (file or folder, there or not) gets no note either.
            for declared in ({**run, "progress_file": str(base / "other.json")},
                             {**run, "output_dir": str(base / "out")}):
                with self.subTest(declared=declared):
                    self.assertIsNone(progress.declaration_note(declared))

    def test_notice_words_follow_the_declared_language(self):
        run = {"run_id": "r1", "status": "succeeded", "exit_code": 0}
        observation = {"summary": {"metric": "loss", "latest": {"value": 0.5, "epoch": 3},
                                   "best": {"value": 0.4, "epoch": 2}, "trend": "악화",
                                   "baseline_delta": None},
                       "elapsed_seconds": 3720, "planned_seconds": None,
                       "predicted_total_seconds": None}
        texts = {}
        for language in ("English", "Korean"):
            with mock.patch.dict(os.environ, {"FLEET_NOW_LANG": language}):
                texts[language] = ("; ".join(progress._notice_texts(run, "final", observation, None, [])),
                                   "; ".join(progress._notice_texts(run, "checkpoint", observation,
                                                                    "/r/record.json", [{"format": "jsonl"}])))
        final, checkpoint = texts["English"]
        self.assertIn("public run record=no record path", final)
        self.assertIn("latest=loss=0.5@3; best=loss=0.4@2; trend=worsening", final)
        self.assertIn("actual=1h02m; planned=unknown", final)
        self.assertIn("latest=loss=0.5@3; best=loss=0.4@2; baseline delta=no baseline; trend=worsening",
                      checkpoint)
        self.assertIn("estimated total time unknown; planned unknown; elapsed 1h02m", checkpoint)
        self.assertIn("source jsonl=no path", checkpoint)
        final, checkpoint = texts["Korean"]
        self.assertIn("실행 기록=기록 경로 없음", final)
        self.assertIn("마지막=loss=0.5@3; 최고=loss=0.4@2; 추세=악화", final)
        self.assertIn("실제=1h02m; 계획=미상", final)
        self.assertIn("최근=loss=0.5@3; 최고=loss=0.4@2; 기준 delta=기준 없음; 추세=악화", checkpoint)
        self.assertIn("ETA 총 미상; 계획 미상; 경과 1h02m", checkpoint)
        self.assertIn("출처 jsonl=경로 없음", checkpoint)

    def test_a_short_or_metric_less_normal_end_and_a_bare_checkpoint_are_quiet(self):
        metric = {"summary": {"latest": {"value": 0.5, "epoch": 3}}}
        cases = [
            ("final", {"elapsed_seconds": 30}, "succeeded", True),            # short
            ("final", {"elapsed_seconds": 7200}, "succeeded", True),          # no metric
            ("final", {**metric, "elapsed_seconds": 7200}, "succeeded", False),
            ("final", {**metric, "elapsed_seconds": 30}, "succeeded", True),  # short with a value
            ("final", {"elapsed_seconds": 30}, "failed", False),              # never a failure
            ("final", {"elapsed_seconds": 30}, None, False),                  # nor an unknown end
            ("checkpoint", {}, "working", True),
            ("checkpoint", {"reached": 12}, "working", False),                # a progress count
            ("checkpoint", metric, "working", False),
            ("attention", {}, "working", False),
        ]
        for kind, observation, status, quiet in cases:
            with self.subTest(kind=kind, observation=observation, status=status):
                self.assertIs(progress._quiet_event(kind, observation, status), quiet)

    @mock.patch.dict(os.environ, {"FLEET_NOW_LANG": "Korean"})   # Korean notice words
    def test_terminal_observation_keeps_durable_live_checkpoint_and_adds_one_final_notice(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            artifact = root / "artifact"
            artifact.mkdir()
            output = root / "run"
            output.mkdir()
            state = root / "runtime" / "state.json"
            state.parent.mkdir()
            run = {"run_id": "live-terminal", "started_at": 0,
                   "artifact_root": str(artifact), "route_id": "route-a", "node": "eval",
                   "status": "running", "notify": {"harness": "claude", "id": "owner-sid"}}
            notices = []
            with mock.patch.object(progress, "_observation_state_path", return_value=state), \
                    mock.patch("session_notice.notify", side_effect=lambda *a, **kw:
                               notices.append(kw) or {"state": "pending"}):
                progress.observe_experiment(run, root / "registry.json", 7200,
                    root=str(output), row_key="run", started_at=0)
                terminal = progress.observe_experiment({**run, "status": "succeeded",
                    "ended_at": 7201}, root / "registry.json", 7201,
                    root=str(output), row_key="run", started_at=0, final=True)
            # A checkpoint with neither a metric nor a progress count is quiet (one routine line);
            # the final's status was not given, so it is not called quiet.
            self.assertEqual([item["subject"] for item in notices], [
                "experiment checkpoint, quiet (1/1)", "experiment checkpoint, quiet (1/1)",
                "experiment final (1/1)"])
            self.assertEqual(notices[0]["key"], notices[1]["key"])
            self.assertNotEqual(notices[1]["key"], notices[2]["key"])
            self.assertIn("지표 없음", notices[2]["text"])
            persisted = progress._read_observation_state(state)
            self.assertEqual([item["kind"] for item in persisted["outbox"]],
                             ["checkpoint", "final"])
            self.assertTrue(terminal["available"])

    def test_a_final_notice_does_not_call_an_ended_run_running(self):
        # The registry row can still say `running` when the lifecycle authority has already finished the run
        # (its exit evidence is in the sentinel, not in the row). The final notice says the status it was
        # judged by, never the row's stale word.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "artifact").mkdir()
            state = root / "state.json"
            run = {"run_id": "ended-row", "started_at": 0, "artifact_root": str(root / "artifact"),
                   "route_id": "route-a", "node": "eval", "status": "running",
                   "notify": {"harness": "claude", "id": "owner-sid"}}
            notices = []
            with mock.patch.object(progress, "_observation_state_path", return_value=state), \
                    mock.patch("session_notice.notify", side_effect=lambda *a, **kw:
                               notices.append(kw) or {"state": "pending"}):
                progress.observe_experiment(run, root / "registry.json", 7201, row_key="run",
                                            started_at=0, final=True, status="exited")
            text = " ".join(item["text"] for item in notices if item["subject"].startswith("experiment final"))
            self.assertIn("status=exited;", text)
            self.assertNotIn("status=running", text)

    def _terminal_source_fixture(self, root, *, run_id="counter-target"):
        artifact = root / "artifact"
        artifact.mkdir()
        source = root / "writer" / "observation.json"
        source.parent.mkdir()
        registration = root / "proofs" / "writer-registration.json"
        registration.parent.mkdir()
        writer_proof = root / "proofs" / "writer.py"
        registry = root / "registry.json"
        registry.write_text("{}\n")
        state = root / "runtime" / "observation.json"
        state.parent.mkdir()
        target_id, writer_id = run_id, "independent-writer"
        registration.write_text(json.dumps({"target": target_id, "writer": writer_id,
            "argv": ["writer", "--target", target_id]}))
        writer_proof.write_bytes(b"def write_observation():\n    return True\n")
        proof_raw = registration.read_bytes()
        writer_raw = writer_proof.read_bytes()
        binding = {"target_run_id": target_id, "row_key": "run",
            "path": "/fixture/writer/observation.json", "writer_run_id": writer_id,
            "timestamp_pointer": "/observed_at", "scope": "shared-results",
            "counters": [{"name": "finished_items", "pointer": "/finished_items",
                          "comparison_eligible": False}],
            "proofs": [{"path": "/fixture/proofs/writer-registration.json",
                "sha256": hashlib.sha256(proof_raw).hexdigest(),
                "assertions": [{"pointer": "/target", "equals": target_id},
                               {"pointer": "/writer", "equals": writer_id},
                               {"pointer": "/argv/2", "equals": target_id}]},
                {"path": "/fixture/proofs/writer.py",
                 "sha256": hashlib.sha256(writer_raw).hexdigest(), "assertions": []}]}
        run = {"run_id": target_id, "started_at": 100, "ended_at": 999,
            "status": "succeeded", "artifact_root": str(artifact),
            "route_id": "fixture-route", "path_namespace": {"/fixture": str(root)},
            "observation": {"source_bindings": [binding]},
            "owner_wait": {"harness": "codex", "session_id": "fixture-owner"}}

        def write_source(value, observed_at):
            source.write_text(json.dumps({"observed_at": observed_at,
                                          "finished_items": value}))

        return {"artifact": artifact, "binding": binding, "registry": registry,
                "run": run, "source": source, "state": state,
                "write_source": write_source}

    @staticmethod
    def _expected_source_attention_key(observation):
        identity = [{key: item.get(key) for key in
            ("kind", "metric", "epoch", "op", "threshold", "episode_id",
             "generation", "since", "source_value_hash")}
            for item in observation["attention"]]
        digest = hashlib.sha256(json.dumps(identity, sort_keys=True,
            separators=(",", ":"), ensure_ascii=False).encode()).hexdigest()[:16]
        # A changed attention is `attention:` even when a checkpoint is due; only the same
        # attention re-posted at a checkpoint is `attention-checkpoint:` (RV-PR1602 1).
        return f"attention:run:{digest}"

    def test_final_source_change_creates_attention_and_preserves_pending_or_acked_final(self):
        for final_receipt in ("pending", "acked"):
            with self.subTest(final_receipt=final_receipt), tempfile.TemporaryDirectory() as tmp:
                fixture = self._terminal_source_fixture(Path(tmp))
                fixture["write_source"](21, 950)
                notices = []

                def send(*args, **kwargs):
                    state = (final_receipt if kwargs["subject"].startswith("experiment final")
                             else "acked")
                    notices.append({"args": args, **kwargs})
                    return {"state": state}

                def observe(value, observed_at, now):
                    fixture["write_source"](value, observed_at)
                    return progress.observe_experiment(fixture["run"], fixture["registry"], now,
                        row_key="run", started_at=100, final=True, status="succeeded")

                with mock.patch.object(progress, "_observation_state_path",
                        return_value=fixture["state"]), \
                        mock.patch("session_notice.notify", side_effect=send):
                    first = observe(21, 950, 1000)
                    first_state = progress._read_observation_state(fixture["state"])
                    first_public = progress.read_public_run_record(
                        fixture["artifact"], fixture["run"]["run_id"])
                    first_final_event = next((item for item in first_state["outbox"]
                                              if item.get("kind") == "final"), None)
                    initial_final_calls = [item.copy() for item in notices
                        if item["subject"].startswith("experiment final")]
                    final_delivery = next(item for item in first["delivery"]
                                          if item.get("key") == "final:run")

                    changed = observe(22, 1050, 1060)
                    changed_state = progress._read_observation_state(fixture["state"])
                    changed_public = progress.read_public_run_record(
                        fixture["artifact"], fixture["run"]["run_id"])
                    changed_attention_key = self._expected_source_attention_key(
                        changed["observation"])
                    changed_attention_delivery = [item for item in changed["delivery"]
                        if item.get("key", "").startswith("attention")]
                    self.assertEqual(len(changed_attention_delivery), 1)
                    self.assertEqual(changed_attention_delivery[0]["key"],
                                     changed_attention_key)
                    self.assertEqual(changed["observation"]["source_observations"][0]["value"], 22)
                    self.assertEqual(changed_state["source_observations"][0]["value"], 22)
                    self.assertEqual(changed_public["progress"]["observed_counters"][0]["value"], 22)
                    self.assertEqual(changed_public["progress"]["observed_counters"][0]["writer_run_id"],
                                     "independent-writer")
                    self.assertEqual(changed_public["progress"]["observed_counters"][0]["target_run_id"],
                                     fixture["run"]["run_id"])
                    self.assertFalse(changed_public["progress"]["observed_counters"][0][
                                     "comparison_eligible"])
                    attention_notices = [item for item in notices
                        if f":{changed_attention_key}:" in item["key"]]
                    self.assertTrue(attention_notices)
                    self.assertTrue(any("raw counter=finished_items:22" in item["text"]
                                        and "writer=independent-writer" in item["text"]
                                        and f"target={fixture['run']['run_id']}" in item["text"]
                                        for item in attention_notices))

                    first_final = initial_final_calls[0]
                    self.assertEqual(first_final["args"], ("codex", "fixture-owner"))
                    self.assertEqual(first_final["lineage"], {"kind": "provenance",
                        "harness": "codex", "session_id": "fixture-owner"})
                    self.assertEqual(first_final["route_id"], "fixture-route")
                    self.assertEqual(first_final["required_action"], "read-notice")
                    self.assertEqual(final_delivery["recipients"][0]["state"], final_receipt)
                    if final_receipt == "pending":
                        self.assertIsNotNone(first_final_event)
                        self.assertEqual(first_final_event["key"], "final:run")
                        self.assertEqual(first_final_event["recipients"], [{
                            "harness": "codex", "session_id": "fixture-owner",
                            "lineage": {"kind": "provenance", "harness": "codex",
                                         "session_id": "fixture-owner"}}])
                        changed_final_event = next(item for item in changed_state["outbox"]
                                                   if item.get("kind") == "final")
                        self.assertEqual(changed_final_event, first_final_event)
                    else:
                        self.assertIsNone(first_final_event)
                        self.assertIn("final:run", first_state["event_keys"])
                        self.assertIn("final:run", changed_state["event_keys"])
                        self.assertEqual(len([item for item in notices
                            if item["subject"].startswith("experiment final")]),
                            len(initial_final_calls))

                    first_attention_key = next(item["key"] for item in first["delivery"]
                                               if item.get("key", "").startswith("attention"))
                    self.assertNotEqual(changed_attention_key, first_attention_key)
                    self.assertEqual(changed["observation"]["source_observations"][0][
                                     "source_generation"], first["observation"][
                                     "source_observations"][0]["source_generation"])

                    repeated = observe(22, 1050, 1121)
                    equal_fresh = observe(22, 1170, 1183)
                    final_calls = [item for item in notices
                        if item["subject"].startswith("experiment final")]
                    initial_final_signatures = [(initial["args"], initial["key"],
                        initial["subject"], initial["text"], initial["route_id"],
                        initial["required_action"], initial["lineage"])
                        for initial in initial_final_calls]
                    self.assertTrue(all((item["args"], item["key"], item["subject"],
                                         item["text"], item["route_id"], item["required_action"],
                                         item["lineage"]) in initial_final_signatures
                                        for item in final_calls))
                    final_state = progress._read_observation_state(fixture["state"])
                    final_public = progress.read_public_run_record(
                        fixture["artifact"], fixture["run"]["run_id"])
                    attention_keys = [key for key in final_state["event_keys"]
                                      if key.startswith("attention")]
                    self.assertEqual(len(attention_keys), 2)
                    self.assertEqual(len(set(attention_keys)), 2)
                    self.assertEqual(final_state["source_observations"][0]["value"], 22)
                    self.assertEqual(final_state["source_observations"][0]["observed_at"], 1170)
                    self.assertEqual(final_public["progress"]["observed_counters"][0]["value"], 22)
                    self.assertFalse(any(item.get("key", "").startswith("attention")
                                         for item in repeated["delivery"]))
                    self.assertFalse(any(item.get("key", "").startswith("attention")
                                         for item in equal_fresh["delivery"]))
                    for result in (first, changed, repeated, equal_fresh):
                        observation = result["observation"]
                        self.assertIsNone(observation.get("reached"))
                        self.assertIsNone(observation.get("total"))
                        self.assertIsNone(observation.get("unit"))
                        self.assertIsNone(observation.get("rate_per_second"))
                        self.assertIsNone(observation.get("eta_seconds"))
                        self.assertIsNone(observation.get("predicted_total_seconds"))
                    self.assertIsNone(final_public["progress"].get("rate_per_second"))
                    self.assertIsNone(final_public["progress"].get("eta_seconds"))
                    self.assertNotIn("completed", final_public["progress"])

    def test_notify_events_false_keeps_final_and_source_events_suppressed(self):
        with tempfile.TemporaryDirectory() as tmp:
            fixture = self._terminal_source_fixture(Path(tmp), run_id="suppressed-target")
            fixture["write_source"](31, 950)
            with mock.patch.object(progress, "_observation_state_path",
                    return_value=fixture["state"]), \
                    mock.patch("session_notice.notify", return_value={"state": "acked"}) as notify:
                suppressed_first = progress.observe_experiment(fixture["run"],
                    fixture["registry"], 1000, row_key="run", started_at=100,
                    final=True, status="succeeded", notify_events=False)
                fixture["write_source"](32, 1050)
                suppressed_change = progress.observe_experiment(fixture["run"],
                    fixture["registry"], 1060, row_key="run", started_at=100,
                    final=True, status="succeeded", notify_events=False)
                suppressed_state = progress._read_observation_state(fixture["state"])
                suppressed_public = progress.read_public_run_record(
                    fixture["artifact"], fixture["run"]["run_id"])
                self.assertEqual(notify.call_count, 0)
                self.assertFalse(suppressed_state["outbox"])
                self.assertFalse(suppressed_state["event_keys"])
                self.assertEqual(suppressed_state["source_observations"][0]["value"], 32)
                self.assertEqual(suppressed_public["progress"]["observed_counters"][0]["value"], 32)
                self.assertTrue(any(item["kind"] == "source-observation"
                                    for item in suppressed_change["observation"]["attention"]))

                enabled = progress.observe_experiment(fixture["run"], fixture["registry"],
                    1121, row_key="run", started_at=100, final=True, status="succeeded")
                enabled_state = progress._read_observation_state(fixture["state"])
                self.assertEqual([item["key"] for item in enabled["delivery"]], ["final:run"])
                self.assertEqual(notify.call_count, 1)
                self.assertTrue(notify.call_args.kwargs["subject"].startswith("experiment final"))
                self.assertIn("raw counter=finished_items:32", notify.call_args.kwargs["text"])
                self.assertEqual(enabled_state["event_keys"], ["final:run"])
                repeated = progress.observe_experiment(fixture["run"], fixture["registry"],
                    1182, row_key="run", started_at=100, final=True, status="succeeded")
                self.assertFalse(repeated["delivery"])
                self.assertEqual(notify.call_count, 1)
                self.assertEqual(progress._read_observation_state(
                    fixture["state"])["event_keys"], ["final:run"])

    def test_unavailable_notice_recipient_does_not_block_the_other_session(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            artifact = root / "artifact"
            artifact.mkdir()
            output = root / "run"
            output.mkdir()
            state = root / "runtime" / "state.json"
            state.parent.mkdir()
            run = {"run_id": "partial-fanout", "started_at": 0,
                   "artifact_root": str(artifact), "route_id": "route-a", "node": "eval",
                   "status": "running",
                   "owner_wait": {"harness": "codex", "session_id": "owner-thread"},
                   "session": {"harness": "claude", "id": "supervisor-session"}}
            with mock.patch.object(progress, "_observation_state_path", return_value=state), \
                    mock.patch("session_notice.notify", side_effect=[OSError("fixture unavailable"),
                                                                     {"state": "acked"}]) as notify:
                result = progress.observe_experiment(run, root / "registry.json", 7200,
                    root=str(output), row_key="run", started_at=0)
            self.assertEqual(notify.call_count, 2)
            recipient_states = {item["state"] for item in result["delivery"][0]["recipients"]}
            self.assertEqual(recipient_states, {"unavailable", "acked"})
            persisted = progress._read_observation_state(state)
            self.assertEqual(len(persisted["outbox"]), 1)

    @property
    def tmp(self):
        if not hasattr(self, "_public_tmp"):
            self._public_tmp = tempfile.TemporaryDirectory()
            self.addCleanup(self._public_tmp.cleanup)
        return self._public_tmp

    def _legacy_record(self, run):
        """Legacy-shaped record (>= 967,730 B): list-form declarations and a fat row."""
        files = sorted(str(item) for item in run.glob("*-epoch-*.json"))
        point = {"epoch": 3, "value": 1.5, "nonfinite": False, "path": files[0]}
        summary = {"metric": "L_se", "direction": "min", "latest": point, "best": point,
                   "latest_metrics": {f"k{i}": point for i in range(40)},
                   "best_metrics": {f"k{i}": point for i in range(40)},
                   "trend": "개선", "baseline_delta": None, "nonfinite": False}
        declarations = [{"format": "epoch-json-files", "path": files[:130 + index],
                         "keys": ["L_se", "SISNRi"]} for index in range(37)]
        declarations.append({"format": "tfevents", "keys": ["loss"],
                             "path": [str(run / "tensorboard" / "events.out.tfevents.1.host")]})
        return {"schema_version": 1, "run_id": "legacy-run", "route_id": "route-a", "node": "train",
                "campaign_id": "c", "cycle_id": "y", "host": "h1", "output_dir": str(run),
                "status": "running", "metrics": declarations, "metric_summary": summary,
                "rows": [{"row_id": "run", "output_dir": str(run), "metrics": declarations[:3],
                          "sources": declarations[:3], "metric_summary": summary,
                          "last_checkpoint": {"at": 5.0}, "elapsed_seconds": 5.0,
                          "observed_counters": [], "started_at": 0.0}]}

    def _write_legacy(self, artifact, record):
        target = artifact / "resource-runs" / "legacy-run.json"
        target.parent.mkdir(parents=True)
        target.write_text(json.dumps(record, sort_keys=True) + "\n")
        self.assertGreaterEqual(target.stat().st_size, 967730)
        return target

    def test_oversized_legacy_record_shrinks_after_one_write(self):
        base = Path(self.tmp.name) / "d1"
        run = _legacy_epoch_run(base)
        artifact = base / "artifact"
        legacy = self._legacy_record(run)
        target = self._write_legacy(artifact, legacy)
        state = base / "state.json"
        runinfo = {"run_id": "legacy-run", "artifact_root": str(artifact),
                   "route_id": "route-a", "node": "train", "started_at": 0}
        with mock.patch.object(progress, "_observation_state_path", return_value=state):
            progress.observe_experiment(runinfo, base / "registry.json", 60, root=str(run),
                                        row_key="run", started_at=0, notify_events=False)
        self.assertLessEqual(target.stat().st_size, 16384)
        record = json.loads(target.read_text())
        self.assertFalse([item for item in record["metrics"] if isinstance(item["path"], list)])
        epoch = [item for item in record["metrics"] if item["format"] == "epoch-json-files"]
        self.assertEqual([(item["path"], item["file_count"] >= 170) for item in epoch],
                         [(str(run), True)])
        self.assertTrue({"metrics", "sources"}.isdisjoint(record["rows"][0]))
        self.assertEqual(record["output_dir_state"], "present")
        self.assertEqual(_cairn_problems(target), [])
        # the same legacy file through the writer alone, with a minimal incoming record
        other = base / "artifact2"
        target2 = self._write_legacy(other, legacy)
        self.assertIsNotNone(progress.write_public_run_record(
            other, "legacy-run", {"run_id": "legacy-run", "status": "running"}))
        self.assertLessEqual(target2.stat().st_size, 16384)
        self.assertEqual(_cairn_problems(target2), [])
        self.assertEqual(json.loads(target2.read_text())["rows"][0]["row_id"], "run")

    def test_public_record_compaction_is_bounded_deterministic_and_idempotent(self):
        base = Path(self.tmp.name) / "d1b"
        long = "p" * 90

        def extreme(identity):
            summary = {"metric": "L_se", "latest_metrics": {f"m{i:03d}": {"epoch": 1, "value": 1.0}
                                                             for i in range(80)},
                       "best_metrics": {f"m{i:03d}": {"epoch": 1, "value": 1.0} for i in range(80)}}
            return {"run_id": "extreme", "status": "running", "output_dir": str(base),
                    "campaign_id": identity, "host": identity, "node": identity,
                    "cycle_id": identity, "route_id": identity, "observer_of": identity,
                    "metrics": [{"format": "epochs-jsonl", "path": f"/{long}/{i}/logs/epochs.jsonl",
                                 "keys": [f"key-{i}-{n}" for n in range(200)]} for i in range(40)],
                    "source_warnings": [f"warning-{n:04d}" for n in range(500)],
                    "metric_summary": summary,
                    "rows": [{"row_id": f"arm-{n:02d}", "started_at": float(n), "metric_summary": summary,
                              "admission": {"detail": "a" * 600}, "observed_counters": [{"n": "b" * 300}],
                              "last_checkpoint": {"at": float(n), "rule_fired": ["r"] * 30}}
                             for n in range(64)]}
        for identity, expect_rows in (("short", True), ("i" * 2000, False)):
            outputs = []
            for name in ("one", "two"):
                artifact = base / identity[:1] / name
                path = progress.write_public_run_record(artifact, "extreme", extreme(identity))
                self.assertIsNotNone(path)
                self.assertLessEqual(path.stat().st_size, 16384)
                outputs.append(path.read_bytes())
            self.assertEqual(outputs[0], outputs[1])
            record = json.loads(outputs[0])
            self.assertLessEqual(len(record["metrics"]), 16)
            self.assertGreater(record["compaction"]["level"], 0)
            self.assertEqual(bool(record["rows"]), expect_rows)
            if expect_rows:
                self.assertGreaterEqual(record["compaction"]["rows_omitted"], 32)
            else:
                self.assertEqual(record["compaction"]["level"], 7)
                self.assertIn("host", record["compaction"]["oversize_fields"])
            self.assertEqual(record["compaction"]["budget_bytes"], 16384)
            # idempotent: writing the compacted record back keeps every byte
            again = progress.write_public_run_record(artifact, "extreme",
                progress.read_public_run_record(artifact, "extreme"))
            self.assertEqual(again.read_bytes(), outputs[1])

    def test_thirty_two_live_arms_fit_and_keep_every_live_row(self):
        base = Path(self.tmp.name) / "d3arms"
        artifact = base / "artifact"
        for index in range(32):
            output = base / f"row-{index:02d}"
            (output / "logs").mkdir(parents=True)
            (output / "logs" / "epochs.jsonl").write_text(json.dumps(
                {"epoch": 1, "split": "valid", "losses": {"L_se": -1.0 - index, "SISNRi": 1.0 * index}}) + "\n")
            run = {"run_id": "arms-32", "route_id": "r", "node": "train",
                   "artifact_root": str(artifact), "started_at": index}
            with mock.patch.object(progress, "_observation_state_path",
                                   return_value=base / f"state-{index}.json"):
                progress.observe_experiment(run, base / "registry.json", index + 7200,
                    root=str(output), row_key=f"arm-{index:02d}", started_at=index,
                    notify_events=False)
        path = artifact / "resource-runs" / "arms-32.json"
        self.assertLessEqual(path.stat().st_size, 16384)
        record = json.loads(path.read_text())
        self.assertEqual({row["row_id"] for row in record["rows"]},
                         {f"arm-{index:02d}" for index in range(32)})
        self.assertEqual(len(record["metrics"]), 16)
        self.assertEqual(record["compaction"]["metrics_omitted"], 16)
        self.assertEqual(_cairn_problems(path), [])

    def test_output_dir_state_present_none_unknown_with_reason(self):
        base = Path(self.tmp.name) / "d2"
        base.mkdir()
        route = base / "route.json"
        route.write_text(json.dumps({"nodes": [
            {"id": "eval-run", "kind": "resource-runner", "outputs": ["run.json", "raw-results/**"]},
            {"id": "full-run", "kind": "resource-runner",
             "outputs": ["run.json", "logs/**", "experiment-artifact"]}]}))
        link = base / "route-link.json"
        link.symlink_to(route)
        big = base / "route-big.json"
        big.write_text(json.dumps({"nodes": [{"id": "eval-run", "kind": "resource-runner",
                                              "outputs": [], "pad": "x" * (1024 * 1024)}]}))
        output = base / "out"
        (output / "logs").mkdir(parents=True)
        (output / "logs" / "epochs.jsonl").write_text(
            json.dumps({"epoch": 1, "split": "valid", "losses": {"L_se": -1.0}}) + "\n")

        def observe(name, node, route_file, root):
            artifact = base / name
            run = {"run_id": name, "artifact_root": str(artifact), "node": node,
                   "route_id": "r", "started_at": 0}
            if route_file:
                run["route"] = str(route_file)
            with mock.patch.object(progress, "_observation_state_path",
                                   return_value=base / (name + ".state")):
                progress.observe_experiment(run, base / "registry.json", 60, root=root,
                    row_key="run", started_at=0, notify_events=False)
            return progress.read_public_run_record(artifact, name), artifact

        cases = {
            "case-a": ("eval-run", route, None, ("none", "node-declares-no-training-output")),
            "case-b": ("full-run", route, None, ("unknown", "not-declared")),
            "case-c": ("missing-node", route, None, ("unknown", "not-declared")),
            "case-d": ("eval-run", route, str(base / "absent"), ("unknown", "declared-unresolved")),
            "case-e": ("eval-run", route, str(output), ("present", None)),
            "case-g1": ("eval-run", link, None, ("unknown", "not-declared")),
            "case-g2": ("eval-run", big, None, ("unknown", "not-declared")),
        }
        for name, (node, route_file, root, expected) in cases.items():
            record, _artifact = observe(name, node, route_file, root)
            self.assertEqual((record["output_dir_state"], record["output_dir_reason"]), expected, name)
            if expected[0] != "present":
                self.assertIsNone(record["output_dir"], name)
        # (f) a present folder is carried over a later unknown observation
        record, artifact = observe("case-e", "eval-run", route, str(output))
        later = progress.public_run_record({"run_id": "case-e", "node": "eval-run"})
        self.assertEqual(later["output_dir_state"], "unknown")
        self.assertIsNotNone(progress.write_public_run_record(artifact, "case-e", later))
        kept = progress.read_public_run_record(artifact, "case-e")
        self.assertEqual((kept["output_dir_state"], kept["output_dir"]), ("present", str(output)))

    def test_output_dir_reason_tells_remote_unmapped_from_not_declared(self):
        base = Path(self.tmp.name) / "d2-remote"
        project = base / "nas" / "project"
        (project / "configs").mkdir(parents=True)
        output = project / "out"
        output.mkdir()
        mapping = {"/host-ns": str(base / "nas")}
        unmounted = {"/host-ns": str(base / "not-mounted-here")}

        def config(name, value):
            path = project / "configs" / name
            path.write_text(json.dumps({"output_dir": value}))
            return ["python", "train.py", "--config", "configs/" + name]

        def observe(name, **run):
            artifact = base / name
            run = {"run_id": name, "artifact_root": str(artifact), "node": "full-run",
                   "route_id": "r", "started_at": 0, **run}
            with mock.patch.object(progress, "_observation_state_path",
                                   return_value=base / (name + ".state")):
                progress.observe_experiment(run, base / "registry.json", 60,
                    row_key="run", started_at=0, notify_events=False)
            record = progress.read_public_run_record(artifact, name)
            return record["output_dir_state"], record["output_dir_reason"], record["output_dir"]

        remote = {"cwd": "/host-ns/project", "run_root": "/host-ns/runs"}
        for folder in (project / "other", base / "nas" / "runs", base / "scratch"):
            folder.mkdir()
        (project / "configs" / "both.json").write_text(
            json.dumps({"output_dir": "out", "save_dir": "other"}))
        conflict = ["python", "train.py", "--config", "configs/both.json"]
        cases = {
            # nothing declared and no exact config/request evidence
            "plain": ({}, ("unknown", "not-declared", None)),
            # compute-hosts dropped a declared folder it could not map
            "declared-unmapped": ({"output_dir_unmapped": True},
                                  ("unknown", "remote-unmapped", None)),
            # exact config evidence fills the folder through the host mapping
            "config-mapped": ({**remote, "path_namespace": mapping,
                               "command": config("mapped.json", "/host-ns/project/out")},
                              ("present", None, str(output))),
            # config names a host-only path outside the mapping and the shared run root
            "config-host-only": ({**remote, "path_namespace": mapping,
                                  "command": config("host.json", "/scratch/private/out")},
                                 ("unknown", "remote-unmapped", None)),
            # the namespace source is not mounted where this observer runs
            "source-not-mounted": ({**remote, "path_namespace": unmounted,
                                    "command": config("mapped.json", "/host-ns/project/out")},
                                   ("unknown", "remote-unmapped", None)),
            # ... nor there, but the shared run root opens here at the path the host wrote: so does the folder
            "shared-at-its-own-path": ({"cwd": str(project), "run_root": str(base / "nas" / "runs"),
                                        "path_namespace": {str(base / "nas"): str(base / "not-mounted-here")},
                                        "command": config("own.json", str(output))},
                                       ("present", None, str(output))),
            # ... which vouches for nothing outside that shared storage
            "own-path-host-only": ({"cwd": str(project), "run_root": str(base / "nas" / "runs"),
                                    "path_namespace": {str(base / "nas"): str(base / "not-mounted-here")},
                                    "command": config("scratch.json", str(base / "scratch"))},
                                   ("unknown", "remote-unmapped", None)),
            # config evidence names a folder that does not exist yet
            "config-missing": ({"cwd": str(project),
                                "command": config("missing.json", "not-yet")},
                               ("unknown", "declared-unresolved", None)),
            # two keys naming different folders are no single binding
            "config-conflict": ({"cwd": str(project), "command": conflict},
                                ("unknown", "not-declared", None)),
        }
        for name, (run, expected) in cases.items():
            self.assertEqual(observe(name, **run), expected, name)
            if expected[2] is None:
                self.assertIsNone(progress.discover_output_binding(run)[0], name)
        # A node that declares no training output stays `none` even when compute-hosts
        # had to drop a declared folder; the unmapped reason never changes that state.
        route = base / "route.json"
        route.write_text(json.dumps({"nodes": [
            {"id": "eval-run", "kind": "resource-runner", "outputs": ["eval-report"]},
            {"id": "full-run", "kind": "resource-runner", "outputs": ["logs/**"]}]}))
        self.assertEqual(observe("eval-unmapped", node="eval-run", route=str(route),
                                 output_dir_unmapped=True)[:2],
                         ("none", "node-declares-no-training-output"))
        self.assertEqual(observe("train-unmapped", node="full-run", route=str(route),
                                 output_dir_unmapped=True)[:2],
                         ("unknown", "remote-unmapped"))

    def test_another_training_beside_this_one_never_lends_or_stops_its_curves(self):
        base, started = Path(self.tmp.name).resolve() / "beside", time.time() - 120
        log = base / "log"

        def write(name, loss, epoch):
            path = log / name / "logs" / "epochs.jsonl"
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a") as output:
                output.write(json.dumps({"epoch": epoch, "split": "valid", "losses": {"L_se": loss}}) + "\n")

        def look(run_id, folder, minutes):
            with mock.patch.object(progress, "_observation_state_path", return_value=base / (run_id + ".state")):
                progress.observe_experiment({"run_id": run_id, "started_at": started, "output_dir": str(folder),
                    "artifact_root": str(base / "artifacts")}, base / "registry.json", started + 120 + 60 * minutes,
                    root=str(folder), row_key="run", started_at=started, alive=True, notify_events=False)
            record = progress.read_public_run_record(base / "artifacts", run_id)
            state = json.loads((base / (run_id + ".state")).read_text())
            return (record["output_dir"], [item["path"] for item in record["metrics"]],
                    [sample["epoch"] for sample in state["samples"]])
        # The other training is writing, this one has written nothing yet.
        write("log_other", -15.0, 40)
        own, own_file = log / "log_mine", str(log / "log_mine" / "logs" / "epochs.jsonl")
        self.assertEqual(look("parent", log, 0), (str(log), [], []))
        self.assertEqual(look("mine", own, 0), (None, [], []))
        for epoch in (1, 2, 3):
            write("log_mine", -float(epoch), epoch)
            write("log_other", -15.0, 40 + epoch)
            # The shared folder names no curves of its own, and none below it are guessed.
            self.assertEqual(look("parent", log, 61 * epoch), (str(log), [], []))
            self.assertEqual(look("mine", own, 61 * epoch), (str(own), [own_file], list(range(1, epoch + 1))))

    def test_a_remote_path_is_the_same_here_only_on_the_mount_that_holds_the_run_root(self):
        base = Path(self.tmp.name).resolve() / "mounts"
        shared, own = base / "nas", base / "home"
        for folder in (shared / "runs", own):
            folder.mkdir(parents=True)
        with mock.patch.object(progress.os.path, "ismount", side_effect=lambda path: Path(path) in (shared, Path("/"))):
            self.assertTrue(progress.on_shared_mount(shared / "project" / "not-yet", shared / "runs"))
            self.assertTrue(progress.on_shared_mount(shared / "runs" / "one", shared / "runs"))
            for path in (own / "out", shared / ".." / "home" / "out", "out"):
                self.assertFalse(progress.on_shared_mount(path, shared / "runs"), path)
            self.assertFalse(progress.on_shared_mount(shared / "project", base / "nas" / "absent"))
        # A run root on this machine's own root disk vouches for nothing beside it.
        with mock.patch.object(progress.os.path, "ismount", side_effect=lambda path: Path(path) == Path("/")):
            self.assertFalse(progress.on_shared_mount(own / "out", shared / "runs"))

    def test_compacted_record_feeds_resource_wait_note_and_runner_observation(self):
        import dispatch_resource_wait
        base = Path(self.tmp.name) / "d3notes"
        run_dir = _legacy_epoch_run(base)
        artifact = base / "artifact"
        self._write_legacy(artifact, self._legacy_record(run_dir))
        runinfo = {"run_id": "legacy-run", "artifact_root": str(artifact),
                   "route_id": "route-a", "node": "train", "started_at": 0}
        with mock.patch.object(progress, "_observation_state_path", return_value=base / "state.json"):
            progress.observe_experiment(runinfo, base / "registry.json", 60, root=str(run_dir),
                                        row_key="run", started_at=0, notify_events=False)
        note = dispatch_resource_wait._experiment_result_note(
            {"run_id": "legacy-run", "artifact_root": str(artifact)})
        self.assertNotIn("metrics unavailable", note)
        for needle in ("row=", "last=", "trend=", "public run record="):
            self.assertIn(needle, note)
        # heavily compacted record (rows dropped to the skeleton) still renders
        skeleton_root = base / "skeleton"
        self.assertIsNotNone(progress.write_public_run_record(skeleton_root, "legacy-run",
            {"run_id": "legacy-run", "host": "h" * 2000, "output_dir": str(run_dir),
             "metric_summary": {"metric": "L_se"}}))
        self.assertIsInstance(dispatch_resource_wait._experiment_result_note(
            {"run_id": "legacy-run", "artifact_root": str(skeleton_root)}), str)
        registry = base / "resource-runs.json"
        registry.write_text(json.dumps({"runs": {"legacy-run": {
            "run_id": "legacy-run", "artifact_root": str(artifact)}}}))
        command = [sys.executable, str(Path(__file__).with_name("resource-runner.py")),
                   "--registry", str(registry), "observation", "--run-id", "legacy-run", "--json"]
        result = subprocess.run(command, capture_output=True, text=True, check=False,
                                env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1", "TMPDIR": "/tmp"})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout),
                         progress.read_public_run_record(artifact, "legacy-run"))

    def test_private_observation_state_keeps_four_mib_read_limit(self):
        self.assertEqual(progress.MAX_PUBLIC_RUN_RECORD_BYTES, 4 * 1024 * 1024)
        self.assertEqual(progress.MAX_PUBLIC_RUN_RECORD_WRITE_BYTES, 16 * 1024)
        base = Path(self.tmp.name) / "d4"
        base.mkdir()
        medium = base / "medium.json"
        medium.write_text(json.dumps({"run_id": "r", "pad": "x" * (1024 * 1024)}))
        self.assertEqual(progress._read_observation_state(medium)["run_id"], "r")
        huge = base / "huge.json"
        huge.write_bytes(b" " * (4 * 1024 * 1024 + 1))
        with self.assertRaises(ValueError):
            progress._read_observation_state(huge)

    def test_missing_historical_metric_location_is_dropped_not_published(self):
        base = Path(self.tmp.name) / "t7"
        first, second = _legacy_epoch_run(base / "a", 5), _legacy_epoch_run(base / "b", 5)
        artifact = base / "artifact"
        decl = lambda folder: {"format": "epoch-json-files", "path": str(folder), "file_count": 340}
        self.assertIsNotNone(progress.write_public_run_record(artifact, "hist",
            {"output_dir": str(second), "metrics": [decl(first)]}))
        import shutil
        shutil.rmtree(first)
        self.assertIsNotNone(progress.write_public_run_record(artifact, "hist",
            {"output_dir": str(second), "metrics": [decl(second)]}))
        record = progress.read_public_run_record(artifact, "hist")
        self.assertEqual([item["path"] for item in record["metrics"]], [str(second)])
        self.assertGreaterEqual(record["compaction"]["metrics_omitted"], 1)
        self.assertEqual(_cairn_problems(artifact / "resource-runs" / "hist.json"), [])

    def test_metrics_omitted_is_stable_under_repeated_and_recompacted_writes(self):
        base = Path(self.tmp.name) / "omit"
        artifact = base / "artifact"
        decls = []
        for index in range(20):
            folder = base / f"run-{index:02d}"
            folder.mkdir(parents=True)
            decls.append({"format": "epoch-json-files", "path": str(folder), "file_count": 3})
        record = lambda: {"output_dir": str(base / "run-00"), "metrics": [dict(d) for d in decls]}
        seen = []
        for _ in range(4):
            path = progress.write_public_run_record(artifact, "omit", record())
            seen.append((json.loads(path.read_text())["compaction"]["metrics_omitted"],
                         path.read_bytes()))
        self.assertEqual({item[0] for item in seen}, {4})
        self.assertEqual(len({item[1] for item in seen}), 1)
        # read/write idempotence keeps the carried count
        again = progress.write_public_run_record(artifact, "omit",
            progress.read_public_run_record(artifact, "omit"))
        self.assertEqual(again.read_bytes(), seen[-1][1])
        stored = progress.read_public_run_record(artifact, "omit")
        self.assertEqual(progress._compact_public_record(stored), stored)
        self.assertEqual(progress._compact_public_record(stored, stored), stored)
        # a builder-normalized input already carries its own count; merging stays at 4
        normalized = progress._compact_public_record(record())
        self.assertEqual(normalized["compaction"]["metrics_omitted"], 4)
        merged = progress.write_public_run_record(artifact, "omit", normalized)
        self.assertEqual(json.loads(merged.read_text())["compaction"]["metrics_omitted"], 4)
        # a genuinely larger shortfall still raises it
        extra = base / "run-extra"
        extra.mkdir()
        decls.append({"format": "epoch-json-files", "path": str(extra), "file_count": 3})
        grown = progress.write_public_run_record(artifact, "omit", record())
        self.assertEqual(json.loads(grown.read_text())["compaction"]["metrics_omitted"], 5)
        self.assertLessEqual(grown.stat().st_size, 16384)


class CatalogNoticeTest(unittest.TestCase):
    """The notice names the run by its experiment-catalog name, and a periodic checkpoint with nothing new is quiet.

    The catalog is a real one written by `experiment_catalog` into a temporary root; the metric file is the
    run's own epoch log, read by the real observer.  Only the delivery (`session_notice.notify`) is a stand-in.
    """
    SPEC = {"groups": [{"display_name": "소리 분리 개선", "goal": "SI-SNRi가 8 dB보다 높은가",
                        "metric": {"key": "SISNRi", "unit": "dB", "direction": "max", "split": "validation", "scoring": "s"},
                        "target": {"kind": "fixed", "label": "fix", "value": 8.0, "split": "validation", "scoring": "s"}}],
            "conditions": [{"display_name": "잔향 줄임", "group": "소리 분리 개선", "refs": {"runs": [{"run_id": "name-run"}]}}]}

    def setUp(self):
        import artifact_admission as admission
        import experiment_catalog as catalog
        self.catalog = catalog
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.artifact = self.root / "artifact"
        self.artifact.mkdir()
        admission.ensure_root_identity(self.artifact)
        self.output = self.root / "run"
        (self.output / "logs").mkdir(parents=True)
        self.state = self.root / "runtime" / "state.json"
        self.state.parent.mkdir()
        self.notices = []
        self.epochs(1)
        patches = [mock.patch.object(progress, "_observation_state_path", return_value=self.state),
                   mock.patch("session_notice.notify", side_effect=lambda *a, **kw: self.notices.append(kw) or {"state": "pending"}),
                   mock.patch.dict(os.environ, {"FLEET_NOW_LANG": "Korean"})]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)

    def register(self, spec=None):
        self.catalog.run_write(self.artifact, lambda ctx: self.catalog.op_register(ctx, spec or self.SPEC), now=1_790_000_000.0)

    def epochs(self, count):
        (self.output / "logs" / "epochs.jsonl").write_text("".join(
            json.dumps({"epoch": epoch, "split": "valid", "losses": {"SISNRi": 10.0 + epoch}}) + "\n"
            for epoch in range(1, count + 1)))

    def run_spec(self, run_id="name-run", declared=True):
        run = {"run_id": run_id, "started_at": 0, "artifact_root": str(self.artifact), "route_id": "r", "node": "eval",
               "notify": {"harness": "claude", "id": "owner"}}
        run["observation"] = {"time_budget": {"seconds": 14400}, "keys": {"valid": ["SISNRi"]}}
        if declared:
            run["observation"]["decision_metric"] = {"key": "SISNRi", "direction": "max"}
        return run

    def observe(self, now, run=None, **kwargs):
        before = len(self.notices)
        progress.observe_experiment(run or self.run_spec(), self.root / "registry.json", now,
                                    root=str(self.output), row_key="run", started_at=0, **kwargs)
        return {item["key"]: item["text"] for item in self.notices[before:]}  # a redelivery shows the same key

    def test_the_first_line_is_the_catalog_name_goal_and_value_against_the_target(self):
        self.register()
        texts = self.observe(3600)
        (text,) = texts.values()
        self.assertTrue(text.startswith("잔향 줄임 — SI-SNRi가 8 dB보다 높은가; 최근 11.00 dB@1; fix 8.00 dB 대비 +3.00 dB; "
                                        "지표: SISNRi (dB) ↑ · validation · s · 기준: fix 8.00 dB; 실행=name-run"), text)
        self.assertTrue(text.endswith("; 표: hearting run experiment_catalog leaderboard --group '소리 분리 개선'"), text)
        self.assertNotIn("정본 이름 없음", text)

    def unplanned(self):
        run = self.run_spec()
        run["observation"] = {"keys": {"valid": ["SISNRi"]}}
        return run

    def six_hour_tells(self, texts):
        return [key for key, text in texts.items()
                if "elapsed-over-six-hours" in text or "eta-over-six-hours" in text]

    def test_an_unplanned_runs_six_hour_attention_is_told_once_not_on_every_notice(self):
        run = self.unplanned()
        told, seen = [], set()
        for count, now in enumerate((7 * 3600, 8 * 3600, 13 * 3600, 26 * 3600, 39 * 3600), 1):
            self.epochs(count)
            texts = {key: text for key, text in self.observe(now, run).items() if key not in seen}
            seen.update(texts)
            told.append(self.six_hour_tells(texts))
        self.assertEqual(len(told[0]), 1, told)            # the first crossing is told
        self.assertEqual(sum(len(item) for item in told[1:]), 0, told)  # no later notice repeats it
        self.assertEqual(sum(len(item) for item in told), 1)
        # A planned run keeps its own over-plan attention as before.
        planned = self.run_spec("planned-run")
        planned["observation"]["time_budget"] = {"seconds": 3600}
        self.epochs(1)
        with mock.patch.object(progress, "_observation_state_path",
                               return_value=self.root / "runtime" / "planned.json"):
            texts = self.observe(2 * 3600, planned)
            later = self.observe(3 * 3600, planned)
        self.assertTrue(any("over-plan" in text for text in texts.values()), texts)
        self.assertTrue(all("over-plan" in text for text in later.values()), later)  # unchanged
        # A new run (new comparison) is told once again.
        self.epochs(1)
        other = self.unplanned()
        other["run_id"] = "other-run"
        other_path = self.root / "runtime" / "other.json"
        with mock.patch.object(progress, "_observation_state_path", return_value=other_path):
            again = self.observe(7 * 3600, other)
        self.assertEqual(len(self.six_hour_tells(again)), 1, again)

    def test_a_new_name_reaches_the_next_event_and_the_old_text_is_not_rewritten(self):
        self.register()
        first = self.observe(3600)
        self.catalog.run_write(self.artifact, lambda ctx: self.catalog.op_rename(ctx, "잔향 줄임", "잔향 제거 켬"), now=1_790_000_100.0)
        self.epochs(2)
        later = self.observe(7200)
        new = [text for key, text in later.items() if key not in first]
        self.assertEqual(len(new), 1)
        self.assertTrue(new[0].startswith("잔향 제거 켬 — "), new[0])
        persisted = progress._read_observation_state(self.state)
        self.assertTrue(persisted["outbox"][0]["text"].startswith("잔향 줄임 — "))  # no retroactive rewrite

    def test_an_unregistered_run_gets_the_register_line_on_its_first_event_and_final_only(self):
        self.register()
        other = self.run_spec("stray-run")
        first = self.observe(3600, other)
        (text,) = first.values()
        self.assertIn("정본 이름 없음: run을 정본에 등록; `hearting run experiment_catalog register --group-name <묶음> "
                      "--condition-name <조건> --run stray-run`로 등록하면", text)   # the command, while the notice stays one part
        self.assertTrue(text.startswith("정본 이름 없음"))
        self.epochs(2)
        second = self.observe(7200, other)
        newer = [t for k, t in second.items() if k not in first]
        self.assertEqual(len(newer), 1)
        self.assertNotIn("정본 이름 없음", newer[0])  # not repeated on every checkpoint
        self.epochs(3)
        final = self.observe(14400, {**other, "status": "succeeded", "ended_at": 14400}, final=True)
        self.assertTrue(any("정본 이름 없음" in t for k, t in final.items() if k.find("final") >= 0), final)

    def test_a_broken_catalog_changes_nothing_and_holds_nothing_back(self):
        path = self.catalog.catalog_path(self.artifact)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("{not json", encoding="utf-8")
        texts = self.observe(3600)
        (text,) = texts.values()
        self.assertTrue(text.startswith("실행=name-run"), text)

    def test_a_checkpoint_with_no_new_evaluation_point_is_quiet_but_still_published(self):
        self.register()
        keys = set(self.observe(3600))
        self.assertEqual(len(keys), 1)
        quiet = self.observe(7200)  # 50 % slot, same epoch and value
        self.assertEqual(set(quiet) - keys, set())
        persisted = progress._read_observation_state(self.state)
        self.assertEqual(persisted["last_checkpoint_at"], 7200.0)  # the schedule moved on
        record = progress.read_public_run_record(self.artifact, "name-run")
        self.assertEqual(record["last_checkpoint"]["at"], 7200.0)  # and the public record the board reads is current
        told = persisted["notified_decision_point"]
        self.assertEqual({k: told[k] for k in ("metric", "epoch", "value")}, {"metric": "SISNRi", "epoch": 1, "value": 11.0})
        self.epochs(2)
        news = set(self.observe(10800)) - keys
        self.assertEqual(len(news), 1)  # a new epoch is a new decision point
        self.epochs(2)
        self.assertEqual(set(self.observe(14400)) - keys - news, set())  # and then quiet again

    def append_point(self, epoch, value):
        with (self.output / "logs" / "epochs.jsonl").open("a") as handle:
            handle.write(json.dumps({"epoch": epoch, "split": "valid", "losses": {"SISNRi": value}}) + "\n")

    def test_out_of_order_new_result(self):
        """RV-PR1607-1113 #1: epochs 1 and 3 were told; epoch 2 arriving afterwards (here a new best) is news."""
        self.register()
        self.append_point(3, 13.0)
        keys = set(self.observe(3600))
        self.assertEqual(len(keys), 1)
        self.append_point(2, 25.0)
        late = set(self.observe(7200)) - keys
        self.assertEqual(len(late), 1, "a first evaluation of an earlier epoch went untold")
        summary = progress._read_observation_state(self.state)["observation"]["summary"]
        self.assertEqual((summary["best"]["epoch"], summary["latest"]["epoch"]), (2, 3))  # the latest point did not move
        self.assertEqual(set(self.observe(10800)) - keys - late, set())  # and nothing new afterwards is quiet again

    def test_a_corrected_earlier_epoch_is_news(self):
        """An earlier epoch's value rewritten (not the latest one) is a new evaluation as well."""
        self.register()
        self.append_point(3, 13.0)
        keys = set(self.observe(3600))
        self.append_point(1, 12.5)  # epoch 1 corrected from 11.0; the latest (epoch 3) stays 13.0
        self.assertEqual(len(set(self.observe(7200)) - keys), 1)

    def _drop_told_digest(self):
        """A state saved before the evaluation digest existed: the told point is `{metric, epoch, value}` only."""
        state = json.loads(self.state.read_text())
        told = state["notified_decision_point"]
        told.pop("points")
        self.assertEqual(set(told), {"metric", "epoch", "value"})
        self.state.write_text(json.dumps(state))

    def test_a_state_saved_before_the_digest_with_nothing_new_stays_quiet(self):
        """RV-PR1607-R2-1113: right after the install, an old told point equal to the latest is not news; the
        digest is filled in quietly, and a late earlier epoch afterwards is told as before."""
        self.register()
        run = self.run_spec()
        run["observation"]["time_budget"] = {"seconds": 28800}  # slots at 2880, 7200, 14400, 21600 s
        self.append_point(3, 13.0)
        keys = set(self.observe(3600, run))
        self.assertEqual(len(keys), 1)
        self._drop_told_digest()
        self.assertEqual(set(self.observe(7200, run)) - keys, set(), "an old state with no new evaluation was told")
        told = progress._read_observation_state(self.state)["notified_decision_point"]
        self.assertEqual(({k: told[k] for k in ("metric", "epoch", "value")}, len(told.get("points") or "")),
                         ({"metric": "SISNRi", "epoch": 3, "value": 13.0}, 16))  # the digest was filled in
        self.assertEqual(set(self.observe(14400, run)) - keys, set())  # and the next checkpoint is quiet too
        self.append_point(2, 25.0)  # a first evaluation of an earlier epoch; the latest (epoch 3) stays
        self.assertEqual(len(set(self.observe(21600, run)) - keys), 1)

    def test_a_state_saved_before_the_digest_with_a_new_point_is_told(self):
        self.register()
        keys = set(self.observe(3600))
        self._drop_told_digest()
        self.append_point(2, 12.0)  # the latest point moved from 11.0@1
        news = set(self.observe(7200)) - keys
        self.assertEqual(len(news), 1)
        told = progress._read_observation_state(self.state)["notified_decision_point"]
        self.assertEqual((told["epoch"], told["value"], len(told.get("points") or "")), (2, 12.0, 16))
        self.assertEqual(set(self.observe(10800)) - keys - news, set())

    def test_unconfirmed_runs_keep_their_checkpoints(self):
        # no catalog at all
        keys = set(self.observe(3600))
        self.assertEqual(len(set(self.observe(7200)) - keys), 1)
        # a catalog that does not declare the metric for this run: the run's own decision metric is absent
        self.register({"groups": [{"display_name": "G", "goal": "g"}],
                       "conditions": [{"display_name": "미선언 조건", "group": "G", "refs": {"runs": [{"run_id": "name-run"}]}}]})
        again = self.observe(10800)
        self.assertEqual(len(set(again) - keys), 2)  # both new slots are told: nothing was declared, nothing goes quiet

    def test_a_declared_metric_the_run_never_reported_keeps_its_checkpoints(self):
        self.register()
        (self.output / "logs" / "epochs.jsonl").write_text("")
        keys = set(self.observe(3600))
        self.assertEqual(len(keys), 1)
        self.assertEqual(len(set(self.observe(7200)) - keys), 1)  # no value yet is "unknown", not "nothing new"

    def test_an_old_state_without_the_remembered_point_alerts_once_and_keeps_its_queue(self):
        self.register()
        keys = set(self.observe(3600))
        state = json.loads(self.state.read_text())
        state.pop("notified_decision_point")
        self.state.write_text(json.dumps(state))
        again = self.observe(7200)
        self.assertEqual(len(set(again) - keys), 1)  # "nothing told yet" for the metric: the next checkpoint is told
        persisted = progress._read_observation_state(self.state)
        self.assertEqual([item["kind"] for item in persisted["outbox"]], ["checkpoint", "checkpoint"])
        self.assertEqual(persisted["outbox"][0]["key"], state["outbox"][0]["key"])  # the queue was moved or rewritten by nothing


class HiddenSixHourNoticeKeyTest(unittest.TestCase):
    """A six-hour attention told once and then hidden from the notice text does not make the
    same text a new notice (a new delivery id wakes the session) when only it moves.  Swallowing
    a notice is worse than one more copy: right after the first notice, or across an install,
    the same text may go at most once more in a run, and nothing the text did not say is held back.

    An unplanned 70-step run whose counter rises at 60, 420, 480, 1021 and 1061 s: the ETA
    over six hours stands at 420 and again, with another episode, around 1040.  The real
    observer reads the run's own files; only the delivery (`session_notice.notify`) is a stand-in.
    """
    RISES = (60, 420, 480, 1021, 1061)

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.output = self.root / "run"
        (self.output / "logs").mkdir(parents=True)
        (self.root / "artifact").mkdir()
        self.registered, self.parts, self.failing, self.texts = {}, set(), False, {}
        self.now = 0.0
        for patch in (mock.patch.object(progress, "_observation_state_path",
                                        return_value=self.root / "state.json"),
                      mock.patch("session_notice.notify", side_effect=self.notify)):
            patch.start()
            self.addCleanup(patch.stop)

    def notify(self, *_a, **kw):
        if self.failing:
            raise OSError("delivery store unavailable")
        event, part = kw["key"].split(":claude:")[0].rsplit(":", 1)
        self.registered.setdefault(event, self.now)
        self.texts[event] = self.texts.get(event, "") + kw["text"]
        self.parts.add((event, int(part)))
        return {"state": "acked"}  # every notice reaches the session and is acked

    def losses(self, *values):
        (self.output / "logs" / "epochs.jsonl").write_text("".join(json.dumps(
            {"epoch": epoch, "split": "valid", "losses": {"loss": value}}) + "\n"
            for epoch, value in enumerate(values, 1)))

    def run_spec(self, rules=({"metric": "loss", "op": "gt", "threshold": 2},)):
        return {"run_id": "rule-run", "started_at": 0, "artifact_root": str(self.root / "artifact"),
                "route_id": "r", "node": "train", "notify": {"harness": "claude", "id": "owner"},
                "progress_file": str(self.root / "progress.json"), "rules": list(rules),
                "observation": {"keys": {"valid": ["loss"]}}}

    def look(self, run, now, interval=60.0):
        self.now = float(now)
        done = [at for at in self.RISES if at <= now]
        (self.root / "progress.json").write_text(json.dumps(
            {"schema_version": 1, "run_id": "rule-run", "node": "train", "completed": len(done),
             "total": 70, "unit": "step", "updated_at": done[-1] if done else 0}))
        read = progress.read_progress(run, now)
        progress.observe_experiment(run, self.root / "registry.json", now, root=str(self.output),
            row_key="run", started_at=0, poll_interval_seconds=interval, alive=True,
            progress={key: read[key] for key in ("completed", "total", "unit", "updated_at", "age_s")})

    def told(self):
        return sorted(self.registered.values())  # one entry per new event id, not per time

    def state(self, change=None):
        path = self.root / "state.json"
        state = json.loads(path.read_text())
        if change:
            change(state)
            path.write_text(json.dumps(state))
        return state

    @staticmethod
    def old_key(attention, episode):
        """The key an earlier release counts: every attention, the six-hour one included."""
        identities = [progress.attention_identity(item, episode) for item in attention]
        return "attention:run:" + hashlib.sha256(json.dumps(identities, sort_keys=True, separators=(
            ",", ":"), ensure_ascii=False).encode()).hexdigest()[:16]

    def at_most_once_more(self, first, more=1):
        """The first notice at `first`, then at most one more id for the same text."""
        told = self.told()
        self.assertEqual(told[0], first, self.registered)
        self.assertLessEqual(len(told), 1 + more, self.registered)

    def as_earlier_release(self, state, *, field=True):
        """The state an earlier release leaves: the key that counts the six-hour attention,
        no other mark (and before v4.85.0 no `six_hour_told`)."""
        state["event_keys"] = [self.old_key(state["observation"]["attention"], state["eta_attention"])]
        if not field:
            state.pop("six_hour_told", None)

    def test_a_rule_already_told_is_not_told_again_whenever_the_reads_fall(self):
        # One 60 s read from 0 or 19 s (when a supervisor started), or 20 s direct calls.
        for start, step, told in ((0, 60, [0.0, 420.0]), (19, 60, [19.0, 439.0]), (0, 20, [0.0, 420.0])):
            with self.subTest(start=start, step=step):
                self.setUp()
                self.losses(3.0)
                run = self.run_spec()
                for now in range(start, 1301, step):
                    self.look(run, now, interval=float(step))
                # The rule at the start, the six-hour ETA once; its later episode is hidden and
                # the rule's text again is no new notice (main: 1039 and 1040).
                self.assertEqual(self.told(), told, self.registered)

    def test_a_rule_first_told_with_the_six_hour_attention_is_not_told_again(self):
        # The rule stands first at the read where the six-hour ETA stands (439); also from the
        # state an earlier release left there (installed while the run goes on).
        for earlier in (None, "v4.85.0", "v4.84.7"):
            with self.subTest(earlier=earlier):
                self.setUp()
                self.losses(1.0)
                run = self.run_spec()
                for now in range(19, 1301, 60):
                    if now == 439:
                        self.losses(1.0, 3.0)
                    self.look(run, now)
                    if now == 439 and earlier:
                        self.state(lambda state: self.as_earlier_release(state, field=earlier == "v4.85.0"))
                # The next read may say the rule alone once more (main: 499 and 1039 again).
                # From before v4.85.0 (no `six_hour_told`), the six-hour ETA back at 1039 once more too.
                self.at_most_once_more(439.0, 2 if earlier == "v4.84.7" else 1)
                told = len(self.told())
                # A new attention unrelated to the hidden one is told at once, as before.
                run["rules"].append({"metric": "loss", "op": "gt", "threshold": 1})
                self.look(run, 1339)
                self.assertEqual(self.told()[told:], [1339.0], self.registered)

    def test_a_carried_round_after_a_combined_first_notice_tells_nothing_new(self):
        # The declared rule and eta-over-plan stand together by the 379 read;
        # a carried round (its output folder not there to read) and the next
        # real read after it must not send the same attention again under a
        # changed digest.
        self.RISES = (60, 360)
        self.losses(1.0)
        run = {**self.run_spec(), "planned_seconds": 2900}
        for now in range(19, 320, 60):
            self.look(run, now)
        self.losses(1.0, 3.0)
        self.look(run, 379)
        told_at_combined = self.told()
        self.assertIn(379.0, told_at_combined, self.registered)
        self.now = 439.0
        carried = progress.observe_experiment(run, self.root / "registry.json", 439,
                                              root=str(self.root / "not-there"), row_key="run",
                                              started_at=0)["observation"]
        self.assertEqual((carried["at"], carried["reached"]), (439, 2))  # judged, on the carried value
        self.look(run, 499)
        self.assertEqual(self.told(), told_at_combined, self.registered)

    def test_the_six_hour_attention_told_before_v4_85_is_not_told_again(self):
        # v4.84.7 told the rule at 19 and the rule with the six-hour ETA at 439, and kept no
        # `six_hour_told`; this release reads from 499 on, where the ETA clears and comes back.
        self.losses(3.0)
        run = self.run_spec()
        for now in range(19, 1301, 60):
            self.look(run, now)
            if now == 439:
                self.state(lambda state: state.update(event_keys=[*state["event_keys"][:1], self.old_key(
                    state["observation"]["attention"], state["eta_attention"])]) or state.pop("six_hour_told"))
        # The six-hour ETA coming back at 1039 may be told once more (no `six_hour_told` kept).
        self.assertEqual(self.told()[:2], [19.0, 439.0], self.registered)
        self.assertLessEqual(len(self.told()), 3, self.registered)

    def test_a_rule_told_by_v4_85_while_the_six_hour_attention_was_hidden_is_not_told_again(self):
        # v4.85.0 told rule A under the key that counted the hidden six-hour attention; another
        # attention then stood for a while and cleared before this release reads.
        self.losses(3.0)
        run = self.run_spec()
        self.RISES = tuple(range(7 * 3600 - 60, 7 * 3600 + 200, 60))  # still rising
        self.look(run, 7 * 3600)
        self.look(run, 7 * 3600 + 60)
        def earlier(state):
            attention = state["observation"]["attention"]
            state["event_keys"] = [self.old_key(attention, state["eta_attention"])]
            state["observation"]["attention"] = [attention[0], {"kind": "progress-stagnation",
                                                 "episode_id": "e1"}, *attention[1:]]
        self.state(earlier)
        for now in range(7 * 3600 + 120, 7 * 3600 + 400, 60):
            self.look(run, now)
        self.at_most_once_more(7 * 3600.0)

    def test_the_next_read_with_the_six_hour_attention_still_standing_tells_nothing_new(self):
        # Past six hours both stand at the first read; the next read hides the six-hour one.
        self.losses(3.0)
        run = self.run_spec()
        self.RISES = (7 * 3600 - 60, 7 * 3600, 7 * 3600 + 60, 7 * 3600 + 120)  # still rising
        for now in (7 * 3600, 7 * 3600 + 60, 7 * 3600 + 120, 7 * 3600 + 180):
            self.look(run, now)
        self.at_most_once_more(7 * 3600.0)

    def test_an_attention_the_text_left_out_is_told_when_it_gets_in(self):
        # At 439 the notice's text lists three attentions (non-finite value, worsening, six-hour
        # ETA) and leaves out the rule; at 499 the ETA clears and the rule gets into the text.
        for long_path in (False, True):  # one part, and a notice split into 600-character parts
            with self.subTest(long_path=long_path):
                self.setUp()
                if long_path:
                    self.output = self.root / ("o" * 200) / ("p" * 200) / "run"
                    (self.output / "logs").mkdir(parents=True)
                self.losses(1.0)
                run = self.run_spec()
                for now in range(19, 560, 60):
                    if now == 439:
                        self.losses(1.0, float("nan"), 1.5, 2.0, 2.5)
                    self.look(run, now)
                self.assertEqual(self.told(), [439.0, 499.0], self.registered)
                self.assertEqual(max(part for _, part in self.parts) > 1, long_path, self.parts)

    def test_a_rule_held_in_a_notice_that_was_never_received_is_still_told(self):
        self.RISES = tuple(range(7 * 3600 - 60, 7 * 3600 + 400, 60))  # still rising
        for dropped in (False, True):
            with self.subTest(dropped=dropped):
                self.setUp()
                self.losses(3.0)
                run = self.run_spec()
                self.failing = True   # the first notice (six-hour + rule) is not registered
                self.look(run, 7 * 3600)
                self.look(run, 7 * 3600 + 60)
                if dropped:  # later notices pushed it out of the 32-entry queue, never received
                    self.state(lambda state: state.update(outbox=state["outbox"][1:]))
                self.failing = False
                self.look(run, 7 * 3600 + 120)
                self.look(run, 7 * 3600 + 180)
                # The rule reaches the session: with the original, at most once more on its own.
                told = self.told()
                self.assertTrue(told and told[0] == 7 * 3600 + 120.0, self.registered)
                self.assertLessEqual(len(told), 2 - dropped, self.registered)
                self.assertTrue(any("declared-rule" in self.texts[key] for key in self.registered), self.texts)

    def test_a_broken_earlier_observation_does_not_stop_a_new_notice(self):
        for broken in (42, [{"kind": []}], "bad", [42, None, {}]):
            with self.subTest(broken=broken):
                self.setUp()
                self.losses(1.0)
                run = self.run_spec()
                self.look(run, 0)
                self.state(lambda state: state["observation"].update(attention=broken))
                self.losses(1.0, 3.0)
                self.look(run, 60)
                self.look(run, 120)
                self.assertEqual(self.told(), [60.0], self.registered)
                self.assertIsInstance(self.state()["observation"]["attention"], list)

if __name__ == "__main__":
    unittest.main()
