from __future__ import annotations
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])

import json
import os
from pathlib import Path
import subprocess
import shutil
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import artifact_identity as m


class TestAllocator(unittest.TestCase):
    def test_allocated_id_has_typed_prefix_and_128_bit_body(self):
        alloc = m.IdAllocator()
        value = alloc.allocate("cycle")
        self.assertTrue(value.startswith("cyc_"))
        body = value[len("cyc_") :]
        self.assertEqual(len(body), 32)
        int(body, 16)  # must be valid hex
        self.assertEqual(len(bytes.fromhex(body)), 16)

    def test_prefixes_are_pairwise_unambiguous(self):
        prefixes = list(m.ID_KINDS.values())
        for a in prefixes:
            for b in prefixes:
                if a == b:
                    continue
                self.assertFalse(b.startswith(a), "{0!r} is a prefix of {1!r}".format(a, b))

    def test_kind_of_round_trips_all_kinds(self):
        alloc = m.IdAllocator()
        for kind in m.ID_KINDS:
            value = alloc.allocate(kind)
            self.assertEqual(m.kind_of(value), kind)
            self.assertTrue(m.is_well_formed(value, kind))
            self.assertTrue(m.is_well_formed(value))

    def test_rejects_unknown_kind(self):
        alloc = m.IdAllocator()
        with self.assertRaises(m.IdentityError):
            alloc.allocate("not-a-real-kind")

    def test_allocator_uses_injected_entropy(self):
        fe = m.FixedEntropy(b"\xab\xcd")
        alloc = m.IdAllocator(entropy=fe)
        value = alloc.allocate("event")
        self.assertEqual(value, "evt_" + ("abcd" * 8))

    def test_same_entropy_yields_same_id_regardless_of_cwd_and_clock(self):
        # The name is the contract: actually vary cwd and the visible clock
        # between the two allocations so a path- or time-derived id would fail.
        alloc1 = m.IdAllocator(entropy=m.FixedEntropy(b"\x01\x02\x03"))
        first = alloc1.allocate("artifact")

        original_cwd = os.getcwd()
        original_time = time.time
        scratch = tempfile.mkdtemp(prefix="identity-cwd-")
        try:
            os.chdir(scratch)
            time.time = lambda: original_time() + 86400.0
            alloc2 = m.IdAllocator(entropy=m.FixedEntropy(b"\x01\x02\x03"))
            second = alloc2.allocate("artifact")
        finally:
            time.time = original_time
            os.chdir(original_cwd)
            shutil.rmtree(scratch, ignore_errors=True)
        self.assertEqual(first, second)

    def test_migration_namespace_seat_raises_not_implemented(self):
        with self.assertRaises(NotImplementedError):
            m.migration_namespace("ns", "key")

    def test_root_identity_round_trip_and_rejects_extra_key(self):
        payload = {
            "schema_version": 1,
            "artifact_root_id": "root_" + "0" * 32,
            "repository_id": "repo_" + "1" * 32,
            "issued_at": "2026-08-11T00:00:00Z",
            "producer_contract_version": "artifact-cycle-manifest/v2",
        }
        identity = m.RootIdentity.parse(payload)
        self.assertEqual(identity.to_payload(), payload)

        bad = dict(payload)
        bad["extra_key"] = "nope"
        with self.assertRaises(m.IdentityError):
            m.RootIdentity.parse(bad)

        missing = dict(payload)
        del missing["issued_at"]
        with self.assertRaises(m.IdentityError):
            m.RootIdentity.parse(missing)

    def test_allocate_many_returns_distinct_well_formed_ids(self):
        alloc = m.IdAllocator()
        values = alloc.allocate_many("artifact", 5)
        self.assertEqual(len(values), 5)
        self.assertEqual(len(set(values)), 5)
        for v in values:
            self.assertTrue(m.is_well_formed(v, "artifact"))


class TestApprovedCheckout(unittest.TestCase):
    def setUp(self):
        import artifact_admission
        import artifact_root_selection
        self.admit = artifact_admission.ensure_root_identity
        self.inspect = artifact_root_selection.inspect_root_activation
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.project = Path(temp.name)
        self.git("init", "-q")
        self.root = self.project / ".claude_reports"
        self.identity = self.root / m.ADMISSION_REL / "root-identity.json"
        self.cutover = artifact_root_selection.cutover_path(self.root)
        self.cutover.parent.mkdir(parents=True)
        self.record = dict(schema_version=1, contract="artifact-producer/v1", state="active",
                           activated_at="2026-09-01T18:39:45Z", activation_kind="approval",
                           approval_receipt_sha256="1" * 64,
                           identity=dict(repository_id="repo_" + "2" * 32, artifact_root_id="root_" + "3" * 32))
        self.cutover.write_text(json.dumps(self.record))
        self.commit()

    def git(self, *args):
        subprocess.run(["git", "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                        "-c", "commit.gpgsign=false", *args], cwd=self.project, check=True,
                       env={k: v for k, v in os.environ.items() if not k.startswith("GIT_")})

    def commit(self):
        self.git("add", "-f", self.root.name)
        self.git("commit", "-qm", "test fixture")

    def test_reader_then_first_write_reuses_both_ids(self):
        record, prior, reason = self.inspect(self.root)
        self.assertIsNone(reason)
        self.assertEqual(record["identity"]["repository_id"], prior.repository_id)
        self.assertEqual(record["identity"]["artifact_root_id"], prior.artifact_root_id)
        self.assertFalse(self.identity.exists())
        self.assertEqual(self.admit(self.root), prior)
        self.assertEqual(json.loads(self.identity.read_text()), prior.to_payload())
        self.assertEqual(self.admit(self.root), prior)

    def test_uncommitted_change_never_mints_a_different_id(self):
        self.cutover.write_text(json.dumps(self.record) + " ")
        self.assertEqual(self.inspect(self.root)[2], "identity-conflict")
        with self.assertRaises(m.IdentityError):
            self.admit(self.root)
        self.assertFalse(self.identity.exists())

    def test_does_not_reconstruct_locally_deleted_tracked_file(self):
        self.admit(self.root)
        self.commit()
        self.identity.unlink()
        self.assertIsNone(m.read_root_identity(self.root))

    def test_existing_identity_wins_and_conflict_stays_visible(self):
        self.admit(self.root)
        payload = json.loads(self.identity.read_text())
        payload["artifact_root_id"] = "root_" + "4" * 32
        self.identity.write_text(json.dumps(payload))
        self.assertEqual(self.inspect(self.root)[2], "identity-conflict")
        self.assertEqual(self.admit(self.root).artifact_root_id, payload["artifact_root_id"])

    def test_incomplete_evidence_is_not_an_approval(self):
        for change in ({"schema_version": True}, {"approval_receipt_sha256": 10**63},
                       {"approval_receipt_sha256": ""}, {"activation_kind": "bootstrap-empty-root"},
                       {"identity": {"artifact_root_id": "root_" + "1" * 32}},
                       {"activated_at": "not-a-time"}, {"state": "inactive"}):
            with self.subTest(change=change):
                self.cutover.write_text(json.dumps({**self.record, **change}))
                self.commit()
                self.assertIsNone(m.read_root_identity(self.root))

    def test_does_not_follow_dangling_identity_link(self):
        self.identity.parent.mkdir(parents=True)
        self.identity.symlink_to(self.project / "absent")
        self.assertIsNone(m.read_root_identity(self.root))
        with self.assertRaises(m.IdentityError):
            self.admit(self.root)


if __name__ == "__main__":
    unittest.main(verbosity=2)
