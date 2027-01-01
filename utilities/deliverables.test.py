#!/usr/bin/env python3
"""Bound evidence helpers, using synthetic paths and data only."""
import os
import sys
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])

import hashlib
import json
from concurrent.futures import ThreadPoolExecutor
import contextlib
import io
from pathlib import Path
import shlex
import shutil
import subprocess
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import artifact_journal
import artifact_lifecycle
import artifact_manifest
import artifact_manifest_copies
import deliverables as d
import route_identity


class BoundEvidenceTest(unittest.TestCase):
    def test_digest_and_folder_digest_are_deterministic(self):
        a, b = "a" * 64, "b" * 64
        self.assertEqual(d.hex_sha256("sha256:" + a), a)
        self.assertIsNone(d.hex_sha256("A" * 64))
        expected = hashlib.sha256(("a\0" + a + "\nb\0" + b + "\n").encode()).hexdigest()
        self.assertEqual(d.folder_digest([("b", b), ("a", "sha256:" + a)]), expected)
        with self.assertRaises(ValueError):
            d.folder_digest([("../a", a)])
        with self.assertRaises(ValueError):
            d.folder_digest([("a", a), ("a", b)])

    def test_declared_components_and_symlinks_are_rejected_before_use(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "docs").mkdir()
            (root / "docs/a.md").write_text("text")
            (root / "alias").symlink_to(root / "docs")
            self.assertEqual(d.declared_path("docs/a.md", root), root / "docs/a.md")
            for name in ("./docs/a.md", "docs//a.md", "docs/../docs/a.md", "docs/a.md/"):
                with self.subTest(name=name), self.assertRaises(ValueError):
                    d.declared_path(name, root)
            with self.assertRaises(artifact_journal.JournalError):
                d.declared_path("alias/a.md", root)
            with self.assertRaises(FileNotFoundError):
                d.declared_path("docs/missing", root)

    def test_observation_does_not_change_the_recorded_version(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            target = root / "doc.md"
            target.write_bytes(b"original")
            digest = hashlib.sha256(b"original").hexdigest()
            entry = {"path": str(target), "unit": "file", "version": {"kind": "sha256", "sha256": digest}}
            self.assertEqual(d.observe(entry), "current")
            target.write_bytes(b"later")
            self.assertEqual(d.observe(entry), "changed-after-record")
            self.assertEqual(entry["version"]["sha256"], digest)
            target.unlink()
            self.assertEqual(d.observe(entry), "missing")
            target.symlink_to(root / "elsewhere")
            self.assertEqual(d.observe(entry), "unreadable")

    def test_missing_lookup_key_requests_repair_and_outside_open_only_returns_path(self):
        import artifact_entrance
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            root = base / ".agent_reports"
            root.mkdir()
            outside = base / "other/result.md"
            outside.parent.mkdir()
            outside.write_bytes(b"result")
            identifier, group_id = "art_" + "a" * 32, "b" * 32
            key = "id:" + identifier
            group = root / ".runtime/deliverables/groups" / group_id
            group.mkdir(parents=True)
            digest = hashlib.sha256(b"result").hexdigest()
            summary = {"keys": [key], "items": [{"id": identifier, "path": str(outside), "unit": "file",
                       "version": {"kind": "sha256", "sha256": digest}}]}
            (group / "summary.json").write_text(json.dumps(summary))
            with mock.patch.object(artifact_entrance, "request_refresh") as wake:
                result = d.open_target(root, identifier)
            self.assertEqual((result["ok"], result["path"], result["state"]), (True, str(outside), "current"))
            self.assertEqual(result["location_class"], "project")
            wake.assert_called_once()
            key_digest = hashlib.sha256(key.encode()).hexdigest()
            self.assertFalse((root / ".runtime/deliverables/keys" / key_digest[:2] / (key_digest + ".json")).exists())
            self.assertTrue((root / ".runtime/deliverables/repair" / (key_digest + ".json")).is_file())

    def test_purpose_is_taken_only_from_sealed_route(self):
        self.assertEqual(d.research_purpose({"delivers": "deliverable"}), "deliverable")
        self.assertEqual(d.research_purpose({"delivers": "reference"}), "reference")
        self.assertEqual(d.research_purpose({"parent_cycle_id": "example"}), "candidate")

    def test_research_purpose_is_sealed_from_approved_leg_or_parent_once(self):
        research = {"capability": "autopilot-research"}
        design = {"capability": "autopilot-design"}
        self.assertEqual(d.derive_research_delivers("/unused", {}, {"leg": research, "legs": [research]}), "deliverable")
        self.assertIsNone(d.derive_research_delivers("/unused", {}, {"leg": research, "legs": [research, design]}))
        self.assertEqual(d.derive_research_delivers("/unused", {"delivers": "deliverable"},
                         {"leg": {**research, "delivers": "reference"}, "legs": [research, design]}), "reference")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            parent = {**research, "delivers": "reference"}
            parent["route_hash"] = route_identity.route_hash(parent)
            parent["route_id"] = route_identity.route_id_from_hash(parent["route_hash"])
            path = root / "route.json"
            path.write_text(json.dumps(parent))
            record = {"route_file": str(path), "route_id": parent["route_id"]}
            with mock.patch.object(d.artifact_producer_store, "read_cycle_record", return_value=record):
                self.assertEqual(d.derive_research_delivers(root, {"parent_cycle_id": "cyc"}, None), "reference")
                path.unlink()
                self.assertIsNone(d.derive_research_delivers(root, {"parent_cycle_id": "cyc"}, None))

    def test_git_object_reader_ignores_replace_refs_and_rejects_other_commands(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            subprocess.run(["git", "init", "-q", str(root)], check=True)
            def blob(data):
                return subprocess.run(["git", "-C", str(root), "hash-object", "-w", "--stdin"],
                                      input=data, stdout=subprocess.PIPE, check=True).stdout.decode().strip()
            original, replacement = blob(b"original"), blob(b"replacement")
            subprocess.run(["git", "-C", str(root), "replace", original, replacement], check=True)
            result = d._git_read(root / ".git", ["cat-file", "blob", original], timeout=2)
            self.assertEqual((result.returncode, result.stdout), (0, b"original"))
            with self.assertRaises(ValueError):
                d._git_read(root / ".git", ["status"], timeout=2)

    def test_partial_clone_object_read_leaves_pack_store_unchanged(self):
        with tempfile.TemporaryDirectory(prefix="missing-git-object-") as tmp:
            base = Path(tmp)
            origin = base / "origin"
            clone = base / "partial"
            subprocess.run(["git", "init", "-q", str(origin)], check=True)

            def git(cwd, *args, data=None):
                return subprocess.run(["git", "-C", str(cwd), *args], input=data, capture_output=True, check=True).stdout.strip()

            payload = b"approved design bytes\n"
            (origin / "logo.svg").write_bytes(payload)
            git(origin, "config", "uploadpack.allowFilter", "true")
            git(origin, "add", "logo.svg")
            git(origin, "-c", "user.name=Fixture", "-c", "user.email=f@example.test", "commit", "-qm", "initial")
            git(base, "clone", "--no-checkout", "--filter=blob:none", origin.as_uri(), str(clone))
            common = clone / ".git"
            commit = git(clone, "rev-parse", "HEAD").decode()
            packs = sorted(path.name for path in (common / "objects/pack").iterdir())
            self.assertTrue(any(name.endswith(".promisor") for name in packs))
            self.assertIsNone(d._blob_at(common, commit, "logo.svg")["sha256"])
            self.assertEqual(packs, sorted(path.name for path in (common / "objects/pack").iterdir()))
            git(clone, "hash-object", "-w", "--stdin", data=payload)
            self.assertEqual(d._blob_at(common, commit, "logo.svg")["sha256"], hashlib.sha256(payload).hexdigest())
            self.assertEqual(packs, sorted(path.name for path in (common / "objects/pack").iterdir()))

    def test_only_exact_completed_manifest_proves_a_version(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cycle, revision = "cyc_" + "a" * 32, "mrev_" + "b" * 32
            document = {"manifest_revision_id": revision, "cycle": {"cycle_id": cycle, "state": "completed"}}
            record = {"cycle_id": cycle, "completion": {"revision_id": revision,
                      "manifest_digest": artifact_manifest.manifest_digest(document), "at": "2026-12-14T00:00:00Z"}}
            path = artifact_lifecycle.manifest_snapshot_path(root, cycle, revision)
            self.assertEqual(d.completion_snapshot(root, record), (None, "completion-copy-missing"))
            path.parent.mkdir(parents=True)
            path.write_text(json.dumps(document))
            self.assertEqual(d.completion_snapshot(root, record), (document, None))
            path.write_text(json.dumps({**document, "extra": "changed"}))
            self.assertEqual(d.completion_snapshot(root, record), (None, "refreshed-after-seal"))
            self.assertEqual(d.completion_snapshot(root, {"cycle_id": cycle}), (None, "unbound-completion"))

    def test_apply_check_is_read_only_and_rejects_tampering(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "copy").mkdir()
            copy = root / "copy/logo.svg"
            copy.write_bytes(b"logo")
            route = {"artifact_root": str(root), "applies": [{"path": "assets/logo.svg", "copy": "copy/logo.svg",
                     "sha256": hashlib.sha256(b"logo").hexdigest()}]}
            route["route_hash"] = route_identity.route_hash(route)
            self.assertTrue(d.apply_check(route)["ok"])
            route_path = root / "route.json"
            route_path.write_text(json.dumps(route))
            cmd = [sys.executable, str(Path(d.__file__)), "apply-check", "--route", str(route_path), "--json"]
            result = subprocess.run(cmd, text=True, capture_output=True, check=False)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertTrue(json.loads(result.stdout)["ok"])
            localized = subprocess.run(cmd[:-1], text=True, capture_output=True, check=False,
                                       env={**os.environ, "FLEET_NOW_LANG": "Korean"})
            self.assertEqual(localized.returncode, 0, localized.stderr)
            self.assertIn("일치", localized.stdout)
            copy.write_bytes(b"changed")
            self.assertFalse(d.apply_check(route)["ok"])
            result = subprocess.run(cmd, text=True, capture_output=True, check=False)
            self.assertEqual(result.returncode, 2, result.stderr)
            self.assertEqual(copy.read_bytes(), b"changed")
            route["applies"][0]["sha256"] = hashlib.sha256(b"changed").hexdigest()
            self.assertEqual(d.apply_check(route)["reason"], "route-changed")

    def test_apply_resolution_uses_only_parent_completed_copy(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            root, project = base / "root", base / "project"
            root.mkdir(); (project / "assets").mkdir(parents=True)
            (project / "assets/logo.svg").write_bytes(b"old")
            cycle_id, revision = "cyc_" + "a" * 32, "mrev_" + "b" * 32
            copy = "artifacts/designs/05_handoff/logo.svg"
            digest = hashlib.sha256(b"new logo").hexdigest()
            doc = {"manifest_revision_id": revision, "cycle": {"cycle_id": cycle_id, "state": "completed"},
                   "artifact_revisions": [{"locator": {"path": copy}, "content_digest": "sha256:" + digest}]}
            snapshot = artifact_lifecycle.manifest_snapshot_path(root, cycle_id, revision)
            snapshot.parent.mkdir(parents=True)
            snapshot.write_text(json.dumps(doc))
            parent = {"cwd": str(project), "capability": "autopilot-design", "nodes": [{"id": "handoff"}]}
            parent["route_hash"] = route_identity.route_hash(parent)
            parent["route_id"] = route_identity.route_id_from_hash(parent["route_hash"])
            route_path = root / "route.json"
            route_path.write_text(json.dumps(parent))
            cycle_dir = root / "cycle"
            record = {"state": "sealed", "cycle_state": "completed", "cycle_id": cycle_id, "campaign_id": "camp",
                      "route_id": parent["route_id"], "route_file": str(route_path),
                      "completion": {"revision_id": revision, "manifest_digest": artifact_manifest.manifest_digest(doc),
                                     "targets": [{"path": str(project / "assets/logo.svg"),
                                                  "from": "designs/05_handoff/logo.svg", "applied": False,
                                                  "rel": "artifacts/designs/05_handoff/target.json"}]}}
            with mock.patch.object(d.artifact_producer_store, "read_cycle_record", return_value=record), \
                 mock.patch.object(d.artifact_producer_store, "cycle_dir", return_value=cycle_dir):
                rows, missing = d.resolve_applies(root, cycle_id, ["assets/logo.svg"], cwd=project)
                self.assertEqual(missing, [])
                self.assertEqual(rows[0]["copy"], "cycle/" + copy)
                self.assertEqual(rows[0]["sha256"], digest)
                record["completion"]["truncated"] = True
                self.assertEqual(d.resolve_applies(root, cycle_id, ["assets/logo.svg"], cwd=project),
                                 ([], ["assets/logo.svg"]))

    def test_chosen_compares_current_bytes_to_finished_copy(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cycle = root / "cycle"
            target = cycle / "artifacts/designs/03_components/option.html"
            target.parent.mkdir(parents=True)
            target.write_bytes(b"selected")
            cycle_id, revision = "cyc_" + "a" * 32, "mrev_" + "b" * 32
            digest = hashlib.sha256(b"selected").hexdigest()
            doc = {"manifest_revision_id": revision, "cycle": {"cycle_id": cycle_id, "state": "completed"},
                   "artifact_revisions": [{"locator": {"path": target.relative_to(cycle).as_posix()},
                                           "content_digest": "sha256:" + digest}]}
            snap = artifact_lifecycle.manifest_snapshot_path(root, cycle_id, revision)
            snap.parent.mkdir(parents=True)
            snap.write_text(json.dumps(doc))
            record = {"cycle_id": cycle_id, "campaign_id": "camp", "completion": {
                "revision_id": revision, "manifest_digest": artifact_manifest.manifest_digest(doc)}}
            with mock.patch.object(d.artifact_producer_store, "read_cycle_record", return_value=record), \
                 mock.patch.object(d.artifact_producer_store, "cycle_dir", return_value=cycle):
                row = d.read_chosen(root, [str(target)], cwd=root, parent_cycle_id=cycle_id)[0]
                self.assertEqual((row["match"], row["completed_sha256"]), ("completed-copy", digest))
                self.assertEqual(row["unit"], "file")
                fact = d.chosen_results(root, {"route_id": "rt-selected", "chosen": [row]})[0]
                self.assertEqual(fact["finished_at"], row["at"])
                self.assertEqual(fact["target_source"], f"cycle:{cycle_id}:design:{row['rel']}")
                target.write_bytes(b"later")
                row = d.read_chosen(root, [str(target)], cwd=root, parent_cycle_id=cycle_id)[0]
                self.assertEqual(row["match"], "changed-after-completion")
                self.assertEqual(row["completed_sha256"], digest)

    def test_target_probe_binds_repository_and_bytes_and_rejects_symlinks(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo, plain = root / "repo", root / "plain"
            repo.mkdir(); plain.mkdir()
            subprocess.run(["git", "init", "-q", str(repo)], check=True)
            (repo / "docs").mkdir()
            (repo / "docs/a.md").write_bytes(b"a")
            row = d._probe_target("docs/a.md", repo, deadline=time.monotonic() + 2)
            self.assertEqual(row["repo_path"], "docs/a.md")
            self.assertEqual(row["repository"], str((repo / ".git").resolve()))
            self.assertEqual(row["checkout_top"], str(repo))
            self.assertEqual(row["completed_sha256"], hashlib.sha256(b"a").hexdigest())
            plain_file = plain / "a.md"
            plain_file.write_bytes(b"b")
            self.assertIsNone(d._probe_target("a.md", plain, deadline=time.monotonic() + 2)["repository"])
            (repo / "alias").symlink_to(repo / "docs")
            self.assertIsNone(d._probe_target("alias/a.md", repo, deadline=time.monotonic() + 2))
            nested = repo / "nested"
            nested.mkdir()
            subprocess.run(["git", "init", "-q", str(nested)], check=True)
            (nested / "guide.md").write_bytes(b"nested")
            nested_row = d._probe_target(str(nested / "guide.md"), repo, deadline=time.monotonic() + 2)
            self.assertEqual(nested_row["repository"], str((nested / ".git").resolve()))
            (nested / ".git/config").write_text("invalid git configuration\n")
            broken = d._probe_target(str(nested / "guide.md"), repo, deadline=time.monotonic() + 2)
            self.assertEqual(broken["membership"], "error")
            self.assertNotIn("repository", broken)

    def test_target_membership_uses_only_manifest_bound_declarations(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "artifacts-root"
            root.mkdir()
            project = Path(tmp) / "project"
            project.mkdir()
            (project / "guide.md").write_bytes(b"finished")
            cycle = root / "cycle"
            output = cycle / "artifacts/draft"
            output.mkdir(parents=True)
            declaration = {"path": "guide.md", "version": {"sha256": hashlib.sha256(b"finished").hexdigest()}}
            data = json.dumps(declaration).encode()
            (output / "target.json").write_bytes(data)
            route = {"cwd": str(project), "capability": "autopilot-draft"}
            route["route_hash"] = route_identity.route_hash(route)
            route["route_id"] = route_identity.route_id_from_hash(route["route_hash"])
            route_path = root / "route.json"
            route_path.write_text(json.dumps(route))
            record = {"route_file": str(route_path), "route_id": route["route_id"], "campaign_id": "camp", "cycle_id": "cyc"}
            doc = {"artifact_revisions": [{"locator": {"path": "artifacts/draft/target.json"},
                   "byte_size": len(data), "content_digest": "sha256:" + hashlib.sha256(data).hexdigest()}]}
            with mock.patch.object(d.artifact_producer_store, "cycle_dir", return_value=cycle):
                result = d.target_membership(root, record, doc)
                self.assertEqual(len(result["targets"]), 1)
                self.assertEqual(result["targets"][0]["completed_sha256"], hashlib.sha256(b"finished").hexdigest())
                self.assertIsNone(result["targets"][0]["repository"])
                (output / "target.json").write_text('{"path": "another.md"}')
                damaged = d.target_membership(root, record, doc)
                self.assertEqual(damaged["targets"], [])
                self.assertTrue(damaged["truncated"])

    def test_refine_receipt_uses_exact_preserved_preimage_without_scanning_other_folders(self):
        with tempfile.TemporaryDirectory() as tmp:
            root, project = Path(tmp) / "root", Path(tmp) / "project"
            root.mkdir(); project.mkdir()
            target = project / "doc.md"
            target.write_bytes(b"after")
            route = {"cwd": str(project), "capability": "autopilot-refine"}
            route["route_hash"] = route_identity.route_hash(route)
            route["route_id"] = route_identity.route_id_from_hash(route["route_hash"])
            route_file = root / "route.json"
            route_file.write_text(json.dumps(route))
            cycle = root / "cycle"
            version = cycle / "artifacts/_internal/versions/v1"
            version.mkdir(parents=True)
            (version / "doc.md").write_bytes(b"before")
            receipt = {"route_id": route["route_id"], "route_hash": route["route_hash"],
                       "targets": {"doc.md": {"path": str(target), "preimage_sha256": hashlib.sha256(b"before").hexdigest()}}}
            (version / ".snapshot-receipt.json").write_text(json.dumps(receipt))
            record = {"route_file": str(route_file), "route_id": route["route_id"], "campaign_id": "camp", "cycle_id": "cyc"}
            with mock.patch.object(d.artifact_producer_store, "cycle_dir", return_value=cycle):
                rows = d.target_membership(root, record, {"artifact_revisions": []})["targets"]
                self.assertEqual(rows[0]["preimage_sha256"], hashlib.sha256(b"before").hexdigest())
                (version / "doc.md").write_bytes(b"tampered")
                damaged = d.target_membership(root, record, {"artifact_revisions": []})
                self.assertTrue(damaged["truncated"])
                self.assertEqual(damaged["targets"][0]["membership"], "error")
                self.assertNotIn("preimage_sha256", damaged["targets"][0])

    def test_sealing_keeps_unsafe_document_declaration_without_promoting_a_git_path(self):
        with tempfile.TemporaryDirectory(prefix="unsafe-declaration-") as temporary:
            base = Path(temporary)
            root, project, cycle = [base / part for part in ("artifacts", "project", "cycle")]
            root.mkdir()
            (project / "docs").mkdir(parents=True)
            (project / "docs/guide.md").write_text("another document")
            (project / "alias").symlink_to(project / "docs", target_is_directory=True)
            route = {"cwd": str(project), "capability": "autopilot-draft",
                     "source_repository": {"git_common_dir": {"path": str(project / ".git")}}}
            route["route_hash"] = route_identity.route_hash(route)
            route["route_id"] = route_identity.route_id_from_hash(route["route_hash"])
            route_file = root / "route.json"
            d._write_projection(route_file, route)
            relative = "artifacts/final/target.json"
            declaration = cycle / relative
            declaration.parent.mkdir(parents=True)
            original = hashlib.sha256(b"recorded writer bytes").hexdigest()
            declaration.write_text(json.dumps([
                {"path": "alias/guide.md", "version": {"sha256": original}},
                {"path": "alias/../guide.md"},
            ]))
            payload = declaration.read_bytes()
            document = {"artifact_revisions": [{"locator": {"path": relative}, "byte_size": len(payload),
                         "content_digest": "sha256:" + hashlib.sha256(payload).hexdigest()}]}
            record = {"route_file": str(route_file), "route_id": route["route_id"],
                      "campaign_id": "camp_" + "e" * 32, "cycle_id": "cyc_" + "f" * 32}
            with mock.patch.object(d.artifact_producer_store, "cycle_dir", return_value=cycle):
                record["completion"] = d.target_membership(root, record, document)
            with mock.patch.object(d, "_git_read", side_effect=AssertionError("guessed target Git path")):
                first, second = [d.staged_target_change(record, route, {}, row, git=True)
                                 for row in record["completion"]["targets"]]
            self.assertEqual((first["role"], first["path"], first["version"]["sha256"]),
                             ("candidate", str(project / "alias/guide.md"), original))
            self.assertEqual((second["role"], second["path"], second["note"]),
                             ("candidate", str(project) + "/alias/../guide.md", "path-unsafe"))
            self.assertEqual(d.observe(first), "unreadable")
            self.assertEqual(d.observe(second), "unreadable")

    def test_git_document_seal_allocates_bounded_opaque_candidate_ids(self):
        with tempfile.TemporaryDirectory() as tmp:
            root, project = Path(tmp) / "root", Path(tmp) / "project"
            root.mkdir(); project.mkdir()
            route = {"cwd": str(project), "capability": "autopilot-draft",
                     "source_repository": {"git_common_dir": {"path": str(project / ".git")}},
                     "nodes": [{"write_scope": ["target-artifact"]}]}
            route["route_hash"] = route_identity.route_hash(route)
            route["route_id"] = route_identity.route_id_from_hash(route["route_hash"])
            path = root / "route.json"
            path.write_text(json.dumps(route))
            record = {"route_file": str(path), "route_id": route["route_id"], "campaign_id": "camp", "cycle_id": "cyc"}
            with mock.patch.object(d.artifact_producer_store, "cycle_dir", return_value=root / "cycle"):
                ids = d.target_membership(root, record, {"artifact_revisions": []})["candidate_ids"]
            self.assertEqual(len(ids), d.CANDIDATES_PER_TURN)
            self.assertEqual(len(set(ids)), len(ids))
            self.assertTrue(all(d.artifact_identity.is_well_formed(value, "artifact") for value in ids))

    def test_target_repository_path_requires_the_exact_bound_checkout(self):
        route = {"source_repository": {"git_common_dir": {"path": "/repo/.git"}},
                 "repository_paths": {"checkout_top": "/repo/worktree"}}
        target = {"path": "/repo/worktree/docs/a.md", "repository": "/repo/.git",
                  "checkout_top": "/repo/worktree", "repo_path": "docs/a.md"}
        record = {"completion": {"targets": [target]}}
        self.assertEqual(d.target_repo_path(route, record, target["path"]), "docs/a.md")
        target["checkout_top"] = "/repo/other-worktree"
        self.assertIsNone(d.target_repo_path(route, record, target["path"]))
        target["checkout_top"] = "/repo/worktree"
        record["completion"]["truncated"] = True
        self.assertEqual(d.target_repo_path(route, record, target["path"]), "docs/a.md")

    def test_start_inventory_keeps_the_first_untracked_file_hash(self):
        for git in (False, True):
            with self.subTest(git=git), tempfile.TemporaryDirectory() as tmp:
                project = Path(tmp) / "project"
                project.mkdir()
                root = project / ".agent_reports"
                root.mkdir()
                route = {"route_id": "rt-" + "a" * 16, "artifact_root": str(root), "cwd": str(project)}
                if git:
                    subprocess.run(["git", "init", "-q", str(project)], check=True)
                    route["source_repository"] = {"git_common_dir": {"path": str(project / ".git")}}
                    route["repository_paths"] = {"checkout_top": str(project)}
                original = project / "guide.md"
                original.write_bytes(b"start")
                self.assertTrue(d.capture_start_files(route))
                snapshot = root / ".runtime/inline-finish/v1" / route["route_id"] / "start-files.json"
                before = json.loads(snapshot.read_text())
                row = next(row for row in before["files"] if row["path"] == "guide.md")
                self.assertEqual(row["sha256"], hashlib.sha256(b"start").hexdigest())
                original.write_bytes(b"after")
                self.assertFalse(d.capture_start_files(route))
                self.assertEqual(json.loads(snapshot.read_text()), before)

    def test_direct_document_finish_records_real_worktree_bytes_and_start_changes(self):
        with tempfile.TemporaryDirectory() as tmp:
            project = Path(tmp) / "project"
            project.mkdir()
            root = project / ".agent_reports"
            root.mkdir()
            subprocess.run(["git", "init", "-q", str(project)], check=True)
            (project / "docs").mkdir()
            doc = project / "docs/guide.md"
            doc.write_bytes(b"A")
            subprocess.run(["git", "-C", str(project), "add", "docs/guide.md"], check=True)
            subprocess.run(["git", "-C", str(project), "-c", "user.name=Fixture", "-c", "user.email=f@example.test",
                            "commit", "-qm", "initial"], check=True)
            head = subprocess.check_output(["git", "-C", str(project), "rev-parse", "HEAD"]).decode().strip()
            old = project / "old.txt"
            old.write_bytes(b"old")
            route = {"route_id": "rt-" + "a" * 16, "artifact_root": str(root), "cwd": str(project),
                     "source_commit": head, "source_repository": {"git_common_dir": {"path": str(project / ".git")}},
                     "repository_paths": {"checkout_top": str(project), "primary_top": str(project)}}
            self.assertTrue(d.capture_start_files(route))
            old.write_bytes(b"old edited")
            (project / "new.txt").write_bytes(b"new")
            doc.write_bytes(b"B")
            subprocess.run(["git", "-C", str(project), "add", "docs/guide.md"], check=True)
            doc.write_bytes(b"C")
            rows = d.finish_rows(route, {"write_scope": ["target-artifact"]}, head, str(project), {}, root=root)
            candidates = {Path(row["path"]).name: row for row in rows if row.get("role") == "candidate"}
            self.assertEqual(set(candidates), {"guide.md", "old.txt", "new.txt"}, rows)
            self.assertEqual(candidates["guide.md"]["version"]["sha256"], hashlib.sha256(b"C").hexdigest())
            self.assertEqual(candidates["guide.md"]["note"], ["dirty", "staged-differs"])
            self.assertEqual(candidates["guide.md"]["prior"]["sha256"], hashlib.sha256(b"A").hexdigest())
            summary = next(row for row in rows if row.get("unit") == "folder")
            self.assertFalse(summary["coverage"]["failed"])

    def test_direct_document_listing_never_asks_git_for_untracked_artifacts(self):
        with tempfile.TemporaryDirectory() as tmp:
            project = Path(tmp) / "project"
            root = project / ".agent_reports"
            (project / "docs").mkdir(parents=True)
            root.mkdir()
            git = ["git", "-C", str(project), "-c", "user.name=Fixture", "-c", "user.email=f@example.test"]
            subprocess.run([*git, "init", "-q"], check=True)
            for name in ("moved.md", "renamed.md", "filed.md"):
                (project / "docs" / name).write_text(f"{name}\n" * 30)
            subprocess.run([*git, "add", "-A"], check=True)
            subprocess.run([*git, "commit", "-qm", "initial"], check=True)
            head = subprocess.check_output([*git, "rev-parse", "HEAD"]).decode().strip()
            (root / "log.md").write_text("artifact")
            (project / "draft.md").write_text("draft")
            route = {"route_id": "rt-" + "a" * 16, "artifact_root": str(root), "cwd": str(project),
                     "source_commit": head, "source_repository": {"git_common_dir": {"path": str(project / ".git")}},
                     "repository_paths": {"checkout_top": str(project), "primary_top": str(project)}}
            run, listed = subprocess.run, []

            def watched(command, **options):
                result = run(command, **options)
                listed.append(result.stdout or b"")
                return result
            with mock.patch.object(d.subprocess, "run", side_effect=watched):
                self.assertTrue(d.capture_start_files(route))
                (root / "late.md").write_text("artifact")
                (project / "late.md").write_text("late")
                run([*git, "mv", "docs/renamed.md", "docs/named.md"], check=True)
                run([*git, "mv", "docs/filed.md", ".agent_reports/filed.md"], check=True)
                # Edited and staged, then moved among the artifacts: git still lists the staged edit.
                with open(project / "docs/moved.md", "a") as stream:
                    stream.write("edit\n")
                run([*git, "add", "docs/moved.md"], check=True)
                os.replace(project / "docs/moved.md", root / "moved.md")
                run([*git, "add", "-N", ".agent_reports/moved.md"], check=True)
                rows = d.finish_rows(route, {"write_scope": ["target-artifact"]}, head, str(project), {}, root=root)
            self.assertNotRegex(b"".join(listed), rb"\.agent_reports/(log|late)\.md")
            self.assertEqual({str(Path(row["path"]).relative_to(project)) for row in rows if row.get("role") == "candidate"},
                             {"late.md", "docs/named.md", "docs/moved.md"}, rows)

    def test_stage_document_version_comes_from_bound_commit_not_checkout(self):
        with tempfile.TemporaryDirectory() as tmp:
            project = Path(tmp) / "project"
            project.mkdir()
            subprocess.run(["git", "init", "-q", str(project)], check=True)
            (project / "docs").mkdir()
            target = project / "docs/guide.md"
            target.write_bytes(b"A")
            env = {**os.environ, "GIT_AUTHOR_NAME": "Fixture", "GIT_AUTHOR_EMAIL": "f@example.test",
                   "GIT_COMMITTER_NAME": "Fixture", "GIT_COMMITTER_EMAIL": "f@example.test"}
            def commit(message):
                subprocess.run(["git", "-C", str(project), "add", "-A"], check=True, env=env)
                subprocess.run(["git", "-C", str(project), "commit", "-qm", message], check=True, env=env)
                return subprocess.check_output(["git", "-C", str(project), "rev-parse", "HEAD"], env=env).decode().strip()
            first = commit("first")
            target.write_bytes(b"B")
            second = commit("second")
            target.write_bytes(b"edited later")
            common = str(project / ".git")
            route = {"source_commit": first, "source_repository": {"git_common_dir": {"path": common}},
                     "repository_paths": {"checkout_top": str(project), "primary_top": str(project)}}
            declaration = {"path": str(target), "repository": common, "checkout_top": str(project), "repo_path": "docs/guide.md"}
            record = {"completion": {"targets": [declaration]}}
            row = d.staged_target_change(record, route, {"head_commit": second}, declaration, git=True)
            self.assertEqual(row["version"]["sha256"], hashlib.sha256(b"B").hexdigest())
            self.assertEqual(row["prior"]["sha256"], hashlib.sha256(b"A").hexdigest())
            declaration["version"] = {"sha256": hashlib.sha256(b"different").hexdigest()}
            self.assertEqual(d.staged_target_change(record, route, {"head_commit": second}, declaration, git=True)
                             ["note"], "target-mismatch")
            same_commit = {**route, "source_commit": second}
            dirty = d.staged_target_change(record, same_commit, {"head_commit": second}, declaration, git=True)
            self.assertEqual((dirty["version"]["sha256"], dirty["note"]), (hashlib.sha256(b"different").hexdigest(), "dirty"))
            declaration.pop("version")
            target.unlink()
            deleted = commit("delete")
            row = d.staged_target_change(record, same_commit, {"head_commit": deleted}, declaration, git=True)
            self.assertEqual((row["version"]["kind"], row["note"]), ("unknown", "deleted"))

    def test_undeclared_stage_candidates_keep_seal_bound_ids_after_rebuild(self):
        with tempfile.TemporaryDirectory() as tmp:
            project = Path(tmp) / "project"
            project.mkdir()
            root = project / ".agent_reports"
            root.mkdir()
            subprocess.run(["git", "init", "-q", str(project)], check=True)
            (project / "initial.txt").write_text("initial")
            env = {**os.environ, "GIT_AUTHOR_NAME": "Fixture", "GIT_AUTHOR_EMAIL": "f@example.test",
                   "GIT_COMMITTER_NAME": "Fixture", "GIT_COMMITTER_EMAIL": "f@example.test"}
            def commit(message):
                subprocess.run(["git", "-C", str(project), "add", "-A", "--", ".", ":!.agent_reports"], check=True, env=env)
                subprocess.run(["git", "-C", str(project), "commit", "-qm", message], check=True, env=env)
                return subprocess.check_output(["git", "-C", str(project), "rev-parse", "HEAD"], env=env).decode().strip()
            source = commit("initial")
            (project / "a.md").write_text("A")
            (project / "b.md").write_text("B")
            head = commit("two documents")
            ids = ["art_" + "1" * 32, "art_" + "2" * 32]
            record = {"cycle_id": "cyc_" + "a" * 32, "completion": {"candidate_ids": ids, "at": "2026-12-14T00:00:00Z"}}
            route = {"source_commit": source, "source_repository": {"git_common_dir": {"path": str(project / ".git")}},
                     "repository_paths": {"checkout_top": str(project), "primary_top": str(project)}}
            outcome = {"head_commit": head}
            first = d._stage_undeclared_candidates(root, record, route, outcome, git=True)
            (project / "a.md").unlink()
            again = d._stage_undeclared_candidates(root, record, route, outcome, git=True)
            self.assertEqual(first, again)
            self.assertEqual([row["artifact_id"] for row in first], ids)
            self.assertEqual([Path(row["path"]).name for row in first], ["a.md", "b.md"])

    def test_applied_result_compares_committed_blob_to_sealed_copy(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            root, project = base / "root", base / "project"
            root.mkdir(); project.mkdir()
            subprocess.run(["git", "init", "-q", str(project)], check=True)
            (project / "assets").mkdir()
            logo = project / "assets/logo.svg"
            env = {**os.environ, "GIT_AUTHOR_NAME": "Fixture", "GIT_AUTHOR_EMAIL": "f@example.test",
                   "GIT_COMMITTER_NAME": "Fixture", "GIT_COMMITTER_EMAIL": "f@example.test"}
            def commit(data):
                logo.write_bytes(data)
                subprocess.run(["git", "-C", str(project), "add", "assets/logo.svg"], check=True, env=env)
                subprocess.run(["git", "-C", str(project), "commit", "-qm", "change"], check=True, env=env)
                return subprocess.check_output(["git", "-C", str(project), "rev-parse", "HEAD"], env=env).decode().strip()
            source, head = commit(b"old"), commit(b"new")
            cycle_id, revision = "cyc_" + "a" * 32, "mrev_" + "b" * 32
            digest = hashlib.sha256(b"new").hexdigest()
            doc = {"manifest_revision_id": revision, "cycle": {"cycle_id": cycle_id, "state": "completed"},
                   "artifact_revisions": [{"locator": {"path": "artifacts/designs/logo.svg"},
                       "content_digest": "sha256:" + digest, "artifact_id": "art_" + "c" * 32}]}
            snap = artifact_lifecycle.manifest_snapshot_path(root, cycle_id, revision)
            snap.parent.mkdir(parents=True)
            snap.write_text(json.dumps(doc))
            parent_route = {"cwd": str(project), "capability": "autopilot-design", "nodes": [{"id": "handoff"}]}
            parent_route["route_hash"] = route_identity.route_hash(parent_route)
            parent_path = root / "route.json"
            parent_path.write_text(json.dumps(parent_route))
            declaration = {"path": str(logo), "from": "designs/logo.svg", "applied": False,
                           "rel": "artifacts/designs/05_handoff/target.json"}
            parent = {"cycle_id": cycle_id, "route_file": str(parent_path), "completion": {
                "revision_id": revision, "manifest_digest": artifact_manifest.manifest_digest(doc), "targets": [declaration]}}
            route = {"route_id": "rt-test", "route_hash": "test-hash", "cwd": str(project), "source_commit": source,
                     "source_repository": {"git_common_dir": {"path": str(project / ".git")}},
                     "repository_paths": {"primary_top": str(project)},
                     "applies": [{"path": "assets/logo.svg", "repo_path": "assets/logo.svg", "cycle_id": cycle_id, "sha256": digest}]}
            outcome = {"route_hash": "test-hash", "terminal_gate_proven": True, "head_commit": head, "closed_at": "2026-12-14T00:00:00Z"}
            with mock.patch.object(d.artifact_producer_store, "read_cycle_record", return_value=parent):
                result = d.applied_results(root, route, outcome, git=True)
                self.assertEqual(result[0]["continuity"], "applied")
                self.assertEqual(result[0]["version"]["sha256"], digest)
                self.assertEqual(logo.read_bytes(), b"new")
                observed_filter = base / "filter-observed"
                git = ["git", "-C", str(project)]
                subprocess.run([*git, "config", "filter.observed.clean", f"tee {shlex.quote(str(observed_filter))}"],
                               check=True, env=env)
                (project / ".gitattributes").write_text("*.svg text eol=crlf filter=observed\n")
                subprocess.run([*git, "add", ".gitattributes"], check=True, env=env)
                normalized = b"normalized logo\n"
                working = b"normalized logo\r\n"
                normalized_commit = commit(working)
                self.assertTrue(observed_filter.is_file())
                observed_filter.unlink()
                route["source_commit"] = head
                outcome["head_commit"] = normalized_commit
                for sealed, expected in ((normalized, "applied"), (working, "unverified")):
                    with self.subTest(expected=expected):
                        seal = hashlib.sha256(sealed).hexdigest()
                        route["applies"][0]["sha256"] = seal
                        doc["artifact_revisions"][0]["content_digest"] = "sha256:" + seal
                        snap.write_text(json.dumps(doc))
                        parent["completion"]["manifest_digest"] = artifact_manifest.manifest_digest(doc)
                        read = d.applied_results(root, route, outcome, git=True)[0]
                        self.assertEqual(read["continuity"], expected)
                        self.assertEqual(read["version"]["sha256"], hashlib.sha256(normalized).hexdigest())
                        if expected != "applied":
                            self.assertEqual(read["note"], "applied-bytes-differ")
                        self.assertFalse(observed_filter.exists())
                        self.assertEqual(logo.read_bytes(), working)

    def test_apply_followup_names_only_requested_replacements(self):
        import route_plan
        with tempfile.TemporaryDirectory() as tmp:
            root, project = Path(tmp) / "root", Path(tmp) / "project"
            root.mkdir(); project.mkdir()
            cycle = root / "cycle"
            record = {"state": "sealed", "cycle_state": "completed", "cycle_id": "cyc_" + "a" * 32,
                      "campaign_id": "camp_" + "b" * 32, "completion": {"targets": [
                          {"path": str(project / "logo.svg"), "from": "design/logo.svg", "applied": False,
                           "rel": "artifacts/designs/05_handoff/target.json"},
                          {"path": str(project / "icon.svg"), "from": "design/icon.svg", "applied": False,
                           "rel": "artifacts/designs/05_handoff/target.json"}]}}
            document = {"artifact_revisions": [
                {"locator": {"path": "artifacts/design/logo.svg"}, "content_digest": "sha256:" + "a" * 64,
                 "artifact_id": "art_" + "a" * 32},
                {"locator": {"path": "artifacts/design/icon.svg"}, "content_digest": "sha256:" + "b" * 64,
                 "artifact_id": "art_" + "b" * 32}]}
            route = {"capability": "autopilot-design", "cwd": str(project), "artifact_root": str(root),
                     "nodes": [{"id": "handoff"}], "replaces": ["logo.svg"]}
            with mock.patch.object(route_plan, "completed_cycle", return_value=record), \
                 mock.patch.object(d, "completion_snapshot", return_value=(document, None)), \
                 mock.patch.object(d.artifact_producer_store, "cycle_dir", return_value=cycle):
                followup = d.apply_followup(route)
                self.assertEqual([row["path"] for row in followup["targets"]], ["logo.svg"])
                self.assertEqual(followup["unrequested"], ["icon.svg"])
                self.assertEqual(followup["argv"].count("--apply"), 1)
                self.assertEqual(followup["argv"][followup["argv"].index("--apply") + 1], "logo.svg")
                self.assertIsNone(d.apply_followup({**route, "capability": "autopilot-research", "delivers": "reference"}))

    def test_direct_non_git_finish_distinguishes_changed_and_unchanged_existing_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            project = Path(tmp) / "project"
            project.mkdir()
            root = project / ".agent_reports"
            root.mkdir()
            (project / "changed.md").write_bytes(b"start")
            (project / "unchanged.md").write_bytes(b"same")
            route = {"route_id": "rt-" + "a" * 16, "artifact_root": str(root), "cwd": str(project),
                     "source_commit": "unversioned"}
            self.assertTrue(d.capture_start_files(route))
            (project / "changed.md").write_bytes(b"after")
            (project / "new.md").write_bytes(b"new")
            rows = d.finish_rows(route, {"write_scope": ["target-artifact"]}, None, str(project), {}, root=root)
            candidates = {Path(row["path"]).name for row in rows if row.get("role") == "candidate"}
            self.assertEqual(candidates, {"changed.md", "new.md"}, rows)
            self.assertFalse(next(row for row in rows if row.get("unit") == "folder")["coverage"]["failed"])

    def test_unhashed_existing_file_is_counted_only_in_its_finish_summary(self):
        with tempfile.TemporaryDirectory() as tmp:
            project = Path(tmp) / "project"
            project.mkdir()
            root = project / ".agent_reports"
            root.mkdir()
            (project / "unknown.md").write_bytes(b"same")
            route = {"route_id": "rt-" + "a" * 16, "artifact_root": str(root), "cwd": str(project),
                     "source_commit": "unversioned"}
            self.assertTrue(d.capture_start_files(route))
            snapshot = root / ".runtime/inline-finish/v1" / route["route_id"] / "start-files.json"
            start = json.loads(snapshot.read_text())
            start["files"][0]["sha256"] = None
            snapshot.write_text(json.dumps(start))
            rows = d.finish_rows(route, {"write_scope": ["target-artifact"]}, None, str(project), {}, root=root)
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["coverage"]["unverified_existing"], 1)

    def test_finish_git_calls_share_one_deadline(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project = root / "project"
            project.mkdir()
            artifact_root = project / ".agent_reports"
            artifact_root.mkdir()
            (project / "doc.md").write_text("doc")
            executable = root / "git"
            executable.write_text("#!/usr/bin/python3\nimport os,sys,time\n"
                "with open(os.environ['FAKE_GIT_LOG'],'a') as f: f.write('call\\n')\n"
                "time.sleep(4)\n"
                "if 'diff' in sys.argv: sys.stdout.buffer.write(b'M\\0doc.md\\0')\n")
            executable.chmod(0o755)
            log = root / "git-calls.log"
            route = {"route_id": "rt-" + "a" * 16, "cwd": str(project), "source_commit": "a" * 40,
                     "source_repository": {"git_common_dir": {"path": str(root / "gitdir")}},
                     "repository_paths": {"checkout_top": str(project), "primary_top": str(project)}}
            with mock.patch.dict(os.environ, {"PATH": str(root), "FAKE_GIT_LOG": str(log)}):
                started = time.monotonic()
                rows = d.finish_rows(route, {"write_scope": ["target-artifact"]}, "b" * 40,
                                     str(project), {}, root=artifact_root)
                elapsed = time.monotonic() - started
            self.assertTrue(rows[0]["coverage"]["failed"])
            self.assertLess(elapsed, 11.5)
            self.assertLessEqual(len(log.read_text().splitlines()), 5)
    def test_candidates_use_stop_evidence_not_later_bytes(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            project, outside = base / "project", base / "elsewhere"
            project.mkdir(); outside.mkdir()
            artifact_root = project / ".agent_reports"
            artifact_root.mkdir()
            file = outside / "summary.md"
            file.write_bytes(b"later")
            digest = hashlib.sha256(b"at stop").hexdigest()
            rows = d.candidate_rows({"cwd": str(project)}, [str(file)], 0,
                                    versions={str(file): digest}, eligible={str(file): "regular"}, root=artifact_root)
            self.assertEqual(rows[0]["version"]["sha256"], digest)
            file.unlink()
            self.assertEqual(d.candidate_rows({"cwd": str(project)}, [str(file)], 0,
                             versions={str(file): digest}, eligible={str(file): "regular"}, root=artifact_root)[0]
                             ["version"]["sha256"], digest)
            self.assertEqual(d.candidate_rows({"cwd": str(project)}, [str(file)], 0,
                             eligible={str(file): "other"}, root=artifact_root), [])
            old = d.candidate_rows({"cwd": str(project)}, [str(file)], 0, root=artifact_root)[0]
            self.assertEqual((old["version"]["kind"], old["note"]), ("unknown", "version-unbound"))

    def test_decision_ledger_keeps_history_and_refuses_occupied_move(self):
        with tempfile.TemporaryDirectory() as tmp, \
             mock.patch.object(d.artifact_lifecycle, "read_root_identity", return_value=SimpleNamespace(artifact_root_id="root_" + "a" * 32)), \
             mock.patch.object(d, "DECISIONS_PIECE_BYTES", 600):
            root = Path(tmp)
            first, second = "art_" + "1" * 32, "art_" + "2" * 32
            base = {"actor": {"kind": "cli"}, "result": {"version": {"kind": "unknown"}}}
            self.assertEqual(d.append_decision(root, {**base, "action": "add", "deliverable_id": first,
                                                      "path": "/first"})["status"], "recorded")
            self.assertEqual(d.append_decision(root, {**base, "action": "add", "deliverable_id": second,
                                                      "path": "/first"})["status"], "already-listed")
            d.append_decision(root, {**base, "action": "add", "deliverable_id": second, "path": "/second"})
            with self.assertRaisesRegex(ValueError, "location-occupied"):
                d.append_decision(root, {**base, "action": "move", "deliverable_id": second,
                                         "from": "/second", "path": "/first"})
            d.append_decision(root, {**base, "action": "retire", "deliverable_id": first})
            d.append_decision(root, {**base, "action": "move", "deliverable_id": second,
                                     "from": "/second", "path": "/first"})
            ledger = d.read_decisions(root)
            self.assertEqual([row["action"] for row in ledger["events"]], ["add", "add", "retire", "move"])
            self.assertGreater(len(d._decision_pieces(root)), 1)
            with mock.patch.object(d.artifact_lifecycle, "read_root_identity", return_value=SimpleNamespace(artifact_root_id="root_" + "b" * 32)):
                with self.assertRaisesRegex(ValueError, "foreign-root"):
                    d.read_decisions(root)

    def test_journal_results_use_finish_bound_revision_not_later_correction(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / ".agent_reports"
            campaign = root / "campaigns/example"
            campaign.mkdir(parents=True)
            camp_id = "camp_" + "a" * 32
            (campaign / "campaign.json").write_text(json.dumps({"campaign_id": camp_id}))
            route_id = "rt-" + "a" * 16
            route = {"route_id": route_id, "route_hash": "sha256:" + "b" * 64, "capability": "autopilot-code"}
            binding = {"path": "campaigns/example/journals/2026-12-14.md", "campaign_id": camp_id,
                       "route_id": route_id, "route_hash": route["route_hash"], "at": "2026-12-14T00:00:00Z"}
            artifact_id = "art_" + "c" * 32
            row = {"path": "/synthetic/result.md", "role": "candidate", "unit": "file",
                   "artifact_id": artifact_id, "version": {"kind": "sha256", "sha256": "d" * 64}}
            first = artifact_journal.append(root, binding, origin={"route": route_id}, body="first", summary="first", results=[row])
            later = artifact_journal.append(root, binding, origin={"route": route_id}, body="changed", summary="changed",
                   results=[{**row, "version": {"kind": "sha256", "sha256": "e" * 64}}],
                   correction={"actor": {"kind": "cli"}, "source": "fixture", "reason": "correction"})
            intent = {"route_hash": route["route_hash"], "entries": [{"path": first["reference"], "digest": first["digest"]}]}
            finish_id = hashlib.sha256(artifact_journal.canonical(intent)).hexdigest()
            finish = root / ".runtime/inline-finish/v1" / route_id / "finish.json"
            finish.parent.mkdir(parents=True)
            finish.write_text(json.dumps({"intent": intent, "inline_finish_id": finish_id}))
            outcome = {"terminal_gate_proven": True, "route_hash": route["route_hash"], "inline_finish_id": finish_id}
            day = root / binding["path"]
            facts = d.journal_results(root, {**later, "_day_path": str(day)}, route, outcome)
            self.assertEqual(facts[0]["version"]["sha256"], "d" * 64)
            finish.unlink()
            facts = d.journal_results(root, {**later, "_day_path": str(day)}, route, outcome)
            self.assertIn("unbound-revision", facts[0]["note"])

    def test_source_listing_accepts_absent_directories_and_refuses_symlinked_runtime(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "root"
            root.mkdir()
            self.assertEqual(d._source_listing(root, {}), [])
            (root / "campaigns/demo/journals").mkdir(parents=True)
            day = root / "campaigns/demo/journals/2026-12-14.md"
            day.write_text("# Work journal 2026-12-14\n")
            rows = d._source_listing(root, {})
            self.assertEqual([row["key"] for row in rows], ["day:campaigns/demo/journals/2026-12-14.md"])
            outside = Path(tmp) / "outside"
            outside.mkdir()
            (root / ".runtime").symlink_to(outside)
            with self.assertRaises(artifact_journal.JournalError):
                d._source_listing(root, {})

    def test_concurrent_adds_at_one_location_have_one_owner(self):
        with tempfile.TemporaryDirectory() as tmp, \
             mock.patch.object(d.artifact_lifecycle, "read_root_identity", return_value=SimpleNamespace(artifact_root_id="root_" + "a" * 32)):
            root = Path(tmp)
            def add(digit):
                return d.append_decision(root, {"actor": {"kind": "cli"}, "action": "add",
                                                "deliverable_id": "art_" + digit * 32, "path": "/same", "result": {}})
            with ThreadPoolExecutor(max_workers=2) as pool:
                results = list(pool.map(add, ["1", "2"]))
            self.assertEqual(sorted(row["status"] for row in results), ["already-listed", "recorded"])
            self.assertEqual(len(d.read_decisions(root)["events"]), 1)

    def test_missing_location_key_does_not_allow_duplicate_result(self):
        with tempfile.TemporaryDirectory() as tmp, \
             mock.patch.object(d.artifact_lifecycle, "read_root_identity", return_value=SimpleNamespace(artifact_root_id="root_" + "a" * 32)):
            root = Path(tmp)
            group = root / ".runtime/deliverables/groups" / ("b" * 32)
            group.mkdir(parents=True)
            existing = "art_" + "1" * 32
            (group / "summary.json").write_text(json.dumps({"keys": ["location:/same"],
                "items": [{"id": existing, "path": "/same", "state": "current"}]}))
            result = d.append_decision(root, {"actor": {"kind": "cli"}, "action": "add",
                                      "deliverable_id": "art_" + "2" * 32, "path": "/same", "result": {}})
            self.assertEqual(result, {"status": "already-listed", "deliverable_id": existing})
            self.assertFalse((root / d.DECISIONS_REL).exists())

    def test_fold_keeps_verified_pending_and_conflicting_versions_distinct(self):
        ids = ["art_" + digit * 32 for digit in "1234"]
        def fact(index, version, previous=None):
            return {"path": "/project/doc.md", "artifact_id": ids[index], "role": "deliverable", "unit": "file",
                    "source_key": f"source:{index}", "finished_at": f"2026-12-14T00:00:0{index}Z",
                    "version": {"kind": "sha256", "sha256": version * 64},
                    **({"prior": {"sha256": previous * 64}} if previous else {})}
        facts = [fact(0, "a"), fact(1, "b", "a"), fact(2, "c")]
        folded = d.fold_group(list(reversed(facts)), [])
        item = folded["deliverables"][0]
        self.assertEqual(item["id"], ids[0])
        self.assertEqual(item["version"]["sha256"], "b" * 64)
        self.assertEqual(item["state"], "pending")
        self.assertEqual(item["pending"][0]["version"]["sha256"], "c" * 64)
        confirm = {"event_id": "evt_" + "a" * 32, "action": "confirm", "deliverable_id": ids[0],
                   "at": "2026-12-14T00:00:04Z"}
        self.assertEqual(d.fold_group(facts, [confirm])["deliverables"][0]["version"]["sha256"], "c" * 64)
        conflict = d.fold_group([*facts[:2], fact(3, "d", "a")], [])["deliverables"][0]
        self.assertEqual(conflict["state"], "undetermined")
        self.assertEqual(conflict["continuity"], "conflict")

    def test_choice_before_candidate_uses_the_same_source_identity(self):
        candidate = {"source_key": "cycle:source", "artifact_id": "art_" + "1" * 32, "path": "/design/option",
                     "role": "candidate", "unit": "file", "version": {"kind": "sha256", "sha256": "a" * 64},
                     "finished_at": "2026-12-14T00:00:03Z"}
        choice = {"source_key": "chosen:source", "target_source": "cycle:source", "artifact_id": "art_" + "2" * 32,
                  "observed": "chosen", "match": "completed-copy", "finished_at": "2026-12-14T00:00:01Z"}
        result = d.fold_group([candidate, choice], [])["deliverables"][0]
        self.assertEqual((result["id"], result["role"], result["continuity"]), (candidate["artifact_id"], "deliverable", "chosen"))
        self.assertIn(choice["artifact_id"], result["aliases"])

    def test_grouping_joins_move_chains_and_retains_work_ids(self):
        first = {"source_key": "cycle:first", "artifact_id": "art_" + "1" * 32, "path": "/a",
                 "role": "deliverable", "unit": "file", "version": {"kind": "sha256", "sha256": "a" * 64},
                 "finished_at": "2026-12-14T00:00:01Z"}
        second = {"source_key": "cycle:second", "artifact_id": "art_" + "2" * 32, "path": "/b",
                  "role": "deliverable", "unit": "file", "version": {"kind": "sha256", "sha256": "b" * 64},
                  "prior": {"sha256": "a" * 64}, "finished_at": "2026-12-14T00:00:03Z"}
        move = {"event_id": "evt_" + "a" * 32, "action": "move", "deliverable_id": first["artifact_id"],
                "from": "/a", "path": "/b", "at": "2026-12-14T00:00:02Z"}
        groups, pending = d._group_facts([second, first], [move])
        self.assertEqual(len(groups), 1)
        item = next(iter(groups.values()))["items"][0]
        self.assertEqual((item["id"], item["path"], item["version"]["sha256"]), (first["artifact_id"], "/b", "b" * 64))
        self.assertIn(second["artifact_id"], item["aliases"])
        self.assertEqual(pending, [])

    def test_cycle_results_distinguish_design_options_and_research_purpose(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cycle = root / "cycle"
            record = {"state": "sealed", "cycle_state": "completed", "cycle_id": "cyc_" + "a" * 32,
                      "campaign_id": "camp_" + "b" * 32, "completion": {"at": "2026-12-14T00:00:00Z"}}
            def revision(path, digit):
                return {"locator": {"path": path}, "content_digest": "sha256:" + digit * 64,
                        "artifact_id": "art_" + digit * 32}
            document = {"artifact_revisions": [revision("artifacts/designs/03_components/a.html", "1"),
                        revision("artifacts/designs/03_components/b.html", "2"),
                        revision("artifacts/designs/03_components/summary.md", "3"),
                        revision("artifacts/designs/05_handoff/exports/logo.svg", "4"),
                        revision("artifacts/designs/05_handoff/handoff.md", "5")]}
            route = {"capability": "autopilot-design", "route_id": "rt-1", "nodes": [{"id": "build"}]}
            with mock.patch.object(d, "completion_snapshot", return_value=(document, None)), \
                 mock.patch.object(d, "_cycle_routes", return_value=[(route, {})]), \
                 mock.patch.object(d.artifact_producer_store, "cycle_dir", return_value=cycle):
                facts = d.cycle_results(root, record)
                self.assertEqual({Path(row["path"]).name for row in facts}, {"a.html", "b.html"})
                self.assertTrue(all(row["role"] == "candidate" for row in facts))
                route["nodes"].append({"id": "handoff"})
                facts = d.cycle_results(root, record)
                self.assertEqual({Path(row["path"]).name for row in facts}, {"03_components", "logo.svg"})
                self.assertTrue(all(row["role"] == "deliverable" for row in facts))
                research = {"capability": "autopilot-research", "route_id": "rt-2", "nodes": []}
                doc = {"artifact_revisions": [revision("artifacts/report/00_briefing.md", "6")]}
                with mock.patch.object(d, "completion_snapshot", return_value=(doc, None)), \
                     mock.patch.object(d, "_cycle_routes", return_value=[(research, {})]):
                    self.assertEqual(d.cycle_results(root, record)[0]["role"], "candidate")
                    record["completion"]["targets"] = [{"path": "/other-project/report.md",
                        "from": "report/00_briefing.md", "rel": "artifacts/report/target.json"}]
                    facts = d.cycle_results(root, record)
                    self.assertTrue(all(row["role"] == "candidate" for row in facts))
                    self.assertTrue(all(str(row["path"]).startswith(str(cycle)) for row in facts))
                    research["delivers"] = "deliverable"
                    self.assertEqual(d.cycle_results(root, record)[0]["role"], "deliverable")
                    research["delivers"] = "reference"
                    self.assertEqual(d.cycle_results(root, record), [])

    def test_lab_report_takes_precedence_over_run_output_and_run_records(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            cycle = root / "cycle"
            record = {"state": "sealed", "cycle_state": "completed", "cycle_id": "cyc_" + "a" * 32,
                      "campaign_id": "camp_" + "b" * 32, "completion": {"at": "2026-12-14T00:00:00Z"}}
            route = {"capability": "autopilot-lab", "route_id": "rt-a", "nodes": [{"id": "full-run"}]}
            run = "artifacts/experiments/trial/"
            stored = ["output/model.pt", "output/table.csv", "logs/output.log", "run.json", "summary.md", "STORY.md"]
            report = ["report/index.html", "report/REPORT.md", "report/report_manifest.json"]

            def revisions(names):
                return {"artifact_revisions": [{"locator": {"path": run + name},
                        "content_digest": hashlib.sha256(name.encode()).hexdigest(), "artifact_id": f"art_{index:032x}"}
                        for index, name in enumerate(names, 1)]}

            with (mock.patch.object(d, "completion_snapshot", return_value=(revisions(stored), None)) as snapshot,
                  mock.patch.object(d, "_cycle_routes", return_value=[(route, {})]),
                  mock.patch.object(d.artifact_producer_store, "cycle_dir", return_value=cycle)):
                rows = d.cycle_results(root, record)
                self.assertEqual([(row["path"], row["unit"], row["role"]) for row in rows],
                                 [(str(cycle / run / "output"), "folder", "deliverable")])
                snapshot.return_value = (revisions(stored + report), None)
                route["nodes"].append({"id": "report"})
                rows = d.cycle_results(root, record)
                self.assertEqual([(row["path"], row["primary"]) for row in rows],
                                 [(str(cycle / run / "report"), "index.html")])

    def test_a_sibling_worktree_is_not_an_external_candidate(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            primary, sibling = root / "primary", root / "sibling"
            primary.mkdir(); sibling.mkdir()
            common = primary / ".git"
            worktree_gitdir = common / "worktrees/sibling"
            worktree_gitdir.mkdir(parents=True)
            (worktree_gitdir / "commondir").write_text("../..\n")
            (sibling / ".git").write_text("gitdir: " + str(worktree_gitdir) + "\n")
            path = sibling / "source.py"
            path.write_text("x")
            route = {"cwd": str(primary), "source_repository": {"git_common_dir": {"path": str(common)}}}
            self.assertEqual(d.candidate_rows(route, [str(path)], 0, root=primary / ".agent_reports"), [])

    def test_target_probe_supports_separate_git_directory(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project, gitdir = root / "project", root / "metadata/git-store"
            project.mkdir(); gitdir.parent.mkdir()
            subprocess.run(["git", "init", "-q", "--separate-git-dir", str(gitdir), str(project)], check=True)
            (project / "ui").mkdir()
            (project / "ui/doc.md").write_bytes(b"doc")
            row = d._probe_target("doc.md", project / "ui", deadline=time.monotonic() + 2)
            self.assertEqual(row["repository"], str(gitdir))
            self.assertEqual(row["checkout_top"], str(project))
            self.assertEqual(row["repo_path"], "ui/doc.md")
            sealed = d.repository_paths(project / "ui", {"git_common_dir": {"path": str(gitdir)}},
                                        artifact_root=root, source_commit="a" * 40)
            self.assertEqual(sealed, {"prefix": "ui/", "checkout_top": str(project), "primary_top": str(project)})
            self.assertIsNone(d.repository_paths(project / "ui", {"git_common_dir": {"path": str(root / "wrong")}},
                                                artifact_root=root))

    def test_linked_checkout_finds_primary_without_scanning_worktrees(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project, linked = root / "project", root / "linked"
            project.mkdir()
            subprocess.run(["git", "init", "-q", str(project)], check=True)
            (project / "doc.md").write_text("initial")
            subprocess.run(["git", "-C", str(project), "add", "doc.md"], check=True)
            subprocess.run(["git", "-C", str(project), "-c", "user.name=Fixture", "-c", "user.email=f@example.test",
                            "commit", "-qm", "initial"], check=True)
            subprocess.run(["git", "-C", str(project), "worktree", "add", "-q", "-b", "fixture", str(linked)], check=True)
            real_run, commands = subprocess.run, []
            def observed(argv, **kwargs):
                commands.append(argv)
                return real_run(argv, **kwargs)
            with mock.patch.object(d.subprocess, "run", side_effect=observed):
                locations = d.repository_paths(linked, {"git_common_dir": {"path": str(project / ".git")}}, artifact_root=root)
            self.assertEqual(locations["primary_top"], str(project))
            self.assertEqual(locations["checkout_top"], str(linked))
            self.assertFalse(any("worktree" in command and "list" in command for command in commands))


    def test_separate_git_directory_uses_preparation_and_parent_without_listing_worktrees(self):
        import capability_route_worktree as worktrees
        with tempfile.TemporaryDirectory(prefix="separate-git-location-") as tmp:
            base = Path(tmp)
            project, common, origin, artifacts = [base / part for part in ("project", "git-data", "origin", "artifacts")]
            (project / "ui").mkdir(parents=True)
            artifacts.mkdir()

            def git(cwd, *args):
                return subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True).stdout.strip()

            git(project, "init", "-q", "-b", "main", "--separate-git-dir", str(common))
            (project / "ui/logo.svg").write_text("old logo\n")
            git(project, "add", "ui/logo.svg")
            git(project, "-c", "user.name=Fixture", "-c", "user.email=f@example.test", "commit", "-qm", "initial")
            git(base, "clone", "--bare", str(project), str(origin))
            git(project, "remote", "add", "origin", str(origin))
            original = worktrees._worktree_git

            def observe(cwd, *args):
                self.assertNotEqual(args[:2], ("worktree", "list"))
                return original(cwd, *args)

            repo = {"git_common_dir": {"path": str(common)}}
            normal = worktrees.prepare_isolated_worktree(project / "ui", "new-work",
                artifact_root=artifacts, preparation_key={"fixture": "normal start"})
            self.assertEqual(normal["state"], "created", normal)
            with mock.patch.object(worktrees, "_worktree_git", side_effect=observe):
                before = d.repository_paths(normal["cwd"], repo, artifact_root=artifacts,
                                            source_commit=normal["base"], preparation_key=normal["preparation_key"])
                self.assertEqual(before, {"prefix": "ui/", "checkout_top": normal["path"], "primary_top": str(project)})
                reuse = worktrees.prepare_isolated_worktree(normal["cwd"], "reuse",
                    artifact_root=artifacts, preparation_key={"fixture": "approved checkout"}, explicitly_approved=True)
                self.assertEqual(reuse["state"], "reused", reuse)
                args = {"artifact_root": artifacts, "source_commit": normal["base"], "preparation_key": reuse["preparation_key"]}
                self.assertIsNone(d.repository_paths(reuse["cwd"], repo, **args)["primary_top"])
                parent = {"route_id": "rt-parent", "source_repository": repo, "repository_paths": before}
                parent["route_hash"] = route_identity.route_hash(parent)
                path = artifacts / "parent.json"
                d._write_projection(path, parent)
                with mock.patch.object(d.artifact_producer_store, "read_cycle_record",
                                       return_value={"route_id": "rt-parent", "route_file": str(path)}):
                    bound = d.repository_paths(reuse["cwd"], repo, parent_cycle_id="cyc_" + "a" * 32, **args)
                self.assertEqual(bound["primary_top"], str(project))


class ProductLinesTest(unittest.TestCase):
    """How much product code a finished work changed, for the review line of its completion summary."""

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.repo = Path(temporary.name) / "repo"
        self.repo.mkdir()
        self.git("init", "-q", "-b", "main")
        self.write({"src/app.py": "a\n" * 10, "src/old_name.py": "".join(f"line {i}\n" for i in range(40))})
        self.base = self.commit("base")
        self.git("switch", "-q", "-c", "work")

    def git(self, *args):
        return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", "-C", str(self.repo), *args],
                              check=True, capture_output=True, text=True).stdout.strip()

    def write(self, files):
        for name, text in files.items():
            path = self.repo / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(text) if isinstance(text, bytes) else path.write_text(text, encoding="utf-8")

    def commit(self, message):
        self.git("add", "-A")
        self.git("commit", "-q", "-m", message)
        return self.git("rev-parse", "HEAD")

    def lines(self, head, **kw):
        return d.product_lines(self.repo / ".git", head, **kw)

    def test_added_and_removed_lines_of_product_files_only(self):
        self.write({"src/app.py": "a\n" * 8 + "b\n" * 3,                      # 2 removed, 3 added
                    "src/한글 이름.py": "x\n" * 4,                             # 4 added, a path Git would quote
                    "README.md": "doc\n" * 50, "package-lock.json": "{\n" * 50, "go.sum": "h\n" * 50, "logo.png": bytes(range(256)) * 9,
                    **{name: "t\n" * 50 for name in (
                        "src/app.test.py", "pkg/app_test.go", "test_app.py", "tests/helper.py", "web/__tests__/a.js",
                        "src/fixtures/a.json", "src/test/java/A.java", "app/src/androidTest/K.kt", "ios/AppTests/A.swift",
                        "web/a.spec.ts")}})
        self.assertEqual(self.lines(self.commit("change")), 9)
        # Names that only look like a test are product code.
        self.write({"tools/run-tests.py": "r\n", "src/latest_run.py": "r\n", "contest/a.py": "r\n"})
        self.assertEqual(self.lines(self.commit("look-alikes")), 12)

    def test_a_renamed_file_counts_only_its_changed_lines(self):
        self.git("mv", "src/old_name.py", "src/new_name.py")
        self.write({"src/new_name.py": "".join(f"line {i}\n" for i in range(39))})
        self.assertEqual(self.lines(self.commit("rename")), 1)

    def test_counts_from_where_the_branch_left_the_default_branch(self):
        self.write({"src/app.py": "a\n" * 11})
        self.commit("mine")
        self.git("switch", "-q", "main")
        self.write({"src/theirs.py": "t\n" * 30})
        self.commit("theirs")
        self.git("switch", "-q", "work")
        self.assertEqual(self.lines(self.git("rev-parse", "HEAD")), 1)          # main moved on: not this work's lines
        self.git("merge", "-q", "--no-edit", "main")
        self.assertEqual(self.lines(self.git("rev-parse", "HEAD")), 1)          # nor after main was merged in
        # The remote's default branch is asked first, whatever its name.
        self.git("update-ref", "refs/remotes/origin/trunk", self.base)
        self.git("symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/trunk")
        self.assertEqual(self.lines(self.git("rev-parse", "HEAD")), 31)

    def test_since_an_earlier_commit_counts_only_what_came_after_it(self):
        self.write({"src/app.py": "b\n" * 30})
        reviewed = self.commit("reviewed")
        self.assertEqual(self.lines(reviewed, since=reviewed), 0)               # nothing after it: known, not unknown
        self.write({"src/app.py": "b\n" * 33, "src/app.test.py": "t\n" * 9})
        head = self.commit("a fix")
        self.assertEqual((self.lines(head), self.lines(head, since=reviewed)), (43, 3))
        self.assertIsNone(self.lines(head, since="0" * 40))
        self.assertEqual(d.default_branch(self.repo / ".git"), self.base)

    def test_what_cannot_be_told_is_none(self):
        self.assertIsNone(self.lines(self.base))                                # no change of its own
        self.write({"notes.md": "n\n"})
        head = self.commit("document only")
        self.assertEqual(self.lines(head), 0)                                   # known: no product line
        self.assertIsNone(self.lines("0" * 40))
        self.assertIsNone(self.lines("work"))                                   # only a commit id is asked about
        self.assertIsNone(self.lines(head, seconds=0))
        self.assertIsNone(d.product_lines(self.repo / "absent", head))
        with mock.patch.object(d.subprocess, "run", side_effect=subprocess.TimeoutExpired("git", 1)):
            self.assertIsNone(self.lines(head))
        self.git("switch", "-q", "--detach")
        self.git("branch", "-D", "main", "-q")
        self.git("branch", "-D", "work", "-q")
        self.assertIsNone(self.lines(head))                                     # no default branch to compare with

    def test_two_git_calls_are_enough(self):
        self.write({"src/app.py": "b\n"})
        head = self.commit("change")
        with mock.patch.object(d.subprocess, "run", wraps=subprocess.run) as run:
            self.lines(head)
        self.assertEqual(run.call_count, 2)


class ProjectionTest(unittest.TestCase):
    def setUp(self):
        temporary = self.enterContext(tempfile.TemporaryDirectory(prefix="deliverables-projection-"))
        self.project = Path(temporary)
        self.root = self.project / ".agent_reports"
        self.base = self.root / d.LIST_DIR
        self.root_id = "root_" + "a" * 32
        identity = d.artifact_identity.RootIdentity(1, self.root_id, "repo_" + "b" * 32,
                                                   "2026-12-14T00:00:00Z", "1")
        d._write_projection(self.root / d.artifact_identity.ADMISSION_REL / "root-identity.json",
                            identity.to_payload())

    def result(self, index, *, path=None, role="candidate"):
        return {"path": str(path or self.project / f"result-{index}.md"), "role": role, "kind": "document",
                "artifact_id": f"art_{index:032x}", "unit": "file", "observed": "finish",
                "version": {"kind": "sha256", "sha256": hashlib.sha256(str(index).encode()).hexdigest()}}

    def journal(self, rows, *, proven=True, date="2026-12-14"):
        campaign = self.root / "campaigns/fixture"
        camp_id = "camp_" + "b" * 32
        d._write_projection(campaign / "campaign.json", {"campaign_id": camp_id})
        route = {"capability": "autopilot-draft", "cwd": str(self.project), "slug": "fixture-" + date}
        route["route_hash"] = route_identity.route_hash(route)
        rid = route_identity.route_id_from_hash(route["route_hash"])
        route["route_id"] = rid
        route_path = self.root / ".runtime/routes" / (rid + ".json")
        d._write_projection(route_path, route)
        binding = {"path": f"campaigns/fixture/journals/{date}.md", "campaign_id": camp_id,
                   "route_id": rid, "route_hash": route["route_hash"], "at": date + "T00:00:00Z"}
        d._write_projection(artifact_journal._target_path(self.root, rid),
                            {**binding, "schema": "journal-target/v1"})
        first = artifact_journal.append(self.root, binding, origin={"route": rid}, body="first", summary="First",
                                        results=rows)
        intent = {"route_hash": route["route_hash"], "entries": [{"path": first["reference"], "digest": first["digest"]}]}
        finish_id = hashlib.sha256(artifact_journal.canonical(intent)).hexdigest()
        finish = self.root / ".runtime/inline-finish/v1" / rid / "finish.json"
        d._write_projection(finish, {"intent": intent, "inline_finish_id": finish_id})
        outcome = route_path.with_suffix(".outcome.json")
        d._write_projection(outcome, {"route_id": rid, "route_hash": route["route_hash"],
                                     "inline_finish_id": finish_id, "terminal_gate_proven": proven})
        return self.root / binding["path"], finish, outcome

    def due_for_absence(self):
        state = d._read_projection(self.base / "state.json")
        state["checked_absence_at"] = 0
        d._write_projection(self.base / "state.json", state)

    def test_partial_completion_preserves_independent_result_and_recovers(self):
        target = self.project / "design.html"; target.write_text("finished")
        result = self.result(1, path=target, role="deliverable")
        result.update(source_key="cycle:fixture:design", finished_at="2026-12-14")
        source_path = self.root / "cycle-record.json"; source_path.write_text("record")
        info = source_path.stat()
        source = {"key": "cycle:fixture", "path": str(source_path), "mtime_ns": info.st_mtime_ns, "size": info.st_size}
        sentinel = {"source_key": "cycle:fixture:incomplete-targets", "coverage": {"failed": True},
                    "completion_targets_incomplete": True}
        with (mock.patch.object(d, "_discover_sources", return_value={source["key"]: source}),
              mock.patch.object(d, "_source_facts", side_effect=[([result, sentinel], []), ([result], [])])):
            first = d.update(self.root, git=False)
            self.assertEqual(first["coverage"], "partial")
            group = d.lookup(self.root, result["artifact_id"])
            self.assertIsNotNone(group)
            self.assertEqual(d._evidence_state(self.root, group["items"][0])["version"], result["version"])
            self.assertEqual(d.entrance_snapshot(self.root)["coverage"], "partial")
            self.assertEqual(d.update(self.root, git=False)["coverage"], "complete")
            self.assertIsNotNone(d.lookup(self.root, result["artifact_id"]))

    def test_worker_exception_is_visible_until_successful_rebuild(self):
        import artifact_entrance as entrance
        import campaign_document
        row = self.result(1)
        self.journal([row])
        self.assertEqual(d.update(self.root, mode="worker", git=False)["coverage"], "complete")
        with (mock.patch.object(campaign_document, "_list_routes", return_value={}),
              mock.patch.object(campaign_document, "catch_up"),
              mock.patch.object(d, "update", side_effect=RuntimeError("failure"))):
            entrance._worker_pass(self.root, ask_git=False)
        self.assertEqual(d.entrance_snapshot(self.root)["coverage"], "partial")
        self.assertEqual(d.foreground(self.root)["coverage"], "partial")
        self.assertIsNotNone(d.lookup(self.root, row["artifact_id"]))
        self.assertEqual(d.update(self.root, mode="worker", git=False)["coverage"], "complete")
        self.assertEqual(d.entrance_snapshot(self.root)["coverage"], "complete")

    def test_worker_exception_before_first_build_is_partial_until_retry(self):
        import artifact_entrance as entrance
        import campaign_document
        with (mock.patch.object(campaign_document, "_list_routes", return_value={}),
              mock.patch.object(campaign_document, "catch_up"),
              mock.patch.object(d, "update", side_effect=RuntimeError("failure"))):
            entrance._worker_pass(self.root, ask_git=False)
        self.assertEqual(d.entrance_snapshot(self.root)["coverage"], "partial")
        self.assertEqual(d.foreground(self.root)["coverage"], "partial")
        self.assertEqual(d.update(self.root, mode="worker", git=False)["coverage"], "complete")

    def test_outcome_deleted_immediately_after_read_retries_without_stale_fact(self):
        row = self.result(1)
        day, _, outcome = self.journal([row])
        real_read = d._read_regular
        def remove_after_read(path, **kwargs):
            data = real_read(path, **kwargs)
            if Path(path) == outcome:
                outcome.unlink()
            return data
        source = {"key": "day:" + day.relative_to(self.root).as_posix(), "path": str(day)}
        with mock.patch.object(d, "_read_regular", side_effect=remove_after_read):
            with self.assertRaisesRegex(ValueError, "dependency-changed"):
                d._collect_facts(self.root, source, git=False, git_budget=None)
        self.assertEqual(d.update(self.root, mode="worker", git=False)["coverage"], "complete")
        self.assertIsNone(d.lookup(self.root, row["artifact_id"]))

    def test_outcome_finish_and_absence_change_only_the_affected_journal_facts(self):
        row = self.result(1)
        day, finish, outcome = self.journal([row], proven=False)
        with mock.patch.object(d, "_source_listing", wraps=d._source_listing):
            self.assertEqual(d.update(self.root, git=False)["coverage"], "complete")
        self.assertIsNone(d.lookup(self.root, row["artifact_id"]))
        close = d._read_projection(outcome)
        d._write_projection(outcome, {**close, "terminal_gate_proven": True})
        self.assertEqual(d.update(self.root, git=False)["coverage"], "complete")
        self.assertEqual(d.lookup(self.root, row["artifact_id"])["items"][0]["version"], row["version"])
        finish.unlink()
        self.due_for_absence()
        d.update(self.root, git=False)
        self.assertIn("unbound-revision", d.lookup(self.root, row["artifact_id"])["items"][0]["note"])
        real_read = d._read_regular

        def deny_outcome(path, **kwargs):
            if path == outcome:
                raise PermissionError("outcome fixture")
            return real_read(path, **kwargs)

        os.utime(outcome, None)
        self.due_for_absence()
        with mock.patch.object(d, "_read_regular", side_effect=deny_outcome):
            self.assertEqual(d.update(self.root, git=False)["coverage"], "partial")
            self.assertIsNotNone(d.lookup(self.root, row["artifact_id"]))
        self.assertEqual(d.update(self.root, git=False)["coverage"], "complete")
        outcome.unlink()
        self.due_for_absence()
        self.assertEqual(d.update(self.root, git=False)["coverage"], "complete")
        self.assertIsNone(d.lookup(self.root, row["artifact_id"]))
        self.assertEqual(d.entrance_snapshot(self.root)["total"], 0)
        self.assertTrue(day.is_file())

    def test_foreground_decisions_and_cli_history_survive_rebuild_and_ledger_removal(self):
        old = self.project / "draft.md"
        new = self.project / "guide.md"
        old.write_text("1")
        new.write_text("1")
        row = self.result(1, path=old)
        self.journal([row])
        d.update(self.root, git=False)
        identifier = row["artifact_id"]
        # The foreground applies decisions without looking for new source files.
        with mock.patch.object(d, "_source_listing", side_effect=AssertionError("foreground scanned sources")):
            with contextlib.redirect_stdout(io.StringIO()) as output:
                self.assertEqual(d.main(["confirm", str(old), "--artifact-root", str(self.root)]), 0)
                self.assertEqual(d.main(["move", identifier, str(new), "--artifact-root", str(self.root)]), 0)
                self.assertIn(identifier, output.getvalue())
            with contextlib.redirect_stdout(io.StringIO()) as output:
                self.assertEqual(d.main(["show", identifier, "--json", "--artifact-root", str(self.root)]), 0)
                item = json.loads(output.getvalue())
                self.assertEqual((item["id"], item["path"], item["role"], item["continuity"]),
                                 (identifier, str(new), "deliverable", "same-bytes"))
                self.assertEqual([work["path"] for work in item["works"]], [str(old), str(new)])
            with contextlib.redirect_stdout(io.StringIO()) as output:
                self.assertEqual(d.main(["retire", identifier, "--reason", "superseded", "--artifact-root", str(self.root)]), 0)
        self.assertEqual(old.read_text(), new.read_text())
        self.assertEqual(d.entrance_snapshot(self.root)["retired"][0]["id"], identifier)
        shutil.rmtree(self.base)
        self.assertEqual(d.update(self.root, git=False)["coverage"], "complete")
        self.assertEqual(d.entrance_snapshot(self.root)["retired"][0]["id"], identifier)
        for piece in d._decision_pieces(self.root):
            piece.unlink()
        self.assertEqual(d.update(self.root, git=False)["coverage"], "complete")
        rebuilt = d.entrance_snapshot(self.root)
        self.assertEqual([(item["id"], item["target"]) for item in rebuilt["candidates"]], [(identifier, str(old))])

    def test_state_write_interruption_replays_facts_and_repairs_missing_alias_key(self):
        import artifact_entrance
        first = self.result(1)
        second = self.result(2, path=first["path"])
        self.journal([first, second])
        real_write = d._write_projection

        def fail_state(path, value):
            if path.name == "state.json":
                raise OSError("state fixture")
            real_write(path, value)

        with mock.patch.object(d, "_write_projection", side_effect=fail_state):
            self.assertEqual(d.update(self.root, git=False)["coverage"], "partial")
        self.assertEqual(d.entrance_snapshot(self.root)["coverage"], "partial")
        with ThreadPoolExecutor(2) as pool:
            results = list(pool.map(lambda _: d.update(self.root, git=False), range(2)))
        self.assertEqual([result["coverage"] for result in results], ["complete", "complete"])
        self.assertEqual(d.entrance_snapshot(self.root)["total"], 1)
        key = d._key_path(self.base, "id:" + second["artifact_id"])
        key.unlink()
        with mock.patch.object(artifact_entrance, "request_refresh") as wake:
            self.assertIsNotNone(d.lookup(self.root, second["artifact_id"]))
        wake.assert_called_once_with(self.root)
        self.assertFalse(key.exists())
        self.assertTrue(list((self.base / "repair").glob("*.json")))
        d.update(self.root, git=False)
        self.assertTrue(key.exists())
        self.assertFalse(list((self.base / "repair").glob("*.json")))

    def test_many_results_use_bounded_recent_and_history_pieces(self):
        rows = [self.result(index) for index in range(1, 507)]
        common = str(self.project / ".git")
        for index in range(507, 527):
            rows.append({**self.result(index, path=self.project, role="deliverable"), "unit": "repository",
                         "repository": common, "kind": "code", "version": {"kind": "commit", "value": f"{index:040x}"}})
        self.journal(rows)
        with mock.patch.object(d, "FACT_PIECE_BYTES", 4200):
            updated = d.update(self.root, git=False, budget={"seconds": 20})
            self.assertEqual(updated["coverage"], "complete", updated)
            recent = d.entrance_snapshot(self.root)
            self.assertEqual((recent["total"], len(recent["deliverables"]) + len(recent["candidates"])), (507, 500))
            group = d.lookup(self.root, rows[-1]["artifact_id"])
            self.assertEqual(group["items"][0]["history_total"], 20)
            self.assertGreater(len(group["pieces"]), 1)
            with contextlib.redirect_stdout(io.StringIO()) as output:
                self.assertEqual(d.main(["show", rows[-1]["artifact_id"], "--json", "--artifact-root", str(self.root)]), 0)
                self.assertEqual(len(json.loads(output.getvalue())["works"]), 20)
            with contextlib.redirect_stdout(io.StringIO()) as output:
                self.assertEqual(d.main(["list", "--all", "--json", "--artifact-root", str(self.root)]), 0)
                self.assertEqual(len(json.loads(output.getvalue())["candidates"]), 506)

    def test_same_mtime_sources_resume_and_future_mtime_does_not_skip_late_source(self):
        routes = self.root / ".runtime/routes"
        routes.mkdir()
        mtime = time.time_ns() + 180 * 1_000_000_000
        for index in range(2003):
            path = routes / f"rt-{index:016x}.json"
            path.write_text("{}")
            os.utime(path, ns=(mtime, mtime))
        extracted = []

        def read(root, source, *, git):
            extracted.append(source["key"])
            return [], []

        with mock.patch.object(d, "_source_facts", side_effect=read):
            first = d.update(self.root, git=False)
            self.assertEqual(first["remaining"], 3, first)
            self.assertEqual(first["processed"], 2000)
            cursor = d._read_projection(self.base / "state.json")["cursor_ns"]
            self.assertLessEqual(cursor, (self.root / d.CLOCK_REL).stat().st_mtime_ns - d.RESCAN_WINDOW_NS)
            (routes / "rt-feed.json").write_text("{}")
            self.assertEqual(d.update(self.root, git=False)["coverage"], "complete")
        self.assertEqual(len(extracted), 2004)
        self.assertEqual(len(set(extracted)), 2004)

    def test_repository_summary_appends_new_work_without_rereading_older_facts(self):
        common = str(self.project / ".git")
        first = {**self.result(1, path=self.project, role="deliverable"), "unit": "repository",
                 "kind": "code", "repository": common, "finished_at": "2026-12-14T00:00:01Z",
                 "version": {"kind": "commit", "value": "a" * 40}}
        self.journal([first])
        self.assertEqual(d.update(self.root, git=False)["coverage"], "complete")
        old = d.lookup(self.root, first["artifact_id"])
        second = {**first, "artifact_id": self.result(2)["artifact_id"], "finished_at": "2026-12-15T00:00:01Z",
                  "version": {"kind": "commit", "value": "b" * 40}}
        self.journal([second], date="2026-12-15")
        with mock.patch.object(d, "_read_pieces", side_effect=AssertionError("history was reread")):
            self.assertEqual(d.update(self.root, git=False)["coverage"], "complete")
        current = d.lookup(self.root, second["artifact_id"])
        item = current["items"][0]
        self.assertEqual(current["pieces"][:-1], old["pieces"])
        self.assertEqual((item["id"], item["version"], item["history_total"]),
                         (first["artifact_id"], second["version"], 2))

    def test_inside_links_are_relative_and_reserved_path_characters_are_encoded(self):
        import artifact_entrance
        path = self.root / "A#B (결과).md"
        path.write_text("result")
        self.journal([self.result(1, path=path, role="deliverable")])
        self.assertEqual(d.update(self.root, git=False)["coverage"], "complete")
        artifact_entrance.refresh(self.root)
        markdown = (self.root / "all-deliverables.md").read_text()
        html = (self.root / "all-deliverables.html").read_text()
        self.assertIn("A%23B%20%28결과%29.md", markdown)
        self.assertIn("A%23B%20%28%EA%B2%B0%EA%B3%BC%29.md", html)
        self.assertRegex(markdown, r"\.md#art_[0-9a-f]{32}-arev_[0-9a-f]{32}")
        self.assertRegex(html, r"\.md#art_[0-9a-f]{32}-arev_[0-9a-f]{32}")
        self.assertNotIn(str(self.root), markdown + html)

    def test_person_can_add_an_old_result_without_changing_or_duplicating_it(self):
        path = self.project / "existing.md"
        path.write_bytes(b"existing local document")
        d.update(self.root, git=False)
        command = ["add", str(path), "--title", "Existing result", "--kind", "document",
                   "--reason", "older work", "--artifact-root", str(self.root)]
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(d.main(command), 0)
            self.assertEqual(d.main(command), 0)
        ledger = d.read_decisions(self.root)
        self.assertEqual(len(ledger["events"]), 1)
        event = ledger["events"][0]
        item = d.lookup(self.root, event["deliverable_id"])["items"][0]
        self.assertEqual((event["reason"], item["role"], item["title"]), ("older work", "deliverable", "Existing result"))
        self.assertEqual(item["version"]["sha256"], hashlib.sha256(path.read_bytes()).hexdigest())

    def test_ledger_rollover_preserves_an_incomplete_line_and_applies_later_events(self):
        d.update(self.root, git=False)
        path = self.root / d.DECISIONS_REL
        previous = path.read_bytes()
        event = {"schema": "deliverable-decision/v1", "at": "2026-12-14T00:00:00Z",
                 "actor": {"kind": "cli"}, "action": "add", "deliverable_id": "art_" + "c" * 32,
                 "result": self.result(6, role="deliverable"), "path": self.result(6)["path"]}
        lines = []
        size = len(previous)
        for index in range(67):
            record = {**event, "event_id": f"evt_{index:032x}", "reason": "x" * 63_400}
            line = artifact_journal.canonical(record) + b"\n"
            if size + len(line) + 2 >= d.DECISIONS_PIECE_BYTES:
                break
            lines.append(line)
            size += len(line)
        torn = b"{" + b"x" * (d.DECISIONS_PIECE_BYTES - size - 20)
        before = previous + b"".join(lines) + torn
        path.write_bytes(before)
        # The broken suffix is left as read evidence. The next event starts
        # a new piece and the previous complete decisions still apply.
        result = d.append_decision(self.root, {"action": "retire", "deliverable_id": event["deliverable_id"],
                                              "actor": {"kind": "cli"}, "reason": "ended"})
        self.assertEqual(result["status"], "recorded")
        self.assertEqual(path.read_bytes(), before)
        self.assertEqual(len(d._decision_pieces(self.root)), 2)
        ledger = d.read_decisions(self.root)
        self.assertEqual((ledger["errors"], len(ledger["events"])), (1, len(lines) + 1))
        self.assertEqual(d.update(self.root, git=False)["coverage"], "partial")
        self.assertEqual(d.lookup(self.root, event["deliverable_id"])["items"][0]["state"], "retired")

    def test_a_document_keeps_all_bound_work_when_later_versions_need_confirmation(self):
        path = self.project / "guide.md"
        ids = []
        for day, number, prior in (("10", 1, None), ("11", 2, 1), ("12", 3, None), ("13", 4, 1)):
            date = "2026-12-" + day
            fact = {**self.result(number, path=path, role="deliverable"), "finished_at": date + "T10:00:00Z"}
            if prior is not None:
                fact["prior"] = {"sha256": hashlib.sha256(str(prior).encode()).hexdigest()}
            self.journal([fact], date=date)
            ids.append(fact["artifact_id"])
            self.assertEqual(d.update(self.root, git=False)["coverage"], "complete")
        item = d.lookup(self.root, ids[-1])["items"][0]
        self.assertEqual((item["id"], item["state"], item["continuity"]), (ids[0], "undetermined", "conflict"))
        self.assertEqual(item["aliases"], ids[1:])
        self.assertEqual([row["continuity"] for row in item["works"]], ["initial", "verified", "unverified", "conflict"])
        self.assertEqual(len({row["record_link"] for row in item["works"]}), 4)
        d.append_decision(self.root, {"action": "confirm", "deliverable_id": ids[-1], "actor": {"kind": "cli"}})
        self.assertEqual(d.update(self.root, mode="foreground")["coverage"], "complete")
        item = d.lookup(self.root, ids[0])["items"][0]
        self.assertEqual((item["continuity"], item["pending_total"], item["history_total"]), ("confirmed", 0, 4))
        self.assertEqual(item["version"]["sha256"], hashlib.sha256(b"4").hexdigest())

    def test_only_one_concurrent_move_claims_an_empty_location(self):
        originals = [self.result(index, role="deliverable") for index in (1, 2)]
        self.journal(originals)
        self.assertEqual(d.update(self.root, git=False)["coverage"], "complete")
        destination = self.project / "moved.md"
        destination.write_text("new location")

        def move(item):
            try:
                result = d.append_decision(self.root, {"action": "move", "actor": {"kind": "cli"},
                    "path": str(destination), "from": item["path"], "deliverable_id": item["artifact_id"],
                    "result": d._checked_result(str(destination))})
                return result["status"]
            except ValueError as exc:
                return str(exc)

        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertEqual(sorted(pool.map(move, originals)), ["location-occupied", "recorded"])
        self.assertEqual(d.update(self.root, mode="foreground")["coverage"], "complete")
        self.assertEqual(len(d.read_decisions(self.root)["events"]), 1)
        self.assertEqual(d.lookup(self.root, str(destination))["items"][0]["path"], str(destination))


class ReviewRegressionTest(unittest.TestCase):
    def test_partial_declaration_preserves_seal_verified_independent_result(self):
        with tempfile.TemporaryDirectory() as tmp:
            root, project = Path(tmp) / "root", Path(tmp) / "project"
            root.mkdir(); project.mkdir()
            cycle = root / "cycle"
            routes = []
            for node in ("handoff", "render"):
                route = {"cwd": str(project), "capability": "autopilot-design", "nodes": [{"id": node}]}
                route["route_hash"] = route_identity.route_hash(route)
                route["route_id"] = route_identity.route_id_from_hash(route["route_hash"])
                routes.append((route, {}))
            route_file = root / "route.json"; route_file.write_text(json.dumps(routes[0][0]))
            good_rel = "artifacts/designs/05_handoff/target.json"
            bad_rel = "artifacts/designs/03_components/render/target.json"
            copy_rel = "artifacts/designs/05_handoff/exports/logo.svg"
            good = json.dumps({"path": "logo.svg", "from": "designs/05_handoff/exports/logo.svg",
                               "applied": True}).encode()
            bad = json.dumps({"path": "other.svg"}).encode()
            rows = []
            for index, (rel, data, producer) in enumerate(((good_rel, good, routes[0][0]),
                                                           (bad_rel, bad, routes[1][0]),
                                                           (copy_rel, b"logo", routes[0][0])), 1):
                path = cycle / rel; path.parent.mkdir(parents=True, exist_ok=True); path.write_bytes(data)
                rows.append({"locator": {"path": rel}, "byte_size": len(data),
                             "content_digest": "sha256:" + hashlib.sha256(data).hexdigest(),
                             "artifact_id": "art_" + str(index) * 32,
                             "provenance": {"producer_route_id": producer["route_id"]}})
            (project / "logo.svg").write_bytes(b"logo")
            (cycle / bad_rel).write_bytes(b"damaged")
            document = {"artifact_revisions": rows}
            record = {"route_file": str(route_file), "route_id": routes[0][0]["route_id"],
                      "campaign_id": "camp", "cycle_id": "cyc", "state": "sealed", "cycle_state": "completed"}
            with (mock.patch.object(d.artifact_producer_store, "cycle_dir", return_value=cycle),
                  mock.patch.object(d, "_cycle_routes", return_value=routes),
                  mock.patch.object(d, "completion_snapshot", return_value=(document, None))):
                record["completion"] = d.target_membership(root, record, document)
                self.assertFalse(record["completion"]["targets_complete"])
                facts = d.cycle_results(root, json.loads(json.dumps(record)))
                logo = next(row for row in facts if row.get("path") == str(project / "logo.svg"))
                self.assertEqual(logo["version"]["sha256"], hashlib.sha256(b"logo").hexdigest())
                self.assertEqual(logo["role"], "deliverable")
                # A later unknown write to the same location invalidates the old copy.
                (project / "logo.svg").write_bytes(b"overwritten")
                record["completion"] = d.target_membership(root, record, document)
                facts = d.cycle_results(root, record)
                self.assertFalse(any(row.get("path") == str(project / "logo.svg") for row in facts))
                # Restoring B allows the normal complete reconstruction.
                (cycle / bad_rel).write_bytes(bad)
                (project / "logo.svg").write_bytes(b"logo")
                record["completion"] = d.target_membership(root, record, document)
                self.assertTrue(record["completion"]["targets_complete"])
                self.assertTrue(any(row.get("path") == str(project / "logo.svg")
                                    for row in d.cycle_results(root, record)))
                with mock.patch.object(d, "_cycle_routes", return_value=routes[:1]):
                    unowned = d.target_membership(root, record, document)
                self.assertFalse(unowned["targets_complete"])

    def test_partial_render_and_document_inference_use_only_bound_evidence(self):
        with tempfile.TemporaryDirectory() as tmp:
            root, cycle = Path(tmp), Path(tmp) / "cycle"
            render = {"route_id": "rt-render", "cwd": tmp, "capability": "autopilot-design",
                      "nodes": [{"id": "render"}]}
            document_route = {"route_id": "rt-doc", "cwd": tmp, "capability": "autopilot-draft",
                              "source_repository": {"git_common_dir": {"path": "/fake/git"}},
                              "nodes": [{"write_scope": ["target-artifact"]}]}
            rel = "artifacts/designs/03_components/render/image.png"
            digest = hashlib.sha256(b"image").hexdigest()
            document = {"artifact_revisions": [{"locator": {"path": rel}, "content_digest": digest,
                                                "artifact_id": "art_" + "1" * 32}]}
            target = {"rel": "artifacts/designs/03_components/render/target.json", "route_id": "rt-render",
                      "path": str(root / "image.png"), "from": rel, "completed_sha256": digest, "applied": True}
            record = {"state": "sealed", "cycle_state": "completed", "campaign_id": "camp", "cycle_id": "cyc",
                      "completion": {"targets": [target], "targets_complete": False, "truncated": True}}
            with (mock.patch.object(d.artifact_producer_store, "cycle_dir", return_value=cycle),
                  mock.patch.object(d, "_cycle_routes", return_value=[(render, {}), (document_route, {})]),
                  mock.patch.object(d, "completion_snapshot", return_value=(document, None)),
                  mock.patch.object(d, "_stage_undeclared_candidates") as infer):
                facts = d.cycle_results(root, record, git=True)
                infer.assert_not_called()
                self.assertEqual([row["path"] for row in facts], [str(root / "image.png")])
                self.assertEqual(facts[0]["role"], "deliverable")
                target["completed_sha256"] = hashlib.sha256(b"changed").hexdigest()
                facts = d.cycle_results(root, record, git=True)
                self.assertFalse(any(row["path"] == str(root / "image.png") for row in facts))
                self.assertEqual(next(row for row in facts if row.get("kind") == "design")["role"], "candidate")

    def test_overlapping_result_routes_use_manifest_producer(self):
        with tempfile.TemporaryDirectory() as tmp:
            root, cycle = Path(tmp) / "root", Path(tmp) / "root/cycle"
            root.mkdir()
            routes = []
            for name in ("old", "new"):
                project = Path(tmp) / name
                project.mkdir()
                (project / "logo.svg").write_bytes(name.encode())
                route = {"cwd": str(project), "capability": "autopilot-design", "nodes": [{"id": "handoff"}]}
                route["route_hash"] = route_identity.route_hash(route)
                route["route_id"] = route_identity.route_id_from_hash(route["route_hash"])
                routes.append(route)
                folder = root / ".runtime/routes"
                folder.mkdir(parents=True, exist_ok=True)
                (folder / (route["route_id"] + ".json")).write_text(json.dumps(route))
                (folder / (route["route_id"] + ".outcome.json")).write_text(json.dumps(
                    {"route_hash": route["route_hash"], "terminal_gate_proven": True}))
            rel = "artifacts/designs/05_handoff/target.json"
            payload = json.dumps({"path": "logo.svg", "from": "designs/05_handoff/logo.svg", "applied": False}).encode()
            file = cycle / rel
            file.parent.mkdir(parents=True)
            file.write_bytes(payload)
            copy = "artifacts/designs/05_handoff/logo.svg"
            (cycle / copy).write_bytes(b"new")
            declaration = {"locator": {"path": rel}, "byte_size": len(payload),
                           "content_digest": "sha256:" + hashlib.sha256(payload).hexdigest(),
                           "artifact_id": "art_" + "1" * 32,
                           "provenance": {"producer_route_id": routes[1]["route_id"]}}
            document = {"routes": [{"route_id": r["route_id"], "route_hash": r["route_hash"]} for r in routes],
                        "artifact_revisions": [declaration, {"locator": {"path": copy},
                        "content_digest": hashlib.sha256(b"new").hexdigest(), "artifact_id": "art_" + "2" * 32}]}
            ref = "artifacts/designs/01_refs/target.json"
            ref_path = cycle / ref
            ref_path.parent.mkdir(parents=True)
            ref_bytes = b'{"palette":"blue"}'
            ref_path.write_bytes(ref_bytes)
            document["artifact_revisions"].append({"locator": {"path": ref}, "byte_size": len(ref_bytes),
                "content_digest": "sha256:" + hashlib.sha256(ref_bytes).hexdigest(),
                "artifact_id": "art_" + "3" * 32})
            record = {"route_file": str(root / ".runtime/routes" / (routes[0]["route_id"] + ".json")),
                      "route_id": routes[0]["route_id"], "campaign_id": "camp", "cycle_id": "cyc"}
            with mock.patch.object(d.artifact_producer_store, "cycle_dir", return_value=cycle):
                completion = d.target_membership(root, record, document)
                self.assertFalse(completion["truncated"])
                self.assertEqual([(row["route_id"], row["path"]) for row in completion["targets"]],
                                 [(routes[1]["route_id"], str(Path(routes[1]["cwd"]) / "logo.svg"))])
                record.update(state="sealed", cycle_state="completed", completion=completion)
                with (mock.patch.object(d, "completion_snapshot", return_value=(document, None)),
                      mock.patch.object(d.artifact_producer_store, "read_cycle_record", return_value=record)):
                    copies, missing = d.resolve_applies(root, "cyc", ["logo.svg"], cwd=routes[1]["cwd"])
                    self.assertFalse(missing)
                    self.assertEqual(copies[0]["sha256"], hashlib.sha256(b"new").hexdigest())
                declaration.pop("provenance")
                ambiguous = d.target_membership(root, record, document)
                self.assertTrue(ambiguous["truncated"])
                self.assertFalse(ambiguous["targets"])

    def test_missing_first_receipt_preimage_does_not_hide_second(self):
        with tempfile.TemporaryDirectory() as tmp:
            root, project = Path(tmp) / "root", Path(tmp) / "project"
            root.mkdir(); project.mkdir()
            for name in ("missing.md", "good.md"):
                (project / name).write_bytes(b"after")
            route = {"cwd": str(project), "capability": "autopilot-refine"}
            route["route_hash"] = route_identity.route_hash(route)
            route["route_id"] = route_identity.route_id_from_hash(route["route_hash"])
            route_file = root / "route.json"
            route_file.write_text(json.dumps(route))
            cycle = root / "cycle"
            version = cycle / "artifacts/_internal/versions/v1"
            version.mkdir(parents=True)
            (version / "good.md").write_bytes(b"before")
            receipt = {"route_id": route["route_id"], "route_hash": route["route_hash"],
                       "targets": {name: {"path": str(project / name), "preimage_sha256": hashlib.sha256(b"before").hexdigest()}
                                   for name in ("missing.md", "good.md")}}
            (version / ".snapshot-receipt.json").write_text(json.dumps(receipt))
            record = {"route_file": str(route_file), "route_id": route["route_id"], "campaign_id": "camp", "cycle_id": "cyc"}
            document = {"artifact_revisions": [{"locator": {"path": "artifacts/final/" + name},
                        "content_digest": hashlib.sha256(b"after").hexdigest(), "artifact_id": "art_" + str(index) * 32}
                        for index, name in enumerate(("missing.md", "good.md"), 1)]}
            with mock.patch.object(d.artifact_producer_store, "cycle_dir", return_value=cycle):
                result = d.target_membership(root, record, document)
                record.update(state="sealed", cycle_state="completed", completion=result)
                with (mock.patch.object(d, "completion_snapshot", return_value=(document, None)),
                      mock.patch.object(d, "_cycle_routes", return_value=[(route, {})])):
                    facts = d.cycle_results(root, record)
                    partial = json.loads(json.dumps(record))
                    partial["completion"]["targets_complete"] = False
                    partial_facts = d.cycle_results(root, partial)
            self.assertTrue(result["truncated"])
            self.assertEqual(len(result["targets"]), 2)
            self.assertEqual(result["targets"][0]["membership"], "error")
            self.assertEqual(result["targets"][1]["preimage_sha256"], hashlib.sha256(b"before").hexdigest())
            self.assertEqual({Path(row["path"]).name: row["role"] for row in facts},
                             {"missing.md": "candidate", "good.md": "deliverable"})
            self.assertEqual({Path(row["path"]).name: row["role"] for row in partial_facts},
                             {"missing.md": "candidate", "good.md": "deliverable"})
            read_regular = d._read_regular
            def vanished(path, **kwargs):
                if Path(path).name == ".snapshot-receipt.json":
                    raise FileNotFoundError(path)
                return read_regular(path, **kwargs)
            with (mock.patch.object(d.artifact_producer_store, "cycle_dir", return_value=cycle),
                  mock.patch.object(d, "_read_regular", side_effect=vanished)):
                missing = d.target_membership(root, record, document)
            self.assertTrue(missing["truncated"])
            self.assertFalse(missing["targets_complete"])

    def test_truncated_declarations_do_not_publish_earlier_external_version(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "root"; root.mkdir()
            project = Path(tmp) / "project"; project.mkdir()
            (project / "logo.svg").write_bytes(b"A")
            cycle = root / "cycle"
            rel = "artifacts/designs/05_handoff/target.json"
            file = cycle / rel; file.parent.mkdir(parents=True)
            data = json.dumps([{"path": "logo.svg", "version": {"sha256": hashlib.sha256(bytes([i])).hexdigest()}}
                               for i in range(d.CANDIDATES_PER_TURN + 1)]).encode()
            file.write_bytes(data)
            component = "artifacts/designs/03_components/index.html"
            route = {"cwd": str(project), "capability": "autopilot-design", "nodes": [{"id": "handoff"}]}
            route["route_hash"] = route_identity.route_hash(route)
            route["route_id"] = route_identity.route_id_from_hash(route["route_hash"])
            route_file = root / "route.json"; route_file.write_text(json.dumps(route))
            document = {"artifact_revisions": [
                {"locator": {"path": rel}, "byte_size": len(data), "content_digest": "sha256:" + hashlib.sha256(data).hexdigest(),
                 "artifact_id": "art_" + "1" * 32},
                {"locator": {"path": component}, "content_digest": hashlib.sha256(b"independent").hexdigest(),
                 "artifact_id": "art_" + "2" * 32}]}
            record = {"route_file": str(route_file), "route_id": route["route_id"], "campaign_id": "camp", "cycle_id": "cyc"}
            with mock.patch.object(d.artifact_producer_store, "cycle_dir", return_value=cycle):
                record["completion"] = d.target_membership(root, record, document)
                self.assertTrue(record["completion"]["truncated"])
                self.assertFalse(record["completion"]["targets_complete"])
                record.update(state="sealed", cycle_state="completed")
                with (mock.patch.object(d, "completion_snapshot", return_value=(document, None)),
                      mock.patch.object(d, "_cycle_routes", return_value=[(route, {})]),
                      mock.patch.object(d.artifact_producer_store, "read_cycle_record", return_value=record)):
                    facts = d.cycle_results(root, record)
                    self.assertEqual(d.resolve_applies(root, "cyc", ["logo.svg"], cwd=project), ([], ["logo.svg"]))
                self.assertNotIn(str(project / "logo.svg"), [row["path"] for row in facts])
                self.assertTrue(any(row["path"] == str(cycle / "artifacts/designs/03_components") for row in facts))

    def test_legacy_repository_summary_recovers_full_history_not_recent_five(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            primary, linked = base / "primary", base / "linked"
            primary.mkdir(); linked.mkdir()
            def fact(index, verified):
                return {"artifact_id": "art_" + f"{index:032x}", "source_key": f"fact:{index}",
                        "path": str(primary if verified else linked), "unit": "repository", "kind": "code",
                        "role": "deliverable", "repository": "/git", "finished_at": f"2026-12-{index:02}",
                        "version": {"kind": "commit", "value": str(index)},
                        **({} if verified else {"note": ["dirty", "location-unverified"]})}
            for first_verified in (True, False):
                with self.subTest(first_verified=first_verified):
                    history = [fact(i, first_verified and i == 1) for i in range(1, 7)]
                    group = next(iter(d._group_facts(history, [])[0].values()))
                    item = group["items"][0]
                    item.pop("location_verified")
                    item["works"] = item["works"][-5:]
                    item["history_total"] = 6
                    group.update(pieces=d._write_pieces(base / "groups/group", "facts", ({"fact": row} for row in history)),
                                 keys=[], artifact_root_id="root")
                    updated = d._append_repository(base, "group", group, [fact(7, False)])
                    self.assertEqual(updated["items"][0]["location_verified"], first_verified)
                    with (mock.patch.object(d, "lookup", return_value=updated),
                          mock.patch.object(d, "_evidence_state", side_effect=lambda root, row: row)):
                        opened = d.open_target(base, updated["items"][0]["id"])
                    self.assertEqual(opened["ok"], first_verified)
                    if first_verified:
                        self.assertEqual(opened["path"], str(primary))

    def test_continued_git_documents_have_distinct_recoverable_ids(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            root, project = base / "root", base / "project"
            root.mkdir(); project.mkdir()
            subprocess.run(["git", "init", "-q", str(project)], check=True)
            env = {**os.environ, "GIT_AUTHOR_NAME": "Fixture", "GIT_AUTHOR_EMAIL": "f@example.test",
                   "GIT_COMMITTER_NAME": "Fixture", "GIT_COMMITTER_EMAIL": "f@example.test"}
            def commit(name, data):
                (project / name).write_bytes(data)
                subprocess.run(["git", "-C", str(project), "add", name], check=True, env=env)
                subprocess.run(["git", "-C", str(project), "commit", "-qm", name], check=True, env=env)
                return subprocess.check_output(["git", "-C", str(project), "rev-parse", "HEAD"], env=env).decode().strip()
            initial = commit("initial.txt", b"initial")
            first = commit("z.md", b"one")
            second = commit("a.md", b"two")
            third = commit("z.md", b"three")
            routes = []
            for index, (source, head) in enumerate(((initial, first), (first, second), (second, third))):
                route = {"cwd": str(project), "capability": "autopilot-draft", "source_commit": source,
                         "source_repository": {"git_common_dir": {"path": str(project / ".git")}},
                         "repository_paths": {"checkout_top": str(project), "primary_top": str(project)},
                         "nodes": [{"write_scope": ["target-artifact"]}], "slug": str(index)}
                route["route_hash"] = route_identity.route_hash(route)
                route["route_id"] = route_identity.route_id_from_hash(route["route_hash"])
                routes.append((route, {"head_commit": head}))
            final_route = {**routes[-1][0], "slug": "no-document-scope", "source_commit": third,
                           "nodes": [{"write_scope": []}]}
            final_route.pop("route_id"); final_route.pop("route_hash")
            final_route["route_hash"] = route_identity.route_hash(final_route)
            final_route["route_id"] = route_identity.route_id_from_hash(final_route["route_hash"])
            routes.append((final_route, {"head_commit": third}))
            route_file = root / "route.json"
            route_file.write_text(json.dumps(routes[0][0]))
            document = {"artifact_revisions": [{"locator": {"path": "artifacts/draft/report.md"},
                        "content_digest": hashlib.sha256(b"report").hexdigest(), "artifact_id": "art_" + "f" * 32}]}
            record = {"route_file": str(route_file), "route_id": routes[0][0]["route_id"],
                      "campaign_id": "camp", "cycle_id": "cyc"}
            with (mock.patch.object(d.artifact_producer_store, "cycle_dir", return_value=root / "cycle"),
                  mock.patch.object(d, "_cycle_routes", return_value=routes),
                  mock.patch.object(d, "completion_snapshot", return_value=(document, None))):
                record["completion"] = d.target_membership(root, record, document)
                self.assertEqual(len(record["completion"]["candidate_ids_by_route"]), 3)
                record.update(state="sealed", cycle_state="completed")
                facts = d.cycle_results(root, record, git=True)
                self.assertEqual(facts, d.cycle_results(root, json.loads(json.dumps(record)), git=True))
                self.assertEqual(len({row["artifact_id"] for row in facts}), 3)
                self.assertEqual(len({row["source_key"] for row in facts}), 3)
                groups, _ = d._group_facts(facts, [])
                items = [item for group in groups.values() for item in group["items"]]
                self.assertEqual(len(items), 2)
                for item in items:
                    with (mock.patch.object(d, "lookup", return_value={"items": [item]}),
                          mock.patch.object(d, "_evidence_state", side_effect=lambda root, row: row)):
                        for identifier in [item["id"], *item["aliases"]]:
                            self.assertEqual(d.open_target(root, identifier)["path"], item["path"])
                z = next(item for item in items if item["path"].endswith("/z.md"))
                self.assertEqual(len(z["works"]), 2)
                self.assertEqual(z["version"]["sha256"], hashlib.sha256(b"three").hexdigest())
                self.assertEqual([work["version"]["sha256"] for work in z["works"]],
                                 [hashlib.sha256(b"one").hexdigest(), hashlib.sha256(b"three").hexdigest()])
                legacy = {**record, "completion": {"candidate_ids": record["completion"]["candidate_ids_by_route"][routes[0][0]["route_id"]]}}
                legacy_facts = d.cycle_results(root, legacy, git=True)
                self.assertTrue(any(row.get("completion_targets_incomplete") for row in legacy_facts))
                self.assertFalse(any(row.get("artifact_id") for row in legacy_facts))
                # A route with a bound declaration never consumes the old pool.
                declared = {"source": "snapshot-receipt", "rel": "artifacts/_internal/versions/v1/receipt",
                            "route_id": routes[0][0]["route_id"], "path": str(project / "z.md"),
                            "repository": str(project / ".git"), "checkout_top": str(project), "repo_path": "z.md"}
                legacy["completion"].update(targets=[declared], targets_complete=True)
                document["artifact_revisions"].append({"locator": {"path": "artifacts/final/z.md"},
                    "content_digest": hashlib.sha256(b"one").hexdigest(), "artifact_id": "art_" + "e" * 32})
                with mock.patch.object(d, "_cycle_routes", return_value=routes[:2]):
                    mixed = d.cycle_results(root, legacy, git=True)
                self.assertEqual({Path(row["path"]).name for row in mixed}, {"z.md", "a.md"})
                self.assertEqual(next(row for row in mixed if row["path"].endswith("a.md"))["artifact_id"],
                                 legacy["completion"]["candidate_ids"][0])
                self.assertFalse(any(row.get("completion_targets_incomplete") for row in mixed))
    def test_continued_design_binds_each_proved_route_and_its_cwd(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "root"; root.mkdir()
            cycle = root / "cycle"
            projects = [Path(tmp) / "render-project", Path(tmp) / "handoff-project"]
            for project in projects:
                project.mkdir()
            (projects[0] / "deliver.png").write_bytes(b"render")
            (projects[1] / "logo.svg").write_bytes(b"logo")
            routes = []
            for index, node in enumerate(("render", "handoff")):
                route = {"cwd": str(projects[index]), "capability": "autopilot-design", "nodes": [{"id": node}]}
                route["route_hash"] = route_identity.route_hash(route)
                route["route_id"] = route_identity.route_id_from_hash(route["route_hash"])
                folder = root / ".runtime/routes"; folder.mkdir(parents=True, exist_ok=True)
                (folder / (route["route_id"] + ".json")).write_text(json.dumps(route))
                (folder / (route["route_id"] + ".outcome.json")).write_text(json.dumps(
                    {"route_hash": route["route_hash"], "terminal_gate_proven": True}))
                routes.append(route)
            paths = ["artifacts/designs/03_components/render/target.json", "artifacts/designs/05_handoff/target.json"]
            payloads = [{"path": "deliver.png", "from": "designs/03_components/render/still.png", "applied": True},
                        {"path": "logo.svg", "applied": True}]
            manifest = []
            for index, (path, payload) in enumerate(zip(paths, payloads), 1):
                file = cycle / path; file.parent.mkdir(parents=True, exist_ok=True)
                data = json.dumps(payload).encode(); file.write_bytes(data)
                manifest.append({"locator": {"path": path}, "byte_size": len(data),
                                 "content_digest": "sha256:" + hashlib.sha256(data).hexdigest(),
                                 "artifact_id": "art_" + str(index) * 32})
            still = "artifacts/designs/03_components/render/still.png"
            manifest.append({"locator": {"path": still}, "content_digest": hashlib.sha256(b"render").hexdigest(),
                             "artifact_id": "art_" + "3" * 32})
            document = {"routes": [{"route_id": r["route_id"], "route_hash": r["route_hash"]} for r in routes],
                        "artifact_revisions": manifest}
            record = {"route_file": str(root / ".runtime/routes" / (routes[0]["route_id"] + ".json")),
                      "route_id": routes[0]["route_id"], "campaign_id": "camp", "cycle_id": "cyc"}
            with mock.patch.object(d.artifact_producer_store, "cycle_dir", return_value=cycle):
                completion = d.target_membership(root, record, document)
                self.assertFalse(completion["truncated"])
                self.assertEqual({(r["route_id"], r["path"]) for r in completion["targets"]},
                                 {(routes[0]["route_id"], str(projects[0] / "deliver.png")),
                                  (routes[1]["route_id"], str(projects[1] / "logo.svg"))})
                record.update(state="sealed", cycle_state="completed", completion=completion)
                with mock.patch.object(d, "completion_snapshot", return_value=(document, None)):
                    facts = d.cycle_results(root, record)
                self.assertEqual({r["path"] for r in facts}, {str(projects[0] / "deliver.png"), str(projects[1] / "logo.svg")})
                next(row for row in completion["targets"] if row["route_id"] == routes[0]["route_id"])["applied"] = False
                with (mock.patch.object(d, "completion_snapshot", return_value=(document, None)),
                      mock.patch.object(d.artifact_producer_store, "read_cycle_record", return_value=record)):
                    copies, missing = d.resolve_applies(root, "cyc", ["deliver.png"], cwd=projects[0])
                    self.assertEqual(missing, [])
                    self.assertEqual(copies[0]["sha256"], hashlib.sha256(b"render").hexdigest())
                    applied_route = {"route_id": "rt-apply", "cwd": str(projects[0]), "source_commit": "before",
                                     "source_repository": {"git_common_dir": {"path": "/fake/git"}},
                                     "repository_paths": {"primary_top": str(projects[0])},
                                     "applies": [{"cycle_id": "cyc", "path": "deliver.png", "repo_path": "deliver.png",
                                                  "sha256": hashlib.sha256(b"render").hexdigest()}]}
                    with (mock.patch.object(d, "name_status", return_value={"deliver.png": "M"}),
                          mock.patch.object(d, "_blob_at", return_value={"oid": "object", "sha256": copies[0]["sha256"]})):
                        applied = d.applied_results(root, applied_route,
                                                    {"head_commit": "after", "terminal_gate_proven": True}, git=True)
                    self.assertEqual(applied[0]["continuity"], "applied")
                    self.assertIn(paths[0], applied[0]["target_source"])
                (root / ".runtime/routes" / (routes[0]["route_id"] + ".outcome.json")).unlink()
                incomplete = d.target_membership(root, record, document)
                self.assertTrue(incomplete["truncated"])
                self.assertEqual([r["path"] for r in incomplete["targets"]], [str(projects[1] / "logo.svg")])

    def test_folder_record_named_directory_has_same_manifest_and_live_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            (folder / "index.html").write_bytes(b"main")
            (folder / "summary.md").mkdir()
            (folder / "summary.md/figure.svg").write_bytes(b"figure")
            (folder / "render").mkdir()
            (folder / "render/ignored.png").write_bytes(b"internal")
            rows = [("index.html", hashlib.sha256(b"main").hexdigest()),
                    ("summary.md/figure.svg", hashlib.sha256(b"figure").hexdigest())]
            fact = {"path": str(folder), "unit": "folder", "version": {"kind": "sha256",
                    "sha256": d.folder_digest(rows), "folder_filter": "design-components"}}
            self.assertEqual(d.observe(fact), "current")
            (folder / "summary.md/figure.svg").write_bytes(b"changed")
            self.assertEqual(d.observe(fact), "changed-after-record")

    def test_partial_targets_keep_manifest_result_and_report_incomplete(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            record = {"state": "sealed", "cycle_state": "completed", "cycle_id": "cyc_" + "a" * 32,
                      "campaign_id": "camp", "completion": {"truncated": True}}
            route = {"route_id": "rt-example", "cwd": tmp, "capability": "autopilot-design", "nodes": [{"id": "handoff"}]}
            path = "artifacts/designs/03_components/index.html"
            document = {"artifact_revisions": [{"locator": {"path": path}, "content_digest": "1" * 64,
                         "artifact_id": "art_" + "2" * 32}]}
            source = {"key": "cycle:" + record["cycle_id"], "path": str(root / "record")}
            with (mock.patch.object(d.artifact_producer_store, "read_cycle_record", return_value=record),
                  mock.patch.object(d.artifact_producer_store, "cycle_dir", return_value=root / "cycle"),
                  mock.patch.object(d, "completion_snapshot", return_value=(document, None)),
                  mock.patch.object(d, "_cycle_routes", return_value=[(route, {})])):
                facts, _ = d._source_facts(root, source, git=False)
            self.assertTrue(any(row.get("completion_targets_incomplete") for row in facts))
            self.assertEqual(next(row for row in facts if row.get("kind") == "design")["version"]["kind"], "sha256")

    def test_write_only_file_remains_candidate_without_version(self):
        import turn_change_record as turn
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            write_only = root / "write-only.md"; write_only.write_text("written")
            regular = root / "regular.md"; regular.write_text("readable")
            write_only.chmod(0o200)
            try:
                real_open = os.open
                def open_file(path, flags, *args, **kwargs):
                    if path == write_only.name and kwargs.get("dir_fd") is not None:
                        raise PermissionError("write-only")
                    return real_open(path, flags, *args, **kwargs)
                with mock.patch.object(turn.os, "open", side_effect=open_file):
                    versions, eligible = turn._capture_written_versions([str(write_only), str(regular)])
                self.assertEqual(eligible[str(write_only)], "regular")
                self.assertNotIn(str(write_only), versions)
                self.assertEqual(versions[str(regular)], hashlib.sha256(b"readable").hexdigest())
                rows = d.candidate_rows({"cwd": "/unrelated"}, [str(write_only), str(regular)], 0,
                                        versions=versions, eligible=eligible, root=root / ".agent_reports")
                self.assertEqual(rows[0]["note"], "version-unbound")
                self.assertEqual(rows[0]["version"]["kind"], "unknown")
                def read_failure(fd, *args, **kwargs):
                    os.close(fd)
                    raise OSError("read failed")
                with mock.patch.object(turn.os, "fdopen", side_effect=read_failure):
                    versions, eligible = turn._capture_written_versions([str(regular)])
                self.assertEqual(eligible[str(regular)], "regular")
                self.assertEqual(versions, {})
            finally:
                write_only.chmod(0o600)

    def test_repository_primary_survives_unverified_notes_in_fold_and_batch_append(self):
        with tempfile.TemporaryDirectory() as tmp:
            primary, newer, linked = [str(Path(tmp) / name) for name in ("primary", "newer", "linked")]
            for path in (primary, newer, linked):
                Path(path).mkdir()
            first = {"artifact_id": "art_" + "1" * 32, "source_key": "one", "path": primary,
                     "unit": "repository", "kind": "code", "role": "deliverable", "repository": "/git",
                     "finished_at": "2026-12-13", "version": {"kind": "commit", "value": "1"}}
            second = {**first, "artifact_id": "art_" + "2" * 32, "source_key": "two", "path": linked,
                      "finished_at": "2026-12-14", "note": ["dirty", "location-unverified"]}
            group = next(iter(d._group_facts([first, second], [])[0].values()))
            item = group["items"][0]
            with (mock.patch.object(d, "lookup", return_value=group),
                  mock.patch.object(d, "_evidence_state", side_effect=lambda root, row: row)):
                self.assertEqual(d.open_target(tmp, item["id"])["path"], primary)
            third = {**first, "artifact_id": "art_" + "3" * 32, "source_key": "three", "path": newer,
                     "finished_at": "2026-12-15"}
            fourth = {**second, "artifact_id": "art_" + "4" * 32, "source_key": "four", "finished_at": "2026-12-16"}
            group.update(pieces=[], keys=[], artifact_root_id="root")
            group["items"][0]["history_total"] = len(group["items"][0]["works"])
            with (mock.patch.object(d, "_write_pieces", return_value=[]), mock.patch.object(d, "_write_projection"),
                  mock.patch.object(d, "_write_key")):
                appended = d._append_repository(Path(tmp), "group", group, [third, fourth])
            self.assertEqual(appended["items"][0]["path"], newer)
            self.assertTrue(appended["items"][0]["location_verified"])
            with (mock.patch.object(d, "lookup", return_value=appended),
                  mock.patch.object(d, "_evidence_state", side_effect=lambda root, row: row)):
                self.assertEqual(d.open_target(tmp, item["id"])["path"], newer)

    def test_cycle_folder_ignores_records_and_render_but_detects_payload_changes(self):
        with tempfile.TemporaryDirectory() as tmp:
            cycle = Path(tmp)
            rel = "artifacts/designs/03_components"
            folder = cycle / rel
            (folder / "render").mkdir(parents=True)
            (folder / "index.html").write_bytes(b"original")
            (folder / "summary.md").write_bytes(b"record")
            (folder / "render/still.png").write_bytes(b"render")
            rows = [(rel + "/index.html", hashlib.sha256(b"original").hexdigest(), "art_" + "1" * 32, None)]
            record = {"cycle_id": "cyc_" + "a" * 32, "completion": {"at": "2026-12-14"}}
            fact = d._cycle_fact(record, cycle, rel, rows, kind="design", role="deliverable", unit="folder")
            self.assertEqual(d.observe(fact), "current")
            (folder / "summary.md").write_bytes(b"changed record")
            self.assertEqual(d.observe(fact), "current")
            (folder / "new.html").write_bytes(b"new")
            self.assertEqual(d.observe(fact), "changed-after-record")
            (folder / "new.html").unlink()
            (folder / "index.html").unlink()
            self.assertEqual(d.observe(fact), "changed-after-record")

    def test_manual_folder_observes_all_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            (folder / "summary.md").write_bytes(b"one")
            digest = d._current_digest(folder)
            item = {"path": str(folder), "unit": "folder", "version": {"kind": "sha256", "sha256": digest}}
            self.assertEqual(d.observe(item), "current")
            (folder / "summary.md").write_bytes(b"two")
            self.assertEqual(d.observe(item), "changed-after-record")

    def test_changed_cycle_folder_choice_keeps_its_observation_filter(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            (folder / "index.html").write_bytes(b"chosen")
            (folder / "summary.md").write_bytes(b"record")
            digest = d._current_digest(folder, folder_filter="cycle-output")
            choice = {"path": str(folder), "unit": "folder", "sha256": digest,
                      "artifact_id": "art_" + "1" * 32, "match": "changed-after-completion",
                      "cycle_id": "cyc_" + "2" * 32, "rel": "artifacts/designs/03_components/option"}
            fact = d.chosen_results(folder, {"route_id": "rt-example", "chosen": [choice]})[0]
            self.assertEqual(fact["version"]["folder_filter"], "cycle-output")
            self.assertEqual(d.observe(fact), "current")

    def test_node_declarations_and_prior_are_kept_separately(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cycle = root / "cycle"
            cid = "cyc_" + "a" * 32
            record = {"state": "sealed", "cycle_state": "completed", "cycle_id": cid,
                      "campaign_id": "camp_" + "b" * 32,
                      "completion": {"at": "2026-12-14", "revision_id": "mrev_" + "a" * 32}}
            def revision(path, digit):
                return {"locator": {"path": path}, "content_digest": digit * 64,
                        "artifact_id": "art_" + digit * 32, "artifact_revision_id": "arev_" + digit * 32}
            document = {"manifest_revision_id": record["completion"]["revision_id"],
                        "cycle": {"cycle_id": cid, "state": "completed"},
                        "artifact_revisions": [revision("artifacts/designs/03_components/render/still.png", "1"),
                        revision("artifacts/designs/05_handoff/target.json", "2"),
                        revision("artifacts/designs/01_refs/target.json", "3")]}
            record["completion"]["manifest_digest"] = artifact_manifest.manifest_digest(document)
            snapshot_path = artifact_lifecycle.preserve_manifest_snapshot(
                root, cid, artifact_manifest.canonical_bytes(document))
            record["completion"]["targets"] = [
                {"rel": "artifacts/designs/05_handoff/target.json", "path": "/logo.svg",
                 "completed_sha256": "2" * 64, "prior": {"sha256": "1" * 64}},
                {"rel": "artifacts/designs/01_refs/target.json", "path": "/reference.md", "completed_sha256": "3" * 64}]
            route = {"capability": "autopilot-design", "route_id": "rt-1", "cwd": str(root),
                     "nodes": [{"id": "render"}, {"id": "handoff"}]}
            with (mock.patch.object(d, "_cycle_routes", return_value=[(route, {})]),
                  mock.patch.object(d.artifact_producer_store, "cycle_dir", return_value=cycle)):
                facts = d.cycle_results(root, record)
                self.assertTrue(artifact_manifest_copies.pack(snapshot_path))
                packed_facts = d.cycle_results(root, record)
            self.assertEqual(packed_facts, [
                {**fact, "completion_file": fact["completion_file"] + ".gz"} for fact in facts])
            self.assertEqual({Path(row["path"]).name for row in facts}, {"still.png", "logo.svg"})
            logo = next(row for row in facts if row["path"] == "/logo.svg")
            self.assertEqual(logo["prior"], {"sha256": "1" * 64})
            self.assertEqual(logo["artifact_revision_id"], "arev_" + "2" * 32)
            self.assertIn(record["completion"]["revision_id"], logo["completion_link"])
            self.assertIn(record["completion"]["revision_id"], logo["completion_file"])
            old = {**logo, "artifact_id": "art_" + "4" * 32, "version": {"kind": "sha256", "sha256": "1" * 64},
                   "source_key": "prior", "finished_at": "2026-12-13"}
            groups, _ = d._group_facts([old, logo], [])
            item = next(iter(groups.values()))["items"][0]
            self.assertEqual(item["version"]["sha256"], "2" * 64)
            self.assertNotEqual(item["state"], "pending")

    def test_completion_capture_uses_continuation_route_and_result_scope(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "root"
            project = Path(tmp) / "project"
            root.mkdir(); project.mkdir()
            cycle = root / "cycle"
            rel = "artifacts/designs/05_handoff/target.json"
            target = cycle / rel
            target.parent.mkdir(parents=True)
            (project / "logo.svg").write_bytes(b"logo")
            data = json.dumps({"path": "logo.svg"}).encode()
            target.write_bytes(data)
            def save_route(name, nodes):
                route = {"cwd": str(project), "capability": "autopilot-design", "nodes": nodes, "slug": name}
                route["route_hash"] = route_identity.route_hash(route)
                route["route_id"] = route_identity.route_id_from_hash(route["route_hash"])
                path = root / ".runtime/routes" / (route["route_id"] + ".json")
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(json.dumps(route))
                return route, path
            original, original_path = save_route("original", [{"id": "build"}])
            sealing, _ = save_route("continuation", [{"id": "handoff"}])
            record = {"route_file": str(original_path), "route_id": original["route_id"],
                      "campaign_id": "camp", "cycle_id": "cyc"}
            document = {"routes": [{"route_id": sealing["route_id"], "route_hash": sealing["route_hash"]}],
                        "artifact_revisions": [{"locator": {"path": rel}, "byte_size": len(data),
                                                "content_digest": "sha256:" + hashlib.sha256(data).hexdigest()}]}
            with mock.patch.object(d.artifact_producer_store, "cycle_dir", return_value=cycle):
                result = d.target_membership(root, record, document)
            self.assertFalse(result["truncated"])
            self.assertEqual([row["path"] for row in result["targets"]], [str(project / "logo.svg")])

    def test_changed_dependency_cannot_publish_stale_facts(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source, dep = root / "source", root / "outcome"
            source.write_text("source")
            dep.write_text("completed")
            def read_then_remove(*args, **kwargs):
                value = d._read_regular(dep, limit=100)
                dep.unlink()
                return [{"value": value.decode()}], [str(dep)]
            with mock.patch.object(d, "_source_facts", side_effect=read_then_remove):
                with self.assertRaisesRegex(ValueError, "dependency-changed"):
                    d._collect_facts(root, {"key": "day:x", "path": str(source)}, git=False, git_budget=None)

    def test_unverified_repository_location_is_never_opened(self):
        with tempfile.TemporaryDirectory() as tmp:
            row = {"id": "artifact", "path": tmp, "unit": "repository", "note": ["location-unverified"]}
            with mock.patch.object(d, "lookup", return_value={"items": [row]}), \
                 mock.patch.object(d, "_evidence_state", side_effect=lambda root, item: item):
                self.assertEqual(d.open_target(tmp, "artifact"), {"ok": False, "reason": "location-unverified"})

    def test_later_unverified_repository_note_list_does_not_replace_primary_path(self):
        primary = {"artifact_id": "art_" + "1" * 32, "source_key": "first", "path": "/primary",
                   "unit": "repository", "kind": "code", "role": "deliverable", "repository": "/git",
                   "finished_at": "2026-12-13", "version": {"kind": "commit", "value": "1"}}
        later = {**primary, "artifact_id": "art_" + "2" * 32, "source_key": "second", "path": "/worktree",
                 "finished_at": "2026-12-14", "note": ["dirty", "location-unverified"]}
        groups, _ = d._group_facts([primary, later], [])
        item = next(iter(groups.values()))["items"][0]
        self.assertEqual(item["path"], "/primary")

    def test_moved_choice_does_not_capture_new_cycle_at_old_path(self):
        old = {"path": "/moved/first", "unit": "folder", "kind": "design", "role": "candidate",
               "artifact_id": "art_" + "1" * 32, "source_key": "cycle:old:design:first",
               "finished_at": "2026-12-13", "version": {"kind": "sha256", "sha256": "a" * 64}}
        new = {**old, "path": "/old/first", "artifact_id": "art_" + "2" * 32,
               "source_key": "cycle:new:design:first", "finished_at": "2026-12-14"}
        choice = {**old, "path": "/old/first", "artifact_id": "art_" + "3" * 32,
                  "observed": "chosen", "match": "completed-copy", "source_key": "chosen:route:first",
                  "target_source": old["source_key"], "finished_at": "2026-12-15"}
        groups, _ = d._group_facts([new, choice, old], [])
        items = [item for group in groups.values() for item in group["items"]]
        chosen = next(item for item in items if choice["artifact_id"] in item["aliases"])
        replacement = next(item for item in items if item["id"] == new["artifact_id"])
        self.assertEqual((chosen["path"], chosen["role"]), (old["path"], "deliverable"))
        self.assertEqual((replacement["path"], replacement["role"]), (new["path"], "candidate"))

    def test_capture_failure_is_partial_not_an_empty_success(self):
        import artifact_producer_refresh as refresh
        document = {"cycle": {"state": "completed"}}
        with mock.patch.object(d, "target_membership", side_effect=OSError("failed")):
            result = refresh._capture_completion_targets(Path("/unused"), {}, document)
        self.assertTrue(result["truncated"])
        record = {"state": "sealed", "cycle_state": "completed", "completion": result,
                  "campaign_id": "camp", "cycle_id": "cyc"}
        with (mock.patch.object(d, "completion_snapshot", return_value=({}, None)),
              mock.patch.object(d.artifact_producer_store, "cycle_dir", return_value=Path("/unused")),
              mock.patch.object(d, "_cycle_routes", return_value=[])):
            self.assertEqual(d.cycle_results(Path("/unused"), record), [])

    def test_verified_refinement_receipt_is_a_document_result_declaration(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            route = {"capability": "autopilot-refine", "nodes": [{"id": "execute"}], "route_id": "rt-1"}
            receipt = {"source": "snapshot-receipt", "rel": "artifacts/documents/x/_internal/versions/v1/.snapshot-receipt.json",
                       "path": "/document.md", "repository": None, "preimage_sha256": "1" * 64,
                       "completed_sha256": "2" * 64}
            record = {"state": "sealed", "cycle_state": "completed", "cycle_id": "cyc_" + "a" * 32,
                      "campaign_id": "camp_" + "b" * 32, "completion": {"targets": [receipt]}}
            document = {"artifact_revisions": [{"locator": {"path": "artifacts/documents/x/final/document.md"},
                        "content_digest": "2" * 64, "artifact_id": "art_" + "3" * 32}]}
            with (mock.patch.object(d, "completion_snapshot", return_value=(document, None)),
                  mock.patch.object(d, "_cycle_routes", return_value=[(route, {})]),
                  mock.patch.object(d.artifact_producer_store, "cycle_dir", return_value=root / "cycle")):
                facts = d.cycle_results(root, record)
            self.assertEqual([(row["path"], row["role"], row["prior"]["sha256"]) for row in facts],
                             [("/document.md", "deliverable", "1" * 64)])

    def test_native_symlink_keeps_original_name_and_is_not_a_candidate(self):
        import turn_change_record as turn
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project = root / "project"
            project.mkdir()
            target = root / "real.md"
            target.write_text("private")
            alias = root / "alias.md"
            alias.symlink_to(target)
            facts = {"writes": [{"state": "success", "targets": [str(alias)]}]}
            with mock.patch.object(turn.gate, "_excluded", return_value=False):
                paths, unnamed = turn.outside_writes(facts, project, str(project / ".agent_reports"), str(project), {})
            self.assertEqual(paths, [str(alias)])
            versions, eligible = turn._capture_written_versions(paths)
            self.assertEqual(eligible[str(alias)], "symlink")
            self.assertEqual(d.candidate_rows({"cwd": str(project)}, paths, unnamed, versions=versions,
                                              eligible=eligible, root=project / ".agent_reports"), [])
            actual_dir = root / "actual"
            actual_dir.mkdir()
            (actual_dir / "file.md").write_text("actual")
            link_dir = root / "link"
            link_dir.symlink_to(actual_dir, target_is_directory=True)
            original = str(link_dir / ".." / "real.md")
            names = {}
            with mock.patch.object(turn.gate, "_excluded", return_value=False):
                paths, _ = turn.outside_writes({"writes": [{"targets": [original]}]}, project,
                                               str(project / ".agent_reports"), str(project), {}, original_paths=names)
            versions, eligible = turn._capture_written_versions(paths, original_paths=names)
            self.assertEqual(eligible[paths[0]], "symlink")
            self.assertEqual(versions, {})
            missing = str(root / "missing.md")
            versions, eligible = turn._capture_written_versions([missing])
            self.assertEqual(eligible[missing], "missing")
            self.assertEqual(d.candidate_rows({"cwd": str(project)}, [missing], 0, versions=versions,
                                              eligible=eligible, root=project / ".agent_reports"), [])
            # An old delayed pending has no Stop-time eligibility observation.
            delayed = d.candidate_rows({"cwd": str(project)}, [missing], 0, root=project / ".agent_reports")
            self.assertEqual(delayed[0]["version"]["kind"], "unknown")

    def test_worker_exception_marks_existing_entrance_partial_and_recovers(self):
        import artifact_entrance as entrance
        import campaign_document
        with (mock.patch.object(campaign_document, "_list_routes", return_value={}),
              mock.patch.object(campaign_document, "catch_up"),
              mock.patch.object(entrance.deliverables, "update", side_effect=[RuntimeError("boom"),
                                {"status": "updated", "coverage": "complete"}]),
              mock.patch.object(entrance, "_refresh_and_snapshot") as partial,
              mock.patch.object(entrance, "refresh") as normal):
            entrance._worker_pass(Path("/unused"), ask_git=False)
            self.assertEqual(partial.call_args.kwargs["results_failure"]["coverage"], "partial")
            normal.assert_not_called()
            entrance._worker_pass(Path("/unused"), ask_git=False)
            normal.assert_called_once()


class PartialDeclarationReviewTest(unittest.TestCase):
    def test_same_basename_targets_do_not_borrow_or_guess_copies(self):
        digest = lambda value: hashlib.sha256(value).hexdigest()
        route = {"route_id": "route", "nodes": [{"kind": "capability-owner", "write_scope": ["draft/**"]}]}
        web = {"path": "/project/web/guide.md", "rel": "artifacts/draft/web/target.json",
               "from": "draft/web/guide.md", "version": {"sha256": digest(b"web")}}
        mobile = {"path": "/project/mobile/guide.md", "rel": "artifacts/draft/mobile/target.json",
                  "version": {"sha256": digest(b"mobile")}}
        declaration = (mobile["rel"], digest(b"target"), "mobile-target", None)
        copy = ("artifacts/draft/web/guide.md", digest(b"web"), "web-copy", None)
        record = {"completion": {"targets_complete": True, "targets": [web, mobile]}}
        self.assertEqual(d._document_reference(record, route, mobile, [declaration, copy]),
                         (digest(b"mobile"), "writer-record", declaration))
        mobile["from"] = web["from"]
        self.assertEqual(d._document_reference(record, route, mobile, [declaration, copy]),
                         (digest(b"mobile"), "writer-record", declaration))
        mobile["from"] = "draft/mobile-copy.md"
        stale = ("artifacts/draft/mobile-copy.md", digest(b"stale"), "stale", None)
        self.assertEqual(d._document_reference(record, route, mobile, [declaration, copy, stale]),
                         (None, "target-mismatch", declaration))
        mobile["completed_sha256"] = digest(b"stale")
        self.assertEqual(d._document_reference(record, route, mobile, [declaration, copy, stale]),
                         (digest(b"stale"), "manifest", stale))
        route["source_repository"] = {"git_common_dir": {"path": "/project/.git"}}
        final = ("artifacts/final/guide.md", digest(b"web final"), "web-final", None)
        web["from"] = "final/guide.md"
        self.assertEqual(d._document_reference(record, route, web, [declaration, final]),
                         (digest(b"web final"), "manifest", final))
        self.assertEqual(d._document_reference(record, route, mobile, [declaration, final]),
                         (digest(b"mobile"), "writer-record", declaration))

    def test_same_name_copy_requires_result_node_scope_and_route_ownership(self):
        digest = lambda data: hashlib.sha256(data).hexdigest()
        route = {"nodes": [{"id": "draft-production", "write_scope": ["target-artifact", "draft/**"]},
                           {"id": "review", "write_scope": ["reviews/**"]}]}
        target = {"path": "/project/guide.md", "rel": "artifacts/draft/target.json",
                  "version": {"sha256": digest(b"writer")}}
        declaration = (target["rel"], digest(b"declaration"), "declaration-id", None)
        review = ("artifacts/reviews/guide.md", digest(b"review"), "review-id", None)
        copy = ("artifacts/draft/guide.md", digest(b"copy"), "copy-id", None)
        record = {"completion": {"targets_complete": True}}
        for rows, owned in (([declaration, review], [declaration, review]),
                            ([declaration, copy], [declaration])):
            value, source, evidence = d._document_reference(record, route, target, rows, owned_rows=owned)
            self.assertEqual((value, source, evidence), (digest(b"writer"), "writer-record", declaration))
        value, source, evidence = d._document_reference(record, route, target, [declaration, copy], owned_rows=[copy])
        self.assertEqual((value, source, evidence), (None, "target-mismatch", declaration))
        partial = {"completion": {"targets_complete": False}}
        target["from"] = "draft/guide.md"
        target["completed_sha256"] = digest(b"writer")
        value, source, evidence = d._document_reference(partial, route, target, [declaration, copy])
        self.assertEqual((value, source, evidence), (digest(b"writer"), "writer-record", declaration))
        target["completed_sha256"] = digest(b"copy")
        value, source, evidence = d._document_reference(partial, route, target, [declaration, copy])
        self.assertEqual((value, source, evidence), (digest(b"copy"), "manifest", copy))

    def test_cycle_does_not_attribute_other_routes_same_name_copy(self):
        digest = lambda data: hashlib.sha256(data).hexdigest()
        route = {"route_id": "document-route", "capability": "autopilot-draft",
                 "nodes": [{"kind": "capability-owner", "write_scope": ["draft/**", "target-artifact"]}]}
        other = {"route_id": "other-route", "capability": "other", "nodes": []}
        target = {"path": "/project/guide.md", "rel": "artifacts/draft/target.json", "route_id": "document-route",
                  "repository": None, "version": {"sha256": digest(b"writer")}}
        rows = []
        for rel, data, ident, owner in ((target["rel"], b"declaration", "1", "document-route"),
                                         ("artifacts/draft/guide.md", b"other copy", "2", "other-route")):
            rows.append({"locator": {"path": rel}, "content_digest": digest(data),
                         "artifact_id": "art_" + ident * 32, "provenance": {"producer_route_id": owner}})
        record = {"state": "sealed", "cycle_state": "completed", "campaign_id": "camp", "cycle_id": "cyc",
                  "completion": {"targets_complete": True, "targets": [target]}}
        with (mock.patch.object(d.artifact_producer_store, "cycle_dir", return_value=Path("/cycle")),
              mock.patch.object(d, "_cycle_routes", return_value=[(route, {}), (other, {})]),
              mock.patch.object(d, "completion_snapshot", return_value=({"artifact_revisions": rows}, None))):
            fact = next(row for row in d.cycle_results(Path("/root"), record) if row.get("path") == target["path"])
        self.assertEqual(fact["version"]["sha256"], digest(b"writer"))
        self.assertEqual(fact["artifact_id"], rows[0]["artifact_id"])

    def test_document_copy_is_the_seal_checked_version(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp); cycle = root / "cycle"; project = root / "project"; project.mkdir()
            doc = {"cwd": str(project), "capability": "autopilot-draft", "nodes": [{"write_scope": ["target-artifact"]}]}
            design = {"cwd": str(root / "design"), "capability": "autopilot-design", "nodes": [{"id": "handoff"}]}
            for route in (doc, design):
                route["route_hash"] = route_identity.route_hash(route)
                route["route_id"] = route_identity.route_id_from_hash(route["route_hash"])
            route_file = root / "route.json"; route_file.write_text(json.dumps(doc))
            rows = []
            def add(rel, data, owner, *, sealed=None):
                path = cycle / rel; path.parent.mkdir(parents=True, exist_ok=True); path.write_bytes(data)
                content = data if sealed is None else sealed
                rows.append({"locator": {"path": rel}, "byte_size": len(content),
                             "content_digest": "sha256:" + hashlib.sha256(content).hexdigest(),
                             "artifact_id": "art_" + str(len(rows) + 1) * 32,
                             "provenance": {"producer_route_id": owner["route_id"]}})
            add("artifacts/designs/05_handoff/target.json", b"broken", design, sealed=b"expected")
            target = project / "guide.md"; target.write_bytes(b"v2")
            add("artifacts/draft/mirror.md", b"v2", doc)
            declaration = {"path": "guide.md", "from": "draft/mirror.md", "version": {"sha256": hashlib.sha256(b"v1").hexdigest()}}
            add("artifacts/draft/target.json", json.dumps(declaration).encode(), doc)
            document = {"artifact_revisions": rows}
            record = {"route_file": str(route_file), "route_id": doc["route_id"], "campaign_id": "camp", "cycle_id": "cyc",
                      "state": "sealed", "cycle_state": "completed"}
            with (mock.patch.object(d.artifact_producer_store, "cycle_dir", return_value=cycle),
                  mock.patch.object(d, "_cycle_routes", return_value=[(doc, {}), (design, {})]),
                  mock.patch.object(d, "completion_snapshot", return_value=(document, None))):
                for writer in (b"v1", b"v2"):
                    declaration["version"]["sha256"] = hashlib.sha256(writer).hexdigest()
                    data = json.dumps(declaration).encode(); (cycle / "artifacts/draft/target.json").write_bytes(data)
                    rows[-1].update(byte_size=len(data), content_digest="sha256:" + hashlib.sha256(data).hexdigest())
                    record["completion"] = d.target_membership(root, record, document)
                    facts = d.cycle_results(root, json.loads(json.dumps(record)))
                    fact = next(row for row in facts if row.get("path") == str(target))
                    self.assertEqual(fact["version"]["sha256"], hashlib.sha256(b"v2").hexdigest())
                    self.assertEqual(fact["version"]["source"], "manifest")
                    self.assertEqual(fact["artifact_id"], rows[1]["artifact_id"])
                # A stale from-copy is not the seal-matched evidence: the
                # writer's matching declaration supplies both version and ID.
                (cycle / "artifacts/draft/mirror.md").write_bytes(b"old")
                rows[1].update(byte_size=3, content_digest="sha256:" + hashlib.sha256(b"old").hexdigest())
                record["completion"] = d.target_membership(root, record, document)
                fact = next(row for row in d.cycle_results(root, record) if row.get("path") == str(target))
                self.assertEqual(fact["version"]["sha256"], hashlib.sha256(b"v2").hexdigest())
                self.assertEqual(fact["version"]["source"], "writer-record")
                self.assertEqual(fact["artifact_id"], rows[2]["artifact_id"])
                target.write_bytes(b"different")
                record["completion"] = d.target_membership(root, record, document)
                self.assertFalse(any(row.get("path") == str(target) for row in d.cycle_results(root, record)))

    def test_git_candidate_survives_only_separately_owned_damage(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "reports"; root.mkdir(); cycle = root / "cycle"; project = Path(tmp) / "project"; project.mkdir()
            env = {**os.environ, "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
                   "GIT_AUTHOR_NAME": "Fixture", "GIT_AUTHOR_EMAIL": "f@example.test",
                   "GIT_COMMITTER_NAME": "Fixture", "GIT_COMMITTER_EMAIL": "f@example.test"}
            def git(*args):
                return subprocess.check_output(["git", "-C", str(project), *args], env=env).decode().strip()
            git("init", "-q"); git("commit", "-qm", "initial", "--allow-empty"); initial = git("rev-parse", "HEAD")
            target = project / "guide.md"; target.write_bytes(b"v2"); git("add", "guide.md"); git("commit", "-qm", "guide")
            head = git("rev-parse", "HEAD")
            doc = {"cwd": str(project), "capability": "autopilot-draft", "source_commit": initial,
                   "source_repository": {"git_common_dir": {"path": str(project / ".git")}},
                   "repository_paths": {"checkout_top": str(project), "primary_top": str(project)},
                   "nodes": [{"write_scope": ["target-artifact"]}]}
            design = {"cwd": str(root / "design"), "capability": "autopilot-design", "nodes": [{"id": "handoff"}]}
            for route in (doc, design):
                route["route_hash"] = route_identity.route_hash(route)
                route["route_id"] = route_identity.route_id_from_hash(route["route_hash"])
            route_file = root / "route.json"; route_file.write_text(json.dumps(doc))
            record = {"route_file": str(route_file), "route_id": doc["route_id"], "campaign_id": "camp", "cycle_id": "cyc",
                      "state": "sealed", "cycle_state": "completed"}
            rel = "artifacts/designs/05_handoff/target.json"
            path = cycle / rel; path.parent.mkdir(parents=True); path.write_bytes(b"corrupt")
            fact = {"locator": {"path": rel}, "byte_size": 4, "content_digest": "sha256:" + hashlib.sha256(b"good").hexdigest(),
                    "artifact_id": "art_" + "1" * 32, "provenance": {"producer_route_id": design["route_id"]}}
            document = {"artifact_revisions": [fact]}
            with (mock.patch.object(d.artifact_producer_store, "cycle_dir", return_value=cycle),
                  mock.patch.object(d, "_cycle_routes", return_value=[(doc, {"head_commit": head}), (design, {})]),
                  mock.patch.object(d, "completion_snapshot", return_value=(document, None))):
                complete = d.target_membership(root, record, document)
                self.assertEqual(complete["incomplete_target_routes"], [design["route_id"]])
                for legacy in (False, True):
                    state = json.loads(json.dumps(complete))
                    if legacy:
                        del state["candidate_ids_by_route"], state["candidate_route_order"]
                    record["completion"] = state
                    facts = d.cycle_results(root, json.loads(json.dumps(record)), git=True)
                    candidate = next(row for row in facts if row.get("path") == str(target))
                    self.assertEqual(candidate["role"], "candidate")
                    self.assertEqual(candidate["artifact_id"], complete["candidate_ids"][0])
                    self.assertEqual(candidate["version"]["commit"], head)
                    self.assertEqual(candidate["version"]["sha256"], hashlib.sha256(b"v2").hexdigest())
                # A declared Git target is judged against the same copied bytes and commit tree.
                target_binding = {"source": "target.json", "rel": "artifacts/draft/target.json", "route_id": doc["route_id"],
                                  "path": str(target), "repository": str(project / ".git"),
                                  "checkout_top": str(project), "repo_path": "guide.md", "from": "draft/mirror.md",
                                  "version": {"sha256": hashlib.sha256(b"v1").hexdigest()}}
                target_binding["completed_sha256"] = hashlib.sha256(b"v2").hexdigest()
                bound_record = {"completion": {"targets": [target_binding], "targets_complete": False}}
                copy = ("artifacts/draft/mirror.md", hashlib.sha256(b"v2").hexdigest(), "art_" + "2" * 32, None)
                judged = d.staged_target_change(bound_record, doc, {"head_commit": head}, target_binding, git=True, manifest_rows=[copy])
                self.assertEqual(judged["version"]["commit"], head)
                self.assertEqual(judged["version"]["sha256"], copy[1])
                wrong_copy = (copy[0], hashlib.sha256(b"v3").hexdigest(), *copy[2:])
                judged = d.staged_target_change(bound_record, doc, {"head_commit": head}, target_binding, git=True, manifest_rows=[wrong_copy])
                self.assertEqual(judged["version"]["kind"], "unknown")
                self.assertEqual(judged["note"], "target-mismatch")
                # A damaged declaration owned by this document route cannot prove absence.
                doc_rel = "artifacts/draft/target.json"; doc_path = cycle / doc_rel; doc_path.parent.mkdir(parents=True)
                doc_path.write_bytes(b"bad")
                document["artifact_revisions"].append({**fact, "locator": {"path": doc_rel},
                    "provenance": {"producer_route_id": doc["route_id"]}})
                complete = d.target_membership(root, record, document)
                self.assertIn(doc["route_id"], complete["incomplete_target_routes"])
                for legacy in (False, True):
                    state = json.loads(json.dumps(complete))
                    if legacy:
                        del state["candidate_ids_by_route"], state["candidate_route_order"]
                    record["completion"] = state
                    self.assertFalse(any(row.get("path") == str(target) for row in d.cycle_results(root, record, git=True)))
                # Older completion records without scoped evidence remain uncertain.
                complete.pop("incomplete_target_routes")
                record["completion"] = complete
                self.assertFalse(any(row.get("path") == str(target) for row in d.cycle_results(root, record, git=True)))

    def test_partial_unapplied_folder_preserves_copy_and_not_external_location(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp); cycle = root / "cycle"; project = root / "project"; project.mkdir()
            design = {"cwd": str(project), "capability": "autopilot-design", "nodes": [{"id": "handoff"}]}
            render = {"cwd": str(root / "other"), "capability": "autopilot-design", "nodes": [{"id": "render"}]}
            for route in (design, render):
                route["route_hash"] = route_identity.route_hash(route)
                route["route_id"] = route_identity.route_id_from_hash(route["route_hash"])
            route_file = root / "route.json"; route_file.write_text(json.dumps(design))
            rows = []
            def add(rel, data, owner, *, sealed=None):
                path = cycle / rel; path.parent.mkdir(parents=True, exist_ok=True); path.write_bytes(data)
                content = data if sealed is None else sealed
                rows.append({"locator": {"path": rel}, "byte_size": len(content),
                             "content_digest": "sha256:" + hashlib.sha256(content).hexdigest(),
                             "artifact_id": "art_" + str(len(rows) + 1) * 32,
                             "provenance": {"producer_route_id": owner["route_id"]}})
            folder = "artifacts/designs/05_handoff/exports/brand"
            add(folder + "/logo.svg", b"logo", design); add(folder + "/icon.svg", b"icon", design)
            rel = "artifacts/designs/05_handoff/target.json"
            declaration = {"path": "brand", "from": folder, "applied": False}
            add(rel, json.dumps(declaration).encode(), design)
            add("artifacts/designs/03_components/render/target.json", b"broken", render, sealed=b"good")
            document = {"artifact_revisions": rows}
            record = {"route_file": str(route_file), "route_id": design["route_id"], "campaign_id": "camp", "cycle_id": "cyc",
                      "state": "sealed", "cycle_state": "completed"}
            with (mock.patch.object(d.artifact_producer_store, "cycle_dir", return_value=cycle),
                  mock.patch.object(d, "_cycle_routes", return_value=[(design, {}), (render, {})]),
                  mock.patch.object(d, "completion_snapshot", return_value=(document, None))):
                record["completion"] = d.target_membership(root, record, document)
                facts = d.cycle_results(root, json.loads(json.dumps(record)))
                item = next(row for row in facts if row.get("path") == str(cycle / folder))
                self.assertEqual(item["unit"], "folder")
                self.assertEqual(item["note"], "not-applied-tracked")
                self.assertEqual(item["apply_path"], "brand")
                self.assertEqual(item["version"]["sha256"], d.folder_digest([
                    ("icon.svg", hashlib.sha256(b"icon").hexdigest()), ("logo.svg", hashlib.sha256(b"logo").hexdigest())]))
                self.assertTrue(any(row.get("path") == str(cycle / folder / "logo.svg") for row in facts))
                self.assertFalse(any(row.get("path") == str(project / "brand") for row in facts))
                self.assertEqual(facts, d.cycle_results(root, record))
                declaration["applied"] = True
                data = json.dumps(declaration).encode(); (cycle / rel).write_bytes(data)
                rows[2].update(byte_size=len(data), content_digest="sha256:" + hashlib.sha256(data).hexdigest())
                (project / "brand").mkdir(); (project / "brand/logo.svg").write_bytes(b"overwritten")
                record["completion"] = d.target_membership(root, record, document)
                self.assertFalse(any(row.get("path") == str(project / "brand") for row in d.cycle_results(root, record)))


if __name__ == "__main__":
    unittest.main()
