import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import governor_identity as G


class IdentityWitnessTest(unittest.TestCase):
    def test_capture_has_stable_process_coordinates(self):
        identity = G.capture_local_identity()
        self.assertEqual(identity["pid"], os.getpid())
        self.assertTrue(identity["starttime"])
        from resource_run_registry import boot_identity
        self.assertEqual(identity['boot_host'], boot_identity()['boot_host'])

    def test_held_witness_is_live_and_close_removes_exact_file(self):
        with tempfile.TemporaryDirectory() as td:
            handle = G.create_witness(td, "reservation")
            self.assertEqual(G.observe_witness(td, handle.binding()).state, "live")
            path = handle.path
            G.close_witness(handle)
            self.assertFalse(path.exists())

    def test_unlocked_witness_is_unknown_not_dead(self):
        with tempfile.TemporaryDirectory() as td:
            handle = G.create_witness(td, "reservation")
            binding = handle.binding()
            os.close(handle.fd)
            handle._closed = True
            self.assertEqual(G.observe_witness(td, binding).state, "unknown")
            (Path(td) / binding["relative_path"]).unlink(missing_ok=True)

    def test_symlink_and_replacement_are_unknown(self):
        with tempfile.TemporaryDirectory() as td:
            handle = G.create_witness(td, "reservation")
            binding = handle.binding()
            alias = Path(td) / "identity-witnesses" / "alias.lock"
            alias.symlink_to(handle.path.name)
            alias_binding = {**binding, "relative_path": "identity-witnesses/alias.lock"}
            self.assertEqual(G.observe_witness(td, alias_binding).state, "unknown")
            path = handle.path
            G.close_witness(handle)
            path.write_bytes(b"replacement")
            self.assertEqual(G.observe_witness(td, binding).state, "unknown")
            path.unlink()
            alias.unlink()

    def test_payload_is_checked_beyond_digest(self):
        with tempfile.TemporaryDirectory() as td:
            handle = G.create_witness(td, "reservation")
            binding = handle.binding()
            payload = b'{"identity":{},"nonce":"wrong","phase":"reservation","schema":1}\n'
            os.pwrite(handle.fd, payload, 0)
            os.ftruncate(handle.fd, len(payload))
            forged = {**binding, "payload_sha256": G._digest(payload)}
            self.assertEqual(G.observe_witness(td, forged).reason, "witness-payload-mismatch")
            G.close_witness(handle)

    def test_create_witness_handles_partial_write(self):
        real_write = os.write
        calls = []

        def partial(fd, data):
            calls.append(len(data))
            if len(calls) == 1:
                return real_write(fd, data[:1])
            return real_write(fd, data)

        with tempfile.TemporaryDirectory() as td, mock.patch.object(G.os, "write", side_effect=partial):
            handle = G.create_witness(td, "reservation")
            self.assertGreater(len(calls), 1)
            self.assertEqual(G.observe_witness(td, handle.binding()).state, "live")
            G.close_witness(handle)


class IdentityBoundaryRegressionTest(unittest.TestCase):
    def test_missing_namespace_coordinates_and_capture_race_refuse(self):
        with mock.patch.object(G.os, "stat", side_effect=PermissionError("fixture")):
            with self.assertRaises(G.IdentityCaptureError): G.capture_local_identity()
        original = G.Path.read_text
        def missing(path, *args, **kwargs):
            text = original(path, *args, **kwargs)
            return "\n".join(x for x in text.splitlines() if not x.startswith("NSpid:")) if str(path)=="/proc/self/status" else text
        with mock.patch.object(G.Path, "read_text", missing):
            with self.assertRaises(G.IdentityCaptureError): G.capture_local_identity()
        with mock.patch.object(G, "_starttime", side_effect=["1", "2"]):
            with self.assertRaises(G.IdentityCaptureError): G.capture_local_identity()

    def test_replaced_during_observation_and_fifo_are_unknown(self):
        with tempfile.TemporaryDirectory() as td:
            h=G.create_witness(td,"reservation"); binding=h.binding(); real=G.fcntl.flock
            def replaced(fd, op):
                if op == G.fcntl.LOCK_SH | G.fcntl.LOCK_NB:
                    h.path.unlink(); h.path.write_text("successor")
                return real(fd,op)
            with mock.patch.object(G.fcntl,"flock",side_effect=replaced):
                self.assertEqual(G.observe_witness(td,binding).state,"unknown")
            G.close_witness(h);self.assertEqual(h.path.read_text(),"successor")
            h.path.unlink(); os.mkfifo(h.path)
            self.assertEqual(G.observe_witness(td,binding).state,"unknown")

    def test_fd_loss_reuse_does_not_close_successor(self):
        with tempfile.TemporaryDirectory() as td:
            h=G.create_witness(td,"claimant");fd=h.fd;os.close(fd)
            successor=os.open(Path(td)/"successor",os.O_CREAT|os.O_RDWR,0o600)
            self.assertEqual(successor,fd)
            self.assertFalse(G.retained_witness_is_held(h))
            G.close_witness(h);os.fstat(successor);os.close(successor)
            self.assertTrue(h.path.exists())

    def test_payload_modified_in_place_is_not_deleted_on_close(self):
        with tempfile.TemporaryDirectory() as td:
            h=G.create_witness(td,"claimant");h.path.write_text("changed")
            G.close_witness(h);self.assertEqual(h.path.read_text(),"changed")


class OtherHostWitnessTest(unittest.TestCase):
    """One NAS file carries another `st_dev` on every host; only its lock tells who is alive."""

    def setUp(self):
        temporary = tempfile.TemporaryDirectory(); self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)

    def witness(self, *, held=False, same_host=False, device=1, **recorded):
        """A witness another machine recorded: its holder is gone unless `held`."""
        identity = G.capture_local_identity()
        if recorded:
            identity.update(recorded)
        elif not same_host:
            identity.update(boot_host="0" * 32 + ":other-host", boot_id="00000000-0000-4000-8000-000000000000")
        handle = G.create_witness(self.root, "claimant", identity)
        if held:
            self.addCleanup(G.close_witness, handle)
        else:
            os.close(handle.fd); handle._closed = True
        return {**handle.binding(), "device": handle.device + device}

    def mounted(self, kind="nfs", options="rw,vers=3,local_lock=none,addr=192.0.2.1"):
        """This host's own mount table, with the fixture folder's row shown as `kind`."""
        device, real = os.stat(self.root).st_dev, Path.read_text
        table = (f"1 0 0:99999 / / rw - ext4 /dev/x rw\n"
                 f"2 1 {os.major(device)}:{os.minor(device)} / /shared rw shared:1 - {kind} nas:/data {options}\n")
        return mock.patch.object(G.Path, "read_text", lambda path, *a, **k:
                                 table if str(path) == "/proc/self/mountinfo" else real(path, *a, **k))

    def verdict(self, binding):
        proof = G.prove_witness_unheld(self.root, binding)
        return proof.state, proof.reason

    def test_a_dead_holder_is_proven_gone_from_another_host(self):
        binding = self.witness()
        for kind in ("nfs", "nfs4"):
            with self.subTest(kind), self.mounted(kind):
                self.assertEqual(self.verdict(binding), ("unheld", "exclusive-lock-acquired"))

    def test_a_live_holder_is_live_from_another_host(self):
        binding = self.witness(held=True)
        with self.mounted():
            self.assertEqual(G.observe_witness(self.root, binding).state, "live")
            self.assertEqual(self.verdict(binding), ("live", "exact-witness-lock-held"))

    def test_another_file_or_other_content_stays_occupied(self):
        binding = self.witness()
        path = self.root / binding["relative_path"]
        with self.mounted():
            self.assertEqual(self.verdict({**binding, "inode": binding["inode"] + 1}),
                             ("unknown", "witness-binding-mismatch"))
            self.assertEqual(self.verdict({**binding, "nonce": "0" * 32}), ("unknown", "witness-payload-mismatch"))
            path.write_text("other content")
            self.assertEqual(self.verdict(binding), ("unknown", "witness-binding-mismatch"))

    def test_a_lock_that_stays_on_one_host_proves_nothing_about_another(self):
        # Hosts number their mounts alike by chance, so an equal device proves nothing either.
        for device in (0, 1):
            binding = self.witness(device=device)
            for kind, options in (("nfs", "rw,vers=3,local_lock=flock"), ("nfs", "rw,vers=3,local_lock=all"),
                                  ("nfs", "rw,vers=3"), ("ext4", "rw"), ("cifs", "rw")):
                with self.subTest(device=device, kind=kind, options=options), self.mounted(kind, options):
                    self.assertEqual(self.verdict(binding), ("unknown", "witness-lock-not-shared"))
            real = Path.read_text
            def unread(path, *args, **kwargs):
                if str(path) == "/proc/self/mountinfo": raise PermissionError("fixture")
                return real(path, *args, **kwargs)
            with mock.patch.object(G.Path, "read_text", unread):
                self.assertEqual(self.verdict(binding), ("unknown", "witness-lock-not-shared"))

    def test_the_recording_host_and_an_unnamed_host_still_compare_the_device(self):
        own = self.witness(same_host=True)
        with self.mounted():
            self.assertEqual(self.verdict(own), ("unknown", "witness-binding-mismatch"))
            other = self.witness()
            with mock.patch("resource_run_registry.boot_identity", return_value={}):
                self.assertEqual(self.verdict(other), ("unknown", "witness-binding-mismatch"))
            # A record without a boot id is not known to be another machine's.
            unbooted = self.witness(boot_host="0" * 32 + ":other-host", boot_id=None)
            self.assertEqual(self.verdict(unbooted), ("unknown", "witness-binding-mismatch"))
        # At home a local disk is as good as ever: no mount question is asked.
        self.assertEqual(self.verdict(self.witness(same_host=True, device=0)), ("unheld", "exclusive-lock-acquired"))

    def test_a_renamed_and_rebooted_host_is_still_the_same_machine(self):
        machine, _, name = G.capture_local_identity()["boot_host"].partition(":")
        reboot = {"boot_id": "00000000-0000-4000-8000-000000000000"}
        renamed = {**reboot, "boot_host": f"{machine}:{name}-before"}
        with self.mounted("ext4", "rw"):
            self.assertEqual(self.verdict(self.witness(device=0, **renamed)), ("unheld", "exclusive-lock-acquired"))
            # The same host name on another machine is another machine.
            self.assertEqual(self.verdict(self.witness(device=0, **reboot, boot_host=f"{'0' * 32}:{name}")),
                             ("unknown", "witness-lock-not-shared"))
        with self.mounted():
            self.assertEqual(self.verdict(self.witness(device=1, **renamed)), ("unknown", "witness-binding-mismatch"))
            self.assertEqual(self.verdict(self.witness(device=1, **reboot, boot_host=f"{'0' * 32}:{name}")),
                             ("unheld", "exclusive-lock-acquired"))


if __name__ == "__main__":
    unittest.main()
