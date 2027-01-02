"""Checks for the cross-host inventory and detached run surface.

The local host mode runs everything in-process, so the whole lifecycle —
launch, log, exit code, listing — is exercised without a network.
"""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])

import contextlib
import importlib.util
import io
import datetime
import fcntl
import hashlib
import json
import os
import signal
import selectors
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parent
TOOL = ROOT / "compute-hosts.py"
sys.path.insert(0, str(ROOT.parent / "tools"))
from fixture_processes import unique_attempt_id  # noqa: E402


def controlled_proc_root(root, processes, parent_name="probe-fixture-root"):
    """Keep live fixture PID data while placing ancestry behind a test root.

    `parent_name` names that root (for example `sshd-session`, a live connection).
    """
    proc_root = root / "proc"
    proc_root.mkdir()
    fixture_parent_pid = 2_000_000_000
    while (Path("/proc") / str(fixture_parent_pid)).exists():
        fixture_parent_pid -= 1

    parent = proc_root / str(fixture_parent_pid)
    parent.mkdir()
    parent_fields = ["S", "0", str(os.getpgrp())] + ["0"] * 17
    parent_fields[19] = "1"
    (parent / "stat").write_text(
        f"{fixture_parent_pid} ({parent_name}) {' '.join(parent_fields)}\n",
        encoding="utf-8",
    )
    uid = os.geteuid()
    (parent / "status").write_text(
        f"Name:\t{parent_name}\nUid:\t{uid}\t{uid}\t{uid}\t{uid}\n",
        encoding="utf-8",
    )
    (parent / "environ").write_bytes(b"")
    (parent / "cmdline").write_bytes(b"")
    (parent / "comm").write_text(parent_name + "\n", encoding="utf-8")

    fixture_pids = {str(process.pid) for process in processes}
    for process in processes:
        live = Path("/proc") / str(process.pid)
        raw_stat = (live / "stat").read_text(encoding="utf-8")
        prefix, suffix = raw_stat.rsplit(")", 1)
        fields = suffix.split()
        # A fixture's own fixture parent stays its parent; any other parent is fenced.
        if fields[1] not in fixture_pids:
            fields[1] = str(fixture_parent_pid)
        fixture = proc_root / str(process.pid)
        fixture.mkdir()
        (fixture / "stat").write_text(
            prefix + ") " + " ".join(fields) + "\n", encoding="utf-8")
        for name in ("status", "environ", "cmdline", "comm"):
            (fixture / name).symlink_to(live / name)
        with contextlib.suppress(OSError):
            (fixture / "exe").symlink_to(os.readlink(live / "exe"))
    return proc_root


def proc_net_endpoint(address, port):
    import socket
    return "%08X:%04X" % (int.from_bytes(socket.inet_aton(address), "little"), port)


def write_ssh_client(proc_root, environ, client, server, *, pid=4321, inode=9101,
                     control_master=False):
    """A local `ssh` client in a synthetic procfs: one established TCP socket.

    `control_master` gives it the Unix listener an OpenSSH ControlMaster holds.
    """
    entry = proc_root / str(pid)
    (entry / "fd").mkdir(parents=True)
    (proc_root / "net").mkdir(exist_ok=True)
    fields = ["S", "1", str(pid), str(pid), "0", "-1"] + ["0"] * 13 + ["777"]
    (entry / "stat").write_text("%d (ssh) %s\n" % (pid, " ".join(fields)), encoding="ascii")
    uid = os.geteuid()
    (entry / "status").write_text("Name:\tssh\nUid:\t%d\t%d\t%d\t%d\n" % ((uid,) * 4),
                                  encoding="ascii")
    (entry / "comm").write_text("ssh\n", encoding="ascii")
    (entry / "cmdline").write_bytes(b"ssh\0gpu-host\0")
    (entry / "environ").write_bytes(b"\0".join(
        ("%s=%s" % item).encode() for item in environ.items()) + b"\0")
    (entry / "fd" / "3").symlink_to("socket:[%d]" % inode)
    (proc_root / "net" / "tcp").write_text(
        "  sl  local_address rem_address   st tx_queue rx_queue tr tm->when retrnsmt"
        "   uid  timeout inode\n"
        "   0: %s %s 01 00000000:00000000 00:00000000 00000000  %d        0 %d\n"
        % (proc_net_endpoint(*client), proc_net_endpoint(*server), uid, inode),
        encoding="ascii")
    unix = "Num       RefCount Protocol Flags    Type St Inode Path\n"
    if control_master:
        (entry / "fd" / "4").symlink_to("socket:[%d]" % (inode + 1))
        unix += "0000000000000000: 00000002 00000000 00010000 0001 01 %d /tmp/cm\n" % (inode + 1)
    (proc_root / "net" / "unix").write_text(unix, encoding="ascii")


def write_proc_process(proc_root, pid, comm, *, parent=1, environ=None, fds=(), children=()):
    """One process of this user in a synthetic procfs; `fds` are readlink targets from fd 0."""
    entry = proc_root / str(pid)
    (entry / "fd").mkdir(parents=True)
    fields = ["S", str(parent), str(pid), str(pid), "0", "-1"] + ["0"] * 13 + [str(700 + pid % 97)]
    (entry / "stat").write_text("%d (%s) %s\n" % (pid, comm, " ".join(fields)), encoding="ascii")
    uid = os.geteuid()
    (entry / "status").write_text("Name:\t%s\nUid:\t%d\t%d\t%d\t%d\n" % ((comm,) + (uid,) * 4),
                                  encoding="ascii")
    (entry / "comm").write_text(comm + "\n", encoding="ascii")
    (entry / "cmdline").write_bytes(comm.encode() + b"\0")
    (entry / "environ").write_bytes(b"\0".join(
        ("%s=%s" % item).encode() for item in (environ or {}).items()) + b"\0")
    for number, target in enumerate(fds):
        (entry / "fd" / str(number)).symlink_to(target)
    if children:
        task = entry / "task" / str(pid)
        task.mkdir(parents=True)
        (task / "children").write_text(" ".join(map(str, children)) + " ", encoding="ascii")


def write_proc_net(proc_root, tcp=(), unix=()):
    """`tcp` rows are (client, server, inode); `unix` rows are (inode, listening)."""
    (proc_root / "net").mkdir(parents=True, exist_ok=True)
    uid = os.geteuid()
    (proc_root / "net" / "tcp").write_text(
        "  sl  local_address rem_address   st tx_queue rx_queue tr tm->when retrnsmt"
        "   uid  timeout inode\n" + "".join(
            "   0: %s %s 01 00000000:00000000 00:00000000 00000000  %d        0 %d\n"
            % (proc_net_endpoint(*client), proc_net_endpoint(*server), uid, inode)
            for client, server, inode in tcp), encoding="ascii")
    (proc_root / "net" / "unix").write_text(
        "Num       RefCount Protocol Flags    Type St Inode Path\n" + "".join(
            "0000000000000000: 00000002 00000000 %s 0001 %s %d\n"
            % ("00010000" if listening else "00000000", "01" if listening else "03", inode)
            for inode, listening in unix), encoding="ascii")


def write_ssh_proxy_client(proc_root, ssh_environ, proxy_environ, client, server, *,
                           ssh_pid=4321, proxy_pid=4322, inode=9101, control_master=False,
                           proxy_uid=None, proxy_parent=None,
                           proxy_argv=(b"/usr/bin/sss_ssh_knownhostsproxy", b"-p", b"1689",
                                       b"gpu-host")):
    """An `ssh` client whose ProxyCommand child holds the TCP transport.

    The ssh keeps only pipes; its direct child (by default the
    `sss_ssh_knownhostsproxy` a host-wide `ProxyCommand` starts) holds the one
    established socket. `proxy_parent` rewrites the child's stat parent and
    `proxy_uid` its owner; `control_master` gives the ssh a Unix listener.
    """
    write_ssh_client(proc_root, ssh_environ, client, server, pid=ssh_pid, inode=inode,
                     control_master=control_master)
    (proc_root / str(ssh_pid) / "fd" / "3").unlink()
    (proc_root / str(ssh_pid) / "fd" / "3").symlink_to("pipe:[%d]" % (inode + 10))
    task = proc_root / str(ssh_pid) / "task" / str(ssh_pid)
    task.mkdir(parents=True)
    (task / "children").write_text("%d " % proxy_pid, encoding="ascii")
    entry = proc_root / str(proxy_pid)
    (entry / "fd").mkdir(parents=True)
    parent = ssh_pid if proxy_parent is None else proxy_parent
    fields = ["S", str(parent), str(ssh_pid), str(ssh_pid), "0", "-1"] + ["0"] * 13 + ["778"]
    comm = os.path.basename(proxy_argv[0].decode())[:15]
    (entry / "stat").write_text("%d (%s) %s\n" % (proxy_pid, comm, " ".join(fields)),
                                encoding="ascii")
    uid = os.geteuid() if proxy_uid is None else proxy_uid
    (entry / "status").write_text("Name:\t%s\nUid:\t%d\t%d\t%d\t%d\n" % ((comm,) + (uid,) * 4),
                                  encoding="ascii")
    (entry / "comm").write_text(comm + "\n", encoding="ascii")
    (entry / "cmdline").write_bytes(b"\0".join(proxy_argv) + b"\0")
    (entry / "environ").write_bytes(b"\0".join(
        ("%s=%s" % item).encode() for item in proxy_environ.items()) + b"\0")
    (entry / "fd" / "0").symlink_to("pipe:[%d]" % (inode + 11))
    (entry / "fd" / "3").symlink_to("socket:[%d]" % inode)


def terminate_and_reap(process, timeout=2):
    if process.poll() is None:
        try:
            process.terminate()
        except ProcessLookupError:
            pass
    try:
        process.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        try:
            process.kill()
        except ProcessLookupError:
            pass
        process.wait(timeout=timeout)
    if process.stdout is not None:
        process.stdout.close()


def load_module():
    spec = importlib.util.spec_from_file_location("compute_hosts", TOOL)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def install_fake_tmux(fakebin, *, stale_environment=None):
    fakebin.mkdir(parents=True, exist_ok=True)
    tmux = fakebin / "tmux"
    lines = ["#!/bin/sh"]
    for key, value in (stale_environment or {}).items():
        lines.append(f"export {key}={shlex.quote(value)}")
    lines.extend([
        'if [ "$1" = "-f" ]; then shift 2; fi',
        'if [ "$1" = "-L" ]; then shift 2; fi',
        'if [ "$1" = "start-server" ]; then exit 0; fi',
        '[ "$1" = "new-session" ] || exit 1',
        "shift",
        "cwd=/",
        'while [ "$#" -gt 0 ]; do',
        '  case "$1" in',
        '    -d) shift ;;',
        '    -s) run_id=$2; shift 2 ;;',
        '    -c) cwd=$2; shift 2 ;;',
        '    -e) echo "tmux: unknown option -- e" >&2; exit 1 ;;',
        '    *) command=$1; break ;;',
        "  esac",
        "done",
        'cd "$cwd" || exit 1',
        'exec /bin/sh -c "$command"',
    ])
    tmux.write_text("\n".join(lines) + "\n", encoding="utf-8")
    tmux.chmod(0o755)
    return tmux


class ComputeRunLauncherIdentityTest(unittest.TestCase):
    def test_registered_empty_codex_uses_parent_for_payload_lease_provenance_and_notify(self):
        module = load_module()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            jobs = root / "dispatch" / "jobs.log"
            jobs.parent.mkdir(parents=True)
            attempt = "att-compute-owner"
            route_id = "rt-compute-owner"
            metadata = ",".join(("attempt_id=" + attempt, "worker_type=owner",
                "dispatch_depth=1", "owner_route_id=" + route_id,
                "owner_route_hash=sha256:compute-owner", "parent_sid=route-parent"))
            jobs.write_text("\t".join(("2099-01-01T00:00:00Z", "done", "/work", "/work",
                                      "owner", metadata)) + "\n", encoding="utf-8")
            route_state = root / "route-chains"
            parent_ledger = route_state / "claude" / "route-parent.jsonl"
            parent_ledger.parent.mkdir(parents=True)
            parent_ledger.write_text('{"event":"compose","sid":"route-parent"}\n', encoding="utf-8")
            run_root = root / "runs"
            observation = {"reachable": True, "gpus": [{"index": 0, "uuid": "GPU-zero",
                "name": "NVIDIA Test GPU", "utilization_gpu_pct": 0,
                "memory_used_mib": 0, "memory_total_mib": 24000, "processes": [],
                "reservations": []}]}
            receipt = {"gpus": "0", "gpu_lease": {"token": "remote-lease"}}
            remote = mock.Mock(return_value=SimpleNamespace(
                returncode=0, stdout=json.dumps(receipt) + "\n", stderr=""))
            args = SimpleNamespace(host="here", command=["python", "-c", "pass"],
                name="resolver-fixture", cwd=None, env=None, gpus=None, share=False,
                dry_run=False, json=True)
            with mock.patch.dict(os.environ, {
                    "AGENT_HOME": str(ROOT), "AGENT_DISPATCH_JOBS": str(jobs),
                    "AGENT_DISPATCH_ATTEMPT_ID": attempt, "AGENT_DISPATCH_DEPTH": "1",
                    "AGENT_DISPATCH_CALLER_HARNESS": "codex", "CODEX_THREAD_ID": "",
                    "CLAUDE_CODE_SESSION_ID": "inherited-worker-session",
                    "XDG_STATE_HOME": str(root / "state-home"),
                    "FLEET_ROUTE_CHAIN_DIR": str(route_state)}, clear=False), \
                 mock.patch.object(module, "load_config", return_value={"run_root": run_root}), \
                 mock.patch.object(module, "_select", return_value=[("here", {"ssh_host": "gpu.invalid"})]), \
                 mock.patch.object(module, "_run_gpu_observation", return_value=observation), \
                 mock.patch.object(module, "_launcher_provenance", return_value={
                     "AGENT_HOME": str(ROOT), "AGENT_DISPATCH_ATTEMPT_ID": attempt}), \
                 mock.patch.object(module, "_launcher_route", return_value={"route_id": route_id}), \
                 mock.patch.object(module, "remote", remote), \
                 mock.patch.object(module, "_spawn_completion_watch", return_value=False), \
                 mock.patch("sys.stdout"):
                self.assertEqual(module.cmd_run(args), 0)

            self.assertEqual(remote.call_args.args[1], "python3 -")
            script = remote.call_args.kwargs["input"]
            self.assertIn("export CLAUDE_CODE_SESSION_ID=route-parent", script)
            self.assertIn("'owner': {'kind': 'session', 'harness': 'claude', 'id': 'route-parent'", script)
            run_dirs = list(run_root.iterdir())
            self.assertEqual(len(run_dirs), 1)
            recorded = json.loads((run_dirs[0] / "meta.json").read_text(encoding="utf-8"))
            self.assertEqual(recorded["provenance"]["session"],
                             {"harness": "claude", "id": "route-parent"})
            self.assertEqual(recorded["provenance"]["notify"],
                             {"harness": "claude", "id": "route-parent"})

    def test_resource_parent_launch_keeps_payload_provenance_and_share_contract(self):
        import gpu_leases

        module = load_module()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            run_root = root / "runs"
            route_file = root / "route.json"
            route_file.write_text("{}\n", encoding="utf-8")
            registry = root / "resource-runs.json"
            registry.write_text("{}\n", encoding="utf-8")
            route_id, route_hash = "rt-resource-parent", "sha256:resource-parent"
            route = {"route_id": route_id, "route_hash": route_hash,
                     "route_file": str(route_file)}
            parent_contract = {"route_id": route_id, "route_file": str(route_file),
                               "route_hash": route_hash, "run_id": "parent-run",
                               "node": "full-run"}
            parent = {"run_id": "parent-run", "registry": str(registry),
                      "route_id": route_id, "route_file": str(route_file),
                      "route_hash": route_hash, "contract": parent_contract}
            payload_home = str(root / "payload-home")
            provenance = {"AGENT_HOME": str(root / "agent-home"),
                          "AGENT_DISPATCH_ATTEMPT_ID": "att-parent"}
            args = SimpleNamespace(host="here", command=["python", "-c", "pass"],
                name="resource-child", cwd=None, env=None, gpus=None, share=True,
                dry_run=False, json=True)
            receipt = {"gpus": "", "gpu_lease": None,
                       "tmux_transport": {"kind": "nohup-v1"}}
            remote = mock.Mock(return_value=SimpleNamespace(
                returncode=0, stdout=json.dumps(receipt) + "\n", stderr=""))
            with mock.patch.object(module, "load_config", return_value={
                    "run_root": run_root, "hosts": {}}), \
                 mock.patch.object(module, "_refuse_namespace_self"), \
                 mock.patch.object(module, "_select", return_value=[
                     ("here", {"ssh_host": "local"})]), \
                 mock.patch.object(module, "_run_gpu_observation", return_value={
                     "reachable": True, "gpus": []}), \
                 mock.patch.object(module, "_launcher_provenance", return_value=provenance), \
                 mock.patch.object(module, "_launcher_session_owner", return_value=None), \
                 mock.patch.object(module, "_launcher_route", return_value=route), \
                 mock.patch.object(module, "_resource_parent", return_value=parent), \
                 mock.patch.object(module, "_select_payload_agent_home", return_value=(
                     payload_home, "published", "fixture")), \
                 mock.patch.object(module, "remote", remote), \
                 mock.patch.object(module, "_spawn_completion_watch", return_value=False), \
                 mock.patch.object(gpu_leases, "launcher_session_environment",
                                   return_value={}), \
                 mock.patch.object(gpu_leases, "serialized_compute_source",
                                   return_value="# synthetic compute source\n"), \
                 mock.patch.object(gpu_leases, "serialized_payload_source",
                                   return_value="# synthetic payload source\n"), \
                 mock.patch("sys.stdout", new=io.StringIO()):
                self.assertEqual(module.cmd_run(args), 0)

            (run_dir,) = list(run_root.iterdir())
            meta = json.loads((run_dir / "meta.json").read_text(encoding="utf-8"))
            self.assertEqual(meta["provenance"]["resource"], parent)
            self.assertEqual(meta["provenance"]["payload_agent_home"], payload_home)
            self.assertEqual(meta["provenance"]["agent_home_status"], "published")
            self.assertTrue(meta["execution_contract"]["share"])
            self.assertEqual(meta["execution_contract"]["resource_parent"], parent_contract)
            launch_script = remote.call_args.kwargs["input"]
            self.assertIn("'HEARTING_RESOURCE_RUN_ID': 'parent-run'", launch_script)


class SSHNamespacePrefixTest(unittest.TestCase):
    HOST = {"ssh_host": "example.invalid", "ssh_port": 1689, "ssh_user": "operator"}
    NORMAL = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8",
              "-p", "1689", "operator@example.invalid"]

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        (self.home / ".ssh").mkdir()
        self.config = self.home / ".ssh" / "config"
        self.config.write_text("Host example.invalid\n  User operator\n")
        self.module = load_module()
        self.paths = {
            "/etc/ssh/ssh_config": mock.Mock(),
            "/proc/sys/kernel/overflowuid": mock.Mock(),
            "/proc/self/uid_map": mock.Mock(),
        }
        self.paths["/etc/ssh/ssh_config"].stat.return_value.st_uid = 65534
        self.paths["/proc/sys/kernel/overflowuid"].read_text.return_value = "65534\n"
        self.paths["/proc/self/uid_map"].read_text.return_value = "1002 0 1\n"
        patch = mock.patch.object(self.module, "Path", side_effect=self.paths.__getitem__)
        self.path = patch.start()
        self.addCleanup(patch.stop)
        self.path.home.return_value = self.home
        uid = mock.patch.object(self.module.os, "getuid", return_value=1002)
        uid.start()
        self.addCleanup(uid.stop)

    def test_normal_root_owned_config_keeps_identical_argv_bytes(self):
        self.paths["/etc/ssh/ssh_config"].stat.return_value.st_uid = 0
        actual = self.module.ssh_prefix(self.HOST)
        self.assertEqual(b"\0".join(word.encode() for word in actual),
                         b"\0".join(word.encode() for word in self.NORMAL))
        self.paths["/proc/sys/kernel/overflowuid"].read_text.assert_not_called()

    def test_unmapped_system_owner_uses_user_config_and_disables_key_updates(self):
        for uid_map in ("1002 0 1\n", "0 1002 1\n"):
            with self.subTest(uid_map=uid_map):
                self.paths["/proc/self/uid_map"].read_text.return_value = uid_map
                actual = self.module.ssh_prefix(self.HOST)
                self.assertEqual(actual, self.NORMAL[:5] + [
                    "-F", str(self.config), "-o", "UpdateHostKeys=no"] + self.NORMAL[5:])
                self.assertNotIn("StrictHostKeyChecking=no", actual)
        self.assertEqual(self.config.read_text(), "Host example.invalid\n  User operator\n")

    def test_missing_user_config_uses_dev_null_without_creating_files(self):
        home = self.home / "absent"
        self.path.home.return_value = home
        self.assertEqual(self.module.ssh_prefix(self.HOST), self.NORMAL[:5] + [
            "-F", "/dev/null", "-o", "UpdateHostKeys=no"] + self.NORMAL[5:])
        self.assertFalse(home.exists())

    def test_real_mapped_overflow_owner_keeps_normal_ownership_checks(self):
        for uid_map in ("0 0 4294967295\n", "1002 0 1\n65534 65534 1\n"):
            with self.subTest(uid_map=uid_map):
                self.paths["/proc/self/uid_map"].read_text.return_value = uid_map
                self.assertEqual(self.module.ssh_prefix(self.HOST), self.NORMAL)

    def test_other_or_current_owner_does_not_trigger_namespace_options(self):
        for owner in (1002, 123, 65535):
            with self.subTest(owner=owner):
                self.paths["/etc/ssh/ssh_config"].stat.return_value.st_uid = owner
                self.assertEqual(self.module.ssh_prefix(self.HOST), self.NORMAL)

    def test_kernel_overflow_uid_is_read_instead_of_hardcoded(self):
        self.paths["/etc/ssh/ssh_config"].stat.return_value.st_uid = 65535
        self.paths["/proc/sys/kernel/overflowuid"].read_text.return_value = "65535\n"
        actual = self.module.ssh_prefix(self.HOST)
        self.assertIn("-F", actual)
        self.assertIn("UpdateHostKeys=no", actual)

    def test_unreadable_or_malformed_namespace_evidence_preserves_argv(self):
        for path in self.paths.values():
            with self.subTest(path=path):
                method = path.stat if path is self.paths["/etc/ssh/ssh_config"] else path.read_text
                method.side_effect = OSError("fixture denied")
                self.assertEqual(self.module.ssh_prefix(self.HOST), self.NORMAL)
                method.side_effect = None
        for overflow in ("invalid", "0", "-1"):
            with self.subTest(overflow=overflow):
                self.paths["/proc/sys/kernel/overflowuid"].read_text.return_value = overflow
                self.assertEqual(self.module.ssh_prefix(self.HOST), self.NORMAL)
        self.paths["/proc/sys/kernel/overflowuid"].read_text.return_value = "65534\n"
        for mapping in ("", "invalid", "0 0", "0 0 0", "-1 0 1", "0 -1 1"):
            with self.subTest(mapping=mapping):
                self.paths["/proc/self/uid_map"].read_text.return_value = mapping
                self.assertEqual(self.module.ssh_prefix(self.HOST), self.NORMAL)

    def test_local_host_never_probes_ssh_configuration(self):
        self.assertEqual(self.module.ssh_prefix({"ssh_host": "local"}), [])
        self.path.assert_not_called()


class ProbeObservationTest(unittest.TestCase):
    def test_json_snapshot_preserves_probe_failure_without_failing_the_consumer(self):
        module = load_module()
        host = {"ssh_host": "local"}
        config = {"run_root": Path("/unused"), "hosts": {"here": host}}
        output, warning = io.StringIO(), io.StringIO()
        with mock.patch.object(module, "load_config", return_value=config), \
             mock.patch.object(module, "_load_claims", return_value=[]), \
             mock.patch.object(module, "collect_ssh_session_bridges", return_value=[]), \
             mock.patch.object(module, "remote", return_value=subprocess.CompletedProcess(
                 [], 1, "", "GPU query unavailable")), \
             mock.patch("sys.stdout", output), mock.patch("sys.stderr", warning):
            code = module.cmd_probe(SimpleNamespace(hosts=["here"], json=True))
        self.assertEqual(code, 0)
        row, = json.loads(output.getvalue())
        self.assertFalse(row["reachable"])
        self.assertEqual(row["gpus"], [])
        self.assertIn("GPU query unavailable", row["detail"])
        self.assertIn("observation unavailable", warning.getvalue())

    def test_human_probe_and_invalid_selection_still_fail(self):
        module = load_module()
        config = {"run_root": Path("/unused"), "hosts": {"here": {"ssh_host": "local"}}}
        with mock.patch.object(module, "load_config", return_value=config), \
             mock.patch.object(module, "_probe_selected", return_value=[
                 {"host": "here", "reachable": False, "gpus": [], "detail": "unavailable"}]), \
             mock.patch("sys.stdout", io.StringIO()):
            self.assertEqual(module.cmd_probe(SimpleNamespace(hosts=["here"], json=False)), 1)
            with self.assertRaises(module.ConfigError):
                module.cmd_probe(SimpleNamespace(hosts=["unknown"], json=True))

    def test_transport_exception_returns_an_unavailable_sample(self):
        module = load_module()
        for error in (OSError("transport unavailable"), subprocess.TimeoutExpired("probe", 1)):
            with self.subTest(error=type(error).__name__), \
                 mock.patch.object(module, "remote", side_effect=error):
                row = module.probe_host("gpu", {"ssh_host": "local"}, ssh_session_bridges=[])
            self.assertFalse(row["reachable"])
            self.assertEqual(row["gpus"], [])
            self.assertTrue(row["detail"])


class RunGPUObservationTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.run_root = Path(self.tmp.name) / "runs"
        self.module = load_module()
        self.host = {"ssh_host": "local"}
        self.config = {"run_root": self.run_root, "hosts": {"here": self.host}}

    def session_receipt(self, values):
        import gpu_leases
        args = SimpleNamespace(host="here", command=["true"], name="identity",
                               cwd=None, env=None, gpus=None, dry_run=False, json=True)
        output = io.StringIO()
        with mock.patch.dict(os.environ, values, clear=True), \
                mock.patch.object(gpu_leases, "state_path", return_value=self.run_root.parent / "gpu-leases.json"), \
                mock.patch.object(self.module, "load_config", return_value=self.config), \
                mock.patch.object(self.module, "_run_gpu_observation", return_value={}), \
                mock.patch.object(self.module, "remote", return_value=subprocess.CompletedProcess(
                    [], 0, '{"gpus": null}', "")) as launch, \
                mock.patch.object(self.module, "_launcher_provenance", return_value={}), \
                mock.patch.object(self.module, "_launcher_route", return_value=None), \
                mock.patch.object(self.module, "_spawn_completion_watch", return_value=False), \
                mock.patch("sys.stdout", output):
            self.assertEqual(self.module.cmd_run(args), 0)
        receipt = json.loads(output.getvalue())
        meta = json.loads((self.run_root / receipt["run_id"] / "meta.json").read_text())
        self.assertEqual(meta["provenance"]["session"], receipt["provenance"]["session"])
        return receipt["provenance"]["session"], launch.call_args.kwargs["input"]

    def test_a_run_started_with_an_output_folder_fills_its_public_record_once_it_is_there(self):
        import gpu_leases
        import resource_progress
        base = self.run_root.parent.resolve()
        args = self.module.parse_argv(
            ["run", "here", "--cwd", str(base), "--output-dir", "log/curves", "--json", "--", "true"])
        output, notes = io.StringIO(), io.StringIO()
        with mock.patch.dict(os.environ, {"AGENT_ARTIFACT_ROOT": str(base / "artifacts")}, clear=True), \
                mock.patch.object(gpu_leases, "state_path", return_value=base / "gpu-leases.json"), \
                mock.patch.object(self.module, "load_config", return_value=self.config), \
                mock.patch.object(self.module, "_run_gpu_observation", return_value={}), \
                mock.patch.object(self.module, "remote", return_value=subprocess.CompletedProcess(
                    [], 0, '{"gpus": null}', "")), \
                mock.patch.object(self.module, "_launcher_provenance", return_value={}), \
                mock.patch.object(self.module, "_launcher_route", return_value=None), \
                mock.patch.object(self.module, "_spawn_completion_watch", return_value=False), \
                mock.patch("sys.stdout", output), mock.patch("sys.stderr", notes):
            self.assertEqual(self.module.cmd_run(args), 0)
        self.assertNotIn("--output-dir", notes.getvalue())           # declared: no note about declaring one
        run_dir = self.run_root / json.loads(output.getvalue())["run_id"]
        meta = json.loads((run_dir / "meta.json").read_text())
        folder = base / "log" / "curves"                 # relative to --cwd, and not there yet
        self.assertEqual(meta["output_dir"], str(folder))

        def observe(now):
            with mock.patch.object(resource_progress, "_observation_state_path", return_value=base / "state.json"):
                self.module._observe_compute_experiment(meta, run_dir, now)
            record = resource_progress.read_public_run_record(base / "artifacts", meta["run_id"])
            return record["output_dir_state"], record["output_dir_reason"], record["output_dir"]
        now = time.time()
        self.assertEqual(observe(now), ("unknown", "declared-unresolved", None))
        (folder / "logs").mkdir(parents=True)
        (folder / "logs" / "epochs.jsonl").write_text('{"epoch":1,"split":"valid","losses":{"L_se":-8.0}}\n')
        self.assertEqual(observe(now + 61), ("present", None, str(folder)))

    def test_total_epochs_given_at_start_or_later_reaches_the_public_record(self):
        import gpu_leases
        import resource_progress
        base = self.run_root.parent.resolve()
        folder = base / "curves"
        folder.mkdir()
        (folder / "progress.json").write_text('{"reached_epoch": 45}')
        config = mock.patch.object(self.module, "load_config", return_value=self.config)
        args = self.module.parse_argv(["run", "here", "--cwd", str(base), "--output-dir", "curves",
                                       "--total-epochs", "40", "--json", "--", "python", "train.py", "--epochs", "9"])
        self.assertEqual(args.command, ["python", "train.py", "--epochs", "9"])
        output = io.StringIO()
        with mock.patch.dict(os.environ, {"AGENT_ARTIFACT_ROOT": str(base / "artifacts")}, clear=True), \
                mock.patch.object(gpu_leases, "state_path", return_value=base / "gpu-leases.json"), config, \
                mock.patch.object(self.module, "_run_gpu_observation", return_value={}), \
                mock.patch.object(self.module, "remote", return_value=subprocess.CompletedProcess(
                    [], 0, '{"gpus": null}', "")), \
                mock.patch.object(self.module, "_launcher_provenance", return_value={}), \
                mock.patch.object(self.module, "_launcher_route", return_value=None), \
                mock.patch.object(self.module, "_spawn_completion_watch", return_value=False), \
                mock.patch("sys.stdout", output), mock.patch("sys.stderr", io.StringIO()):
            self.assertEqual(self.module.cmd_run(args), 0)
        run_id = json.loads(output.getvalue())["run_id"]
        run_dir = self.run_root / run_id

        def meta():
            return json.loads((run_dir / "meta.json").read_text())

        def correct(total):
            with mock.patch.object(self.module, "load_config", return_value=self.config), \
                    mock.patch("sys.stdout", io.StringIO()), mock.patch("sys.stderr", io.StringIO()):
                return self.module.main(["total-epochs", run_id, str(total)])
        started = meta()
        self.assertEqual(started["total_epochs"], 40)
        self.assertEqual(correct(50), 0)
        self.assertEqual(meta(), {**started, "total_epochs": 50})
        with mock.patch.object(resource_progress, "_observation_state_path", return_value=base / "state.json"):
            self.module._observe_compute_experiment(meta(), run_dir, time.time())
        record = resource_progress.read_public_run_record(base / "artifacts", run_id)
        self.assertEqual((record["progress"]["reached"], record["progress"]["total"]), (45, 50))
        (run_dir / "exit_code").write_text("0\n")
        before = (run_dir / "meta.json").read_bytes()
        self.assertEqual(correct(60), 2)                      # an ended run's record is compared by hash
        self.assertEqual((run_dir / "meta.json").read_bytes(), before)

    def test_clear_alias_conflict_records_and_exports_the_route_writer_session(self):
        tools = str(ROOT.parent / "tools")
        if tools not in sys.path:
            sys.path.insert(0, tools)
        from fleet import route_chain
        values = {"CLAUDE_CODE_SESSION_ID": "sid-current", "CLAUDE_SESSION_ID": "sid-before-clear"}
        harness, sid = route_chain.writer_identity(values)
        owner, launch = self.session_receipt(values)
        self.assertEqual(owner, {"harness": harness, "id": sid})
        self.assertIn("export CLAUDE_CODE_SESSION_ID=sid-current", launch)
        self.assertNotIn("sid-before-clear", launch)

    def test_launch_without_a_session_keeps_none_and_exports_no_session_id(self):
        owner, launch = self.session_receipt({})
        self.assertIsNone(owner)
        self.assertIn("unset CLAUDE_CODE_SESSION_ID CLAUDE_SESSION_ID", launch)
        for key, _harness in self.module.SESSION_ENV_KEYS:
            self.assertNotIn("export " + key + "=", launch)

    def run_receipt(self, row, *, dry_run=False, json_output=False, cpu=False):
        args = SimpleNamespace(host="here", command=["true"], name="headroom",
                               cwd=None, env=None, gpus="" if cpu else None, dry_run=dry_run,
                               json=json_output)
        output = io.StringIO()
        with mock.patch.object(self.module, "load_config", return_value=self.config), \
                mock.patch.object(self.module, "probe_host", side_effect=row if isinstance(row, Exception)
                                  else None, return_value=row) as probe, \
                mock.patch.object(self.module, "remote", return_value=subprocess.CompletedProcess(
                    [], 0, '{"gpus": "0"}', "")) as launch, \
                mock.patch.object(self.module, "_launcher_provenance", return_value={}), \
                mock.patch.object(self.module, "_launcher_route", return_value=None), \
                mock.patch.object(self.module, "_spawn_completion_watch", return_value=False), \
                mock.patch("sys.stdout", output):
            rc = self.module.cmd_run(args)
        self.assertEqual(rc, 0)
        probe.assert_called_once_with("here", self.host, ssh_session_bridges=[], gpu_memory=not cpu)   # no card is opened for a CPU run
        return output.getvalue(), launch

    def run_failed_launch(self, result, *, run_id="launch-failure", record_error=False):
        import gpu_leases
        args = SimpleNamespace(host="here", command=["true"], name=run_id,
                               cwd=None, env=None, gpus="", dry_run=False, json=True)
        output, warning = io.StringIO(), io.StringIO()
        with mock.patch.object(gpu_leases, "state_path", return_value=self.run_root.parent / "leases.json"), \
             mock.patch.object(self.module, "load_config", return_value=self.config), \
             mock.patch.object(self.module, "_run_id", return_value=run_id), \
             mock.patch.object(self.module, "_run_gpu_observation", return_value={"gpus": []}), \
             mock.patch.object(self.module, "_launcher_provenance", return_value={}), \
             mock.patch.object(self.module, "_launcher_route", return_value=None), \
             mock.patch.object(self.module, "_launcher_session_owner", return_value=None), \
             mock.patch.object(self.module, "remote", return_value=result), \
             mock.patch.object(self.module, "_write_launch_failure",
                               side_effect=OSError("diagnostic disk full") if record_error else None,
                               wraps=None if record_error else self.module._write_launch_failure), \
             mock.patch.object(self.module, "_spawn_completion_watch") as watch, \
             mock.patch("sys.stdout", output), mock.patch("sys.stderr", warning):
            try:
                code = self.module.cmd_run(args)
                error = None
            except self.module.ConfigError as exc:
                code, error = None, exc
        return self.run_root / run_id, code, error, output.getvalue(), warning.getvalue(), watch

    def test_failed_launch_persists_bounded_output_and_only_definitive_status(self):
        run_dir, code, error, _out, warning, watch = self.run_failed_launch(
            subprocess.CompletedProcess([], 2, "remote-stdout", "remote-stderr"))
        self.assertEqual(code, 1)
        self.assertIsNone(error)
        self.assertIn("launch.log", warning)
        log = (run_dir / "launch.log").read_text()
        self.assertIn("remote_exit_code: 2", log)
        self.assertIn("classification: remote-failure", log)
        self.assertIn("remote-stdout", log)
        self.assertIn("remote-stderr", log)
        self.assertEqual((run_dir / "exit_code").read_text(), "125\n")
        self.assertEqual((run_dir / "stop_reason").read_text(), "launch-failed\n")
        state = self.module._run_state(self.config, "launch-failure")
        self.assertEqual((state["state"], state["exit_code"], state["stop_reason"]),
                         ("finished", 125, "launch-failed"))
        watch.assert_not_called()

        uncertain_dir, code, error, _out, _warning, watch = self.run_failed_launch(
            subprocess.CompletedProcess([], 255, "partial-out", "ssh down"),
            run_id="launch-uncertain")
        self.assertEqual(code, 1)
        self.assertIsNone(error)
        self.assertTrue((uncertain_dir / "launch.log").is_file())
        self.assertFalse((uncertain_dir / "exit_code").exists())
        self.assertFalse((uncertain_dir / "stop_reason").exists())
        watch.assert_not_called()

        timeout_dir, code, error, _out, _warning, watch = self.run_failed_launch(
            subprocess.CompletedProcess([], 255, "partial timeout stdout",
                                        "partial timeout stderr\ntimed out"),
            run_id="launch-timeout")
        self.assertEqual(code, 1)
        self.assertIsNone(error)
        timeout_log = (timeout_dir / "launch.log").read_text()
        self.assertIn("classification: timeout", timeout_log)
        self.assertIn("partial timeout stdout", timeout_log)
        self.assertIn("partial timeout stderr", timeout_log)
        self.assertFalse((timeout_dir / "exit_code").exists())
        self.assertFalse((timeout_dir / "stop_reason").exists())
        watch.assert_not_called()

    def test_invalid_receipt_shapes_are_logged_without_terminal_status_or_watch(self):
        for index, receipt in enumerate(("", "not-json", "null", "[]", "{}",
                                         '{"gpus": []}')):
            with self.subTest(receipt=receipt):
                run_dir, code, error, _out, _warning, watch = self.run_failed_launch(
                    subprocess.CompletedProcess([], 0, receipt, ""),
                    run_id="receipt-invalid-%d" % index)
                self.assertIsNone(code)
                self.assertRegex(str(error), "invalid GPU launch receipt")
                self.assertIn("host here", str(error))
                self.assertIn(str(run_dir / "launch.log"), str(error))
                self.assertEqual((run_dir / "launch.log").read_text().splitlines()[1],
                                 "classification: receipt-invalid")
                self.assertFalse((run_dir / "exit_code").exists())
                self.assertFalse((run_dir / "stop_reason").exists())
                watch.assert_not_called()

    def test_remote_timeout_keeps_partial_stdout_and_stderr(self):
        error = subprocess.TimeoutExpired(["ssh"], 2, output=b"partial-out", stderr="partial-err")
        with mock.patch.object(self.module, "ssh_prefix", return_value=["ssh"]), \
             mock.patch.object(self.module.subprocess, "run", side_effect=error):
            result = self.module.remote({"ssh_host": "remote"}, "true", timeout=2)
        self.assertEqual(result.returncode, 255)
        self.assertEqual(result.stdout, "partial-out")
        self.assertIn("partial-err", result.stderr)
        self.assertIn("timed out", result.stderr)

    def test_diagnostic_write_error_keeps_original_launch_failure_visible(self):
        run_dir, code, error, _out, warning, watch = self.run_failed_launch(
            subprocess.CompletedProcess([], 2, "remote-out", "original remote error"),
            run_id="recording-error", record_error=True)
        self.assertEqual(code, 1)
        self.assertIsNone(error)
        self.assertIn("original remote error", warning)
        self.assertIn("diagnostic disk full", warning)
        self.assertIn(str(run_dir / "launch.log"), warning)
        self.assertFalse((run_dir / "launch.log").exists())
        watch.assert_not_called()

    def test_launch_failure_output_is_capped_and_existing_terminal_files_survive(self):
        run_dir = self.run_root / "bounded-launch-failure"
        result = subprocess.CompletedProcess([], 2, "o" * (20 * 1024), "e" * (20 * 1024))
        log = self.module._write_launch_failure(run_dir, result, "remote-failure")
        content = log.read_text()
        self.assertLessEqual(len(content.encode("utf-8")), 33 * 1024)
        self.assertIn("...[truncated]", content)
        self.assertEqual((run_dir / "exit_code").read_text(), "125\n")
        self.assertEqual((run_dir / "stop_reason").read_text(), "launch-failed\n")

        existing = self.run_root / "existing-terminal"
        existing.mkdir(parents=True)
        (existing / "exit_code").write_text("0\n")
        (existing / "stop_reason").write_text("completed\n")
        self.module._write_launch_failure(
            existing, subprocess.CompletedProcess([], 3, "out", "err"), "remote-failure")
        self.assertEqual((existing / "exit_code").read_text(), "0\n")
        self.assertEqual((existing / "stop_reason").read_text(), "completed\n")

        existing_reason = self.run_root / "existing-reason"
        existing_reason.mkdir(parents=True)
        (existing_reason / "stop_reason").write_text("path-namespace-unshare\n")
        self.module._write_launch_failure(
            existing_reason, subprocess.CompletedProcess([], 3, "out", "err"), "remote-failure")
        self.assertFalse((existing_reason / "exit_code").exists())
        self.assertEqual((existing_reason / "stop_reason").read_text(), "path-namespace-unshare\n")

    def test_tail_uses_launch_log_only_when_payload_log_is_missing(self):
        run_id = "tail-launch-log"
        run_dir = self.run_root / run_id
        run_dir.mkdir(parents=True)
        (run_dir / "launch.log").write_text("launch diagnostic\nsecond line\n")
        config = {"run_root": self.run_root, "hosts": {}}
        output, warning = io.StringIO(), io.StringIO()
        with mock.patch.object(self.module, "load_config", return_value=config), \
             mock.patch("sys.stdout", output), mock.patch("sys.stderr", warning):
            self.assertEqual(self.module.cmd_tail(SimpleNamespace(run_id=run_id, lines=10)), 0)
        self.assertEqual(output.getvalue(), "launch diagnostic\nsecond line\n")

        (run_dir / "log").write_text("payload log wins\n")
        output = io.StringIO()
        with mock.patch.object(self.module, "load_config", return_value=config), \
             mock.patch("sys.stdout", output), mock.patch("sys.stderr", warning):
            self.assertEqual(self.module.cmd_tail(SimpleNamespace(run_id=run_id, lines=10)), 0)
        self.assertEqual(output.getvalue(), "payload log wins\n")

        (run_dir / "log").unlink()
        (run_dir / "launch.log").unlink()
        warning = io.StringIO()
        with mock.patch.object(self.module, "load_config", return_value=config), \
             mock.patch("sys.stdout", io.StringIO()), mock.patch("sys.stderr", warning):
            self.assertEqual(self.module.cmd_tail(SimpleNamespace(run_id=run_id, lines=10)), 1)
        self.assertIn("no log yet", warning.getvalue())

    def test_run_receipt_keeps_headroom_and_selected_gpu(self):
        row = {"reachable": True, "observed_at": 1728000000, "gpus": [
            {"index": 0, "name": "idle", "free_mib": 9000, "total_mib": 10000,
             "utilization_gpu_pct": 0, "processes": []},
            {"index": 1, "name": "busy", "free_mib": 24000, "total_mib": 24000,
             "utilization_gpu_pct": 70, "processes": []},
            {"index": 2, "name": "unknown", "free_mib": 24000, "total_mib": 24000,
             "utilization_gpu_pct": None, "processes": []},
            {"index": 3, "name": "allocated", "free_mib": 20000, "total_mib": 24000,
             "utilization_gpu_pct": 0, "processes": [{"pid": 123}]},
        ]}
        text, launch = self.run_receipt(row, json_output=True)
        receipt = json.loads(text)
        observed = receipt["gpu_observation"]
        self.assertEqual(observed["observed_at"], row["observed_at"])
        self.assertEqual(observed["suggested_gpu"], 0)
        self.assertEqual(observed["gpus"][2]["utilization_gpu_pct"], None)
        self.assertEqual(receipt["gpus"], "0")
        self.assertIn("launch_compute", launch.call_args.kwargs["input"])
        meta = json.loads((self.run_root / receipt["run_id"] / "meta.json").read_text())
        self.assertEqual(meta["gpu_observation"], observed)

    def test_dry_run_shows_measurement_without_launch_or_run_state(self):
        row = {"reachable": True, "observed_at": 1728000000, "gpus": [
            {"index": 0, "name": "idle", "free_mib": 5000, "total_mib": 6000,
             "utilization_gpu_pct": 0, "processes": []}]}
        text, launch = self.run_receipt(row, dry_run=True)
        self.assertIn("5000/6000 MiB free, 0% util", text)
        self.assertIn("suggested: gpu0", text)
        self.assertIn("2024-10-04T00:00:00+00:00", text)
        launch.assert_not_called()
        self.assertFalse(self.run_root.exists())

    def test_failed_probe_preserves_explicit_cpu_launch_and_unknown_receipt(self):
        for row in ({"reachable": False, "observed_at": 1728000000,
                     "detail": "timed out", "gpus": []}, OSError("probe unavailable")):
            with self.subTest(row=row):
                text, launch = self.run_receipt(row, cpu=True)
                self.assertIn("started ", text)
                self.assertIn("GPU headroom: unknown", text)
                self.assertNotIn("suggested:", text)
                launch.assert_called_once()

    def test_missing_process_measurement_never_claims_an_idle_gpu(self):
        row = {"reachable": True, "observed_at": 1728000000,
               "process_detail": "compute process query unavailable", "gpus": [
                   {"index": 0, "free_mib": 8000, "utilization_gpu_pct": 0,
                    "processes": []}]}
        text, _ = self.run_receipt(row, json_output=True, cpu=True)
        self.assertIsNone(json.loads(text)["gpu_observation"]["suggested_gpu"])


class ComputeRunQuiescenceTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.module = load_module()
        self.run_id = "fixture-compute-run"
        self.run_dir = self.root / self.run_id
        self.run_dir.mkdir()
        self.identity = {"pid": 12, "starttime": "44", "process_group": 12,
                         "pid_namespace": "pid:[77]", "boot_id": "boot-fixture"}
        output = self.root / "science.json"
        output.write_text('{"result":1}\n')
        output_row = {"path": "science.json", "sha256": self.module.hashlib.sha256(
            output.read_bytes()).hexdigest(), "size": output.stat().st_size, "state": "present"}
        parent_contract = {"artifact_base": str(self.root), "declared_outputs": ["science.json"]}
        contract = {"resource_parent": parent_contract}
        contract_sha = self.module.hashlib.sha256(json.dumps(
            contract, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()
        meta = {"run_id": self.run_id, "host": "fixture",
                "provenance": {"resource": {"contract": parent_contract}},
                "execution_contract": contract, "contract_sha256": contract_sha}
        (self.run_dir / "meta.json").write_text(json.dumps(meta))
        (self.run_dir / "exit_code").write_text("0\n")
        (self.run_dir / "launch-receipt.json").write_text(json.dumps({
            "schema_version": 1, "run_id": self.run_id, "host": "fixture", "identity": self.identity,
            "state": "finished", "exit_code": 0,
        }))
        (self.run_dir / "outputs.json").write_text(json.dumps({
            "schema_version": 1, "run_id": self.run_id, "outputs": [output_row]}))
        self.config = {"run_root": self.root, "hosts": {"fixture": {"ssh_host": "host"}}}
        self.expected = {
            "meta_sha256": self.module.hashlib.sha256((self.run_dir / "meta.json").read_bytes()).hexdigest(),
            "exit_sha256": self.module.hashlib.sha256((self.run_dir / "exit_code").read_bytes()).hexdigest(),
            "receipt_sha256": self.module.hashlib.sha256((self.run_dir / "launch-receipt.json").read_bytes()).hexdigest(),
            "outputs_sha256": self.module.hashlib.sha256((self.run_dir / "outputs.json").read_bytes()).hexdigest(),
            "contract": contract, "provenance": {"contract": parent_contract},
        }

    def observe(self, payload):
        return self.module.observe_run_quiescence(
            self.config, self.run_id, expected=self.expected,
            remote_call=lambda *_args, **_kwargs: subprocess.CompletedProcess(
                [], 0, json.dumps(payload), ""))

    def test_resource_parent_lineage_requires_exact_route_registry_owner_and_node(self):
        jobs = self.root / "jobs.log"
        jobs.write_text("")
        route_file = self.root / "route.json"
        route_file.write_text(json.dumps({"route_id": "rt-parent", "route_hash": "sha256:parent",
            "nodes": [{"id": "full-run", "kind": "resource-runner",
                       "continuation": {"kind": "supervised"}, "outputs": ["science.json"]}]}))
        registry = self.root / "resource-runs.json"
        owner = {"parent_attempt_id": "att-owner", "jobs": str(jobs),
                 "route_id": "rt-parent", "route_hash": "sha256:parent"}
        row = {"run_id": "parent-run", "resource_policy": "supervised-owner",
               "route": str(route_file), "node": "full-run", "jobs": str(jobs),
               "parent_attempt_id": "att-owner", "owner_wait": owner,
               "status": "running", "command": ["compute-hosts", "run"]}
        registry.write_text(json.dumps({"runs": {"parent-run": row}}))
        values = {"HEARTING_RESOURCE_RUN_ID": "parent-run",
                  "HEARTING_RESOURCE_REGISTRY": str(registry)}
        route = {"route_id": "rt-parent", "route_file": str(route_file)}
        parent = self.module._resource_parent(values, route)
        self.assertEqual(parent["contract"]["route_hash"], "sha256:parent")
        owner["parent_attempt_id"] = "att-foreign"
        row["owner_wait"] = owner
        registry.write_text(json.dumps({"runs": {"parent-run": row}}))
        self.assertIsNone(self.module._resource_parent(values, route))

    def test_quiescence_requires_matching_fresh_remote_empty_group(self):
        result = self.observe({"state": "empty", "reason": "observed-empty"})
        self.assertEqual(result["state"], "quiescent")
        self.assertEqual(result["identity"], self.identity)

    def test_live_or_unknown_remote_group_never_proves_quiescence(self):
        self.assertEqual(self.observe({"state": "populated"})["state"], "not-quiescent")
        self.assertEqual(self.observe({"state": "unknown"})["state"], "unknown")

    def test_cancelled_execution_needs_no_exit_or_outputs_but_still_observes_group(self):
        (self.run_dir / "exit_code").unlink()
        (self.run_dir / "outputs.json").unlink()
        self.module._record_stop(self.run_dir)
        for remote_state, expected in (("empty", "quiescent"), ("populated", "not-quiescent"),
                                       ("unknown", "unknown")):
            with self.subTest(remote_state=remote_state):
                call = mock.Mock(return_value=subprocess.CompletedProcess(
                    [], 0, json.dumps({"state": remote_state, "reason": "fixture-group"}), ""))
                result = self.module.observe_run_quiescence(
                    self.config, self.run_id, expected=self.expected,
                    cancelled=True, remote_call=call)
                self.assertEqual(result["state"], expected)
                call.assert_called_once()
                self.assertIn(self.identity["pid_namespace"], call.call_args.args[1])
        self.assertNotEqual(self.observe({"state": "empty"})["state"], "quiescent")

    def test_cancelled_observation_keeps_identity_and_running_receipts_protected(self):
        path = self.run_dir / "launch-receipt.json"
        original = path.read_bytes()
        for change in ({"state": "running"}, {"identity": {}}, {"run_id": "other"}):
            with self.subTest(change=change):
                path.write_text(json.dumps({**json.loads(original), **change}))
                expected = {**self.expected, "receipt_sha256":
                            self.module.hashlib.sha256(path.read_bytes()).hexdigest()}
                call = mock.Mock()
                result = self.module.observe_run_quiescence(
                    self.config, self.run_id, expected=expected, cancelled=True, remote_call=call)
                self.assertEqual(result["state"], "not-quiescent")
                call.assert_not_called()
        path.write_bytes(original + b" ")
        self.assertEqual(self.module.observe_run_quiescence(
            self.config, self.run_id, expected=self.expected, cancelled=True)["reason"],
            "compute-run-evidence-changed")

    def test_changed_exit_bytes_invalidate_the_observation(self):
        (self.run_dir / "exit_code").write_text("1\n")
        result = self.observe({"state": "empty"})
        self.assertEqual(result["reason"], "compute-run-evidence-changed")


class ComputeOutputReceiptTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.artifacts = self.root / "artifacts"
        self.artifacts.mkdir()
        self.run_root = self.root / "compute-runs"
        self.run_id = "fixture-output-run"
        self.run_dir = self.run_root / self.run_id
        self.run_dir.mkdir(parents=True)
        self.module = load_module()
        self.config = {"run_root": self.run_root,
                       "hosts": {"fixture": {"ssh_host": "fixture.invalid"}}}
        self.module.remote = lambda *_args, **_kwargs: subprocess.CompletedProcess(
            [], 0, '{"state":"empty","reason":"fixture-empty-group"}\n', "")
        self.identity = {"pid": 12, "starttime": "44", "process_group": 12,
                         "pid_namespace": "pid:[77]", "boot_id": "boot-fixture"}

    def write_execution(self, declared, files):
        for relative, raw in files.items():
            target = self.artifacts / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(raw)
        parent_contract = {"run_id": "fixture-resource", "route_id": "rt-output-fixture",
                           "route_hash": "sha256:output-fixture",
                           "artifact_base": str(self.artifacts),
                           "declared_outputs": list(declared)}
        provenance = {"run_id": "fixture-resource", "route_id": parent_contract["route_id"],
                      "route_hash": parent_contract["route_hash"],
                      "contract": parent_contract}
        contract = {"resource_parent": parent_contract,
                    "route": {"route_id": parent_contract["route_id"],
                              "route_hash": parent_contract["route_hash"]}}
        canonical = json.dumps(contract, ensure_ascii=False, sort_keys=True,
                               separators=(",", ":")).encode("utf-8")
        meta = {"run_id": self.run_id, "host": "fixture",
                "provenance": {"resource": provenance},
                "execution_contract": contract,
                "contract_sha256": self.module.hashlib.sha256(canonical).hexdigest()}
        (self.run_dir / "meta.json").write_text(json.dumps(meta), encoding="utf-8")
        (self.run_dir / "exit_code").write_text("0\n", encoding="ascii")
        (self.run_dir / "launch-receipt.json").write_text(json.dumps({
            "schema_version": 1, "run_id": self.run_id, "host": "fixture-host",
            "identity": self.identity, "state": "finished", "exit_code": 0,
            "started_at": 1.0, "ended_at": 2.0,
        }), encoding="utf-8")
        receipt = self.module._record_compute_outputs(self.run_dir, meta)
        return receipt, meta

    def observe(self):
        return self.module.execution_record(self.config, self.run_id)

    def test_standard_full_run_glob_receipt_reaches_fresh_quiescent_observation(self):
        declared = ["run.json", "logs/**", "experiment-artifact"]
        receipt, _meta = self.write_execution(declared, {
            "run.json": b'{"run":"full"}\n',
            "logs/train.log": b"train complete\n",
            "logs/nested/metrics.json": b'{"loss":0.1}\n',
        })
        self.assertEqual([row["path"] for row in receipt["outputs"]],
                         ["logs/nested/metrics.json", "logs/train.log", "run.json"])
        self.assertTrue(all(row["state"] == "present" for row in receipt["outputs"]))
        result = self.observe()
        self.assertEqual(result["state"], "quiescent", result)
        self.assertEqual([row["path"] for row in result["execution"]["outputs"]],
                         ["logs/nested/metrics.json", "logs/train.log", "run.json"])

    def test_standard_eval_run_glob_receipt_reaches_fresh_quiescent_observation(self):
        declared = ["run.json", "raw-results/**"]
        receipt, _meta = self.write_execution(declared, {
            "run.json": b'{"run":"eval"}\n',
            "raw-results/fold-1/scores.json": b'{"accuracy":0.9}\n',
        })
        self.assertEqual([row["path"] for row in receipt["outputs"]],
                         ["raw-results/fold-1/scores.json", "run.json"])
        self.assertEqual(self.observe()["state"], "quiescent")

    def test_overlapping_recursive_patterns_are_sorted_and_deduplicated(self):
        declared = ["run.json", "logs/**", "logs/nested/**", "experiment-artifact"]
        receipt, _meta = self.write_execution(declared, {
            "run.json": b"run\n", "logs/z.log": b"z\n",
            "logs/nested/a.log": b"a\n",
        })
        paths = [row["path"] for row in receipt["outputs"]]
        self.assertEqual(paths, ["logs/nested/a.log", "logs/z.log", "run.json"])
        self.assertEqual(len(paths), len(set(paths)))
        self.assertNotIn("experiment-artifact", paths)
        self.assertEqual(self.observe()["state"], "quiescent")

    def test_zero_match_is_recorded_as_missing_and_refused(self):
        receipt, _meta = self.write_execution(["run.json", "logs/**", "experiment-artifact"], {
            "run.json": b"run\n",
        })
        missing = [row for row in receipt["outputs"] if row.get("state") == "missing"]
        self.assertEqual(missing, [{"path": "logs/**", "state": "missing", "reason": "no-matches"}])
        result = self.observe()
        self.assertEqual(result["state"], "not-quiescent")
        self.assertEqual(result["reason"], "compute-run-output-missing")
        self.assertEqual(result["differences"][0]["field"], "outputs.logs/**")

    def test_literal_run_json_receipt_shape_stays_compatible(self):
        receipt, _meta = self.write_execution(["run.json"], {"run.json": b"literal\n"})
        self.assertEqual(set(receipt), {"schema_version", "run_id", "outputs", "observed_at"})
        self.assertEqual(set(receipt["outputs"][0]), {"path", "sha256", "size", "state"})
        self.assertEqual(receipt["outputs"][0]["path"], "run.json")
        self.assertEqual(self.observe()["state"], "quiescent")

    def test_added_removed_and_mutated_glob_members_break_the_receipt_snapshot(self):
        self.write_execution(["run.json", "logs/**"], {
            "run.json": b"run\n", "logs/one.log": b"one\n", "logs/two.log": b"two\n",
        })
        self.assertEqual(self.observe()["state"], "quiescent")
        (self.artifacts / "logs/added.log").write_bytes(b"added\n")
        result = self.observe()
        self.assertEqual(result["reason"], "compute-run-output-membership-changed")
        self.assertEqual(result["differences"][0]["field"], "outputs.paths")
        (self.artifacts / "logs/added.log").unlink()
        (self.artifacts / "logs/one.log").unlink()
        self.assertEqual(self.observe()["reason"], "compute-run-output-membership-changed")
        (self.artifacts / "logs/one.log").write_bytes(b"one changed\n")
        self.assertEqual(self.observe()["reason"], "compute-run-output-changed")

    def test_snapshot_recheck_reports_output_receipt_and_file_bytes_expected_actual(self):
        self.write_execution(["run.json", "logs/**"], {
            "run.json": b"run\n", "logs/train.log": b"complete\n",
        })
        execution = self.observe()["execution"]
        output_path = self.artifacts / "logs/train.log"
        original_output = output_path.read_bytes()
        output_path.write_bytes(b"changed\n")
        differences = self.module.run_snapshot_differences(
            self.config, self.run_id, execution)
        file_difference = next(item for item in differences
                               if item["field"] == "outputs.logs/train.log")
        original_row = next(row for row in execution["outputs"]
                            if row["path"] == "logs/train.log")
        self.assertEqual(file_difference["expected"], {
            "sha256": original_row["sha256"], "size": original_row["size"]})
        self.assertNotEqual(file_difference["expected"], file_difference["actual"])
        output_path.write_bytes(original_output)

        receipt_path = self.run_dir / "outputs.json"
        receipt = json.loads(receipt_path.read_bytes())
        receipt["observed_at"] = receipt.get("observed_at", 0) + 1
        receipt_path.write_text(json.dumps(receipt, ensure_ascii=False,
                                           sort_keys=True) + "\n", encoding="utf-8")
        differences = self.module.run_snapshot_differences(
            self.config, self.run_id, execution)
        receipt_difference = next(item for item in differences
                                  if item["field"] == "compute_run.outputs_sha256")
        self.assertEqual(receipt_difference["expected"], execution["outputs_sha256"])
        self.assertNotEqual(receipt_difference["expected"], receipt_difference["actual"])

    def test_snapshot_recheck_reports_sealed_pattern_set_expected_actual(self):
        declared = ["run.json", "logs/**", "experiment-artifact"]
        _receipt, _meta = self.write_execution(declared, {
            "run.json": b"run\n", "logs/train.log": b"complete\n",
        })
        execution = self.observe()["execution"]
        meta_path = self.run_dir / "meta.json"
        meta = json.loads(meta_path.read_bytes())
        parent = meta["provenance"]["resource"]["contract"]
        parent["declared_outputs"] = ["run.json"]
        meta["execution_contract"]["resource_parent"] = parent
        meta["contract_sha256"] = self.module.hashlib.sha256(json.dumps(
            meta["execution_contract"], ensure_ascii=False, sort_keys=True,
            separators=(",", ":")).encode("utf-8")).hexdigest()
        meta_path.write_text(json.dumps(meta), encoding="utf-8")
        differences = self.module.run_snapshot_differences(
            self.config, self.run_id, execution)
        pattern_difference = next(item for item in differences
                                  if item["field"] == "declared_outputs")
        self.assertEqual(pattern_difference["expected"], declared)
        self.assertEqual(pattern_difference["actual"], ["run.json"])

    def test_symlink_leaf_ancestor_and_base_escape_never_hash_external_bytes(self):
        external = self.root / "external.bin"
        external.write_bytes(b"outside-secret-bytes\n")
        external_hash = self.module.hashlib.sha256(external.read_bytes()).hexdigest()
        for name, prepare in (
                ("leaf", lambda: (self.artifacts / "logs").mkdir(exist_ok=True)),
                ("ancestor", lambda: None)):
            with self.subTest(kind=name):
                for path in self.artifacts.iterdir():
                    if path.is_dir() and not path.is_symlink():
                        import shutil
                        shutil.rmtree(path)
                    else:
                        path.unlink()
                prepare()
                target = self.artifacts / "logs" if name == "ancestor" else self.artifacts / "logs/external.bin"
                if name == "ancestor":
                    target.symlink_to(self.root, target_is_directory=True)
                else:
                    target.symlink_to(external)
                receipt, _meta = self.write_execution(["run.json", "logs/**"], {
                    "run.json": b"run\n",
                })
                self.assertNotIn(external_hash, json.dumps(receipt))
                self.assertNotEqual(self.observe()["state"], "quiescent")
        for unsafe in ("../external.bin", str(external)):
            with self.subTest(pattern=unsafe):
                for path in self.artifacts.iterdir():
                    if path.is_dir() and not path.is_symlink():
                        import shutil
                        shutil.rmtree(path)
                    else:
                        path.unlink()
                receipt, _meta = self.write_execution(["run.json", unsafe], {
                    "run.json": b"run\n",
                })
                self.assertNotIn(external_hash, json.dumps(receipt))
                self.assertNotEqual(self.observe()["state"], "quiescent")


# A suite run directly from an agent session inherits that session's identity.
# A run started by a fixture would then attribute itself to the session's real
# route (its route chain lives under the real HOME) and notify that session
# through a runner under the fixture's temp state root -- a leaked runner that
# reaches the real pane only when it is idle (C-W7: a notice ~18 h late).
# Fixtures start from no session; a test that needs one sets it explicitly.
def without_live_session(env):
    session_keys = {key for key, _harness in load_module().SESSION_ENV_KEYS}
    return {key: value for key, value in env.items()
            if key not in session_keys and not key.startswith("HERDR_")}


class ComputeHostsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.run_root = self.root / "runs"
        self.config = self.root / "compute-hosts.yaml"
        self.config.write_text(
            "schema_version: 1\n"
            f"run_root: {self.run_root}\n"
            "hosts:\n"
            "  here:\n"
            "    ssh_host: local\n"
            "    note: local fixture\n"
            "  elsewhere:\n"
            "    ssh_host: 203.0.113.7\n"
            "    ssh_port: 2222\n"
            "    ssh_user: someone\n",
            encoding="utf-8")
        self.fakebin = self.root / "fake-tmux-bin"
        install_fake_tmux(self.fakebin)
        # A run's completion watch notifies through the dispatch state root; keep it here.
        self.env = without_live_session(
            {**os.environ, "COMPUTE_HOSTS_CONFIG": str(self.config),
             "HARNESS_STATE_ROOT": str(self.root / "state"),
             "PATH": str(self.fakebin) + os.pathsep + os.environ.get("PATH", "")})
        self.env.pop("AGENT_DISPATCH_JOBS", None)
        for key in ("AGENT_ROUTE_FILE", "AGENT_OWNER_ROUTE_FILE", "AGENT_DISPATCH_DEPTH"):
            self.env.pop(key, None)

    def tearDown(self):
        self.tmp.cleanup()

    def run_tool(self, *args, env=None):
        if args[:1] == ("run",) and "--gpus" not in args:
            args = (*args[:2], "--gpus", "", *args[2:])
        return subprocess.run([sys.executable, str(TOOL), *args],
                              text=True, capture_output=True, env=env or self.env)

    def test_compute_run_view_reads_the_stable_public_observation(self):
        import resource_progress
        module = load_module()
        run_id = "view-run-1"
        artifact = self.root / "artifact"
        artifact.mkdir()
        route = artifact / "route.json"
        route.write_text(json.dumps({"route_id": "route-view", "artifact_root": str(artifact)}))
        run_dir = self.run_root / run_id
        run_dir.mkdir(parents=True)
        meta = {"run_id": run_id, "provenance": {"route": {
            "route_id": "route-view", "route_file": str(route)}}}
        (run_dir / "meta.json").write_text(json.dumps(meta))
        record = {"schema_version": 1, "run_id": run_id, "route_id": "route-view",
                  "metrics": [{"format": "epochs-jsonl", "path": "/nas/logs/epochs.jsonl",
                               "keys": ["L_se"]}],
                  "metric_summary": {"metric": "L_se", "latest": {"value": -8.7}}}
        resource_progress.write_public_run_record(artifact, run_id, record)
        expected = resource_progress.read_public_run_record(artifact, run_id)
        config = module.load_config(str(self.config))
        view = module._run_state(config, run_id)
        self.assertEqual(view["experiment_observation"], expected)
        self.assertEqual(view["experiment_record_path"],
                         str(artifact / "resource-runs" / f"{run_id}.json"))

    def test_missing_inventory_is_a_typed_failure(self):
        env = {**os.environ, "COMPUTE_HOSTS_CONFIG": str(self.root / "absent.yaml")}
        result = subprocess.run([sys.executable, str(TOOL), "list", "--static"],
                                text=True, capture_output=True, env=env)
        self.assertEqual(result.returncode, 2)
        self.assertIn("not initialized", result.stderr)

    def test_self_command_probes_local_without_loading_inventory(self):
        module = load_module()
        expected = {"host": "fixture-machine", "reachable": True, "gpus": [{"index": 0}]}
        output = io.StringIO()
        with mock.patch.object(module.socket, "gethostname", return_value="fixture-machine"), \
                mock.patch.object(module, "load_config", side_effect=AssertionError("inventory read")), \
                mock.patch.object(module, "probe_host", return_value=expected) as probe, \
                mock.patch("sys.stdout", output):
            self.assertEqual(module.main(["self", "--json"]), 0)
        probe.assert_called_once_with("fixture-machine", {"ssh_host": "local"}, (), ())
        payload = json.loads(output.getvalue())
        self.assertEqual(payload["hosts"][0]["host"], "fixture-machine")
        self.assertTrue(payload["hosts"][0]["self"])

    def test_static_listing_reads_the_inventory(self):
        result = self.run_tool("list", "--static", "--json")
        self.assertEqual(result.returncode, 0, result.stderr)
        payload = json.loads(result.stdout)
        self.assertEqual({h["host"] for h in payload["hosts"]},
                         {"here", "elsewhere"})
        self.assertEqual(payload["run_root"], str(self.run_root))

    def test_runs_skips_dot_directories_before_state_or_remote_probe(self):
        module = load_module()
        cache = self.run_root / ".hearting-releases"
        cache.mkdir(parents=True)
        (cache / "fake-entry").mkdir()
        output = io.StringIO()
        with mock.patch.object(module, "load_config", return_value={"run_root": self.run_root}), \
                mock.patch.object(module, "_refuse_namespace_self"), \
                mock.patch.object(module, "_run_state", side_effect=AssertionError("dot-dir scanned")), \
                mock.patch("sys.stdout", output):
            self.assertEqual(module.cmd_runs(SimpleNamespace(limit=10, host=None, json=True)), 0)
        self.assertEqual(output.getvalue().strip(), "[]")

    def test_runs_orders_by_creation_time_before_limit(self):
        module = load_module()
        fixtures = [(f"host-c-20261201-{i:06d}-old", "host-c", None) for i in range(20)]
        fixtures += [("host-a-20261202-090414-mid", "host-a", None),
                     ("host-b-20261215-090414-new", "host-b", None),
                     ("host-b-20261215-090414-aaa", "host-b", None),
                     ("legacy", "host-a", "2026-12-03T09:04:14"),
                     ("unknown", "host-a", None),
                     ("host-20250101-000000-20251201-000000-label-20270101-000000", "host-20250101-000000", None)]
        for name, host, started in fixtures:
            path = self.run_root / name
            path.mkdir(parents=True)
            (path / "meta.json").write_text(json.dumps({"run_id": name, "host": host, "started_at": started}))
            (path / "exit_code").write_text("0")
        (self.run_root / ".hidden").mkdir()
        config = {"run_root": self.run_root}
        def invoke(host=None, limit=20, as_json=True):
            with mock.patch.object(module, "load_config", return_value=config), \
                    mock.patch.object(module, "_tmux_session_alive", side_effect=AssertionError("unexpected probe")), \
                    contextlib.redirect_stdout(io.StringIO()) as out:
                module.cmd_runs(SimpleNamespace(limit=limit, host=host, json=as_json))
            return json.loads(out.getvalue()) if as_json else out.getvalue()
        rows = invoke()
        ids = [row["run_id"] for row in rows]
        self.assertEqual(ids[:2], ["host-b-20261215-090414-aaa", "host-b-20261215-090414-new"])
        self.assertIn("host-a-20261202-090414-mid", ids)
        self.assertLess(ids.index("legacy"), ids.index("host-a-20261202-090414-mid"))
        self.assertEqual(invoke(limit=1)[0]["run_id"], ids[0])
        self.assertEqual([r["run_id"] for r in invoke(host="host-b")], ids[:2])
        self.assertIn("host-b-20261215-090414-new", invoke(as_json=False))
        self.assertEqual(invoke(limit=100)[-1]["run_id"], "unknown")
        for name, _, _ in fixtures:
            (self.run_root / name / "exit_code").unlink()
        config["hosts"] = {host: {"ssh_host": "local"} for _, host, _ in fixtures}
        with mock.patch.object(module, "load_config", return_value=config), \
                mock.patch.object(module, "_tmux_session_alive", return_value=True) as probe, \
                contextlib.redirect_stdout(io.StringIO()):
            module.cmd_runs(SimpleNamespace(limit=1, host=None, json=True))
        self.assertEqual([call.args[1] for call in probe.call_args_list], [ids[0]])

    def test_runs_reads_metadata_only_when_needed(self):
        module = load_module()
        for name, host, started in [
            *((f"host-c-20261201-{i:06d}-old", "host-c", None) for i in range(25)),
            ("host-b-20261215-090414-new", "host-b", None),
            ("legacy", "host-c", "2026-12-02T00:00:00"),
            ("host-20250101-000000-20251201-000000-label-20270101-000000", "host-20250101-000000", None),
        ]:
            path = self.run_root / name
            path.mkdir(parents=True)
            (path / "meta.json").write_text(json.dumps({"host": host, "started_at": started}))
            (path / "exit_code").write_text("0")
        original = Path.read_text
        reads = []
        def read(path, *args, **kwargs):
            if path.name == "meta.json":
                reads.append(path.parent.name)
            return original(path, *args, **kwargs)
        config = {"run_root": self.run_root}
        for host in (None, "host-b"):
            reads.clear()
            with mock.patch.object(module, "load_config", return_value=config), \
                    mock.patch.object(Path, "read_text", read), \
                    contextlib.redirect_stdout(io.StringIO()) as output:
                module.cmd_runs(SimpleNamespace(limit=1, host=host, json=True))
            self.assertEqual(json.loads(output.getvalue())[0]["run_id"], "host-b-20261215-090414-new")
            self.assertIn("legacy", reads)
            self.assertFalse(any(name.startswith("host-c-") for name in reads), reads)

    def test_unknown_host_is_rejected(self):
        result = self.run_tool("list", "--static", "nope")
        self.assertEqual(result.returncode, 2)
        self.assertIn("unknown host", result.stderr)

    def test_the_local_entry_is_discovered_by_hostname(self):
        # The inventory is identical on every machine, so moving the session
        # host must not require editing which entry says "local".
        module = load_module()
        import socket
        here = socket.gethostname()
        self.assertTrue(module.is_self({"ssh_host": "example.invalid",
                                        "hostname": here}))
        self.assertFalse(module.is_self({"ssh_host": "example.invalid",
                                         "hostname": here + "-other"}))
        self.assertFalse(module.is_self({"ssh_host": "example.invalid"}))
        # The explicit marker stays valid for a single-machine inventory.
        self.assertTrue(module.is_self({"ssh_host": "local"}))
        self.assertEqual(module.ssh_prefix({"ssh_host": "example.invalid",
                                            "hostname": here}), [])

    def test_self_discovery_accepts_short_name_and_name_lists(self):
        # mgpu-a1's system hostname changed from `workstation` to
        # `mgpu-a1.example.test`: an inventory that declares only the short name,
        # or keeps several names, must still recognize the local machine.
        module = load_module()
        with mock.patch.object(module.socket, "gethostname",
                               return_value="mgpu-a1.example.test"):
            self.assertTrue(module.is_self({"ssh_host": "203.0.113.9",
                                            "hostname": "mgpu-a1"}))
            self.assertTrue(module.is_self({"ssh_host": "203.0.113.9",
                                            "hostname": ["workstation",
                                                         "mgpu-a1.example.test"]}))
            self.assertTrue(module.is_self({"ssh_host": "203.0.113.9",
                                            "hostname": ["workstation",
                                                         "mgpu-a1"]}))
            self.assertTrue(module.is_self({"ssh_host": "203.0.113.9",
                                            "hostname": "MGPU-A1"}))
            self.assertFalse(module.is_self({"ssh_host": "203.0.113.9",
                                             "hostname": ["workstation",
                                                          "gpu"]}))
            self.assertFalse(module.is_self({"ssh_host": "203.0.113.9",
                                             "hostname": "mgpu-a10"}))
            self.assertFalse(module.is_self({"ssh_host": "203.0.113.9",
                                             "hostname": [None, 7]}))
        with mock.patch.object(module.socket, "gethostname",
                               return_value="mgpu-a1"):
            self.assertTrue(module.is_self({"ssh_host": "203.0.113.9",
                                            "hostname": "mgpu-a1.example.test"}))

    def test_static_listing_marks_short_and_listed_names_as_self(self):
        import socket
        short = socket.gethostname().split(".")[0]
        self.config.write_text(
            "schema_version: 1\n"
            f"run_root: {self.run_root}\n"
            "hosts:\n"
            "  short:\n"
            f"    hostname: {short}\n"
            "    ssh_host: 203.0.113.9\n"
            "  listed:\n"
            f"    hostname: [stale-name, {short}]\n"
            "    ssh_host: 203.0.113.10\n"
            "  remote:\n"
            "    hostname: somewhere-else.invalid\n"
            "    ssh_host: 203.0.113.11\n",
            encoding="utf-8")
        result = self.run_tool("list", "--static", "--json")
        self.assertEqual(result.returncode, 0, result.stderr)
        by_host = {row["host"]: row
                   for row in json.loads(result.stdout)["hosts"]}
        self.assertTrue(by_host["short"]["self"])
        self.assertTrue(by_host["listed"]["self"])
        self.assertFalse(by_host["remote"]["self"])

    def test_ssh_prefix_carries_port_and_user(self):
        module = load_module()
        argv = module.ssh_prefix({"ssh_host": "h", "ssh_port": 2222,
                                  "ssh_user": "someone"})
        self.assertIn("-p", argv)
        self.assertIn("2222", argv)
        self.assertEqual(argv[-1], "someone@h")
        self.assertEqual(module.ssh_prefix({"ssh_host": "local"}), [])

    def test_proc_tcp_endpoints_decode_ipv4_ipv6_and_mapped_addresses(self):
        module = load_module()
        import socket
        self.assertEqual(
            module._decode_proc_net_endpoint("630200C0:840C", socket.AF_INET),
            ("192.0.2.99", 33804),
        )
        self.assertEqual(
            module._decode_proc_net_endpoint(
                "00000000000000000000000001000000:0016", socket.AF_INET6),
            ("::1", 22),
        )
        self.assertEqual(
            module._decode_proc_net_endpoint(
                "B80D0120000000000000000001000000:0016", socket.AF_INET6),
            ("2001:db8::1", 22),
        )
        self.assertEqual(
            module._decode_proc_net_endpoint(
                "0000000000000000FFFF0000370200C0:0016", socket.AF_INET6),
            ("192.0.2.55", 22),
        )
        self.assertEqual(module._normalize_ip("::ffff:192.0.2.55"),
                         "192.0.2.55")
        self.assertIsNone(module._decode_proc_net_endpoint("bad", socket.AF_INET))

        proc_root = self.root / "proc-net"
        (proc_root / "net").mkdir(parents=True)
        (proc_root / "net" / "unix").write_text(
            "Num RefCount Protocol Flags Type St Inode Path\n"
            "0: 2 0 00010000 0001 01 9002 /tmp/control\n"
            "0: 3 0 00000000 0001 03 9003\n",
            encoding="ascii",
        )
        self.assertEqual(module._unix_listener_inodes(proc_root), {9002})

    def test_local_ssh_bridge_requires_one_unique_session_and_stable_pid(self):
        module = load_module()
        self.assertEqual(module._unique_session_owner({
            "CODEX_THREAD_ID": "sid-one", "CODEX_SESSION_ID": "sid-one",
        }), {"kind": "session", "harness": "codex", "id": "sid-one"})
        self.assertIsNone(module._unique_session_owner({
            "CODEX_THREAD_ID": "sid-one", "CODEX_SESSION_ID": "sid-two",
        }))
        self.assertIsNone(module._unique_session_owner({
            "CODEX_THREAD_ID": "sid-one", "CLAUDE_CODE_SESSION_ID": "sid-one",
        }))

        connection = ("192.0.2.10", 41000, "198.51.100.20", 22)
        with mock.patch.object(module, "_local_proc_identity",
                               side_effect=[77, 77]), \
                mock.patch.object(module, "_is_ssh_process", return_value=True), \
                mock.patch.object(module, "_local_identity_env", return_value={
                    "CODEX_THREAD_ID": "sid-one", "CODEX_SESSION_ID": "sid-one",
                }), \
                mock.patch.object(module, "_socket_inodes", return_value={9001}):
            rows = module._ssh_session_bridges_for_pid(
                12, {9001: connection}, set())
        self.assertEqual(rows, [{
            "_pid": 12,
            "_proc_start": 77,
            "_socket_inode": 9001,
            "client_address": "192.0.2.10", "client_port": 41000,
            "server_address": "198.51.100.20", "server_port": 22,
            "owner": {"kind": "session", "harness": "codex", "id": "sid-one"},
        }])

        with mock.patch.object(module, "_local_proc_identity",
                               side_effect=[77, 78]), \
                mock.patch.object(module, "_is_ssh_process", return_value=True), \
                mock.patch.object(module, "_local_identity_env", return_value={
                    "CODEX_THREAD_ID": "sid-one",
                }), \
                mock.patch.object(module, "_socket_inodes", return_value={9001}):
            self.assertEqual(
                module._ssh_session_bridges_for_pid(
                    12, {9001: connection}, set()), [])

        with mock.patch.object(module, "_local_proc_identity",
                               side_effect=[77, 77]), \
                mock.patch.object(module, "_is_ssh_process", return_value=True), \
                mock.patch.object(module, "_local_identity_env", return_value={
                    "CODEX_THREAD_ID": "sid-one",
                }), \
                mock.patch.object(module, "_socket_inodes",
                                  return_value={9001, 9002}):
            self.assertEqual(
                module._ssh_session_bridges_for_pid(
                    12, {9001: connection}, {9002}), [])

        with mock.patch.object(module, "_local_proc_identity", return_value=77), \
                mock.patch.object(module, "_is_ssh_process", return_value=True), \
                mock.patch.object(module, "_local_identity_env", return_value={
                    "CODEX_THREAD_ID": "sid-one",
                }), \
                mock.patch.object(module, "_socket_inodes", return_value=None):
            self.assertEqual(
                module._ssh_session_bridges_for_pid(
                    12, {9001: connection}, set()), [])

        proc_root = self.root / "proc"
        (proc_root / "12").mkdir(parents=True)
        (proc_root / "12" / "comm").write_text("ssh\n", encoding="ascii")
        candidate = {
            "_pid": 12,
            "_proc_start": 77,
            "_socket_inode": 9001,
            "client_address": "192.0.2.10", "client_port": 41000,
            "server_address": "198.51.100.20", "server_port": 22,
            "owner": {"kind": "session", "harness": "codex", "id": "sid-one"},
        }
        with mock.patch.object(module, "_established_tcp_sockets", side_effect=[
                    {9001: connection},
                    {9001: ("192.0.2.10", 41001, "198.51.100.20", 22)},
                ]), \
                mock.patch.object(module, "_unix_listener_inodes",
                                  side_effect=[set(), set()]), \
                mock.patch.object(module, "_ssh_session_bridges_for_pid",
                                  return_value=[candidate]) as bridges_for_pid:
            self.assertEqual(module.collect_ssh_session_bridges(proc_root), [])
        bridges_for_pid.assert_called_once()

    def test_empty_session_aliases_read_as_absent_for_the_ssh_bridge(self):
        """A headless worker's lineage carries the other harnesses' aliases as empty values.

        `process_owner` reads an empty alias as absent; the bridge does the same, so one
        exact remaining alias still bridges a live ssh client and its remote row.
        """
        module = load_module()
        empty = {key: "" for key, _harness in module.SESSION_ENV_KEYS}
        self.assertIsNone(module._unique_session_owner(empty))
        for harness in ("claude", "codex", "opencode"):
            with self.subTest(harness=harness):
                values = {**empty, module.CANONICAL_SESSION_KEY[harness]: "parent-7f-session"}
                self.assertEqual(module._unique_session_owner(values),
                                 {"kind": "session", "harness": harness, "id": "parent-7f-session"})
        self.assertIsNone(module._unique_session_owner({**empty, "CLAUDE_CODE_SESSION_ID": " padded"}))
        self.assertIsNone(module._unique_session_owner(
            {**empty, "CLAUDE_CODE_SESSION_ID": "sid-one", "CODEX_THREAD_ID": "sid-two"}))

        client, server = ("192.0.2.10", 41000), ("198.51.100.20", 22)

        shapes = {
            # What a lease-free payload inherits once resource-runner pins its route parent.
            "pinned-parent": {"PATH": "/usr/bin", "CLAUDE_CODE_SESSION_ID": "parent-7f-session"},
            # An ssh a worker starts itself: one exact alias, the others present but empty.
            "empty-foreign": {**empty, "PATH": "/usr/bin",
                              "CLAUDE_CODE_SESSION_ID": "parent-7f-session"},
        }
        for shape, environ in shapes.items():
            with self.subTest(shape=shape):
                proc_root = self.root / ("proc-" + shape)
                write_ssh_client(proc_root, environ, client, server)
                bridges = module.collect_ssh_session_bridges(proc_root)
                self.assertEqual(bridges, [{
                    "client_address": client[0], "client_port": client[1],
                    "server_address": server[0], "server_port": server[1],
                    "owner": {"kind": "session", "harness": "claude", "id": "parent-7f-session"},
                }])
                remote = probe_namespace()
                remote["SSH_SESSION_BRIDGES"] = remote["load_ssh_session_bridges"](bridges)
                remote["OWNER_CLAIMS"] = []
                remote["proc_stat"] = mock.Mock(return_value={"ppid": 0, "pgid": 7, "start": 99,
                                                              "state": "S"})
                remote["same_euid"] = mock.Mock(return_value=True)
                remote["harness_process"] = mock.Mock(return_value=None)
                remote["identity_env"] = mock.Mock(return_value={
                    "SSH_CONNECTION": "%s %d %s %d" % (*client, *server)})
                owner, reason, session_owner = remote["process_owner"](7, 99)
                self.assertIsNone(reason)
                self.assertEqual((owner["source"], owner["harness"], owner["id"]),
                                 ("ssh-connection+ancestry", "claude", "parent-7f-session"))
                self.assertEqual((session_owner["harness"], session_owner["id"]),
                                 ("claude", "parent-7f-session"))

    @staticmethod
    def _remote_owner_through(bridges, ssh_connection):
        """The remote probe's owner for one GPU process carrying `ssh_connection` only."""
        remote = probe_namespace()
        remote["SSH_SESSION_BRIDGES"] = remote["load_ssh_session_bridges"](bridges)
        remote["OWNER_CLAIMS"] = []
        remote["proc_stat"] = mock.Mock(return_value={"ppid": 0, "pgid": 7, "start": 99,
                                                      "state": "S"})
        remote["same_euid"] = mock.Mock(return_value=True)
        remote["harness_process"] = mock.Mock(return_value=None)
        remote["identity_env"] = mock.Mock(return_value={"SSH_CONNECTION": ssh_connection})
        return remote["process_owner"](7, 99)

    def test_proxy_command_child_carries_the_ssh_session_bridge(self):
        """A host-wide `ProxyCommand` leaves the ssh client only pipes; its child holds the socket.

        The child's established socket bridges the ssh's session only when both name the same
        one session, the child is this user's and still the ssh's child, and the ssh holds no
        ControlMaster listener.
        """
        module = load_module()
        empty = {key: "" for key, _harness in module.SESSION_ENV_KEYS}
        session = {**empty, "PATH": "/usr/bin", "CLAUDE_CODE_SESSION_ID": "parent-7f-session"}
        client, server = ("192.0.2.10", 41000), ("198.51.100.20", 1689)

        proc_root = self.root / "proc-proxy"
        write_ssh_proxy_client(proc_root, session, session, client, server)
        bridges = module.collect_ssh_session_bridges(proc_root)
        self.assertEqual(bridges, [{
            "client_address": client[0], "client_port": client[1],
            "server_address": server[0], "server_port": server[1],
            "owner": {"kind": "session", "harness": "claude", "id": "parent-7f-session"},
        }])
        owner, reason, session_owner = self._remote_owner_through(
            bridges, "%s %d %s %d" % (*client, *server))
        self.assertIsNone(reason)
        self.assertEqual((owner["source"], owner["harness"], owner["id"]),
                         ("ssh-connection+ancestry", "claude", "parent-7f-session"))
        self.assertEqual((session_owner["harness"], session_owner["id"]),
                         ("claude", "parent-7f-session"))

        other = {**session, "CLAUDE_CODE_SESSION_ID": "other-session"}
        cases = {
            "control-master parent": {"control_master": True},
            "proxy without session": {"proxy_environ": {"PATH": "/usr/bin"}},
            "proxy with another session": {"proxy_environ": other},
            "proxy with two sessions": {"proxy_environ": {**session, "CODEX_THREAD_ID": "sid-two"}},
            "ssh without session": {"ssh_environ": {"PATH": "/usr/bin"}},
            "another user's proxy": {"proxy_uid": os.geteuid() + 1},
            "reparented proxy": {"proxy_parent": 1},
        }
        for index, (name, change) in enumerate(cases.items()):
            with self.subTest(case=name):
                proc_root = self.root / ("proc-proxy-%d" % index)
                ssh_environ = change.pop("ssh_environ", session)
                proxy_environ = change.pop("proxy_environ", session)
                write_ssh_proxy_client(proc_root, ssh_environ, proxy_environ, client, server,
                                       **change)
                self.assertEqual(module.collect_ssh_session_bridges(proc_root), [])

    def test_control_persist_first_client_forms_no_bridge(self):
        """ControlPersist forks the master off the first client P. P keeps no Unix listener but
        still holds what the master holds: the TCP socket itself (direct) or the pipes to its
        ProxyCommand child, which keeps the TCP socket under P. The master carries another
        session B's channels over that one connection, so neither shape may bridge P's session.

        The shapes follow a real OpenSSH 9.6 run (review A of #2441, `fx.sh`/`fx2.sh`)."""
        module = load_module()
        a = {"PATH": "/usr/bin", "CLAUDE_CODE_SESSION_ID": "fx-session-A"}
        b = {"PATH": "/usr/bin", "CLAUDE_CODE_SESSION_ID": "fx-session-B"}
        client, server = ("127.0.0.1", 38538), ("127.0.0.1", 38857)
        tty = ["/dev/pts/3"] * 3
        quiet = ["/dev/null"] * 3
        expected = [{"client_address": client[0], "client_port": client[1],
                     "server_address": server[0], "server_port": server[1],
                     "owner": {"kind": "session", "harness": "claude", "id": "fx-session-A"}}]

        def proxy_shape(root, master_pipes):
            # P: the mux client socket and the pipes to nc; nc: those pipes and the TCP socket.
            write_proc_process(root, 4321, "ssh", environ=a, children=[4322],
                               fds=tty + ["socket:[9301]", "pipe:[9201]", "pipe:[9202]"])
            write_proc_process(root, 4322, "nc", parent=4321, environ=a,
                               fds=["pipe:[9201]", "pipe:[9202]", "/dev/pts/3", "socket:[9101]"])
            write_proc_process(root, 4400, "ssh", environ=a,
                               fds=quiet + ["socket:[9300]"] + master_pipes + ["socket:[9302]"])
            write_proc_process(root, 4500, "ssh", environ=b, fds=tty + ["socket:[9303]"])
            write_proc_net(root, tcp=[(client, server, 9101)],
                           unix=[(9300, True), (9301, False), (9302, False), (9303, False)])

        def direct_shape(root, master_tcp):
            # P and the master hold the one TCP socket; P also holds its mux client socket.
            write_proc_process(root, 4321, "ssh", environ=a,
                               fds=tty + ["socket:[9101]", "socket:[9301]"])
            write_proc_process(root, 4400, "ssh", environ=a,
                               fds=quiet + [master_tcp, "socket:[9300]", "socket:[9302]"])
            write_proc_process(root, 4500, "ssh", environ=b, fds=tty + ["socket:[9303]"])
            write_proc_net(root, tcp=[(client, server, 9101), (client, ("127.0.0.1", 38858), 9102)],
                           unix=[(9300, True), (9301, False), (9302, False), (9303, False)])

        cases = {
            "proxy, master shares the pipes": (proxy_shape, ["pipe:[9201]", "pipe:[9202]"], []),
            "direct, master shares the socket": (direct_shape, "socket:[9101]", []),
            # Controls: a master holding only its own objects leaves P's bridge as it was.
            "proxy, unrelated master": (proxy_shape, ["pipe:[9211]", "pipe:[9212]"], expected),
            "direct, unrelated master": (direct_shape, "socket:[9102]", expected),
        }
        for index, (name, (shape, master_objects, bridges)) in enumerate(cases.items()):
            with self.subTest(case=name):
                proc_root = self.root / ("proc-persist-%d" % index)
                shape(proc_root, master_objects)
                self.assertEqual(module.collect_ssh_session_bridges(proc_root), bridges)

        # A same-user ssh whose descriptors cannot be read may be such a master: no bridge.
        proc_root = self.root / "proc-persist-unreadable"
        proxy_shape(proc_root, ["pipe:[9211]", "pipe:[9212]"])
        shutil.rmtree(proc_root / "4400" / "fd")
        self.assertEqual(module.collect_ssh_session_bridges(proc_root), [])

    def test_a_master_forked_during_the_pass_is_found_on_the_reread(self):
        """ControlPersist detaches its master while the probe walks /proc: the master is a new
        PID the pass never listed, so the re-read lists the ssh processes again."""
        module = load_module()
        a = {"PATH": "/usr/bin", "CLAUDE_CODE_SESSION_ID": "fx-session-A"}
        client, server = ("127.0.0.1", 38538), ("127.0.0.1", 38857)
        proc_root = self.root / "proc-persist-late"
        write_proc_process(proc_root, 4321, "ssh", environ=a, children=[4322],
                           fds=["/dev/pts/3"] * 3 + ["pipe:[9201]", "pipe:[9202]"])
        write_proc_process(proc_root, 4322, "nc", parent=4321, environ=a,
                           fds=["pipe:[9201]", "pipe:[9202]", "/dev/pts/3", "socket:[9101]"])
        write_proc_net(proc_root, tcp=[(client, server, 9101)], unix=[(9300, True)])
        listeners = module._unix_listener_inodes
        calls = []

        def between_passes(root):
            calls.append(root)
            if len(calls) == 2:
                write_proc_process(root, 4400, "ssh", environ=a,
                                   fds=["/dev/null"] * 3 + ["socket:[9300]", "pipe:[9201]",
                                                            "pipe:[9202]"])
            return listeners(root)

        with mock.patch.object(module, "_unix_listener_inodes", side_effect=between_passes):
            self.assertEqual(module.collect_ssh_session_bridges(proc_root), [])
        self.assertEqual(len(calls), 2)

    def test_proxy_bridge_rereads_the_child_after_the_pass(self):
        """The proxy child must be the same process, still the ssh's child, still holding the
        socket when the pass is re-read; otherwise its socket forms no bridge."""
        module = load_module()
        session = {"PATH": "/usr/bin", "CLAUDE_CODE_SESSION_ID": "parent-7f-session"}
        client, server = ("192.0.2.10", 41000), ("198.51.100.20", 1689)
        listeners = module._unix_listener_inodes

        def rewrite_stat(entry, index, value):
            head, rest = (entry / "stat").read_text(encoding="ascii").rsplit(")", 1)
            fields = rest.split()
            fields[index] = value
            (entry / "stat").write_text(head + ") " + " ".join(fields) + "\n", encoding="ascii")

        changes = {
            "unchanged": lambda proxy: None,
            "restarted": lambda proxy: rewrite_stat(proxy, 19, "779"),
            "reparented": lambda proxy: rewrite_stat(proxy, 1, "1"),
            "socket closed": lambda proxy: (proxy / "fd" / "3").unlink(),
        }
        for index, (name, change) in enumerate(changes.items()):
            with self.subTest(change=name):
                proc_root = self.root / ("proc-reread-%d" % index)
                write_ssh_proxy_client(proc_root, session, session, client, server)
                calls = []

                def between_passes(root, change=change, proxy=proc_root / "4322"):
                    calls.append(root)
                    if len(calls) == 2:  # after the pass, before its re-read
                        change(proxy)
                    return listeners(root)

                with mock.patch.object(module, "_unix_listener_inodes",
                                       side_effect=between_passes):
                    bridges = module.collect_ssh_session_bridges(proc_root)
                self.assertEqual(len(calls), 2)
                self.assertEqual(len(bridges), 1 if name == "unchanged" else 0, bridges)

    def test_relayed_proxies_attribute_nothing_without_the_remote_tuple(self):
        """ProxyJump's `ssh -W` child and a relaying proxy (`nc` through SOCKS) hold a socket to
        the relay, not to the GPU host: the GPU host's `SSH_CONNECTION` names the relay's side,
        so no bridge matches it and nothing is attributed, as before."""
        module = load_module()
        session = {"PATH": "/usr/bin", "CLAUDE_CODE_SESSION_ID": "parent-7f-session"}
        client = ("192.0.2.10", 41000)
        shapes = {
            "proxy-jump": (("203.0.113.5", 22),
                           (b"ssh", b"-W", b"[198.51.100.20]:22", b"jump")),
            "socks-nc": (("203.0.113.6", 1080),
                         (b"nc", b"-X", b"5", b"-x", b"203.0.113.6:1080",
                          b"198.51.100.20", b"22")),
        }
        for index, (name, (relay, argv)) in enumerate(shapes.items()):
            with self.subTest(shape=name):
                proc_root = self.root / ("proc-relay-%d" % index)
                write_ssh_proxy_client(proc_root, session, session, client, relay,
                                       proxy_argv=argv)
                bridges = module.collect_ssh_session_bridges(proc_root)
                self.assertEqual([(row["server_address"], row["server_port"]) for row in bridges],
                                 [relay])
                owner, reason, session_owner = self._remote_owner_through(
                    bridges, "%s 52000 198.51.100.20 22" % relay[0])
                self.assertEqual((owner, reason, session_owner), (None, "no-exact-owner", None))

    def test_remote_session_alias_takes_precedence_over_the_ssh_bridge(self):
        """A remote process that names its own session keeps it; the bridge only fills a gap.

        Review A of #2426 (🟡1): a local ssh with `CLAUDE_CODE_SESSION_ID=L` and empty
        aliases now bridges, and a remote process naming `CODEX_THREAD_ID=R` on the same
        connection must stay R, as before the bridge existed, not turn ambiguous.
        """
        module = load_module()
        local_ssh = {key: "" for key, _harness in module.SESSION_ENV_KEYS}
        local_ssh["CLAUDE_CODE_SESSION_ID"] = "local-L"
        bridge_owner = module._unique_session_owner(local_ssh)
        self.assertEqual(bridge_owner, {"kind": "session", "harness": "claude", "id": "local-L"})
        connection = "192.0.2.10 41000 198.51.100.20 22"
        bridges = [{"client_address": "192.0.2.10", "client_port": 41000,
                    "server_address": "198.51.100.20", "server_port": 22,
                    "owner": bridge_owner}]

        def remote_owner(chain):
            """`chain` lists each ancestor's environment from the GPU process upward."""
            probe = probe_namespace()
            probe["SSH_SESSION_BRIDGES"] = probe["load_ssh_session_bridges"](bridges)
            probe["OWNER_CLAIMS"] = []
            probe["same_euid"] = lambda pid: True
            probe["harness_process"] = lambda pid: None
            probe["proc_stat"] = lambda pid: {"ppid": pid - 1 if pid > 100 - len(chain) + 1 else 0,
                                              "pgid": 50, "start": pid, "state": "S"}
            probe["identity_env"] = lambda pid: chain[100 - pid]
            return probe["process_owner"](100, 100)

        own = {"CODEX_THREAD_ID": "remote-R", "SSH_CONNECTION": connection}
        for name, chain in (("same process", [own]),
                            ("ssh shell above it", [own, {"SSH_CONNECTION": connection}])):
            with self.subTest(case=name):
                owner, reason, session_owner = remote_owner(chain)
                self.assertIsNone(reason)
                self.assertEqual((owner["kind"], owner["harness"], owner["id"], owner["source"]),
                                 ("session", "codex", "remote-R", "environment+ancestry"))
                self.assertEqual((session_owner["harness"], session_owner["id"]), ("codex", "remote-R"))
        owner, reason, session_owner = remote_owner(
            [{**own, "AGENT_DISPATCH_ATTEMPT_ID": "att-remote-job"}])
        self.assertEqual((owner["kind"], owner["id"], reason), ("job", "att-remote-job", None))
        self.assertEqual((session_owner["harness"], session_owner["id"]), ("codex", "remote-R"))
        # A remote process with no session alias of its own still reaches L through the bridge.
        owner, reason, session_owner = remote_owner([{"SSH_CONNECTION": connection},
                                                     {"SSH_CONNECTION": connection}])
        self.assertIsNone(reason)
        self.assertEqual((owner["id"], owner["source"]), ("local-L", "ssh-connection+ancestry"))
        self.assertEqual((session_owner["harness"], session_owner["id"]), ("claude", "local-L"))

    def test_probe_and_bridge_read_the_same_declared_session_aliases(self):
        """Review A of #2426 (🟡4): both read every declared alias, the legacy one included."""
        module = load_module()
        probe = probe_namespace()
        self.assertEqual(set(probe["PROBE_SESSION_ENV_KEYS"]), set(module.SESSION_ENV_KEYS))
        self.assertTrue({key for key, _harness in module.SESSION_ENV_KEYS} <= probe["ENV_KEYS"])
        probe["OWNER_CLAIMS"] = []
        probe["same_euid"] = lambda pid: True
        probe["harness_process"] = lambda pid: None
        probe["proc_stat"] = lambda pid: {"ppid": 0, "pgid": 7, "start": 99, "state": "S"}
        empty = {key: "" for key, _harness in module.SESSION_ENV_KEYS}
        for values, expected in (
                ({**empty, "CLAUDE_SESSION_ID": "legacy-S2"}, ("claude", "legacy-S2")),
                ({**empty, "CLAUDE_CODE_SESSION_ID": "sid-one", "CLAUDE_SESSION_ID": "sid-one"},
                 ("claude", "sid-one")),
                ({**empty, "CLAUDE_CODE_SESSION_ID": "sid-one", "CLAUDE_SESSION_ID": "sid-two"}, None)):
            with self.subTest(values={key: value for key, value in values.items() if value}):
                bridge = module._unique_session_owner(values)
                self.assertEqual((bridge["harness"], bridge["id"]) if bridge else None, expected)
                probe["identity_env"] = lambda pid, values=values: dict(values)
                _owner, _reason, session_owner = probe["process_owner"](7, 99)
                self.assertEqual((session_owner["harness"], session_owner["id"])
                                 if session_owner else None, expected)

    def test_conflicting_local_owners_for_one_connection_fail_closed(self):
        module = load_module()
        base = {
            "client_address": "192.0.2.10", "client_port": 41000,
            "server_address": "198.51.100.20", "server_port": 22,
        }
        rows = module._deduplicate_ssh_session_bridges([
            {**base, "owner": {"kind": "session", "harness": "codex",
                                "id": "sid-one"}},
            {**base, "owner": {"kind": "session", "harness": "claude",
                                "id": "sid-two"}},
        ])
        self.assertEqual(rows, [])

    def test_probe_serializes_transient_ssh_bridge_separately_from_claims(self):
        module = load_module()
        bridge = {
            "client_address": "192.0.2.10", "client_port": 41000,
            "server_address": "198.51.100.20", "server_port": 22,
            "owner": {"kind": "session", "harness": "codex", "id": "sid-one"},
        }
        captured = {}

        def fake_remote(_host, command, *, timeout, input):
            captured["command"] = command
            captured["script"] = input
            captured["timeout"] = timeout
            payload = {"hostname": "remote", "gpus": [], "observed_at": 1.0}
            return subprocess.CompletedProcess([], 0, json.dumps(payload), "")

        with mock.patch.object(module, "remote", side_effect=fake_remote):
            row = module.probe_host("remote", {"ssh_host": "example.invalid"},
                                    owner_claims=[], ssh_session_bridges=[bridge])
        self.assertTrue(row["reachable"])
        self.assertIn("HEARTING_OWNER_CLAIMS_JSON", captured["script"])
        self.assertIn("HEARTING_SSH_SESSION_BRIDGES_JSON", captured["script"])
        self.assertIn("sid-one", captured["script"])
        self.assertEqual(captured["timeout"], module.GPU_PROBE_TIMEOUT)

    BRIDGE_CONNECTION = "192.0.2.10 41000 198.51.100.20 22"
    BRIDGE_ROW = {"client_address": "192.0.2.10", "client_port": 41000,
                  "server_address": "198.51.100.20", "server_port": 22,
                  "owner": {"kind": "session", "harness": "claude", "id": "parent-7f-session"}}

    def _bridge_probe(self, table, bridges, claims=()):
        """The probe helpers over a process table (pid -> stat, env, flags)."""
        probe = probe_namespace()
        probe["SSH_SESSION_BRIDGES"] = probe["load_ssh_session_bridges"](list(bridges))
        probe["OWNER_CLAIMS"] = list(claims)
        probe["proc_stat"] = lambda pid: dict(table[pid]["stat"]) if pid in table else None
        probe["same_euid"] = lambda pid: table.get(pid, {}).get("own", True)
        probe["identity_env"] = lambda pid: (dict(table.get(pid, {}).get("env", {}))
                                             if table.get(pid, {}).get("own", True) else {})
        probe["harness_process"] = lambda pid: table.get(pid, {}).get("harness")
        probe["channel_login_shell"] = lambda pid, start: table[pid].get("login_shell", False)
        probe["sshd_process"] = lambda pid: table.get(pid, {}).get("sshd", False)
        probe["proc_cmdline_sha256"] = lambda pid: "%064x" % pid
        return probe

    def test_bridge_claim_names_the_launched_root_and_refuses_any_other_attribution(self):
        """Only a row the live bridge alone attributes proposes a claim, for its work's root,
        and only while that root still runs under the connection's live sshd."""
        C = self.BRIDGE_CONNECTION
        D = "192.0.2.10 41001 198.51.100.20 22"

        def proc(pid, ppid, sid, env=None, start=None, **flags):
            return {"stat": {"ppid": ppid, "pgid": sid, "sid": sid,
                             "start": pid * 10 if start is None else start, "state": "S"},
                    "env": {"SSH_CONNECTION": C} if env is None else env, **flags}

        # The connection's sshd (the user-side session process): started first, no SSH_CONNECTION.
        sshd = {50: proc(50, 1, 50, env={}, start=5, sshd=True)}
        roots = {
            # sshd's channel shell (login shell, session leader) -> python -> GPU child.
            "channel login shell above": ({103: proc(103, 102, 101), 102: proc(102, 101, 101),
                                           101: proc(101, 50, 101, login_shell=True)}, 102),
            # bash exec'd into the launcher (torchrun, mp.spawn): the leader is the work.
            "exec'd leader": ({103: proc(103, 102, 102), 102: proc(102, 50, 102)}, 102),
            "the row is its own leader": ({103: proc(103, 50, 103)}, 103),
            "login shell right above the row": ({103: proc(103, 101, 101),
                                                 101: proc(101, 50, 101, login_shell=True)}, 103),
            # `& wait` keeps the channel open while nohup/setsid detach the work below it.
            "setsid below a shell": ({103: proc(103, 102, 102), 102: proc(102, 101, 102),
                                      101: proc(101, 50, 101, login_shell=True)}, 102),
            "harness process above": ({103: proc(103, 102, 101), 102: proc(102, 101, 101),
                                       101: proc(101, 50, 101, harness="claude")}, 102),
        }
        for name, (table, root) in roots.items():
            with self.subTest(root=name):
                probe = self._bridge_probe({**sshd, **table}, [self.BRIDGE_ROW])
                owner, reason, session_owner = probe["process_owner"](103, 1030)
                self.assertIsNone(reason)
                self.assertEqual(owner["source"], "ssh-connection+ancestry")
                claim = probe["bridge_claim"](103, 1030, owner, session_owner)
                self.assertEqual(claim, {
                    "root_pid": root, "root_start": root * 10,
                    "root_cmdline_sha256": "%064x" % root,
                    "owner": {"kind": "session", "harness": "claude", "id": "parent-7f-session"}})

        chain = {**sshd, 103: proc(103, 102, 101), 102: proc(102, 101, 101),
                 101: proc(101, 50, 101, login_shell=True)}

        def with_env(pid, **env):
            table = {key: dict(value) for key, value in chain.items()}
            table[pid] = {**table[pid], "env": {**table[pid]["env"], **env}}
            return table

        other_owner = {"kind": "session", "harness": "codex", "id": "other-T"}
        refusals = {
            "env alias on the row": (with_env(103, CODEX_THREAD_ID="remote-R"), [self.BRIDGE_ROW], ()),
            "env alias above": (with_env(101, CLAUDE_CODE_SESSION_ID="remote-R"),
                                [self.BRIDGE_ROW], ()),
            "existing claim on the root": (chain, [self.BRIDGE_ROW], [{
                "root_pid": 102, "root_start": 1020, "root_cmdline_sha256": "%064x" % 102,
                "owner": {"kind": "session", "harness": "codex", "id": "claimed-session"}}]),
            "two owners for one connection": (chain, [self.BRIDGE_ROW,
                                                      {**self.BRIDGE_ROW, "owner": other_owner}], ()),
            "two bridged connections": (with_env(101, SSH_CONNECTION=D), [
                self.BRIDGE_ROW, {**self.BRIDGE_ROW, "client_port": 41001, "owner": other_owner}], ()),
            "job above": (with_env(101, AGENT_DISPATCH_ATTEMPT_ID="att-remote-job"),
                          [self.BRIDGE_ROW], ()),
            "run above": (with_env(102, HEARTING_RESOURCE_RUN_ID="remote-run"), [self.BRIDGE_ROW], ()),
            "row without the connection": ({**chain, 103: {**chain[103], "env": {}}},
                                           [self.BRIDGE_ROW], ()),
            "another user's row": ({**chain, 103: {**chain[103], "own": False}}, [self.BRIDGE_ROW], ()),
            "another user above": ({**chain, 101: {**chain[101], "own": False}}, [self.BRIDGE_ROW], ()),
            "no bridge": (chain, [], ()),
            # Review A of #2429, A: a job detached long ago under session OLD (parent init,
            # its ssh gone before any probe); a later connection of session NEW reuses the
            # same local port, so the stale SSH_CONNECTION matches NEW's live bridge.
            "port reused by a later connection": (
                {103: proc(103, 1, 101), 900: proc(900, 1, 900, env={}, start=90000, sshd=True)},
                [{**self.BRIDGE_ROW, "owner": {"kind": "session", "harness": "codex",
                                               "id": "NEW-unrelated-session"}}], ()),
            "detached after the shell exited": ({**sshd, 103: proc(103, 102, 101),
                                                 102: proc(102, 1, 101)}, [self.BRIDGE_ROW], ()),
            # Review A of #2429, A2: B's connection made the tmux session; A's ssh opened a
            # window in it, so the window carries B's four-tuple under a daemonized server.
            "tmux window of another connection": (
                {**sshd, 200: proc(200, 1, 200), 201: proc(201, 200, 201, login_shell=True),
                 103: proc(103, 201, 201)},
                [self.BRIDGE_ROW, {**self.BRIDGE_ROW, "client_port": 41001,
                                   "owner": {"kind": "session", "harness": "claude",
                                             "id": "A-session-launcher"}}], ()),
            "channel of another connection": (
                {**chain, 101: proc(101, 50, 101, env={"SSH_CONNECTION": "192.0.2.99 5 198.51.100.20 22"},
                                    login_shell=True)}, [self.BRIDGE_ROW], ()),
            "sshd younger than the root": ({**chain, 50: proc(50, 1, 50, env={}, start=99999, sshd=True)},
                                           [self.BRIDGE_ROW], ()),
        }
        for name, (table, bridges, claims) in refusals.items():
            with self.subTest(refused=name):
                probe = self._bridge_probe(table, bridges, claims)
                owner, _reason, session_owner = probe["process_owner"](103, 1030)
                self.assertIsNone(probe["bridge_claim"](103, 1030, owner, session_owner))
                probe["record_bridge_claim"](103, 1030, owner, session_owner)
                self.assertEqual(probe["BRIDGE_CLAIMS"], {})

        # Two GPU children of one root propose that root once.
        table = {**chain, 104: proc(104, 102, 101)}
        probe = self._bridge_probe(table, [self.BRIDGE_ROW])
        for pid in (103, 104):
            owner, _reason, session_owner = probe["process_owner"](pid, pid * 10)
            probe["record_bridge_claim"](pid, pid * 10, owner, session_owner)
        self.assertEqual(list(probe["BRIDGE_CLAIMS"]), [(102, 1020)])

    def test_a_recorded_handover_claim_comes_before_a_probe_claim(self):
        """Review A of #2429 (🔴2): `claim` on the GPU pid after the probe claimed its root
        names the new session, with the ssh still live and after it ended."""
        module = load_module()
        C = self.BRIDGE_CONNECTION

        def proc(pid, ppid, sid, **flags):
            return {"stat": {"ppid": ppid, "pgid": sid, "sid": sid, "start": pid * 10,
                             "state": "S"}, "env": {"SSH_CONNECTION": C}, **flags}

        # zsh login shell 101 -> `bash train.sh` 102 -> python 103 (GPU), under sshd 50.
        table = {50: {**proc(50, 1, 50, sshd=True), "env": {}},
                 101: proc(101, 50, 101, login_shell=True), 102: proc(102, 101, 101),
                 103: proc(103, 102, 101)}
        probe = self._bridge_probe(table, [self.BRIDGE_ROW])
        owner, _reason, session_owner = probe["process_owner"](103, 1030)
        auto = probe["bridge_claim"](103, 1030, owner, session_owner)
        self.assertEqual(auto["root_pid"], 102)
        auto = {**auto, "host": "gpu", "recorded_by": "probe-ssh-bridge"}
        handover = {"host": "gpu", "root_pid": 103, "root_start": 1030,
                    "root_cmdline_sha256": "%064x" % 103,
                    "owner": {"kind": "session", "harness": "codex", "id": "B-took-over"}}
        for live in (True, False):
            with self.subTest(ssh_live=live):
                probe = self._bridge_probe(table, [self.BRIDGE_ROW] if live else [], [auto])
                owner, reason, _session_owner = probe["process_owner"](103, 1030)
                self.assertEqual(((owner or {}).get("id"), (owner or {}).get("source"), reason),
                                 ("parent-7f-session", "persistent-claim+ancestry", None))
                probe = self._bridge_probe(table, [self.BRIDGE_ROW] if live else [],
                                           [auto, handover])
                owner, reason, session_owner = probe["process_owner"](103, 1030)
                self.assertEqual(((owner or {}).get("id"), (owner or {}).get("source"), reason),
                                 ("B-took-over", "persistent-claim+ancestry", None))
                self.assertEqual((session_owner or {}).get("id"), "B-took-over")
                # Two recorded claims that disagree stay ambiguous, as before.
                rival = {**handover, "root_pid": 102, "root_start": 1020,
                         "root_cmdline_sha256": "%064x" % 102,
                         "owner": {"kind": "session", "harness": "claude", "id": "C-also"}}
                probe = self._bridge_probe(table, [self.BRIDGE_ROW] if live else [],
                                           [auto, handover, rival])
                owner, reason, _session_owner = probe["process_owner"](103, 1030)
                self.assertEqual((owner, reason), (None, "ambiguous-session"))
        self.assertEqual(probe_namespace()["PROBE_CLAIM_RECORDER"], module.BRIDGE_CLAIM_RECORDER)

    def test_channel_login_shell_reads_the_account_shell_and_exact_start(self):
        import pwd
        shell = pwd.getpwuid(os.geteuid()).pw_shell
        if not shell or not os.access(shell, os.X_OK) or Path(shell).name in {"nologin", "false"}:
            self.skipTest("this account has no runnable login shell")
        probe = probe_namespace()
        leader = subprocess.Popen([shell, "-c", "sleep 30; :"], stdin=subprocess.DEVNULL,
                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                  start_new_session=True)
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"],
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            leader_start = probe["proc_stat"](leader.pid)["start"]
            child_start = probe["proc_stat"](child.pid)["start"]
            self.assertTrue(probe["channel_login_shell"](leader.pid, leader_start))
            self.assertFalse(probe["channel_login_shell"](leader.pid, leader_start + 1))
            self.assertFalse(probe["channel_login_shell"](child.pid, child_start))
        finally:
            os.killpg(leader.pid, signal.SIGTERM)
            leader.wait(timeout=2)
            terminate_and_reap(child)

    def test_probe_records_a_bridge_attributed_root_once_and_keeps_it_after_ssh_ends(self):
        """(a) one claim while the ssh is live, the same session after it ends;
        (c) a reused root PID is not attributed by that claim; (d) no rewrite;
        a ControlMaster connection forms no bridge and records nothing."""
        module = load_module()
        fakebin = self.root / "bridge-bin"
        fakebin.mkdir()
        fake_smi = fakebin / "nvidia-smi"
        fake_smi.write_text(
            "#!/usr/bin/env python3\n"
            "import os, sys\n"
            "if any(a.startswith('--query-gpu=') for a in sys.argv):\n"
            " print('0, GPU-A, NVIDIA A100, 61, 40960, 12288')\n"
            "else:\n"
            " print('GPU-A, %s, python, 12288' % os.environ['BRIDGED_GPU_PID'])\n",
            encoding="utf-8")
        fake_smi.chmod(0o755)
        identity = ({key for key, _harness in module.SESSION_ENV_KEYS}
                    | {"AGENT_DISPATCH_ATTEMPT_ID", "AGENT_DISPATCH_SELF_SLUG",
                       "HEARTING_COMPUTE_RUN_ID", "HEARTING_RESOURCE_RUN_ID", "SSH_CONNECTION"})
        clean = {key: value for key, value in os.environ.items() if key not in identity}
        gpu_pid_file = self.root / "bridged-gpu.pid"
        root_code = ("import pathlib, subprocess, sys; "
                     "gpu = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)']); "
                     "pathlib.Path(sys.argv[1]).write_text(str(gpu.pid)); gpu.wait()")
        # The remote work as an ssh channel leaves it: its own session, no session variable,
        # only the transport's SSH_CONNECTION.
        root = subprocess.Popen([sys.executable, "-c", root_code, str(gpu_pid_file)],
                                env={**clean, "SSH_CONNECTION": self.BRIDGE_CONNECTION},
                                start_new_session=True)
        try:
            for _ in range(200):
                if gpu_pid_file.is_file() and gpu_pid_file.read_text():
                    break
                time.sleep(0.01)
            gpu_pid = int(gpu_pid_file.read_text())
            # The fixture root's parent plays the connection's live `sshd-session`.
            proc_root = controlled_proc_root(self.root, [root, SimpleNamespace(pid=gpu_pid)],
                                             parent_name="sshd-session")
            probe_env = {**clean, "BRIDGED_GPU_PID": str(gpu_pid),
                         "PATH": str(fakebin) + os.pathsep + clean.get("PATH", "")}

            def fake_remote(_host, command, *, timeout, input):
                self.assertEqual(command, "bash -s")
                done = subprocess.run(["bash", "-s"], input=input, text=True,
                                      capture_output=True, env=probe_env, timeout=timeout)
                return done

            ssh_proc = self.root / "local-proc"
            collect = module.collect_ssh_session_bridges
            local_ssh = {"PATH": "/usr/bin", "CLAUDE_CODE_SESSION_ID": "parent-7f-session"}
            client, server = ("192.0.2.10", 41000), ("198.51.100.20", 22)
            run_root = self.root / "bridge-runs"
            run_root.mkdir()
            claims_path = run_root / module.OWNER_CLAIMS
            selected = [("gpu", {"ssh_host": "gpu.invalid"})]

            def probe():
                with mock.patch.object(module, "PROBE_SCRIPT", module.PROBE_SCRIPT.replace(
                        'Path("/proc")', f"Path({str(proc_root)!r})")), \
                        mock.patch.object(module, "remote", side_effect=fake_remote), \
                        mock.patch.object(module, "collect_ssh_session_bridges",
                                          side_effect=lambda: collect(ssh_proc)):
                    rows = module._probe_selected(selected, run_root)
                self.assertTrue(rows[0]["reachable"], rows)
                self.assertNotIn("_ssh_bridge_claims", rows[0])
                return rows[0]["gpus"][0]["processes"][0]

            # A ControlMaster-held connection: no bridge, so nothing to record.
            write_ssh_client(ssh_proc, local_ssh, client, server, control_master=True)
            row = probe()
            self.assertIsNone(row.get("session_owner"))
            self.assertFalse(claims_path.exists())
            shutil.rmtree(ssh_proc)

            write_ssh_client(ssh_proc, local_ssh, client, server)
            row = probe()
            self.assertEqual((row["session_owner"]["id"], row["session_owner"]["source"]),
                             ("parent-7f-session", "ssh-connection+ancestry"))
            claims = json.loads(claims_path.read_text())["claims"]
            root_start = int((proc_root / str(root.pid) / "stat").read_text()
                             .rsplit(")", 1)[1].split()[19])
            self.assertEqual(len(claims), 1)
            self.assertEqual({key: claims[0][key] for key in
                              ("host", "root_pid", "root_start", "root_cmdline_sha256", "owner")}, {
                "host": "gpu", "root_pid": root.pid, "root_start": root_start,
                "root_cmdline_sha256": hashlib.sha256(
                    Path(f"/proc/{root.pid}/cmdline").read_bytes()).hexdigest(),
                "owner": {"kind": "session", "harness": "claude", "id": "parent-7f-session",
                          "label": "claude:parent-7"}})
            written = claims_path.stat()

            # The same bridge on the next probe: the claim now attributes it, nothing is rewritten.
            row = probe()
            self.assertEqual((row["session_owner"]["id"], row["session_owner"]["source"]),
                             ("parent-7f-session", "persistent-claim+ancestry"))
            # The ssh client ends: no bridge, the claim keeps the session.
            shutil.rmtree(ssh_proc)
            row = probe()
            self.assertEqual((row["owner"]["id"], row["session_owner"]["id"],
                              row["session_owner"]["source"]),
                             ("parent-7f-session", "parent-7f-session", "persistent-claim+ancestry"))
            self.assertEqual((claims_path.stat().st_mtime_ns, claims_path.stat().st_ino),
                             (written.st_mtime_ns, written.st_ino))

            # The root PID now names another process (a new start): the old claim does not attach.
            stat_path = proc_root / str(root.pid) / "stat"
            prefix, suffix = stat_path.read_text().rsplit(")", 1)
            fields = suffix.split()
            fields[19] = str(root_start + 7)
            stat_path.write_text(prefix + ") " + " ".join(fields) + "\n")
            row = probe()
            self.assertIsNone(row["owner"])
            self.assertIsNone(row.get("session_owner"))
            self.assertEqual(row["attribution_reason"], "no-exact-owner")
            # A live bridge for that new process records its own claim beside the old one.
            write_ssh_client(ssh_proc, {"PATH": "/usr/bin", "CODEX_THREAD_ID": "next-session"},
                             client, server)
            row = probe()
            self.assertEqual(row["session_owner"]["id"], "next-session")
            claims = json.loads(claims_path.read_text())["claims"]
            self.assertEqual([(claim["root_start"], claim["owner"]["id"]) for claim in claims],
                             [(root_start, "parent-7f-session"), (root_start + 7, "next-session")])
        finally:
            os.killpg(root.pid, signal.SIGTERM)
            root.wait(timeout=2)

    def test_bridge_claim_write_never_replaces_a_claim_or_changes_the_probe(self):
        """(b) an existing claim is kept; (d) a known claim is not rewritten;
        (e) a failed or refused write leaves the probe rows as they were."""
        module = load_module()
        proposal = {"root_pid": 4242, "root_start": 777, "root_cmdline_sha256": "ab" * 32,
                    "owner": {"kind": "session", "harness": "claude", "id": "parent-7f-session"}}

        def fake_remote(_host, _command, *, timeout, input):
            payload = {"hostname": "gpu", "gpus": [], "observed_at": 1.0,
                       "ssh_bridge_claims": [proposal]}
            return subprocess.CompletedProcess([], 0, json.dumps(payload), "")

        def probe(run_root, bridges=(self.BRIDGE_ROW,)):
            with mock.patch.object(module, "remote", side_effect=fake_remote), \
                    mock.patch.object(module, "collect_ssh_session_bridges",
                                      return_value=list(bridges)):
                return module._probe_selected([("gpu", {"ssh_host": "gpu.invalid"})], run_root)

        expected = probe(None)
        self.assertNotIn("_ssh_bridge_claims", expected[0])
        expected[0].pop("observed_at")

        def same_rows(rows):
            self.assertEqual([{k: v for k, v in row.items() if k != "observed_at"} for row in rows],
                             expected)

        run_root = self.root / "write-runs"
        run_root.mkdir()
        claims_path = run_root / module.OWNER_CLAIMS
        same_rows(probe(run_root))
        claims = json.loads(claims_path.read_text())["claims"]
        self.assertEqual([(claim["host"], claim["root_pid"], claim["owner"]["id"],
                           claim["recorded_by"]) for claim in claims],
                         [("gpu", 4242, "parent-7f-session", "probe-ssh-bridge")])
        with mock.patch.object(module, "_write_claims", wraps=module._write_claims) as write:
            same_rows(probe(run_root))
            # Another process recorded it after this probe read the claims: still no rewrite.
            with mock.patch.object(module, "_load_claims", return_value=[]):
                same_rows(probe(run_root))
        write.assert_not_called()

        held = {"schema_version": 1, "claims": [{
            "host": "gpu", "root_pid": 4242, "root_start": 777, "root_cmdline_sha256": "cd" * 32,
            "owner": {"kind": "session", "harness": "codex", "id": "claimed-session",
                      "label": "codex:claimed-"}}]}
        unreadable = "{not json"
        for name, content in (("held claim", json.dumps(held)), ("unreadable record", unreadable)):
            with self.subTest(record=name):
                claims_path.write_text(content)
                same_rows(probe(run_root))
                self.assertEqual(claims_path.read_text(), content)

        claims_path.unlink()
        with mock.patch.object(module, "_write_claims", side_effect=OSError("read-only")):
            same_rows(probe(run_root))
        self.assertFalse(claims_path.exists())
        missing = self.root / "missing-runs"
        same_rows(probe(missing))
        self.assertFalse(missing.exists())
        # A proposal whose owner is not among the bridges this probe sent is ignored.
        same_rows(probe(run_root, bridges=[{**self.BRIDGE_ROW, "owner": {
            "kind": "session", "harness": "codex", "id": "someone-else"}}]))
        self.assertFalse(claims_path.exists())
        for bad in ({"root_pid": 0}, {"root_start": -1}, {"root_cmdline_sha256": "ab"},
                    {"owner": {"kind": "session", "harness": "claude", "id": " padded"}}):
            with self.subTest(bad=bad):
                self.assertEqual(module._bridge_claim_proposals(
                    "gpu", [{**proposal, **bad}], [self.BRIDGE_ROW]), [])

    def test_bridge_claim_write_skips_a_busy_lock_and_keeps_recorded_claims_at_the_cap(self):
        """Review A of #2429 (🟡1, 🟡2): a held claim lock never stalls the probe, and at the
        1024-row cap probe-recorded claims go first, never a claim a person recorded."""
        module = load_module()
        proposal = {"root_pid": 4242, "root_start": 777, "root_cmdline_sha256": "ab" * 32,
                    "owner": {"kind": "session", "harness": "claude", "id": "parent-7f-session"}}

        def fake_remote(_host, _command, *, timeout, input):
            payload = {"hostname": "gpu", "gpus": [], "observed_at": 1.0,
                       "ssh_bridge_claims": [proposal]}
            return subprocess.CompletedProcess([], 0, json.dumps(payload), "")

        def probe(run_root):
            with mock.patch.object(module, "remote", side_effect=fake_remote), \
                    mock.patch.object(module, "collect_ssh_session_bridges",
                                      return_value=[self.BRIDGE_ROW]):
                return module._probe_selected([("gpu", {"ssh_host": "gpu.invalid"})], run_root)

        run_root = self.root / "lock-runs"
        run_root.mkdir()
        claims_path = run_root / module.OWNER_CLAIMS
        holder = subprocess.Popen(
            [sys.executable, "-c",
             "import fcntl, sys, time; handle = open(sys.argv[1], 'a+'); "
             "fcntl.flock(handle, fcntl.LOCK_EX); print('held', flush=True); time.sleep(30)",
             str(run_root / module.OWNER_CLAIMS_LOCK)],
            stdout=subprocess.PIPE, text=True)
        try:
            self.assertEqual(holder.stdout.readline().strip(), "held")
            began = time.monotonic()
            rows = probe(run_root)
            self.assertLess(time.monotonic() - began, 2.0)
            self.assertTrue(rows[0]["reachable"])
            self.assertFalse(claims_path.exists())
        finally:
            terminate_and_reap(holder)
        probe(run_root)
        self.assertEqual([claim["root_pid"] for claim in
                          json.loads(claims_path.read_text())["claims"]], [4242])

        def recorded(index):
            return {"host": "gpu", "root_pid": 10 + index, "root_start": index,
                    "root_cmdline_sha256": "cd" * 32,
                    "owner": {"kind": "session", "harness": "codex", "id": "manual-%d" % index}}

        def probe_recorded(index):
            return {**recorded(index), "recorded_by": module.BRIDGE_CLAIM_RECORDER}

        def write(rows):
            claims_path.write_text(json.dumps({"schema_version": 1, "claims": rows}))

        # Full of recorded claims: the probe's claim is not added and nothing is rewritten.
        full = [recorded(index) for index in range(module.OWNER_CLAIMS_MAX)]
        write(full)
        before = claims_path.read_bytes()
        probe(run_root)
        self.assertEqual(claims_path.read_bytes(), before)
        # The oldest probe-recorded claim makes room; every recorded claim stays.
        write([probe_recorded(5000)] + full[1:])
        probe(run_root)
        after = json.loads(claims_path.read_text())["claims"]
        self.assertEqual(len(after), module.OWNER_CLAIMS_MAX)
        self.assertEqual(after[:-1], full[1:])
        self.assertEqual((after[-1]["root_pid"], after[-1]["recorded_by"]),
                         (4242, module.BRIDGE_CLAIM_RECORDER))
        # A person's `claim` at the cap also drops a probe-recorded claim, even a newer one.
        write(full[1:] + [probe_recorded(5000)])
        module._record_claim(run_root, recorded(7000))
        after = json.loads(claims_path.read_text())["claims"]
        self.assertEqual(after, full[1:] + [recorded(7000)])

    def test_options_before_the_separator_are_not_swallowed(self):
        # argparse.REMAINDER would capture --name/--dry-run as part of the
        # command; the separator has to be split off before parsing.
        result = self.run_tool("run", "here", "--name", "label", "--dry-run",
                               "--", "echo", "hello")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("-label", result.stdout)
        self.assertIn("would run: echo hello", result.stdout)
        self.assertFalse(self.run_root.exists(), "dry run created state")

    def test_local_run_records_log_and_exit_code(self):
        result = self.run_tool("run", "here", "--name", "ok", "--",
                               "bash", "-c", "echo 'quoted output'; exit 0")
        self.assertEqual(result.returncode, 0, result.stderr)
        run_id = result.stdout.split()[1]
        log = self.run_root / run_id / "log"
        for _ in range(50):
            if (self.run_root / run_id / "exit_code").is_file():
                break
            time.sleep(0.1)
        self.assertEqual(log.read_text(encoding="utf-8").strip(), "quoted output")
        self.assertEqual(
            (self.run_root / run_id / "exit_code").read_text(encoding="utf-8").strip(),
            "0")
        listed = json.loads(self.run_tool("runs", "--json").stdout)
        self.assertEqual(listed[0]["run_id"], run_id)
        self.assertEqual(listed[0]["state"], "finished")
        tail = self.run_tool("tail", run_id)
        self.assertIn("quoted output", tail.stdout)
        self.assertIn("exit 0", tail.stdout)

    def test_a_run_waited_for_ends_with_its_own_exit_code(self):
        started = self.run_tool("run", "here", "--", "bash", "-c", "exit 7")
        self.assertEqual(started.returncode, 0, started.stderr)     # without --wait: only that it started
        waited = self.run_tool("run", "here", "--wait", "--", "bash", "-c", "exit 7")
        self.assertEqual((waited.returncode, waited.stdout.split()[0]), (7, "started"), waited.stderr)

    def test_a_smoke_check_on_a_host_passes_only_when_the_run_itself_did(self):
        # Eight checks of December were attested as passed seconds before their runs had ended.
        source, output = self.root / "batch.py", self.root / "smoke.json"
        source.write_text("pass\n", encoding="utf-8")
        for code, status in ((0, "passed"), (7, "failed")):
            with self.subTest(code=code):
                result = subprocess.run(
                    [sys.executable, str(ROOT.parent / "tools/smoke-attestation.py"), "attest", "--input", str(source),
                     "--cwd", str(self.root), "--output", str(output), "--", sys.executable, str(TOOL), "run", "here",
                     "--gpus", "", "--", "bash", "-c", f"exit {code}"], text=True, capture_output=True, env=self.env)
                said = json.loads(output.read_text(encoding="utf-8"))
                self.assertEqual((result.returncode, said["exit_code"], said["status"]), (code, code, status),
                                 result.stderr)

    def test_waiting_looks_until_the_code_is_there_and_ends_when_the_run_is_gone(self):
        module, run_dir = load_module(), self.root / "one-run"
        run_dir.mkdir()
        slept = []

        def later(seconds):
            slept.append(seconds)
            if len(slept) == 3:
                (run_dir / "exit_code").write_text("5\n", encoding="utf-8")
        with mock.patch.object(module, "_run_session_alive", return_value=None):
            self.assertEqual(module._run_end(run_dir, sleep=later), 5)
        (run_dir / "exit_code").unlink()
        for kept_there, end in ((9, 9), (None, 1)):
            with self.subTest(kept_there=kept_there), contextlib.redirect_stderr(io.StringIO()) as said, \
                    mock.patch.object(module, "_run_session_alive", return_value=False), \
                    mock.patch.object(module, "_host_exit_code", return_value=kept_there):
                self.assertEqual(module._run_end(run_dir, sleep=lambda seconds: None), end)
                self.assertEqual("ended without an exit code" in said.getvalue(), kept_there is None)

    def test_a_code_kept_under_the_hosts_own_path_is_read_there(self):
        # A host whose runs see the shared folder at another path (`path_namespace`) keeps it at the source path.
        seen, there = self.root / "seen", self.root / "there"
        self.config.write_text(
            f"schema_version: 1\nrun_root: {seen}/runs\nhosts:\n  far:\n    ssh_host: 203.0.113.7\n"
            f"    path_namespace:\n      {seen}: {there}\n", encoding="utf-8")
        run_dir = seen / "runs/one"
        for folder in (run_dir, there / "runs/one"):
            folder.mkdir(parents=True)
        (run_dir / "meta.json").write_text(json.dumps({"host": "far", "run_id": "one"}), encoding="utf-8")
        (there / "runs/one/exit_code").write_text("0\n", encoding="utf-8")
        module = load_module()

        def on_host(host, script, **options):
            return subprocess.run(["bash", "-c", script], text=True, capture_output=True)
        with mock.patch.dict(os.environ, {"COMPUTE_HOSTS_CONFIG": str(self.config)}), \
                mock.patch.object(module, "remote", side_effect=on_host), \
                mock.patch.object(module, "_run_session_alive", return_value=False):
            self.assertEqual(module._run_end(run_dir, sleep=lambda seconds: None), 0)

    def test_a_fixture_run_from_an_agent_session_neither_attributes_nor_notifies(self):
        # C-W7: run from an agent pane, this fixture used to attribute its run to
        # that session's real route and leave a runner notifying the real pane.
        with mock.patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": "live-session-c-w7",
                                          "HERDR_PANE_ID": "fixture-pane-not-real"}):
            self.tearDown()
            self.setUp()
        result = self.run_tool("run", "here", "--name", "ok", "--", "bash", "-c", "exit 0")
        self.assertEqual(result.returncode, 0, result.stderr)
        run_id = result.stdout.split()[1]
        meta = json.loads((self.run_root / run_id / "meta.json").read_text(encoding="utf-8"))
        provenance = meta.get("provenance") or {}
        self.assertFalse(provenance.get("session"), provenance)
        self.assertFalse(provenance.get("route"), provenance)
        for _ in range(50):
            if (self.run_root / run_id / "exit_code").is_file():
                break
            time.sleep(0.1)
        self.assertFalse((self.root / "state" / "dispatch" / "pending-delivery").exists())

    def test_local_run_exports_exact_compute_identity(self):
        result = self.run_tool(
            "run", "here", "--name", "identity", "--", "bash", "-c",
            "printf '%s|%s' \"$HEARTING_COMPUTE_RUN_ID\" \"$HEARTING_COMPUTE_HOST\"",
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        run_id = result.stdout.split()[1]
        exit_path = self.run_root / run_id / "exit_code"
        for _ in range(50):
            if exit_path.is_file():
                break
            time.sleep(0.1)
        log = (self.run_root / run_id / "log").read_text(encoding="utf-8")
        self.assertEqual(log, f"{run_id}|here")

    def test_tmux_run_pins_launcher_session_over_stale_server_environment(self):
        fakebin = self.root / "tmux-bin"
        install_fake_tmux(fakebin, stale_environment={
            "CODEX_THREAD_ID": "stale-thread",
            "CODEX_SESSION_ID": "other-stale",
            "CLAUDE_CODE_SESSION_ID": "stale-claude",
        })
        session_keys = {key for key, _harness in load_module().SESSION_ENV_KEYS}
        env = {key: value for key, value in self.env.items()
               if key not in session_keys
               and key not in ("AGENT_HOME", "CLAUDE_HOME",
                               "AGENT_DISPATCH_ATTEMPT_ID", "AGENT_DISPATCH_JOBS")}
        for key in tuple(env):
            if (key.startswith("AGENT_DISPATCH_")
                    or key in ("AGENT_OWNER_ROUTE_FILE", "AGENT_ROUTE_FILE",
                               "AGENT_SESSION_ROLE", "FLEET_ROUTE_CHAIN_DIR",
                               "FLEET_TITLE_REFRESH")):
                env.pop(key, None)
        empty_home = self.root / "empty-home"
        empty_home.mkdir(exist_ok=True)
        env.update({
            "AGENT_DISPATCH_DEPTH": "0",
            "HOME": str(empty_home),
            "XDG_DATA_HOME": str(empty_home / ".local" / "share"),
            "XDG_STATE_HOME": str(empty_home / ".local" / "state"),
            "PATH": str(fakebin) + os.pathsep + os.environ["PATH"],
            "CODEX_THREAD_ID": "launch-thread",
        })
        result = subprocess.run(
            [sys.executable, str(TOOL), "run", "here", "--gpus", "", "--name", "tmux-owner",
             "--", "bash", "-c",
             "printf '%s|%s|%s' \"$CODEX_THREAD_ID\" "
             "\"${CODEX_SESSION_ID-}\" \"${CLAUDE_CODE_SESSION_ID-}\""],
            text=True, capture_output=True, env=env,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        run_id = result.stdout.split()[1]
        log = (self.run_root / run_id / "log").read_text(encoding="utf-8")
        self.assertEqual(log, "launch-thread||")
        meta = json.loads((self.run_root / run_id / "meta.json").read_text())
        self.assertEqual(meta["tmux_transport"]["kind"], "hearting-tmux-v1")

    def test_conflicting_launcher_sessions_fail_closed_in_nohup_payload(self):
        fakebin = self.root / "nohup-bin"
        fakebin.mkdir()
        for command in ("bash", "id", "mkdir", "nohup", "setsid", "python3", "sh", "tr"):
            target = Path("/usr/bin") / command
            if not target.exists():
                target = Path("/bin") / command
            (fakebin / command).symlink_to(target)
        clean = {key: value for key, value in self.env.items()
                 if key not in dict(load_module().SESSION_ENV_KEYS)}
        env = {**clean, "PATH": str(fakebin),
               "CODEX_THREAD_ID": "conflicting-codex",
               "CLAUDE_CODE_SESSION_ID": "conflicting-claude"}
        result = subprocess.run(
            [sys.executable, str(TOOL), "run", "here", "--gpus", "", "--name", "nohup-owner",
             "--", "bash", "-c",
             "printf '%s|%s' \"${CODEX_THREAD_ID-}\" "
             "\"${CLAUDE_CODE_SESSION_ID-}\""],
            text=True, capture_output=True, env=env,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        run_id = result.stdout.split()[1]
        exit_path = self.run_root / run_id / "exit_code"
        for _ in range(50):
            if exit_path.is_file():
                break
            time.sleep(0.1)
        log = (self.run_root / run_id / "log").read_text(encoding="utf-8")
        self.assertEqual(log, "|")

    def test_failure_exit_code_is_preserved(self):
        result = self.run_tool("run", "here", "--", "bash", "-c", "exit 7")
        run_id = result.stdout.split()[1]
        for _ in range(50):
            if (self.run_root / run_id / "exit_code").is_file():
                break
            time.sleep(0.1)
        self.assertEqual(
            (self.run_root / run_id / "exit_code").read_text(encoding="utf-8").strip(),
            "7")

    def test_workdir_run_keeps_state_under_the_run_root(self):
        workdir = self.root / "workdir"
        workdir.mkdir()
        result = self.run_tool(
            "run", "here", "--cwd", str(workdir), "--",
            "bash", "-c", "pwd; exit 7",
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        run_id = result.stdout.split()[1]
        exit_path = self.run_root / run_id / "exit_code"
        for _ in range(50):
            if exit_path.is_file():
                break
            time.sleep(0.1)
        self.assertEqual(exit_path.read_text(encoding="utf-8").strip(), "7")
        self.assertEqual(
            (self.run_root / run_id / "log").read_text(encoding="utf-8").strip(),
            str(workdir),
        )
        self.assertFalse((workdir / "exit_code").exists())

    def test_two_launches_in_one_second_get_separate_directories(self):
        module = load_module()
        import datetime
        now = datetime.datetime(2026, 8, 21, 13, 48, 0)
        self.run_root.mkdir(parents=True, exist_ok=True)
        first = module._run_id("here", "x", now, run_root=self.run_root)
        (self.run_root / first).mkdir()
        second = module._run_id("here", "x", now, run_root=self.run_root)
        self.assertNotEqual(first, second)

    def test_conda_env_requires_a_declared_root(self):
        result = self.run_tool("run", "here", "--env", "someenv", "--dry-run",
                               "--", "true")
        self.assertEqual(result.returncode, 2)
        self.assertIn("conda root", result.stderr)

    def test_gpu_selection_and_workdir_reach_the_command(self):
        module = load_module()
        observation = {"reachable": True, "gpus": [{"index": 1, "free_mib": 100,
                        "utilization_gpu_pct": 0, "processes": []}]}
        out = io.StringIO()
        with mock.patch.object(module, "load_config", return_value={"run_root": self.run_root,
             "hosts": {"here": {"ssh_host": "local"}}}), \
             mock.patch.object(module, "_run_gpu_observation", return_value=observation), \
             mock.patch("sys.stdout", out):
            self.assertEqual(module.main(["run", "here", "--gpus", "1", "--cwd", str(self.root),
                                         "--dry-run", "--", "true"]), 0)
        self.assertIn("CUDA_VISIBLE_DEVICES=1", out.getvalue())
        self.assertIn(f"cd {self.root}", out.getvalue())

    def test_host_probes_run_in_parallel_and_keep_inventory_order(self):
        module = load_module()
        barrier = threading.Barrier(3, timeout=1.0)

        def fake_probe(name, _host, _claims, _bridges):
            barrier.wait()
            return {"host": name, "reachable": True, "gpus": []}

        selected = [(name, {"ssh_host": "local"}) for name in ("a", "b", "c")]
        with mock.patch.object(module, "probe_host", side_effect=fake_probe), \
                mock.patch.object(module, "collect_ssh_session_bridges", return_value=[]):
            rows = module._probe_selected(selected)
        self.assertEqual([row["host"] for row in rows], ["a", "b", "c"])

    def test_gpu_probe_keeps_multi_gpu_processes_and_refuses_ambiguous_sessions(self):
        module = load_module()
        fakebin = self.root / "bin"
        fakebin.mkdir()
        fake_smi = fakebin / "nvidia-smi"
        fake_smi.write_text(
            "#!/usr/bin/env python3\n"
            "import json, os, sys\n"
            "if any(a.startswith('--query-gpu=') for a in sys.argv):\n"
            " print('0, GPU-A, NVIDIA A100, 42, 40960, 12288')\n"
            " print('1, GPU-B, NVIDIA A100, N/A, 40960, 2048')\n"
            "else:\n"
            " for row in json.loads(os.environ['FAKE_GPU_PROCESSES']): print(', '.join(map(str,row)))\n",
            encoding="utf-8",
        )
        fake_smi.chmod(0o755)

        identity_keys = {
            "AGENT_DISPATCH_ATTEMPT_ID", "AGENT_DISPATCH_SELF_SLUG",
            "HEARTING_COMPUTE_RUN_ID", "HEARTING_COMPUTE_HOST",
            "CLAUDE_CODE_SESSION_ID", "CODEX_THREAD_ID", "CODEX_SESSION_ID",
            "OPENCODE_SESSION_ID",
        }
        clean = {key: value for key, value in os.environ.items() if key not in identity_keys}
        processes = []

        def launch_fixture(process_env, *, stdout=None):
            process = subprocess.Popen(
                [sys.executable, "-c", "import time; time.sleep(10)"],
                env=process_env, stdout=stdout or subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            processes.append(process)
            return process

        try:
            log = self.root / "train.log"
            log.write_text("Epoch 3/200\nTRAIN: 50% loss=0.5\n")
            with log.open("ab") as output:
                run_proc = launch_fixture(
                    {**clean, "HEARTING_COMPUTE_RUN_ID": "gpu-run-7",
                     "HEARTING_COMPUTE_HOST": "gpu"}, stdout=output)
            ambiguous_proc = launch_fixture(
                {**clean, "CODEX_THREAD_ID": "same-session-token",
                 "CLAUDE_CODE_SESSION_ID": "same-session-token"})
            job_proc = launch_fixture(
                {**clean, "AGENT_DISPATCH_ATTEMPT_ID": unique_attempt_id("att-42"),
                 "AGENT_DISPATCH_SELF_SLUG": "train-test",
                 "HEARTING_COMPUTE_RUN_ID": "shadowed-run"})
            session_proc = launch_fixture(
                {**clean, "CODEX_THREAD_ID": "codex-exact-session"})
            probe = probe_namespace()
            proc_starts = {}
            for process in processes:
                observed = probe["proc_stat"](process.pid)
                self.assertIsNotNone(observed, process.pid)
                proc_starts[process.pid] = observed["start"]
            proc_root = controlled_proc_root(self.root, processes)
            env = {
                **clean,
                "PATH": str(fakebin) + os.pathsep + os.environ.get("PATH", ""),
                "FAKE_GPU_PROCESSES": json.dumps([
                    ["GPU-A", run_proc.pid, "python", 8192],
                    ["GPU-A", ambiguous_proc.pid, "python", 2048],
                    ["GPU-B", job_proc.pid, "python", 1024],
                    ["GPU-B", session_proc.pid, "python", 512],
                ]),
            }
            probe_script = module.PROBE_SCRIPT.replace(
                'Path("/proc")', f"Path({str(proc_root)!r})")
            self.assertNotEqual(probe_script, module.PROBE_SCRIPT)
            result = subprocess.run(
                ["bash", "-c", probe_script], text=True, capture_output=True,
                env=env, timeout=5,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            payload = json.loads(result.stdout)
        finally:
            for process in processes:
                terminate_and_reap(process)

        self.assertEqual([gpu["index"] for gpu in payload["gpus"]], [0, 1])
        first, second = payload["gpus"]
        for gpu in payload["gpus"]:
            for process in gpu["processes"]:
                self.assertNotIn("progress", process)
        self.assertEqual(len(first["processes"]), 2)
        by_pid = {row["pid"]: row for row in first["processes"]}
        self.assertEqual(by_pid[run_proc.pid]["owner"]["kind"], "run")
        self.assertEqual(by_pid[run_proc.pid]["owner"]["label"], "run:gpu-run-7")
        self.assertEqual(by_pid[run_proc.pid]["proc_start"], proc_starts[run_proc.pid])
        self.assertIsNone(by_pid[ambiguous_proc.pid]["owner"])
        self.assertEqual(by_pid[ambiguous_proc.pid]["attribution_reason"],
                         "ambiguous-session")
        self.assertEqual(by_pid[ambiguous_proc.pid]["proc_start"],
                         proc_starts[ambiguous_proc.pid])
        second_by_pid = {row["pid"]: row for row in second["processes"]}
        self.assertEqual(second_by_pid[job_proc.pid]["owner"]["kind"], "job")
        self.assertEqual(second_by_pid[job_proc.pid]["owner"]["label"], "job:train-test")
        self.assertEqual(second_by_pid[job_proc.pid]["proc_start"],
                         proc_starts[job_proc.pid])
        self.assertEqual(second_by_pid[session_proc.pid]["owner"]["kind"], "session")
        self.assertEqual(second_by_pid[session_proc.pid]["owner"]["label"], "codex:codex-ex")
        self.assertEqual(second_by_pid[session_proc.pid]["proc_start"],
                         proc_starts[session_proc.pid])
        self.assertIsInstance(payload["cpu_count"], int)
        self.assertGreater(payload["cpu_count"], 0)
        self.assertGreaterEqual(payload["cpu_utilization_pct"], 0)
        self.assertLessEqual(payload["cpu_utilization_pct"], 100)
        self.assertEqual(len(payload["cpu_thread_utilization_pct"]),
                         payload["cpu_count"])
        self.assertTrue(all(value is None or isinstance(value, int)
                            for value in payload["cpu_thread_utilization_pct"]))
        self.assertTrue(all(value is None or 0 <= value <= 100
                            for value in payload["cpu_thread_utilization_pct"]))
        for key in ("memory_total_mib", "memory_used_mib",
                    "swap_total_mib", "swap_used_mib"):
            self.assertTrue(payload[key] is None or isinstance(payload[key], int))
        self.assertGreater(payload["memory_total_mib"], 0)
        self.assertGreaterEqual(payload["memory_used_mib"], 0)

    def _probe_with_fake_smi(self, processes_rows, bin_name):
        module = load_module()
        fakebin = self.root / bin_name
        fakebin.mkdir()
        fake_smi = fakebin / "nvidia-smi"
        fake_smi.write_text(
            "#!/usr/bin/env python3\n"
            "import json, os, sys\n"
            "if any(a.startswith('--query-gpu=') for a in sys.argv):\n"
            " print('0, GPU-A, NVIDIA A100, 42, 40960, 12288')\n"
            "else:\n"
            " for row in json.loads(os.environ['FAKE_GPU_PROCESSES']): print(', '.join(map(str,row)))\n",
            encoding="utf-8",
        )
        fake_smi.chmod(0o755)
        env = {
            **os.environ,
            "PATH": str(fakebin) + os.pathsep + os.environ.get("PATH", ""),
            "FAKE_GPU_PROCESSES": json.dumps(processes_rows),
        }
        result = subprocess.run(
            ["bash", "-c", module.PROBE_SCRIPT], text=True, capture_output=True,
            env=env, timeout=5,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def _delayed_gpu_probe(self, delay):
        module = load_module()
        fakebin = self.root / "delayed-bin"
        fakebin.mkdir()
        fake = fakebin / "nvidia-smi"
        fake.write_text(
            "#!/usr/bin/env python3\nimport sys,time\ntime.sleep(%r)\n"
            "if any(a.startswith('--query-gpu=') for a in sys.argv):\n"
            " print('0, GPU-A, NVIDIA A100, 42, 40960, 12288')\n" % delay)
        fake.chmod(0o755)
        env = {**self.env, "PATH": str(fakebin) + os.pathsep + os.environ["PATH"]}
        before = time.monotonic()
        with mock.patch.dict(os.environ, env, clear=True):
            row = module.probe_host("here", {"ssh_host": "local"},
                                    owner_claims=[], ssh_session_bridges=[])
        return row, time.monotonic() - before

    def test_slow_successful_nvidia_queries_survive_both_inner_and_host_deadlines(self):
        row, elapsed = self._delayed_gpu_probe(2.0)
        self.assertTrue(row["reachable"], row)
        self.assertNotIn("gpu_status", row)
        self.assertEqual(row["gpus"][0]["utilization_gpu_pct"], 42)
        self.assertEqual(row["gpus"][0]["memory_used_mib"], 12288)
        self.assertGreater(elapsed, 3.0)  # The old entire-host deadline was 3s.

    def test_hung_nvidia_query_still_returns_timeout_with_unknown_measurements(self):
        row, elapsed = self._delayed_gpu_probe(30.0)
        self.assertTrue(row["reachable"], row)
        self.assertIn("timed out", row["detail"])
        self.assertIn("gpu_status", row)
        for gpu in row["gpus"]:
            self.assertIsNone(gpu["utilization_gpu_pct"])
            self.assertIsNone(gpu["memory_used_mib"])
        self.assertLess(elapsed, 20.0)

    def test_gpu_probe_reports_cwd_elapsed_and_process_group(self):
        workdir = self.root / "work"
        workdir.mkdir()
        child = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(10)"], cwd=workdir)
        try:
            payload = self._probe_with_fake_smi(
                [["GPU-A", child.pid, "python", 512]], "cwd-bin")
            child_pgid = os.getpgid(child.pid)
        finally:
            child.terminate()
            child.wait(timeout=2)
        (row,) = payload["gpus"][0]["processes"]
        self.assertEqual(row["cwd"], os.path.realpath(workdir))
        self.assertIsInstance(row["elapsed_s"], int)
        self.assertTrue(0 <= row["elapsed_s"] < 60, row["elapsed_s"])
        self.assertEqual(row["pgid"], child_pgid)

    def test_gpu_probe_cwd_is_absent_when_unreadable_or_gone(self):
        gone = subprocess.Popen([sys.executable, "-c", "pass"])
        gone.wait(timeout=5)
        payload = self._probe_with_fake_smi(
            [["GPU-A", gone.pid, "python", 64]], "gone-bin")
        by_pid = {row["pid"]: row for row in payload["gpus"][0]["processes"]}
        ended = by_pid[gone.pid]
        for key in ("proc_start", "pgid", "cwd", "elapsed_s"):
            self.assertIsNone(ended[key], key)

        probe = probe_namespace()
        pid = os.getpid()
        current = probe["proc_stat"](pid)
        self.assertIsNotNone(current)
        denied_cwd = f"/proc/{pid}/cwd"
        readlink = os.readlink

        def fixture_readlink(path, *args, **kwargs):
            if os.fspath(path) == denied_cwd:
                raise PermissionError("fixture-controlled proc read denial")
            return readlink(path, *args, **kwargs)

        with mock.patch.object(probe["os"], "readlink", side_effect=fixture_readlink):
            self.assertIsNone(probe["process_cwd"](pid, current["start"]))

    def test_gpu_probe_omits_training_logs_and_does_not_create_epoch_cache(self):
        log = self.root / "train.log"
        with log.open("wb") as handle:
            handle.write(b"Epoch 3/10\n"
                         b"TRAIN:  10%|#    | 10/100 [00:01<00:09]\r"
                         b"TRAIN:  11%|#    | 11/100 [00:01<00:09]\n")
        with log.open("ab") as out:
            to_file = subprocess.Popen(
                [sys.executable, "-c", "import time; time.sleep(10)"],
                stdout=out, stderr=out)
        to_pipe = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(10)"],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        try:
            with mock.patch.dict(os.environ, {"TMPDIR": str(self.root)}):
                payload = self._probe_with_fake_smi(
                    [["GPU-A", to_file.pid, "python", 512],
                     ["GPU-A", to_pipe.pid, "python", 256]], "progress-bin")
        finally:
            for child in (to_file, to_pipe):
                child.terminate()
                child.wait(timeout=2)
            to_pipe.stdout.close()
        by_pid = {row["pid"]: row for row in payload["gpus"][0]["processes"]}
        self.assertNotIn("progress", by_pid[to_file.pid])
        self.assertNotIn("progress", by_pid[to_pipe.pid])
        cache_dir = self.root / ("hearting-%d" % os.geteuid())
        self.assertFalse(cache_dir.exists())

    def test_persistent_claim_reconnects_a_detached_root_to_its_session(self):
        module = load_module()
        fakebin = self.root / "claim-bin"
        fakebin.mkdir()
        fake_smi = fakebin / "nvidia-smi"
        fake_smi.write_text(
            "#!/usr/bin/env python3\n"
            "import os, sys\n"
            "if any(a.startswith('--query-gpu=') for a in sys.argv):\n"
            " print('0, GPU-A, NVIDIA A100, 61, 40960, 12288')\n"
            "else:\n"
            " print('GPU-A, %s, python, 12288' % os.environ['CLAIMED_GPU_PID'])\n",
            encoding="utf-8",
        )
        fake_smi.chmod(0o755)
        identity_keys = {
            "AGENT_DISPATCH_ATTEMPT_ID", "AGENT_DISPATCH_SELF_SLUG",
            "HEARTING_COMPUTE_RUN_ID", "HEARTING_COMPUTE_HOST",
            "CLAUDE_CODE_SESSION_ID", "CODEX_THREAD_ID", "CODEX_SESSION_ID",
            "OPENCODE_SESSION_ID",
        }
        clean = {key: value for key, value in os.environ.items() if key not in identity_keys}
        gpu_pid_file = self.root / "claimed-gpu.pid"
        child_code = ("import pathlib, subprocess, sys; "
                      "gpu = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(10)']); "
                      "pathlib.Path(sys.argv[1]).write_text(str(gpu.pid)); gpu.wait()")
        root_code = ("import os, subprocess, sys; "
                     "child_env = {**os.environ, 'HEARTING_COMPUTE_RUN_ID': 'managed-run'}; "
                     "child = subprocess.Popen([sys.executable, '-c', sys.argv[1], sys.argv[2]], "
                     "env=child_env); child.wait()")
        process = subprocess.Popen(
            [sys.executable, "-c", root_code, child_code, str(gpu_pid_file)],
            env={**clean, "CLAUDE_CODE_SESSION_ID": "previous-session"},
            start_new_session=True,
        )
        try:
            for _ in range(100):
                if gpu_pid_file.is_file():
                    break
                time.sleep(0.01)
            self.assertTrue(gpu_pid_file.is_file())
            gpu_pid = int(gpu_pid_file.read_text())
            claimed = self.run_tool(
                "claim", "here", str(process.pid), "--harness", "codex",
                "--session", "100000ae-0000-4000-8000-0000000000bd", "--json",
            )
            self.assertEqual(claimed.returncode, 0, claimed.stderr)
            claim = json.loads(claimed.stdout)
            self.assertEqual(claim["root_pid"], process.pid)
            self.assertEqual(claim["owner"]["label"], "codex:100000ae")
            outside_claimed = self.run_tool(
                "claim", "here", str(os.getpid()), "--harness", "claude",
                "--session", "outside-run-group", "--json",
            )
            self.assertEqual(outside_claimed.returncode, 0, outside_claimed.stderr)
            outside_claim = json.loads(outside_claimed.stdout)
            # Without --harness/--session the launcher's own session is the owner.
            keys = {key for key, _harness in load_module().SESSION_ENV_KEYS}
            bare = {k: v for k, v in self.env.items() if k not in keys}

            def claim_with(env):
                return subprocess.run([sys.executable, str(TOOL), "claim", "here", str(process.pid), "--json"],
                                      text=True, capture_output=True, env=env)
            defaulted = claim_with({**bare, "CODEX_THREAD_ID": "100000ae-0000-4000-8000-0000000000bd"})
            self.assertEqual(defaulted.returncode, 0, defaulted.stderr)
            self.assertEqual(json.loads(defaulted.stdout)["owner"]["label"], "codex:100000ae")
            alone = claim_with(bare)
            self.assertNotEqual(alone.returncode, 0)
            self.assertIn("--session", alone.stderr)

            env = {
                **clean,
                "PATH": str(fakebin) + os.pathsep + os.environ.get("PATH", ""),
                "CLAIMED_GPU_PID": str(gpu_pid),
                "HEARTING_OWNER_CLAIMS_JSON": json.dumps([claim, outside_claim]),
            }
            result = subprocess.run(
                ["bash", "-c", module.PROBE_SCRIPT], text=True, capture_output=True,
                env=env, timeout=5,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            payload = json.loads(result.stdout)
            stale_claim = {**claim, "root_cmdline_sha256": "0" * 64}
            stale_result = subprocess.run(
                ["bash", "-c", module.PROBE_SCRIPT], text=True, capture_output=True,
                env={**env, "HEARTING_OWNER_CLAIMS_JSON": json.dumps([stale_claim])},
                timeout=5,
            )
            self.assertEqual(stale_result.returncode, 0, stale_result.stderr)
            stale_payload = json.loads(stale_result.stdout)
            reused_claim = {**claim, "root_start": claim["root_start"] + 1}
            reused_result = subprocess.run(
                ["bash", "-c", module.PROBE_SCRIPT], text=True, capture_output=True,
                env={**env, "HEARTING_OWNER_CLAIMS_JSON": json.dumps([reused_claim])},
                timeout=5,
            )
            self.assertEqual(reused_result.returncode, 0, reused_result.stderr)
            reused_payload = json.loads(reused_result.stdout)
            conflicting_claim = {**claim, "owner": {
                "kind": "session", "harness": "claude", "id": "other-session",
                "label": "claude:other-se",
            }}
            conflict_result = subprocess.run(
                ["bash", "-c", module.PROBE_SCRIPT], text=True, capture_output=True,
                env={**env, "HEARTING_OWNER_CLAIMS_JSON": json.dumps(
                    [claim, conflicting_claim])}, timeout=5,
            )
            self.assertEqual(conflict_result.returncode, 0, conflict_result.stderr)
            conflict_payload = json.loads(conflict_result.stdout)
            child_claim_result = self.run_tool(
                "claim", "here", str(gpu_pid), "--harness", "claude",
                "--session", "different-session", "--json",
            )
            self.assertEqual(child_claim_result.returncode, 0,
                             child_claim_result.stderr)
            child_claim = json.loads(child_claim_result.stdout)
            ancestry_result = subprocess.run(
                ["bash", "-c", module.PROBE_SCRIPT], text=True, capture_output=True,
                env={**env, "HEARTING_OWNER_CLAIMS_JSON": json.dumps(
                    [claim, child_claim])}, timeout=5,
            )
            self.assertEqual(ancestry_result.returncode, 0, ancestry_result.stderr)
            ancestry_payload = json.loads(ancestry_result.stdout)
        finally:
            os.killpg(process.pid, signal.SIGTERM)
            process.wait(timeout=2)

        process = payload["gpus"][0]["processes"][0]
        owner = process["owner"]
        self.assertEqual(owner["kind"], "run")
        self.assertEqual(owner["id"], "managed-run")
        session_owner = process["session_owner"]
        self.assertEqual(session_owner["kind"], "session")
        self.assertEqual(session_owner["label"], "codex:100000ae")
        self.assertEqual(session_owner["source"], "persistent-claim+ancestry")
        for rejected in (stale_payload, reused_payload):
            rejected_owner = rejected["gpus"][0]["processes"][0]["session_owner"]
            if rejected_owner is not None:
                self.assertNotEqual(rejected_owner["source"], "persistent-claim+ancestry")
        for conflict in (conflict_payload, ancestry_payload):
            conflict_process = conflict["gpus"][0]["processes"][0]
            self.assertIsNone(conflict_process["owner"])
            self.assertEqual(conflict_process["attribution_reason"],
                             "ambiguous-session")

    def test_the_server_of_a_run_holds_that_run_alone_whatever_the_persons_tmux_configuration_does(self):
        # tmux-continuum put two windows saved in October into every server started for a run: shells that
        # outlived the run, and a server that never ended.
        env = {**self.env, "HOME": str(self.root / "home"), "PATH": os.pathsep.join(
            entry for entry in self.env["PATH"].split(os.pathsep) if Path(entry) != self.fakebin)}
        if shutil.which("tmux", path=env["PATH"]) is None:
            self.skipTest("tmux is not installed")
        (self.root / "home").mkdir()
        (self.root / "home" / ".tmux.conf").write_text("new-session -d -s restored 'sleep 60'\n")
        result = self.run_tool("run", "here", "--", "bash", "-c", "sleep 3", env=env)
        self.assertEqual(result.returncode, 0, result.stderr)
        run_id = result.stdout.split()[1]
        transport = json.loads((self.run_root / run_id / "meta.json").read_text())["tmux_transport"]
        if transport["kind"] != "hearting-tmux-v1":
            self.skipTest("tmux server is unavailable in this environment")

        def sessions():
            return subprocess.run(["tmux", "-f", "/dev/null", "-L", transport["server"], "list-sessions", "-F", "#S"],
                                  capture_output=True, text=True, timeout=5, env=env).stdout.split()
        try:
            self.assertEqual(sessions(), [run_id])
            deadline = time.monotonic() + 20
            while sessions() and time.monotonic() < deadline:
                time.sleep(0.1)
            self.assertEqual(sessions(), [])   # the run ended, and its server with it
        finally:
            subprocess.run(["tmux", "-f", "/dev/null", "-L", transport["server"], "kill-server"],
                           capture_output=True, timeout=5, env=env)

    def test_stop_records_sigterm_exit_and_reason(self):
        # `stop` kills the tmux session before the run shell can write its
        # own exit code; the stop itself must leave 143 + a reason behind.
        env = {**self.env, "PATH": os.pathsep.join(
            entry for entry in self.env["PATH"].split(os.pathsep)
            if Path(entry) != self.fakebin)}
        if shutil.which("tmux", path=env["PATH"]) is None:
            self.skipTest("tmux is not installed")
        probe_server = "hearting-test-%d-%d" % (os.getpid(), time.time_ns())
        probe = subprocess.run(["tmux", "-L", probe_server, "start-server"],
                               capture_output=True, text=True, env=env)
        if probe.returncode != 0:
            self.skipTest("tmux server is unavailable in this environment: " +
                          (probe.stderr or probe.stdout).strip())
        subprocess.run(["tmux", "-L", probe_server, "kill-server"],
                       capture_output=True, text=True, env=env)
        result = self.run_tool("run", "here", "--name", "stopme", "--",
                               "bash", "-c", "sleep 30", env=env)
        self.assertEqual(result.returncode, 0, result.stderr)
        run_id = result.stdout.split()[1]
        meta = json.loads((self.run_root / run_id / "meta.json").read_text())
        transport = meta["tmux_transport"]
        self.assertEqual(transport["kind"], "hearting-tmux-v1")
        server = transport["server"]
        try:
            for _ in range(50):
                check = subprocess.run(
                    ["tmux", "-L", server, "has-session", "-t", run_id],
                    capture_output=True, timeout=5, env=env)
                if check.returncode == 0:
                    break
                time.sleep(0.1)
            stopped = self.run_tool("stop", run_id, env=env)
            self.assertEqual(stopped.returncode, 0, stopped.stderr)
            self.assertIn("stopped", stopped.stdout)
            run_dir = self.run_root / run_id
            for _ in range(50):
                if (run_dir / "exit_code").is_file():
                    break
                time.sleep(0.1)
            self.assertEqual(
                (run_dir / "exit_code").read_text(encoding="utf-8").strip(),
                "143")
            self.assertEqual(
                (run_dir / "stop_reason").read_text(encoding="utf-8").strip(),
                "stopped")
            listed = self.run_tool("runs", env=env)
            self.assertIn("exit 143 (stopped)", listed.stdout)
            payload = json.loads(self.run_tool("runs", "--json", env=env).stdout)
            row = next(item for item in payload if item["run_id"] == run_id)
            self.assertEqual(row["exit_code"], 143)
            self.assertEqual(row["stop_reason"], "stopped")
            self.assertEqual(row["state"], "finished")
            tail = self.run_tool("tail", run_id, env=env)
            self.assertIn("exit 143 (stopped)", tail.stdout)
        finally:
            subprocess.run(["tmux", "-L", server, "kill-session", "-t", run_id],
                           capture_output=True, timeout=5, env=env)
            subprocess.run(["tmux", "-L", server, "kill-server"],
                           capture_output=True, timeout=5, env=env)

    def test_tmux_transport_probes_only_the_recorded_managed_server(self):
        module = load_module()
        server = "hearting-0123456789abcdefabcd"
        completed = subprocess.CompletedProcess([], 1, "", "")
        with mock.patch.object(module, "remote", return_value=completed) as remote:
            self.assertIs(
                module._tmux_session_alive(
                    {"ssh_host": "unused"}, "run-1",
                    transport={"kind": "hearting-tmux-v1", "server": server},
                ),
                False,
            )
            self.assertIn(
                f"tmux -L {server} has-session -t run-1",
                remote.call_args.args[1],
            )
            self.assertIsNone(module._tmux_session_alive(
                {"ssh_host": "unused"}, "run-1",
                transport={"kind": "hearting-tmux-v1", "server": "default"},
            ))
            self.assertIsNone(module._tmux_session_alive(
                {"ssh_host": "unused"}, "run-1",
                transport={"kind": "nohup-v1"},
            ))
        self.assertEqual(remote.call_count, 1)
        self.assertEqual(module._tmux_command_prefix(), ["tmux"])

    def test_stop_never_overwrites_a_natural_finish(self):
        run_dir = self.run_root / "natural-20261002-000001-done"
        run_dir.mkdir(parents=True)
        (run_dir / "meta.json").write_text(
            json.dumps({"run_id": run_dir.name, "host": "here",
                        "command": ["true"],
                        "tmux_transport": {"kind": "hearting-tmux-v1",
                                           "server": "hearting-00000000000000000000"}}),
            encoding="utf-8")
        (run_dir / "exit_code").write_text("0\n", encoding="utf-8")
        fakebin = self.root / "natural-fake-tmux"
        install_fake_tmux(fakebin)
        stopped = self.run_tool(
            "stop", run_dir.name,
            env={**self.env, "PATH": str(fakebin) + os.pathsep + os.environ.get("PATH", "")},
        )
        self.assertEqual(stopped.returncode, 0, stopped.stderr)
        self.assertEqual(
            (run_dir / "exit_code").read_text(encoding="utf-8").strip(), "0")
        self.assertFalse((run_dir / "stop_reason").exists())

    def test_runs_marks_a_gone_session_stopped_without_writing(self):
        # Legacy runs stopped before this fix have no exit file and no
        # tmux session left: `runs` must show them cleaned, read-only.
        run_dir = self.run_root / "legacy-20261002-000001-stale"
        run_dir.mkdir(parents=True)
        (run_dir / "meta.json").write_text(
            json.dumps({"run_id": run_dir.name, "host": "here",
                        "command": ["bash", "-c", "sleep 30"],
                        "tmux_transport": {"kind": "hearting-tmux-v1",
                                           "server": "hearting-00000000000000000000"}}),
            encoding="utf-8")
        fakebin = self.root / "stale-fake-tmux"
        install_fake_tmux(fakebin)
        fixture_env = {**self.env,
                       "PATH": str(fakebin) + os.pathsep + os.environ.get("PATH", "")}
        listed = self.run_tool("runs", env=fixture_env)
        self.assertEqual(listed.returncode, 0, listed.stderr)
        self.assertIn("stopped (gone)", listed.stdout)
        self.assertFalse((run_dir / "exit_code").exists())
        payload = json.loads(self.run_tool("runs", "--json", env=fixture_env).stdout)
        row = next(item for item in payload if item["run_id"] == run_dir.name)
        self.assertIsNone(row["exit_code"])
        self.assertEqual(row["state"], "stopped")
        self.assertTrue(row["stale"])
        # An explicit stop then seals the legacy run the same way as new ones.
        stopped = self.run_tool("stop", run_dir.name, env=fixture_env)
        self.assertEqual(stopped.returncode, 0, stopped.stderr)
        self.assertEqual(
            (run_dir / "exit_code").read_text(encoding="utf-8").strip(), "143")
        self.assertEqual(
            (run_dir / "stop_reason").read_text(encoding="utf-8").strip(),
            "stopped")

    def test_unconfirmed_launches_are_unknown_without_repairing_history(self):
        module = load_module()
        config = {"run_root": self.run_root}
        run_ids = ("xgpu-b-20261024-193701-ami-tf-a1-historical-parity",
                   "fixture-compute-run",
                   "just-created")
        for run_id in run_ids:
            run_dir = self.run_root / run_id
            run_dir.mkdir(parents=True)
            if run_id != "just-created":
                os.utime(run_dir, (1, 1))
            self.assertEqual(module._run_state(config, run_id)["state"], "unknown")
        # Listing never probes a host or fabricates an exit for an unconfirmed
        # launch. The ordinary CLI corrects both old and newly created records.
        with mock.patch.object(module, "load_config", return_value=config), \
             mock.patch.object(module, "_tmux_session_alive") as probe, \
             contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(module.cmd_runs(SimpleNamespace(limit=10, host=None, json=True)), 0)
        probe.assert_not_called()
        rows = json.loads(output.getvalue())
        self.assertEqual({row["run_id"] for row in rows}, set(run_ids))
        self.assertTrue(all(row["state"] == "unknown" and row["exit_code"] is None
                            and not row["stale"] for row in rows))
        listed = self.run_tool("runs")
        self.assertEqual(listed.returncode, 0, listed.stderr)
        self.assertEqual(listed.stdout.count("unknown"), 3)
        self.assertNotIn("running", listed.stdout)
        for run_id in run_ids:
            self.assertEqual(list((self.run_root / run_id).iterdir()), [])

    def test_unconfirmed_launch_observes_metadata_or_exit_when_they_arrive(self):
        module = load_module()
        config = {"run_root": self.run_root}
        run_dir = self.run_root / "launch-in-progress"
        run_dir.mkdir(parents=True)
        self.assertEqual(module._run_state(config, run_dir.name)["state"], "unknown")
        receipt = {"schema_version": 1, "run_id": run_dir.name,
                   "identity": {"pid": 1234, "starttime": "fixture-start"}}
        (run_dir / "launch-receipt.json").write_text(json.dumps(receipt))
        observed = module._run_state(config, run_dir.name)
        self.assertEqual(observed["state"], "unknown")
        self.assertEqual(observed["launch_receipt"], receipt)
        # The payload can finish even before the launcher records metadata.
        (run_dir / "exit_code").write_text("0\n")
        self.assertEqual(module._run_state(config, run_dir.name)["state"], "finished")
        (run_dir / "exit_code").unlink()
        (run_dir / "meta.json").write_text(json.dumps({
            "host": "here", "command": ["sleep", "30"],
            "tmux_transport": {"kind": "nohup-v1"}}))
        self.assertEqual(module._run_state(config, run_dir.name)["state"], "running")
        listed = self.run_tool("runs", "--json")
        self.assertEqual(listed.returncode, 0, listed.stderr)
        self.assertEqual(json.loads(listed.stdout)[0]["state"], "running")

    def test_runs_stays_running_when_session_state_is_unknown(self):
        module = load_module()
        run_dir = self.run_root / "unknown-20261002-000001-live"
        run_dir.mkdir(parents=True)
        (run_dir / "meta.json").write_text(
            json.dumps({"run_id": run_dir.name, "host": "here",
                        "command": ["bash", "-c", "sleep 30"],
                        "tmux_transport": {"kind": "nohup-v1"}}),
            encoding="utf-8")
        with mock.patch.object(module, "_tmux_session_alive", return_value=None):
            config = module.load_config(str(self.config))
            state = module._run_state(config, run_dir.name)
            self.assertEqual(state["state"], "running")
            self.assertIsNone(module._tmux_session_alive(object(), "x"))
        listed = self.run_tool("runs", "--host", "here")
        # An explicitly non-tmux transport stays unknown and never probes the
        # host's default tmux server.
        self.assertEqual(listed.returncode, 0, listed.stderr)

    def test_runs_lists_a_quiet_run_as_unknown_unless_its_session_is_seen(self):
        module = load_module()
        run_dir = self.run_root / "quiet-20261007-000001-gone-silent"
        run_dir.mkdir(parents=True)
        (run_dir / "meta.json").write_text(
            json.dumps({"run_id": run_dir.name, "host": "here",
                        "command": ["bash", "-c", "train"]}), encoding="utf-8")
        (run_dir / "log").write_text("epoch 3\n", encoding="utf-8")
        old = time.time() - module.RUN_QUIET_SECONDS - 3600
        for path in run_dir.iterdir():
            os.utime(path, (old, old))
        config = {"run_root": self.run_root}
        state = module._run_state(config, run_dir.name)
        # Callers that act on a run (a route close stops "running") keep doing so.
        self.assertEqual(state["state"], "running")
        self.assertEqual(state["quiet_since"][:10],
                         time.strftime("%Y-%m-%d", time.localtime(old)))
        for alive, expected in ((None, "unknown"), (True, "running"), (False, "stopped")):
            with self.subTest(alive=alive), \
                    mock.patch.object(module, "load_config", return_value=config), \
                    mock.patch.object(module, "_refuse_namespace_self"), \
                    mock.patch.object(module, "_select", return_value=[("here", {})]), \
                    mock.patch.object(module, "_tmux_session_alive", return_value=alive), \
                    contextlib.redirect_stdout(io.StringIO()) as output:
                self.assertEqual(module.cmd_runs(SimpleNamespace(limit=10, host=None, json=True)), 0)
                row = json.loads(output.getvalue())[0]
                self.assertEqual((row["state"], row["exit_code"]), (expected, None))
        with mock.patch.object(module, "load_config", return_value=config), \
                mock.patch.object(module, "_refuse_namespace_self"), \
                mock.patch.object(module, "_select", return_value=[("here", {})]), \
                mock.patch.object(module, "_tmux_session_alive", return_value=None), \
                contextlib.redirect_stdout(io.StringIO()) as output:
            module.cmd_runs(SimpleNamespace(limit=10, host=None, json=False))
        self.assertIn("unknown (no activity since " + state["quiet_since"][:10], output.getvalue())
        self.assertFalse((run_dir / "exit_code").exists())

    def test_record_stop_writes_once_and_keeps_a_natural_exit(self):
        module = load_module()
        run_dir = self.root / "record-once"
        self.assertTrue(module._record_stop(run_dir))
        self.assertEqual((run_dir / "exit_code").read_text(
            encoding="utf-8").strip(), "143")
        self.assertEqual((run_dir / "stop_reason").read_text(
            encoding="utf-8").strip(), "stopped")
        self.assertFalse(module._record_stop(run_dir))
        natural = self.root / "record-natural"
        natural.mkdir(parents=True)
        (natural / "exit_code").write_text("3\n", encoding="utf-8")
        self.assertFalse(module._record_stop(natural))
        self.assertEqual((natural / "exit_code").read_text(
            encoding="utf-8").strip(), "3")
        self.assertFalse((natural / "stop_reason").exists())


class LauncherProvenanceTest(unittest.TestCase):
    """The launcher forwards runtime-known provenance into detached payloads.

    Regression cover for a payload whose guard read exactly
    `AGENT_HOME` and `AGENT_DISPATCH_ATTEMPT_ID` with strict lookups and died
    with `KeyError` before the first inference, while the launch receipt
    (`env=null`, no `AGENT_*`) shows the launcher forwarded neither. The
    launcher must now inject what it actually knows across the
    local/SSH/tmux/setsid boundary, omit what it cannot validate, and never
    forward credentials, registry paths, or arbitrary env.
    """

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.run_root = self.root / "runs"
        self.config = self.root / "compute-hosts.yaml"
        self.config.write_text(
            "schema_version: 1\n"
            f"run_root: {self.run_root}\n"
            "hosts:\n"
            "  here:\n"
            "    ssh_host: local\n"
            "    note: local fixture\n",
            encoding="utf-8")
        environ = mock.patch.dict(os.environ, {"TMPDIR": str(self.root)})
        environ.start()
        self.addCleanup(environ.stop)
        # A run's completion watch notifies through the dispatch state root; keep it here.
        self.env = without_live_session(
            {**os.environ, "COMPUTE_HOSTS_CONFIG": str(self.config),
             "HARNESS_STATE_ROOT": str(self.root / "state")})
        self.env.pop("AGENT_DISPATCH_JOBS", None)
        for key in ("AGENT_ROUTE_FILE", "AGENT_OWNER_ROUTE_FILE", "AGENT_DISPATCH_DEPTH"):
            self.env.pop(key, None)

    def tearDown(self):
        self.tmp.cleanup()

    def make_home(self, name="fake-home"):
        home = self.root / name
        (home / "core").mkdir(parents=True)
        (home / "core" / "CORE.md").write_text("# fixture root\n", encoding="utf-8")
        return home

    def scrubbed_env(self, **overrides):
        module = load_module()
        session_keys = {key for key, _harness in module.SESSION_ENV_KEYS}
        env = {key: value for key, value in self.env.items()
               if key not in session_keys
               and key not in ("AGENT_HOME", "CLAUDE_HOME",
                               "AGENT_DISPATCH_ATTEMPT_ID", "AGENT_DISPATCH_JOBS")}
        empty = self.root / "empty-home"
        empty.mkdir(exist_ok=True)
        env["HOME"] = str(empty)
        env["XDG_DATA_HOME"] = str(empty / ".local" / "share")
        env.update(overrides)
        return env

    def run_tool(self, *args, env=None):
        if args[:1] == ("run",) and "--gpus" not in args:
            args = (*args[:2], "--gpus", "", *args[2:])
        return subprocess.run([sys.executable, str(TOOL), *args],
                              text=True, capture_output=True,
                              env=self.env if env is None else env)

    def wait_exit(self, run_id, tries=50):
        exit_path = self.run_root / run_id / "exit_code"
        for _ in range(tries):
            if exit_path.is_file():
                return exit_path
            time.sleep(0.1)
        self.fail(f"no exit code for {run_id}")

    def test_remote_missing_launcher_release_runs_preflight(self):
        """A managed release copied to run_root stays usable after its source vanishes."""
        module = load_module()
        source = self.root / "launcher-release"
        (source / "core").mkdir(parents=True)
        (source / "capabilities").mkdir()
        (source / "adapters/codex/bin").mkdir(parents=True)
        (source / "adapters/codex/utilities").mkdir()
        (source / "utilities").mkdir()
        (source / "roles").mkdir()
        (source / "claude_setting").mkdir()
        (source / "core/CORE.md").write_text("# fixture root\n", encoding="utf-8")
        for name, payload in (("harness-manifest.json", "{}\n"),
                              ("manifest.json", "{}\n"),
                              ("capabilities/topologies.json", "{}\n"),
                              ("roles/README.md", "fixture roles\n")):
            (source / name).write_text(payload, encoding="utf-8")
        preflight_source = ROOT / "../" / "adapters/codex/bin/preflight.sh"
        shutil.copy2(preflight_source, source / "adapters/codex/bin/preflight.sh")
        (source / "utilities/agent-home.sh").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        (source / "utilities/agent-home.sh").chmod(0o755)
        (source / "adapters/codex/utilities/agent-home.sh").symlink_to(
            "../../../utilities/agent-home.sh")
        (source / "claude_setting/commands").symlink_to(
            "../adapters/claude/commands")
        (source / "utilities/artifact-root.sh").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        (source / "utilities/artifact-root.sh").chmod(0o755)
        (source / "RELEASE_VERSION").write_text("vfixture.1\n", encoding="utf-8")
        (source / ".hearting-release.json").write_text(json.dumps({
            "schema": 1, "version": "vfixture.1", "archive_sha256": "a" * 64,
            "published_at": "fixture",
        }), encoding="utf-8")
        identity = module._verified_release_identity(source)
        self.assertIsNotNone(identity, "active release must satisfy the managed identity")
        provenance = {"AGENT_HOME": str(source)}
        non_self = {"ssh_host": "fixture-remote"}
        before = list(self.run_root.iterdir()) if self.run_root.exists() else []
        dry_path, dry_status, _ = module._select_payload_agent_home(
            provenance, non_self, self.run_root, dry_run=True)
        self.assertEqual(dry_status, "would-publish")
        self.assertFalse(self.run_root.exists())
        self.assertEqual(before, [])
        self.assertEqual(module._select_payload_agent_home(
            provenance, {"ssh_host": module.LOCAL}, self.run_root, dry_run=True)[0],
            str(source.resolve()))
        payload_home, status, reason = module._publish_managed_agent_home(
            source, self.run_root)
        self.assertIn(status, {"published", "present"}, reason)
        self.assertTrue(payload_home.startswith(str(self.run_root / ".hearting-releases")))
        copied = Path(payload_home)
        self.assertEqual(module._verified_release_identity(copied), identity)
        self.assertEqual((copied / "adapters/codex/utilities/agent-home.sh").readlink(),
                         (source / "adapters/codex/utilities/agent-home.sh").readlink())
        self.assertEqual((copied / "claude_setting/commands").readlink(),
                         Path("../adapters/claude/commands"))
        self.assertEqual((copied / "utilities/agent-home.sh").stat().st_mode & 0o777,
                         (source / "utilities/agent-home.sh").stat().st_mode & 0o777)
        reused, reuse_status, _ = module._publish_managed_agent_home(source, self.run_root)
        self.assertEqual((reused, reuse_status), (payload_home, "present"))
        self.assertEqual(module._select_payload_agent_home(
            provenance, non_self, self.run_root, dry_run=True)[:2], (payload_home, "present"))
        # Ownership/version markers survive a content change. Warm identity caches
        # must not let either real reuse or its dry-run trust that changed copy.
        core = copied / "core/CORE.md"
        original_core = core.read_bytes()
        marker_path = copied.parent / module.RELEASE_MARKER_NAME
        marker_before = marker_path.read_bytes()
        try:
            core.write_bytes(original_core + b"# changed cached content\n")
            key = module._release_key(identity)
            self.assertFalse(module._release_entry_valid(copied.parent, key, identity))
            dry_home, dry_status, dry_reason = module._select_payload_agent_home(
                provenance, non_self, self.run_root, dry_run=True)
            self.assertEqual((dry_home, dry_status), ("", "publish-failed"), dry_reason)
            self.assertEqual(marker_path.read_bytes(), marker_before)
            failed_home, failed_status, failed_reason = module._publish_managed_agent_home(
                source, self.run_root)
            self.assertEqual((failed_home, failed_status), ("", "publish-failed"), failed_reason)
            self.assertIn("cache entry exists but is not reusable", failed_reason)
            self.assertEqual(core.read_bytes(), original_core + b"# changed cached content\n")
            self.assertEqual(marker_path.read_bytes(), marker_before)
        finally:
            core.write_bytes(original_core)
        self.assertEqual(module._publish_managed_agent_home(source, self.run_root)[:2],
                         (payload_home, "present"))
        hidden = source.with_name(source.name + ".hidden-for-test")
        source.rename(hidden)
        self.addCleanup(lambda: hidden.rename(source) if hidden.exists() else None)
        preflight = Path(payload_home) / "adapters/codex/bin/preflight.sh"
        result = subprocess.run([str(preflight), "--help"],
                                text=True, capture_output=True, env=self.env)
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        hidden.rename(source)

        # Absolute and escaping links are rejected by real and dry-run paths.
        for name, target in (("absolute", str(source / "core/CORE.md")),
                             ("escaping", "../../outside")):
            bad_link = source / f"unsafe-{name}"
            bad_link.symlink_to(target)
            rejected_run_root = self.root / f"runs-{name}"
            with mock.patch.object(module, "_verified_release_identity", return_value=identity):
                dry_home, dry_status, dry_reason = module._select_payload_agent_home(
                    provenance, non_self, rejected_run_root, dry_run=True)
                payload, publish_status, publish_reason = module._publish_managed_agent_home(
                    source, rejected_run_root)
            self.assertEqual((dry_home, dry_status), ("", "publish-failed"), dry_reason)
            self.assertEqual((payload, publish_status), ("", "publish-failed"), publish_reason)
            self.assertFalse(rejected_run_root.exists())
            bad_link.unlink()

        # Exercise cmd_run's serialized remote launch through a fake SSH client.
        hosts = self.config.read_text(encoding="utf-8").replace(
            "    note: local fixture\n",
            "    note: local fixture\n"
            "  remote:\n"
            "    ssh_host: fixture-remote\n")
        self.config.write_text(hosts, encoding="utf-8")
        fakebin = self.root / "fake-remote-bin"
        install_fake_tmux(fakebin)
        ssh = fakebin / "ssh"
        ssh.write_text(
            "#!/bin/sh\n"
            "set +e\n"
            "while [ \"$#\" -gt 0 ]; do\n"
            "  case \"$1\" in -o|-p|-F) shift 2 ;; -*) shift ;; *) shift; break ;; esac\n"
            "done\n"
            "src=$FAKE_HIDE_SOURCE\n"
            "if [ -n \"$src\" ]; then mv \"$src\" \"$src.hidden\" || exit 90; fi\n"
            "bash -lc \"$*\"\n"
            "status=$?\n"
            "if [ -n \"$src\" ]; then mv \"$src.hidden\" \"$src\" || exit 91; fi\n"
            "exit $status\n", encoding="utf-8")
        ssh.chmod(0o755)
        remote_env = self.scrubbed_env(
            AGENT_HOME=str(source), PATH=str(fakebin) + os.pathsep + os.environ.get("PATH", ""),
            FAKE_HIDE_SOURCE=str(source))
        remote_env["COMPUTE_HOSTS_CONFIG"] = str(self.config)
        launched = self.run_tool("run", "remote", "--name", "payload-write", "--",
                                 "bash", "-c",
                                 '"$AGENT_HOME/adapters/codex/bin/preflight.sh" --help',
                                 env=remote_env)
        self.assertEqual(launched.returncode, 0, launched.stderr + launched.stdout)
        run_id = launched.stdout.split()[1]
        self.wait_exit(run_id)
        self.assertEqual((self.run_root / run_id / "exit_code").read_text().strip(), "0")
        meta = json.loads((self.run_root / run_id / "meta.json").read_text())
        self.assertEqual(meta["provenance"]["agent_home"], str(source))
        self.assertIn(meta["provenance"]["agent_home_status"], {"published", "present"})
        self.assertEqual(meta["provenance"]["payload_agent_home"], payload_home)

        invalid_source = self.root / "invalid-managed-launcher"
        (invalid_source / "core").mkdir(parents=True)
        (invalid_source / "core/CORE.md").write_text("# root\n", encoding="utf-8")
        (invalid_source / ".hearting-release.json").write_text("not-json", encoding="utf-8")
        failed_env = self.scrubbed_env(
            AGENT_HOME=str(invalid_source), PATH=remote_env["PATH"], FAKE_HIDE_SOURCE="")
        failed_env["COMPUTE_HOSTS_CONFIG"] = str(self.config)
        failed_launch = self.run_tool("run", "remote", "--name", "invalid-managed", "--",
                                      "bash", "-c", 'printf "<%s>" "$AGENT_HOME"',
                                      env=failed_env)
        self.assertEqual(failed_launch.returncode, 0,
                         failed_launch.stderr + failed_launch.stdout)
        self.assertIn("AGENT_HOME publish-failed", failed_launch.stderr)
        failed_id = failed_launch.stdout.split()[1]
        self.wait_exit(failed_id)
        self.assertEqual((self.run_root / failed_id / "log").read_text().strip(), "<>")
        failed_meta = json.loads((self.run_root / failed_id / "meta.json").read_text())
        self.assertEqual(failed_meta["provenance"]["agent_home_status"], "publish-failed")
        self.assertEqual(failed_meta["provenance"]["payload_agent_home"], "")

        concurrent_root = self.root / "concurrent-runs"
        worker = (
            "import importlib.util,json,sys; "
            "spec=importlib.util.spec_from_file_location('compute_hosts',sys.argv[1]); "
            "m=importlib.util.module_from_spec(spec); spec.loader.exec_module(m); "
            "print(json.dumps(m._publish_managed_agent_home(sys.argv[2],sys.argv[3])))")
        procs = [subprocess.Popen([sys.executable, "-c", worker, str(TOOL), str(source),
                                   str(concurrent_root)], text=True, stdout=subprocess.PIPE,
                                  stderr=subprocess.PIPE) for _ in range(2)]
        outcomes = []
        for process in procs:
            stdout, stderr = process.communicate(timeout=30)
            self.assertEqual(process.returncode, 0, stderr)
            outcomes.append(json.loads(stdout))
        self.assertEqual(outcomes[0][0], outcomes[1][0])
        self.assertEqual(sorted(row[1] for row in outcomes), ["present", "published"])
        concurrent_cache = concurrent_root / module.RELEASE_CACHE_NAME
        self.assertEqual([p.name for p in concurrent_cache.iterdir()
                          if p.name.startswith(".stage-")], [])

    def test_gc_handles_real_run_root_shape_and_deletes_only_unreferenced_old_entry(self):
        module = load_module()
        cache = self.run_root / module.RELEASE_CACHE_NAME
        cache.mkdir(parents=True)
        now = time.time()

        def add_entry(version, last_used):
            identity = {"schema": 1, "version": version,
                        "release_id": f"release:{version}:0123456789ab",
                        "content_digest": "sha256:" + "a" * 64,
                        "archive_sha256": "b" * 64}
            key = module._release_key(identity)
            entry = cache / key
            entry.mkdir()
            (entry / "source").mkdir()
            (entry / "marker.json").write_text(json.dumps({
                "schema": 1, "kind": "hearting-compute-release", "key": key,
                "identity": identity,
                "last_used_at": datetime.datetime.fromtimestamp(
                    last_used, datetime.timezone.utc).isoformat(),
            }), encoding="utf-8")
            return entry

        unreferenced = add_entry("v3.1", now - 15 * 86400)
        referenced = add_entry("v3.2", now - 20 * 86400)
        current = add_entry("v3.3", now - 30 * 86400)
        for name in ("fixture-item-0280", "asr-coresidence-20261007"):
            (self.run_root / name).mkdir(parents=True)
        local_only = self.run_root / "old-local-path-run"
        local_only.mkdir()
        (local_only / "meta.json").write_bytes(b'{"agent_home":"/launcher/release"}')
        naming = self.run_root / "old-cache-run"
        naming.mkdir()
        (naming / "meta.json").write_bytes(b"malformed-but-names-" + referenced.name.encode())

        self.assertEqual(module._release_gc(self.run_root, cache, current.name, now=now),
                         "complete")
        self.assertFalse(unreferenced.exists())
        self.assertTrue(referenced.exists())
        self.assertTrue(current.exists())
        (naming / "exit_code").write_text("0\n", encoding="utf-8")
        self.assertEqual(module._release_gc(self.run_root, cache, current.name,
                                            now=now + 25 * 3600), "complete")
        self.assertFalse(referenced.exists())
        self.assertTrue(current.exists())

    def test_gc_is_stamped_at_most_once_per_day(self):
        module = load_module()
        cache = self.run_root / module.RELEASE_CACHE_NAME
        cache.mkdir(parents=True)
        key = "v3.1-0123456789ab-" + "a" * 64
        entry = cache / key
        entry.mkdir()
        (entry / "source").mkdir()
        identity = {"schema": 1, "version": "v3.1",
                    "release_id": "release:v3.1:0123456789ab",
                    "content_digest": "sha256:" + "a" * 64,
                    "archive_sha256": "b" * 64}
        (entry / "marker.json").write_text(json.dumps({
            "schema": 1, "kind": "hearting-compute-release", "key": entry.name,
            "identity": identity,
            "last_used_at": datetime.datetime.fromtimestamp(
                time.time() - 20 * 86400, datetime.timezone.utc).isoformat(),
        }), encoding="utf-8")
        now = time.time()
        (cache / module.RELEASE_GC_STAMP).write_text(
            json.dumps({"timestamp": now - 23 * 3600}), encoding="utf-8")
        self.assertEqual(module._release_gc(self.run_root, cache, "current", now=now),
                         "throttled")
        self.assertTrue(entry.exists())
        self.assertEqual(module._release_gc(self.run_root, cache, "current", now=now + 2 * 3600),
                         "complete")
        self.assertFalse(entry.exists())

    def test_gc_skips_ambiguous_metadata_and_removes_only_marked_old_staging(self):
        module = load_module()
        cache = self.run_root / module.RELEASE_CACHE_NAME
        cache.mkdir(parents=True)
        now = time.time()
        identity = {"schema": 1, "version": "v3.7",
                    "release_id": "release:v3.7:0123456789ab",
                    "content_digest": "sha256:" + "c" * 64,
                    "archive_sha256": "d" * 64}
        key = module._release_key(identity)
        old = cache / key
        old.mkdir()
        (old / "source").mkdir()
        (old / "marker.json").write_text(json.dumps({
            "schema": 1, "kind": "hearting-compute-release", "key": key,
            "identity": identity,
            "last_used_at": datetime.datetime.fromtimestamp(
                now - 20 * 86400, datetime.timezone.utc).isoformat(),
        }), encoding="utf-8")
        live = self.run_root / "oversized-live-meta"
        live.mkdir()
        (live / "meta.json").write_bytes(b"x" * (module.RELEASE_META_MAX_BYTES + 1))
        self.assertEqual(module._release_gc(self.run_root, cache, "current", now=now),
                         "skipped-live-metadata")
        self.assertTrue(old.exists())

        (live / "meta.json").unlink()
        unreadable = live / "meta.json"
        unreadable.write_text("{}", encoding="utf-8")
        original_read_bytes = Path.read_bytes
        def fail_meta_read(path):
            if path == unreadable:
                raise PermissionError("fixture unreadable metadata")
            return original_read_bytes(path)
        with mock.patch.object(Path, "read_bytes", fail_meta_read):
            self.assertEqual(module._release_live_references(self.run_root, cache), None)
        self.assertTrue(old.exists())

        # The daily stamp prevents another traversal until the interval expires.
        (live / "meta.json").unlink()
        staging_key = {"schema": 1, "version": "v3.8",
                       "release_id": "release:v3.8:1123456789ab",
                       "content_digest": "sha256:" + "e" * 64,
                       "archive_sha256": "f" * 64}
        stage_key = module._release_key(staging_key)
        aged = cache / f".stage-{stage_key}-123-1"
        fresh = cache / f".stage-{stage_key}-123-2"
        unmarked = cache / ".stage-unmarked-123-3"
        for stage, age in ((aged, now - 2 * 86400), (fresh, now + 24 * 3600)):
            stage.mkdir()
            (stage / "marker.json").write_text(json.dumps({
                "schema": 1, "kind": "hearting-compute-release", "key": stage_key,
                "identity": staging_key, "staging": True,
                "created_at": datetime.datetime.fromtimestamp(
                    age, datetime.timezone.utc).isoformat(),
            }), encoding="utf-8")
        unmarked.mkdir()
        self.assertEqual(module._release_gc(self.run_root, cache, "current",
                                            now=now + 25 * 3600), "complete")
        self.assertFalse(aged.exists())
        self.assertTrue(fresh.exists())
        self.assertTrue(unmarked.exists())

    def test_managed_and_unmanaged_forwarding_are_distinguished(self):
        module = load_module()
        remote_host = {"ssh_host": "fixture-remote"}
        unmanaged = self.make_home("unmanaged-home")
        self.assertEqual(module._select_payload_agent_home(
            {"AGENT_HOME": str(unmanaged)}, remote_host, self.run_root),
            (str(unmanaged), "unmanaged-forwarded",
             "unmanaged checkout forwarded; remote visibility is not guaranteed"))
        invalid = self.root / "invalid-managed"
        invalid.mkdir()
        (invalid / ".hearting-release.json").write_text("not-json", encoding="utf-8")
        payload, status, reason = module._select_payload_agent_home(
            {"AGENT_HOME": str(invalid)}, remote_host, self.run_root)
        self.assertEqual((payload, status), ("", "publish-failed"))
        self.assertIn("identity validation", reason)
        cache_root = self.root / "symlink-cache-run-root"
        cache_root.mkdir()
        outside = self.root / "outside-cache"
        outside.mkdir()
        (cache_root / module.RELEASE_CACHE_NAME).symlink_to(outside, target_is_directory=True)
        valid_identity = {"schema": 1, "version": "v3.1",
                          "release_id": "release:v3.1:0123456789ab",
                          "content_digest": "sha256:" + "a" * 64}
        with mock.patch.object(module, "_verified_release_identity",
                               return_value=valid_identity), \
                mock.patch.object(module, "_release_tree_safe", return_value=True):
            payload, status, reason = module._publish_managed_agent_home(
                self.root / "launcher-release", cache_root)
        self.assertEqual((payload, status), ("", "publish-failed"))
        self.assertIn("cache path is a symlink", reason)
        self.assertEqual(list(outside.iterdir()), [])

    def test_provenance_selection_is_allowlisted_and_validated(self):
        module = load_module()
        home = self.make_home()
        self.assertEqual(
            module._launcher_provenance({
                "AGENT_HOME": str(home),
                "AGENT_DISPATCH_ATTEMPT_ID": unique_attempt_id("att-9f2c4b1ad34e"),
            }),
            {"AGENT_HOME": str(home.resolve()),
             "AGENT_DISPATCH_ATTEMPT_ID": unique_attempt_id("att-9f2c4b1ad34e")})
        # An unknown attempt shape is omitted, never forwarded or executed.
        self.assertEqual(
            module._launcher_provenance({
                "AGENT_HOME": str(home),
                "AGENT_DISPATCH_ATTEMPT_ID": "bogus; touch /tmp/pwned",
            }),
            {"AGENT_HOME": str(home.resolve())})
        for bad in ("", "att-", "ATT-9f2c", "att-with space",
                    "att-" + "x" * 241, None, 7, ["att-9f2c"]):
            with self.subTest(bad=bad):
                self.assertFalse(module._valid_attempt_id(bad))
        for good in (unique_attempt_id("att-9f2c4b1ad34e"), "att-retry-abc123", "att-x",
                     "att-a.B_c-d"):
            with self.subTest(good=good):
                self.assertTrue(module._valid_attempt_id(good))

    def test_agent_home_prefers_env_then_resolver_then_nothing(self):
        module = load_module()
        home = self.make_home()
        other = self.make_home("other-home")

        def fail():
            raise AssertionError("resolver must not run when env is valid")

        self.assertEqual(
            module._resolve_launcher_agent_home({"AGENT_HOME": str(home)},
                                                _resolver=fail),
            str(home.resolve()))
        # A dangling env root falls through to the resolver, not to fabrication.
        self.assertEqual(
            module._resolve_launcher_agent_home(
                {"AGENT_HOME": str(self.root / "absent")},
                _resolver=lambda: str(other)),
            str(other.resolve()))
        self.assertEqual(
            module._resolve_launcher_agent_home(
                {}, _resolver=lambda: str(other)),
            str(other.resolve()))
        self.assertEqual(
            module._resolve_launcher_agent_home(
                {"CLAUDE_HOME": str(other)}, _resolver=fail),
            str(other.resolve()))
        for resolver in (lambda: str(self.root / "absent"),
                         lambda: "relative/path",
                         lambda: "",
                         lambda: (_ for _ in ()).throw(OSError("denied"))):
            with self.subTest(resolver=resolver):
                self.assertEqual(
                    module._resolve_launcher_agent_home({}, _resolver=resolver),
                    "")

    def test_agent_home_pins_a_pointer_release(self):
        module = load_module()
        real = self.make_home("release-1.2.3")
        link = self.root / "current"
        link.symlink_to(real)

        def fail():
            raise AssertionError("resolver must not run when env is valid")

        self.assertEqual(
            module._resolve_launcher_agent_home({"AGENT_HOME": str(link)},
                                                _resolver=fail),
            str(real.resolve()))

    def test_dry_run_shows_provenance_without_credentials_or_registry_paths(self):
        home = self.make_home()
        env = self.scrubbed_env(
            AGENT_HOME=str(home),
            AGENT_DISPATCH_ATTEMPT_ID=unique_attempt_id("att-9f2c4b1ad34e"),
            AWS_SECRET_ACCESS_KEY="canary-secret",
            SSH_AUTH_SOCK="/tmp/canary-agent.sock",
            AGENT_DISPATCH_JOBS="/tmp/canary-jobs.log",
            MY_ARBITRARY="canary-arbitrary",
            CODEX_THREAD_ID="launch-thread")
        result = self.run_tool("run", "here", "--name", "prov", "--dry-run",
                               "--", "bash", "-c", "echo hi", env=env)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("export AGENT_HOME=", result.stdout)
        self.assertIn(str(home.resolve()), result.stdout)
        self.assertIn("export AGENT_DISPATCH_ATTEMPT_ID=" + unique_attempt_id("att-9f2c4b1ad34e"),
                      result.stdout)
        # Without dispatch depth, this attempt's session identity is unresolved.
        self.assertNotIn("export CODEX_THREAD_ID=launch-thread", result.stdout)
        for canary in ("canary-secret", "canary-agent.sock", "canary-jobs.log",
                       "canary-arbitrary", "AWS_SECRET_ACCESS_KEY",
                       "SSH_AUTH_SOCK", "AGENT_DISPATCH_JOBS", "MY_ARBITRARY"):
            self.assertNotIn(canary, result.stdout)

    def test_unknown_provenance_is_empty_and_launch_stays_whole(self):
        env = self.scrubbed_env()
        dry = self.run_tool("run", "here", "--name", "bare", "--dry-run",
                            "--", "bash", "-c", "echo hi", env=env)
        self.assertEqual(dry.returncode, 0, dry.stderr)
        self.assertIn("export AGENT_HOME=''", dry.stdout)
        self.assertIn("export AGENT_DISPATCH_ATTEMPT_ID=''", dry.stdout)
        self.assertIn("export HEARTING_COMPUTE_RUN_ID=", dry.stdout)
        fakebin = self.root / "unknown-tmux-bin"
        install_fake_tmux(fakebin)
        env["PATH"] = str(fakebin) + os.pathsep + os.environ.get("PATH", "")
        result = self.run_tool("run", "here", "--name", "bare", "--",
                               "bash", "-c", "echo survived", env=env)
        self.assertEqual(result.returncode, 0, result.stderr)
        run_id = result.stdout.split()[1]
        self.wait_exit(run_id)
        self.assertEqual(
            (self.run_root / run_id / "log").read_text(encoding="utf-8").strip(),
            "survived")
        meta = json.loads(
            (self.run_root / run_id / "meta.json").read_text(encoding="utf-8"))
        self.assertEqual(meta["provenance"],
                         {"agent_home": None, "payload_agent_home": "",
                          "agent_home_status": "unknown",
                          "agent_home_reason": "launcher AGENT_HOME is unavailable",
                          "attempt_id": None, "session": None, "route": None})
        # The conda-selection field keeps its own meaning beside provenance.
        self.assertIsNone(meta["env"])

    def test_forwarded_provenance_crosses_a_scrubbed_tmux_boundary(self):
        home = self.make_home()
        attempt = unique_attempt_id("att-9f2c4b1ad34e")
        fakebin = self.root / "tmux-bin"
        install_fake_tmux(fakebin, stale_environment={
            "AGENT_HOME": "/foreign/old-release",
            "AGENT_DISPATCH_ATTEMPT_ID": unique_attempt_id("att-stale-owner"),
        })
        env = self.scrubbed_env(
            AGENT_HOME=str(home), AGENT_DISPATCH_ATTEMPT_ID=attempt,
            PATH=str(fakebin) + os.pathsep + os.environ.get("PATH", ""))
        result = self.run_tool(
            "run", "here", "--name", "prov-cross", "--", "bash", "-c",
            "printf '%s|%s' \"$AGENT_HOME\" \"${AGENT_DISPATCH_ATTEMPT_ID-}\"",
            env=env)
        self.assertEqual(result.returncode, 0, result.stderr)
        run_id = result.stdout.split()[1]
        self.wait_exit(run_id)
        # Only the preamble exports could have supplied these: the transport
        # itself started scrubbed.
        self.assertEqual(
            (self.run_root / run_id / "log").read_text(encoding="utf-8"),
            f"{home.resolve()}|{attempt}")
        meta = json.loads(
            (self.run_root / run_id / "meta.json").read_text(encoding="utf-8"))
        self.assertEqual(meta["provenance"],
                         {"agent_home": str(home.resolve()),
                          "payload_agent_home": str(home.resolve()),
                          "agent_home_status": "self",
                          "agent_home_reason": "self host keeps its pinned release path",
                          "attempt_id": attempt, "session": None, "route": None})

    def test_invalid_attempt_never_reaches_the_payload(self):
        home = self.make_home()
        env = self.scrubbed_env(
            AGENT_HOME=str(home),
            AGENT_DISPATCH_ATTEMPT_ID=unique_attempt_id("bogus; touch /tmp/prov-pwned"))
        dry = self.run_tool("run", "here", "--name", "prov-bad", "--dry-run",
                            "--", "bash", "-c", "echo hi", env=env)
        self.assertEqual(dry.returncode, 0, dry.stderr)
        self.assertIn("export AGENT_HOME=", dry.stdout)
        self.assertIn("export AGENT_DISPATCH_ATTEMPT_ID=''", dry.stdout)
        self.assertNotIn("prov-pwned", dry.stdout)

    def test_the_run_record_names_the_launching_route(self):
        module = load_module()
        route = self.root / "route.json"
        route.write_text(json.dumps({"route_id": "rt-0123456789abcdef"}))
        self.assertEqual(module._launcher_route({"AGENT_OWNER_ROUTE_FILE": str(route)}),
                         {"route_id": "rt-0123456789abcdef", "route_file": str(route), "source": "environment"})
        tools = str(Path(__file__).resolve().parents[1] / "tools")
        if tools not in sys.path:
            sys.path.insert(0, tools)
        tail = [{"ts": 1, "route_file": "/gone.json"}, {"ts": 2, "route_file": str(route)}]
        with mock.patch("fleet.route_chain.writer_identity", return_value=("claude", "sid-1")), \
             mock.patch("fleet.route_chain.read_tail", return_value=tail):
            found = module._launcher_route({})
            # Its outcome says it ended: a run the session starts now is not its work. Its own worker still names it.
            (self.root / "route.outcome.json").write_text("{}")
            self.assertIsNone(module._launcher_route({}))
            self.assertEqual(module._launcher_route({"AGENT_OWNER_ROUTE_FILE": str(route)})["source"], "environment")
        with mock.patch("fleet.route_chain.writer_identity", return_value=("claude", "sid-1")), \
             mock.patch("fleet.route_chain.read_tail", return_value=[]):
            self.assertIsNone(module._launcher_route({}))
        self.assertEqual((found["route_id"], found["source"]), ("rt-0123456789abcdef", "session-route-chain"))
        self.assertIsNone(module._launcher_route({"AGENT_OWNER_ROUTE_FILE": str(self.root / "absent.json")}))

    def test_provenance_keys_are_always_exported(self):
        home = self.make_home()
        env = self.scrubbed_env(
            AGENT_HOME=str(home),
            AGENT_DISPATCH_ATTEMPT_ID=unique_attempt_id("att-9f2c4b1ad34e"))
        dry = self.run_tool("run", "here", "--name", "prov-order",
                            "--dry-run", "--", "bash", "-c", "echo hi", env=env)
        self.assertEqual(dry.returncode, 0, dry.stderr)
        setup = dry.stdout.split("setup: ", 1)[1]
        self.assertIn("export AGENT_DISPATCH_ATTEMPT_ID=" + unique_attempt_id("att-9f2c4b1ad34e"), setup)
        self.assertIn("export AGENT_HOME=", setup)
        # Unknown here is the empty string, never an absent key a strict read dies on.
        unknown = self.run_tool("run", "here", "--name", "prov-unknown", "--dry-run", "--",
                                "bash", "-c", "echo hi", env=self.scrubbed_env(AGENT_HOME=str(home)))
        self.assertIn("export AGENT_DISPATCH_ATTEMPT_ID=''", unknown.stdout.split("setup: ", 1)[1])

    def run_with_foreign_transport(self, name, env):
        """Exercise stale server values against the per-launch env prefix."""
        fakebin = self.root / name
        install_fake_tmux(fakebin, stale_environment={
            "AGENT_HOME": "/foreign/stale-home",
            "AGENT_DISPATCH_ATTEMPT_ID": unique_attempt_id("att-unrelated-old-owner"),
        })
        env = {**env, "PATH": str(fakebin) + os.pathsep
               + os.environ.get("PATH", "")}
        result = self.run_tool(
            "run", "here", "--name", name, "--", "bash", "-c",
            "printf '%s|%s' \"$AGENT_HOME\" \"${AGENT_DISPATCH_ATTEMPT_ID-}\"",
            env=env)
        self.assertEqual(result.returncode, 0, result.stderr)
        run_id = result.stdout.split()[1]
        self.wait_exit(run_id)
        return run_id

    def test_unknown_provenance_clears_foreign_values(self):
        run_id = self.run_with_foreign_transport(
            "prov-foreign-unknown", self.scrubbed_env())
        self.assertEqual(
            (self.run_root / run_id / "log").read_text(encoding="utf-8"), "|")
        meta = json.loads(
            (self.run_root / run_id / "meta.json").read_text(encoding="utf-8"))
        self.assertEqual(meta["provenance"],
                         {"agent_home": None, "payload_agent_home": "",
                          "agent_home_status": "unknown",
                          "agent_home_reason": "launcher AGENT_HOME is unavailable",
                          "attempt_id": None, "session": None, "route": None})

    def test_invalid_attempt_clears_foreign_attempt_only(self):
        home = self.make_home()
        run_id = self.run_with_foreign_transport(
            "prov-foreign-invalid",
            self.scrubbed_env(AGENT_HOME=str(home),
                              AGENT_DISPATCH_ATTEMPT_ID=unique_attempt_id("bogus-value")))
        self.assertEqual(
            (self.run_root / run_id / "log").read_text(encoding="utf-8"),
            f"{home.resolve()}|")

    def test_known_provenance_overrides_foreign_values(self):
        home = self.make_home()
        attempt = unique_attempt_id("att-9f2c4b1ad34e")
        run_id = self.run_with_foreign_transport(
            "prov-foreign-known",
            self.scrubbed_env(AGENT_HOME=str(home),
                              AGENT_DISPATCH_ATTEMPT_ID=attempt))
        self.assertEqual(
            (self.run_root / run_id / "log").read_text(encoding="utf-8"),
            f"{home.resolve()}|{attempt}")


def probe_namespace():
    """The probe script's helper functions, without running its collection body."""
    source = load_module().PROBE_SCRIPT.split("python3 - <<'PY'\n", 1)[1].rsplit("\nPY", 1)[0]
    namespace = {}
    exec(compile(source.split("\ncpu_count = os.cpu_count()", 1)[0],
                 "<probe-helpers>", "exec"), namespace)
    return namespace


class ClaimRunRecipientTest(unittest.TestCase):
    """Claims use synthetic runs and remote identities, never an operating host."""

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.module = load_module()
        self.run_dir = self.root / "runs" / "here-1"
        self.run_dir.mkdir(parents=True)
        self.old = {"harness": "claude", "id": "old-session"}
        self.new = {"harness": "codex", "id": "new-session"}
        self.meta = {"run_id": "here-1", "host": "here",
                     "artifact_root": str(self.root / "artifacts"),
                     "provenance": {"session": self.old, "notify": self.old}}
        self.write_meta()
        self.identity = {"pid": 321, "start": 42, "cmdline_sha256": "a" * 64,
                         "run_id": "here-1"}
        self.config = {"run_root": self.run_dir.parent,
                       "hosts": {"here": {"hostname": "local", "transport": "local"}}}
        patches = [mock.patch.dict(os.environ, {"HARNESS_STATE_ROOT": str(self.root / "state"),
                                              "AGENT_ARTIFACT_ROOT": str(self.root / "artifacts")}),
                   mock.patch.object(self.module, "load_config", return_value=self.config),
                   mock.patch.object(self.module, "remote", side_effect=lambda *a, **kw:
                                     SimpleNamespace(returncode=0, stdout=json.dumps(self.identity))),
                   mock.patch("session_notice.notify", return_value={"state": "pending"})]
        for patch in patches:
            value = patch.start()
            self.addCleanup(patch.stop)
        self.notify = value
        watch = mock.patch.object(self.module, "_spawn_completion_watch", return_value=True)
        self.watch = watch.start()
        self.addCleanup(watch.stop)
        self.frozen = datetime.datetime(2026, 11, 14, 1, 2, 3)
        clock = mock.patch.object(self.module.datetime, "datetime", wraps=datetime.datetime)
        clock.start().now.return_value = self.frozen
        self.addCleanup(clock.stop)

    def write_meta(self):
        (self.run_dir / "meta.json").write_text(json.dumps(self.meta))

    def read_meta(self):
        return json.loads((self.run_dir / "meta.json").read_text())

    def claim(self, recipient=None, *, as_json=True):
        recipient = self.new if recipient is None else recipient
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            rc = self.module.cmd_claim(SimpleNamespace(
                host="here", pid=321, harness=recipient.get("harness"),
                session=recipient.get("id"), json=as_json))
        self.assertEqual(rc, 0)
        return json.loads(output.getvalue()) if as_json else output.getvalue()

    def test_claim_moves_end_notices_and_tells_the_previous_session_once(self):
        (self.run_dir / "meta.json").chmod(0o640)
        with mock.patch.object(self.module, "_observe_compute_experiment", return_value=None):
            self.module._report_run_end(self.run_dir, 0, None, lambda: 100)
            self.assertEqual(self.notify.call_args.args, ("claude", "old-session"))
            self.notify.reset_mock()
            moved = self.claim()["run_recipient"]
            self.assertEqual(moved["status"], "moved")
            self.assertIn("전에는 claude:old-session", moved["message"])
            self.notify.assert_called_once()
            self.assertEqual(self.notify.call_args.args, ("claude", "old-session"))
            self.assertIn("codex:new-session로 옮겨짐", self.notify.call_args.kwargs["text"])
            self.claim()
            self.notify.assert_called_once()  # the same claim is not a second handover
            self.notify.reset_mock()
            self.module._report_run_end(self.run_dir, 0, None, lambda: 200)
            self.notify.assert_called_once()
            self.assertEqual(self.notify.call_args.args, ("codex", "new-session"))
        provenance = self.read_meta()["provenance"]
        self.assertEqual(provenance["session"], self.new)
        self.assertEqual((self.run_dir / "meta.json").stat().st_mode & 0o777, 0o640)
        self.assertEqual(provenance["notify"], self.new)
        self.assertEqual(provenance["recipient_handovers"], [{
            "from": self.old, "to": self.new, "notify_from": self.old,
            "by": "compute-hosts claim", "at": "2026-11-14T01:02:03"}])

    def test_dispatch_claim_uses_registered_parent_and_keeps_worker_gpu_label(self):
        jobs = self.root / "jobs.log"
        owner = {"attempt_id": "att-owner", "worker_type": "owner", "dispatch_depth": "1",
                 "owner_route_id": "rt-claim", "owner_route_hash": "sha256:claim",
                 "parent_sid": "parent-seat", "parent_harness": "claude"}
        child = {"attempt_id": "att-child", "parent_attempt_id": "att-owner",
                 "worker_type": "stage", "dispatch_depth": "2", "route_id": "rt-claim",
                 "route_hash": "sha256:claim", "route_node": "execute"}
        jobs.write_text("".join("\t".join(("2099-01-01T00:00:00Z", "open", "/work", "/work",
                                           "fixture", ",".join(f"{k}={v}" for k, v in row.items()))) + "\n"
                                for row in (owner, child)))
        for depth, attempt in (("1", "att-owner"), ("2", "att-child")):
            for harness, key in (("codex", "CODEX_THREAD_ID"), ("claude", "CLAUDE_CODE_SESSION_ID")):
                with self.subTest(depth=depth, harness=harness):
                    self.write_meta()
                    env = {"HOME": str(self.root), "XDG_STATE_HOME": str(self.root / "state"),
                           "HARNESS_STATE_ROOT": str(self.root / "state"),
                           "FLEET_ROUTE_CHAIN_DIR": str(self.root / "chains"),
                           "AGENT_DISPATCH_ATTEMPT_ID": attempt, "AGENT_DISPATCH_DEPTH": depth,
                           "AGENT_DISPATCH_JOBS": str(jobs), key: "worker-thread"}
                    with mock.patch.dict(os.environ, env, clear=True):
                        result = self.claim({} if harness == "codex" else
                                            {"harness": harness, "id": "worker-thread"})
                    self.assertEqual(result["run_recipient"]["to"],
                                     {"harness": "claude", "id": "parent-seat"})
                    self.assertEqual(self.read_meta()["provenance"]["session"],
                                     {"harness": "claude", "id": "parent-seat"})
                    self.assertEqual(result["owner"]["id"], "worker-thread")
                    self.assertEqual(result["owner"]["harness"], harness)

    def test_dispatch_claim_without_parent_keeps_recipient_and_gpu_claim(self):
        before = (self.run_dir / "meta.json").read_bytes()
        for depth in ("1", "2"):
            with self.subTest(depth=depth), mock.patch.dict(os.environ, {
                    "HOME": str(self.root), "HARNESS_STATE_ROOT": str(self.root / "state"),
                    "AGENT_DISPATCH_JOBS": str(self.root / "missing-jobs.log"),
                    "AGENT_DISPATCH_ATTEMPT_ID": "att-missing", "AGENT_DISPATCH_DEPTH": depth,
                    "CODEX_THREAD_ID": "worker-thread"}, clear=True):
                result = self.claim({})
                self.assertEqual(result["run_recipient"]["status"], "unchanged")
                self.assertIn("dispatch 작업자 세션으로는 알림을 옮기지 않음",
                              result["run_recipient"]["message"])
                self.assertEqual((self.run_dir / "meta.json").read_bytes(), before)
                self.assertEqual(self.module._load_claims(self.run_dir.parent)[0]["owner"]["id"],
                                 "worker-thread")
        self.notify.assert_not_called()
        self.watch.assert_not_called()

    def test_watch_reads_the_new_recipient_on_its_next_progress_and_end(self):
        import resource_progress
        records, clock = [], [100.0]

        def sleep(seconds):
            clock[0] += seconds
            if len(records) == 1:
                self.claim()
            else:
                (self.run_dir / "exit_code").write_text("0")

        with mock.patch.object(resource_progress, "observe_experiment",
                               side_effect=lambda record, *a, **kw: records.append(record)), \
                mock.patch.object(self.module, "_run_quiet_since", return_value=None):
            self.module._watch_run(SimpleNamespace(run_dir=self.run_dir), sleep=sleep, now=lambda: clock[0])
        self.assertEqual([r["session"] for r in records], [self.old, self.new, self.new])
        self.assertEqual([r["notify"] for r in records], [self.old, self.new, self.new])
        for record, expected in zip(records, (self.old, self.new, self.new)):
            self.assertEqual([(r["harness"], r["session_id"])
                              for r in resource_progress._notice_targets(record)],
                             [(expected["harness"], expected["id"])])
        ended = [call for call in self.notify.call_args_list if call.kwargs["key"].startswith("compute-run:")]
        self.assertEqual([call.args for call in ended], [("codex", "new-session")])

    def test_successive_claims_keep_both_handovers_and_last_recipient(self):
        self.claim()
        last = {"harness": "opencode", "id": "last-session"}
        self.claim(last)
        provenance = self.read_meta()["provenance"]
        self.assertEqual(provenance["session"], last)
        self.assertEqual([(r["from"], r["to"]) for r in provenance["recipient_handovers"]],
                         [(self.old, self.new), (self.new, last)])
        self.assertEqual([call.args for call in self.notify.call_args_list],
                         [("claude", "old-session"), ("codex", "new-session")])
        self.assertNotEqual(*[call.kwargs["key"] for call in self.notify.call_args_list])

    def test_old_seat_retirement_does_not_redirect_the_claim_but_new_seat_handoff_does(self):
        import session_tidy as tidy
        from peer_obligations import _ordinary_notice_target
        from split_module_fixture import patch_split
        from harness_capabilities import parent_completion
        self.claim()
        self.notify.reset_mock()
        with mock.patch.object(self.module, "_observe_compute_experiment", return_value=None):
            self.module._report_run_end(self.run_dir, 0, None, lambda: 100)
        binding = {"jobs": str(self.root / "state" / "jobs.log"), "storage_recipient": "new-session",
                   "lineage": self.notify.call_args.kwargs["lineage"]}
        carrier = parent_completion("codex")["carrier"]
        with patch_split(tidy, "state_root", return_value=self.root / "state"):
            tidy._append_ledger_entry(tidy.Seat("pane", "old-successor"), {
                "event": "handover", "from": {"harness": "claude", "sid": "old-session"},
                "sid": "old-successor", "harness": "claude", "source": "retire", "bindings": [], "ts": 10.0})
            self.assertEqual(_ordinary_notice_target(binding, carrier),
                             ("codex", "new-session", "new-session"))
            tidy._append_ledger_entry(tidy.Seat("pane", "new-successor"), {
                "event": "handover", "from": {"harness": "codex", "sid": "new-session"},
                "sid": "new-successor", "harness": "opencode", "source": "retire", "bindings": [], "ts": 20.0})
            self.assertEqual(_ordinary_notice_target(binding, carrier),
                             ("opencode", "new-successor", "new-session"))

    def test_ineligible_runs_keep_recipients_and_still_record_gpu_claim(self):
        for case in ("ended", "host", "run-id", "no-run-id", "resource", "owner-wait",
                     "corrupt", "bad-provenance", "bad-history", "unreadable-env", "unsafe-id", "symlink"):
            with self.subTest(case=case):
                self.identity = {"pid": 321, "start": 42, "cmdline_sha256": "a" * 64, "run_id": "here-1"}
                self.meta = {"host": "here", "run_id": "here-1", "provenance": {"session": self.old}}
                if case == "host": self.meta["host"] = "elsewhere"
                if case == "run-id": self.meta["run_id"] = "another-run"
                if case == "no-run-id": self.identity.pop("run_id")
                if case == "unsafe-id": self.identity["run_id"] = "../elsewhere"
                if case == "unreadable-env": self.identity["run_id_error"] = "process environment unreadable"
                if case == "resource": self.meta["provenance"]["resource"] = {"owner_wait": {"session_id": "owner"}}
                if case == "owner-wait": self.meta["owner_wait"] = {"session_id": "owner"}
                if case == "bad-provenance": self.meta["provenance"] = []
                if case == "bad-history": self.meta["provenance"]["recipient_handovers"] = {}
                self.write_meta()
                path = self.run_dir / "meta.json"
                if case == "corrupt": path.write_text("{broken")
                if case == "ended": (self.run_dir / "exit_code").write_text("0")
                if case == "symlink":
                    target = self.root / "unrelated.json"
                    target.write_bytes(path.read_bytes())
                    path.unlink()
                    path.symlink_to(target)
                before = path.read_bytes()
                result = self.claim()
                self.assertEqual(result["run_recipient"]["status"], "unchanged")
                expected = "등록 실행이 아니어서 옮길 알림 없음" if case == "no-run-id" else "옮기지 못함"
                self.assertIn(expected, result["run_recipient"]["message"])
                self.assertEqual(path.read_bytes(), before)
                self.assertEqual(self.module._load_claims(self.run_dir.parent)[0]["owner"]["id"], "new-session")
                self.notify.assert_not_called()
                (self.run_dir / "exit_code").unlink(missing_ok=True)
                path.unlink()

    def test_failed_atomic_replace_leaves_original_meta_and_gpu_claim(self):
        before = (self.run_dir / "meta.json").read_bytes()
        replace = os.replace

        def fail_meta(source, target):
            if Path(target).name == "meta.json":
                raise PermissionError("fixture")
            return replace(source, target)

        with mock.patch.object(self.module.os, "replace", side_effect=fail_meta):
            result = self.claim()
        self.assertIn("PermissionError", result["run_recipient"]["message"])
        self.assertEqual((self.run_dir / "meta.json").read_bytes(), before)
        self.assertEqual(len(self.module._load_claims(self.run_dir.parent)), 1)
        self.assertEqual(list(self.run_dir.glob(".claim-*")), [])
        self.notify.assert_not_called()

    def test_explicit_or_unambiguous_session_is_used_without_guessing(self):
        with mock.patch.dict(os.environ, {"CODEX_THREAD_ID": "env-session"}, clear=True):
            self.assertEqual(self.claim({})["run_recipient"]["to"],
                             {"harness": "codex", "id": "env-session"})
        before = (self.run_dir / "meta.json").read_bytes()
        for env in ({}, {"CODEX_THREAD_ID": "a", "CLAUDE_SESSION_ID": "b"}):
            with mock.patch.dict(os.environ, env, clear=True), self.assertRaises(self.module.ConfigError):
                self.claim({})  # the existing GPU claim rejects unknown/ambiguous identity
        # Existing explicit GPU labels allow controls; never use one as a notice recipient.
        result = self.claim({"harness": "codex", "id": "unknown\nidentity"})
        self.assertIn("신원을 확인할 수 없음", result["run_recipient"]["message"])
        self.assertEqual((self.run_dir / "meta.json").read_bytes(), before)

    def test_sessionless_claim_attaches_watch_once_without_rewriting_dispatch_meta(self):
        self.meta["provenance"] = {"session": None, "route": None}
        self.write_meta()
        self.claim()
        self.watch.assert_called_once()
        args, kwargs = self.watch.call_args
        self.assertEqual(args, (self.run_dir, self.read_meta()))
        self.assertEqual(args[1]["provenance"]["session"], self.new)
        self.assertEqual(kwargs["environ"]["AGENT_DISPATCH_DEPTH"], "0")
        self.claim()
        self.watch.assert_called_once()

    def test_watch_start_failure_is_visible_after_recipient_moves(self):
        self.watch.return_value = False
        result = self.claim()["run_recipient"]
        self.assertEqual(result["status"], "moved")
        self.assertIn("감시자를 시작하지 못함", result["warnings"][0])
        self.assertEqual(self.read_meta()["provenance"]["session"], self.new)

    def test_blank_session_aliases_are_ignored_but_explicit_gpu_owner_still_wins(self):
        env = {"CLAUDE_CODE_SESSION_ID": "claude-session", "CODEX_THREAD_ID": "",
               "CODEX_SESSION_ID": "", "OPENCODE_SESSION_ID": ""}
        with mock.patch.dict(os.environ, env, clear=True):
            result = self.claim({})
            self.assertEqual(result["owner"]["harness"], "claude")
            self.assertEqual(result["owner"]["id"], "claude-session")
            self.assertEqual(result["run_recipient"]["to"],
                             {"harness": "claude", "id": "claude-session"})
            result = self.claim()
            self.assertEqual(result["owner"]["id"], self.new["id"])
            self.assertEqual(result["run_recipient"]["to"], self.new)
        with mock.patch.dict(os.environ, {**env, "CLAUDE_SESSION_ID": "other-session"}, clear=True):
            with self.assertRaises(self.module.ConfigError):
                self.claim({})

    def test_notify_is_not_added_when_absent_and_distinct_old_targets_are_each_told(self):
        self.meta["provenance"]["notify"] = {"harness": "opencode", "id": "old-supervisor"}
        self.write_meta()
        self.claim()
        self.assertEqual({call.args for call in self.notify.call_args_list},
                         {("claude", "old-session"), ("opencode", "old-supervisor")})
        self.meta["provenance"].pop("notify")
        self.write_meta()
        self.claim()
        self.assertNotIn("notify", self.read_meta()["provenance"])

    def test_handover_notice_failure_is_visible_and_does_not_undo_claim(self):
        self.notify.side_effect = OSError("fixture")
        output = self.claim(as_json=False)
        self.assertIn("claimed here pid 321 -> codex:new-sess", output)
        self.assertIn("run here-1의 알림은 이제 이 세션으로 옴 (전에는 claude:old-session)", output)
        self.assertIn("warning: claude:old-session에 인계 알림을 남기지 못함", output)
        self.assertEqual(self.read_meta()["provenance"]["session"], self.new)

    def test_identity_probe_reads_only_the_claimed_pid_environment(self):
        proc = self.root / "proc"
        for pid, run_id in ((321, "here-1"), (123, "parent-run")):
            folder = proc / str(pid)
            folder.mkdir(parents=True)
            fields = ["S", "123"] + ["0"] * 18
            fields[19] = "42"
            (folder / "stat").write_text(f"{pid} (fixture) " + " ".join(fields))
            uid = os.geteuid()
            (folder / "status").write_text(f"Uid: {uid} {uid} {uid} {uid}\n")
            (folder / "cmdline").write_bytes(b"fixture\0")
            (folder / "environ").write_bytes(b"PRIVATE=never-export\0HEARTING_COMPUTE_RUN_ID=" + run_id.encode() + b"\0")
        script = self.module.CLAIM_IDENTITY_SCRIPT.replace('Path("/proc")', f"Path({str(proc)!r})")
        for content, expected in ((b"HEARTING_COMPUTE_RUN_ID=here-1\0", "here-1"), (b"", None)):
            (proc / "321" / "environ").write_bytes(content)
            result = subprocess.run(["sh"], input=script, text=True, capture_output=True,
                                    env={**os.environ, "HEARTING_CLAIM_PID": "321"}, timeout=10)
            self.assertEqual(result.returncode, 0, result.stderr)
            identity = json.loads(result.stdout)
            self.assertEqual(identity["run_id"], expected)
            self.assertNotIn("parent-run", result.stdout)
            self.assertNotIn("PRIVATE", result.stdout)
        (proc / "321" / "environ").unlink()
        result = subprocess.run(["sh"], input=script, text=True, capture_output=True,
                                env={**os.environ, "HEARTING_CLAIM_PID": "321"}, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("unreadable", json.loads(result.stdout)["run_id_error"])


class CompletionWatchTest(unittest.TestCase):
    """A run started from an interactive session tells that session once when it ends."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self._runtime_env = mock.patch.dict(os.environ, {
            "AGENT_ARTIFACT_ROOT": str(self.root / "artifacts"),
            "HARNESS_STATE_ROOT": str(self.root / "state"),
        })
        self._runtime_env.start()
        self.addCleanup(self._runtime_env.stop)
        runner = mock.patch("peer_obligations.ensure_normal_runner", return_value=False)
        recovery = mock.patch("peer_obligations.request_dispatch_reconciliation", return_value=False)
        runner.start(); recovery.start()
        self.addCleanup(runner.stop); self.addCleanup(recovery.stop)
        self.run_dir = self.root / "runs" / "here-1"
        self.run_dir.mkdir(parents=True)
        self.meta = {"run_id": "here-1", "host": "here", "artifact_root": str(self.root / "artifacts"),
                     "provenance": {"session": {"harness": "claude", "id": "sid-7"},
                                    "route": {"route_id": "rt-0123456789abcdef"}}}
        (self.run_dir / "meta.json").write_text(json.dumps(self.meta))

    def test_only_an_interactive_session_launch_is_watched(self):
        module = load_module()
        spawned = []
        spawn = lambda argv, **kw: spawned.append(argv)
        self.assertTrue(module._spawn_completion_watch(self.run_dir, self.meta, environ={}, spawn=spawn))
        self.assertEqual(spawned[0][2:], ["watch-run", str(self.run_dir)])
        empty = self.root / "jobs.log"
        empty.write_text("")
        self.assertFalse(module._spawn_completion_watch(self.run_dir, self.meta, spawn=spawn, environ={
            "AGENT_DISPATCH_DEPTH": "1", "AGENT_DISPATCH_JOBS": str(empty)}))      # no owner row: nobody to tell
        no_session = {**self.meta, "provenance": {"session": None}}
        self.assertFalse(module._spawn_completion_watch(self.run_dir, no_session, environ={}, spawn=spawn))
        self.assertEqual(len(spawned), 1)

    def test_another_servers_observer_does_not_keep_this_one_out(self):
        """Every server sees the run folder: a lock there let one server's observer keep out the one of the server
        the session is on, and the end was told where nobody was (12-30)."""
        module = load_module()
        (self.run_dir / "exit_code").write_text("0\n")
        with (self.run_dir / ".observation-watch.lock").open("a+") as held, mock.patch("session_notice.notify") as notify:
            fcntl.flock(held, fcntl.LOCK_EX)
            module.cmd_watch_run(SimpleNamespace(run_dir=str(self.run_dir)), sleep=lambda _s: self.fail("waited"))
        self.assertEqual([call.args[:2] for call in notify.call_args_list], [("claude", "sid-7")])

    def test_the_watch_waits_for_the_exit_code_and_leaves_one_notice(self):
        module = load_module()
        clock, slept = [0.0], []

        def sleep(seconds):
            slept.append(seconds)
            clock[0] += seconds
            (self.run_dir / "exit_code").write_text("3\n")

        state = self.root / "state"
        with mock.patch.dict(os.environ, {"HARNESS_STATE_ROOT": str(state)}):
            os.environ.pop("AGENT_DISPATCH_JOBS", None)
            module.cmd_watch_run(SimpleNamespace(run_dir=str(self.run_dir)), sleep=sleep, now=lambda: clock[0])
            utilities = str(Path(module.__file__).resolve().parent)
            sys.path.insert(0, utilities)
            import dispatch_session_sweep as sweep
            claimed, _ = sweep.sweep_deliver(state / "dispatch", "claude-parent-runtime", "sid-7")
        self.assertEqual(slept, [module.COMPLETION_POLL_SECONDS])
        self.assertEqual(len(claimed), 1)
        text = sweep.delivery_context([(state / "dispatch", claimed)])
        self.assertIn("run here-1 on here ended with exit 3; 마지막 지표 없음", text)
        self.assertIn(str(self.root / "artifacts" / "resource-runs" / "here-1.json"), text)
        self.assertEqual(claimed[0]["route_id"], "rt-0123456789abcdef")

    def test_watch_polls_metrics_and_terminal_notice_names_public_record(self):
        module = load_module()
        import resource_progress
        metrics_root = self.root / "experiment"
        (metrics_root / "logs").mkdir(parents=True)
        (metrics_root / "logs" / "epochs.jsonl").write_text(
            '{"epoch":1,"split":"valid","losses":{"L_se":-8.77}}\n')
        self.meta.update(started_at="1970-01-01T00:00:00+00:00", output_dir=str(metrics_root))
        (self.run_dir / "meta.json").write_text(json.dumps(self.meta))
        clock, sleeps, notices = [0.0], [0], []
        def sleep(_seconds):
            sleeps[0] += 1
            clock[0] += 7200
            if sleeps[0] == 2:
                (self.run_dir / "exit_code").write_text("0\n")
        state_file = self.root / "runtime" / "observation.json"
        state_file.parent.mkdir()
        def note(*args, **kwargs):
            notices.append(kwargs)
            return {"state": "pending"}
        with mock.patch.object(resource_progress, "_observation_state_path", return_value=state_file), \
                mock.patch("session_notice.notify", side_effect=note):
            module.cmd_watch_run(SimpleNamespace(run_dir=str(self.run_dir)),
                                 sleep=sleep, now=lambda: clock[0])
        self.assertEqual(sleeps[0], 2)
        self.assertTrue(any(str(item.get("subject", "")).startswith("experiment checkpoint")
                            for item in notices))
        completion = next(item for item in notices if item.get("subject") == "compute run")
        self.assertIn("L_se=-8.77@1", completion["text"])
        self.assertIn(str(self.root / "artifacts" / "resource-runs" / "here-1.json"),
                      completion["text"])
        record = resource_progress.read_public_run_record(
            self.root / "artifacts", "here-1")
        self.assertEqual(record["status"], "finished")

    @unittest.skipUnless(sys.platform.startswith("linux"), "reads /proc")
    def test_a_training_launched_without_a_folder_is_found_by_the_curve_file_it_holds_open(self):
        """12-30: a 70-hour training that declared no folder was missing from every list of experiments."""
        module = load_module()
        import resource_progress
        patched = mock.patch.object(module, "load_config", return_value={
            "run_root": self.root / "runs", "hosts": {"here": {"ssh_host": module.LOCAL}}})
        patched.start()
        self.addCleanup(patched.stop)
        def training(name, run_id="here-1"):
            events = self.root / name / "tensorboard" / "events.out.tfevents.1.here"
            events.parent.mkdir(parents=True)
            child = subprocess.Popen([sys.executable, "-c", "import sys; f = open(sys.argv[1], 'w'); print(flush=True); sys.stdin.read()",
                                      str(events)], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                     env={**os.environ, "HEARTING_COMPUTE_RUN_ID": run_id})
            self.addCleanup(child.wait)
            self.addCleanup(child.stdin.close)
            self.addCleanup(child.stdout.close)
            child.stdout.readline()
        folder = str(self.root / "curves")
        training("another-run", run_id="here-10")
        self.meta.update(gpus="0", output_dir=None)
        self.assertIsNone(module._open_curve_folder(self.meta))
        training("curves")
        self.assertEqual(module._open_curve_folder(self.meta), folder)
        self.assertIsNone(module._open_curve_folder({**self.meta, "output_dir": "/declared"}))     # what it says wins
        self.assertIsNone(module._open_curve_folder({**self.meta, "gpus": None}))

        self.meta["started_at"] = "1970-01-01T00:00:00+00:00"
        (self.run_dir / "meta.json").write_text(json.dumps(self.meta))
        before, clock, seen = (self.run_dir / "meta.json").read_bytes(), [0.0], []
        def sleep(_seconds):
            clock[0] += module.CURVE_LOOK_SECONDS
            seen.append(resource_progress.read_public_run_record(self.root / "artifacts", "here-1")["output_dir"])
            (self.run_dir / "exit_code").write_text("0\n")
        state = self.root / "runtime" / "observation.json"
        state.parent.mkdir()
        with mock.patch.object(resource_progress, "_observation_state_path", return_value=state), \
                mock.patch("session_notice.notify", return_value={"state": "pending"}):
            module.cmd_watch_run(SimpleNamespace(run_dir=str(self.run_dir)), sleep=sleep, now=lambda: clock[0])
        record = resource_progress.read_public_run_record(self.root / "artifacts", "here-1")
        self.assertEqual((seen, record["output_dir"], record["status"]), ([folder], folder, "finished"))
        self.assertEqual((self.run_dir / "meta.json").read_bytes(), before)      # completion receipts bind its hash
        training("second")
        self.assertIsNone(module._open_curve_folder(self.meta))                  # two folders: not one answer

    def test_rootless_compute_observation_uses_exact_admission_and_shared_summary(self):
        module = load_module()
        import hashlib
        import resource_progress
        bundle = self.run_dir / "unfamiliar-bundle"
        bundle.mkdir()
        (bundle / "execution.json").write_text(json.dumps({
            "run_id": "here-1", "started_at": 0}))
        (bundle / "decision.json").write_text(json.dumps({
            "admitted": False, "snapshot": {"t": 900},
            "reasons": ["capacity"]}))
        self.meta["started_at"] = "1970-01-01T00:00:00+00:00"
        self.meta.pop("output_dir", None)
        (self.run_dir / "meta.json").write_text(json.dumps(self.meta))
        state = self.root / "runtime" / "rootless-observation.json"
        state.parent.mkdir(parents=True, exist_ok=True)
        with mock.patch.object(resource_progress, "_observation_state_path", return_value=state), \
                mock.patch("session_notice.notify", return_value={"state": "pending"}):
            result = module._observe_compute_experiment(self.meta, self.run_dir, 1000)
        self.assertIsNotNone(result)
        self.assertEqual(result["observation"]["admission"]["state"], "waiting")
        self.assertIsNone(result["observation"]["reached"])
        self.assertIsNone(result["observation"]["eta_seconds"])
        summary = module._compute_observation_summary(result)
        self.assertIn("admission waiting", summary)
        self.assertIn("sample ratio 1.0", summary)
        self.assertNotIn("wait duration", summary.lower())

        source = self.root / "writer" / "observation.json"
        source.parent.mkdir()
        source.write_text(json.dumps({"observed_at": 950, "finished_cells": 21}))
        proof = self.root / "writer-proof.json"
        proof.write_text(json.dumps({"target": "here-1", "writer": "writer-1"}))
        binding = {"target_run_id": "here-1", "row_key": "compute-row",
            "path": str(source), "writer_run_id": "writer-1",
            "timestamp_pointer": "/observed_at", "scope": "shared-results",
            "counters": [{"name": "finished_cells", "pointer": "/finished_cells",
                          "comparison_eligible": False}],
            "proofs": [{"path": str(proof),
                "sha256": hashlib.sha256(proof.read_bytes()).hexdigest(),
                "assertions": [{"pointer": "/target", "equals": "here-1"},
                               {"pointer": "/writer", "equals": "writer-1"}]}]}
        self.meta["provenance"]["resource"] = {"row_id": "compute-row",
            "observation": {"source_bindings": [binding]}}
        with mock.patch.object(resource_progress, "_observation_state_path", return_value=state), \
                mock.patch("session_notice.notify", return_value={"state": "pending"}):
            # A binding attached later is judged at the next minute look, like any other source.
            attached = module._observe_compute_experiment(self.meta, self.run_dir, 1060)
            self.meta["provenance"]["resource"].pop("observation")
            reattached = module._observe_compute_experiment(self.meta, self.run_dir, 1121)
        self.assertEqual(attached["observation"]["source_observations"][0]["value"], 21)
        self.assertEqual(reattached["observation"]["source_observations"][0]["writer_run_id"],
                         "writer-1")
        record = resource_progress.read_public_run_record(self.root / "artifacts", "here-1")
        self.assertEqual(record["progress"]["observed_counters"][0]["value"], 21)

    def test_watch_outlives_old_deadline_and_waits_for_a_valid_exit_code(self):
        module = load_module()
        clock, calls, notices = [0.0], [], []
        exit_file = self.run_dir / 'exit_code'
        exit_file.write_text('')
        def sleep(_seconds):
            calls.append(True)
            clock[0] += 8 * 86400
            exit_file.write_text('partial' if len(calls) < 3 else '7\n')
        with mock.patch('session_notice.notify', side_effect=lambda *a, **kw: notices.append(kw)):
            module.cmd_watch_run(SimpleNamespace(run_dir=str(self.run_dir)), sleep=sleep, now=lambda: clock[0])
        self.assertEqual(len(calls), 3)
        completion = [notice for notice in notices if notice.get('subject') == 'compute run']
        self.assertEqual(len(completion), 1)
        self.assertIn('ended with exit 7', completion[0]['text'])

    def test_remote_observation_uses_only_declared_namespace_reverse_mapping(self):
        module = load_module()
        import resource_progress
        source = self.root / "nas-source" / "experiment"
        (source / "logs").mkdir(parents=True)
        (source / "logs" / "epochs.jsonl").write_text(
            '{"epoch":1,"split":"valid","losses":{"L_se":-8.0}}\n')
        target = "/host-ns/output"
        mapping = {target: str(self.root / "nas-source")}
        state = self.root / "runtime" / "state.json"
        state.parent.mkdir()
        meta = {"run_id": "remote-metrics-run", "host": "remote",
                "artifact_root": str(self.root / "artifacts"),
                "host_is_local": False, "run_root": "/shared/runs",
                "output_dir": target + "/experiment", "path_namespace": mapping,
                "started_at": "1970-01-01T00:00:00+00:00",
                "provenance": {"route": {"route_id": "route-remote"}}}
        with mock.patch.object(resource_progress, "_observation_state_path", return_value=state):
            result = module._observe_compute_experiment(meta, self.run_dir, 7200)
        self.assertEqual(result["metric_root"], str(source))
        self.assertEqual(result["record_path"],
                         str(self.root / "artifacts" / "resource-runs" / "remote-metrics-run.json"))
        meta["run_id"] = "unmapped-remote-run"
        meta["output_dir"] = "/host-only/private/output"
        with mock.patch.object(resource_progress, "_observation_state_path", return_value=state.with_name("other.json")):
            unmapped = module._observe_compute_experiment(meta, self.run_dir, 7200)
        self.assertIsNone(unmapped["metric_root"])

        def reason(run_id):
            record = resource_progress.read_public_run_record(self.root / "artifacts", run_id)
            return record["output_dir_state"], record["output_dir_reason"], record["output_dir"]
        # A declared folder the observer cannot map is not reported as undeclared.
        self.assertEqual(reason("unmapped-remote-run"), ("unknown", "remote-unmapped", None))
        variants = {
            # the namespace source is not mounted where the observer runs
            "unmounted-source-run": {"output_dir": target + "/experiment",
                                     "path_namespace": {target: str(self.root / "absent-mount")}},
            # a remote host without a namespace, outside the shared run root
            "plain-remote-run": {"output_dir": "/host-only/private/output", "path_namespace": None},
            # ... nor there, but the shared run root opens here at its own path: the folder does too
            "own-path-run": {"output_dir": str(source), "run_root": str(self.root / "nas-source" / "runs"),
                             "path_namespace": {str(self.root / "nas-source"): str(self.root / "absent-mount")}},
            # a remote host without a namespace, on the mount that holds the shared run root
            "shared-mount-run": {"output_dir": str(source), "run_root": str(self.root / "nas-source" / "runs"),
                                 "path_namespace": None},
            # no declaration at all stays not-declared
            "undeclared-remote-run": {"output_dir": None, "path_namespace": None},
        }
        (self.root / "nas-source" / "runs").mkdir()
        for run_id, change in variants.items():
            variant = {**meta, **change, "run_id": run_id}
            with mock.patch.object(resource_progress, "_observation_state_path",
                                   return_value=state.with_name(run_id + ".json")), \
                 mock.patch.object(resource_progress.os.path, "ismount",
                                   side_effect=lambda path: Path(path) in (self.root / "nas-source", Path("/"))):
                module._observe_compute_experiment(variant, self.run_dir, 7200)
        self.assertEqual(reason("unmounted-source-run"), ("unknown", "remote-unmapped", None))
        self.assertEqual(reason("plain-remote-run"), ("unknown", "remote-unmapped", None))
        self.assertEqual(reason("undeclared-remote-run"), ("unknown", "not-declared", None))
        for run_id in ("own-path-run", "shared-mount-run"):
            self.assertEqual(reason(run_id), ("present", None, str(source)), run_id)

    def test_a_run_a_worker_starts_in_a_route_tells_the_routes_parent_session(self):
        module = load_module()
        jobs = self.root / "jobs.log"
        jobs.write_text("")
        meta = {**self.meta, "provenance": {**self.meta["provenance"], "attempt_id": "att-worker-1",
                                           "session": {"harness": "claude", "id": "sid-parent"},
                                           "notify": {"harness": "claude", "id": "sid-parent"}}}
        spawned = []
        self.assertTrue(module._spawn_completion_watch(self.run_dir, meta, spawn=lambda argv, **kw: spawned.append(argv),
                                                       environ={"AGENT_DISPATCH_DEPTH": "2", "AGENT_DISPATCH_JOBS": str(jobs)}))
        recorded = json.loads((self.run_dir / "meta.json").read_text())
        self.assertEqual(recorded["provenance"]["notify"], {"harness": "claude", "id": "sid-parent"})
        (self.run_dir / "exit_code").write_text("0\n")
        state = self.root / "state"
        with mock.patch.dict(os.environ, {"HARNESS_STATE_ROOT": str(state)}):
            os.environ.pop("AGENT_DISPATCH_JOBS", None)
            module.cmd_watch_run(SimpleNamespace(run_dir=str(self.run_dir)), sleep=lambda s: None, now=lambda: 0.0)
            sys.path.insert(0, str(Path(module.__file__).resolve().parent))
            import dispatch_session_sweep as sweep
            mine, _ = sweep.sweep_deliver(state / "dispatch", "claude-parent-runtime", "sid-worker")
            parents, _ = sweep.sweep_deliver(state / "dispatch", "claude-parent-runtime", "sid-parent")
        self.assertEqual((len(mine), len(parents)), (0, 1))          # the parent, not the worker's own session
        self.assertIn("started by attempt att-worker-1 in route rt-0123456789abcdef",
                      parents[0]["receipt"]["text"])
        # A normal end with no metric is quiet: the parent reads it on the one routine line.
        self.assertEqual(parents[0]["receipt"]["subject"], "compute run, quiet")
        self.assertIn("Routine, nothing to do (1 run): 1 ended normally (1 short or without metrics) -- here-1",
                      sweep.delivery_context([(state / "dispatch", parents)]))

    def _end_of_a_worker_run(self, harness, carrier, *, attempt_status="open", code=0, seconds=30,
                             metric=False, claimed=False, with_session=True, token="1", then=None, receipt=False):
        """One run end a registered worker started under a `harness` supervisor, as the supervisor's
        carrier sees it: (subject, whether the notice waits for the supervisor's next delivery), or
        with `receipt` the stored notice receipt itself."""
        module = load_module()
        attempt, supervisor = f"att-worker-{harness}-{token}", f"sid-supervisor-{harness}-{token}"
        state = self.root / f"state-{harness}-{token}"
        state.mkdir()
        jobs = state / "jobs.log"
        meta_row = ",".join(("attempt_schema_version=2", f"attempt_id={attempt}", "dispatch_depth=2",
                             "worker_type=stage", "harness=claude", f"parent_sid={supervisor}",
                             f"parent_completion_delivery={carrier}"))
        stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        jobs.write_text("\t".join((stamp, attempt_status, "/repo", "/wt", "worker", meta_row)) + "\n")
        session = {"harness": harness, "id": supervisor} if with_session else None
        provenance = {"attempt_id": attempt, "route": {"route_id": "rt-0123456789abcdef"},
                      "session": session, "notify": session}
        if claimed:
            provenance["recipient_handovers"] = [{"from": session, "to": session, "by": "compute-hosts claim"}]
        run_dir = self.root / f"run-{harness}-{token}"
        run_dir.mkdir()
        started = datetime.datetime.fromtimestamp(1000.0).isoformat(timespec="seconds")
        (run_dir / "meta.json").write_text(json.dumps({
            "run_id": f"here-{token}", "host": "here", "started_at": started, "provenance": provenance}))
        observed = {"observation": {"summary": {"latest": {"value": 0.5}}}} if metric else None
        with mock.patch.dict(os.environ, {"HARNESS_STATE_ROOT": str(state), "AGENT_DISPATCH_JOBS": str(jobs)}), \
                mock.patch.object(module, "_observe_compute_experiment", return_value=observed):
            sys.path.insert(0, str(Path(module.__file__).resolve().parent))
            import dispatch_session_sweep as sweep
            import session_notice
            module._report_run_end(run_dir, code, None, lambda: 1000.0 + seconds)
            if then:  # the worker is closed after the end was held back, before the supervisor's next delivery
                jobs.write_text(jobs.read_text().replace("\topen\t", "\t" + then + "\t", 1))
            records, _ = sweep.sweep_deliver(state, carrier, supervisor)
        if not with_session:
            self.assertEqual(records, [])
            return None
        self.assertEqual(len(records), 1)
        if receipt:
            return records[0]["receipt"]
        return (records[0]["receipt"]["subject"],
                session_notice.waits_for_next_delivery(records[0], harness, supervisor, jobs))

    def test_every_carrier_receives_the_runs_exit_code_and_host_as_receipt_fields(self):
        # The run's end states how and where it ended in fields its readers judge it by (not its words),
        # in one receipt shape for every harness's carrier.
        import dispatch_session_sweep as sweep
        import session_notice
        carriers = (("claude", "claude-parent-runtime"), ("codex", "codex-native-queue"),
                    ("opencode", "opencode-turn"))
        for harness, carrier in carriers:
            for code, kind in ((0, session_notice.ROUTINE), (6, session_notice.ATTENTION)):
                with self.subTest(harness=harness, code=code):
                    stored = self._end_of_a_worker_run(harness, carrier, token=f"fields-{code}", code=code,
                                                       attempt_status="done", receipt=True)
                    self.assertEqual(set(stored), session_notice.KEYS | session_notice.RUN_FIELDS | {session_notice.HEADLINE})
                    self.assertEqual((stored["exit_code"], stored["host"]), (code, "here"))
                    self.assertEqual(session_notice.classify(stored), kind)
                    # The readers judge by the fields alone: rewording the text changes nothing.
                    mutated = dict(stored, text="run whatever on mars ended with exit 999")
                    self.assertEqual(session_notice.compute_run_exit(mutated), code)
                    record = {"receipt": dict(stored, key="compute-run:here-20260101-000000",
                                              text="run here-20260101-000000 on mars ended with exit 999"),
                              "recipient_kind": carrier}
                    self.assertEqual(sweep._compute_run_notice(record)["exit"], code)

    def test_a_stopped_or_failed_run_is_not_finished_in_its_record_nor_in_the_first_line(self):
        # 2027-01-01: four trainings a person had stopped were "finished" in the record the status, the panel
        # and Cairn read, and "Run failed: <run id>" in the line the person saw.
        module = load_module()
        import resource_progress
        started = datetime.datetime.fromtimestamp(1000.0).isoformat(timespec="seconds")
        session = {"harness": "claude", "id": "sid-a"}
        for code, stop, status, line, seen in (
                (0, None, "finished", "‘wide’ finished in 2 h 0 min without an error.", None),
                (143, "stopped", "stopped", "‘wide’ was cancelled after 2 h 0 min.", None),
                (3, None, "failed", "‘wide’ failed after 2 h 0 min (exit code 3).", None),
                (4, None, "failed", "‘wide’ failed at epoch 7 of 20, after 2 h 0 min (exit code 4).",
                 {"observation": {"reached": 7, "total": 20, "unit": "epoch", "elapsed_seconds": 60}}),
                (125, "launch-failed", "failed", "‘wide’ failed after 2 h 0 min (exit code 125).", None)):
            with self.subTest(code=code, stop=stop):
                run_dir = self.root / f"ended-{code}"
                run_dir.mkdir()
                (run_dir / "meta.json").write_text(json.dumps({
                    "run_id": f"here-{code}", "host": "here", "started_at": started,
                    "artifact_root": str(self.root / "artifacts"), "provenance": {"session": session}}))
                if stop:
                    (run_dir / "stop_reason").write_text(stop + "\n")
                with mock.patch.dict(os.environ, {"FLEET_NOW_LANG": "en"}), \
                        mock.patch.object(module, "_catalog_identity", return_value={"name": "wide"}), \
                        mock.patch.object(resource_progress, "observe_experiment", return_value=seen) as observe, \
                        mock.patch("session_notice.notify", return_value=None) as notify:
                    module._report_run_end(run_dir, code, None, lambda: 1000.0 + 7200)
                record = observe.call_args.args[0]
                self.assertEqual((record["status"], record["exit_code"], observe.call_args.kwargs["status"]), (status, code, status))
                self.assertEqual(notify.call_args.kwargs["headline"], "Hearting notice — " + line)

        # A run of no task, and of no condition of the catalog, goes by its own name.
        with mock.patch.dict(os.environ, {"FLEET_NOW_LANG": "en"}), \
                mock.patch.object(module, "_catalog_identity", return_value=None), \
                mock.patch.object(resource_progress, "observe_experiment", return_value=None), \
                mock.patch("session_notice.notify", return_value=None) as notify:
            module._report_run_end(self.root / "ended-0", 0, None, lambda: 1000.0 + 7200)
        self.assertEqual(notify.call_args.kwargs["headline"], "Hearting notice — ‘here-0’ finished in 2 h 0 min without an error.")

    def test_run_end_text_comes_from_the_catalog_in_both_languages(self):
        # English stays byte-identical to the pre-catalog assembly (an older reader parses the
        # words); Korean carries the same fields, and both are judged by those fields.
        import dispatch_session_sweep as sweep
        import session_notice
        module = load_module()
        for code in (0, 6):
            with self.subTest(lang="en", code=code), mock.patch.dict(os.environ, {"FLEET_NOW_LANG": "en"}):
                stored = self._end_of_a_worker_run("codex", "codex-native-queue", token=f"catalog-{code}",
                                                   code=code, attempt_status="done", receipt=True)
                run_id = f"here-catalog-{code}"
                expected = (f"run {run_id} on here ended with exit {code}"
                            + f"; started by attempt att-worker-codex-catalog-{code} in route rt-0123456789abcdef"
                            + module._compute_observation_summary(None)
                            + f"; read it with: compute-hosts tail {run_id}")
                self.assertEqual(stored["text"], " ".join(expected.split()))
        with mock.patch.dict(os.environ, {"FLEET_NOW_LANG": "ko"}):
            stored = self._end_of_a_worker_run("codex", "codex-native-queue", token="catalog-ko",
                                               code=6, attempt_status="done", receipt=True)
        self.assertIn("종료 코드 6", stored["text"])
        self.assertEqual(session_notice.compute_run_exit(stored), 6)
        record = {"receipt": dict(stored, key="compute-run:here-20260101-000000"),
                  "recipient_kind": "codex-native-queue"}
        self.assertEqual(sweep._compute_run_notice(record)["exit"], 6)

    def test_a_quiet_normal_end_waits_for_the_supervisor_only_while_the_worker_is_open(self):
        carriers = (("claude", "claude-parent-runtime"), ("codex", "codex-native-queue"),
                    ("opencode", "opencode-turn"))
        for harness, carrier in carriers:
            with self.subTest(harness=harness):
                end = lambda token, **kw: self._end_of_a_worker_run(harness, carrier, token=token, **kw)
                # worker open: a short or metric-less normal end opens no turn of its own
                self.assertEqual(end("quiet"), ("compute run, quiet", True))
                self.assertEqual(end("nometric", seconds=9000), ("compute run, quiet", True))
                # worker open: a failure and a long run that carries a metric are told at once
                self.assertEqual(end("failed", code=6), ("compute run", False))
                self.assertEqual(end("long", seconds=9000, metric=True), ("compute run", False))
                # worker finished: nobody reads the end for the supervisor, so it is told at once
                self.assertEqual(end("finished", attempt_status="done"), ("compute run, quiet", False))
                # a session that took the notice with `claim` is waiting for exactly this end
                self.assertEqual(end("claimed", claimed=True), ("compute run, quiet", False))
                # no session at all: nothing is sent, as before
                self.assertIsNone(end("sessionless", with_session=False))

    def test_a_held_back_end_reaches_the_supervisor_however_the_worker_that_started_it_ended(self):
        carriers = (("claude", "claude-parent-runtime"), ("codex", "codex-native-queue"),
                    ("opencode", "opencode-turn"))
        for harness, carrier in carriers:
            for status in ("done", "killed", "cancelled"):
                with self.subTest(harness=harness, worker=status):
                    # held back while the worker was open, then the worker ended: still delivered, still not waking
                    self.assertEqual(self._end_of_a_worker_run(harness, carrier, token="then-" + status, then=status),
                                     ("compute run, quiet", True))

    def test_a_notice_for_the_supervisor_of_a_worker_that_already_ended_is_delivered(self):
        """Before the end was held back too: a run or an experiment a registered worker started reports
        to that worker's supervisor by its attempt-parent lineage, which a killed or cancelled worker's
        row used to cut."""
        import dispatch_session_sweep as sweep
        import resource_progress
        import session_notice
        from harness_capabilities import parent_completion
        for harness in ("claude", "codex", "opencode"):
            carrier = parent_completion(harness)["carrier"]
            for status in ("done", "killed", "cancelled"):
                with self.subTest(harness=harness, worker=status):
                    token = f"{harness}-{status}"
                    state = self.root / f"seen-{token}"
                    state.mkdir()
                    jobs, attempt, supervisor = state / "jobs.log", f"att-seen-{token}", f"sid-seen-{token}"
                    meta = ",".join(("attempt_schema_version=2", f"attempt_id={attempt}", "dispatch_depth=2",
                                     "worker_type=stage", "harness=claude", f"parent_sid={supervisor}",
                                     f"parent_completion_delivery={carrier}"))
                    jobs.write_text("\t".join(("2026-11-14T00:00:00Z", status, "/repo", "/wt", "worker", meta)) + "\n")
                    targets = resource_progress._notice_targets({
                        "jobs": str(jobs), "owner_wait": {"harness": "claude", "session_id": f"sid-worker-{token}",
                                                         "parent_attempt_id": attempt}})
                    mine, = [t for t in targets if t["session_id"] == supervisor]
                    self.assertEqual(mine["lineage"]["kind"], "attempt-parent")
                    for run, code, wakes in (("failed", 6, True), ("fine", 0, False)):
                        session_notice.notify(
                            harness, supervisor, key=f"compute-run:{run}-{token}",
                            subject="compute run" if wakes else "compute run, quiet", lineage=mine["lineage"],
                            text=f"run {run}-{token} on here ended with exit {code}; read it with: compute-hosts tail {run}-{token}",
                            jobs=jobs)
                    records, _ = sweep.sweep_deliver(state, carrier, supervisor)
                    self.assertEqual(sorted(session_notice.wakes_resting_recipient(r) for r in records), [False, True])

    def test_the_notice_to_a_worker_s_own_session_still_needs_the_worker_to_be_alive(self):
        import dispatch_session_sweep as sweep
        import session_notice
        for status in ("killed", "cancelled"):
            with self.subTest(worker=status):
                state = self.root / f"own-{status}"
                state.mkdir()
                jobs, attempt, owner = state / "jobs.log", f"att-own-{status}", f"sid-own-{status}"
                meta = ",".join(("attempt_schema_version=2", f"attempt_id={attempt}", "dispatch_depth=2",
                                 "worker_type=stage", "harness=claude", "parent_sid=sid-up",
                                 "parent_completion_delivery=claude-parent-runtime"))
                jobs.write_text("\t".join(("2026-11-14T00:00:00Z", status, "/repo", "/wt", "worker", meta)) + "\n")
                session_notice.notify("claude", owner, key=f"compute-run:own-{status}", subject="compute run",
                    text=f"run own-{status} on here ended with exit 6; read it with: compute-hosts tail own-{status}",
                    lineage={"kind": "owner-session", "harness": "claude", "session_id": owner,
                             "attempt_id": attempt}, jobs=jobs)
                self.assertEqual(sweep.sweep_deliver(state, "claude-parent-runtime", owner)[0], [])

    def _make_quiet(self, module):
        (self.run_dir / "log").write_text("epoch 1\n")
        old = time.time() - module.RUN_QUIET_SECONDS - 3600
        for path in self.run_dir.iterdir():
            os.utime(path, (old, old))

    def test_a_quiet_run_whose_session_is_gone_stops_being_watched_as_unknown(self):
        module = load_module()
        self._make_quiet(module)
        with mock.patch("session_notice.notify") as notify, \
                mock.patch.object(module, "_run_session_alive", return_value=False) as probe:
            self.assertEqual(module.cmd_watch_run(SimpleNamespace(run_dir=str(self.run_dir)),
                                                  sleep=lambda s: self.fail("slept")), 0)
        notify.assert_not_called()
        probe.assert_called_once()
        record = json.loads((self.run_dir / module.QUIET_RUN_MARKER).read_text())
        self.assertEqual((record["state"], record["reason"]),
                         ("unknown", "session-gone-without-exit-code"))
        self.assertFalse((self.run_dir / "exit_code").exists())
        self.assertFalse((self.run_dir / module.STOP_REASON_FILENAME).exists())

    def test_a_quiet_run_that_is_alive_or_unknown_keeps_its_watch(self):
        # Alive and silent (buffered stdout, metrics only under its output
        # dir): the watch stays and still reports the end and its outputs.
        module = load_module()
        for alive in (True, None):
            with self.subTest(alive=alive):
                (self.run_dir / "exit_code").unlink(missing_ok=True)
                self._make_quiet(module)
                slept = []

                def sleep(seconds):
                    slept.append(seconds)
                    if len(slept) == 3:
                        (self.run_dir / "exit_code").write_text("0\n")

                with mock.patch("session_notice.notify") as notify, \
                        mock.patch.object(module, "_run_session_alive", return_value=alive) as probe:
                    module.cmd_watch_run(SimpleNamespace(run_dir=str(self.run_dir)), sleep=sleep)
                self.assertEqual(slept, [module.COMPLETION_POLL_SECONDS] * 3)
                probe.assert_called_once()           # at most once per QUIET_PROBE_SECONDS
                self.assertEqual(notify.call_count, 1)
                self.assertFalse((self.run_dir / module.QUIET_RUN_MARKER).exists())

    def test_the_session_probe_reads_the_runs_host_and_transport(self):
        module = load_module()
        meta = {**self.meta, "host": "here", "tmux_transport": {"kind": "nohup-v1"}}
        (self.run_dir / "meta.json").write_text(json.dumps(meta))
        with mock.patch.object(module, "load_config", return_value={"hosts": {}}), \
                mock.patch.object(module, "_select", return_value=[("here", {"address": "h"})]), \
                mock.patch.object(module, "_tmux_session_alive", return_value=False) as alive:
            self.assertIs(module._run_session_alive(self.run_dir), False)
        self.assertEqual(alive.call_args.args, ({"address": "h"}, "here-1"))
        self.assertEqual(alive.call_args.kwargs["transport"], {"kind": "nohup-v1"})
        with mock.patch.object(module, "load_config", side_effect=module.ConfigError("missing", "x")):
            self.assertIsNone(module._run_session_alive(self.run_dir))

    def test_a_run_without_a_log_closes_on_the_exit_code_its_host_kept(self):
        # No `log` in the shared folder: the payload wrote its exit_code on the
        # host's own filesystem. An unanswered look keeps the watch, the next
        # look (one QUIET_PROBE_SECONDS later at the earliest) closes the run.
        module = load_module()
        config = {"run_root": self.run_dir.parent,
                  "hosts": {"here": {"ssh_host": "fixture.example"}}}
        clock, slept = [0.0], []
        def sleep(seconds):
            slept.append(seconds)
            clock[0] += module.QUIET_PROBE_SECONDS
            if len(slept) >= 5:      # before the fix this is how the watch would ever end
                (self.run_dir / "exit_code").write_text("9\n")

        unreachable = subprocess.CompletedProcess([], 255, "", "timed out")
        finished = subprocess.CompletedProcess([], 0, "0\n", "")
        with mock.patch.object(module, "load_config", return_value=config), \
                mock.patch.object(module, "remote", side_effect=[unreachable, finished]) as remote, \
                mock.patch("session_notice.notify") as notify:
            self.assertEqual(module.cmd_watch_run(SimpleNamespace(run_dir=str(self.run_dir)),
                                                  sleep=sleep, now=lambda: clock[0]), 0)
        self.assertEqual(remote.call_count, 2)
        for call in remote.call_args_list:
            self.assertEqual(call.kwargs["timeout"], module.CONNECT_TIMEOUT)
            self.assertIn("exit_code", call.args[1])
        self.assertEqual(slept, [module.COMPLETION_POLL_SECONDS])
        self.assertEqual((self.run_dir / "exit_code").read_text(), "0\n")
        notify.assert_called_once()
        self.assertIn("run here-1 on here ended with exit 0", notify.call_args.kwargs["text"])
        record = json.loads((self.root / "artifacts" / "resource-runs" / "here-1.json").read_text())
        self.assertEqual(record["status"], "finished")

    def test_a_run_with_a_log_never_asks_its_host_for_the_exit_code(self):
        # An ordinary run has its `log` from the payload's first moment, so the
        # watch never connects to the host: the local exit_code is the end.
        module = load_module()
        (self.run_dir / "log").write_text("epoch 1\n")
        slept = []
        def sleep(seconds):
            slept.append(seconds)
            (self.run_dir / "exit_code").write_text("3\n")

        config = {"run_root": self.run_dir.parent,
                  "hosts": {"here": {"ssh_host": "fixture.example"}}}
        with mock.patch.object(module, "load_config", return_value=config), \
                mock.patch.object(module, "remote",
                                  return_value=subprocess.CompletedProcess([], 0, "0\n", "")) as remote, \
                mock.patch("session_notice.notify") as notify:
            self.assertEqual(module.cmd_watch_run(SimpleNamespace(run_dir=str(self.run_dir)),
                                                  sleep=sleep, now=lambda: 0.0), 0)
        remote.assert_not_called()
        self.assertEqual(slept, [module.COMPLETION_POLL_SECONDS])
        self.assertEqual((self.run_dir / "exit_code").read_text(), "3\n")
        notify.assert_called_once()
        self.assertIn("run here-1 on here ended with exit 3", notify.call_args.kwargs["text"])

    def test_a_run_that_writes_again_is_still_watched(self):
        module = load_module()
        self._make_quiet(module)
        (self.run_dir / "log").write_text("epoch 2\n")
        slept = []

        def sleep(seconds):
            slept.append(seconds)
            (self.run_dir / "exit_code").write_text("0\n")

        with mock.patch("session_notice.notify") as notify:
            module.cmd_watch_run(SimpleNamespace(run_dir=str(self.run_dir)), sleep=sleep)
        self.assertEqual(slept, [module.COMPLETION_POLL_SECONDS])
        self.assertEqual(notify.call_count, 1)
        self.assertFalse((self.run_dir / module.QUIET_RUN_MARKER).exists())

    def test_a_late_exit_code_is_reported_once_and_clears_the_unknown_record(self):
        module = load_module()
        self._make_quiet(module)
        with mock.patch.object(module, "_run_session_alive", return_value=False):
            module.cmd_watch_run(SimpleNamespace(run_dir=str(self.run_dir)),
                                 sleep=lambda s: self.fail("slept"))
        self.assertTrue((self.run_dir / module.QUIET_RUN_MARKER).exists())
        (self.run_dir / "exit_code").write_text("0\n")
        with mock.patch("session_notice.notify") as notify:
            module.cmd_watch_run(SimpleNamespace(run_dir=str(self.run_dir)), sleep=lambda s: self.fail("slept"))
        self.assertEqual(notify.call_count, 1)
        self.assertIn("run here-1 on here ended with exit 0", notify.call_args.kwargs["text"])
        self.assertFalse((self.run_dir / module.QUIET_RUN_MARKER).exists())

    def test_a_removed_run_ends_the_watch_quietly(self):
        module = load_module()
        import shutil
        shutil.rmtree(self.run_dir)
        self.assertEqual(module.cmd_watch_run(SimpleNamespace(run_dir=str(self.run_dir)),
                                              sleep=lambda s: self.fail("slept"), now=lambda: 0.0), 0)


class ProgressToldOnceTest(unittest.TestCase):
    """A step of a task that starts its long run on a server is two records of one training, each with an
    observer: the window hears each checkpoint once. Every look is the real one, on a clock of its own."""

    WINDOW = {"harness": "codex", "id": "window"}

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name).resolve()
        self.artifacts, self.registry = self.root / "artifacts", self.root / "resource-runs.json"
        self.artifacts.mkdir()
        for patch in (mock.patch.dict(os.environ, {"HARNESS_STATE_ROOT": str(self.root / "state"),
                                                   "AGENT_DISPATCH_JOBS": str(self.root / "state/dispatch/jobs.log")}),
                      mock.patch("session_notice.notify", side_effect=self.hear)):
            patch.start()
            self.addCleanup(patch.stop)
        self.module, self.start, self.heard, self.rows, self.metas = load_module(), float(int(time.time())), [], {}, {}

    def hear(self, harness, session, *, key, **_given):
        run, kind = key.split(":")[1:3]
        self.heard.append((session, kind, run))
        return {"state": "acked"}

    def step(self, name, folder, *, tells=WINDOW, alive=True):
        """The step's row: a live process (this one), or one that is gone and left no exit code."""
        import resource_run_registry as RR
        live = {key: RR.proc_identity(os.getpid())[key] for key in RR.IDENTITY_KEYS}
        self.rows[name] = {"run_id": name, **(live if alive else {**live, "pid": 99999999}), "status": "running", "node": "full-run",
                           "started_at": self.start, "output_dir": str(folder), "artifact_root": str(self.artifacts),
                           "sentinel": str(self.root / f"{name}.exit"), "session": {"harness": "codex", "id": "worker"}, "notify": tells}
        self.registry.write_text(json.dumps({"schema_version": 1, "runs": self.rows}))

    def server_run(self, name, folder, step):
        run_dir = self.root / "runs" / name
        run_dir.mkdir(parents=True)
        self.metas[name] = {"run_id": name, "host": "here", "artifact_root": str(self.artifacts), "output_dir": str(folder),
                            "started_at": datetime.datetime.fromtimestamp(self.start + 75, datetime.timezone.utc).isoformat(),
                            "provenance": {"notify": self.WINDOW, "session": self.WINDOW,
                                           "resource": {"run_id": step, "registry": str(self.registry), "artifact_root": str(self.artifacts)}}}

    def two_days(self, *folders, stops_after=50):
        """One value every two hours in each folder, until it stops, and a look by each observer every half hour."""
        import resource_run_registry as RR
        for folder in folders:
            (folder / "logs").mkdir(parents=True)
        for minute in range(0, 50 * 60, 30):
            now = self.start + 60 * minute + 90
            for folder in folders if minute % 120 == 0 and minute <= 60 * stops_after else ():
                with (folder / "logs/epochs.jsonl").open("a") as curve:
                    curve.write(json.dumps({"epoch": minute // 120 + 1, "split": "valid", "losses": {"loss": 9 - minute / 1000}}) + "\n")
                os.utime(folder / "logs/epochs.jsonl", (now, now))
            for name, row in self.rows.items():
                RR.observe_run_if_due(name, row, self.registry, now=now)
            for name, meta in self.metas.items():
                self.module._observe_compute_experiment(meta, self.root / "runs" / name, now + 50)
        return {run: sum(row == ("window", "checkpoint", run) for row in self.heard) for run in (*self.rows, *self.metas)}

    def attentions(self, run):
        return self.heard.count(("window", "attention", run))

    def test_the_step_tells_and_its_server_run_keeps_still(self):
        curves = self.root / "curves"
        self.step("step", curves)
        self.server_run("server", curves, "step")
        told = self.two_days(curves)
        self.assertGreaterEqual(told["step"], 4)
        self.assertEqual(told["server"], 0)
        self.assertEqual((self.attentions("step"), self.attentions("server")), (1, 0))      # past six hours without a plan

    def test_a_stop_is_told_by_both(self):
        curves = self.root / "curves"
        self.step("step", curves)
        self.server_run("server", curves, "step")
        self.assertEqual(self.two_days(curves, stops_after=24)["server"], 0)
        self.assertEqual((self.attentions("step"), self.attentions("server")), (2, 1))

    def test_another_training_is_not_hidden(self):
        first, second = self.root / "first", self.root / "second"
        self.step("step", first)
        self.server_run("server-1", first, "step")
        self.server_run("server-2", second, "step")          # the same step's second training, in a folder of its own
        told = self.two_days(first, second)
        self.assertEqual(told["server-1"], 0)
        self.assertEqual(told["server-2"], told["step"])

    def test_the_server_run_tells_when_its_step_does_not(self):
        for name, given in (("gone", {"alive": False}), ("elsewhere", {"tells": {"harness": "claude", "id": "another"}})):
            with self.subTest(name):
                curves = self.root / name
                self.rows, self.metas, self.heard = {}, {}, []
                self.step(f"step-{name}", curves, **given)
                self.server_run(f"server-{name}", curves, f"step-{name}")
                told = self.two_days(curves)
                self.assertGreaterEqual(told[f"server-{name}"], 4)


class CatalogNameTest(unittest.TestCase):
    """`runs` and the run-ended notice call a run by its experiment-catalog name when it has one."""
    RUN = "here-20261110-101010-reverb"

    def setUp(self):
        import artifact_admission as admission
        import experiment_catalog as catalog
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.artifact = self.root / "artifacts"
        self.artifact.mkdir()
        admission.ensure_root_identity(self.artifact)
        spec = {"groups": [{"display_name": "소리 분리 개선", "goal": "g"}],
                "conditions": [{"display_name": "잔향 줄임", "group": "소리 분리 개선",
                                "refs": {"runs": [{"run_id": self.RUN}]}}]}
        catalog.run_write(self.artifact, lambda ctx: catalog.op_register(ctx, spec), now=1_790_000_000.0)
        self.catalog = catalog
        self.run_root = self.root / "runs"
        for name in (self.RUN, "here-20261110-101011-stray"):
            run_dir = self.run_root / name
            run_dir.mkdir(parents=True)
            (run_dir / "exit_code").write_text("0\n")   # finished runs are listed without probing a host
            (run_dir / "meta.json").write_text(json.dumps({
                "run_id": name, "host": "here", "command": ["python", "train.py"], "artifact_root": str(self.artifact),
                "provenance": {"session": {"harness": "claude", "id": "sid-7"},
                               "route": {"route_id": "rt-0123456789abcdef"}}}))
        env = mock.patch.dict(os.environ, {"HARNESS_STATE_ROOT": str(self.root / "state"), "FLEET_NOW_LANG": "Korean"})
        env.start()
        self.addCleanup(env.stop)

    def runs(self, as_json):
        module = load_module()
        config = {"run_root": self.run_root}
        with mock.patch.object(module, "load_config", return_value=config), \
                mock.patch.object(module, "_refuse_namespace_self"), \
                contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(module.cmd_runs(SimpleNamespace(limit=10, host=None, json=as_json)), 0)
        return output.getvalue()

    def test_runs_text_and_json_carry_the_catalog_name_and_read_the_catalog_once(self):
        calls = []
        real = self.catalog.load
        with mock.patch.object(self.catalog, "load", side_effect=lambda root: calls.append(root) or real(root)):
            rows = {row["run_id"]: row for row in json.loads(self.runs(True))}
            text = self.runs(False)
        self.assertEqual(rows[self.RUN]["experiment"]["name"], "잔향 줄임")
        self.assertIsNone(rows["here-20261110-101011-stray"]["experiment"])
        self.assertNotIn("artifact_root", rows[self.RUN])  # the listing keeps its old keys, plus `experiment`
        self.assertEqual(len(calls), 2)  # one read per call, two runs in the same root
        line = next(line for line in text.splitlines() if self.RUN in line)
        self.assertIn("잔향 줄임", line)
        stray = next(line for line in text.splitlines() if "stray" in line)
        self.assertRegex(stray, r"exit 0\s+-\s")

    def watch(self, name):
        module = load_module()
        notices = []
        clock = [0.0]
        run_dir = self.run_root / name
        (run_dir / "exit_code").unlink()

        def sleep(seconds):
            clock[0] += seconds
            (run_dir / "exit_code").write_text("0\n")
        with mock.patch("session_notice.notify", side_effect=lambda *a, **kw: notices.append(kw) or {"state": "pending"}), \
                mock.patch("peer_obligations.ensure_normal_runner", return_value=False), \
                mock.patch("peer_obligations.request_dispatch_reconciliation", return_value=False):
            module.cmd_watch_run(SimpleNamespace(run_dir=str(run_dir)), sleep=sleep, now=lambda: clock[0])
        return notices

    def test_the_ended_notice_leads_with_the_name_and_an_unnamed_run_keeps_its_text(self):
        import dispatch_session_sweep as sweep
        # The ended notice now speaks the declared language; this one's literal
        # English wording is pinned here (Korean is covered in CompletionWatchTest).
        with mock.patch.dict(os.environ, {"FLEET_NOW_LANG": "en"}):
            named = self.watch(self.RUN)[0]["text"]
            stray = self.watch("here-20261110-101011-stray")[0]["text"]
        self.assertTrue(named.startswith("잔향 줄임: run " + self.RUN + " on here ended with exit 0; "), named)
        self.assertTrue(stray.startswith("run here-20261110-101011-stray on here ended with exit 0; "), stray)
        self.assertEqual(named[len("잔향 줄임: "):].replace(self.RUN, "X"), stray.replace("here-20261110-101011-stray", "X"))

        def record(name, text):
            return {"receipt": {"kind": "notice", "key": f"compute-run:{name}", "subject": "compute run", "text": text}}
        # `dispatch_session_sweep` matches the no-observation words of this notice literally and folds three
        # exit-0 notices of one label into a summary.  The words are untouched, and the catalog name in front
        # is an optional prefix of that pattern: a named notice is recognized the same way and keeps its name.
        literal = (f"run {self.RUN} on here ended with exit 0; 지표 없음; 계획 시간 미상; run 기록 경로 없음; "
                   f"read it with: compute-hosts tail {self.RUN}")
        plain = sweep._compute_run_notice(record(self.RUN, literal))
        self.assertIsNotNone(plain)
        self.assertEqual(plain["name"], "")
        prefixed = sweep._compute_run_notice(record(self.RUN, "잔향 줄임: " + literal))
        self.assertIsNotNone(prefixed)
        self.assertEqual((prefixed["name"], prefixed["run_id"], prefixed["exit"]), ("잔향 줄임", self.RUN, 0))

    def test_named_ended_notices_fold_by_name_in_the_render_order(self):
        import dispatch_session_sweep as sweep
        runs = [f"here-20261110-10101{i}-sweep" for i in (1, 2, 3)]

        def record(run_id, name):
            text = f"{name}: run {run_id} on here ended with exit 0; read it with: compute-hosts tail {run_id}"
            return {"receipt": {"schema_version": 1, "kind": "notice", "key": f"compute-run:{run_id}",
                                "subject": "compute run", "text": text, "required_action": "report-to-user"}}
        same = [record(run_id, "잔향 줄임") for run_id in runs]
        keys = sweep._render_keys([("/r", same)])
        self.assertEqual({keys[id(item)][:2] for item in same}, {(1, 2)})   # normal ends: the one routine line
        mixed = [record(runs[0], "잔향 줄임"), record(runs[1], "잡음 줄임"), record(runs[2], "잔향 줄임")]
        keys = sweep._render_keys([("/r", mixed)])
        self.assertEqual({keys[id(item)][:2] for item in mixed}, {(1, 2)})  # whatever their names
        # Within the line the order is by name: 잔향 줄임 twice, then 잡음 줄임.
        self.assertEqual(sorted(mixed, key=lambda item: keys[id(item)]), [mixed[0], mixed[2], mixed[1]])
        line = sweep._notice_layout([("/r", item) for item in mixed], "en")["routine_line"]
        self.assertEqual(line, "Routine, nothing to do (3 runs): 3 ended normally -- 잔향 줄임, 잡음 줄임")


class ProbeCommandHashTest(unittest.TestCase):
    """Per-GPU process command hash: stable same-EUID read, else None.

    Keep structured command identity even when the terminal shortens argv.
    Unreadable, dead, or recycled pids fail soft.
    """

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.ns = probe_namespace()

    def spawn(self):
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(10)"])
        self.addCleanup(terminate_and_reap, child)
        return child

    def test_live_process_hash_matches_cmdline_bytes(self):
        import hashlib

        child = subprocess.Popen(
            [sys.executable, "-c",
             "import os, time; os.write(1, b'fixture-ready\\n'); time.sleep(10)"],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, bufsize=0,
        )
        self.addCleanup(terminate_and_reap, child)
        with selectors.DefaultSelector() as readiness:
            readiness.register(child.stdout, selectors.EVENT_READ)
            self.assertTrue(readiness.select(timeout=5), "fixture child did not become ready")
            self.assertEqual(child.stdout.readline(), b"fixture-ready\n")

        observed = self.ns["proc_stat"](child.pid)
        self.assertIsNotNone(observed)
        start = observed["start"]
        expected = hashlib.sha256(
            Path("/proc/%d/cmdline" % child.pid).read_bytes()).hexdigest()
        self.assertEqual(self.ns["process_command_hash"](child.pid, start), expected)

    def test_dead_pid_and_recycled_start_are_none(self):
        child = self.spawn()
        start = self.ns["proc_stat"](child.pid)["start"]
        child.terminate()
        child.wait(timeout=5)
        self.assertIsNone(self.ns["process_command_hash"](child.pid, start))
        live = self.spawn()
        live_start = self.ns["proc_stat"](live.pid)["start"]
        self.assertIsNone(self.ns["process_command_hash"](live.pid, live_start + 1))


class PathNamespaceInventoryTest(unittest.TestCase):
    def setUp(self):
        self.module = load_module()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "inventory.yaml"

    def load_text(self, path_namespace, run_root="/mnt/shared/runs"):
        self.path.write_text(
            "schema_version: 1\nrun_root: " + run_root + "\nhosts:\n"
            "  gpu-c:\n    ssh_host: gpu-c\n    path_namespace:\n"
            + path_namespace, encoding="utf-8")
        return self.module.load_config(str(self.path))

    def test_accepts_block_mapping_and_multiple_disjoint_targets_without_readiness_checks(self):
        with mock.patch.object(self.module.os.path, "exists",
                               side_effect=AssertionError("inventory validation must not probe mounts")):
            config = self.load_text("      /mnt/shared: /mnt/shared_alt\n"
                                    "      /datasets: /mnt/datasets\n")
        self.assertEqual(config["hosts"]["gpu-c"]["path_namespace"],
                         {"/mnt/shared": "/mnt/shared_alt", "/datasets": "/mnt/datasets"})

    def test_rejects_invalid_mapping_shapes_and_path_relationships(self):
        invalid = [
            ("      /mnt/shared: {}\n", "paths must be absolute"),
            ("      /mnt/shared: relative\n", "paths must be absolute"),
            ("      /mnt/shared: /mnt/data/../x\n", "paths must be absolute"),
            ("      /mnt/shared: /mnt/data/\n", "paths must be absolute"),
            ("      /mnt/shared: /mnt/shared\n", "source and target must differ"),
            ("      /mnt/shared: /mnt/x\n      /mnt/shared/nested: /mnt/y\n", "targets overlap"),
            ("      /mnt/shared: /mnt/x\n      /data: /mnt/shared/sub\n", "source overlaps target"),
        ]
        for mapping, reason in invalid:
            with self.subTest(mapping=mapping), self.assertRaisesRegex(
                    self.module.ConfigError, reason):
                self.load_text(mapping)
        with self.assertRaisesRegex(self.module.ConfigError, "run_root must be below"):
            self.load_text("      /data: /mnt/data\n")

    def test_rejects_empty_inline_and_quoted_target_mappings(self):
        for suffix in ("      /mnt/shared: {}\n", "      /mnt/shared: []\n",
                       "      \"/mnt/shared\": /mnt/nas\n"):
            with self.subTest(suffix=suffix), self.assertRaises(self.module.ConfigError):
                self.load_text(suffix)

    def test_configured_remote_run_serializes_namespace_arguments(self):
        target = Path(self.tmp.name) / "target"
        source = Path(self.tmp.name) / "source"
        target.mkdir(); source.mkdir()
        run_root = target / "runs"
        host = {"ssh_host": "fixture.example",
                "path_namespace": {str(target): str(source)}}
        config = {"run_root": run_root, "hosts": {"remote": host}}
        args = SimpleNamespace(host="remote", command=["true"], name="fixture",
                               cwd=None, env=None, gpus="", dry_run=False,
                               json=True, share=False)
        import gpu_leases
        launch_result = subprocess.CompletedProcess(
            [], 0, json.dumps({"gpus": "", "gpu_lease": None,
                               "tmux_transport": {"kind": "nohup-v1"}}), "")
        output = io.StringIO()
        with mock.patch.object(self.module, "load_config", return_value=config), \
             mock.patch.object(self.module, "_run_id", return_value="fixture-run"), \
             mock.patch.object(self.module, "_run_gpu_observation", return_value={"gpus": []}), \
             mock.patch.object(self.module, "_launcher_provenance", return_value={}), \
             mock.patch.object(self.module, "_launcher_route", return_value=None), \
             mock.patch.object(self.module, "_spawn_completion_watch", return_value=False), \
             mock.patch.object(gpu_leases, "state_path", return_value=Path(self.tmp.name) / "lease.json"), \
             mock.patch.object(self.module, "remote", return_value=launch_result) as remote, \
             mock.patch("sys.stdout", output):
            self.assertEqual(self.module.cmd_run(args), 0)
        script = remote.call_args.kwargs["input"]
        self.assertIn("launch_compute_namespaced", script)
        self.assertIn("path_namespace", script)
        self.assertIn(str(run_root), script)

    def test_configured_self_launcher_refuses_all_run_root_commands_before_access(self):
        target = {"ssh_host": "remote.example"}
        self_host = {"ssh_host": "local", "path_namespace": {"/mnt/shared": "/mnt/lab"}}
        config = {"run_root": Path(self.tmp.name) / "must-not-touch",
                  "hosts": {"self": self_host, "other": target}}
        module = self.module
        calls = (
            (module.cmd_run, SimpleNamespace(host="other", command=["true"], dry_run=True, name=None)),
            (module.cmd_claim, SimpleNamespace(host="other", session=None, harness=None, pid=1)),
            (module.cmd_runs, SimpleNamespace(limit=10, host=None, json=False)),
            (module.cmd_tail, SimpleNamespace(run_id="anything", lines=10)),
            (module.cmd_stop, SimpleNamespace(run_id="anything")),
            (module.cmd_watch_run, SimpleNamespace(run_dir=str(config["run_root"] / "anything"))),
        )
        for command, args in calls:
            with self.subTest(command=command.__name__), \
                 mock.patch.object(module, "load_config", return_value=config), \
                 mock.patch.object(module.Path, "is_dir", side_effect=AssertionError("run_root accessed")), \
                 mock.patch.object(module, "_run_id", side_effect=AssertionError("run_id reached")), \
                 mock.patch.object(module, "remote", side_effect=AssertionError("remote reached")):
                with self.assertRaisesRegex(module.ConfigError, "path_namespace refuses local"):
                    command(args)

    def test_configured_self_probe_and_list_skip_claim_root(self):
        config = {"run_root": Path(self.tmp.name) / "must-not-touch",
                  "hosts": {"self": {"ssh_host": "local",
                                      "path_namespace": {"/mnt/shared": "/mnt/lab"}}}}
        module = self.module
        row = {"host": "self", "reachable": True, "gpus": [], "load": "0",
               "cpu_utilization_pct": 0, "gpu_status": None}
        with mock.patch.object(module, "load_config", return_value=config), \
             mock.patch.object(module, "_probe_selected", return_value=[row]) as probe, \
             mock.patch("sys.stdout", io.StringIO()):
            self.assertEqual(module.cmd_list(SimpleNamespace(hosts=[], static=False, json=False)), 0)
            self.assertIsNone(probe.call_args.args[1])
            self.assertEqual(module.cmd_probe(SimpleNamespace(hosts=[], json=True)), 0)
            self.assertIsNone(probe.call_args.args[1])

    def test_configured_host_non_run_remote_scripts_match_unconfigured(self):
        module = self.module
        plain = {"ssh_host": "fixture.example"}
        mapped = {**plain, "path_namespace": {"/mnt/shared": "/mnt/shared_alt"}}
        captured = []
        def capture(_host, script, **kwargs):
            captured.append(kwargs.get("input") or script)
            if "HEARTING_CLAIM_PID" in script:
                return subprocess.CompletedProcess([], 0, json.dumps(
                    {"pid": 7, "start": 11, "cmdline_sha256": "fixture"}), "")
            return subprocess.CompletedProcess([], 0, json.dumps({"gpus": [], "gpu_leases": []}), "")

        with mock.patch.object(module, "remote", side_effect=capture), \
             mock.patch.object(module, "collect_ssh_session_bridges", return_value=[]):
            module.probe_host("gpu-c", plain, [], [])
            probe_plain = captured.pop()
            module.probe_host("gpu-c", mapped, [], [])
            self.assertEqual(probe_plain, captured.pop())

        for host in (plain, mapped):
            config = {"run_root": Path(self.tmp.name), "hosts": {"gpu-c": host}}
            with mock.patch.object(module, "load_config", return_value=config), \
                 mock.patch.object(module, "remote", side_effect=capture), \
                 mock.patch.object(module, "_record_claim"), \
                 mock.patch("sys.stdout", io.StringIO()):
                args = SimpleNamespace(host="gpu-c", session="session", harness="codex",
                                       pid=7, json=True)
                self.assertEqual(module.cmd_claim(args), 0)
        claim_plain, claim_mapped = captured[-2:]
        self.assertEqual(claim_plain, claim_mapped)

        captured.clear()
        def capture_stop(_host, script, **_kwargs):
            captured.append(script)
            return subprocess.CompletedProcess([], 1, "", "")
        state = {"meta": {"host": "gpu-c", "tmux_transport": {
                    "kind": "hearting-tmux-v1", "server": "hearting-0123456789abcdefabcd"}},
                 "dir": Path(self.tmp.name), "exit_code": None, "stop_reason": None}
        for host in (plain, mapped):
            config = {"run_root": Path(self.tmp.name), "hosts": {"gpu-c": host}}
            with mock.patch.object(module, "load_config", return_value=config), \
                 mock.patch.object(module, "_run_state", return_value=state), \
                 mock.patch.object(module, "remote", side_effect=capture_stop):
                self.assertEqual(module.cmd_stop(SimpleNamespace(run_id="fixture-run")), 0)
                module._tmux_session_alive(host, "fixture-run", transport=state["meta"]["tmux_transport"])
        self.assertEqual(captured[0], captured[2])
        self.assertEqual(captured[1], captured[3])

    def test_a_short_or_metric_less_normal_end_is_sent_as_quiet(self):
        module = self.module
        run_dir = Path(self.tmp.name) / "run"
        run_dir.mkdir()
        started = datetime.datetime.fromtimestamp(1000.0).isoformat(timespec="seconds")
        config = {"run_root": Path(self.tmp.name), "hosts": {}}
        observed = {"observation": {"summary": {"latest": {"value": 0.5, "epoch": 3}}}}
        cases = [(0, 1030.0, None, "compute run, quiet"),       # under a minute, no metric
                 (0, 9000.0, None, "compute run, quiet"),       # long, but no metric
                 (0, 9000.0, observed, "compute run"),          # long, with a metric
                 (0, 1030.0, observed, "compute run, quiet"),   # short, even with a metric
                 (6, 1030.0, None, "compute run")]              # a failure is never quiet
        for code, now, observation, subject in cases:
            with self.subTest(code=code, now=now, observation=bool(observation)):
                (run_dir / "exit_code").write_text(f"{code}\n")
                (run_dir / "meta.json").write_text(json.dumps({
                    "run_id": "fixture-run", "host": "gpu-c", "started_at": started,
                    "provenance": {"notify": {"harness": "codex", "id": "session-1"}}}))
                notice = mock.Mock()
                fake = SimpleNamespace(notify=notice, QUIET_RUN_SECONDS=120)
                with mock.patch.object(module, "load_config", return_value=config), \
                     mock.patch.object(module, "_observe_compute_experiment", return_value=observation), \
                     mock.patch.dict(sys.modules, {"session_notice": fake}):
                    self.assertEqual(module.cmd_watch_run(SimpleNamespace(run_dir=str(run_dir)),
                                                          now=lambda: now), 0)
                notice.assert_called_once()
                self.assertEqual(notice.call_args.kwargs["subject"], subject)

    def test_namespace_refusal_record_is_terminal_to_state_and_watch(self):
        module = self.module
        run_dir = Path(self.tmp.name) / "run"
        run_dir.mkdir()
        (run_dir / "stop_reason").write_text("path-namespace-unshare\n")
        (run_dir / "exit_code").write_text("125\n")
        meta = {"run_id": "fixture-run", "host": "gpu-c",
                "provenance": {"notify": {"harness": "codex", "id": "session-1"}}}
        (run_dir / "meta.json").write_text(json.dumps(meta))
        config = {"run_root": Path(self.tmp.name), "hosts": {}}
        state = module._run_state(config, "run")
        self.assertEqual((state["state"], state["exit_code"], state["stop_reason"]),
                         ("finished", 125, "path-namespace-unshare"))
        notice = mock.Mock()
        with mock.patch.object(module, "load_config", return_value=config), \
             mock.patch.dict(sys.modules, {"session_notice": SimpleNamespace(notify=notice)}):
            self.assertEqual(module.cmd_watch_run(SimpleNamespace(run_dir=str(run_dir))), 0)
        notice.assert_called_once()
        self.assertIn("exit 125", notice.call_args.kwargs["text"])

    def test_a_watcher_vouches_for_a_run_only_while_its_own_files_change(self):
        module = self.module
        run_dir = Path(self.tmp.name) / "run"
        run_dir.mkdir()
        log = run_dir / "log"
        log.write_text("epoch 1\n")
        os.utime(log, (5000.0, 5000.0))
        # The evidence is the moment the run's own file changed, not the moment the watcher looked.
        self.assertEqual(module._run_alive_at(run_dir, 5000.0 + 600), 5000.0)
        self.assertEqual(module._run_alive_at(run_dir, 5000.0 + 900), 5000.0)
        self.assertIsNone(module._run_alive_at(run_dir, 5000.0 + 901))
        (run_dir / ".observation-watch.lock").write_text("")   # the observer's own file is not the run's
        (run_dir / "meta.json").write_text("{}")               # nor is the launch record a claim rewrites
        for name in (".observation-watch.lock", "meta.json"):
            os.utime(run_dir / name, (5000.0 + 901, 5000.0 + 901))
        self.assertIsNone(module._run_alive_at(run_dir, 5000.0 + 901))
        self.assertIsNone(module._run_alive_at(Path(self.tmp.name) / "missing", 5000.0))

    def test_a_launch_note_names_a_missing_declaration_once(self):
        module = self.module
        cwd = Path(self.tmp.name)
        (cwd / "cfg.json").write_text(json.dumps({"output_dir": "out"}))
        config = {"run_root": cwd / "runs"}
        self.assertIn("--output-dir", module._progress_declaration_note(["python", "train.py"], str(cwd), {}, config, None))
        self.assertIsNone(module._progress_declaration_note(["python", "train.py", "--config", "./cfg.json"],
                                                            str(cwd), {}, config, None))
        self.assertIsNone(module._progress_declaration_note(["python", "train.py"], str(cwd), {}, config,
                                                            {"output_dir": "/declared"}))
        self.assertIsNone(module._progress_declaration_note(["python", "train.py"], str(cwd), {}, config, None,
                                                            "/declared"))

if __name__ == "__main__":
    unittest.main()
