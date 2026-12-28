#!/usr/bin/env python3
"""Cross-root moves on isolated roots; no real TF registries or payloads."""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
import hashlib
import gzip
import importlib.util
import errno
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).parent))
import artifact_cross_root_move as X
import artifact_manifest_copies as Copies
import artifact_producer as P
import artifact_campaign as C
import artifact_locator as L
import artifact_meta as Meta
import artifact_reader as Reader
import artifact_workflow_groups as W

spec = importlib.util.spec_from_file_location("cross_move_fixture", Path(__file__).with_name("artifact_producer.test.py"))
F = importlib.util.module_from_spec(spec)
spec.loader.exec_module(F)
spec = importlib.util.spec_from_file_location("cross_move_request_fixture", Path(__file__).with_name("artifact_request.test.py"))
Q = importlib.util.module_from_spec(spec)
spec.loader.exec_module(Q)


def snapshot(root):
    return {str(p.relative_to(root)): (p.lstat().st_mtime_ns,
            os.readlink(p) if p.is_symlink() else p.read_bytes() if p.is_file() else None)
            for p in [root, *sorted(root.rglob("*"))]}


class CrossRootMoveFixture:
    def setUp(self):
        super().setUp()
        transfer = mock.patch.object(X, "_same_device", return_value=False)
        transfer.start()
        self.addCleanup(transfer.stop)
        self.source = self.root
        self.activate()
        self.target = Path(self._tmp.name) / "target"
        self.target.mkdir()
        self.root = self.target
        P.activate(self.target, repository_id="repo_" + "d" * 32, artifact_root_id="root_" + "e" * 32,
                   w7={"campaign_id": "camp_" + "c" * 32})
        self.root = self.source
        self.dst = self.make(self.target, "collision", closed=False)
        self.src = self.make(self.source, "collision", closed=True)

    def make(self, root, slug, *, closed=False, parent=None):
        previous, self.root = self.root, root
        try:
            route, path = self.route(slug=slug, gate_source=slug)
            result = P.begin(root, route_file=path, capability="autopilot-code", intensity="direct",
                             campaign_key="same-key", parent_cycle_id=parent)
            self.write_output(result)
            if closed:
                self.close(route, path)
                P.finalize(root, cycle_id=result["cycle_id"])
            return dict(result, route_file=str(path))
        finally:
            self.root = previous

    def move(self, **kwargs):
        return P.cycle_move(self.source, source_campaign=self.src["campaign_id"],
                            target_artifact_root=self.target, campaign=self.dst["campaign_id"], **kwargs)


class PackedSnapshotMoveTest(CrossRootMoveFixture, F.ProducerTestBase):
    def older_snapshot(self):
        cycle_dir = Path(self.src["cycle_dir"])
        self.write_output(self.src, "plans/cycle/first-update.md", b"first update\n")
        self.assertEqual(P.refresh_cycle(self.source, self.src["cycle_id"], trigger="explicit")["status"], "emitted")
        revision = json.loads((cycle_dir / "manifest.json").read_bytes())["manifest_revision_id"]
        path = P.artifact_lifecycle.manifest_snapshot_path(self.source, self.src["cycle_id"], revision)
        self.write_output(self.src, "plans/cycle/second-update.md", b"second update\n")
        self.assertEqual(P.refresh_cycle(self.source, self.src["cycle_id"], trigger="explicit")["status"], "emitted")
        return path, path.read_bytes()

    def sweep(self, root):
        with mock.patch.object(Copies, "PACK_MIN_BYTES", 1):
            self.assertGreater(P.refresh_sweep(root, trigger="turn-end")["packed"], 0)

    def test_move_carries_a_packed_revision_to_target_history(self):
        path, raw = self.older_snapshot()
        self.sweep(self.source)
        packed = Copies.packed_path(path)
        self.assertFalse(path.exists())
        self.assertEqual(Copies.read_bytes(packed), raw)

        moved = self.move()
        self.assertEqual(moved["status"], "moved")
        packed_rel = packed.relative_to(self.source)
        self.assertIn(packed_rel.as_posix(), moved["support_inventory"])
        self.assertEqual(Copies.read_bytes(self.target / packed_rel), raw)
        self.assertEqual(P.artifact_lifecycle.find_manifest_snapshot(
            self.target, self.src["cycle_id"], manifest_revision_id=path.stem), json.loads(raw))

    def test_move_resumes_after_the_target_packs_a_planned_plain_revision(self):
        path, raw = self.older_snapshot()

        def stop(phase):
            if phase == "metadata":
                raise RuntimeError("stop before cleanup")

        with mock.patch.object(X, "_fault", side_effect=stop), self.assertRaisesRegex(RuntimeError, "stop before cleanup"):
            self.move()
        relative = path.relative_to(self.source)
        journal = next((self.source / X.JOURNALS).glob("*.json"))
        self.assertIn(relative.as_posix(), json.loads(journal.read_bytes())["target_controls"])
        target_copy = self.target / relative
        self.assertEqual(target_copy.read_bytes(), raw)
        self.sweep(self.target)
        self.assertFalse(target_copy.exists())
        self.assertEqual(Copies.read_bytes(target_copy), raw)

        packed = Copies.packed_path(target_copy)
        encoded = packed.read_bytes()
        try:
            packed.write_bytes(gzip.compress(raw + b" "))
            with self.assertRaisesRegex(P.ProducerError, "target control collision"):
                self.move()
            self.assertTrue(Path(self.src["cycle_dir"]).exists())
        finally:
            packed.write_bytes(encoded)

        self.assertEqual(self.move()["status"], "moved")
        self.assertFalse(Path(self.src["cycle_dir"]).exists())
        self.assertEqual(P.artifact_lifecycle.find_manifest_snapshot(
            self.target, self.src["cycle_id"], manifest_revision_id=path.stem), json.loads(raw))

    def test_packed_move_control_cannot_be_hidden_by_the_plain_copy(self):
        path, raw = self.older_snapshot()
        self.assertTrue(Copies.pack(path))
        packed = Copies.packed_path(path)
        source_encoded = packed.read_bytes()
        relative = packed.relative_to(self.source)
        source_dir = Path(self.src["cycle_dir"])

        def stop(phase):
            if phase == "metadata":
                raise RuntimeError("stop before cleanup")

        with mock.patch.object(X, "_fault", side_effect=stop), self.assertRaisesRegex(RuntimeError, "stop before cleanup"):
            self.move()
        journal = next((self.source / X.JOURNALS).glob("*.json"))
        self.assertIn(relative.as_posix(), json.loads(journal.read_bytes())["target_controls"])
        target_packed = self.target / relative
        target_plain = self.target / path.relative_to(self.source)
        self.assertEqual(gzip.decompress(target_packed.read_bytes()), raw)
        for plain, zipped in ((raw, raw + b" "), (raw + b" ", raw)):
            with self.subTest(plain_matches=plain == raw):
                target_plain.write_bytes(plain)
                target_packed.write_bytes(gzip.compress(zipped))
                with self.assertRaisesRegex(P.ProducerError, "target control collision"):
                    self.move()
                self.assertTrue(source_dir.is_dir())
                self.assertEqual(packed.read_bytes(), source_encoded)
                self.assertEqual(target_plain.read_bytes(), plain)
                self.assertEqual(gzip.decompress(target_packed.read_bytes()), zipped)

        target_packed.unlink()
        target_plain.write_bytes(raw)
        self.assertEqual(self.move()["status"], "moved")
        self.assertFalse(source_dir.exists())


class CrossRootMoveTest(CrossRootMoveFixture, F.ProducerTestBase):
    def test_eight_cycles_merge_snapshots_support_ids_and_target_work(self):
        second = self.make(self.source, "second-collision", closed=True)
        target_second = self.make(self.target, "second-collision")
        extra = [self.make(self.source, "extra-" + str(i), closed=i % 2 == 0) for i in range(6)]
        selected = [self.src, second, *extra]
        manifests = {}
        for row in selected:
            path = Path(row["cycle_dir"]) / "manifest.json"
            if path.exists():
                manifests[row["cycle_id"]] = path.read_bytes()
        live_route = Path(self.dst["route_file"]).read_bytes()
        live_record = P.cycle_record_path(self.target, self.dst["cycle_id"]).read_bytes()
        source_routes = {row["route_file"]: Path(row["route_file"]).read_bytes() for row in selected}
        out = self.move()
        self.assertEqual(len(out["cycle_ids"]), 8)
        if os.environ.get("HEARTING_CROSS_MOVE_TEST_EVIDENCE"):
            Path(os.environ["HEARTING_CROSS_MOVE_TEST_EVIDENCE"]).write_text(json.dumps(out, indent=2, sort_keys=True) + "\n")
        self.assertNotIn(self.src["campaign_id"], [row["campaign_id"] for row in P.list_campaign_summaries(self.source)])
        self.assertIn(self.dst["campaign_id"], [row["campaign_id"] for row in P.list_campaign_summaries(self.target)])
        self.assertEqual(P.read_campaign(self.target, self.dst["campaign_id"])["cycles"],
                         [self.dst["cycle_id"], target_second["cycle_id"], *[row["cycle_id"] for row in selected]])
        self.assertEqual(C.campaign_state(self.source, Path(self.src["cycle_dir"]).parent / "campaign.json").state, "superseded")
        for row in selected:
            record = P.read_cycle_record(self.target, row["cycle_id"])
            landed = P.cycle_dir(self.target, record["campaign_id"], row["cycle_id"], record)
            if row in [self.src, second]:
                self.assertTrue(landed.name.endswith("-2"))
            if row["cycle_id"] in manifests:
                before = json.loads(manifests[row["cycle_id"]])
                after = json.loads((landed / "manifest.json").read_bytes())
                self.assertEqual(before["events"], after["events"])
                self.assertEqual(before["artifact_revisions"], after["artifact_revisions"])
                preserved = P.producer_dir(self.target) / "manifests" / row["cycle_id"] / (before["manifest_revision_id"] + ".json")
                self.assertEqual(preserved.read_bytes(), manifests[row["cycle_id"]])
            self.assertFalse(Path(row["cycle_dir"]).exists())
            self.assertEqual(Path(row["route_file"]).read_bytes(), source_routes[row["route_file"]])
            self.assertFalse((self.target / ".runtime/routes" / Path(row["route_file"]).name).exists())
        self.assertEqual(Path(self.dst["route_file"]).read_bytes(), live_route)
        self.assertEqual(P.cycle_record_path(self.target, self.dst["cycle_id"]).read_bytes(), live_record)
        before = snapshot(self.target)
        self.assertEqual(self.move()["operation_id"], out["operation_id"])
        self.assertEqual(snapshot(self.target), before)
        self.assertTrue(any("routes/" in name for name in out["support_inventory"]))

    def test_dry_run_and_historical_read_are_observational_writers_stay_local(self):
        before = [snapshot(self.source), snapshot(self.target)]
        plan = self.move(dry_run=True)
        self.assertTrue(plan["dry_run"])
        self.assertEqual([snapshot(self.source), snapshot(self.target)], before)
        self.move()
        before = [snapshot(self.source), snapshot(self.target)]
        result = L.resolve_historical(self.source, self.src["cycle_id"])
        self.assertEqual(result["original"]["cycle_id"], self.src["cycle_id"])
        self.assertEqual(result["canonical"]["artifact_root"], str(self.target))
        campaign = L.resolve_historical(self.source, self.src["campaign_id"])
        self.assertEqual(campaign["original"]["campaign_id"], self.src["campaign_id"])
        self.assertEqual(campaign["canonical"]["campaign_id"], self.dst["campaign_id"])
        for selector, value in [("--cycle", self.src["cycle_id"]), ("--campaign", self.src["campaign_id"])]:
            proc = subprocess.run([sys.executable, str(Path(Reader.__file__)), "resolve", "--artifact-root", str(self.source), selector, value], capture_output=True, text=True)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual(json.loads(proc.stdout)["resolution"], "relocated")
        old = str(Path(self.src["cycle_dir"]).relative_to(self.source) / "artifacts/plans/cycle/plan.md")
        self.assertEqual(Reader.resolve_path(self.source, old)["resolution"], "relocated")
        self.assertEqual([snapshot(self.source), snapshot(self.target)], before)
        with self.assertRaises(P.ProducerError):
            P.cycle_move(self.source, self.src["cycle_id"], no_parent=True)
        # Replaying a finished result after a move is harmless local work;
        # it grants no write to the destination and recreates no source payload.
        replay = P.finalize(self.source, cycle_id=self.src["cycle_id"])
        self.assertEqual(replay["status"], "already-sealed")
        self.assertFalse(Path(self.src["cycle_dir"]).exists())
        self.assertNotIn("deleted_at", P.read_cycle_record(self.source, self.src["cycle_id"]))
        self.assertEqual(snapshot(self.target), before[1])

    def test_retry_after_every_publication_phase_preserves_new_membership(self):
        for phase in ["stage", "publish", "metadata", "closure", "source-cleanup", "history"]:
            with self.subTest(phase=phase):
                # Each phase starts a fresh isolated operation, not a manual journal edit.
                source = self.make(self.source, "retry-" + phase, closed=False)
                def fail(point):
                    if point == phase:
                        raise RuntimeError("injected " + phase)
                with mock.patch.object(X, "_fault", side_effect=fail), self.assertRaises(RuntimeError):
                    P.cycle_move(self.source, source["cycle_id"], target_artifact_root=self.target, campaign=self.dst["campaign_id"])
                extra = self.make(self.target, "concurrent-" + phase)
                result = P.cycle_move(self.source, source["cycle_id"], target_artifact_root=self.target, campaign=self.dst["campaign_id"])
                self.assertEqual(result["status"], "moved")
                self.assertIn(extra["cycle_id"], P.read_campaign(self.target, self.dst["campaign_id"])["cycles"])
                self.assertEqual(P.cycle_move(self.source, source["cycle_id"], target_artifact_root=self.target, campaign=self.dst["campaign_id"])["operation_id"], result["operation_id"])

    def test_attachments_symlinks_and_replay_no_duplicate(self):
        directory = self.source / "campaigns/unregistered"
        (directory / "dev_logs/sub").mkdir(parents=True)
        (directory / "dev_logs/sub/log.md").write_bytes(b"attached log")
        (Path(self.src["cycle_dir"]) / "artifacts/link").symlink_to("/nonexistent/external")
        out = self.move(attach_logs=[str(directory) + "=" + self.src["cycle_id"]])
        dest = self.target / out["attachments"][0]["target"]
        self.assertEqual((dest / "sub/log.md").read_bytes(), b"attached log")
        record = P.read_cycle_record(self.target, self.src["cycle_id"])
        cycle = P.cycle_dir(self.target, record["campaign_id"], self.src["cycle_id"], record)
        self.assertEqual(os.readlink(cycle / "artifacts/link"), "/nonexistent/external")
        rel = str((directory / "dev_logs/sub/log.md").relative_to(self.source))
        self.assertEqual(Reader.resolve_path(self.source, rel)["absolute"], str(dest / "sub/log.md"))
        self.assertEqual(self.move(attach_logs=[str(directory) + "=" + self.src["cycle_id"]])["operation_id"], out["operation_id"])

    def test_changed_source_and_duplicate_identity_do_not_overwrite(self):
        def change(point):
            if point == "stage":
                (Path(self.src["cycle_dir"]) / "artifacts/new.md").write_text("new writer")
        with mock.patch.object(X, "_fault", side_effect=change), self.assertRaises(P.ProducerError):
            self.move()
        self.assertTrue(Path(self.src["cycle_dir"]).exists())
        # The durable stage copy remains; no source removal or silent overwrite.
        self.assertFalse(any((self.target / X.JOURNALS).rglob("new.md")))
        other = self.make(self.target, "duplicate")
        target_record = P.cycle_record_path(self.target, other["cycle_id"])
        P._write_cycle_record(self.source, dict(P.read_cycle_record(self.target, other["cycle_id"]), slug="foreign"), exclusive=True)
        before = target_record.read_bytes()
        with self.assertRaises(P.ProducerError):
            P.cycle_move(self.source, other["cycle_id"], target_artifact_root=self.target, campaign=self.dst["campaign_id"])
        self.assertEqual(target_record.read_bytes(), before)

    def test_satisfied_reopened_stream_is_preserved_then_superseded(self):
        path = Path(self.src["cycle_dir"]).parent / "campaign.json"
        C.close(self.source, path)
        C.reopen(self.source, path, reason="another cycle")
        prior = {p: p.read_bytes() for p in (path.parent / C.EVENTS_DIR).glob("*.json")}
        self.move()
        self.assertEqual(C.campaign_state(self.source, path).state, "superseded")
        for p, raw in prior.items():
            self.assertEqual(p.read_bytes(), raw)
        with self.assertRaises(C.CampaignError):
            C.reopen(self.source, path, reason="do not revive")

    def test_open_checkpoint_reservations_are_copied_with_history(self):
        marker = Path(os.environ["AGENT_HOME"]) / P.INTERIM_SUPPORT_MARKER
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text("fixture interim support")
        cycle = self.make(self.source, "checkpointed")
        checkpoint = P.checkpoint(self.source, cycle_id=cycle["cycle_id"], trigger="explicit")
        self.assertEqual(checkpoint["status"], "emitted", checkpoint)
        reservation = json.loads(P.reservation_path(self.source, cycle["cycle_id"]).read_bytes())
        out = P.cycle_move(self.source, cycle["cycle_id"], target_artifact_root=self.target, campaign=self.dst["campaign_id"])
        copied = json.loads(P.reservation_path(self.target, cycle["cycle_id"]).read_bytes())
        self.assertEqual(copied["cycle_id"], reservation["cycle_id"])
        self.assertEqual(copied.get("artifacts"), reservation.get("artifacts"))
        self.assertTrue(P.open_manifest_path(self.target, cycle["cycle_id"]).is_file())
        self.assertTrue(any("checkpoints/" in path for path in out["support_inventory"]))
        self.assertTrue(any("open-manifests/" in path for path in out["support_inventory"]))

    def test_local_dry_run_cli_keeps_control_and_payload_unchanged(self):
        before = snapshot(self.source)
        proc = subprocess.run([sys.executable, str(Path(P.__file__)), "cycle-move", "--artifact-root", str(self.source),
            "--target-artifact-root", str(self.source / "."), "--cycle", self.src["cycle_id"], "--no-parent", "--dry-run"],
            capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertTrue(json.loads(proc.stdout)["dry_run"])
        self.assertEqual(snapshot(self.source), before)

    def test_attachment_basename_and_existing_log_collisions(self):
        existing = Path(self.src["cycle_dir"]) / "artifacts/dev_logs/relocated/logs"
        existing.mkdir(parents=True)
        (existing / "kept.md").write_bytes(b"keep")
        attachments = []
        for parent in ["one", "two"]:
            directory = self.source / "campaigns" / parent / "logs"
            (directory / "dev_logs").mkdir(parents=True)
            (directory / "dev_logs/attached.md").write_text(parent)
            attachments.append(str(directory) + "=" + self.src["cycle_id"])
        out = self.move(attach_logs=attachments)
        self.assertEqual([Path(row["target"]).name for row in out["attachments"]], ["logs-2", "logs-3"])
        self.assertEqual(self.move(attach_logs=attachments)["attachments"], out["attachments"])

    def test_external_parent_and_root_qualified_manifest_routes(self):
        parent = self.src
        child = self.make(self.source, "external-parent-child", closed=True, parent=parent["cycle_id"])
        before = json.loads((Path(child["cycle_dir"]) / "manifest.json").read_bytes())
        out = P.cycle_move(self.source, child["cycle_id"], target_artifact_root=self.target, campaign=self.dst["campaign_id"])
        record = P.read_cycle_record(self.target, child["cycle_id"])
        after = json.loads((self.target / out["cycles"][0]["target"] / "manifest.json").read_bytes())
        self.assertEqual(after["routes"], before["routes"])
        self.assertEqual(after["artifact_root_id"], "root_" + "e" * 32)
        self.assertEqual(record["relocation"]["external_parent_root"], str(self.source))
        self.assertIsNone(P.read_cycle_record(self.target, parent["cycle_id"]))
        self.assertTrue(Path(parent["cycle_dir"]).exists())
        historical = X.historical_route_ids(self.source)
        self.assertIn(Path(child["route_file"]).stem, historical)
        self.assertNotIn(Path(parent["route_file"]).stem, historical)

    def test_stream_publish_response_loss_replays_one_terminal_event(self):
        original = C._publish_event
        def lost(*args):
            original(*args)
            raise RuntimeError("response lost")
        with mock.patch.object(C, "_publish_event", side_effect=lost), self.assertRaises(RuntimeError):
            self.move()
        result = self.move()
        self.assertEqual(result["status"], "moved")
        path = Path(self.src["cycle_dir"]).parent / "campaign.json"
        events = C.campaign_state(self.source, path).events
        self.assertEqual(sum(event["event_type"] == "campaign.superseded" for _, _, event in events), 1)
        pending = P.campaign_runtime_record(self.source, self.src["campaign_id"]) or {}
        self.assertFalse(pending.get("history_pending"))

    def test_real_cross_filesystem_copy(self):
        if not Path("/dev/shm").is_dir() or os.stat("/dev/shm").st_dev == os.stat(self.source).st_dev:
            self.skipTest("second writable filesystem unavailable")
        with tempfile.TemporaryDirectory(prefix="hearting-cx-", dir="/dev/shm") as directory:
            target = Path(directory)
            P.activate(target, repository_id="repo_" + "d" * 32, artifact_root_id="root_" + "e" * 32,
                       w7={"campaign_id": "camp_" + "c" * 32})
            destination = self.make(target, "cross-filesystem")
            out = P.cycle_move(self.source, self.src["cycle_id"], target_artifact_root=target, campaign=destination["campaign_id"])
            self.assertEqual((target / out["cycles"][0]["target"] / "artifacts/plans/cycle/plan.md").read_bytes(), b"plan body\n")

    def test_target_writer_appearing_after_admission_keeps_source(self):
        original = X._decision
        count = 0
        def observe(*args):
            nonlocal count
            count += 1
            if count >= 3:
                raise P.ProducerError("relocation-live-work", "new resource-run")
            return original(*args)
        with mock.patch.object(X, "_decision", side_effect=observe), self.assertRaises(P.ProducerError):
            self.move()
        self.assertTrue(Path(self.src["cycle_dir"]).exists())


class CorrectionMoveTest(CrossRootMoveTest):
    """Closed Round 1 delta; select this class's named cases, never inherited suite."""

    def logs(self, name="correction", nested=False, cycle=None):
        folder = self.source / "campaigns" / name
        logs = folder / ("artifacts/dev_logs" if nested else "dev_logs")
        (logs / "sub").mkdir(parents=True)
        (logs / "sub/a.md").write_bytes(b"original a")
        (logs / "sub/b.md").write_bytes(b"original b")
        return folder, logs, [str(folder) + "=" + (cycle or self.src)["cycle_id"]]

    def interrupted(self, point="metadata", **kwargs):
        def fault(phase):
            if phase == point:
                raise RuntimeError("response lost at " + point)
        with mock.patch.object(X, "_fault", side_effect=fault), self.assertRaises(RuntimeError):
            self.move(**kwargs)
        return json.loads(next((self.source / X.JOURNALS).glob("*.json")).read_bytes())

    def test_correction_two_logs_shapes_and_old_nested_paths(self):
        for nested in [False, True]:
            cycle = self.make(self.source, "shape-" + str(nested), closed=True)
            folder, logs, args = self.logs("shape-" + str(nested), nested, cycle)
            def run():
                return P.cycle_move(self.source, cycle["cycle_id"], target_artifact_root=self.target,
                                    campaign=self.dst["campaign_id"], attach_logs=args)
            out = run()
            landed = self.target / out["attachments"][0]["target"]
            self.assertEqual(out["attachments"][0]["logs_source"], str(logs))
            self.assertEqual(Reader.resolve_path(self.source, str((logs / "sub/a.md").relative_to(self.source)))["absolute"],
                             str(landed / "sub/a.md"))
            self.assertEqual(Reader.resolve_path(self.source, str(folder.relative_to(self.source)))["absolute"], str(landed))
            self.assertEqual(run()["operation_id"], out["operation_id"])
            (folder / "foreign-empty").mkdir()
            self.assertEqual(Reader.resolve_path(self.source, str(folder.relative_to(self.source)))["absolute"], str(folder))
            (folder / "foreign-empty").rmdir()
            (folder / "foreign.txt").write_text("successor")
            self.assertEqual(Reader.resolve_path(self.source, str(folder.relative_to(self.source)))["absolute"], str(folder))

    def test_correction_registered_attachment_refused(self):
        folder, logs, args = self.logs(nested=True)
        (folder / "artifacts/manifest.json").write_text("{}")
        with self.assertRaises(P.ProducerError):
            self.move(attach_logs=args)
        self.assertTrue((logs / "sub/a.md").exists())

    def test_correction_partial_cycle_and_logs_unlink_replay(self):
        for kind in ["cycle", "logs"]:
            cycle = self.make(self.source, "partial-" + kind, closed=True)
            folder, logs, args = self.logs("partial-" + kind, True, cycle)
            selected = Path(cycle["cycle_dir"]) if kind == "cycle" else logs
            original = Path.unlink
            deleted = []
            def partial(path, *a, **kw):
                result = original(path, *a, **kw)
                if selected in path.parents and not deleted:
                    deleted.append(str(path))
                    raise OSError("partial unlink response loss")
                return result
            def run():
                return P.cycle_move(self.source, cycle["cycle_id"], target_artifact_root=self.target,
                                    campaign=self.dst["campaign_id"], attach_logs=args)
            with mock.patch.object(Path, "unlink", partial), self.assertRaises(OSError):
                run()
            self.assertEqual(len(deleted), 1)
            journal = next(row for path in (self.source / X.JOURNALS).glob("*.json")
                           if (row := json.loads(path.read_bytes()))["cycles"][0]["cycle_id"] == cycle["cycle_id"])
            item = journal["cycles"][0] if kind == "cycle" else journal["attachments"][0]
            self.assertEqual(item["state"], "cleaning")
            self.assertEqual(run()["status"], "moved")
            record_before = P.cycle_record_path(self.target, cycle["cycle_id"]).read_bytes()
            self.assertEqual(run()["status"], "moved")
            self.assertEqual(P.cycle_record_path(self.target, cycle["cycle_id"]).read_bytes(), record_before)
            self.assertFalse(selected.exists())

    def test_correction_foreign_survivors_after_partial_cleanup_preserved(self):
        for change in ["new", "bytes", "identity"]:
            cycle = self.make(self.source, "foreign-" + change, closed=True)
            selected = Path(cycle["cycle_dir"])
            (selected / "artifacts/survivor.md").write_bytes(b"keep me")
            original = Path.unlink
            deleted = []
            def partial(path, *a, **kw):
                result = original(path, *a, **kw)
                if selected in path.parents and not deleted:
                    deleted.append(str(path))
                    raise OSError("partial cleanup")
                return result
            def run():
                return P.cycle_move(self.source, cycle["cycle_id"], target_artifact_root=self.target,
                                    campaign=self.dst["campaign_id"])
            with mock.patch.object(Path, "unlink", partial), self.assertRaises(OSError):
                run()
            survivor = selected / "artifacts/survivor.md"
            self.assertTrue(survivor.exists())
            if change == "new":
                survivor = selected / "artifacts/new-writer.md"
                survivor.write_bytes(b"foreign")
            elif change == "bytes":
                survivor.write_bytes(b"changed")
            else:
                temporary = survivor.with_name("replacement")
                temporary.write_bytes(survivor.read_bytes())
                temporary.replace(survivor)
            before = survivor.read_bytes()
            with self.assertRaises(P.ProducerError):
                run()
            self.assertEqual(survivor.read_bytes(), before)

    def test_correction_attachment_target_drift_keeps_source(self):
        for change in ["bytes", "delete", "symlink"]:
            cycle = self.make(self.source, "logs-drift-" + change, closed=True)
            folder, logs, args = self.logs("logs-drift-" + change, True, cycle)
            def mutate(phase):
                if phase == "metadata":
                    journals = [json.loads(p.read_bytes()) for p in (self.source / X.JOURNALS).glob("*.json")]
                    row = next(j for j in journals if j["cycles"][0]["cycle_id"] == cycle["cycle_id"])
                    path = self.target / row["attachments"][0]["target"] / "sub/a.md"
                    if change == "bytes":
                        path.write_bytes(b"wrong")
                    else:
                        path.unlink()
                        if change == "symlink":
                            path.symlink_to(logs / "sub/a.md")
            def run():
                return P.cycle_move(self.source, cycle["cycle_id"], target_artifact_root=self.target,
                                    campaign=self.dst["campaign_id"], attach_logs=args)
            with mock.patch.object(X, "_fault", side_effect=mutate), self.assertRaises(P.ProducerError):
                run()
            self.assertEqual((logs / "sub/a.md").read_bytes(), b"original a")
            with self.assertRaises(P.ProducerError):
                run()
            self.assertTrue(Path(cycle["cycle_dir"]).exists())

    def test_correction_manifest_only_routes_admitted_before_hash_support(self):
        manifest = Path(self.src["cycle_dir"]) / "manifest.json"
        doc = json.loads(manifest.read_bytes())
        doc["routes"].append(dict(doc["routes"][0], route_id="rt-manifest-only"))
        manifest.write_text(json.dumps(doc))
        for reason in ["owner-live", "resource-run", "human-gate", "finish-pending"]:
            observed = type("Evidence", (), {"resource_paths": set(), "open_paths": set(),
                "kept": lambda self, rid, *args: reason if rid == "rt-manifest-only" else None})()
            with mock.patch.object(X.authority, "relocation_admission", wraps=X.authority.relocation_admission), \
                 mock.patch("route_autoclose._Evidence", return_value=observed), self.assertRaises(P.ProducerError):
                self.move(dry_run=True)
        self.assertTrue(Path(self.src["cycle_dir"]).exists())

    def checkpoint_cycle(self, slug):
        marker = Path(os.environ["AGENT_HOME"]) / P.INTERIM_SUPPORT_MARKER
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text("fixture interim support")
        cycle = self.make(self.source, slug)
        self.assertEqual(P.checkpoint(self.source, cycle_id=cycle["cycle_id"], trigger="explicit")["status"], "emitted")
        return cycle

    def test_correction_preexisting_reservation_collision(self):
        cycle = self.checkpoint_cycle("preexisting-control")
        path = P.reservation_path(self.target, cycle["cycle_id"])
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b'{"artifacts": ["foreign-reservation"]}')
        before = path.read_bytes()
        with self.assertRaises(P.ProducerError):
            P.cycle_move(self.source, cycle["cycle_id"], target_artifact_root=self.target, campaign=self.dst["campaign_id"])
        self.assertEqual(path.read_bytes(), before)
        self.assertTrue(Path(cycle["cycle_dir"]).exists())

    def test_correction_controls_drift_and_exact_replay(self):
        for control in ["reservation", "open-manifest", "snapshot", "archive"]:
            for change in ["bytes", "delete"]:
                cycle = self.checkpoint_cycle("control-" + control + "-" + change) if control in {"reservation", "open-manifest"} else self.make(self.source, "control-" + control + "-" + change, closed=True)
                def run():
                    return P.cycle_move(self.source, cycle["cycle_id"], target_artifact_root=self.target, campaign=self.dst["campaign_id"])
                def stop(phase):
                    if phase == "metadata":
                        raise RuntimeError("before cleanup")
                with mock.patch.object(X, "_fault", side_effect=stop), self.assertRaises(RuntimeError):
                    run()
                row = next(j for p in (self.source / X.JOURNALS).glob("*.json")
                           if (j := json.loads(p.read_bytes()))["cycles"][0]["cycle_id"] == cycle["cycle_id"])
                if control == "reservation":
                    path = P.reservation_path(self.target, cycle["cycle_id"])
                elif control == "open-manifest":
                    path = P.open_manifest_path(self.target, cycle["cycle_id"])
                elif control == "snapshot":
                    path = P.artifact_lifecycle.manifest_snapshot_path(self.target, cycle["cycle_id"], row["cycles"][0]["prepared_manifest"]["manifest_revision_id"])
                else:
                    path = self.target / next(rel for rel in row["target_controls"] if "/historical/.runtime/routes/" in rel)
                original = path.read_bytes()
                if change == "bytes":
                    path.write_bytes(b"changed control")
                else:
                    path.unlink()
                with self.assertRaises(P.ProducerError):
                    run()
                self.assertTrue(Path(cycle["cycle_dir"]).exists())
                path.write_bytes(original)
                self.assertEqual(run()["status"], "moved")

    def test_correction_target_producer_progress_during_prepare_and_copy(self):
        progress = []
        original_tree, original_copy = X.tree, X.shutil.copytree
        source = Path(self.src["cycle_dir"])
        def inventory(path):
            if Path(path) == source and "hash" not in progress:
                extra = self.make(self.target, "during-hash")
                progress.append("hash")
                progress.append(extra["cycle_id"])
            return original_tree(path)
        def copy(*args, **kwargs):
            if "copy" not in progress:
                extra = self.make(self.target, "during-copy")
                progress.append("copy")
                progress.append(extra["cycle_id"])
            return original_copy(*args, **kwargs)
        with mock.patch.object(X, "tree", side_effect=inventory), mock.patch.object(X.shutil, "copytree", side_effect=copy):
            out = self.move()
        self.assertEqual(out["status"], "moved")
        members = P.read_campaign(self.target, self.dst["campaign_id"])["cycles"]
        self.assertIn(progress[1], members)
        self.assertIn(progress[3], members)

    def test_correction_history_response_loss_replay(self):
        self.interrupted("history")
        out = self.move()
        self.assertEqual(out["status"], "moved")
        self.assertEqual(self.move()["operation_id"], out["operation_id"])




class ClosedSourceMoveTest(CrossRootMoveFixture, F.ProducerTestBase):
    """A closed source campaign whose close reads its evidence from manifest bytes stays valid after the
    cycle's folder has left the source root: the copy is kept before the folder is published elsewhere."""

    def test_source_close_still_finds_its_evidence_after_the_folder_left(self):
        path = Path(self.src["cycle_dir"]).parent / "campaign.json"
        real = C._snapshot

        def without_repository(*args, **kwargs):
            value = real(*args, **kwargs)
            value.pop("repository_id", None)  # a close that binds each row to manifest bytes
            return value
        with mock.patch.object(C, "_snapshot", side_effect=without_repository):
            C.close(self.source, path, reason="done")
        row = {r["cycle_id"]: r for r in json.loads(
            sorted((path.parent / C.EVENTS_DIR).glob("*.json"))[0].read_text())["payload"]["snapshot"]["cycles"]
        }[self.src["cycle_id"]]
        shutil.rmtree(P.artifact_lifecycle.manifest_snapshot_dir(self.source, self.src["cycle_id"]),
                      ignore_errors=True)  # a cycle closed before copies existed
        self.assertEqual(self.move()["status"], "moved")
        self.assertFalse(Path(self.src["cycle_dir"]).exists())
        self.assertIn(C.campaign_state(self.source, path).state, {"satisfied", "superseded"})
        kept = P.artifact_lifecycle.manifest_snapshot_path(self.source, self.src["cycle_id"], row["manifest_revision_id"])
        self.assertEqual("sha256:" + hashlib.sha256(kept.read_bytes()).hexdigest(), row["manifest_digest"])


class RenameMoveTest(CrossRootMoveFixture, F.ProducerTestBase):
    logs = CorrectionMoveTest.logs

    def setUp(self):
        super().setUp()
        transfer = mock.patch.object(X, "_same_device", return_value=True)
        transfer.start()
        self.addCleanup(transfer.stop)

    def test_nfs_rename_fallback_moves_cycles_and_logs_without_hashing(self):
        _, logs, args = self.logs(nested=True)
        source = Path(self.src["cycle_dir"])
        inode = source.stat().st_ino
        library = mock.Mock(renameat2=mock.Mock(return_value=-1))
        with mock.patch.object(X.atomic_publish.ctypes, "CDLL", return_value=library), \
             mock.patch.object(X.atomic_publish.ctypes, "get_errno", return_value=errno.EINVAL), \
             mock.patch.object(X, "tree", side_effect=AssertionError("payload hash")), \
             mock.patch.object(X.shutil, "copytree", side_effect=AssertionError("copy")):
            out = self.move(attach_logs=args)
            self.assertEqual(self.move(attach_logs=args)["operation_id"], out["operation_id"])
        self.assertEqual(out["status"], "moved")
        self.assertEqual((self.target / out["cycles"][0]["target"]).stat().st_ino, inode)
        self.assertFalse(source.exists())
        self.assertFalse(logs.exists())

    def test_nfs_fallback_preserves_foreign_destination_created_during_syscall(self):
        foreign = []
        def unsupported(*args):
            path = Path(os.fsdecode(args[3]))
            path.mkdir()
            foreign.append((path, path.stat().st_ino))
            return -1
        library = mock.Mock(renameat2=mock.Mock(side_effect=unsupported))
        with mock.patch.object(X.atomic_publish.ctypes, "CDLL", return_value=library), \
             mock.patch.object(X.atomic_publish.ctypes, "get_errno", return_value=errno.EINVAL), \
             self.assertRaises(P.ProducerError):
            self.move()
        self.assertTrue(Path(self.src["cycle_dir"]).exists())
        self.assertEqual(foreign[0][0].stat().st_ino, foreign[0][1])

    def test_rename_exdev_keeps_source_and_is_not_treated_as_unsupported_flag(self):
        library = mock.Mock(renameat2=mock.Mock(return_value=-1))
        with mock.patch.object(X.atomic_publish.ctypes, "CDLL", return_value=library), \
             mock.patch.object(X.atomic_publish.ctypes, "get_errno", return_value=errno.EXDEV), \
             self.assertRaises(OSError) as caught:
            self.move()
        self.assertEqual(caught.exception.errno, errno.EXDEV)
        self.assertTrue(Path(self.src["cycle_dir"]).exists())

    def test_nfs_copy_publication_uses_the_same_locked_fallback(self):
        library = mock.Mock(renameat2=mock.Mock(return_value=-1))
        with mock.patch.object(X, "_same_device", return_value=False), \
             mock.patch.object(X.atomic_publish.ctypes, "CDLL", return_value=library), \
             mock.patch.object(X.atomic_publish.ctypes, "get_errno", return_value=errno.EINVAL):
            out = self.move()
        self.assertEqual(out["status"], "moved")
        self.assertEqual(out["cycles"][0]["transfer"], "copy")

    def test_rename_preview_merge_no_payload_hash_or_copy(self):
        folder, logs, args = self.logs(nested=True)
        payload = Path(self.src["cycle_dir"]) / "artifacts" / "data.bin"
        payload.write_bytes(b"same-device-content")
        inode = payload.stat().st_ino
        with mock.patch.object(X, "tree", side_effect=AssertionError("payload hash")), mock.patch.object(X.shutil, "copytree", side_effect=AssertionError("copy")):
            preview = self.move(dry_run=True, attach_logs=args)
            self.assertTrue(payload.exists())
            self.assertEqual(preview["cycles"][0]["transfer"], "rename")
            out = self.move(attach_logs=args)
        landed = self.target / out["cycles"][0]["target"]
        self.assertEqual((landed / "artifacts/data.bin").stat().st_ino, inode)
        self.assertEqual((landed / "artifacts/data.bin").read_bytes(), b"same-device-content")
        self.assertFalse(Path(self.src["cycle_dir"]).exists())
        self.assertEqual(out["cycle_ids"], preview["cycle_ids"])
        self.assertEqual(Reader.resolve_path(self.source, str(folder.relative_to(self.source)))["absolute"], str(self.target / out["attachments"][0]["target"]))

    def test_rename_lost_response_replays_cycle_and_attachment(self):
        for attachment in [False, True]:
            cycle = self.make(self.source, "rename-loss-" + str(attachment), closed=True)
            args = self.logs("rename-loss-" + str(attachment), True, cycle)[2] if attachment else []
            def run():
                return P.cycle_move(self.source, cycle["cycle_id"], target_artifact_root=self.target, campaign=self.dst["campaign_id"], attach_logs=args)
            count = 0
            def fault(phase):
                nonlocal count
                if phase == "rename":
                    count += 1
                    if count == (2 if attachment else 1):
                        raise RuntimeError("rename response lost")
            with mock.patch.object(X, "_fault", side_effect=fault), self.assertRaises(RuntimeError):
                run()
            self.assertFalse(Path(cycle["cycle_dir"]).exists())
            out = run()
            self.assertEqual(out["status"], "moved")
            self.assertEqual(run()["operation_id"], out["operation_id"])

    def test_rename_foreign_destination_preserves_both_payloads(self):
        original = X._rename_tree
        foreign = []
        def race(source, target, item, **kwargs):
            target.mkdir(parents=True)
            path = target / "foreign.txt"
            path.write_bytes(b"foreign")
            foreign.append(path)
            return original(source, target, item, **kwargs)
        with mock.patch.object(X, "_rename_tree", side_effect=race), self.assertRaises(P.ProducerError):
            self.move()
        self.assertTrue(Path(self.src["cycle_dir"]).exists())
        self.assertEqual(foreign[0].read_bytes(), b"foreign")


    def test_rename_root_cursor_stays_foreign_and_old_journal_retries(self):
        rel = ".runtime/artifact-producer/v1/checkpoints/refresh/cursor.json"
        old = self.source / rel
        old.parent.mkdir(parents=True, exist_ok=True)
        raw = json.dumps({"cycle_id": self.src["cycle_id"], "cursor": "source"}).encode()
        old.write_bytes(raw)
        new = self.target / rel
        new.parent.mkdir(parents=True, exist_ok=True)
        new.write_bytes(b'{"cursor":"target-live"}')
        self.move(dry_run=True)
        original = X._support_copy
        def old_journal(source, target, journal):
            journal["controls_policy"] = 1
            journal["target_controls"][rel] = raw.hex()
            X._save(source, journal)
            raise RuntimeError("old cursor collision")
        with mock.patch.object(X, "_support_copy", side_effect=old_journal), self.assertRaises(RuntimeError):
            self.move()
        out = self.move()
        self.assertEqual(out["status"], "moved")
        self.assertEqual(new.read_bytes(), b'{"cursor":"target-live"}')
        archive = self.target / X.JOURNALS / out["operation_id"] / "historical" / rel
        self.assertEqual(archive.read_bytes(), raw)
        self.assertNotIn(rel, out["active_cycle_controls"])

class WorkflowGroupMoveTest(CrossRootMoveFixture, F.ProducerTestBase):
    def group(self):
        second = self.make(self.source, 'group-second', closed=True)
        members = [self.src, second]
        refs = [{'path': str(Path(row['cycle_dir']).relative_to(self.source) / 'artifacts/plans/cycle/plan.md')}
                for row in members]
        group = {'group_id': 'wgrp_' + '1' * 32, 'title': 'Original workflow',
            'members': [{'cycle_id': row['cycle_id'], 'stage_label': 'Stage ' + str(i)} for i, row in enumerate(members)],
            'relations': [{'from_cycle_id': members[0]['cycle_id'], 'to_cycle_id': members[1]['cycle_id'],
                'kind': 'precedes', 'rationale': 'The second uses the first output.', 'evidence_refs': refs}]}
        W.apply(self.source, W.prepare(self.source, self.src['campaign_id'], {'groups': [group]}))
        path = W.declaration_path(self.source, self.src['campaign_id'])
        return json.loads(path.read_bytes())['groups'][0], path, path.read_bytes()

    def assert_group_moved(self, out, original, source_path, source_raw):
        info = out.get('workflow_groups') or {}
        self.assertEqual(info.get('status'), 'moved', info)
        doc = json.loads(W.declaration_path(self.target, self.dst['campaign_id']).read_bytes())
        actual = doc['groups'][0]
        self.assertEqual((actual['group_id'], actual['title'], actual['members']),
                         (original['group_id'], original['title'], original['members']))
        paths = {row['source']: row['target'] for row in out['cycles']}
        for old, new in zip(original['relations'][0]['evidence_refs'], actual['relations'][0]['evidence_refs']):
            self.assertEqual({k:v for k,v in new.items() if k != 'path'}, {k:v for k,v in old.items() if k != 'path'})
            before = next(prefix for prefix in paths if old['path'].startswith(prefix + '/'))
            self.assertEqual(new['path'], paths[before] + old['path'][len(before):])
        self.assertEqual(W.verify(self.target, self.dst['campaign_id'])['stale_evidence'], [])
        self.assertEqual(json.loads(source_path.read_bytes())['groups'], [])
        journal = json.loads((self.source / X.JOURNALS / (out['operation_id'] + '.json')).read_bytes())
        self.assertEqual(bytes.fromhex(journal['workflow_groups']['source_before_hex']), source_raw)

    def test_full_group_and_exact_evidence_follow_cross_root_copy(self):
        group, path, raw = self.group()
        out = self.move(); self.assert_group_moved(out, group, path, raw)
        again = self.move()
        self.assertEqual(again['workflow_groups'], out['workflow_groups'])

    def test_full_group_also_follows_same_device_rename(self):
        group, path, raw = self.group()
        with mock.patch.object(X, '_same_device', return_value=True): out = self.move()
        self.assertTrue(all(row['transfer'] == 'rename' for row in out['cycles']))
        self.assert_group_moved(out, group, path, raw)

    def test_partial_selection_reports_the_omission_and_preserves_the_original(self):
        group, path, raw = self.group()
        out = P.cycle_move(self.source, self.src['cycle_id'], target_artifact_root=self.target,
                           campaign=self.dst['campaign_id'])
        info = out.get('workflow_groups') or {}
        self.assertEqual(info.get('status'), 'not-moved', info)
        self.assertEqual(info['groups'][0]['reason'], 'members-outside-move')
        self.assertFalse((Path(self.dst['cycle_dir']).parent / W.NAME).exists())
        remaining = json.loads(path.read_bytes())['groups'][0]
        self.assertEqual(remaining['members'], group['members'][1:])
        self.assertEqual(remaining['relations'], [])
        journal = json.loads((self.source / X.JOURNALS / (out['operation_id'] + '.json')).read_bytes())
        self.assertEqual(bytes.fromhex(journal['workflow_groups']['source_before_hex']), raw)

    def test_target_conflict_keeps_its_declaration_and_reports_not_moved(self):
        group, _, _ = self.group()
        other = {'group_id': group['group_id'], 'title': 'Existing target meaning',
            'members': [{'cycle_id': self.dst['cycle_id'], 'stage_label': 'Existing'}], 'relations': []}
        W.apply(self.target, W.prepare(self.target, self.dst['campaign_id'], {'groups': [other]}))
        path = W.declaration_path(self.target, self.dst['campaign_id']); before = path.read_bytes()
        out = self.move(); info = out.get('workflow_groups') or {}
        self.assertEqual(info.get('status'), 'not-moved', info)
        self.assertEqual(info['groups'][0]['reason'], 'merge-title-conflict')
        self.assertEqual(path.read_bytes(), before)

    def test_unreadable_declaration_is_unknown_instead_of_empty_success(self):
        path = Path(self.src['cycle_dir']).parent / W.NAME
        path.write_bytes(b'{invalid original declaration')
        original = path.read_bytes()
        out = self.move(); info = out['workflow_groups']
        self.assertEqual((info['status'], info['reason']), ('unknown', 'json-invalid'))
        self.assertEqual(path.read_bytes(), original)

    def test_concurrent_source_interpretation_is_preserved_and_reported(self):
        group, path, _ = self.group()
        changed = [False]
        def edit(point):
            if point == 'publish' and not changed[0]:
                changed[0] = True
                proposal = dict(group, title='Concurrent source interpretation')
                W.apply(self.source, W.prepare(self.source, self.src['campaign_id'], {'groups': [proposal]}, replace=True))
        with mock.patch.object(X, '_fault', side_effect=edit): out = self.move()
        self.assertEqual(out['workflow_groups']['status'], 'unknown')
        self.assertEqual(json.loads(path.read_bytes())['groups'][0]['title'], 'Concurrent source interpretation')
        self.assertFalse((Path(self.dst['cycle_dir']).parent / W.NAME).exists())

    def test_late_target_edit_is_not_overwritten_by_a_prepared_group_plan(self):
        self.group()
        other = {'group_id': 'wgrp_' + '2' * 32, 'title': 'Target meaning',
            'members': [{'cycle_id': self.dst['cycle_id'], 'stage_label': 'Existing'}], 'relations': []}
        W.apply(self.target, W.prepare(self.target, self.dst['campaign_id'], {'groups': [other]}))
        path = W.declaration_path(self.target, self.dst['campaign_id']); original = W._validated_apply_locked
        changed = [False]
        def edit(root, plan):
            if Path(root) == self.source and not changed[0]:
                changed[0] = True
                doc = json.loads(path.read_bytes()); doc['groups'][0]['title'] = 'Concurrent target interpretation'
                path.write_text(json.dumps(doc))
            return original(root, plan)
        with mock.patch.object(W, '_validated_apply_locked', side_effect=edit): out = self.move()
        self.assertEqual(out['workflow_groups']['status'], 'unknown')
        self.assertEqual(json.loads(path.read_bytes())['groups'][0]['title'], 'Concurrent target interpretation')

    def empty_target(self):
        root = Path(self._tmp.name) / 'empty-target'; root.mkdir()
        P.activate(root, repository_id='repo_' + 'e' * 32, artifact_root_id='root_' + 'f' * 32,
                   w7={'campaign_id': 'camp_' + '9' * 32})
        return root

    def test_missing_target_campaign_dry_run_is_a_read_only_proposal(self):
        target = self.empty_target(); before = [snapshot(self.source), snapshot(target)]
        try:
            out = P.cycle_move(self.source, source_campaign=self.src['campaign_id'], target_artifact_root=target, dry_run=True)
        except P.ProducerError as error: self.fail('dry-run must describe automatic campaign creation: ' + str(error))
        self.assertIsNone(out['campaign_id'])
        self.assertEqual(out['campaign_creation']['key'], 'same-key')
        self.assertEqual([snapshot(self.source), snapshot(target)], before)

    def test_cli_creates_original_campaign_without_a_route_or_extra_output_cycle(self):
        target = self.empty_target()
        campaign = P.read_campaign(self.source, self.src['campaign_id'])
        campaign['title'] = 'Original human title'
        with P.artifact_admission.lock_roots([self.source]): P._write_campaign(self.source, campaign, exclusive=False)
        command = [sys.executable, str(Path(P.__file__)), 'cycle-move', '--artifact-root', str(self.source),
            '--source-campaign', self.src['campaign_id'], '--target-artifact-root', str(target)]
        env = dict(os.environ, AGENT_ROUTE_FILE=self.src['route_file'])
        result = subprocess.run(command, env=env, capture_output=True, text=True, timeout=45)
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        out = json.loads(result.stdout); created = P.read_campaign(target, out['campaign_id'])
        self.assertEqual((created['key'], created['title']), ('same-key', 'Original human title'))
        self.assertEqual(created['cycles'], [self.src['cycle_id']])
        self.assertEqual({p.stem for p in (P.producer_dir(target) / 'cycles').glob('*.json')}, {self.src['cycle_id']})
        again = subprocess.run(command, env=env, capture_output=True, text=True, timeout=45)
        self.assertEqual(again.returncode, 0, again.stderr)
        self.assertEqual(json.loads(again.stdout)['campaign_id'], out['campaign_id'])
        self.assertEqual(P.read_campaign(target, out['campaign_id'])['cycles'], [self.src['cycle_id']])

    def interrupted_group(self, phase):
        group, path, raw = self.group()
        def fail(point):
            if point == phase: raise RuntimeError('injected metadata interruption')
        with mock.patch.object(X, '_fault', side_effect=fail), self.assertRaises(RuntimeError): self.move()
        out = self.move(); self.assert_group_moved(out, group, path, raw)

    def test_target_group_effect_before_completion_record_resumes(self):
        self.interrupted_group('group-target')

    def test_source_group_effect_before_completion_record_resumes(self):
        self.interrupted_group('group-source')

    def test_old_committed_operation_is_unobserved_without_retroactive_group_writes(self):
        out = self.move(); journal_path = self.source / X.JOURNALS / (out['operation_id'] + '.json')
        journal = json.loads(journal_path.read_bytes()); journal.pop('workflow_groups', None)
        X._save(self.source, journal)
        before = [snapshot(self.source), snapshot(self.target)]
        again = self.move()
        self.assertEqual((again.get('workflow_groups') or {}).get('status'), 'unknown')
        self.assertEqual([snapshot(self.source), snapshot(self.target)], before)


CONTROLS = {".cycle.json", "manifest.json", "campaign.json", "meta.json"}


def payload(*roots):
    """Every artifact file of the roots: path, size, mtime and bytes (controls and records excluded)."""
    return {(str(path.relative_to(root))): (path.lstat().st_size, path.lstat().st_mtime_ns, path.read_bytes())
            for root in roots for path in sorted((root / "campaigns").rglob("*"))
            if path.is_file() and path.name not in CONTROLS and path.name not in {"INDEX.json", "INDEX.md"}}


def bytes_of(root):
    return {str(path.relative_to(root)): path.read_bytes() for path in sorted(root.rglob("*")) if path.is_file()}


class Stop(BaseException):
    """A process that stops right after one of its writes."""


class RequestBundleFixture(Q.RequestFolderTest):
    """A campaign holding a framed request folder with a sealed and an open execution, a sealed and an
    open plain cycle, and another root that joins it."""

    def setUp(self):
        super().setUp()
        self.frame, self.sealed_leg = self.completed_request()
        self.open_leg = self.cycle(self.next_execution(0, self.sealed_leg)[0])
        self.key = P.read_campaign(self.root, self.frame["campaign_id"])["key"]
        self.campaign_id = self.frame["campaign_id"]
        self.sealed = self.plain("plain-sealed", closed=True)
        self.open = self.plain("plain-open")
        self.ids = [self.frame["cycle_id"], self.sealed_leg["cycle_id"], self.open_leg["cycle_id"],
                    self.sealed["cycle_id"], self.open["cycle_id"]]
        self.source = self.root
        self.target = Path(self._tmp.name) / "target"
        self.target.mkdir()
        P.activate(self.target, repository_id="repo_" + "d" * 32, artifact_root_id="root_" + "e" * 32,
                   w7={"campaign_id": "camp_" + "c" * 32})
        Path(self.jobs).write_text("")   # the fixture's mocked launches own nothing that is still running

    def plain(self, slug, *, key=None, closed=False):
        route = Q.S.T.compile_for("direct", self.root, slug=slug, campaign_key=key or self.key)
        path = Path(Q.S.L.admit_runtime_route(self.root, route).route_file)
        result = self.begin_route(route, path)
        self.write_output(result)
        if closed:
            self.close(route, path)
            P.finalize(self.root, cycle_id=result["cycle_id"])
        return P.read_cycle_record(self.root, result["cycle_id"])

    def folder(self, root, cycle_id):
        record = P.read_cycle_record(root, cycle_id)
        return P.cycle_dir(root, record["campaign_id"], cycle_id, record)


class HandMovedCampaignTest(RequestBundleFixture):
    """The campaign folder was carried to the other root by hand: `cycle-move` takes it as moved."""

    def carry(self, *, graft=True):
        campaign = P.campaign_dir(self.source, self.campaign_id)
        self.graft = self.plain("grafted", key="other-campaign") if graft else None
        self.name = campaign.name
        landed = self.target / "campaigns" / campaign.name
        directories = {cid: self.folder(self.source, cid) for cid in self.ids}
        shutil.move(str(campaign), str(landed))
        # As in a real hand move: the other root has records for the folders it could see directly, none
        # for the executions inside the request folder, and no rows in its registry.
        for cid in (self.frame["cycle_id"], self.sealed["cycle_id"], self.open["cycle_id"]):
            path = P.cycle_record_path(self.target, cid)
            path.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(P.cycle_record_path(self.source, cid), path)
        if graft:
            self.other_campaign = self.graft["campaign_id"]
            old = self.folder(self.source, self.graft["cycle_id"])
            self.graft_source = old.relative_to(self.source)
            new = landed / old.name
            shutil.move(str(old), str(new))
            (new / L.CYCLE_BINDING).write_bytes(L.cycle_binding_bytes(
                self.campaign_id, self.graft["cycle_id"], started_on=self.graft["started_on"]))
            P._write_cycle_record(self.target, dict(P.read_cycle_record(self.source, self.graft["cycle_id"]),
                                  campaign_id=self.campaign_id, moved_at="2026-12-11T00:00:00Z"), exclusive=True)
            P._edit_campaign_members(self.target, landed, self.graft["cycle_id"], joining=True)
            self.ids.append(self.graft["cycle_id"])
        return directories

    def entitle(self):
        """Titles, numbers and a branch at the source, as the background review leaves them there."""
        entity = {"title": "두 채널 분리", "summary": "학습을 마침", "branches": ["CSS"], "kinds": ["학습"]}
        Meta.apply_judgement(self.source, self.campaign_id, campaign=entity,
                             cycles={cid: dict(entity, title="작업 " + cid[-4:]) for cid in self.ids},
                             new_branches=[{"code": "CSS", "label": "화자 분리 모델", "note": "분리 모델의 학습"}])
        Meta.run_write(self.source, lambda ws: Meta.op_set(ws, self.campaign_id, None,
                                                           {"presentation_kind": "archive_bundle"}))
        self.titled = self.meta_path(self.source).read_bytes()

    def meta_path(self, root):
        return P.campaign_dir(root, self.campaign_id) / "meta.json"

    def join_as_before(self):
        """A join by a release that left meta.json alone and did not name the old root in the records."""
        with mock.patch.object(X, "_settle_meta"):
            self.join()
        for cid in self.ids:
            record = P.read_cycle_record(self.target, cid)
            record["relocation"].pop("original_artifact_root_id", None)
            P._write_cycle_record(self.target, record, exclusive=False)
        self.assertEqual(self.meta_path(self.target).read_bytes(), self.titled)

    def other_at_target(self, **values):
        """An ordinary metadata write about another campaign of the target."""
        previous, self.root = self.root, self.target
        try:
            self.elsewhere = getattr(self, "elsewhere", None) or self.plain("elsewhere", key="second-at-target")
        finally:
            self.root = previous
        return Meta.run_write(self.target, lambda ws: Meta.op_set(
            ws, self.elsewhere["campaign_id"], None, values or {"summary": "다른 캠페인의 보통 쓰기"}))

    def assert_settled(self):
        old, new = (P.artifact_lifecycle.read_root_identity(root) for root in (self.source, self.target))
        self.assertEqual(self.meta_path(self.target).read_bytes(),
                         self.titled.replace(old.artifact_root_id.encode(), new.artifact_root_id.encode())
                         .replace(old.repository_id.encode(), new.repository_id.encode()))
        self.assertEqual(Meta.read_campaign_meta(self.target, self.campaign_id).status, "ok")
        lines = [event for event in Meta.H.iter_events(self.target) if event["field"] == "artifact_root_id"]
        self.assertEqual([(e["target"]["id"], e["before"], e["after"], e["actor"]["by"]) for e in lines],
                         [(self.campaign_id, {"value": old.artifact_root_id}, {"value": new.artifact_root_id}, "rule")])
        self.assertIn({"code": "CSS", "label": "화자 분리 모델", "note": "분리 모델의 학습"},
                      Meta.read_project(self.target).doc["branches"])

    def join(self, **kwargs):
        return P.cycle_move(self.source, source_campaign=self.campaign_id, target_artifact_root=self.target, **kwargs)

    def assert_joined(self, out, before):
        self.assertEqual(out["status"], "moved")
        self.assertEqual(sorted(out["cycle_ids"]), sorted(self.ids))
        self.assertEqual(out["campaign_id"], self.campaign_id)
        self.assertEqual({row["transfer"] for row in out["cycles"]}, {"already-moved"})
        self.assertEqual(payload(self.source, self.target), before)
        old = P.artifact_lifecycle.read_root_identity(self.source)
        new = P.artifact_lifecycle.read_root_identity(self.target)
        index = P.artifact_admission.load_index(self.target)
        rows = {row["cycle_id"]: row for row in out["cycles"]}
        sealed = {self.frame["cycle_id"], self.sealed_leg["cycle_id"], self.sealed["cycle_id"]}
        for cid in self.ids:
            record = P.read_cycle_record(self.target, cid)
            self.assertEqual((record["campaign_id"], record["relocation"]["original_root"]),
                             (self.campaign_id, str(self.source)))
            self.assertEqual(self.folder(self.target, cid), self.target / rows[cid]["target"])
            source = P.read_cycle_record(self.source, cid)
            self.assertEqual(source["relocation"]["artifact_root"], str(self.target))
            self.assertNotIn("deleted_at", source)
            found = L.resolve_historical(self.source, cid)
            self.assertEqual((found["resolution"], found["canonical"]["artifact_root"]), ("relocated", str(self.target)))
            self.assertEqual(found["canonical"]["locator"], rows[cid]["target"])
            manifest = self.target / rows[cid]["target"] / "manifest.json"
            if cid not in sealed:
                self.assertFalse(manifest.exists())
                continue
            document = json.loads(manifest.read_bytes())
            self.assertTrue(P.artifact_manifest.validate(document).ok, P.artifact_manifest.validate(document))
            self.assertEqual((document["artifact_root_id"], document["repository_id"]),
                             (new.artifact_root_id, new.repository_id))
            relocation = document["relocation"]
            self.assertEqual((relocation["source_artifact_root_id"], relocation["source_repository_id"],
                              relocation["historical_root_ids"], relocation["source_root"]),
                             (old.artifact_root_id, old.repository_id, [old.artifact_root_id], str(self.source)))
            self.assertEqual(index.manifests[cid]["manifest_digest"], P.artifact_manifest.manifest_digest(document))
            self.assertEqual(index.cycles[cid]["cycle_path"], rows[cid]["target"])
            self.assertEqual(record["manifest_digest"], P.artifact_manifest.manifest_digest(document))
        self.assertLessEqual(set(self.ids), set(P.read_campaign(self.target, self.campaign_id)["cycles"]))
        self.assertIn(self.campaign_id, [row["campaign_id"] for row in P.list_campaign_summaries(self.target)])
        self.assertNotIn(self.campaign_id, [row["campaign_id"] for row in P.list_campaign_summaries(self.source)])
        campaign = L.resolve_historical(self.source, self.campaign_id)
        self.assertEqual((campaign["resolution"], campaign["canonical"]["campaign_id"]), ("relocated", self.campaign_id))
        if self.graft:
            cid = self.graft["cycle_id"]
            self.assertEqual(P.read_cycle_record(self.target, cid)["relocation"]["original_campaign_id"],
                             self.other_campaign)
            self.assertEqual(rows[cid]["source"], str(self.graft_source))
            self.assertEqual(L.resolve_historical(self.source, cid)["original"]["campaign_id"], self.other_campaign)
            self.assertNotIn(cid, P.read_campaign(self.source, self.other_campaign)["cycles"])

    def test_dry_run_names_every_cycle_and_writes_nothing(self):
        self.carry()
        before = [snapshot(self.source), snapshot(self.target)]
        out = self.join(dry_run=True)
        self.assertEqual((out["status"], out["dry_run"]), ("planned", True))
        self.assertEqual(sorted(out["cycle_ids"]), sorted(self.ids))
        self.assertEqual([snapshot(self.source), snapshot(self.target)], before)

    def test_join_then_ordinary_work_at_target_and_replay(self):
        self.carry()
        listed = P.read_campaign(self.target, self.campaign_id)["cycles"]
        before = payload(self.source, self.target)
        out = self.join()
        self.assert_joined(out, before)
        self.assertEqual(P.read_campaign(self.target, self.campaign_id)["cycles"],
                         listed + [cid for cid in out["cycle_ids"] if cid not in listed])
        settled = [snapshot(self.source), snapshot(self.target)]
        self.assertEqual(self.join()["operation_id"], out["operation_id"])
        self.assertEqual(self.join(dry_run=True)["status"], "moved")
        self.assertEqual([snapshot(self.source), snapshot(self.target)], settled)
        # A look for hand changes on either side finds nothing to delete.
        for root in (self.source, self.target):
            self.assertNotIn("cycle_gone", {key for key, value in P.reconcile_root(root).items() if value})
        for cid in self.ids:
            self.assertNotIn("deleted_at", P.read_cycle_record(self.source, cid))
            self.assertNotIn("deleted_at", P.read_cycle_record(self.target, cid))
        # A new cycle in the joined campaign, and a move of a joined cycle within the target.
        previous, self.root = self.root, self.target
        try:
            fresh = self.plain("after-join", closed=True)
            other = self.plain("elsewhere", key="second-at-target")
        finally:
            self.root = previous
        self.assertEqual(fresh["campaign_id"], self.campaign_id)
        moved = P.cycle_move(self.target, self.sealed["cycle_id"], campaign=other["campaign_id"])
        self.assertEqual(moved["status"], "moved")
        moved = P.cycle_move(self.target, self.frame["cycle_id"], campaign=other["campaign_id"])
        self.assertEqual(moved["status"], "moved")
        self.assertEqual(self.folder(self.target, self.sealed_leg["cycle_id"]).parents[2],
                         self.folder(self.target, self.frame["cycle_id"]))

    def test_a_join_makes_the_titles_and_numbers_the_targets(self):
        self.entitle()
        self.carry(graft=False)
        self.join()
        self.assert_settled()
        settled = [snapshot(self.source), snapshot(self.target)]
        self.join()
        self.assertEqual([snapshot(self.source), snapshot(self.target)], settled)

    def test_the_next_meta_write_settles_a_campaign_joined_before(self):
        self.entitle()
        self.carry(graft=False)
        self.join_as_before()
        self.other_at_target(summary="먼저 있던 요약")
        self.assert_settled()
        self.meta_path(self.target).write_bytes(self.titled)
        before = snapshot(self.target)
        self.assertEqual(Meta.effective_title(self.target, self.campaign_id), "두 채널 분리")
        Meta.check_writable(self.target, self.campaign_id)   # the campaign's own review is a write that settles it too
        self.assertEqual(Meta.run_write(self.target, lambda ws: None, dry_run=True)["warnings"], [])
        self.assertEqual(snapshot(self.target), before)

    def test_open_cycles_alone_prove_where_a_campaign_came_from(self):
        self.assertEqual(P.checkpoint(self.source, cycle_id=self.open["cycle_id"], trigger="explicit")["status"], "emitted")
        self.entitle()
        self.carry(graft=False)
        self.join_as_before()
        for cid in (self.sealed["cycle_id"], self.frame["cycle_id"], self.sealed_leg["cycle_id"]):
            (self.folder(self.target, cid) / "manifest.json").unlink()
        self.assertEqual(Meta.read_campaign_meta(self.target, self.campaign_id).status, "ok")

    def test_a_meta_without_proof_stays_refused_and_unchanged(self):
        self.entitle()
        self.carry(graft=False)
        self.join_as_before()
        self.other_at_target()
        native = P.campaign_dir(self.target, self.elsewhere["campaign_id"]) / "meta.json"
        document, theirs = json.loads(self.titled), json.loads(native.read_bytes())
        cases = {
            "another project": (self.campaign_id, dict(document, artifact_root_id="root_" + "9" * 32)),
            "no project": (self.campaign_id, dict(document, artifact_root_id=None)),
            "another repository": (self.campaign_id, dict(document, repository_id="repo_" + "9" * 32)),
            "another campaign": (self.campaign_id, dict(theirs, artifact_root_id=document["artifact_root_id"])),
            "no moved cycle": (self.elsewhere["campaign_id"],
                               dict(theirs, artifact_root_id=document["artifact_root_id"])),
        }
        for label, (campaign_id, broken) in cases.items():
            with self.subTest(label):
                path = P.campaign_dir(self.target, campaign_id) / "meta.json"
                kept = path.read_bytes()
                path.write_text(json.dumps(broken, ensure_ascii=False))
                raw = path.read_bytes()
                out = Meta.run_write(self.target, lambda ws: None)
                self.assertEqual(Meta.read_campaign_meta(self.target, campaign_id).code, "identity-mismatch")
                self.assertEqual([warning.rsplit(" ", 1)[1] for warning in out["warnings"]], ["identity-mismatch"])
                self.assertEqual(path.read_bytes(), raw)
                path.write_bytes(kept)

    def test_a_proof_is_the_cycles_own_and_a_malformed_one_is_passed_over(self):
        self.entitle()
        self.carry(graft=False)
        self.join_as_before()
        paths = [self.folder(self.target, cid) / "manifest.json"
                 for cid in (self.frame["cycle_id"], self.sealed_leg["cycle_id"], self.sealed["cycle_id"])]
        kept = [path.read_bytes() for path in paths]
        def broken(raw, value):
            document = json.loads(raw)
            document["relocation"] = dict(document["relocation"], historical_root_ids=value)
            return json.dumps(document).encode()
        def look(label, *raws, status):
            with self.subTest(label):
                for path, raw in zip(paths, raws):
                    path.write_bytes(raw)
                self.assertEqual(Meta.read_campaign_meta(self.target, self.campaign_id).status, status)
                out = Meta.run_write(self.target, lambda ws: None, dry_run=True)
                self.assertEqual(len(out["warnings"]), 0 if status == "ok" else 1)
        for value in (None, "root", {}, [None]):
            look(f"malformed everywhere: {value}", *(broken(raw, value) for raw in kept), status="invalid")
            look(f"one good proof is left: {value}", *(broken(raw, value) for raw in kept[:2]), kept[2], status="ok")
        look("another cycle's manifest", kept[1], kept[2], kept[0], status="invalid")

    def test_a_cycle_number_used_at_the_target_renumbers_the_campaign(self):
        self.entitle()
        self.other_at_target()
        path = P.campaign_dir(self.target, self.elsewhere["campaign_id"]) / "meta.json"
        document, before = json.loads(path.read_bytes()), json.loads(self.titled)
        used = [f"CSS-0{number}.{before['cycles'][self.sealed['cycle_id']]['short_id'].split('.')[1]}" for number in (1, 2)]
        document["cycles"] = {self.elsewhere["cycle_id"]: {"aliases": used}}
        path.write_text(json.dumps(document, ensure_ascii=False))
        self.other_at_target(summary="번호를 등록하는 쓰기")
        self.carry(graft=False)
        self.join()
        self.other_at_target(summary="다음 쓰기")
        (self.target / Meta.STATE_REL).unlink()
        self.assertEqual(self.other_at_target(summary="번호 상태를 잃은 뒤의 쓰기")["warnings"], [])
        after = Meta.read_campaign_meta(self.target, self.campaign_id).doc
        self.assertEqual((after["campaign"]["short_id"], after["campaign"]["aliases"]), ("CSS-03", []))
        for cid, entry in before["cycles"].items():
            self.assertEqual(after["cycles"][cid]["short_id"], entry["short_id"].replace("CSS-01", "CSS-03"))
            self.assertEqual(after["cycles"][cid].get("aliases", []), [n for n in [entry["short_id"]] if n not in used])
        self.assertEqual(json.loads(path.read_bytes())["cycles"][self.elsewhere["cycle_id"]]["aliases"], used)

    def test_a_number_in_front_of_a_cycle_here_is_no_alias_so_suffixes_stay(self):
        self.entitle()
        self.other_at_target()
        self.carry(graft=False)
        self.join_as_before()
        kept = Path(self._tmp.name) / "kept-target"
        shutil.copytree(self.target, kept, symlinks=True)
        before = json.loads(self.titled)
        suffixes = {cid: entry["short_id"].split(".")[1] for cid, entry in before["cycles"].items()}
        for label, prefix, aliases in (("its old number", "CSS-01", []), ("an alias it brought", "OPS-09", ["OPS-09"])):
            with self.subTest(label):
                shutil.rmtree(self.target)
                shutil.copytree(kept, self.target, symlinks=True)
                before["campaign"]["aliases"] = aliases
                self.meta_path(self.target).write_text(json.dumps(before, ensure_ascii=False))
                path = P.campaign_dir(self.target, self.elsewhere["campaign_id"]) / "meta.json"
                document = json.loads(path.read_bytes())
                document["cycles"] = {self.elsewhere["cycle_id"]: {
                    "aliases": [prefix + "." + suffixes[self.sealed["cycle_id"]]]}}
                path.write_text(json.dumps(document, ensure_ascii=False))
                self.other_at_target(summary="맞추는 쓰기")
                Meta.run_write(self.target, lambda ws: Meta.op_set(ws, self.campaign_id, None, {"short_id": "CSS-20"}))
                after = Meta.read_campaign_meta(self.target, self.campaign_id).doc
                self.assertEqual({cid: entry["short_id"] for cid, entry in after["cycles"].items()},
                                 {cid: "CSS-20." + suffix for cid, suffix in suffixes.items()})
                self.assertNotIn(prefix, after["campaign"]["aliases"])

    def join_a_lone_open_cycle(self):
        """A campaign of one open cycle without a manifest, joined with its metadata step held up."""
        lone = self.plain("lone", key="lone-campaign")
        self.campaign_id, self.ids = lone["campaign_id"], [lone["cycle_id"]]
        self.entitle()
        folder = P.campaign_dir(self.source, self.campaign_id)
        shutil.move(str(folder), str(self.target / "campaigns" / folder.name))
        with mock.patch.object(X, "_settle_meta"):
            self.join()
        self.assertFalse(P.open_manifest_path(self.target, lone["cycle_id"]).exists())
        self.assertEqual(Meta.read_campaign_meta(self.target, self.campaign_id).status, "ok")
        return lone["cycle_id"]

    def test_a_deleted_cycle_is_no_proof(self):
        P.delete_cycle(self.target, self.join_a_lone_open_cycle())
        self.assertEqual(Meta.read_campaign_meta(self.target, self.campaign_id).code, "identity-mismatch")
        self.other_at_target()
        self.assertEqual(self.meta_path(self.target).read_bytes(), self.titled)

    def test_a_join_settles_a_campaign_of_open_cycles_without_a_manifest(self):
        self.join_a_lone_open_cycle()
        before = snapshot(self.target)
        self.assertEqual(Meta.read_campaign_meta(self.target, self.campaign_id).status, "ok")
        self.assertEqual(snapshot(self.target), before)
        X._settle_meta(self.target, None)
        self.assert_settled()

    def test_a_branch_definition_comes_only_from_the_project_the_proof_names(self):
        self.entitle()
        self.carry(graft=False)
        self.join_as_before()
        self.other_at_target()   # settles it with the source at hand
        self.assert_settled()
        self.meta_path(self.target).write_bytes(self.titled)
        (self.target / Meta.PROJECT_REL).unlink()
        shutil.move(str(self.source), str(self.source) + "-aside")
        self.source.mkdir()
        P.activate(self.source, repository_id="repo_" + "7" * 32, artifact_root_id="root_" + "7" * 32,
                   w7={"campaign_id": "camp_" + "7" * 32})
        Meta.run_write(self.source, lambda ws: Meta.op_branch_add(ws, "CSS", "다른 프로젝트의 뜻", ""))
        self.other_at_target(summary="원본 자리에 다른 프로젝트가 들어선 뒤의 쓰기")
        named_by_code = [{"code": "CSS", "label": "CSS", "note": ""}]
        self.assertEqual(Meta.read_project(self.target).doc["branches"], named_by_code)
        # The right project again, but its metadata folder is closed to this user.
        shutil.rmtree(self.source)
        shutil.move(str(self.source) + "-aside", str(self.source))
        self.meta_path(self.target).write_bytes(self.titled)
        (self.target / Meta.PROJECT_REL).unlink()
        closed = (self.source / Meta.PROJECT_REL).parent
        self.addCleanup(closed.chmod, closed.stat().st_mode & 0o777)
        closed.chmod(0)
        self.other_at_target(summary="원본을 읽을 수 없을 때의 쓰기")
        self.assertEqual(Meta.read_project(self.target).doc["branches"], named_by_code)

    def test_a_moved_meta_that_cannot_be_settled_stops_no_other_write(self):
        self.entitle()
        self.carry(graft=False)
        self.join_as_before()
        document = json.loads(self.titled)
        first, second = list(document["cycles"])[:2]
        document["cycles"][second]["aliases"] = [document["cycles"][first]["short_id"]]   # one number, two owners
        path = self.meta_path(self.target)
        path.write_text(json.dumps(document, ensure_ascii=False))
        raw = path.read_bytes()
        self.other_at_target()
        own = P.campaign_dir(self.target, self.elsewhere["campaign_id"]) / "meta.json"
        listed = json.loads(own.read_bytes())
        listed["cycles"] = {first: {"title": "그 캠페인으로 간 작업"}}   # its entry waits until that file can be read
        own.write_text(json.dumps(listed, ensure_ascii=False))
        out = self.other_at_target(summary="다른 캠페인의 다음 쓰기")
        self.assertEqual((out["status"], len(out["warnings"]), path.read_bytes()), ("applied", 1, raw))
        self.assertEqual(json.loads(own.read_bytes())["cycles"], listed["cycles"])
        self.assertEqual(Meta.read_campaign_meta(self.target, self.campaign_id).status, "invalid")

    def test_a_number_already_used_at_the_target_is_given_anew(self):
        self.entitle()
        self.other_at_target()
        self.carry(graft=False)
        Meta.run_write(self.target, lambda ws: Meta.op_branch_add(ws, "CSS", "여기서는 다른 뜻", ""))
        self.other_at_target(branches=["CSS"])
        self.join()
        document = Meta.read_campaign_meta(self.target, self.campaign_id).doc
        before = json.loads(self.titled)
        self.assertEqual((before["campaign"]["short_id"], document["campaign"]["short_id"]), ("CSS-01", "CSS-02"))
        self.assertEqual({cid: entry["short_id"] for cid, entry in document["cycles"].items()},
                         {cid: entry["short_id"].replace("CSS-01", "CSS-02") for cid, entry in before["cycles"].items()})
        self.assertEqual(document["campaign"]["title"], "두 채널 분리")
        self.assertIn("CSS-01", next(event["reason"] for event in Meta.H.iter_events(self.target)
                                     if event["target"]["id"] == self.campaign_id and event["field"] == "campaign.short_id"))
        # The number still names its owner here, now and after the number state is lost.
        for _ in range(2):
            self.other_at_target(summary="다음 쓰기")
            state = json.loads((self.target / Meta.STATE_REL).read_bytes())
            self.assertEqual(state["issued"]["CSS-01"]["id"], self.elsewhere["campaign_id"])
            (self.target / Meta.STATE_REL).unlink()
        self.assertEqual([item["label"] for item in Meta.read_project(self.target).doc["branches"]], ["여기서는 다른 뜻"])

    def test_unreadable_project_metadata_does_not_hold_up_a_join(self):
        self.entitle()
        self.other_at_target()
        self.carry(graft=False)
        project = self.target / Meta.PROJECT_REL
        project.parent.mkdir(parents=True, exist_ok=True)
        project.write_text("{")
        self.assertEqual(self.join()["status"], "moved")
        self.assertEqual(self.meta_path(self.target).read_bytes(), self.titled)
        project.unlink()
        self.other_at_target(summary="고친 뒤의 쓰기")
        self.assert_settled()

    def leave_behind(self, *, keep_folder=True):
        """One cycle of the carried campaign stayed in the source, outside any campaign; the target still lists it."""
        record = self.plain("left-behind", closed=True)
        folder = self.folder(self.source, record["cycle_id"])
        kept = self.source / "campaigns" / "parked" / folder.name
        kept.parent.mkdir(exist_ok=True)
        shutil.move(str(folder), str(kept))
        if not keep_folder:
            shutil.rmtree(kept)
        return record["cycle_id"], str(kept.relative_to(self.source))

    def test_a_listed_cycle_left_in_the_source_leaves_the_target_list(self):
        left, where = self.leave_behind()
        self.carry()
        self.assertIn(left, P.read_campaign(self.target, self.campaign_id)["cycles"])
        row = [{"cycle_id": left, "source": where, "reason": "left-in-source"}]
        before = [snapshot(self.source), snapshot(self.target)]
        self.assertEqual(self.join(dry_run=True)["unlisted_cycles"], row)
        self.assertEqual([snapshot(self.source), snapshot(self.target)], before)
        record = P.cycle_record_path(self.source, left).read_bytes()
        folder = bytes_of(self.source / where)
        out = self.join()
        self.assertEqual(out["unlisted_cycles"], row)
        self.assertNotIn(left, out["cycle_ids"])
        self.assertNotIn(left, P.read_campaign(self.target, self.campaign_id)["cycles"])
        self.assertIsNone(P.read_cycle_record(self.target, left))
        self.assertEqual((P.cycle_record_path(self.source, left).read_bytes(), bytes_of(self.source / where)),
                         (record, folder))
        self.assertEqual(self.join()["unlisted_cycles"], row)
        status = C.status(self.target, self.campaign_id)
        self.assertNotEqual((status.get("close_refusal") or {}).get("reason"), "campaign-membership-drift", status)

    def test_a_listed_cycle_without_a_source_folder_stays_listed(self):
        left, _ = self.leave_behind(keep_folder=False)
        self.carry()
        out = self.join()
        self.assertNotIn("unlisted_cycles", out)
        self.assertIn(left, P.read_campaign(self.target, self.campaign_id)["cycles"])

    def test_a_join_reads_the_source_support_once(self):
        self.carry()
        with mock.patch.object(X, "_supports", wraps=X._supports) as read:
            self.join()
        self.assertEqual(read.call_count, 1)

    def test_cycles_a_look_already_called_deleted_are_taken_back_as_moved(self):
        self.carry(graft=False)
        P.reconcile_root(self.source)
        self.assertTrue(P.read_cycle_record(self.source, self.sealed["cycle_id"]).get("deleted_at"))
        before = payload(self.source, self.target)
        self.assert_joined(self.join(), before)

    def stop_after_every_write(self, check, *, within=None):
        """Stop the join right after its first, second, ... write (of `within`, when a step of the move is named)
        and run the same command again each time; answers how many places it was stopped at."""
        kept = Path(self._tmp.name) / "kept"
        for root in (self.source, self.target):
            shutil.copytree(root, kept / root.name, symlinks=True)
        writes = [(X.os, "replace"), (X.os, "rename"), (X.os, "link"), (X.P, "_write_exclusive")]
        stopped = 0
        while True:
            count, counting = [0], [within is None]
            def after(real):
                def call(*args, **kwargs):
                    value = real(*args, **kwargs)
                    count[0] += counting[0]
                    if count[0] == stopped + 1:
                        raise Stop()
                    return value
                return call
            def step(real):
                def call(*args, **kwargs):
                    counting[0] = True
                    try:
                        return real(*args, **kwargs)
                    finally:
                        counting[0] = False
                return call
            for root in (self.source, self.target):
                shutil.rmtree(root)
                shutil.copytree(kept / root.name, root, symlinks=True)
            patches = [mock.patch.object(owner, name, after(getattr(owner, name))) for owner, name in writes]
            if within:
                patches.append(mock.patch.object(X, within, step(getattr(X, within))))
            for patch in patches:
                patch.start()
            try:
                self.join()
                return stopped
            except Stop:
                pass
            finally:
                for patch in reversed(patches):
                    patch.stop()
            stopped += 1
            with self.subTest(stopped_after_write=stopped):
                check(self.join())
                settled = [snapshot(self.source), snapshot(self.target)]
                self.join()
                self.assertEqual([snapshot(self.source), snapshot(self.target)], settled)

    def test_stop_after_every_write_then_the_same_command_finishes(self):
        left, _ = self.leave_behind()
        self.carry()
        before = payload(self.source, self.target)
        def check(out):
            self.assert_joined(out, before)
            self.assertNotIn(left, P.read_campaign(self.target, self.campaign_id)["cycles"])
        self.assertGreater(self.stop_after_every_write(check), 30)

    def test_stop_while_the_metadata_is_settled_then_the_same_command_finishes(self):
        self.entitle()
        self.carry(graft=False)
        self.assertGreater(self.stop_after_every_write(lambda out: self.assert_settled(), within="_settle_meta"), 5)

    def refused(self, *names):
        before = [bytes_of(self.source), bytes_of(self.target)]
        for dry_run in (True, False):
            with self.assertRaises(P.ProducerError) as caught:
                self.join(dry_run=dry_run)
            for name in names:
                self.assertIn(name, str(caught.exception))
            self.assertEqual([bytes_of(self.source), bytes_of(self.target)], before)

    def test_refuses_a_copy_whose_folder_stayed_in_the_source(self):
        folders = self.carry()
        cid = self.sealed["cycle_id"]
        landed = self.target / "campaigns" / self.name / folders[cid].name
        shutil.copytree(landed, folders[cid])
        self.refused(cid, "a copy, not a move")

    def test_refuses_a_manifest_that_changed_after_the_hand_move(self):
        self.carry()
        cid = self.sealed_leg["cycle_id"]
        path = next((self.target / "campaigns" / self.name).rglob(cid + "/manifest.json"))
        document = json.loads(path.read_bytes())
        document["campaign"]["title"] = "edited afterwards"
        path.write_text(json.dumps(document))
        self.refused(cid, "target manifest differs")

    def test_refuses_a_target_record_that_is_not_from_the_source_record(self):
        self.carry()
        cid = self.open["cycle_id"]
        P._write_cycle_record(self.target, dict(P.read_cycle_record(self.target, cid), slug="someone-else"),
                              exclusive=False)
        self.refused(cid, "did not come from the source record")


class RequestBundleMoveTest(RequestBundleFixture):
    """The ordinary move carries the executions inside a request folder along with it."""

    def check(self, transfer):
        before = {cid: (self.folder(self.source, cid) / "artifacts") for cid in self.ids}
        before = {cid: {str(p.relative_to(d)): p.read_bytes() for p in d.rglob("*") if p.is_file()}
                  for cid, d in before.items()}
        preview = self.run_move(dry_run=True)
        self.assertEqual(sorted(preview["cycle_ids"]), sorted(self.ids))
        out = self.run_move()
        self.assertEqual(out["status"], "moved")
        self.assertEqual({row["transfer"] for row in out["cycles"]}, {transfer})
        for cid in self.ids:
            landed = self.folder(self.target, cid)
            self.assertEqual({str(p.relative_to(landed / "artifacts")): p.read_bytes()
                              for p in (landed / "artifacts").rglob("*") if p.is_file()}, before[cid])
            self.assertEqual(P.read_cycle_record(self.source, cid)["relocation"]["artifact_root"], str(self.target))
            self.assertEqual(L.resolve_historical(self.source, cid)["resolution"], "relocated")
        for leg in (self.sealed_leg, self.open_leg):
            self.assertEqual(self.folder(self.target, leg["cycle_id"]).parents[2],
                             self.folder(self.target, self.frame["cycle_id"]))
        sealed = json.loads((self.folder(self.target, self.sealed_leg["cycle_id"]) / "manifest.json").read_bytes())
        self.assertEqual(sealed["artifact_root_id"], "root_" + "e" * 32)
        self.assert_records_name_their_manifests()
        self.assertEqual(self.run_move()["operation_id"], out["operation_id"])

    def assert_records_name_their_manifests(self):
        for cid in self.ids:
            path = self.folder(self.target, cid) / "manifest.json"
            if path.exists():
                self.assertEqual(P.read_cycle_record(self.target, cid)["manifest_digest"],
                                 P.artifact_manifest.manifest_digest(json.loads(path.read_bytes())), cid)

    def test_stop_between_the_registry_row_and_the_record_resumes(self):
        real = P.artifact_admission._write_index
        def stop_after_row(root, index, **kwargs):
            real(root, index, **kwargs)
            if Path(root) == self.target:
                raise Stop()
        with mock.patch.object(X, "_same_device", return_value=True):
            with mock.patch.object(P.artifact_admission, "_write_index", side_effect=stop_after_row), \
                 self.assertRaises(Stop):
                self.run_move()
            self.assertEqual(self.run_move()["status"], "moved")
        self.assert_records_name_their_manifests()

    def run_move(self, **kwargs):
        return P.cycle_move(self.source, source_campaign=self.campaign_id, target_artifact_root=self.target, **kwargs)

    def test_renamed_request_folder_takes_its_executions(self):
        with mock.patch.object(X, "_same_device", return_value=True):
            self.check("rename")

    def test_copied_request_folder_takes_its_executions(self):
        with mock.patch.object(X, "_same_device", return_value=False):
            self.check("copy")

    def test_moving_only_the_request_cycle_takes_its_executions(self):
        out = P.cycle_move(self.source, self.frame["cycle_id"], target_artifact_root=self.target)
        self.assertEqual(sorted(out["cycle_ids"]), sorted(self.ids[:3]))
        for cid in self.ids[:3]:
            self.assertEqual(P.read_cycle_record(self.source, cid)["relocation"]["artifact_root"], str(self.target))
        for cid in self.ids[3:]:
            self.assertNotIn("relocation", P.read_cycle_record(self.source, cid))

    def test_interrupted_copy_of_a_request_folder_resumes(self):
        for phase, nth in [("publish", 1), ("publish", 2), ("metadata", 1), ("source-cleanup", 1)]:
            with self.subTest(phase=phase, nth=nth):
                kept = Path(self._tmp.name) / f"kept-{phase}-{nth}"
                for root in (self.source, self.target):
                    shutil.copytree(root, kept / root.name, symlinks=True)
                seen = []
                def stop(point):
                    if point == phase:
                        seen.append(point)
                        if len(seen) == nth:
                            raise Stop()
                with mock.patch.object(X, "_same_device", return_value=False):
                    with mock.patch.object(X, "_fault", side_effect=stop), self.assertRaises(Stop):
                        self.run_move()
                    self.assertEqual(self.run_move()["status"], "moved")
                for cid in self.ids:
                    self.assertEqual(P.read_cycle_record(self.source, cid)["relocation"]["artifact_root"], str(self.target))
                    self.assertTrue(self.folder(self.target, cid).is_dir())
                self.assert_records_name_their_manifests()
                for root in (self.source, self.target):
                    shutil.rmtree(root)
                    shutil.copytree(kept / root.name, root, symlinks=True)


for _klass in (RequestBundleFixture, HandMovedCampaignTest, RequestBundleMoveTest):
    for _name in dir(Q.RequestFolderTest):
        if _name.startswith("test") and _name not in _klass.__dict__:
            setattr(_klass, _name, None)
del _klass, _name


# These subclasses reuse the parent's fixture for their own tests and override none of its
# setUp, tearDown, class attributes or helpers: the inherited tests would only run again.
for _klass, _parent in (
    (CorrectionMoveTest, CrossRootMoveTest),
):
    for _name in dir(_parent):
        if _name.startswith("test") and callable(getattr(_parent, _name)) and _name not in _klass.__dict__:
            setattr(_klass, _name, None)
del _klass, _parent, _name  # a module-level class alias would be collected again


if __name__ == "__main__":
    unittest.main()
