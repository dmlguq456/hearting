#!/usr/bin/env python3
"""Inventory, probe, and run work on the operator's own compute hosts.

Sessions run on one machine while training and evaluation belong on whichever
host has the right GPUs. Without a recorded inventory every session rediscovers
addresses, ports, and environments by scanning, and every long run invents its
own answer to "where do the logs go" and "how do I get back to it".

This holds the static half in one user-owned file and measures the rest:

    list    inventory plus reachability, GPU load/VRAM, and exact process owners
    probe   the live GPU/process measurement alone, for one host or all of them
    self    measure this machine without requiring an inventory
    claim   bind a detached root PID and its live run notices to a session
    run     start a detached command on a host under a stable run id
    runs    what has been started, and which of those are still alive
    tail    read a run's log from any host that shares the run root
    stop    end a running detached command

A run is detached on purpose: the session that starts it may end long before
the work does, and any later session -- on any host sharing the run root -- can
follow it by id. The runtime adds no third-party dependency; route-owned output
receipts reuse the harness's shared artifact matcher.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import contextlib
import errno
import datetime
import fcntl
import hashlib
import importlib.util
import ipaddress
import json
import os
import re
import shlex
import shutil
import socket
import subprocess
import sys
import stat
import tempfile
import time
from pathlib import Path

SCHEMA_VERSION = 1
CONNECT_TIMEOUT = 8
PROBE_TIMEOUT = 40
# Allow the SSH connection and both 5s NVIDIA queries before process attribution.
GPU_PROBE_TIMEOUT = 20
# Linux caps one argv word at 32 pages (131072 bytes); past it execve fails E2BIG.
_MAX_ARG_BYTES = 131072
LOCAL = "local"
OWNER_CLAIMS = ".process-owners.json"
OWNER_CLAIMS_LOCK = ".process-owners.lock"
OWNER_CLAIMS_SCHEMA = 1
OWNER_CLAIMS_MAX = 1024
# `recorded_by` of a claim a probe wrote for a root a live SSH bridge alone attributed.
BRIDGE_CLAIM_RECORDER = "probe-ssh-bridge"
# `stop` kills the tmux session before the run shell can write its own exit
# code, so the stop itself records the outcome: 128 + SIGTERM(15), the same
# value an operator previously wrote by hand (PAYLOAD_EXIT=143).
STOP_EXIT_CODE = 143
STOP_REASON_DEFAULT = "stopped"
STOP_REASON_FILENAME = "stop_reason"
_LEGACY_TMUX_TRANSPORT = object()
SSH_BRIDGE_MAX_PROCESSES = 8192
SSH_BRIDGE_MAX_SOCKET_ROWS = 32768
SSH_BRIDGE_MAX_FDS = 256
SSH_BRIDGE_MAX_CONNECTIONS = 256
SSH_BRIDGE_ENV_BYTES = 1024 * 1024
SSH_BRIDGE_MAX_PROXY_CHILDREN = 8
def _declared_session_env():
    """`{harness: (variable, ...)}` as the readable adapters declare it (`session_identity`)."""
    here = str(Path(__file__).resolve().parent)
    if here not in sys.path:
        sys.path.insert(0, here)
    from session_identity import session_env
    return session_env()


# Every declared session-id variable with its harness; the first per harness is canonical.
SESSION_ENV_KEYS = tuple((key, harness) for harness, keys in _declared_session_env().items()
                         for key in keys)
CANONICAL_SESSION_KEY = {harness: keys[0] for harness, keys in _declared_session_env().items()}


def _parser_module():
    """Reuse the harness YAML subset parser rather than adding a dependency."""
    path = Path(__file__).resolve().parent / "dispatch-defaults.py"
    spec = importlib.util.spec_from_file_location("_hearting_yaml", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def config_path() -> Path:
    override = os.environ.get("COMPUTE_HOSTS_CONFIG")
    if override:
        return Path(override).expanduser()
    root = os.environ.get("XDG_CONFIG_HOME") or (Path.home() / ".config")
    return Path(root).expanduser() / "hearting" / "compute-hosts.yaml"


class ConfigError(RuntimeError):
    """Inventory cannot be used. ``status`` names why: missing, template, invalid."""

    def __init__(self, message, status="invalid"):
        super().__init__(message)
        self.status = status


def _canonical_namespace_path(value):
    if not isinstance(value, str) or not value.startswith("/") or value == "/":
        return False
    if any(ord(char) < 32 or ord(char) == 127 for char in value):
        return False
    return ("//" not in value and not value.endswith("/")
            and all(part not in {"", ".", ".."} for part in value[1:].split("/")))


def _path_contains(parent, child):
    return child.startswith(parent.rstrip("/") + "/")


def _paths_overlap(left, right):
    return left == right or _path_contains(left, right) or _path_contains(right, left)


def run_raw_data_dir(host, value):
    """The launcher's raw_data_dir as the run on `host` sees it, or "" when it cannot.

    A `path_namespace` run sees each target at its launcher path, so a value
    below exactly one target passes unchanged and any other value is not
    visible there. A host without a namespace gets the value as is, like cwd.
    """
    if not _canonical_namespace_path(value):
        return ""
    mapping = host.get("path_namespace")
    if not isinstance(mapping, dict):
        return value
    covers = [target for target in mapping
              if isinstance(target, str) and (target == value or _path_contains(target, value))]
    return value if len(covers) == 1 else ""


def raw_data_dir_setup(host, environ=None):
    """The run preamble line for AGENT_RAW_DATA_DIR; never an empty value.

    A run is not given AGENT_RUNTIME_DIR, so the raw dir is passed only when it
    is a separate place the run can see. Otherwise the key is unset, which also
    clears a stale shell value; a script reading `$AGENT_RAW_DATA_DIR/...` then
    fails loudly instead of writing to `/experiments/...`.
    """
    values = os.environ if environ is None else environ
    raw = values.get("AGENT_RAW_DATA_DIR", "")
    if raw == values.get("AGENT_RUNTIME_DIR", ""):
        return "unset AGENT_RAW_DATA_DIR"
    visible = run_raw_data_dir(host, raw)
    return f"export AGENT_RAW_DATA_DIR={shlex.quote(visible)}" if visible else "unset AGENT_RAW_DATA_DIR"


def _validate_path_namespace(name, host, run_root):
    if "path_namespace" not in host:
        return
    mapping = host["path_namespace"]
    prefix = f"host {name} path_namespace: "
    if not isinstance(mapping, dict) or not mapping:
        raise ConfigError(prefix + "expected a nonempty block mapping (target: source)")
    pairs = []
    for target, source in mapping.items():
        if (not _canonical_namespace_path(target) or not _canonical_namespace_path(source)
                or target.startswith("\"") or target.startswith("'")):
            raise ConfigError(prefix + "paths must be absolute and normalized")
        if source == target:
            raise ConfigError(prefix + "source and target must differ")
        pairs.append((target, source))
    for index, (target, source) in enumerate(pairs):
        for other_target, other_source in pairs[index + 1:]:
            if _paths_overlap(target, other_target):
                raise ConfigError(prefix + "targets overlap")
        if any(_paths_overlap(source, other_target)
               for other_target, _ in pairs):
            raise ConfigError(prefix + "source overlaps target")
    root_text = str(run_root)
    covers = [target for target, _ in pairs if _path_contains(target, root_text)]
    if len(covers) != 1 or not _canonical_namespace_path(root_text):
        raise ConfigError(prefix + "run_root must be below exactly one target")


def load_config(path=None):
    path = Path(path) if path is not None else config_path()
    if path.is_symlink() or not path.is_file():
        raise ConfigError(
            f"compute host inventory is not initialized: {path} "
            "(`harness install` seeds a commented template there)", status="missing")
    try:
        data = _parser_module().parse_yaml_subset(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError) as exc:
        raise ConfigError(f"invalid compute host inventory: {exc}") from exc
    if not isinstance(data, dict) or data.get("schema_version") != SCHEMA_VERSION:
        raise ConfigError(f"unsupported inventory schema: {path}")
    hosts = data.get("hosts")
    if not isinstance(hosts, dict) or not hosts:
        # The seeded template parses to exactly this: a schema line and an empty
        # `hosts:` mapping with every example entry still commented out.
        raise ConfigError(
            f"compute host inventory has no hosts yet: edit {path} "
            "(uncomment and fill in the host entries, then set run_root)",
            status="template")
    run_root = data.get("run_root")
    if not isinstance(run_root, str) or not run_root.startswith("/"):
        raise ConfigError("run_root must be an absolute path")
    for name, host in hosts.items():
        if not isinstance(host, dict) or not host.get("ssh_host"):
            raise ConfigError(f"host {name} declares no ssh_host")
        _validate_path_namespace(name, host, run_root)
    return {"run_root": Path(run_root), "hosts": hosts}


def _claim_path(run_root):
    return Path(run_root) / OWNER_CLAIMS


def _load_claims(run_root):
    path = _claim_path(run_root)
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return []
    if not isinstance(payload, dict) or payload.get("schema_version") != OWNER_CLAIMS_SCHEMA:
        return []
    rows = payload.get("claims")
    return [dict(row) for row in rows if isinstance(row, dict)] if isinstance(rows, list) else []


def _claim_key(row):
    return (row.get("host"), row.get("root_pid"), row.get("root_start"))


def _bounded_claims(claims):
    """The newest `OWNER_CLAIMS_MAX` rows; probe-recorded claims are dropped first."""
    excess = len(claims) - OWNER_CLAIMS_MAX
    if excess <= 0:
        return list(claims)
    dropped = set()
    for index, row in enumerate(claims):
        if len(dropped) == excess:
            break
        if isinstance(row, dict) and row.get("recorded_by") == BRIDGE_CLAIM_RECORDER:
            dropped.add(index)
    return [row for index, row in enumerate(claims) if index not in dropped][-OWNER_CLAIMS_MAX:]


def _write_claims(root, claims):
    """Replace the claim record atomically; the caller holds the claim lock."""
    payload = {"schema_version": OWNER_CLAIMS_SCHEMA, "claims": _bounded_claims(claims)}
    temp = root / (OWNER_CLAIMS + ".tmp.%d" % os.getpid())
    try:
        temp.write_text(json.dumps(payload, ensure_ascii=False, indent=1,
                                   sort_keys=True) + "\n", encoding="utf-8")
        os.replace(temp, _claim_path(root))
    finally:
        try:
            temp.unlink()
        except FileNotFoundError:
            pass


def _record_claim(run_root, claim):
    """Atomically replace one exact host/root identity claim under the shared run root."""
    root = Path(run_root)
    root.mkdir(parents=True, exist_ok=True)
    lock_path = root / OWNER_CLAIMS_LOCK
    with lock_path.open("a+", encoding="utf-8") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        claims = _load_claims(root)
        key = _claim_key(claim)
        claims = [row for row in claims if _claim_key(row) != key]
        claims.append(dict(claim))
        _write_claims(root, claims)
        fcntl.flock(lock.fileno(), fcntl.LOCK_UN)


def _record_bridge_claims(run_root, claims):
    """Add the exact root claims a probe attributed only through a live SSH bridge.

    The same record and meaning as `claim`, written by an observation: it never
    replaces a claim already held for a host/root identity, never displaces a
    claim a person recorded, creates no run root, leaves a record it cannot read
    untouched, never waits for the lock, and writes nothing when no claim is
    new.  Returns the claims it added.
    """
    root = Path(run_root)
    if not claims or not root.is_dir():
        return []
    with (root / OWNER_CLAIMS_LOCK).open("a+", encoding="utf-8") as lock:
        try:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return []  # Busy: the next probe proposes the same claim again.
        try:
            try:
                payload = json.loads(_claim_path(root).read_text(encoding="utf-8"))
            except FileNotFoundError:
                payload = {"schema_version": OWNER_CLAIMS_SCHEMA, "claims": []}
            except (OSError, ValueError):
                return []
            if (not isinstance(payload, dict)
                    or payload.get("schema_version") != OWNER_CLAIMS_SCHEMA
                    or not isinstance(payload.get("claims"), list)):
                return []
            rows = list(payload["claims"])
            known = {_claim_key(row) for row in rows if isinstance(row, dict)}
            recorded_at = datetime.datetime.now().isoformat(timespec="seconds")
            added = []
            for claim in claims:
                if _claim_key(claim) in known:
                    continue
                known.add(_claim_key(claim))
                added.append({**claim, "recorded_at": recorded_at})
            kept = {id(row) for row in _bounded_claims(rows + added)}
            added = [claim for claim in added if id(claim) in kept]
            if added:
                _write_claims(root, rows + added)
            return added
        finally:
            fcntl.flock(lock.fileno(), fcntl.LOCK_UN)


def _normalize_hostname(value):
    """One comparison form for a hostname value ("" when not usable)."""
    if not isinstance(value, str):
        return ""
    return value.strip().rstrip(".").casefold()


def is_self(host):
    """True when this entry describes the machine we are already running on.

    The inventory is meant to be byte-identical on every machine, so which
    entry is local has to be discovered rather than written down: marking one
    host `local` would make the file machine-specific and turn moving the
    session host into an edit on every server. A declared `hostname` is matched
    against this machine's own, since an inventory label (`mgpu-a1`) and the
    system hostname (`workstation`) need not agree. The declaration may also be
    a short name (`mgpu-a1` for `mgpu-a1.example.test`) or a list of names, of which
    any one matching is enough.
    """
    if host.get("ssh_host") == LOCAL:
        return True
    declared = host.get("hostname")
    names = declared if isinstance(declared, (list, tuple)) else [declared]
    local = _normalize_hostname(socket.gethostname())
    local_first = local.split(".", 1)[0]
    for name in names:
        candidate = _normalize_hostname(name)
        if not candidate:
            continue
        if (candidate == local or candidate == local_first
                or candidate.split(".", 1)[0] == local):
            return True
    return False


def _namespace_self(config):
    return next(((name, host) for name, host in config.get("hosts", {}).items()
                 if "path_namespace" in host and is_self(host)), None)


def _refuse_namespace_self(config, command):
    match = _namespace_self(config)
    if match:
        name, _host = match
        raise ConfigError(
            f"path_namespace refuses local {command} on {name}: run_root requires a launcher on an unmodified shared mount")


def _ssh_namespace_config_options():
    """Skip system SSH defaults only when their owner is an unmapped UID."""
    try:
        owner = Path("/etc/ssh/ssh_config").stat().st_uid
        if owner in (0, os.getuid()):
            return []
        overflow = int(Path("/proc/sys/kernel/overflowuid").read_text().strip())
        if overflow <= 0 or owner != overflow:
            return []
        mappings = []
        for row in Path("/proc/self/uid_map").read_text().splitlines():
            inside, outside, count = map(int, row.split())
            if inside < 0 or outside < 0 or count <= 0:
                return []
            mappings.append((inside, count))
        # A genuinely mapped owner (including nobody on a normal host) must
        # retain OpenSSH's normal ownership checks, not trigger this workaround.
        if not mappings or any(start <= overflow < start + count
                               for start, count in mappings):
            return []
        config = Path.home() / ".ssh" / "config"
        return ["-F", str(config) if config.is_file() else "/dev/null",
                "-o", "UpdateHostKeys=no"]
    except (OSError, ValueError, RuntimeError):
        return []


def ssh_prefix(host, options=()):
    """Argv prefix that runs a command on this host, locally or over SSH.

    ``options`` are ssh options that win over the defaults here (ssh keeps the first value)."""
    if is_self(host):
        return []
    target = host["ssh_host"]
    user = host.get("ssh_user")
    argv = ["ssh", *options, "-o", "BatchMode=yes",
            "-o", f"ConnectTimeout={CONNECT_TIMEOUT}"]
    argv += _ssh_namespace_config_options()
    if host.get("ssh_port"):
        argv += ["-p", str(host["ssh_port"])]
    argv.append(f"{user}@{target}" if user else target)
    return argv


def remote(host, script, *, timeout=PROBE_TIMEOUT, input=None, stdin=None, options=()):
    """Run one shell script on a host and return the completed process.

    ssh joins its command arguments and hands the result to a remote shell,
    which parses them a second time. The script therefore has to arrive as one
    already-quoted word, or any quoting inside it is re-interpreted and a
    command containing its own quotes silently falls apart.

    One argument holds at most about 128 KiB (the kernel's per-argument
    limit), so anything that grows with the host's state goes on standard
    input instead: pass a short ``script`` that reads it (``python3 -`` or
    ``bash -s``) and the body as ``input``. A body too large to hold in memory
    comes from an open file or pipe instead: its descriptor as ``stdin``.
    """
    prefix = ssh_prefix(host, options)
    argv = (prefix + [f"bash -lc {shlex.quote(script)}"] if prefix
            else ["bash", "-lc", script])
    if input is None and stdin is None:
        run = lambda: subprocess.run(argv, text=True, capture_output=True, timeout=timeout)  # noqa: E731
    else:
        body = {"stdin": stdin} if input is None else {"input": input.encode("utf-8", "replace")}

        def run():
            done = subprocess.run(argv, **body, capture_output=True, timeout=timeout)
            return subprocess.CompletedProcess(
                argv, done.returncode, done.stdout.decode("utf-8", "replace"),
                done.stderr.decode("utf-8", "replace"))
    try:
        return run()
    except OSError as exc:
        if exc.errno != errno.E2BIG:
            raise
        # Say what is too big instead of a bare traceback: callers already
        # print a failed launch's stderr as one line and record it.
        size = max((len(word.encode("utf-8", "replace")) for word in argv), default=0)
        return subprocess.CompletedProcess(
            argv, 126, "",
            f"argument too long: the remote command is {size} bytes in one argument "
            f"(the limit is about {_MAX_ARG_BYTES} bytes); shorten the command "
            f"or the values passed inside it")
    except subprocess.TimeoutExpired as exc:
        def output_text(value):
            if isinstance(value, bytes):
                return value.decode("utf-8", "replace")
            return value or ""
        partial_out = output_text(exc.stdout if exc.stdout is not None else exc.output)
        partial_err = output_text(exc.stderr)
        return subprocess.CompletedProcess(
            argv, 255, partial_out,
            (partial_err + ("\n" if partial_err else "") + "timed out"))


_LAUNCH_OUTPUT_LIMIT = 16 * 1024


def _bounded_launch_output(value):
    if isinstance(value, bytes):
        raw = value
    else:
        raw = str(value or "").encode("utf-8", "replace")
    if len(raw) <= _LAUNCH_OUTPUT_LIMIT:
        return raw.decode("utf-8", "replace")
    suffix = b"\n...[truncated]"
    return raw[:_LAUNCH_OUTPUT_LIMIT - len(suffix)].decode("utf-8", "replace") + suffix.decode()


def _write_launch_failure(run_dir, result, classification):
    """Persist bounded remote diagnostics and mark only definitive failures."""
    run_dir = Path(run_dir)
    run_dir.mkdir(parents=True, exist_ok=True)
    path = run_dir / "launch.log"
    content = ("remote_exit_code: %s\nclassification: %s\n"
               "--- stdout ---\n%s\n--- stderr ---\n%s\n") % (
                   result.returncode, classification,
                   _bounded_launch_output(result.stdout),
                   _bounded_launch_output(result.stderr))
    path.write_text(content, encoding="utf-8", errors="replace")
    if result.returncode not in (0, 255):
        exit_path = run_dir / "exit_code"
        reason_path = run_dir / STOP_REASON_FILENAME
        if not exit_path.exists() and not reason_path.exists():
            try:
                with reason_path.open("x", encoding="utf-8") as handle:
                    handle.write("launch-failed\n")
            except FileExistsError:
                pass
            try:
                with exit_path.open("x", encoding="utf-8") as handle:
                    handle.write("125\n")
            except FileExistsError:
                pass
    return path


def _normalize_ip(value):
    """Return one comparison form for IPv4, IPv6, and IPv4-mapped IPv6."""
    try:
        parsed = ipaddress.ip_address(str(value).split("%", 1)[0])
    except ValueError:
        return None
    if isinstance(parsed, ipaddress.IPv6Address) and parsed.ipv4_mapped:
        parsed = parsed.ipv4_mapped
    return parsed.compressed


def _decode_proc_net_endpoint(value, family):
    """Decode one Linux /proc/net/tcp{,6} address without invoking `ss`."""
    try:
        address_hex, port_hex = value.split(":", 1)
        raw = bytes.fromhex(address_hex)
        port = int(port_hex, 16)
        if family == socket.AF_INET and len(raw) == 4:
            raw = raw[::-1]
        elif family == socket.AF_INET6 and len(raw) == 16:
            # procfs prints each native-endian 32-bit word independently.
            raw = b"".join(raw[index:index + 4][::-1]
                           for index in range(0, len(raw), 4))
        else:
            return None
        address = _normalize_ip(socket.inet_ntop(family, raw))
    except (OSError, ValueError):
        return None
    if address is None or not 0 < port <= 65535:
        return None
    return address, port


def _established_tcp_sockets(proc_root=Path("/proc")):
    """Map bounded established socket inodes to normalized endpoint tuples."""
    sockets = {}
    examined = 0
    for name, family in (("tcp", socket.AF_INET), ("tcp6", socket.AF_INET6)):
        try:
            lines = (Path(proc_root) / "net" / name).read_text(
                encoding="ascii", errors="replace").splitlines()[1:]
        except OSError:
            continue
        for line in lines:
            examined += 1
            if examined > SSH_BRIDGE_MAX_SOCKET_ROWS:
                return sockets
            fields = line.split()
            if len(fields) < 10 or fields[3] != "01":  # TCP_ESTABLISHED
                continue
            local = _decode_proc_net_endpoint(fields[1], family)
            remote_endpoint = _decode_proc_net_endpoint(fields[2], family)
            try:
                inode = int(fields[9])
            except ValueError:
                continue
            if inode > 0 and local is not None and remote_endpoint is not None:
                sockets.setdefault(inode, (local[0], local[1],
                                           remote_endpoint[0], remote_endpoint[1]))
    return sockets


def _unix_listener_inodes(proc_root=Path("/proc")):
    """Return Unix stream listeners, including OpenSSH ControlMaster sockets."""
    try:
        lines = (Path(proc_root) / "net" / "unix").read_text(
            encoding="ascii", errors="replace").splitlines()[1:]
    except OSError:
        return None
    if len(lines) > SSH_BRIDGE_MAX_SOCKET_ROWS:
        return None
    listeners = set()
    for line in lines:
        fields = line.split()
        if len(fields) < 7:
            continue
        try:
            flags = int(fields[3], 16)
            socket_type = int(fields[4], 16)
            inode = int(fields[6])
        except ValueError:
            continue
        # SO_ACCEPTCON plus SOCK_STREAM is the durable shape used by an SSH
        # multiplexing master. Excluding any such ssh-owned socket is safer
        # than assigning all multiplexed channels to the master's session.
        if flags & 0x00010000 and socket_type == 1 and inode > 0:
            listeners.add(inode)
    return listeners


def _local_proc_identity(pid, proc_root=Path("/proc")):
    """Read the stable process start time only for this effective user."""
    stat = _local_proc_stat(pid, proc_root)
    return None if stat is None else stat[0]


def _local_proc_stat(pid, proc_root=Path("/proc")):
    """Read (start time, parent PID) only for a process of this effective user."""
    root = Path(proc_root) / str(pid)
    try:
        text = (root / "stat").read_text(encoding="utf-8", errors="replace")
        rest = text[text.rfind(")") + 2:].split()
        start, parent = int(rest[19]), int(rest[1])
        status = (root / "status").read_text(encoding="utf-8", errors="replace")
        effective = None
        for line in status.splitlines():
            if line.startswith("Uid:"):
                fields = line.split()
                effective = int(fields[2]) if len(fields) >= 3 else None
                break
    except (OSError, ValueError, IndexError):
        return None
    return (start, parent) if effective == os.geteuid() else None


def _is_ssh_process(pid, proc_root=Path("/proc")):
    # Plain descriptors: this runs for every process on the host per probe.
    root = os.path.join(os.fspath(proc_root), str(pid))
    try:
        with open(os.path.join(root, "comm"), "rb") as handle:
            if handle.read().decode("utf-8", errors="replace").strip() == "ssh":
                return True
    except OSError:
        pass
    try:
        with open(os.path.join(root, "cmdline"), "rb") as handle:
            argv0 = handle.read(4096).split(b"\0", 1)[0]
    except OSError:
        return False
    return os.path.basename(argv0.decode("utf-8", errors="ignore")) == "ssh"


def _local_identity_env(pid, proc_root=Path("/proc")):
    values = {}
    allowlist = {key for key, _harness in SESSION_ENV_KEYS}
    try:
        with (Path(proc_root) / str(pid) / "environ").open("rb") as handle:
            raw = handle.read(SSH_BRIDGE_ENV_BYTES + 1)
    except OSError:
        return values
    if len(raw) > SSH_BRIDGE_ENV_BYTES:
        return values
    for item in raw.split(b"\0"):
        key, separator, value = item.partition(b"=")
        if not separator:
            continue
        decoded_key = key.decode("utf-8", errors="ignore")
        if decoded_key in allowlist:
            values[decoded_key] = value.decode("utf-8", errors="replace")
    return values


def _unique_session_owner(values):
    candidates = set()
    for key, harness in SESSION_ENV_KEYS:
        session_id = values.get(key)
        # Every declared alias counts, the legacy `CLAUDE_SESSION_ID` included, and an
        # empty one is absent: the probe's `process_owner` reads the same list the same
        # way. Headless workers export the other harnesses' aliases with empty values.
        if not isinstance(session_id, str) or not session_id:
            continue
        if (len(session_id) > 256 or session_id != session_id.strip()
                or any(ord(char) < 32 or ord(char) == 127 for char in session_id)):
            return None
        candidates.add((harness, session_id))
    if len(candidates) != 1:
        return None
    harness, session_id = next(iter(candidates))
    return {"kind": "session", "harness": harness, "id": session_id}


def _launcher_session_owner(values=None):
    """Compatibility wrapper for the shared launch-time session resolver."""
    import gpu_leases
    return gpu_leases.launcher_owner(environ=values)


_LAUNCHER_OWNER_UNSET = object()


def _launcher_session_setup(values=None, *, owner=_LAUNCHER_OWNER_UNSET):
    """Pin one exact launcher session and discard inherited remote ambiguity.

    A remote tmux server may retain environment from whichever client created or
    last updated it.  Start every managed run from an empty session-identity set,
    then add back only the launcher's canonical, validated identity.  This also
    keeps the SSH boundary allowlisted instead of forwarding arbitrary env.
    """
    values = os.environ if values is None else values
    import gpu_leases
    keys = gpu_leases.session_environment_keys()
    setup = ["unset " + " ".join(keys)]
    if owner is _LAUNCHER_OWNER_UNSET:
        owner = _launcher_session_owner(values)
    resolved = gpu_leases.launcher_session_environment({}, owner=owner)
    for key in keys:
        if key in resolved:
            setup.append("export %s=%s" % (key, shlex.quote(resolved[key])))
    return setup


# Provenance the launcher forwards into a detached payload. Observability
# only: these tell the payload which harness release and dispatch attempt
# launched it (e.g. where preflight.sh lives, which attempt to tag a write
# with). The attempt id travels as a runtime-provided observation label: its
# shape check never claims registry authority over the attempt. They grant no execution permission, no data access, and no
# lifecycle/registry claim, and a payload must treat every one of them as
# optional: a launcher run outside any checkout or registered attempt
# legitimately omits them, so a strict lookup must never fail the run.
# A strict lookup for either missing key can fail before a payload starts work.
PROVENANCE_ATTEMPT_PATTERN = re.compile(r"att-[A-Za-z0-9._-]{1,240}\Z")
PROVENANCE_AGENT_HOME_BYTES_MAX = 4096
# Always exported, the empty string when the launcher cannot validate a value: a
# long-lived remote shell or tmux server can retain an unrelated original
# environment, so omission would leak a foreign value, and a payload that reads
# `os.environ[...]` must not die before its first step (BC 2026-10-06). Only these
# two keys are set here; the rest of the ambient environment is left untouched.
PROVENANCE_CLEAR_KEYS = ("AGENT_HOME", "AGENT_DISPATCH_ATTEMPT_ID")

RELEASE_CACHE_NAME = ".hearting-releases"
RELEASE_CACHE_LOCK = ".publish.lock"
RELEASE_GC_STAMP = ".gc.last"
RELEASE_MARKER_NAME = "marker.json"
RELEASE_META_MAX_BYTES = 1024 * 1024
RELEASE_GC_AGE_SECONDS = 14 * 24 * 60 * 60
RELEASE_GC_INTERVAL_SECONDS = 24 * 60 * 60
RELEASE_STAGE_AGE_SECONDS = 24 * 60 * 60
_RELEASE_IDENTITY_MODULE = None
_RELEASE_IGNORE_NAMES = {
    ".git", ".dispatch", ".agent_reports", ".capability-grounding",
    ".claude_reports", ".core-grounding", ".route-grounding",
    ".spec-grounding", ".harness", ".venv", "__pycache__", "node_modules",
}


def _release_identity_module():
    """Load the shared immutable-release verifier only for managed publishing."""
    global _RELEASE_IDENTITY_MODULE
    if _RELEASE_IDENTITY_MODULE is not None:
        return _RELEASE_IDENTITY_MODULE
    utilities = Path(__file__).resolve().parent
    for path in (str(utilities), str(utilities.parent / "tools")):
        if path not in sys.path:
            sys.path.insert(0, path)
    path = utilities / "capability-route.py"
    spec = importlib.util.spec_from_file_location("_hearting_compute_release_identity", path)
    module = importlib.util.module_from_spec(spec)
    old = sys.dont_write_bytecode
    sys.dont_write_bytecode = True
    try:
        spec.loader.exec_module(module)
    finally:
        sys.dont_write_bytecode = old
    _RELEASE_IDENTITY_MODULE = module
    return module


def _verified_release_identity(path, *, fresh=False):
    """Use capability-route's canonical managed-release identity check."""
    try:
        root = Path(path).expanduser().resolve(strict=True)
        module = _release_identity_module()
        if fresh:
            key = str(root)
            for name in ("_LAUNCH_ROOT_IDENTITY_CACHE", "_LAUNCH_SOURCE_REVISION_CACHE",
                         "_LAUNCH_CONTENT_DIGEST_CACHE"):
                getattr(module, name, {}).pop(key, None)
        return module._verified_immutable_release_identity(root)
    except (OSError, RuntimeError, ValueError, ImportError):
        return None


def _release_key(identity):
    if (not isinstance(identity, dict)
            or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}", str(identity.get("version", "")))
            or not re.fullmatch(r"release:[A-Za-z0-9][A-Za-z0-9._-]{0,63}:[0-9a-f]{12}", str(identity.get("release_id", "")))
            or not re.fullmatch(r"sha256:[0-9a-f]{64}", str(identity.get("content_digest", "")))):
        return None
    return f"{identity['version']}-{identity['release_id'][-12:]}-{identity['content_digest'][7:]}"


def _release_marker_read(path):
    try:
        marker = Path(path) / RELEASE_MARKER_NAME
        if marker.is_symlink() or not marker.is_file() or marker.stat().st_size > 16384:
            return None
        value = json.loads(marker.read_text(encoding="utf-8"))
        return value if isinstance(value, dict) else None
    except (OSError, UnicodeError, json.JSONDecodeError):
        return None


def _release_entry_valid(entry, key, identity):
    try:
        if entry.is_symlink() or not entry.is_dir():
            return False
        entry.resolve(strict=True).relative_to(entry.parent.resolve(strict=True))
        source = entry / "source"
        if source.is_symlink() or not source.is_dir():
            return False
        marker = _release_marker_read(entry)
        if (marker is None or marker.get("schema") != 1
                or marker.get("kind") != "hearting-compute-release"
                or marker.get("key") != key or marker.get("identity") != identity):
            return False
        version = source / "RELEASE_VERSION"
        release_marker = source / ".hearting-release.json"
        if (version.is_symlink() or release_marker.is_symlink()
                or version.read_text(encoding="utf-8").strip() != identity.get("version")):
            return False
        for relative in ("core/CORE.md", "harness-manifest.json",
                         "capabilities/topologies.json", "manifest.json"):
            candidate = source / relative
            if candidate.is_symlink() or not candidate.is_file():
                return False
        data = json.loads(release_marker.read_text(encoding="utf-8"))
        return (isinstance(data, dict) and data.get("schema") == identity.get("schema") == 1
                and data.get("version") == identity.get("version")
                and _release_tree_safe(source)
                and _verified_release_identity(source, fresh=True) == identity)
    except (OSError, RuntimeError, ValueError):
        return False


def _atomic_json(path, value):
    path = Path(path)
    temp = path.with_name(path.name + f".tmp-{os.getpid()}-{time.time_ns()}")
    try:
        with temp.open("x", encoding="utf-8") as handle:
            json.dump(value, handle, ensure_ascii=False, sort_keys=True)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp, path)
    finally:
        try:
            temp.unlink()
        except FileNotFoundError:
            pass


def _release_live_references(run_root, cache):
    """Collect names found in bounded metadata of live non-dot run dirs."""
    if Path(run_root).is_symlink() or Path(cache).is_symlink():
        return None
    refs = set()
    names = [child.name.encode("utf-8") for child in cache.iterdir()
             if not child.name.startswith(".")]
    for run in Path(run_root).iterdir():
        if (run.name.startswith(".") or run.is_symlink() or not run.is_dir()
                or (run / "exit_code").exists()):
            continue
        meta = run / "meta.json"
        try:
            meta_info = meta.lstat()
        except FileNotFoundError:
            continue
        except OSError:
            return None
        if meta.is_symlink() or not meta.is_file():
            return None
        try:
            if meta_info.st_size > RELEASE_META_MAX_BYTES:
                return None
            data = meta.read_bytes()
        except OSError:
            return None
        refs.update(name.decode("utf-8") for name in names if name in data)
    return refs


def _release_tree_safe(root):
    """Reject absolute or escaping symlinks before publishing a tree."""
    root = Path(root).resolve(strict=True)
    try:
        for current, dirs, files in os.walk(root, followlinks=False):
            base = Path(current)
            dirs[:] = [name for name in dirs if name not in _RELEASE_IGNORE_NAMES]
            for name in dirs + files:
                item = base / name
                if not item.is_symlink():
                    continue
                target = os.readlink(item)
                if os.path.isabs(target):
                    return False
                resolved = (item.parent / target).resolve(strict=False)
                resolved.relative_to(root)
    except (OSError, RuntimeError, ValueError):
        return False
    return True


def _release_gc(run_root, cache, current_key, *, now=None):
    """Rate-limited conservative cleanup; unclear metadata skips public GC."""
    now = time.time() if now is None else now
    stamp = cache / RELEASE_GC_STAMP
    try:
        if stamp.exists():
            try:
                prior = json.loads(stamp.read_text(encoding="utf-8"))["timestamp"]
            except (ValueError, KeyError, TypeError):
                prior = 0
            if now - float(prior) < RELEASE_GC_INTERVAL_SECONDS:
                return "throttled"
        refs = _release_live_references(run_root, cache)
        _atomic_json(stamp, {"timestamp": now})
        if refs is None:
            return "skipped-live-metadata"
        for entry in cache.iterdir():
            if entry.name.startswith(".stage-"):
                marker = _release_marker_read(entry)
                try:
                    created = datetime.datetime.fromisoformat(marker["created_at"]).timestamp()
                    stage_key = marker.get("key") if marker else None
                    stage_name_ok = (isinstance(stage_key, str)
                                     and entry.name.startswith(f".stage-{stage_key}-")
                                     and bool(entry.name[len(f".stage-{stage_key}-"):]))
                    if (stage_name_ok and marker.get("schema") == 1
                            and marker.get("kind") == "hearting-compute-release"
                            and _release_key(marker.get("identity")) == marker.get("key")
                            and marker.get("staging") is True
                            and now - created > RELEASE_STAGE_AGE_SECONDS
                            and not entry.is_symlink() and entry.is_dir()):
                        shutil.rmtree(entry)
                except (KeyError, TypeError, ValueError, OSError):
                    pass
                continue
            if entry.name == current_key or entry.name in refs:
                continue
            marker = _release_marker_read(entry)
            try:
                if (marker is None or marker.get("schema") != 1
                        or marker.get("kind") != "hearting-compute-release"
                        or marker.get("key") != entry.name
                        or _release_key(marker.get("identity")) != entry.name
                        or entry.is_symlink() or not entry.is_dir()
                        or (entry / "source").is_symlink()
                        or not (entry / "source").is_dir()):
                    continue
                last_used = datetime.datetime.fromisoformat(marker["last_used_at"]).timestamp()
                if now - last_used > RELEASE_GC_AGE_SECONDS and not entry.is_symlink():
                    shutil.rmtree(entry)
            except (KeyError, TypeError, ValueError, OSError):
                continue
        return "complete"
    except (OSError, ValueError, OverflowError):
        return "skipped-error"


def _publish_managed_agent_home(source, run_root, *, now=None):
    """Publish/reuse one validated release under run_root; failure is non-blocking."""
    source, root = Path(source).expanduser(), Path(run_root)
    try:
        if root.is_symlink() or (root.exists() and not root.is_dir()):
            return "", "publish-failed", "unsafe run_root"
        identity = _verified_release_identity(source, fresh=True)
        if identity is None or not _release_tree_safe(source):
            return "", "publish-failed", "managed release identity could not be verified"
        key = _release_key(identity)
        if not key:
            return "", "publish-failed", "managed release identity has no safe cache key"
        cache = root / RELEASE_CACHE_NAME
        if cache.is_symlink():
            return "", "publish-failed", "release cache path is a symlink"
        cache.mkdir(parents=True, exist_ok=True)
        if cache.resolve(strict=True).parent != root.resolve(strict=True):
            return "", "publish-failed", "release cache escaped run_root"
        with (cache / RELEASE_CACHE_LOCK).open("a+b") as lock:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
            entry = cache / key
            if _release_entry_valid(entry, key, identity):
                marker = _release_marker_read(entry)
                marker["last_used_at"] = datetime.datetime.fromtimestamp(
                    time.time() if now is None else now, datetime.timezone.utc).isoformat()
                _atomic_json(entry / RELEASE_MARKER_NAME, marker)
                status = "present"
            else:
                if entry.exists() or entry.is_symlink():
                    raise OSError("cache entry exists but is not reusable")
                stamp = f"{os.getpid()}-{time.time_ns()}"
                stage = cache / f".stage-{key}-{stamp}"
                stage.mkdir(mode=0o700)
                _atomic_json(stage / RELEASE_MARKER_NAME, {
                    "schema": 1, "kind": "hearting-compute-release", "key": key,
                    "identity": identity, "staging": True,
                    "created_at": datetime.datetime.fromtimestamp(
                        time.time() if now is None else now, datetime.timezone.utc).isoformat()})
                try:
                    shutil.copytree(source, stage / "source", symlinks=True,
                        copy_function=shutil.copy2,
                        ignore=lambda _directory, names: [n for n in names if n in _RELEASE_IGNORE_NAMES])
                    if (not _release_tree_safe(stage / "source")
                            or _verified_release_identity(stage / "source", fresh=True) != identity):
                        raise OSError("copied release identity changed during publication")
                    _atomic_json(stage / RELEASE_MARKER_NAME, {
                        "schema": 1, "kind": "hearting-compute-release", "key": key,
                        "identity": identity, "last_used_at": datetime.datetime.fromtimestamp(
                            time.time() if now is None else now, datetime.timezone.utc).isoformat()})
                    if entry.exists() or entry.is_symlink():
                        raise OSError("cache entry exists but is not reusable")
                    os.rename(stage, entry)
                    status = "published"
                except Exception:
                    shutil.rmtree(stage, ignore_errors=True)
                    raise
            note = _release_gc(root, cache, key, now=time.time() if now is None else now)
            fcntl.flock(lock.fileno(), fcntl.LOCK_UN)
        return str((entry / "source").resolve()), status, note
    except (OSError, RuntimeError, ValueError, ImportError, TypeError) as exc:
        return "", "publish-failed", f"{type(exc).__name__}: {exc}"


def _select_payload_agent_home(provenance, host, run_root, *, dry_run=False):
    """Choose the payload path without changing the launcher's recorded pin."""
    original = provenance.get("AGENT_HOME") or ""
    if not original:
        return "", "unknown", "launcher AGENT_HOME is unavailable"
    if is_self(host):
        return original, "self", "self host keeps its pinned release path"
    source = Path(original)
    try:
        marker = source / ".hearting-release.json"
        if not marker.exists():
            return original, "unmanaged-forwarded", "unmanaged checkout forwarded; remote visibility is not guaranteed"
        identity = _verified_release_identity(source, fresh=True)
        key = _release_key(identity)
        if not key:
            return "", "publish-failed", "managed launcher release failed immutable identity validation"
        if not _release_tree_safe(source):
            return "", "publish-failed", "managed release identity could not be verified"
        entry = Path(run_root) / RELEASE_CACHE_NAME / key
        if dry_run:
            cache = entry.parent
            if (cache.is_symlink() or (cache.exists() and not cache.is_dir())):
                return "", "publish-failed", "unsafe release cache path"
            if _release_entry_valid(entry, key, identity):
                return str((entry / "source").resolve()), "present", "verified cached release is present"
            if entry.exists() or entry.is_symlink():
                return "", "publish-failed", "cache entry exists but is not reusable"
            return str(entry / "source"), "would-publish", "validated release would be copied under run_root"
        payload, status, note = _publish_managed_agent_home(source, run_root)
        if status == "publish-failed":
            return "", status, note
        return payload, status, note
    except (OSError, RuntimeError, ValueError, ImportError) as exc:
        return "", "publish-failed", f"{type(exc).__name__}: {exc}"


def _valid_agent_home(candidate):
    """True when this names a harness root on this machine."""
    if not isinstance(candidate, str) or not candidate:
        return False
    if len(candidate.encode("utf-8", "replace")) > PROVENANCE_AGENT_HOME_BYTES_MAX:
        return False
    if "\0" in candidate or "\n" in candidate or "\r" in candidate:
        return False
    if not os.path.isabs(candidate):
        return False
    try:
        return (Path(candidate) / "core" / "CORE.md").is_file()
    except (OSError, ValueError):
        return False


def _agent_home_from_resolver():
    """Ask utilities/agent-home.sh without trusting it blindly.

    The script always prints something (its final fallback is unvalidated),
    so the caller must validate the answer before using it.
    """
    script = Path(__file__).resolve().parent / "agent-home.sh"
    try:
        result = subprocess.run(
            ["sh", str(script)], text=True, capture_output=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        return ""
    if result.returncode != 0:
        return ""
    text = (result.stdout or "").strip()
    return text.splitlines()[-1].strip() if text else ""


def _resolve_launcher_agent_home(values=None, _resolver=None):
    """Pin the harness release this launcher runs from, or "" when unknown.

    Preference mirrors the portable resolver: a valid AGENT_HOME (or
    CLAUDE_HOME adapter alias) first, otherwise utilities/agent-home.sh.
    The returned path is the resolved release, so a detached payload names
    the exact release in use even if a `current` pointer rotates later.
    Anything unvalidated is omitted, never fabricated.
    """
    values = os.environ if values is None else values
    candidates = []
    for key in ("AGENT_HOME", "CLAUDE_HOME"):
        try:
            candidate = values.get(key)
        except (AttributeError, TypeError):
            candidate = None
        if _valid_agent_home(candidate):
            candidates.append(candidate)
    if not candidates:
        resolver = _resolver or _agent_home_from_resolver
        try:
            resolved_name = resolver()
        except (OSError, subprocess.SubprocessError, ValueError):
            resolved_name = ""
        if _valid_agent_home(resolved_name):
            candidates.append(resolved_name)
    if not candidates:
        return ""
    # Pin the release: a `current` symlink names whatever is newest, while
    # the resolved directory names the release this launcher actually used.
    try:
        pinned = Path(candidates[0]).resolve(strict=False)
    except OSError:
        return candidates[0]
    try:
        if (pinned / "core" / "CORE.md").is_file():
            return str(pinned)
    except (OSError, ValueError):
        pass
    return candidates[0]


def _valid_attempt_id(value):
    """True when this has the shape of a registry-issued dispatch attempt id.

    A shape check for a runtime-provided observation label only: matching the
    pattern never claims registry authority over the attempt.
    """
    return isinstance(value, str) and PROVENANCE_ATTEMPT_PATTERN.match(value) is not None


def _launcher_provenance(values=None, _resolver=None):
    """Validated provenance to forward into the payload (possibly empty).

    Only fields the runtime actually knows: the pinned harness release and,
    when the launcher itself runs inside a registered attempt, that attempt
    id. Credentials, registry paths, session variables, and arbitrary env
    never leave here; unknown values are omitted, never fabricated.
    """
    values = os.environ if values is None else values
    provenance = {}
    home = _resolve_launcher_agent_home(values, _resolver=_resolver)
    if home:
        provenance["AGENT_HOME"] = home
    try:
        attempt = values.get("AGENT_DISPATCH_ATTEMPT_ID")
    except (AttributeError, TypeError):
        attempt = None
    if _valid_attempt_id(attempt):
        provenance["AGENT_DISPATCH_ATTEMPT_ID"] = attempt
    return provenance


def _launcher_route(values=None):
    """`{route_id, route_file, source}` of the route this launch belongs to, or None.

    A registered owner or worker names its route in its environment; an interactive
    session's route is the latest one its own route-chain ledger recorded, while that
    is open: once it has ended (its outcome stands beside it), what the session
    starts is work of its own and goes by the run's own name. This is attribution
    for the run record, not authority over the route: nothing is refused when it is
    unknown.
    """
    values = os.environ if values is None else values
    route_file, source = None, None
    for key in ("AGENT_OWNER_ROUTE_FILE", "AGENT_ROUTE_FILE"):
        if values.get(key):
            route_file, source = values[key], "environment"
            break
    if route_file is None:
        try:
            tools = str(Path(__file__).resolve().parents[1] / "tools")
            if tools not in sys.path:
                sys.path.insert(0, tools)
            from fleet import route_chain
            identity = route_chain.writer_identity(values)
            lines = route_chain.read_tail(*identity) if identity else []
            last = max(lines, key=lambda line: line.get("ts") or 0) if lines else {}
            if (isinstance(last.get("route_file"), str) and last["route_file"]
                    and not Path(last["route_file"]).with_suffix(".outcome.json").exists()):
                route_file, source = last["route_file"], "session-route-chain"
        except Exception:
            return None
    if not route_file:
        return None
    try:
        route_document = json.loads(Path(route_file).read_text(encoding="utf-8"))
        route_id = route_document.get("route_id")
    except (OSError, ValueError, AttributeError):
        return None
    if not isinstance(route_id, str) or not route_id:
        return None
    return {"route_id": route_id, "route_file": str(route_file), "source": source}


def _resource_parent(values=None, route=None):
    """Return the exact supervised-resource parent for compute-run lineage."""
    values = os.environ if values is None else values
    run_id = values.get("HEARTING_RESOURCE_RUN_ID")
    registry = values.get("HEARTING_RESOURCE_REGISTRY")
    if not run_id and not registry:
        return None
    if not run_id or not registry or not isinstance(route, dict):
        return None
    try:
        registry_input = Path(registry).expanduser()
        if registry_input.is_symlink():
            return None
        registry_path = registry_input.resolve(strict=True)
        if registry_path.is_symlink() or not registry_path.is_file():
            return None
        document = json.loads(registry_path.read_text(encoding="utf-8"))
        row = document["runs"][run_id]
    except (OSError, ValueError, KeyError, TypeError):
        return None
    if not isinstance(row, dict):
        return None
    owner = row.get("owner_wait") or {}
    route_file = route.get("route_file")
    try:
        if Path(route_file).is_symlink():
            return None
        resolved_route = str(Path(route_file).resolve(strict=True))
        route_document = json.loads(Path(resolved_route).read_text(encoding="utf-8"))
    except (OSError, TypeError, ValueError, AttributeError):
        return None
    route_hash = route_document.get("route_hash")
    route_node = next((item for item in route_document.get("nodes", [])
                       if isinstance(item, dict) and item.get("id") == row.get("node")), None)
    try:
        jobs = str(Path(row.get("jobs", "")).resolve(strict=True))
    except (OSError, TypeError, ValueError):
        return None
    if (row.get("run_id") != run_id or row.get("resource_policy") != "supervised-owner"
            or row.get("route") != resolved_route
            or not isinstance(route_node, dict) or route_node.get("kind") != "resource-runner"
            or (route_node.get("continuation") or {}).get("kind") != "supervised"
            or owner.get("route_id") != route.get("route_id")
            or owner.get("route_hash") != route_hash
            or owner.get("jobs") != jobs
            or owner.get("parent_attempt_id") != row.get("parent_attempt_id")
            or not isinstance(owner.get("route_hash"), str)
            or row.get("status") not in {"running", "launching"}):
        return None
    sealed = {key: row.get(key) for key in (
        "command", "cwd", "config_ref", "config_sha256", "source_commit", "source_dirty",
        "source_git_state", "config_layout", "launch_request")}
    parent_contract = {"route_id": route["route_id"], "route_file": resolved_route,
                       "route_hash": route_hash, "node": row.get("node"),
                       "run_id": run_id, "attempt_id": row.get("parent_attempt_id"),
                       "sealed": sealed}
    sealed_inputs = []
    launch_request = row.get("launch_request") or {}
    for name in ("smoke_attestation", "config_manifest"):
        input_path = launch_request.get(name)
        expected_sha = launch_request.get(name + "_sha256")
        if input_path is None and expected_sha is None:
            continue
        item = {"name": name, "path": input_path, "sha256": expected_sha, "verified": False}
        try:
            path = Path(input_path)
            info = path.lstat()
            raw = path.read_bytes()
            item["verified"] = (stat.S_ISREG(info.st_mode) and not path.is_symlink()
                                 and hashlib.sha256(raw).hexdigest() == expected_sha)
        except (OSError, TypeError, ValueError):
            pass
        sealed_inputs.append(item)
    parent_contract["inputs"] = sealed_inputs
    route_outputs = next((item.get("outputs") for item in route_document.get("nodes", [])
                          if isinstance(item, dict) and item.get("id") == row.get("node")), [])
    artifact_base = values.get("AGENT_ARTIFACT_OUTPUT_DIR")
    if isinstance(route_outputs, list) and artifact_base:
        try:
            artifact_base = str(Path(artifact_base).resolve(strict=True))
            safe_outputs = [item for item in route_outputs if isinstance(item, str) and item
                            and not Path(item).is_absolute()
                            and ".." not in Path(item).parts]
            if len(safe_outputs) == len(route_outputs):
                parent_contract["artifact_base"] = artifact_base
                parent_contract["declared_outputs"] = safe_outputs
        except (OSError, TypeError, ValueError):
            pass
    return {"run_id": run_id, "registry": str(registry_path),
            "route_id": route["route_id"], "route_file": resolved_route,
            "route_hash": owner["route_hash"], "node": row.get("node"),
            "parent_attempt_id": row.get("parent_attempt_id"), "output_dir": row.get("output_dir"),
            **({"total_epochs": row["total_epochs"]} if row.get("total_epochs") else {}),
            "contract": parent_contract}


class ComputeOutputError(ValueError):
    """An output declaration or file cannot safely produce a compute receipt."""

    def __init__(self, reason, *, field="declared_outputs", expected=None, actual=None):
        super().__init__(reason)
        self.reason = reason
        self.difference = {"field": field, "expected": expected, "actual": actual}


def _output_pattern_parts(outputs):
    """Validate path declarations and return their non-semantic matcher forms."""
    from artifact_context import (
        ArtifactContextError, _safe_relative, _scope_parts, is_semantic_output,
    )

    if not isinstance(outputs, list):
        raise ComputeOutputError("compute-run-output-contract-invalid",
                                 expected="relative output path declarations", actual=outputs)
    patterns = []
    for value in outputs:
        if not isinstance(value, str) or not value:
            raise ComputeOutputError("compute-run-output-contract-invalid",
                                     expected="non-empty relative output path", actual=value)
        if is_semantic_output(value):
            continue
        try:
            relative = _safe_relative(value)
        except ArtifactContextError as error:
            raise ComputeOutputError("compute-run-output-path-invalid",
                                     expected="safe relative output path", actual=value) from error
        if relative != value:
            raise ComputeOutputError("compute-run-output-path-invalid",
                                     expected=relative, actual=value)
        item = (value, _scope_parts(value))
        if item not in patterns:
            patterns.append(item)
    return patterns


def _output_pattern_matches(parts, pattern):
    from artifact_context import _path_pattern_matches
    return _path_pattern_matches(parts, pattern)


def _output_pattern_covers_or_ancestors(parts, pattern):
    """Whether a symlink path matches a pattern or is an ancestor of its match."""
    from artifact_context import _component_matches, _path_pattern_matches
    if _path_pattern_matches(parts, pattern):
        return True
    return (len(parts) < len(pattern)
            and all(_component_matches(actual, expected)
                    for actual, expected in zip(parts, pattern)))


def _output_directory_relevant(parts, patterns):
    """Prune directory walks outside every declared path or recursive glob."""
    from artifact_context import _component_matches, _path_pattern_matches
    for _value, pattern in patterns:
        if (len(parts) <= len(pattern)
                and all(_component_matches(actual, expected)
                        for actual, expected in zip(parts, pattern))):
            return True
        if pattern and pattern[-1] == "**" and _path_pattern_matches(parts, pattern):
            return True
    return False


def _open_compute_directory(path):
    """Open every absolute path component without following symlinks."""
    absolute = Path(os.path.abspath(str(path)))
    directory = getattr(os, "O_DIRECTORY", None)
    nofollow = getattr(os, "O_NOFOLLOW", None)
    if directory is None or nofollow is None:
        raise OSError("no-follow directory opens are unavailable")
    flags = os.O_RDONLY | directory | nofollow
    descriptor = os.open(absolute.anchor or "/", flags)
    try:
        for part in absolute.parts[1:]:
            child = os.open(part, flags, dir_fd=descriptor)
            os.close(descriptor)
            descriptor = child
        if not stat.S_ISDIR(os.fstat(descriptor).st_mode):
            raise OSError("compute output base is not a directory")
        return descriptor
    except OSError:
        os.close(descriptor)
        raise


def _output_inventory(base, patterns):
    """Walk regular files without following symlink directories."""
    base = Path(base)
    try:
        lexical = Path(os.path.abspath(str(base)))
        info = base.lstat()
        resolved = base.resolve(strict=True)
    except (OSError, RuntimeError, ValueError) as error:
        raise ComputeOutputError("compute-run-output-base-unavailable",
                                 expected="existing artifact base directory",
                                 actual=type(error).__name__) from error
    if (not stat.S_ISDIR(info.st_mode) or stat.S_ISLNK(info.st_mode)
            or resolved != lexical):
        raise ComputeOutputError("compute-run-output-base-unsafe",
                                 expected=str(lexical), actual=str(resolved))

    files = []
    unsafe = []
    flags_dir = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    try:
        root_descriptor = _open_compute_directory(base)
    except OSError as error:
        raise ComputeOutputError("compute-run-output-base-unsafe",
                                 expected=str(lexical), actual=type(error).__name__) from error

    def visit(directory_descriptor, prefix=()):
        try:
            with os.scandir(directory_descriptor) as scan:
                entries = sorted(scan, key=lambda entry: entry.name)
        except OSError as error:
            raise ComputeOutputError("compute-run-output-tree-unavailable",
                                     expected="readable artifact directory",
                                     actual=type(error).__name__) from error
        for entry in entries:
            parts = (*prefix, entry.name)
            relative = "/".join(parts)
            try:
                info = entry.stat(follow_symlinks=False)
            except OSError as error:
                raise ComputeOutputError("compute-run-output-tree-changed",
                                         field="outputs." + relative,
                                         expected="stable directory entry",
                                         actual=type(error).__name__) from error
            if stat.S_ISLNK(info.st_mode):
                unsafe.append((relative, "symlink"))
            elif stat.S_ISDIR(info.st_mode):
                if not _output_directory_relevant(parts, patterns):
                    continue
                try:
                    child = os.open(entry.name, flags_dir, dir_fd=directory_descriptor)
                    opened = os.fstat(child)
                    if (not stat.S_ISDIR(opened.st_mode)
                            or (opened.st_dev, opened.st_ino) != (info.st_dev, info.st_ino)):
                        os.close(child)
                        raise ComputeOutputError("compute-run-output-tree-changed",
                                                 field="outputs." + relative,
                                                 expected={"device": info.st_dev, "inode": info.st_ino},
                                                 actual={"device": opened.st_dev,
                                                         "inode": opened.st_ino})
                    try:
                        visit(child, parts)
                    finally:
                        os.close(child)
                except ComputeOutputError:
                    raise
                except OSError as error:
                    raise ComputeOutputError("compute-run-output-tree-changed",
                                             field="outputs." + relative,
                                             expected="non-symlink directory",
                                             actual=type(error).__name__) from error
            elif stat.S_ISREG(info.st_mode):
                files.append(relative)
            else:
                unsafe.append((relative, "non-regular"))

    try:
        visit(root_descriptor)
    finally:
        os.close(root_descriptor)
    return files, unsafe


def _expand_compute_outputs(base, declared_outputs):
    """Expand sealed patterns to a stable concrete file set beneath ``base``."""
    patterns = _output_pattern_parts(declared_outputs)
    files, unsafe = _output_inventory(base, patterns)
    matched_by_pattern = {value: [] for value, _parts in patterns}
    matched = set()
    for relative in files:
        parts = tuple(Path(relative).parts)
        for value, pattern in patterns:
            if _output_pattern_matches(parts, pattern):
                matched.add(relative)
                matched_by_pattern[value].append(relative)
    for relative, kind in unsafe:
        parts = tuple(Path(relative).parts)
        for value, pattern in patterns:
            if _output_pattern_covers_or_ancestors(parts, pattern):
                raise ComputeOutputError("compute-run-output-unsafe",
                                         field="outputs." + value,
                                         expected="regular files without symlink ancestors",
                                         actual={"path": relative, "kind": kind})

    missing_patterns = sorted(value for value, matches in matched_by_pattern.items() if not matches)
    concrete = sorted(matched)
    literal_only = all(not _has_output_pattern(value) for value, _parts in patterns)
    if literal_only:
        # Keep the established literal receipt row order and single-file bytes.
        receipt_paths = [value for value in declared_outputs
                         if isinstance(value, str) and not _is_semantic_output(value)]
    else:
        receipt_paths = sorted(set(concrete) | set(missing_patterns))
    return {"files": concrete, "missing_patterns": missing_patterns,
            "receipt_paths": receipt_paths}


def _is_semantic_output(value):
    from artifact_context import is_semantic_output
    return is_semantic_output(value)


def _has_output_pattern(value):
    from artifact_context import _has_pattern
    return _has_pattern(value)


def _hash_compute_output(base, relative):
    """Hash one regular output through no-follow directory descriptors."""
    from artifact_context import ArtifactContextError, _safe_relative

    try:
        safe = _safe_relative(relative)
    except ArtifactContextError as error:
        raise ComputeOutputError("compute-run-output-path-invalid",
                                 field="outputs." + str(relative),
                                 expected="safe relative output path", actual=relative) from error
    parts = Path(safe).parts
    if not parts:
        raise ComputeOutputError("compute-run-output-path-invalid", actual=relative)
    base = Path(base)
    directory = getattr(os, "O_DIRECTORY", None)
    nofollow = getattr(os, "O_NOFOLLOW", None)
    if directory is None or nofollow is None:
        raise ComputeOutputError("compute-run-output-unsafe",
                                 field="outputs." + safe,
                                 expected="platform no-follow file opens",
                                 actual="unsupported runtime")
    flags_dir = os.O_RDONLY | directory | nofollow
    flags_file = os.O_RDONLY | nofollow | getattr(os, "O_NONBLOCK", 0)
    opened = []
    try:
        current = _open_compute_directory(base)
        opened.append(current)
        for part in parts[:-1]:
            current = os.open(part, flags_dir, dir_fd=current)
            opened.append(current)
        descriptor = os.open(parts[-1], flags_file, dir_fd=current)
        opened.append(descriptor)
        before = os.fstat(descriptor)
        if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1:
            raise ComputeOutputError("compute-run-output-unsafe",
                                     field="outputs." + safe,
                                     expected="single-link regular file",
                                     actual={"mode": before.st_mode, "links": before.st_nlink})
        digest = hashlib.sha256()
        size = 0
        while True:
            chunk = os.read(descriptor, 1024 * 1024)
            if not chunk:
                break
            digest.update(chunk)
            size += len(chunk)
        after = os.fstat(descriptor)
        if ((before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns, before.st_ctime_ns)
                != (after.st_dev, after.st_ino, after.st_size,
                    after.st_mtime_ns, after.st_ctime_ns)):
            raise ComputeOutputError("compute-run-output-changed",
                                     field="outputs." + safe,
                                     expected={"size": before.st_size,
                                               "mtime_ns": before.st_mtime_ns,
                                               "ctime_ns": before.st_ctime_ns},
                                     actual={"size": after.st_size,
                                             "mtime_ns": after.st_mtime_ns,
                                             "ctime_ns": after.st_ctime_ns})
        if size != after.st_size:
            raise ComputeOutputError("compute-run-output-changed",
                                     field="outputs." + safe,
                                     expected=after.st_size, actual=size)
        return digest.hexdigest(), size
    except ComputeOutputError:
        raise
    except OSError as error:
        raise ComputeOutputError("compute-run-output-unsafe-or-unavailable",
                                 field="outputs." + safe,
                                 expected="readable regular file beneath artifact base",
                                 actual=type(error).__name__) from error
    finally:
        for descriptor in reversed(opened):
            with contextlib.suppress(OSError):
                os.close(descriptor)


def validate_compute_outputs(base, declared_outputs, rows):
    """Validate receipt coverage, membership, and exact output bytes."""
    try:
        expanded = _expand_compute_outputs(base, declared_outputs)
    except ComputeOutputError as error:
        return {"ok": False, "reason": error.reason,
                "differences": [error.difference], "retryable": False,
                "next_action": "restore safe route-declared output files before retrying"}
    actual_paths = [item.get("path") for item in rows if isinstance(item, dict)] \
        if isinstance(rows, list) else None
    if actual_paths != expanded["receipt_paths"]:
        return {"ok": False, "reason": "compute-run-output-membership-changed",
                "differences": [{"field": "outputs.paths",
                                 "expected": expanded["receipt_paths"],
                                 "actual": actual_paths}],
                "retryable": False,
                "next_action": "preserve the original compute receipt and verify the output set"}
    if expanded["missing_patterns"]:
        return {"ok": False, "reason": "compute-run-output-missing",
                "differences": [{"field": "outputs." + pattern,
                                 "expected": "one or more regular files",
                                 "actual": "no matching files"}
                                for pattern in expanded["missing_patterns"]],
                "retryable": False,
                "next_action": "verify the candidate run produced every declared output pattern"}
    if any(not isinstance(item, dict) or item.get("state") != "present"
           or not isinstance(item.get("sha256"), str)
           or type(item.get("size")) is not int for item in rows):
        return {"ok": False, "reason": "compute-run-output-receipt-invalid",
                "differences": [{"field": "outputs.receipt",
                                 "expected": "present path/hash/size rows",
                                 "actual": rows}],
                "retryable": False,
                "next_action": "preserve the receipt and verify the compute output evidence"}
    by_path = {item["path"]: item for item in rows}
    try:
        for relative in expanded["files"]:
            actual_sha, actual_size = _hash_compute_output(base, relative)
            row = by_path.get(relative) or {}
            if actual_sha != row.get("sha256") or actual_size != row.get("size"):
                return {"ok": False, "reason": "compute-run-output-changed",
                        "differences": [{"field": "outputs." + relative,
                                         "expected": {"sha256": row.get("sha256"),
                                                      "size": row.get("size")},
                                         "actual": {"sha256": actual_sha, "size": actual_size}}],
                        "retryable": False,
                        "next_action": "restore the original completed compute output before replaying"}
    except ComputeOutputError as error:
        return {"ok": False, "reason": error.reason,
                "differences": [error.difference], "retryable": False,
                "next_action": "restore safe route-declared output files before retrying"}
    try:
        current = _expand_compute_outputs(base, declared_outputs)
    except ComputeOutputError as error:
        return {"ok": False, "reason": error.reason,
                "differences": [error.difference], "retryable": False,
                "next_action": "restore safe route-declared output files before retrying"}
    if current["receipt_paths"] != expanded["receipt_paths"]:
        return {"ok": False, "reason": "compute-run-output-membership-changed",
                "differences": [{"field": "outputs.paths",
                                 "expected": expanded["receipt_paths"],
                                 "actual": current["receipt_paths"]}],
                "retryable": False,
                "next_action": "preserve the original compute receipt and verify the output set"}
    return {"ok": True, "files": expanded["files"]}


def _record_compute_outputs(run_dir, meta):
    """Snapshot exact route-owned output bytes after the compute exit is observed."""
    parent = (((meta.get("provenance") or {}).get("resource") or {}).get("contract") or {})
    base_text = parent.get("artifact_base")
    outputs = parent.get("declared_outputs")
    rows = []
    if not isinstance(base_text, str) or not isinstance(outputs, list) or not outputs:
        rows.append({"state": "unavailable", "reason": "sealed-output-contract-missing"})
    else:
        try:
            expanded = _expand_compute_outputs(base_text, outputs)
            for relative in expanded["receipt_paths"]:
                if relative in expanded["missing_patterns"]:
                    rows.append({"path": relative, "state": "missing", "reason": "no-matches"})
                    continue
                output_hash, output_size = _hash_compute_output(base_text, relative)
                rows.append({"path": relative, "sha256": output_hash,
                             "size": output_size, "state": "present"})
        except ComputeOutputError as error:
            rows = [{"state": "unavailable", "reason": error.reason}]
    document = {"schema_version": 1, "run_id": meta.get("run_id"), "outputs": rows,
                "observed_at": time.time()}
    target = Path(run_dir) / "outputs.json"
    fd, temporary = tempfile.mkstemp(prefix=".outputs.", dir=str(Path(run_dir)))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(document, handle, ensure_ascii=False, sort_keys=True)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, target)
    finally:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(temporary)
    return document


def _fd_objects(pid, proc_root=Path("/proc")):
    """Bounded `{("socket" | "pipe", inode)}` a process holds; None when unreadable."""
    objects = set()
    try:
        entries = sorted((Path(proc_root) / str(pid) / "fd").iterdir(),
                         key=lambda entry: int(entry.name) if entry.name.isdigit() else 1 << 30)
    except OSError:
        return None
    if len(entries) > SSH_BRIDGE_MAX_FDS:
        return None
    for entry in entries:
        try:
            target = os.readlink(entry)
        except OSError:
            continue
        kind, separator, rest = target.partition(":[")
        if separator and kind in ("socket", "pipe") and rest.endswith("]"):
            try:
                objects.add((kind, int(rest[:-1])))
            except ValueError:
                continue
    return objects


def _socket_inodes(pid, proc_root=Path("/proc")):
    objects = _fd_objects(pid, proc_root)
    return None if objects is None else {inode for kind, inode in objects if kind == "socket"}


def _ssh_client_pids(proc_root=Path("/proc")):
    """Bounded PIDs of ssh processes, or None when procfs cannot be listed."""
    try:
        pids = sorted(int(entry.name) for entry in Path(proc_root).iterdir()
                      if entry.name.isdigit())[:SSH_BRIDGE_MAX_PROCESSES]
    except OSError:
        return None
    return [pid for pid in pids if _is_ssh_process(pid, proc_root)]


def _ssh_master_objects(ssh_pids, unix_listener_inodes, proc_root=Path("/proc")):
    """Pipes and sockets held by this user's ssh processes that own a Unix listener.

    ControlPersist forks the master off the first client, which keeps the master's
    TCP socket (direct) or the pipes to its ProxyCommand child while the master
    carries other sessions' channels over that one connection. Whatever shares
    one of these objects forms no bridge. An unreadable ssh of this user may be
    such a master, so it yields None: no bridge at all.
    """
    shared = set()
    for pid in ssh_pids:
        if _local_proc_stat(pid, proc_root) is None:
            continue
        objects = _fd_objects(pid, proc_root)
        if objects is None:
            if _local_proc_stat(pid, proc_root) is None:
                continue  # it ended
            return None
        if any(kind == "socket" and inode in unix_listener_inodes for kind, inode in objects):
            shared |= objects
    return shared


def _shares_master_objects(pid, master_objects, proc_root=Path("/proc")):
    objects = _fd_objects(pid, proc_root)
    return objects is None or bool(objects & master_objects)


def _unshared_socket_inodes(pid, unix_listener_inodes, master_objects, proc_root=Path("/proc")):
    """Socket inodes a process holds, or None when it holds a Unix listener or a master's object."""
    objects = _fd_objects(pid, proc_root)
    if objects is None or objects & master_objects:
        return None
    inodes = {inode for kind, inode in objects if kind == "socket"}
    return None if inodes & unix_listener_inodes else inodes


def _ssh_proxy_children(pid, proc_root=Path("/proc")):
    """Bounded direct-child PIDs of an ssh client: its ProxyCommand candidates.

    The kernel's children list only nominates; a candidate's own stat must still
    name this ssh as its parent before any of its sockets count.
    """
    path = os.path.join(os.fspath(proc_root), str(pid), "task", str(pid), "children")
    try:
        with open(path, "rb") as handle:
            tokens = handle.read(4096).split()
    except OSError:
        return []
    return [int(token) for token in tokens if token.isdigit()][:SSH_BRIDGE_MAX_PROXY_CHILDREN]


def _ssh_proxy_carrier(child, ssh_pid, owner, unix_listener_inodes, master_objects,
                       proc_root=Path("/proc")):
    """Return (start, socket inodes) when a ProxyCommand child carries this ssh's transport.

    With `ProxyCommand` the ssh client keeps only pipes and its direct child holds the
    TCP socket. The socket counts only when that child is this user's, names the same
    one session as the ssh, holds no Unix listener and nothing a master holds, and
    keeps its start time and parent across the read. An `ssh -W` (ProxyJump) child
    is read as its own client.
    """
    if _is_ssh_process(child, proc_root):
        return None
    before = _local_proc_stat(child, proc_root)
    if before is None or before[1] != ssh_pid:
        return None
    if _unique_session_owner(_local_identity_env(child, proc_root)) != owner:
        return None
    inodes = _unshared_socket_inodes(child, unix_listener_inodes, master_objects, proc_root)
    if inodes is None:
        return None
    if _local_proc_stat(child, proc_root) != before:
        return None
    return before[0], inodes


def _ssh_session_bridges_for_pid(pid, sockets, unix_listener_inodes,
                                 proc_root=Path("/proc"), master_objects=frozenset()):
    # The ssh test is the cheaper filter for the host's many other processes.
    # Identity is read afterwards and re-verified, with the ssh test, below.
    if not _is_ssh_process(pid, proc_root):
        return []
    before = _local_proc_identity(pid, proc_root)
    if before is None:
        return []
    owner = _unique_session_owner(_local_identity_env(pid, proc_root))
    if owner is None:
        return []
    inodes = _socket_inodes(pid, proc_root)
    if inodes is None or inodes & unix_listener_inodes:
        return []
    if master_objects and _shares_master_objects(pid, master_objects, proc_root):
        return []
    holders = [({"_pid": pid, "_proc_start": before}, inodes)]
    for child in _ssh_proxy_children(pid, proc_root):
        carrier = _ssh_proxy_carrier(child, pid, owner, unix_listener_inodes, master_objects,
                                     proc_root)
        if carrier is not None:
            holders.append(({"_pid": child, "_proc_start": carrier[0],
                             "_ssh_pid": pid, "_ssh_start": before}, carrier[1]))
    after = _local_proc_identity(pid, proc_root)
    if before != after or not _is_ssh_process(pid, proc_root):
        return []
    rows = []
    for holder, held in holders:
        for inode in sorted(held):
            connection = sockets.get(inode)
            if connection is None:
                continue
            rows.append({
                **holder,
                "_socket_inode": inode,
                "client_address": connection[0], "client_port": connection[1],
                "server_address": connection[2], "server_port": connection[3],
                "owner": dict(owner),
            })
    return rows


def _deduplicate_ssh_session_bridges(rows):
    """Keep one owner per tuple; a conflicting tuple is omitted, never truncated."""
    grouped = {}
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get("owner"), dict):
            continue
        key = (row.get("client_address"), row.get("client_port"),
               row.get("server_address"), row.get("server_port"))
        owner_key = (row["owner"].get("harness"), row["owner"].get("id"))
        grouped.setdefault(key, {})[owner_key] = row
    result = []
    for key in sorted(grouped, key=lambda item: tuple(map(str, item))):
        owners = grouped[key]
        if len(owners) != 1:
            continue
        row = next(iter(owners.values()))
        result.append({
            "client_address": row["client_address"],
            "client_port": row["client_port"],
            "server_address": row["server_address"],
            "server_port": row["server_port"],
            "owner": dict(row["owner"]),
        })
        if len(result) >= SSH_BRIDGE_MAX_CONNECTIONS:
            break
    return result


def collect_ssh_session_bridges(proc_root=Path("/proc")):
    """Collect transient exact session evidence for live direct SSH transports.

    The transport socket is the ssh client's own or, under `ProxyCommand`, its
    direct child's; either way the ssh client's session names the owner. An ssh
    sharing a pipe or socket with an ssh that owns a Unix listener (a ControlMaster,
    such as the one ControlPersist forks off its first client) forms none, nor does
    its ProxyCommand child.
    """
    sockets_before = _established_tcp_sockets(proc_root)
    unix_listeners_before = _unix_listener_inodes(proc_root)
    if not sockets_before or unix_listeners_before is None:
        return []
    ssh_pids = _ssh_client_pids(proc_root)
    masters_before = (None if ssh_pids is None
                      else _ssh_master_objects(ssh_pids, unix_listeners_before, proc_root))
    if masters_before is None:
        return []
    rows = []
    for pid in ssh_pids:
        rows.extend(_ssh_session_bridges_for_pid(
            pid, sockets_before, unix_listeners_before, proc_root, masters_before))
    if not rows:
        return []
    sockets_after = _established_tcp_sockets(proc_root)
    unix_listeners_after = _unix_listener_inodes(proc_root)
    if unix_listeners_after is None:
        return []
    # A master forked during the pass has a new PID: list the ssh processes again.
    ssh_after = _ssh_client_pids(proc_root)
    masters_after = (None if ssh_after is None
                     else _ssh_master_objects(ssh_after, unix_listeners_after, proc_root))
    if masters_after is None:
        return []
    stable = []
    for row in rows:
        pid = row.get("_pid")
        inode = row.get("_socket_inode")
        connection = (row.get("client_address"), row.get("client_port"),
                      row.get("server_address"), row.get("server_port"))
        if sockets_after.get(inode) != connection:
            continue
        ssh_pid = row.get("_ssh_pid", pid)
        ssh_start = row.get("_ssh_start", row.get("_proc_start"))
        if (_local_proc_identity(ssh_pid, proc_root) != ssh_start
                or not _is_ssh_process(ssh_pid, proc_root)):
            continue
        current_inodes = _unshared_socket_inodes(
            ssh_pid, unix_listeners_after, masters_after, proc_root)
        if current_inodes is None:
            continue
        if ssh_pid != pid:
            # A ProxyCommand child: the same process, still this ssh's child.
            if _local_proc_stat(pid, proc_root) != (row.get("_proc_start"), ssh_pid):
                continue
            current_inodes = _unshared_socket_inodes(
                pid, unix_listeners_after, masters_after, proc_root)
            if current_inodes is None:
                continue
        if inode not in current_inodes:
            continue
        stable.append(row)
    return _deduplicate_ssh_session_bridges(stable)


PROBE_SCRIPT = r"""
python3 - <<'PY'
import csv
import hashlib
import ipaddress
import io
import json
import os
import re
import socket
import subprocess
import sys
import time
import unicodedata
from pathlib import Path

# `probe_host` writes PROBE_INPUTS into this source; a direct run reads the environment.
PROBE_INPUTS = globals().get("PROBE_INPUTS", os.environ)
try:
    OWNER_CLAIMS = json.loads(PROBE_INPUTS.get("HEARTING_OWNER_CLAIMS_JSON", "[]"))
except (TypeError, ValueError):
    OWNER_CLAIMS = []
if not isinstance(OWNER_CLAIMS, list):
    OWNER_CLAIMS = []
# A probe-recorded claim (see BRIDGE_CLAIM_RECORDER) yields to one a person recorded.
PROBE_CLAIM_RECORDER = "probe-ssh-bridge"
try:
    SSH_SESSION_BRIDGE_ROWS = json.loads(
        PROBE_INPUTS.get("HEARTING_SSH_SESSION_BRIDGES_JSON", "[]"))
except (TypeError, ValueError):
    SSH_SESSION_BRIDGE_ROWS = []
if (not isinstance(SSH_SESSION_BRIDGE_ROWS, list)
        or len(SSH_SESSION_BRIDGE_ROWS) > 256):
    SSH_SESSION_BRIDGE_ROWS = []


def smi(query):
    try:
        result = subprocess.run(
            ["nvidia-smi", query, "--format=csv,noheader,nounits"],
            text=True, capture_output=True, timeout=5.0,
        )
    except subprocess.TimeoutExpired:
        return None, "nvidia-smi timed out after 5s"
    except OSError as exc:
        return None, str(exc)
    if result.returncode:
        detail = (result.stderr or result.stdout or "nvidia-smi failed").strip()[:160]
        return None, detail or "nvidia-smi failed"
    return list(csv.reader(io.StringIO(result.stdout))), None


def integer(value):
    value = str(value or "").strip()
    if not value or value.lower() in {"n/a", "[n/a]", "not supported"}:
        return None
    try:
        return int(float(value.split()[0]))
    except (ValueError, IndexError):
        return None


def normalized_ip(value):
    try:
        parsed = ipaddress.ip_address(str(value).split("%", 1)[0])
    except ValueError:
        return None
    if isinstance(parsed, ipaddress.IPv6Address) and parsed.ipv4_mapped:
        parsed = parsed.ipv4_mapped
    return parsed.compressed


def normalized_ssh_connection(values):
    if isinstance(values, str):
        values = values.split()
    if not isinstance(values, (list, tuple)) or len(values) != 4:
        return None
    client_address = normalized_ip(values[0])
    server_address = normalized_ip(values[2])

    def port(value):
        if isinstance(value, bool):
            return None
        if isinstance(value, int):
            return value
        if isinstance(value, str) and value.isdigit():
            try:
                return int(value)
            except ValueError:
                return None
        return None

    client_port = port(values[1])
    server_port = port(values[3])
    if (client_address is None or server_address is None
            or client_port is None or server_port is None
            or not 0 < client_port <= 65535 or not 0 < server_port <= 65535):
        return None
    return client_address, client_port, server_address, server_port


def load_ssh_session_bridges(rows):
    bridges = {}
    if not isinstance(rows, list) or len(rows) > 256:
        return bridges
    for row in rows:
        if not isinstance(row, dict):
            continue
        key = normalized_ssh_connection((
            row.get("client_address"), row.get("client_port"),
            row.get("server_address"), row.get("server_port"),
        ))
        owner = row.get("owner")
        if key is None or not isinstance(owner, dict) or owner.get("kind") != "session":
            continue
        harness = owner.get("harness")
        session_id = owner.get("id")
        if (harness not in {"claude", "codex", "opencode"}
                or not isinstance(session_id, str) or not session_id
                or len(session_id) > 256 or session_id != session_id.strip()
                or any(ord(char) < 32 or ord(char) == 127 for char in session_id)):
            continue
        bridges.setdefault(key, {})[(harness, session_id)] = {
            "kind": "session", "harness": harness, "id": session_id,
        }
    return bridges


SSH_SESSION_BRIDGES = load_ssh_session_bridges(SSH_SESSION_BRIDGE_ROWS)


def ssh_connection_owners(value):
    key = normalized_ssh_connection(value)
    if key is None:
        return []
    return list(SSH_SESSION_BRIDGES.get(key, {}).values())


def proc_stat(pid):
    try:
        raw = Path("/proc") / str(pid) / "stat"
        text = raw.read_text(encoding="utf-8", errors="replace")
        rest = text[text.rfind(")") + 2:].split()
        return {"ppid": int(rest[1]), "pgid": int(rest[2]), "sid": int(rest[3]),
                "start": int(rest[19]), "state": rest[0]}
    except (OSError, ValueError, IndexError):
        return None


def proc_cmdline_sha256(pid):
    try:
        raw = (Path("/proc") / str(pid) / "cmdline").read_bytes()
    except OSError:
        return None
    return hashlib.sha256(raw).hexdigest()


def process_command_hash(pid, expected_start):
    # Full-cmdline sha256 across one same-EUID, stable pid/start observation.
    # Keep the existing structured identity evidence; instability yields None.
    before = proc_stat(pid)
    if (before is None or before["start"] != expected_start or not same_euid(pid)):
        return None
    digest = proc_cmdline_sha256(pid)
    after = proc_stat(pid)
    if (after is None or after["start"] != expected_start or not same_euid(pid)):
        return None
    return digest


def cpu_sample(cpu_count=None):
    def read():
        rows = {}
        try:
            lines = Path("/proc/stat").read_text().splitlines()
        except (OSError, ValueError, IndexError):
            return None
        for line in lines:
            fields = line.split()
            if not fields:
                continue
            label = fields[0]
            if label != "cpu" and not (label.startswith("cpu") and label[3:].isdigit()):
                continue
            try:
                values = [int(value) for value in fields[1:]]
            except ValueError:
                continue
            if len(values) < 4:
                continue
            idle = values[3] + (values[4] if len(values) > 4 else 0)
            rows[label] = (sum(values), idle)
        return rows or None

    def utilization(before, after):
        if before is None or after is None:
            return None
        total = after[0] - before[0]
        idle = after[1] - before[1]
        if total <= 0:
            return None
        return max(0, min(100, int(round(100.0 * (total - idle) / total))))

    before = read()
    if before is None:
        return None, None
    time.sleep(0.10)
    after = read()
    if after is None:
        return None, None

    aggregate = utilization(before.get("cpu"), after.get("cpu"))
    if isinstance(cpu_count, int) and not isinstance(cpu_count, bool) and cpu_count > 0:
        labels = ["cpu%d" % index for index in range(cpu_count)]
    else:
        labels = sorted(
            (label for label in set(before) | set(after)
             if label.startswith("cpu") and label[3:].isdigit()),
            key=lambda label: int(label[3:]),
        )
    threads = [utilization(before.get(label), after.get(label)) for label in labels]
    return aggregate, (threads or None)


def memory_sample():
    # Missing inputs remain unknown instead of becoming zero.
    values = {}
    try:
        for line in Path("/proc/meminfo").read_text().splitlines():
            key, separator, remainder = line.partition(":")
            if not separator:
                continue
            fields = remainder.split()
            if fields:
                try:
                    values[key] = int(fields[0])
                except ValueError:
                    continue
    except OSError:
        values = {}

    total = values.get("MemTotal")
    available = values.get("MemAvailable")
    if available is None and total is not None:
        fallback = ("MemFree", "Buffers", "Cached", "SReclaimable")
        if all(key in values for key in fallback):
            available = sum(values[key] for key in fallback)
    swap_total = values.get("SwapTotal")
    swap_free = values.get("SwapFree")

    def mib(value):
        return max(0, value) // 1024 if isinstance(value, int) else None

    return {
        "memory_total_mib": mib(total),
        "memory_used_mib": mib(max(0, total - available)
                               if total is not None and available is not None else None),
        "swap_total_mib": mib(swap_total),
        "swap_used_mib": mib(max(0, swap_total - swap_free)
                             if swap_total is not None and swap_free is not None else None),
    }


def same_euid(pid):
    try:
        for line in (Path("/proc") / str(pid) / "status").read_text().splitlines():
            if line.startswith("Uid:"):
                fields = line.split()
                return len(fields) >= 3 and int(fields[2]) == os.geteuid()
    except (OSError, ValueError):
        pass
    return False


COMMAND_BYTES_MAX = 4096
COMMAND_ARGV_MAX = 32
COMMAND_CELLS_MAX = COMMAND_BYTES_MAX


def command_text(values, cells_max=COMMAND_CELLS_MAX):
    # Retain the byte-bounded source; Fleet owns terminal-width clipping.
    words = []
    for raw in list(values)[:COMMAND_ARGV_MAX]:
        if isinstance(raw, bytes):
            text = raw.decode("utf-8", errors="replace")
        else:
            text = str(raw or "")
        text = "".join(" " if unicodedata.category(char).startswith("C") else char
                       for char in text)
        text = " ".join(text.split())
        if text:
            words.append(text)
    joined = " ".join(words)
    out = []
    cells = 0
    for char in joined:
        width = (0 if unicodedata.combining(char) else
                 2 if unicodedata.east_asian_width(char) in {"W", "F"} else 1)
        if cells + width > cells_max:
            break
        out.append(char)
        cells += width
    return "".join(out) or None


def process_command(pid, expected_start, process_name):
    # Read cmdline only across one same-EUID, stable pid/start observation.
    fallback = command_text([process_name])
    before = proc_stat(pid)
    if (before is None or before["start"] != expected_start or not same_euid(pid)):
        return fallback
    try:
        with (Path("/proc") / str(pid) / "cmdline").open("rb") as handle:
            raw = handle.read(COMMAND_BYTES_MAX + 1)[:COMMAND_BYTES_MAX]
    except OSError:
        return fallback
    after = proc_stat(pid)
    if (after is None or after["start"] != expected_start or not same_euid(pid)):
        return fallback
    return command_text(raw.split(b"\0")) or fallback


CWD_BYTES_MAX = 4096


def process_cwd(pid, expected_start):
    # F-104: cwd only places a card; it is never ownership evidence.
    before = proc_stat(pid)
    if (before is None or before["start"] != expected_start or not same_euid(pid)):
        return None
    try:
        target = os.readlink("/proc/%d/cwd" % pid)
    except OSError:
        return None
    after = proc_stat(pid)
    if after is None or after["start"] != expected_start or not same_euid(pid):
        return None
    if target.endswith(" (deleted)"):
        target = target[:-len(" (deleted)")]
    if (not target.startswith("/") or len(target.encode("utf-8", "replace")) > CWD_BYTES_MAX
            or any(ord(char) < 32 or ord(char) == 127 for char in target)):
        return None
    return target


def process_elapsed_s(start_ticks, uptime):
    # Host-local: uptime and clock ticks come from the same machine as the process.
    try:
        hz = os.sysconf("SC_CLK_TCK")
        return max(0, int(uptime - start_ticks / hz))
    except (OSError, TypeError, ValueError, ZeroDivisionError):
        return None


def host_uptime_s():
    try:
        return float(Path("/proc/uptime").read_text().split()[0])
    except (OSError, ValueError, IndexError):
        return None


# Every adapter-declared session alias (harness-capabilities.json `session_identity.env`),
# the legacy names included: the same list the local ssh bridge reads.
PROBE_SESSION_ENV_KEYS = (
    ("CLAUDE_CODE_SESSION_ID", "claude"), ("CLAUDE_SESSION_ID", "claude"),
    ("CODEX_THREAD_ID", "codex"), ("CODEX_SESSION_ID", "codex"),
    ("OPENCODE_SESSION_ID", "opencode"),
)
ENV_KEYS = {
    "AGENT_DISPATCH_ATTEMPT_ID", "AGENT_DISPATCH_SELF_SLUG",
    "HEARTING_COMPUTE_RUN_ID", "HEARTING_RESOURCE_RUN_ID", "HEARTING_COMPUTE_HOST",
    "SSH_CONNECTION", "CUDA_VISIBLE_DEVICES", "CUDA_DEVICE_ORDER",
} | {key for key, _harness in PROBE_SESSION_ENV_KEYS}


def identity_env(pid):
    values = {}
    try:
        with (Path("/proc") / str(pid) / "environ").open("rb") as handle:
            raw = handle.read(1024 * 1024)
    except OSError:
        return values
    for item in raw.split(b"\0"):
        key, sep, value = item.partition(b"=")
        if not sep:
            continue
        decoded_key = key.decode("utf-8", errors="ignore")
        if decoded_key in ENV_KEYS:
            values[decoded_key] = value.decode("utf-8", errors="replace")[:256]
    return values


def harness_process(pid):
    names = {"claude": "claude", "codex": "codex", "opencode": "opencode"}
    try:
        comm = (Path("/proc") / str(pid) / "comm").read_text().strip().lower()
    except OSError:
        comm = ""
    if comm in names:
        return names[comm]
    try:
        with (Path("/proc") / str(pid) / "cmdline").open("rb") as handle:
            argv0 = handle.read(4096).split(b"\0", 1)[0]
        base = os.path.basename(argv0.decode("utf-8", errors="ignore")).lower()
    except OSError:
        base = ""
    return names.get(base)


def safe_label(value, fallback):
    text = str(value or fallback)
    return "".join(c if c.isalnum() or c in "._-" else "-" for c in text)[:64]


def process_owner(pid, expected_start):
    candidates = {"job": [], "run": [], "session": [], "harness": []}
    claimed_sessions = []
    probe_claimed_sessions = []
    bridge_sessions = []
    seen = set()
    current = pid
    depth = 0
    gpu_pgid = None
    run_boundary = False
    while current > 0 and current not in seen and depth < 128:
        seen.add(current)
        stat = proc_stat(current)
        if stat is None or not same_euid(current):
            break
        if gpu_pgid is None and not run_boundary:
            gpu_pgid = stat.get("pgid")
        elif run_boundary and (gpu_pgid is None or stat.get("pgid") != gpu_pgid):
            # The run root may be an exact claim target, but its outer shell or
            # tmux server belongs to a different process group and is not evidence.
            break

        env = identity_env(current) if not run_boundary else {}
        attempt = env.get("AGENT_DISPATCH_ATTEMPT_ID")
        if attempt:
            slug = safe_label(env.get("AGENT_DISPATCH_SELF_SLUG"), attempt[:12])
            candidates["job"].append({
                "kind": "job", "id": attempt, "label": "job:" + slug,
                "harness": None, "evidence_pid": current,
                "evidence_start": stat["start"], "ancestry_depth": depth,
                "source": "environment+ancestry",
            })
        run_id = (env.get("HEARTING_COMPUTE_RUN_ID")
                  or env.get("HEARTING_RESOURCE_RUN_ID"))
        if run_id:
            candidates["run"].append({
                "kind": "run", "id": run_id,
                "label": "run:" + safe_label(run_id, "run"), "harness": None,
                "evidence_pid": current, "evidence_start": stat["start"],
                "ancestry_depth": depth, "source": "environment+ancestry",
            })
        if not run_boundary:
            sessions = []
            for key, harness in PROBE_SESSION_ENV_KEYS:
                sid = env.get(key)
                if sid:
                    sessions.append((harness, sid))
            for harness, sid in set(sessions):
                candidates["session"].append({
                    "kind": "session", "id": sid,
                    "label": "%s:%s" % (harness, safe_label(sid[:8], "session")),
                    "harness": harness, "evidence_pid": current,
                    "evidence_start": stat["start"], "ancestry_depth": depth,
                    "source": "environment+ancestry",
                })
            for bridge_owner in ssh_connection_owners(env.get("SSH_CONNECTION")):
                harness = bridge_owner["harness"]
                sid = bridge_owner["id"]
                bridge_sessions.append({
                    "kind": "session", "id": sid,
                    "label": "%s:%s" % (harness, safe_label(sid[:8], "session")),
                    "harness": harness, "evidence_pid": current,
                    "evidence_start": stat["start"], "ancestry_depth": depth,
                    "source": "ssh-connection+ancestry",
                })
        for claim in OWNER_CLAIMS:
            if not isinstance(claim, dict):
                continue
            owner = claim.get("owner")
            if (claim.get("root_pid") != current or claim.get("root_start") != stat["start"]
                    or not isinstance(owner, dict) or owner.get("kind") != "session"):
                continue
            expected_hash = claim.get("root_cmdline_sha256")
            if (not isinstance(expected_hash, str)
                    or proc_cmdline_sha256(current) != expected_hash):
                continue
            harness = owner.get("harness")
            sid = owner.get("id")
            if harness not in {"claude", "codex", "opencode"} or not isinstance(sid, str) or not sid:
                continue
            (probe_claimed_sessions if claim.get("recorded_by") == PROBE_CLAIM_RECORDER
             else claimed_sessions).append({
                "kind": "session", "id": sid,
                "label": "%s:%s" % (harness, safe_label(sid[:8], "session")),
                "harness": harness, "evidence_pid": current,
                "evidence_start": stat["start"], "ancestry_depth": depth,
                "source": "persistent-claim+ancestry",
            })
        if not run_boundary:
            harness = harness_process(current)
            if harness:
                candidates["harness"].append({
                    "kind": "harness", "id": "%s:%s" % (current, stat["start"]),
                    "label": "%s:pid%s" % (harness, current), "harness": harness,
                    "evidence_pid": current, "evidence_start": stat["start"],
                    "ancestry_depth": depth, "source": "process-ancestry",
                })
        verified = proc_stat(current)
        if verified is None or verified["start"] != stat["start"]:
            return None, "ancestor-reused-or-gone", None
        # After the run boundary, ambient identities stay fenced, but an exact
        # claim may connect the run's own pgid leader to descendants. The first
        # ancestor in another pgid ends that claim walk as well.
        if run_id:
            run_boundary = True
        current = stat["ppid"]
        depth += 1

    final_stat = proc_stat(pid)
    if final_stat is None or final_stat["start"] != expected_start:
        return None, "pid-reused-or-gone", None
    # A session the process lineage names itself comes first; a live ssh bridge
    # only fills the gap where no ancestor names one (a remote process inherits
    # the transport's SSH_CONNECTION, not the local session that opened it).
    if not candidates["session"]:
        candidates["session"] = bridge_sessions
    # A claim binds an exact live root process to its current session.  Its
    # inherited launch environment may still name the previous session after
    # a handoff; only matching claims supersede that ambient evidence.  Keep
    # all matching claims so conflicting owners remain ambiguous.  A claim a
    # person recorded (a handover) comes before one a probe recorded from a bridge.
    claimed_sessions = claimed_sessions or probe_claimed_sessions
    if claimed_sessions:
        if len({(claim["harness"], claim["id"]) for claim in claimed_sessions}) > 1:
            return None, "ambiguous-session", None
        candidates["session"] = claimed_sessions
    exact_sessions = {}
    for candidate in candidates["session"]:
        harness, sid = candidate.get("harness"), candidate.get("id")
        if harness not in {"claude", "codex", "opencode"} or not isinstance(sid, str) or not sid:
            continue
        key = (harness, sid)
        prior = exact_sessions.get(key)
        if prior is None or candidate["ancestry_depth"] < prior["ancestry_depth"]:
            exact_sessions[key] = candidate
    session_owner = (next(iter(exact_sessions.values()))
                     if len(exact_sessions) == 1 else None)
    for kind in ("job", "run", "session", "harness"):
        if not candidates[kind]:
            continue
        nearest = min(candidate["ancestry_depth"] for candidate in candidates[kind])
        unique = {}
        for candidate in candidates[kind]:
            if candidate["ancestry_depth"] != nearest:
                continue
            unique.setdefault((candidate["kind"], candidate.get("harness"),
                               candidate["id"]), candidate)
        if len(unique) == 1:
            return next(iter(unique.values())), None, session_owner
        if len(unique) > 1:
            return None, "ambiguous-" + kind, session_owner
    return None, "no-exact-owner", session_owner


BRIDGE_CLAIMS = {}
BRIDGE_CLAIMS_MAX = 64


def channel_login_shell(pid, expected_start):
    # sshd starts each channel under the account's login shell as its session
    # leader. That shell ends with the connection, so it never stands for the work.
    try:
        import pwd
        shell = pwd.getpwuid(os.geteuid()).pw_shell
    except (ImportError, KeyError):
        return False
    if not isinstance(shell, str) or not shell.startswith("/"):
        return False
    try:
        target = os.readlink(Path("/proc") / str(pid) / "exe")
    except OSError:
        return False
    if target.endswith(" (deleted)"):
        target = target[:-len(" (deleted)")]
    after = proc_stat(pid)
    return (after is not None and after["start"] == expected_start
            and os.path.realpath(shell) == target)


def sshd_process(pid):
    try:
        comm = (Path("/proc") / str(pid) / "comm").read_text(
            encoding="utf-8", errors="replace").strip()
    except OSError:
        return False
    return comm in {"sshd", "sshd-session"}


def under_live_connection(root_pid, root_start, root_ppid, connection):
    # SSH_CONNECTION is inherited at launch and outlives its connection, so a
    # four-tuple a new connection reuses (or a tmux window another connection's
    # session created) would name the wrong session. Only a live sshd holds its
    # four-tuple: require one above the root that started before it, whose
    # channel process (its child on this lineage) carries the same four-tuple.
    child, current, seen = root_pid, root_ppid, {root_pid}
    while current > 1 and current not in seen and len(seen) < 128:
        seen.add(current)
        stat = proc_stat(current)
        if stat is None:
            return False
        if sshd_process(current):
            channel = normalized_ssh_connection(identity_env(child).get("SSH_CONNECTION"))
            after = proc_stat(current)
            return (channel == connection and stat["start"] < root_start
                    and after is not None and after["start"] == stat["start"])
        child, current = current, stat["ppid"]
    return False


def bridge_claim(pid, expected_start, owner, session_owner):
    # The exact root a live ssh bridge alone attributes, kept as a persistent claim
    # so the session survives the connection. Only a process that carries the
    # bridged SSH_CONNECTION itself qualifies; the root is its topmost same-EUID
    # ancestor in the same process session with that connection and no other
    # identity, the channel's login shell excluded, and it must still run under
    # that connection's live sshd. Anything less exact is None.
    if (not isinstance(owner, dict) or not isinstance(session_owner, dict)
            or owner.get("kind") != "session"
            or owner.get("source") != "ssh-connection+ancestry"
            or owner.get("evidence_pid") != pid or owner.get("ancestry_depth") != 0
            or (session_owner.get("harness"), session_owner.get("id"))
            != (owner.get("harness"), owner.get("id"))):
        return None
    chain = []
    connection = sid = None
    current = pid
    seen = set()
    while current > 0 and current not in seen and len(seen) < 128:
        seen.add(current)
        stat = proc_stat(current)
        if stat is None or not same_euid(current) or harness_process(current):
            break
        env = identity_env(current)
        here = normalized_ssh_connection(env.get("SSH_CONNECTION"))
        if not chain:
            owners = ssh_connection_owners(env.get("SSH_CONNECTION"))
            if (stat["start"] != expected_start or here is None
                    or [(item["harness"], item["id"]) for item in owners]
                    != [(owner["harness"], owner["id"])]):
                return None
            connection, sid = here, stat.get("sid")
        elif here != connection or stat.get("sid") != sid:
            break
        if (env.get("AGENT_DISPATCH_ATTEMPT_ID") or env.get("HEARTING_COMPUTE_RUN_ID")
                or env.get("HEARTING_RESOURCE_RUN_ID")
                or any(env.get(key) for key, _harness in PROBE_SESSION_ENV_KEYS)):
            return None
        chain.append((current, stat["start"], stat["ppid"]))
        current = stat["ppid"]
    if not chain:
        return None
    if (len(chain) > 1 and sid is not None and chain[-1][0] == sid
            and channel_login_shell(*chain[-1][:2])):
        chain.pop()
    root_pid, root_start, root_ppid = chain[-1]
    if not under_live_connection(root_pid, root_start, root_ppid, connection):
        return None
    digest = process_command_hash(root_pid, root_start)
    if digest is None:
        return None
    return {"root_pid": root_pid, "root_start": root_start, "root_cmdline_sha256": digest,
            "owner": {"kind": "session", "harness": owner["harness"], "id": owner["id"]}}


def record_bridge_claim(pid, expected_start, owner, session_owner):
    if len(BRIDGE_CLAIMS) >= BRIDGE_CLAIMS_MAX:
        return
    claim = bridge_claim(pid, expected_start, owner, session_owner)
    if claim is None:
        return
    key = (claim["root_pid"], claim["root_start"])
    if key in BRIDGE_CLAIMS and BRIDGE_CLAIMS[key] != claim:
        BRIDGE_CLAIMS[key] = None  # one root, two owners: claim neither
    else:
        BRIDGE_CLAIMS.setdefault(key, claim)


# The GPUs' memory from the CUDA driver library, which goes on working when nvidia-smi does not. Opening a
# card takes memory on it for a moment, so this is asked only for a run about to start, never by a passing
# look. A second opening, on a card that may be idle, says how much of the first was this look's own.
CUDA_MEMORY = r'''
import ctypes, json
cuda = ctypes.CDLL("libcuda.so.1")
count, rows = ctypes.c_int(), []
assert cuda.cuInit(0) == 0 and cuda.cuDeviceGetCount(ctypes.byref(count)) == 0
def opened(device):
    context, free, total = ctypes.c_void_p(), ctypes.c_size_t(), ctypes.c_size_t()
    code = cuda.cuCtxCreate_v2(ctypes.byref(context), 0, device)
    if not code:
        code = cuda.cuMemGetInfo_v2(ctypes.byref(free), ctypes.byref(total))
    return context, code, (total.value - free.value) >> 20
for index in range(count.value):
    device, total, raw = ctypes.c_int(), ctypes.c_size_t(), (ctypes.c_ubyte * 16)()
    assert cuda.cuDeviceGet(ctypes.byref(device), index) == 0
    assert cuda.cuDeviceTotalMem_v2(ctypes.byref(total), device) == 0
    assert cuda.cuDeviceGetUuid_v2(raw, device) == 0
    first, code, used = opened(device)
    if code == 2:
        used = total.value >> 20                     # no room left even to open it
    elif code:
        used = None
    elif used < 2048:
        second, code, both = opened(device)
        if not code:
            used = max(0, 2 * used - both)
        if second:
            cuda.cuCtxDestroy_v2(second)
    if first:
        cuda.cuCtxDestroy_v2(first)
    text = bytes(raw).hex()
    rows.append({"index": index, "used": used, "total": total.value >> 20, "uuid": "GPU-" + "-".join(
        (text[:8], text[8:12], text[12:16], text[16:20], text[20:]))})
print(json.dumps(rows))
'''


def read_cuda_memory(gpus):
    # All or none: the cards take CUDA's PCI order, which is nvidia-smi's, and a card CUDA does not see
    # would shift the numbers of the others.
    try:
        looked = subprocess.run([sys.executable or "python3", "-c", CUDA_MEMORY], text=True, capture_output=True, timeout=8.0,
                                env={**{k: v for k, v in os.environ.items() if k != "CUDA_VISIBLE_DEVICES"},
                                     "CUDA_DEVICE_ORDER": "PCI_BUS_ID"})
        rows = {row["uuid"]: row for row in json.loads(looked.stdout)} if not looked.returncode else {}
    except (OSError, ValueError, KeyError, TypeError, subprocess.TimeoutExpired):
        return False
    if not gpus or set(rows) != {gpu["uuid"] for gpu in gpus} or any(row["used"] is None for row in rows.values()):
        return False
    for gpu in gpus:
        row = rows[gpu["uuid"]]
        gpu.update(index=row["index"], memory_total_mib=row["total"], memory_used_mib=row["used"], memory_source="cuda")
        del gpu["observation_source"], gpu["index_basis"]
    return True


def gpu_failure_status(error, running_count):
    # The error proves mismatch, not how it happened.
    mismatch = "driver/library version mismatch" in str(error).lower()
    library = re.search(r"NVML library version:\s*([0-9]+(?:\.[0-9]+)+)", str(error))
    library = library.group(1) if library else None
    try:
        version = Path("/proc/driver/nvidia/version").read_text()
    except OSError:
        version = ""
    module = re.search(r"NVRM version:.*?\s([0-9]+(?:\.[0-9]+)+)(?:\s|$)", version)
    module = module.group(1) if module else None
    summary = "GPU 상태 확인 불가"
    if mismatch:
        summary += " · 드라이버 불일치"
        summary += "(라이브러리 %s / 모듈 %s)" % (library or "모름", module or "모름")
    summary += " · 실행 중 %d개 확인" % running_count
    return {"code": "nvml-driver-mismatch" if mismatch else "gpu-observation-unavailable",
            "library_version": library, "module_version": module,
            "running_count": running_count, "summary": summary}


def gpu_proc_fallback():
    # Device metadata and open descriptors survive NVML/library failure. A mask
    # alone is not activity; CUDA opens other devices while using its selection.
    devices = {}
    for path in Path("/proc/driver/nvidia/gpus").glob("*/information"):
        try:
            fields = dict(line.split(":", 1) for line in path.read_text().splitlines() if ":" in line)
            index = int(fields["Device Minor"].strip())
        except (OSError, ValueError, KeyError):
            continue
        if index < 0:
            continue
        devices[index] = {"index": index, "uuid": fields.get("GPU UUID", "").strip() or None,
                          "name": fields.get("Model", "").strip() or None,
                          "pci_bus_id": fields.get("Bus Location", path.parent.name).strip()}
    for path in Path("/dev").glob("nvidia[0-9]*"):
        match = re.fullmatch(r"nvidia([0-9]+)", path.name)
        if match:
            index = int(match.group(1))
            devices.setdefault(index, {"index": index, "uuid": None, "name": None})
    for gpu in devices.values():
        gpu.update({"utilization_gpu_pct": None, "memory_total_mib": None,
                    "memory_used_mib": None, "processes": [], "observation_source": "proc-device"})
    # nvidia-smi numbers the cards by PCI address; a minor can run the other way, so it is used only where
    # an address is not known.
    pci_order = []
    if all(re.fullmatch(r"[0-9a-fA-F]{4}:[0-9a-fA-F]{2}:[0-9a-fA-F]{2}\.[0-7]", gpu.get("pci_bus_id") or "")
           for gpu in devices.values()) and len({gpu["pci_bus_id"].lower() for gpu in devices.values()}) == len(devices):
        pci_order = sorted(devices, key=lambda i: devices[i]["pci_bus_id"].lower())
    processes = {}
    uptime = host_uptime_s()
    detail = None
    try:
        paths = Path("/proc").iterdir()
        for position, path in enumerate(paths):
            if position >= 8192:
                detail = "proc scan limit reached"
                break
            if not path.name.isdigit():
                continue
            pid = int(path.name)
            before = proc_stat(pid)
            if before is None or before.get("state") in {"Z", "X"} or not same_euid(pid):
                continue
            opened = set()
            try:
                for count, fd in enumerate((path / "fd").iterdir()):
                    if count >= 512:
                        detail = "descriptor scan limit reached"
                        break
                    try:
                        target = os.readlink(fd)
                    except OSError:
                        continue
                    match = re.fullmatch(r"/dev/nvidia([0-9]+)", target)
                    if match:
                        opened.add(int(match.group(1)))
            except OSError:
                continue
            if not opened:
                continue
            env = identity_env(pid)
            mask = env.get("CUDA_VISIBLE_DEVICES")
            mapped = set()
            try:
                with (path / "maps").open() as handle:
                    mappings = handle.read(1024 * 1024 + 1)
                if len(mappings) <= 1024 * 1024:
                    for line in mappings.splitlines():
                        match = re.search(r"\s/dev/nvidia([0-9]+)$", line)
                        if match and int(match.group(1)) in opened:
                            mapped.add(int(match.group(1)))
                else:
                    detail = "mapping scan limit reached"
            except OSError:
                pass
            ordinals = pci_order if env.get("CUDA_DEVICE_ORDER") == "PCI_BUS_ID" else []
            selected = set()
            if mask is not None:
                for value in mask.split(","):
                    value = value.strip()
                    index = None
                    if re.fullmatch(r"[0-9]+", value) and int(value) < len(ordinals):
                        index = ordinals[int(value)]
                    elif value.startswith("GPU-") and all(gpu.get("uuid") for gpu in devices.values()):
                        matches = [i for i, gpu in devices.items()
                                   if gpu["uuid"] and gpu["uuid"].startswith(value)]
                        if len(matches) == 1:
                            index = matches[0]
                    # CUDA ignores the suffix after an invalid identifier. UUID
                    # abbreviations must be unique on the host, not just open FDs.
                    if index is None:
                        break
                    if index in opened:
                        selected.add(index)
            # Default numeric CUDA ordinals need not equal device minors. Physical
            # memory mappings identify the actual device without guessing order.
            indexes = mapped or selected or opened
            owner, reason, session_owner = process_owner(pid, before["start"])
            process = {"pid": pid, "proc_start": before["start"], "gpu_uuid": None,
                       "process_name": None, "used_memory_mib": None,
                       "command": process_command(pid, before["start"], None),
                       "command_hash": process_command_hash(pid, before["start"]),
                       "cwd": process_cwd(pid, before["start"]), "pgid": before["pgid"],
                       "elapsed_s": process_elapsed_s(before["start"], uptime),
                       "owner": owner, "attribution_reason": reason,
                       "observation_source": ("proc-device-fd+maps" if mapped else
                                              "proc-device-fd+cuda-visible" if selected else "proc-device-fd"),
                       "gpu_placement": ("mapped-device-access" if mapped else
                                         "visible-device-access" if selected else "device-access-only"),
                       "opened_gpu_indexes": sorted(opened), "mapped_gpu_indexes": sorted(mapped),
                       "cuda_visible_devices": mask, "cuda_device_order": env.get("CUDA_DEVICE_ORDER")}
            if session_owner is not None:
                process["session_owner"] = session_owner
            after = proc_stat(pid)
            if (after is None or after["start"] != before["start"]
                    or after.get("state") in {"Z", "X"} or not same_euid(pid)
                    or identity_env(pid) != env):
                continue
            record_bridge_claim(pid, before["start"], owner, session_owner)
            run_id = (env.get("HEARTING_COMPUTE_RUN_ID")
                      or env.get("HEARTING_RESOURCE_RUN_ID"))
            processes[pid] = (process, indexes, run_id, before["ppid"])
    except OSError as exc:
        detail = str(exc)[:120]
    count = 0
    for pid, (process, indexes, run_id, parent) in processes.items():
        seen = {pid}
        represented = False
        for _ in range(128):
            if parent <= 0 or parent in seen:
                break
            seen.add(parent)
            ancestor = processes.get(parent)
            if run_id and ancestor and ancestor[2] == run_id and indexes <= ancestor[1]:
                represented = True
                break
            stat = proc_stat(parent)
            if stat is None:
                break
            parent = stat["ppid"]
        if represented:
            continue
        if process["gpu_placement"] != "device-access-only":
            count += 1
        for index in indexes:
            gpu = devices.setdefault(index, {"index": index, "uuid": None, "name": None,
                "utilization_gpu_pct": None, "memory_total_mib": None, "memory_used_mib": None,
                "processes": [], "observation_source": "proc-device"})
            gpu["processes"].append({**process, "gpu_uuid": gpu["uuid"]})
    number = {minor: at for at, minor in enumerate(pci_order)} if set(pci_order) == set(devices) else {}
    for minor, gpu in devices.items():
        gpu.update(index=number.get(minor, minor), index_basis="pci-order" if number else "device-minor")
        for process in gpu["processes"]:
            for key in ("opened_gpu_indexes", "mapped_gpu_indexes"):
                process[key] = sorted(number.get(one, one) for one in process[key])
    return sorted(devices.values(), key=lambda g: g["index"]), count, detail


cpu_count = os.cpu_count()
cpu_utilization, cpu_threads = cpu_sample(cpu_count)
if cpu_count is None and cpu_threads:
    cpu_count = len(cpu_threads)
payload = {
    "hostname": socket.gethostname(), "load": None,
    "cpu_count": cpu_count, "cpu_utilization_pct": cpu_utilization,
    "cpu_thread_utilization_pct": cpu_threads, "gpus": [],
    "unmatched_processes": [], "observed_at": time.time(),
}
payload.update(memory_sample())
try:
    payload["load"] = " ".join(Path("/proc/loadavg").read_text().split()[:3])
except OSError:
    pass

gpu_rows, gpu_error = smi("--query-gpu=index,uuid,name,utilization.gpu,memory.total,memory.used")
if gpu_rows is None:
    payload["gpus"], running_count, fallback_detail = gpu_proc_fallback()
    payload["gpu_error"] = gpu_error
    if fallback_detail:
        payload["process_error"] = fallback_detail
    payload["gpu_status"] = gpu_failure_status(gpu_error, running_count)
    if PROBE_INPUTS.get("HEARTING_GPU_MEMORY") == "1":
        payload["gpu_status"]["memory"] = "read" if read_cuda_memory(payload["gpus"]) else "unread"
        if payload["gpu_status"]["memory"] == "read":
            payload["gpu_status"]["error"] = payload.pop("gpu_error")    # the cards are observed after all
    # A host without NVIDIA devices or an installed query tool remains GPU-less.
    if not payload["gpus"] and isinstance(gpu_error, str) and "No such file or directory" in gpu_error:
        payload.pop("gpu_error", None)
        payload.pop("gpu_status", None)

by_uuid = {}
for row in gpu_rows or ():
    if len(row) != 6:
        continue
    index, uuid, name, util, total, used = (part.strip() for part in row)
    try:
        index = int(index)
    except ValueError:
        continue
    gpu = {
        "index": index, "uuid": uuid or None, "name": name or None,
        "utilization_gpu_pct": integer(util), "memory_total_mib": integer(total),
        "memory_used_mib": integer(used), "processes": [],
    }
    payload["gpus"].append(gpu)
    if uuid:
        by_uuid[uuid] = gpu

process_rows, process_error = (smi("--query-compute-apps=gpu_uuid,pid,process_name,used_gpu_memory")
                               if gpu_rows is not None else ([], None))
if process_rows is None:
    payload["process_error"] = process_error
else:
    uptime = host_uptime_s()
    for row in process_rows:
        if len(row) != 4:
            continue
        uuid, raw_pid, process_name, used = (part.strip() for part in row)
        try:
            pid = int(raw_pid)
        except ValueError:
            continue
        stat = proc_stat(pid)
        owner, reason, session_owner = (
            process_owner(pid, stat["start"])
            if stat is not None else (None, "process-unavailable", None)
        )
        process = {
            "gpu_uuid": uuid or None, "pid": pid,
            "proc_start": stat["start"] if stat is not None else None,
            "process_name": process_name or None, "used_memory_mib": integer(used),
            "command": process_command(pid, stat["start"], process_name)
            if stat is not None else command_text([process_name]),
            "command_hash": process_command_hash(pid, stat["start"])
            if stat is not None else None,
            "owner": owner, "attribution_reason": reason,
            "pgid": stat["pgid"] if stat is not None else None,
            "cwd": process_cwd(pid, stat["start"]) if stat is not None else None,
            "elapsed_s": process_elapsed_s(stat["start"], uptime)
            if stat is not None and uptime is not None else None,
        }
        if session_owner is not None:
            process["session_owner"] = session_owner
        if stat is not None:
            record_bridge_claim(pid, stat["start"], owner, session_owner)
        gpu = by_uuid.get(uuid)
        if gpu is None:
            payload["unmatched_processes"].append(process)
        else:
            gpu["processes"].append(process)
payload["gpus"].sort(key=lambda gpu: gpu["index"])
for gpu in payload["gpus"]:
    gpu["processes"].sort(
        key=lambda proc: (proc["used_memory_mib"] is None,
                          -(proc["used_memory_mib"] or 0), proc["pid"]))
bridge_claims = sorted((claim for claim in BRIDGE_CLAIMS.values() if claim is not None),
                       key=lambda claim: (claim["root_pid"], claim["root_start"]))
if bridge_claims:
    payload["ssh_bridge_claims"] = bridge_claims
print(json.dumps(payload, ensure_ascii=False, sort_keys=True))
PY
"""


BRIDGE_CLAIMS_MAX = 64
_SHA256_HEX = re.compile(r"[0-9a-f]{64}\Z")


def _bridge_claim_proposals(host_name, values, ssh_session_bridges):
    """Claims for the roots the probe attributed only through a bridge it was sent."""
    if not isinstance(values, list):
        return []
    owners = {(row["owner"].get("harness"), row["owner"].get("id"))
              for row in ssh_session_bridges or ()
              if isinstance(row, dict) and isinstance(row.get("owner"), dict)}
    claims = []
    for value in values[:BRIDGE_CLAIMS_MAX]:
        if not isinstance(value, dict) or not isinstance(value.get("owner"), dict):
            continue
        root_pid, root_start = value.get("root_pid"), value.get("root_start")
        digest = value.get("root_cmdline_sha256")
        harness, session_id = value["owner"].get("harness"), value["owner"].get("id")
        if (type(root_pid) is not int or root_pid <= 0
                or type(root_start) is not int or root_start < 0
                or not isinstance(digest, str) or not _SHA256_HEX.match(digest)
                or value["owner"].get("kind") != "session"
                or (harness, session_id) not in owners
                or harness not in CANONICAL_SESSION_KEY
                or _unique_session_owner({CANONICAL_SESSION_KEY[harness]: session_id}) is None):
            continue
        claims.append({
            "host": host_name, "root_pid": root_pid, "root_start": root_start,
            "root_cmdline_sha256": digest,
            "owner": {"kind": "session", "id": session_id, "harness": harness,
                      "label": "%s:%s" % (harness, session_id[:8])},
            "recorded_by": BRIDGE_CLAIM_RECORDER,
        })
    return claims


def probe_host(name, host, owner_claims=None, ssh_session_bridges=None, *, gpu_memory=False):
    """`gpu_memory`: a run is about to start here, so a GPU nvidia-smi cannot read is read through CUDA."""
    observed_at = datetime.datetime.now().timestamp()
    claims_json = json.dumps(list(owner_claims or ()), separators=(",", ":"))
    if ssh_session_bridges is None:
        ssh_session_bridges = collect_ssh_session_bridges()
    bridges_json = json.dumps(list(ssh_session_bridges)[:SSH_BRIDGE_MAX_CONNECTIONS],
                              separators=(",", ":"))
    import gpu_leases
    lease_source = gpu_leases.serialized_snapshot_source()
    lease_code = ("\ntry:\n    lease_api = {}\n    exec(%r, lease_api)\n"
                  "    payload['gpu_leases'] = lease_api['snapshot'](%r)\n"
                  "except Exception as exc:\n    payload['reservation_detail'] = str(exc)[:120]\n") % (
                      lease_source, str(gpu_leases.state_path()))
    ending = "print(json.dumps(payload, ensure_ascii=False, sort_keys=True))"
    before, after = PROBE_SCRIPT.rsplit(ending, 1)
    # Claims and bridges grow with the host's sessions. One environment string has
    # the same 131072-byte limit as one argument, so they travel in the source.
    opening = "python3 - <<'PY'\n"
    inputs = {"HEARTING_OWNER_CLAIMS_JSON": claims_json,
              "HEARTING_SSH_SESSION_BRIDGES_JSON": bridges_json,
              **({"HEARTING_GPU_MEMORY": "1"} if gpu_memory else {})}
    before = before.replace(opening, "%sPROBE_INPUTS = %r\n" % (opening, inputs), 1)
    script = before + lease_code + ending + after
    try:
        result = remote(host, "bash -s", timeout=GPU_PROBE_TIMEOUT, input=script)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {"host": name, "reachable": False, "detail": str(exc)[:120],
                "gpus": [], "observed_at": observed_at}
    if result.returncode != 0:
        detail = (result.stderr or result.stdout).strip().splitlines()
        return {"host": name, "reachable": False,
                "detail": (detail[-1][:120] if detail else "unreachable"),
                "gpus": [], "observed_at": observed_at}
    try:
        payload = json.loads(result.stdout.strip().splitlines()[-1])
    except (IndexError, TypeError, ValueError):
        return {"host": name, "reachable": False, "detail": "invalid probe output",
                "gpus": [], "observed_at": observed_at}
    if not isinstance(payload, dict) or not isinstance(payload.get("gpus"), list):
        return {"host": name, "reachable": False, "detail": "invalid probe payload",
                "gpus": [], "observed_at": observed_at}
    gpus = []
    for gpu in payload.get("gpus", []):
        if not isinstance(gpu, dict) or not isinstance(gpu.get("index"), int):
            continue
        gpu = dict(gpu)
        total, used = gpu.get("memory_total_mib"), gpu.get("memory_used_mib")
        gpu["total_mib"] = total
        gpu["used_mib"] = used
        gpu["free_mib"] = total - used if isinstance(total, int) and isinstance(used, int) else None
        if not isinstance(gpu.get("processes"), list):
            gpu["processes"] = []
        # Leases name NVML indexes. A device minor cannot establish that mapping;
        # preserve those known reservations at host level instead.
        gpu["reservations"] = ([lease for lease in payload.get("gpu_leases", [])
                               if str(gpu["index"]) in lease.get("gpus", [])]
                               if gpu.get("index_basis") != "device-minor" else [])
        gpus.append(gpu)
    row = {"host": name, "reachable": True,
           "hostname": payload.get("hostname"), "load": payload.get("load"),
           "cpu_count": payload.get("cpu_count"),
           "cpu_utilization_pct": payload.get("cpu_utilization_pct"),
           "cpu_thread_utilization_pct": payload.get("cpu_thread_utilization_pct"),
           "memory_total_mib": payload.get("memory_total_mib"),
           "memory_used_mib": payload.get("memory_used_mib"),
           "swap_total_mib": payload.get("swap_total_mib"),
           "swap_used_mib": payload.get("swap_used_mib"),
           "gpus": gpus, "observed_at": payload.get("observed_at") or observed_at,
           "unmatched_processes": payload.get("unmatched_processes") or []}
    if payload.get("reservation_detail"):
        row["reservation_detail"] = payload["reservation_detail"]
    if payload.get("gpu_error"):
        row["detail"] = str(payload["gpu_error"])[:120]
    if isinstance(payload.get("gpu_status"), dict):
        row["gpu_status"] = payload["gpu_status"]
        placed = {str(gpu["index"]) for gpu in gpus if gpu.get("index_basis") != "device-minor"}
        row["unplaced_gpu_reservations"] = [lease for lease in payload.get("gpu_leases") or []
                                            if not placed >= set(lease.get("gpus") or ["unknown"])]
    if payload.get("process_error"):
        row["process_detail"] = str(payload["process_error"])[:120]
    bridge_claims = _bridge_claim_proposals(name, payload.get("ssh_bridge_claims"),
                                            ssh_session_bridges)
    if bridge_claims:
        # Private to `_probe_selected`, which records and removes it.
        row["_ssh_bridge_claims"] = bridge_claims
    return row


def _probe_selected(selected, run_root=None):
    """Probe hosts concurrently while preserving the inventory's declared order."""
    if not selected:
        return []
    claims = _load_claims(run_root) if run_root is not None else []
    claims_by_host = {}
    for claim in claims:
        if isinstance(claim.get("host"), str):
            claims_by_host.setdefault(claim["host"], []).append(claim)
    ssh_session_bridges = collect_ssh_session_bridges()
    workers = min(8, len(selected))
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
        rows = list(pool.map(
            lambda item: probe_host(item[0], item[1], claims_by_host.get(item[0], ()),
                                    ssh_session_bridges),
            selected))
    # A root a live bridge alone attributed keeps its session as a claim once the
    # connection ends. A root that already holds a claim is never rewritten, and
    # a failed write leaves this observation as it is.
    known = {_claim_key(claim) for claim in claims}
    fresh = [claim for row in rows if isinstance(row, dict)
             for claim in row.pop("_ssh_bridge_claims", ())
             if _claim_key(claim) not in known]
    if run_root is not None and fresh:
        try:
            _record_bridge_claims(run_root, fresh)
        except (OSError, ValueError, TypeError):
            pass
    return rows


def _select(config, names):
    hosts = config["hosts"]
    if not names:
        return list(hosts.items())
    missing = [n for n in names if n not in hosts]
    if missing:
        raise ConfigError(f"unknown host(s): {', '.join(missing)}")
    return [(n, hosts[n]) for n in names]


def list_payload(hosts=(), *, static=False):
    """The ``list --json`` document; in-process readers share it with the CLI."""
    config = load_config()
    run_root = None if _namespace_self(config) else config["run_root"]
    selected = _select(config, list(hosts or ()))
    live_rows = ({row["host"]: row
                  for row in _probe_selected(selected, run_root)}
                 if not static else {})
    rows = []
    for name, host in selected:
        row = {"host": name, "ssh": host.get("ssh_host"),
               "port": host.get("ssh_port"), "conda": host.get("conda"),
               "note": host.get("note"), "self": is_self(host)}
        row.update(live_rows[name] if not static
                   else {"reachable": None, "gpus": []})
        rows.append(row)
    return config, rows


def cmd_list(args):
    config, rows = list_payload(args.hosts, static=args.static)
    if args.json:
        print(json.dumps({"run_root": str(config["run_root"]), "hosts": rows},
                         ensure_ascii=False, sort_keys=True))
        return 0
    print(f"run root: {config['run_root']}")
    for row in rows:
        if row.get("reachable") is False:
            print(f"  {row['host']:<10} unreachable  ({row.get('detail', '')})")
            continue
        if row.get("reachable") is None:
            here = "*" if row.get("self") else " "
            print(f" {here}{row['host']:<10} {row['ssh']}  {row.get('note') or ''}")
            continue
        summary = ", ".join(
            f"{g['index']}:{g['name'].replace('NVIDIA ', '')} "
            f"{g['used_mib'] / 1024:.1f}/{g['total_mib'] / 1024:.0f}G "
            f"{g.get('utilization_gpu_pct') if g.get('utilization_gpu_pct') is not None else '—'}%"
            for g in row["gpus"] if g.get("used_mib") is not None
            and g.get("total_mib") is not None)
        if row.get("gpu_status"):
            summary = _gpu_leases().gpu_status_text(row["gpu_status"])
        summary = summary or "no gpu"
        here = "*" if row.get("self") else " "
        cpu = row.get("cpu_utilization_pct")
        cpu_text = "%s%%" % cpu if isinstance(cpu, int) else "—"
        print(f" {here}{row['host']:<10} up   cpu {cpu_text:<4} "
              f"load {row.get('load', '?')}  | {summary}")
        import gpu_leases
        for gpu in row["gpus"]:
            for lease in gpu.get("reservations", []):
                print(f"    gpu{gpu['index']} reserved: {gpu_leases.description(lease)}")
            if not gpu.get("reservations"):
                for process in gpu.get("processes", []):
                    owner = process.get("session_owner") or process.get("owner")
                    print(f"    gpu{gpu['index']} in use: {gpu_leases.owner_label(owner)} · "
                          f"{process.get('command') or process.get('process_name') or 'GPU process'} · "
                          f"pid {process.get('pid', '?')}")
        if row.get("reservation_detail"):
            print(f"    reservations unknown: {row['reservation_detail']}")
        for lease in row.get("unplaced_gpu_reservations", []):
            print("    " + gpu_leases.ui_translator()("compute.reservation_unplaced",
                                                   lease=gpu_leases.description(lease)))
    return 0


def cmd_probe(args):
    config = load_config()
    run_root = None if _namespace_self(config) else config["run_root"]
    results = _probe_selected(_select(config, args.hosts), run_root)
    if args.json:
        print(json.dumps(results, ensure_ascii=False, sort_keys=True))
        # JSON is an observation receipt, not a payload verdict. Keep unavailable
        # samples explicit without making a successful resource bridge exit 1.
        for row in results:
            detail = row.get("detail") or row.get("process_detail")
            if not row["reachable"] or detail:
                summary = _gpu_leases().gpu_status_text(row.get("gpu_status"))
                if summary:
                    print(f"compute-hosts: {row['host']}: {summary}", file=sys.stderr)
                else:
                    print(f"compute-hosts: observation unavailable or partial for {row['host']}: "
                          f"{detail or 'unreachable'}", file=sys.stderr)
        return 0
    else:
        for row in results:
            state = "up" if row["reachable"] else f"down ({row.get('detail', '')})"
            print(f"{row['host']:<10} {state}")
            summary = _gpu_leases().gpu_status_text(row.get("gpu_status"))
            if summary:
                print("    " + summary)
            for gpu in row.get("gpus", []):
                if gpu.get("observation_source"):
                    t = _gpu_leases().ui_translator()
                    print("    " + t("compute.gpu_unobserved_named", index=gpu["index"],
                                      name=gpu.get("name") or t("compute.unknown")))
                    for process in gpu.get("processes", []):
                        print(f"      pid {process['pid']} · {process.get('command') or t('compute.device_access')}")
                    continue
                util = gpu.get("utilization_gpu_pct")
                print(f"    gpu{gpu['index']} {gpu['name']}: "
                      f"{gpu.get('used_mib')}/{gpu.get('total_mib')} MiB used, "
                      f"{util if util is not None else '—'}% util")
    return 0 if all(r["reachable"] for r in results) else 1


def cmd_self(args):
    """Measure this machine through the existing probe without loading inventory."""
    name = socket.gethostname() or "local"
    row = probe_host(name, {"ssh_host": LOCAL}, (), ())
    row["self"] = True
    if args.json:
        print(json.dumps({"hosts": [row]}, ensure_ascii=False, sort_keys=True))
        return 0
    state = "up" if row.get("reachable") else "down (%s)" % (row.get("detail") or "unavailable")
    print(f"{name}: {state}")
    if row.get("reachable"):
        print("  CPU %s%% · MEM %s/%s MiB" % (
            row.get("cpu_utilization_pct", "—"), row.get("memory_used_mib", "—"),
            row.get("memory_total_mib", "—")))
        gpus = row.get("gpus") or []
        if gpus:
            for gpu in gpus:
                print("  GPU %s %s · %s/%s MiB" % (
                    gpu.get("index", "?"), gpu.get("name") or "unknown",
                    gpu.get("memory_used_mib", "—"), gpu.get("memory_total_mib", "—")))
        else:
            print("  GPU unavailable" if row.get("detail") else "  no GPU")
    return 0


CLAIM_IDENTITY_SCRIPT = r"""
python3 - <<'PY'
import hashlib
import json
import os
from pathlib import Path

pid = int(os.environ["HEARTING_CLAIM_PID"])
root = Path("/proc") / str(pid)
try:
    text = (root / "stat").read_text(encoding="utf-8", errors="replace")
    rest = text[text.rfind(")") + 2:].split()
    start = int(rest[19])
    cmdline = (root / "cmdline").read_bytes()
    status = (root / "status").read_text(encoding="utf-8", errors="replace")
except (OSError, ValueError, IndexError) as exc:
    raise SystemExit("process unavailable: %s" % exc)
effective = None
for line in status.splitlines():
    if line.startswith("Uid:"):
        fields = line.split()
        effective = int(fields[2]) if len(fields) >= 3 else None
        break
if effective != os.geteuid():
    raise SystemExit("process belongs to another effective uid")
run_id, run_id_error = None, None
try:
    # Only this PID's environment; a parent's run is not this process's claim.
    raw = (root / "environ").read_bytes()
    for item in raw.split(b"\0"):
        key, separator, value = item.partition(b"=")
        if separator and key == b"HEARTING_COMPUTE_RUN_ID":
            run_id = value.decode("utf-8", errors="strict")
            break
except (OSError, UnicodeError) as exc:
    run_id_error = "process environment unreadable: %s" % type(exc).__name__
print(json.dumps({
    "pid": pid, "start": start,
    "cmdline_sha256": hashlib.sha256(cmdline).hexdigest(),
    "run_id": run_id, "run_id_error": run_id_error,
}, sort_keys=True))
PY
"""


def _replace_meta(meta_path, meta):
    """Swap a run's `meta.json` for `meta` whole; the caller holds the claim lock."""
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=meta_path.parent,
                                         prefix=".claim-", delete=False) as handle:
            temporary = Path(handle.name)
            os.fchmod(handle.fileno(), stat.S_IMODE(meta_path.stat().st_mode))
            json.dump(meta, handle, ensure_ascii=False, indent=1, sort_keys=True)
            handle.write("\n")
        os.replace(temporary, meta_path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def cmd_total_epochs(args):
    """Record how many epochs a running run will train; its watcher reads `meta.json` at every look.

    A wrong number is written again. An ended run is closed evidence (its `meta.json` is compared by
    hash), so it is left unchanged."""
    config = load_config()
    _refuse_namespace_self(config, "total-epochs")
    run_id = args.run_id
    if Path(run_id).name != run_id or run_id in {".", ".."}:
        raise ConfigError(f"not a run id: {run_id}")
    root = Path(config["run_root"])
    run_dir = root / run_id
    meta_path = run_dir / "meta.json"
    try:
        with (root / OWNER_CLAIMS_LOCK).open("a+", encoding="utf-8") as lock:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
            if run_dir.is_symlink() or meta_path.is_symlink():
                raise ConfigError(f"run {run_id}: the run folder or meta.json is a symbolic link")
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
            if not isinstance(meta, dict) or meta.get("run_id") != run_id:
                raise ConfigError(f"run {run_id}: meta.json is not this run's record")
            if (run_dir / "exit_code").exists() or _read_stop_reason(run_dir):
                raise ConfigError(f"run {run_id} has ended; its record is left unchanged")
            meta["total_epochs"] = args.total_epochs
            _replace_meta(meta_path, meta)
    except (OSError, ValueError) as exc:
        raise ConfigError(f"run {run_id}: meta.json cannot be read or replaced ({type(exc).__name__})") from exc
    print(f"{run_id}: total epochs {args.total_epochs}")
    return 0


def _epoch_count(text):
    value = int(text)
    if value < 1:
        raise argparse.ArgumentTypeError("give a whole number of 1 or more")
    return value


def _claim_run_recipient(run_root, identity, claim):
    """Move a live standalone run's notices, independently of its GPU claim."""
    run_id = identity.get("run_id")

    def unchanged(reason):
        return {"status": "unchanged", "run_id": run_id,
                "message": "run 알림 수신처를 옮기지 못함: " + reason}

    if identity.get("run_id_error"):
        return unchanged(identity["run_id_error"])
    if not run_id:
        return {"status": "unchanged", "run_id": run_id,
                "message": "등록 실행이 아니어서 옮길 알림 없음"}
    if (not isinstance(run_id, str) or len(run_id) > 255
            or Path(run_id).name != run_id or run_id in {".", ".."}
            or any(ord(char) < 32 or ord(char) == 127 for char in run_id)):
        return unchanged("유효하지 않은 run id")
    owner = claim["owner"]
    registered_worker = (bool(os.environ.get("AGENT_DISPATCH_ATTEMPT_ID"))
                         and os.environ.get("AGENT_DISPATCH_DEPTH") in {"1", "2"})
    if registered_worker:
        # A short-lived worker keeps its GPU label, but notices belong to its parent seat.
        owner = _launcher_session_owner()
        if owner is None:
            return unchanged("dispatch 작업자 세션으로는 알림을 옮기지 않음: 담당 부모 세션을 확인할 수 없음")
    # Explicit --harness/--session or the existing unambiguous launcher identity.
    # Never copy attempt-parent authority from the run's previous recipient.
    verified = _unique_session_owner({CANONICAL_SESSION_KEY[owner["harness"]]: owner["id"]})
    if verified is None:
        return unchanged("넘겨받는 세션 신원을 확인할 수 없음")
    recipient = {"harness": verified["harness"], "id": verified["id"]}
    recipient_label = (f"담당 부모 세션 {recipient['harness']}:{recipient['id']}"
                       if registered_worker else "이 세션")
    root = Path(run_root)
    run_dir = root / run_id
    meta_path = run_dir / "meta.json"
    try:
        # Reuse the claim lock so two claimers preserve both handover records.
        with (root / OWNER_CLAIMS_LOCK).open("a+", encoding="utf-8") as lock:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
            if run_dir.is_symlink() or meta_path.is_symlink():
                return unchanged("실행 폴더 또는 meta.json이 심볼릭 링크임")
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
            if not isinstance(meta, dict) or not isinstance(meta.get("provenance"), dict):
                return unchanged("meta.json의 provenance를 읽을 수 없음")
            if meta.get("host") != claim["host"] or meta.get("run_id") != run_id:
                return unchanged("실행의 호스트 또는 run id가 다름")
            if (run_dir / "exit_code").exists():
                return unchanged("이미 끝난 실행")
            provenance = meta["provenance"]
            if provenance.get("resource") is not None or meta.get("owner_wait") is not None:
                return unchanged("route 자원 알림은 담당 계보를 따름")
            previous = {key: provenance.get(key) for key in ("session", "notify")}
            import resource_progress
            targets = resource_progress._notice_targets(previous)
            if (previous["session"] == recipient
                    and ("notify" not in provenance or previous["notify"] == recipient)):
                return {"status": "unchanged", "run_id": run_id,
                        "message": f"run {run_id}의 알림은 이미 {recipient_label}으로 옴"}
            history = provenance.setdefault("recipient_handovers", [])
            if not isinstance(history, list):
                return unchanged("meta.json의 인계 이력을 읽을 수 없음")
            handover = {"from": previous["session"], "to": recipient,
                        "by": "compute-hosts claim", "at": claim["recorded_at"]}
            if "notify" in provenance:
                handover["notify_from"] = previous["notify"]
                provenance["notify"] = recipient
            provenance["session"] = recipient
            history.append(handover)
            _replace_meta(meta_path, meta)
    except (OSError, ValueError, TypeError) as exc:
        return unchanged(f"meta.json 읽기·교체 실패 ({type(exc).__name__})")

    old_labels = ", ".join(f"{row['harness']}:{row['session_id']}" for row in targets) or "미확인"
    result = {"status": "moved", "run_id": run_id, "from": previous, "to": recipient,
              "message": f"run {run_id}의 알림은 이제 {recipient_label}으로 옴 (전에는 {old_labels})"}
    warnings = []
    # Reuse an existing watcher, or attach one to a previously sessionless run.
    # Like reattachment, depth zero avoids rewriting meta from this in-memory snapshot.
    if not _spawn_completion_watch(run_dir, meta, environ={**os.environ, "AGENT_DISPATCH_DEPTH": "0"}):
        warnings.append("수신처는 옮겼지만 실행 감시자를 시작하지 못함")
    for target in targets:
        harness, session_id = target["harness"], target["session_id"]
        if (harness, session_id) == (recipient["harness"], recipient["id"]):
            continue
        try:
            from session_notice import notify
            notice = notify(harness, session_id,
                key=f"compute-run-claim:{run_id}:{len(history)}:{harness}:{session_id}",
                subject="compute run recipient",
                text=f"run {run_id}의 알림이 {recipient['harness']}:{recipient['id']}로 옮겨짐 (compute-hosts claim)",
                lineage=target["lineage"])
            if notice is None:
                warnings.append(f"{harness}:{session_id}에 인계 알림을 남기지 못함")
        except Exception:  # noqa: BLE001 -- the recipient and GPU claim are already recorded
            warnings.append(f"{harness}:{session_id}에 인계 알림을 남기지 못함")
    if warnings:
        result["warnings"] = warnings
    return result


def cmd_claim(args):
    config = load_config()
    _refuse_namespace_self(config, "claim")
    (name, host), = _select(config, [args.host])
    if not args.session:
        # Session keys come from session_identity; installed blank aliases are unset.
        # Keep claim's strict ambiguity checks and its own GPU identity (not the parent).
        owner = _unique_session_owner({key: value for key, value in os.environ.items() if value != ""})
        if owner is None or (args.harness and args.harness != owner["harness"]):
            raise ConfigError("claim needs --session (and --harness) outside one harness session")
        args.harness, args.session = owner["harness"], owner["id"]
    elif not args.harness:
        raise ConfigError("claim --session needs --harness")
    if args.harness not in {"claude", "codex", "opencode"}:
        raise ConfigError("claim harness must be claude, codex, or opencode")
    session_id = str(args.session or "").strip()
    if not session_id or len(session_id) > 256:
        raise ConfigError("claim session id must contain 1..256 characters")
    script = "export HEARTING_CLAIM_PID=%d\n%s" % (args.pid, CLAIM_IDENTITY_SCRIPT)
    result = remote(host, script, timeout=CONNECT_TIMEOUT)
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "identity probe failed").strip()
        raise ConfigError("cannot claim %s pid %d: %s" % (name, args.pid, detail[:200]))
    try:
        identity = json.loads(result.stdout.strip().splitlines()[-1])
    except (IndexError, TypeError, ValueError) as exc:
        raise ConfigError("invalid claim identity response") from exc
    if (identity.get("pid") != args.pid or not isinstance(identity.get("start"), int)
            or not isinstance(identity.get("cmdline_sha256"), str)):
        raise ConfigError("incomplete claim identity response")
    claim = {
        "host": name,
        "root_pid": args.pid,
        "root_start": identity["start"],
        "root_cmdline_sha256": identity["cmdline_sha256"],
        "owner": {
            "kind": "session", "id": session_id, "harness": args.harness,
            "label": "%s:%s" % (args.harness, session_id[:8]),
        },
        "recorded_at": datetime.datetime.now().isoformat(timespec="seconds"),
    }
    _record_claim(config["run_root"], claim)
    claim["run_recipient"] = _claim_run_recipient(config["run_root"], identity, claim)
    if args.json:
        print(json.dumps(claim, ensure_ascii=False, sort_keys=True))
    else:
        print("claimed %s pid %d -> %s" % (name, args.pid, claim["owner"]["label"]))
        print(claim["run_recipient"]["message"])
        for warning in claim["run_recipient"].get("warnings", []):
            print("warning: " + warning)
    return 0


def _run_id(host_name, label, now, run_root=None):
    stamp = now.strftime("%Y%m%d-%H%M%S")
    # A run id doubles as a tmux session name, which cannot contain '.' or ':'.
    safe = "".join(c if c.isalnum() or c in "-_" else "-" for c in (label or ""))
    base = f"{host_name}-{stamp}" + (f"-{safe}" if safe else "")
    if run_root is None:
        return base
    # Two launches within the same second would otherwise share a directory and
    # overwrite each other's log.
    candidate, suffix = base, 2
    while (Path(run_root) / candidate).exists():
        candidate = f"{base}-{suffix}"
        suffix += 1
    return candidate


def _run_gpu_observation(name, host, *, gpu=True):
    """Use the normal bounded probe; admission also checks locked reservations."""
    try:
        row = probe_host(name, host, ssh_session_bridges=[], gpu_memory=gpu)
    except (OSError, subprocess.TimeoutExpired) as exc:
        row = {"reachable": False, "detail": str(exc)[:120], "gpus": [],
               "observed_at": datetime.datetime.now().timestamp()}
    gpus = [{key: gpu.get(key) for key in
             ("index", "uuid", "name", "free_mib", "total_mib", "utilization_gpu_pct", "processes", "reservations", "observation_source")}
            | ({"used_mib": gpu["used_mib"], "memory_source": gpu["memory_source"]} if gpu.get("memory_source") else {})
            for gpu in row.get("gpus", [])]
    idle = [gpu for gpu in row.get("gpus", [])
            if row.get("reachable") and not row.get("process_detail") and not row.get("reservation_detail")
            and _gpu_leases().gpu_quiet(gpu)
            and gpu.get("processes") == []
            and not gpu.get("reservations")
            and type(gpu.get("free_mib")) is int and gpu["free_mib"] > 0]
    suggested = max(idle, key=lambda gpu: (gpu["free_mib"], -gpu["index"]),
                    default=None)
    return {"observed_at": row.get("observed_at"),
            "reachable": row.get("reachable"), "detail": row.get("detail"),
            "gpu_status": row.get("gpu_status"),
            "unplaced_gpu_reservations": row.get("unplaced_gpu_reservations") or [],
            "process_detail": row.get("process_detail"), "gpus": gpus,
            "reservation_detail": row.get("reservation_detail"),
            "suggested_gpu": suggested["index"] if suggested is not None else None}


def _gpu_leases():
    import gpu_leases
    return gpu_leases


def _print_run_gpu_observation(observation):
    observed_at = observation.get("observed_at")
    observed_time = (datetime.datetime.fromtimestamp(observed_at, datetime.timezone.utc)
                     .isoformat(timespec="seconds")
                     if isinstance(observed_at, (int, float)) else "unknown")
    print(f"  GPUs observed at: {observed_time}")
    summary = _gpu_leases().gpu_status_text(observation.get("gpu_status"))
    if summary:
        print("  " + summary)
    elif not observation.get("reachable") or observation.get("detail"):
        print(f"  GPU headroom: unknown ({observation.get('detail') or 'probe unavailable'})")
    elif not observation["gpus"]:
        print("  GPU headroom: no GPUs observed")
    for gpu in observation["gpus"]:
        if gpu.get("observation_source"):
            print("  " + _gpu_leases().ui_translator()("compute.gpu_unobserved", index=gpu["index"]))
            continue
        free, total, util = (gpu.get(key) for key in
                             ("free_mib", "total_mib", "utilization_gpu_pct"))
        print(f"  gpu{gpu['index']}: {free if free is not None else '—'}/"
              f"{total if total is not None else '—'} MiB free, "
              f"{util if util is not None else '—'}% util")
    if observation.get("suggested_gpu") is not None:
        print(f"  suggested: gpu{observation['suggested_gpu']} "
              "(idle at probe time)")


def _progress_declaration_note(command, workdir, host, config, resource_parent, output_dir=None):
    """One line when this launch declares no progress file or output folder; None otherwise.
    It never stops the launch (resource_progress.declaration_note)."""
    try:
        here = str(Path(__file__).resolve().parent)
        if here not in sys.path:
            sys.path.insert(0, here)
        import resource_progress
        resource = resource_parent if isinstance(resource_parent, dict) else {}
        route = resource.get("route_file") or None
        return resource_progress.declaration_note({
            "command": list(command), "cwd": workdir, "path_namespace": host.get("path_namespace"),
            "run_root": str(config["run_root"]), "output_dir": output_dir or resource.get("output_dir"),
            "observation": resource.get("observation"), "route": route, "node": resource.get("node")})
    except Exception:  # noqa: BLE001
        return None


def cmd_run(args):
    config = load_config()
    _refuse_namespace_self(config, "run")
    (name, host), = _select(config, [args.host])
    command = list(args.command or [])
    if command and command[0] == "--":
        command = command[1:]
    if not command:
        raise ConfigError("a command is required after --")
    run_id = _run_id(name, args.name, datetime.datetime.now(),
                     run_root=config["run_root"])
    run_dir = config["run_root"] / run_id
    rendered = " ".join(shlex.quote(part) for part in command)

    provenance = _launcher_provenance()
    payload_agent_home, agent_home_status, agent_home_reason = _select_payload_agent_home(
        provenance, host, config["run_root"], dry_run=args.dry_run)
    payload_provenance = dict(provenance)
    if provenance.get("AGENT_HOME"):
        payload_provenance["AGENT_HOME"] = payload_agent_home
    run_provenance = {"agent_home": provenance.get("AGENT_HOME"),
                      "payload_agent_home": payload_agent_home,
                      "agent_home_status": agent_home_status,
                      "agent_home_reason": agent_home_reason,
                      "attempt_id": provenance.get("AGENT_DISPATCH_ATTEMPT_ID"),
                      "session": None, "route": None}
    owner = _launcher_session_owner()
    session = ({"harness": owner["harness"], "id": owner["id"]}
               if owner else None)
    run_provenance["session"] = session
    run_provenance["route"] = _launcher_route()
    resource_parent = _resource_parent(route=run_provenance["route"])
    if resource_parent:
        run_provenance["resource"] = resource_parent
    if str(os.environ.get("AGENT_DISPATCH_DEPTH") or "0") != "0":
        run_provenance["notify"] = session
    # Provenance rides the same preamble as the compute identity, so it
    # crosses the local/SSH/tmux/setsid boundary together. Both keys are
    # always set -- to the validated value, or to "" when it is unknown here --
    # so a stale tmux server or remote shell cannot leak a foreign value and a
    # strict read in the payload finds the key.
    setup = (_launcher_session_setup(owner=owner)
             + ["export %s=%s" % (key, shlex.quote(payload_provenance.get(key, "")))
                for key in PROVENANCE_CLEAR_KEYS]
             + [
                 f"export HEARTING_COMPUTE_RUN_ID={shlex.quote(run_id)}",
                 f"export HEARTING_COMPUTE_HOST={shlex.quote(name)}",
                 raw_data_dir_setup(host),
             ])
    workdir = args.cwd or host.get("workdir")
    if workdir:
        setup.append(f"cd {shlex.quote(workdir)}")
    output_dir = getattr(args, "output_dir", None) or None
    if output_dir:  # a path on that host, there or not yet; relative to the working directory
        output_dir = os.path.normpath(os.path.join(workdir or "", output_dir))
    env = args.env or host.get("conda_env")
    if env:
        conda = host.get("conda")
        if not conda:
            raise ConfigError(f"host {name} declares no conda root for --env")
        setup.append(f". {shlex.quote(conda)}/etc/profile.d/conda.sh")
        setup.append(f"conda activate {shlex.quote(env)}")
    execution_contract = None
    share = getattr(args, "share", False)
    if resource_parent:
        execution_contract = {
            "schema_version": 1,
            "route": {key: resource_parent[key] for key in ("route_id", "route_file", "route_hash")},
            "resource_parent": resource_parent["contract"],
            "command": command, "cwd": workdir, "env": env, "share": bool(share),
        }
        resource_parent["contract_sha256"] = hashlib.sha256(
            json.dumps(execution_contract, ensure_ascii=False, sort_keys=True,
                       separators=(",", ":")).encode("utf-8")).hexdigest()
    setup.append("__HEARTING_GPU_SETUP__")
    preamble = " && ".join(setup)
    body = f"{preamble} && {rendered}" if preamble else rendered

    # The log and exit code live under the shared run root, so any host that
    # mounts it can follow the run without touching the machine running it.
    log_path = run_dir / "log"
    exit_path = run_dir / "exit_code"
    inner = (f"cd {shlex.quote(str(run_dir))} && "
             f"( {body} ) > {shlex.quote(str(log_path))} 2>&1; "
             f"run_status=$?; printf '%s\\n' \"$run_status\" "
             f"> {shlex.quote(str(exit_path))}")
    import gpu_leases
    command_devices = gpu_leases.requested_devices(command)
    if args.gpus is not None and command_devices is not None and command_devices != args.gpus:
        raise ConfigError("command CUDA_VISIBLE_DEVICES conflicts with --gpus")
    requested = args.gpus if args.gpus is not None else gpu_leases.requested_devices(
        command, os.environ.get("CUDA_VISIBLE_DEVICES"))
    gpu_observation = _run_gpu_observation(name, host, gpu=requested not in {"", "-1"})
    lease_owner = owner
    resolved_session_env = gpu_leases.launcher_session_environment({}, owner=owner)
    tmux_environment = {
        key: resolved_session_env.get(key, "")
        for key in gpu_leases.session_environment_keys()
    }
    tmux_environment.update({key: payload_provenance.get(key, "")
                             for key in PROVENANCE_CLEAR_KEYS})
    tmux_environment.update({
        "HEARTING_RESOURCE_RUN_ID": resource_parent["run_id"] if resource_parent else "",
        "HEARTING_RESOURCE_REGISTRY": resource_parent["registry"] if resource_parent else "",
    })
    tmux_environment.update({
        "HEARTING_COMPUTE_RUN_ID": run_id,
        "HEARTING_COMPUTE_HOST": name,
        "HEARTING_COMPUTE_WAIT": "",   # the launcher's own; a run started by this one decides for itself
        "HEARTING_GPU_LEASE_RELEASE": "",
    })
    declaration_note = _progress_declaration_note(command, workdir, host, config, resource_parent, output_dir)
    options = {"state_path": str(gpu_leases.state_path()), "observation": gpu_observation,
               "requested": requested, "share": share, "owner": lease_owner,
               "task": args.name or rendered, "run_id": run_id, "run_dir": str(run_dir),
               "inner": inner, "cwd": workdir, "tmux_environment": tmux_environment}
    if args.dry_run:
        leases = {lease["token"]: lease for gpu in gpu_observation.get("gpus", [])
                  for lease in gpu.get("reservations") or []}
        try:
            selected = gpu_leases.select(gpu_observation, list(leases.values()), requested, share)
        except gpu_leases.GPUUnavailable as exc:
            raise ConfigError(str(exc)) from exc
        preamble = preamble.replace("__HEARTING_GPU_SETUP__", "export CUDA_VISIBLE_DEVICES=" + ",".join(selected))
        print(f"run_id: {run_id}\nrun_dir: {run_dir}\nhost: {name}\n"
              f"agent_home_status: {agent_home_status}\n"
              f"agent_home_reason: {agent_home_reason}\n"
              f"would run: {rendered}\nsetup: {preamble}")
        _print_run_gpu_observation(gpu_observation)
        if declaration_note:
            print(declaration_note, file=sys.stderr)
        return 0

    namespaced = "path_namespace" in host
    source = gpu_leases.serialized_compute_source(namespaced=namespaced)
    payload_source = gpu_leases.serialized_payload_source()
    if namespaced:
        options["path_namespace"] = host["path_namespace"]
        options["run_root"] = str(config["run_root"])
    launch_function = "launch_compute_namespaced" if namespaced else "launch_compute"
    script = source + ("\ntry:\n    print(json.dumps(%s(%%r, %%r)))\n"
                       "except Exception as exc:\n    print(str(exc), file=sys.stderr)\n    raise SystemExit(2)\n") % (
                           launch_function) % (options, payload_source)
    # The script grows with the host's GPU observation, so it rides standard
    # input rather than the one-argument limit of the remote command line.
    result = remote(host, "python3 -", input=script)
    if agent_home_status in {"unmanaged-forwarded", "publish-failed", "unknown"}:
        print(f"note: AGENT_HOME {agent_home_status}: {agent_home_reason}", file=sys.stderr)

    def record_failure(classification):
        try:
            return _write_launch_failure(run_dir, result, classification)
        except OSError as record_error:
            print(f"launch failed on {name}: {result.stderr or result.stdout or result.returncode}; "
                  f"could not write {run_dir / 'launch.log'}: {record_error}", file=sys.stderr)
            return None

    if result.returncode != 0:
        classification = ("timeout" if result.returncode == 255 and
                          "timed out" in (result.stderr or "").lower() else
                          "ssh-255" if result.returncode == 255 else "remote-failure")
        launch_log = record_failure(classification)
        detail = (result.stderr or result.stdout).strip()
        print(f"launch failed on {name}: {detail}; diagnostics: "
              f"{launch_log or (run_dir / 'launch.log')}", file=sys.stderr)
        return 1
    try:
        admission = json.loads(result.stdout.strip().splitlines()[-1])
        if (not isinstance(admission, dict) or "gpus" not in admission
                or (admission["gpus"] is not None and not isinstance(admission["gpus"], str))):
            raise ValueError("invalid receipt shape")
    except (ValueError, IndexError, TypeError) as exc:
        launch_log = record_failure("receipt-invalid")
        detail = f" on host {name}; diagnostics: {launch_log or (run_dir / 'launch.log')}"
        if launch_log is None:
            detail += " (diagnostic write failed)"
        raise ConfigError("invalid GPU launch receipt" + detail) from exc
    meta = {"run_id": run_id, "host": name, "command": command,
            "cwd": workdir, "output_dir": output_dir, "env": env, "gpus": admission["gpus"],
            "artifact_root": os.environ.get("AGENT_ARTIFACT_ROOT") or None,
            "campaign_id": os.environ.get("AGENT_ARTIFACT_CAMPAIGN_ID") or None,
            "cycle_id": os.environ.get("AGENT_ARTIFACT_CYCLE_ID") or None,
            "run_root": str(config["run_root"]), "host_is_local": is_self(host),
            "path_namespace": host.get("path_namespace"),
            "gpu_lease": admission.get("gpu_lease"), "share": share,
            "launch_receipt": admission.get("receipt"),
            "tmux_transport": admission.get("tmux_transport"),
            "gpu_observation": gpu_observation,
            "provenance": run_provenance,
            "started_at": datetime.datetime.now().isoformat(timespec="seconds")}
    if getattr(args, "total_epochs", None):
        meta["total_epochs"] = args.total_epochs
    if execution_contract is not None:
        meta["execution_contract"] = execution_contract
        meta["contract_sha256"] = resource_parent["contract_sha256"]
    try:
        run_dir.mkdir(parents=True, exist_ok=True)
        (run_dir / "meta.json").write_text(
            json.dumps(meta, ensure_ascii=False, indent=1, sort_keys=True) + "\n",
            encoding="utf-8")
    except OSError as exc:
        print(f"note: could not record run metadata: {exc}", file=sys.stderr)
    watching = _spawn_completion_watch(run_dir, meta)
    if declaration_note:
        print(declaration_note, file=sys.stderr)
    if args.json:
        print(json.dumps(meta, ensure_ascii=False, sort_keys=True))
    else:
        print(f"started {run_id} on {name}")
        _print_run_gpu_observation(gpu_observation)
        if watching:
            print("  done: " + ("the route's parent session" if (meta.get("provenance") or {}).get("notify")
                                else "this session") + " gets one notice when it ends")
        print(f"  log:  {run_dir / 'log'}")
        print(f"  tail: compute-hosts tail {run_id}")
    return _run_end(run_dir) if getattr(args, "wait", False) else 0


def _run_end(run_dir, *, sleep=time.sleep):
    """Stay until the run ends: its exit code, or 1 when its host says it is gone without one.

    Whoever stops waiting leaves the run going; a host that does not answer is asked again. "Gone" is
    believed at the second look, 30 seconds on: a shared folder may show the code that much later.
    A run past its first ten minutes is a long one and is looked at less often."""
    looks = lost = 0
    while True:
        gone = looks % 15 == 14 and _run_session_alive(run_dir) is False
        try:
            return int((run_dir / "exit_code").read_text(encoding="utf-8").strip())
        except (OSError, ValueError):
            code = _host_exit_code(run_dir) if gone else None   # it may not show in this folder yet
        if code is not None:
            return code
        lost += gone
        if lost == 2:
            print(f"compute-hosts: {run_dir.name} ended without an exit code", file=sys.stderr)
            return 1
        looks += 1
        sleep(2 if looks < 300 else 20)


COMPLETION_POLL_SECONDS = 60
# A run with no exit code whose own files have not changed for this long, and
# whose session its host reports gone, is no longer watched (the user's
# seven-day unused rule). Its end is unknown: never success or failure. A
# remote run whose wrapper died before writing `exit_code` would otherwise keep
# one resident watcher, respawned on every install, for as long as its
# directory exists.
RUN_QUIET_SECONDS = 7 * 24 * 3600
# Written when watching stops for that reason; a later exit code is then
# reported once by the next observer reconnect (`resource-observers`).
QUIET_RUN_MARKER = ".observation-unknown"
# An end nobody watched (the server was down) is still told while a missing notice means "not told":
# `dispatch_pending_delivery` keeps a settled one this long.
LATE_END_SECONDS = 7 * 24 * 3600
# Each session told of the run's end, one `harness:session` a line. It is in the run folder, so a server
# the session moves to later does not tell it again.
END_TOLD = ".observation-watch.lock"
# A quiet run's session is asked about at most this often (one ssh probe).
QUIET_PROBE_SECONDS = 3600
# A GPU run launched without an output folder is looked at this often until it holds a curve file open.
CURVE_LOOK_SECONDS = 600
_OPEN_CURVES = r'''import os, sys
mark, found = ("HEARTING_COMPUTE_RUN_ID=" + sys.argv[1]).encode(), set()
for name in filter(str.isdigit, os.listdir("/proc")):
    try:
        with open("/proc/%s/environ" % name, "rb") as raw:
            if mark not in raw.read().split(b"\0"):
                continue
        for fd in os.listdir("/proc/%s/fd" % name):
            folder, _, file = os.readlink("/proc/%s/fd/%s" % (name, fd)).rpartition("/")
            if ".tfevents." in file and folder.endswith("/tensorboard"):
                found.add(folder[:-len("/tensorboard")])
    except OSError:
        pass
sys.stdout.write("".join(folder + "\n" for folder in sorted(found)))
'''


def _run_last_activity(run_dir, exclude=frozenset()):
    """Newest change among the run's own top-level files, never the observer's (nor `exclude`)."""
    newest = None
    try:
        entries = list(os.scandir(run_dir))
    except OSError:
        return None
    for entry in entries:
        if entry.name.startswith(".observation-") or entry.name in exclude:
            continue
        try:
            changed = entry.stat(follow_symlinks=False).st_mtime
        except OSError:
            continue
        newest = changed if newest is None else max(newest, changed)
    return newest


# Files in a run directory that Hearting itself writes (the launch record, which a later claim or
# completion rewrites): their change is not the run's own sign of life.
_RUN_METADATA_FILES = frozenset({"meta.json"})


def _run_alive_at(run_dir, now):
    """When the run's own files (its log, under the shared run root) last changed, if within the
    window the LAB board allows an observation (`experiment_catalog.STALE_OBSERVATION_SECONDS`),
    else None. This is the evidence the watcher vouches with: the public record is refreshed up to
    this moment, never to "now", so a host that stopped writing turns stale 900 s after its last
    write, as it did before refreshing existed (RV-PR1619-1114). Hearting's own files (the
    observer's `.observation-*`, the launch record `meta.json`) are not the run's."""
    newest = _run_last_activity(run_dir, exclude=_RUN_METADATA_FILES)
    try:
        import experiment_catalog
        window = experiment_catalog.STALE_OBSERVATION_SECONDS
    except Exception:  # noqa: BLE001 -- without the window nothing is vouched for
        return None
    if newest is None or not 0 <= float(now) - float(newest) <= window:
        return None
    return float(newest)


def _run_quiet_since(run_dir, now):
    """The run's last activity when it is quiet without an exit code, else None."""
    run_dir = Path(run_dir)
    if (run_dir / "exit_code").exists() or _read_stop_reason(run_dir):
        return None
    last = _run_last_activity(run_dir)
    if last is None or now - last < RUN_QUIET_SECONDS:
        return None
    return last


def _run_session_alive(run_dir):
    """The run's tmux session on its host: True, False when reported gone, None when unknown."""
    try:
        meta = json.loads((Path(run_dir) / "meta.json").read_text(encoding="utf-8"))
        host_name = meta.get("host")
        if not isinstance(host_name, str) or not host_name:
            return None
        (_name, host), = _select(load_config(), [host_name])
        return _tmux_session_alive(host, meta.get("run_id") or Path(run_dir).name,
                                   transport=meta.get("tmux_transport", _LEGACY_TMUX_TRANSPORT))
    except Exception:  # noqa: BLE001 -- an unreadable answer keeps the watch
        return None


def _open_curve_folder(meta):
    """The one folder in whose `tensorboard/` this run's own processes hold an event file open, for a GPU run
    that names no output folder in any other way; else None.

    A process belongs to the run by the run ID its launch put in the environment, so nothing is guessed
    from names or times. It is the path on the run's host, as `--output-dir` would have declared it."""
    try:
        import resource_progress
        provenance = meta.get("provenance") or {}
        resource = provenance.get("resource") or {}
        if not meta.get("gpus") or meta.get("output_dir") or resource.get("output_dir") \
                or resource_progress.discover_output_binding({
                    **meta, "observation": resource.get("observation"), "node": resource.get("node"),
                    "route": (provenance.get("route") or {}).get("route_file")})[0]:
            return None
        (_name, host), = _select(load_config(), [meta["host"]])
        done = remote(host, "python3 -c %s %s" % (shlex.quote(_OPEN_CURVES), shlex.quote(meta["run_id"])),
                      timeout=PROBE_TIMEOUT)
        folders = done.stdout.split("\n")[:-1] if done.returncode == 0 else []
        return folders[0] if len(folders) == 1 else None
    except Exception:  # noqa: BLE001 -- observation must never change run completion
        return None


def _host_exit_code(run_dir):
    """The exit code the run's host kept in the same folder when it never reached this one."""
    try:
        meta = json.loads((Path(run_dir) / "meta.json").read_text(encoding="utf-8"))
        (_name, host), = _select(load_config(), [meta["host"]])
        path = str(Path(run_dir) / "exit_code")
        for target, source in (host.get("path_namespace") or {}).items():    # only the run itself sees the target
            if _path_contains(target, path):
                path = source + path[len(target):]
        done = remote(host, f"cat {shlex.quote(path)}", timeout=CONNECT_TIMEOUT)
        return int(done.stdout.strip()) if done.returncode == 0 else None
    except Exception:  # noqa: BLE001 -- an unreadable answer keeps the watch
        return None


def _iso_time(epoch):
    return datetime.datetime.fromtimestamp(epoch).astimezone().isoformat(timespec="seconds")


def _record_quiet_run(run_dir, last_activity, now):
    """Keep why watching stopped beside the run; an existing record stays."""
    path = Path(run_dir) / QUIET_RUN_MARKER
    if path.exists():
        return
    body = json.dumps({"state": "unknown", "reason": "session-gone-without-exit-code",
                       "last_activity": _iso_time(last_activity),
                       "recorded_at": _iso_time(now)}, sort_keys=True) + "\n"
    temporary = path.with_name(f"{QUIET_RUN_MARKER}.{os.getpid()}.tmp")
    try:
        temporary.write_text(body, encoding="utf-8")
        os.replace(temporary, path)
    except OSError:
        with contextlib.suppress(OSError):
            temporary.unlink()


def _observe_compute_experiment(meta, run_dir, now, *, final=False, code=None):
    provenance = meta.get("provenance") if isinstance(meta.get("provenance"), dict) else {}
    route = provenance.get("route") if isinstance(provenance.get("route"), dict) else {}
    resource = provenance.get("resource") if isinstance(provenance.get("resource"), dict) else {}
    route_doc = {}
    route_file = route.get("route_file")
    try:
        path = Path(route_file)
        if path.is_absolute() and not path.is_symlink():
            route_doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        pass
    artifact_root = (resource.get("artifact_root") or route_doc.get("artifact_root")
                     or meta.get("artifact_root"))
    if not artifact_root and isinstance(meta.get("cwd"), str) and Path(meta["cwd"]).is_absolute():
        try:
            artifact_root = subprocess.check_output(
                [str(Path(__file__).with_name("artifact-root.sh")), meta["cwd"]],
                text=True, timeout=5, stderr=subprocess.DEVNULL).strip() or None
        except (OSError, subprocess.SubprocessError):
            pass
    output_dir = meta.get("output_dir") or resource.get("output_dir")
    declared_output = isinstance(output_dir, str) and bool(output_dir)
    try:
        import resource_progress
        mapping = resource_progress.observer_namespace(meta)
    except Exception:  # noqa: BLE001 -- observation must never change run completion
        return None
    if isinstance(output_dir, str) and isinstance(mapping, dict):
        mapped = []
        candidate = Path(output_dir)
        if candidate.is_absolute():
            for target, source in mapping.items():
                try:
                    relative = candidate.relative_to(Path(target))
                except (ValueError, TypeError):
                    continue
                mapped.append((Path(source), Path(source) / relative))
        try:
            visible = len(mapped) == 1 and mapped[0][0].is_dir()
        except OSError:
            visible = False
        output_dir = str(mapped[0][1]) if visible else None
    elif (isinstance(output_dir, str) and meta.get("host_is_local") is False
          and isinstance(meta.get("run_root"), str)):
        try:
            if not resource_progress.on_shared_mount(output_dir, meta["run_root"]):
                output_dir = None
        except (OSError, TypeError, ValueError):
            output_dir = None
    # A declared folder this observer cannot map is told apart from an undeclared one.
    output_dir_unmapped = declared_output and output_dir is None
    try:
        started = datetime.datetime.fromisoformat(str(meta.get("started_at"))).timestamp()
    except (TypeError, ValueError, OverflowError):
        started = None
    observation_meta = {}
    for candidate in (meta.get("observation"), resource.get("observation")):
        if isinstance(candidate, dict):
            observation_meta.update(candidate)
    record = {
        "run_id": meta.get("run_id") or Path(run_dir).name,
        "row_id": resource.get("row_id") or meta.get("row_id"),
        "campaign_id": resource.get("campaign_id") or meta.get("campaign_id"),
        "cycle_id": resource.get("cycle_id") or meta.get("cycle_id"),
        "route_id": route.get("route_id") or route_doc.get("route_id"),
        "node": resource.get("node"), "host": meta.get("host"),
        "output_dir": output_dir, "output_dir_unmapped": output_dir_unmapped,
        "artifact_root": artifact_root,
        "route": route_file, "jobs": resource.get("jobs"),
        "command": meta.get("command"), "cwd": meta.get("cwd"),
        "config_sha256": ((resource.get("contract") or {}).get("sealed") or {}).get("config_sha256"),
        "run_root": meta.get("run_root"), "path_namespace": meta.get("path_namespace"),
        "session": provenance.get("session"), "notify": provenance.get("notify"),
        "step": {"run_id": resource.get("run_id"), "registry": resource.get("registry")},
        "started_at": started, "ended_at": now if final else None,
        "planned_seconds": resource.get("planned_seconds"),
        # The run's own record first: it is the one `total-epochs` corrects.
        "total_epochs": meta.get("total_epochs") or resource.get("total_epochs"),
        "observation": observation_meta or None,
        # How it ended, for every reader of the public record: a stop or a failure is not a finish.
        "status": ("running" if not final else "stopped" if _read_stop_reason(run_dir) == STOP_REASON_DEFAULT
                   else "failed" if code else "finished"),
        "exit_code": code,
    }
    if not artifact_root:
        return None
    alive_at = None if final else _run_alive_at(run_dir, now)
    try:
        return resource_progress.observe_experiment(record, Path(run_dir) / "meta.json", now,
            root=output_dir, row_key=record.get("row_id") or record["run_id"],
            row_scoped=bool(record.get("row_id")), started_at=started,
            planned_seconds=record["planned_seconds"], final=final,
            status=record["status"], notify_events=not final,
            alive=alive_at is not None, alive_at=alive_at)
    except Exception:  # noqa: BLE001 -- observation must never change run completion
        return None


def _meta_artifact_root(meta):
    """The artifact root a run's metadata names (the run's own record, then its route's), without a subprocess."""
    provenance = meta.get("provenance") if isinstance(meta.get("provenance"), dict) else {}
    route = provenance.get("route") if isinstance(provenance.get("route"), dict) else {}
    resource = provenance.get("resource") if isinstance(provenance.get("resource"), dict) else {}
    artifact_root = resource.get("artifact_root") or meta.get("artifact_root")
    if not artifact_root and isinstance(route.get("route_file"), str):
        try:
            route_path = Path(route["route_file"])
            if route_path.is_absolute() and not route_path.is_symlink():
                route_doc = json.loads(route_path.read_text(encoding="utf-8"))
                if not route.get("route_id") or route_doc.get("route_id") == route.get("route_id"):
                    artifact_root = route_doc.get("artifact_root")
        except (OSError, ValueError, TypeError):
            pass
    return artifact_root


def _meta_row_id(meta):
    provenance = meta.get("provenance") if isinstance(meta.get("provenance"), dict) else {}
    resource = provenance.get("resource") if isinstance(provenance.get("resource"), dict) else {}
    return resource.get("row_id") or meta.get("row_id")


def _catalog_identity(artifact_root, run_id, row_id=None, cache=None):
    """`{name, condition_id, goal}` the project's experiment catalog gives this run, or None.

    One read of the catalog per root when `cache` is shared; None when there is no catalog, the run is
    not linked, two conditions claim it, or the condition has no name.  Never raises: a listing or a
    run-ended notice is not held back for a name."""
    if not artifact_root:
        return None
    try:
        here = str(Path(__file__).resolve().parent)
        if here not in sys.path:
            sys.path.insert(0, here)
        import experiment_catalog
        key = str(artifact_root)
        cache = {} if cache is None else cache
        if key not in cache:
            read = experiment_catalog.load(Path(key))
            cache[key] = read.doc if read.status == "ok" else None
        info = experiment_catalog.describe_run(cache[key], run_id, row_id)
        if info and info.get("name"):
            return {"name": info["name"], "condition_id": info["condition_id"], "goal": info.get("goal")}
    except Exception:  # noqa: BLE001
        pass
    return None


def _compute_observation_summary(result):
    # Part of the run-ended notice text; dispatch_session_sweep (this and older releases) matches the
    # no-observation form of that notice literally, so the words stay as they are.
    if not isinstance(result, dict) or not isinstance(result.get("observation"), dict):
        return "; 지표 없음; 계획 시간 미상; run 기록 경로 없음"
    observation = result["observation"]
    summary = observation.get("summary") or {}
    latest, best = summary.get("latest"), summary.get("best")
    metric = summary.get("metric")
    def points(field, fallback):
        values = summary.get(field) if isinstance(summary.get(field), dict) else {}
        names = list(values)
        if metric in names:
            names.remove(metric)
            names.insert(0, metric)
        parts = []
        for name in names[:3]:
            value = values.get(name)
            if isinstance(value, dict):
                number = value.get("value") if not value.get("nonfinite") else "NaN/Inf"
                parts.append(f"{name}={number}@{value.get('epoch')}")
        if parts:
            return ",".join(parts)
        return (f"{metric}={fallback.get('value')}@{fallback.get('epoch')}"
                if isinstance(fallback, dict) and metric else "지표 없음")
    record = result.get("record_path") or "run 기록 경로 없음"
    plan = observation.get("planned_seconds")
    actual = observation.get("elapsed_seconds")
    admission = observation.get("admission") if isinstance(observation.get("admission"), dict) else {}
    admission_text = ""
    if admission.get("sample_count", 0) or admission.get("coverage") != "unknown":
        admission_text = (f"; admission {admission.get('state', 'unknown')} ({admission.get('coverage', 'unknown')}); "
            f"denied/valid samples {admission.get('denied_samples', 0)}/{admission.get('valid_samples', 0)}; "
            f"sample ratio {admission.get('denied_sample_ratio') if admission.get('denied_sample_ratio') is not None else 'unknown'}")
    reasons = admission.get("reasons") if isinstance(admission.get("reasons"), list) else []
    if admission.get("state") == "waiting" and reasons:
        admission_text += "; reason " + ", ".join(str(value)[:120] for value in reasons[:2])
    stagnation = observation.get("stagnation") if isinstance(observation.get("stagnation"), dict) else {}
    if stagnation.get("state") == "stagnant":
        since = "last actual increase" if stagnation.get("since") == "last-increase" else "first comparable observation"
        stagnation_text = f"; no observed increase for {_duration_text(stagnation.get('seconds_since_anchor'))} since {since}"
    elif stagnation.get("state") == "unknown":
        stagnation_text = "; progress stagnation unknown"
    else:
        stagnation_text = ""
    return (f"; 마지막 {points('latest_metrics', latest)}; 최고 {points('best_metrics', best)}; 추세 {summary.get('trend') or '판정 불가'}"
            f"; 실제 {_duration_text(actual)} / 계획 {_duration_text(plan)}"
            f"; run 기록 {record}{admission_text}{stagnation_text}")


def _duration_text(value):
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return "미상"
    value = max(0, int(value))
    hours, remainder = divmod(value, 3600)
    return f"{hours}h{remainder // 60:02d}m" if hours else f"{remainder // 60}m"


def _spawn_completion_watch(run_dir, meta, *, environ=None, spawn=subprocess.Popen):
    """Watch for this run's exit code and tell one session once (audit §4 #18, settlement I4).

    An interactive (dispatch-depth-0) launch tells its own session. A registered worker uses
    the same route-parent identity already fixed in the launch metadata; this function never
    performs a second registry or handover lookup. Returns whether a watch was started.
    Never refuses the launch.
    """
    env = os.environ if environ is None else environ
    provenance = meta.get("provenance") or {}
    records_outputs = (provenance.get("resource") is not None)
    session = provenance.get("session")
    if str(env.get("AGENT_DISPATCH_DEPTH") or "0") != "0":
        session = provenance.get("notify")
        if not session and not records_outputs:
            return False
    if (not records_outputs and not provenance.get("route") and (not isinstance(session, dict)
            or session.get("harness") not in {"claude", "codex", "opencode"}
            or not isinstance(session.get("id"), str) or not session.get("id"))):
        return False
    if str(env.get("AGENT_DISPATCH_DEPTH") or "0") != "0":
        try:
            (Path(run_dir) / "meta.json").write_text(
                json.dumps(meta, ensure_ascii=False, indent=1, sort_keys=True) + "\n", encoding="utf-8")
        except OSError:
            return False
    try:
        spec = importlib.util.spec_from_file_location("resource_observers", Path(__file__).with_name("resource-observers.py"))
        observers = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(observers)
        result = observers.ensure_watch(
            [sys.executable, str(Path(__file__).resolve()), "watch-run", str(run_dir)],
            Path(run_dir) / ".observation-watch.lock", environ=env, spawn=spawn)
        return bool(result.get("started") or result.get("reused"))
    except OSError:
        return False
    return True


def told_from_here(meta):
    """Whether this server watches the run: the one a session it tells was opened on, whose notices alone reach that
    session. Every server sees the run folder. A run that tells no session is its own host's to watch."""
    import resource_progress
    import session_tidy
    provenance = meta.get("provenance") or {}
    told = resource_progress._notice_targets({key: provenance.get(key) for key in ("session", "notify")})
    if told:
        return any(session_tidy.opened_here(one["harness"], one["session_id"]) for one in told)
    (_name, host), = _select(load_config(), [meta["host"]])
    return is_self(host)


def _run_end_key(run_id, harness, session_id):
    return f"compute-run:{run_id}:{harness}:{session_id}"


def _told_line(harness, session_id):
    """The session's line in `END_TOLD`, or None where it was not opened: a notice of that server never reaches it."""
    import session_tidy
    return f"{harness}:{session_id}" if session_tidy.opened_here(harness, session_id) else None


def end_untold(run_dir, meta):
    """Whether a session opened on this server was never told this ended run's end."""
    import resource_progress
    import session_notice
    record, provenance = Path(run_dir) / END_TOLD, meta.get("provenance") or {}
    told = {None, *(record.read_text(encoding="utf-8").split() if record.is_file() else ())}
    run_id = meta.get("run_id") or Path(run_dir).name
    targets = [(one["harness"], one["session_id"]) for one in resource_progress._notice_targets(
        {key: provenance.get(key) for key in ("session", "notify")})]
    return any(_told_line(harness, session_id) not in told
               and not session_notice.kept(session_id, _run_end_key(run_id, harness, session_id))
               for harness, session_id in targets)


def cmd_watch_run(args, *, sleep=time.sleep, now=time.time):
    """`ensure_watch` keeps one observer of a run on this server. A lock in the run folder, which every server
    sees, would let another server's observer keep out the one that can tell the session."""
    try:
        config = load_config()
    except ConfigError as exc:
        if exc.status != "missing" and exc.status != "template":
            raise
    else:
        _refuse_namespace_self(config, "watch-run")
    if not Path(args.run_dir).is_dir():
        return 0
    return _watch_run(args, sleep=sleep, now=now)


def _watch_run(args, *, sleep=time.sleep, now=time.time):
    """Internal: observe the existing run and report once its exit is recorded."""
    run_dir = Path(args.run_dir)
    exit_path = run_dir / "exit_code"
    last_observation = None
    watched = False
    next_session_probe = 0.0
    next_host_look = 0.0
    curves, next_curve_look = None, 0.0
    while True:
        if not run_dir.is_dir():
            return 0
        try:
            code = int(exit_path.read_text(encoding="utf-8").strip())
        except (OSError, ValueError):
            code = None
        if code is None and now() >= next_host_look and not (run_dir / "log").exists():
            # The payload's shell creates `log` first, so a run without one wrote elsewhere.
            next_host_look = now() + QUIET_PROBE_SECONDS
            code = _host_exit_code(run_dir)
            if code is not None:
                with contextlib.suppress(OSError):
                    exit_path.write_text(f"{code}\n", encoding="utf-8")
        if code is not None:
            break
        observed_at = now()
        quiet_since = _run_quiet_since(run_dir, observed_at)
        if quiet_since is not None and observed_at >= next_session_probe:
            # Nothing written for RUN_QUIET_SECONDS and no exit code. A run can
            # stay alive and silent (buffered stdout, metrics only under its
            # output dir), so only a session its host reports gone ends the
            # watch, with the end left unknown. Alive or unreadable keeps it.
            next_session_probe = observed_at + QUIET_PROBE_SECONDS
            if _run_session_alive(run_dir) is False:
                _record_quiet_run(run_dir, quiet_since, observed_at)
                return 0
        try:
            meta_live = json.loads((run_dir / "meta.json").read_text(encoding="utf-8"))
            if not curves and observed_at >= next_curve_look:
                next_curve_look = observed_at + CURVE_LOOK_SECONDS
                curves = _open_curve_folder(meta_live)
            meta_live["output_dir"] = meta_live.get("output_dir") or curves
            last_observation = _observe_compute_experiment(meta_live, run_dir, observed_at) or last_observation
        except (OSError, ValueError, TypeError):
            pass
        sleep(COMPLETION_POLL_SECONDS)
        watched = True
    if not watched:   # it had ended before the first look: when its exit code was written
        with contextlib.suppress(OSError):
            ended = min(now(), exit_path.stat().st_mtime)
            now = lambda: ended
    try:
        return _report_run_end(run_dir, code, last_observation, now, curves)
    finally:
        # The end is known now; a reconnect has nothing late left to report.
        with contextlib.suppress(OSError):
            (run_dir / QUIET_RUN_MARKER).unlink()


def _run_end_text(experiment, run_id, host, code, stop, provenance, route, final_observation):
    """The run-end notice text from the shared catalog, in the declared language.

    The English wording is byte-identical to the assembly it replaced, so an
    older reader still parses it; new receipts are judged by their exit_code/host
    fields in any language. A catalog that cannot be read leaves the legacy
    assembly, never a field-naming fallback."""
    observation = _compute_observation_summary(final_observation)
    try:
        import importlib.util
        _path = Path(__file__).resolve().parent.parent / "tools" / "i18n" / "ui_text.py"
        _spec = importlib.util.spec_from_file_location("hearting_ui_text_run_end", _path)
        _module = importlib.util.module_from_spec(_spec)
        _spec.loader.exec_module(_module)
        t = _module.translator()
        parts = []
        if experiment:
            parts.append(t("compute-run.named", name=experiment["name"]))
        parts.append(t("compute-run.ended", run_id=run_id, host=host, code=code))
        if stop:
            parts.append(t("compute-run.stopped", stop=stop))
        if provenance.get("notify"):
            parts.append(t("compute-run.started_by", attempt_id=provenance.get("attempt_id"),
                           route_id=route.get("route_id")))
        parts.append(observation)
        parts.append(t("compute-run.read_with", run_id=run_id))
        return "".join(parts)
    except Exception:  # noqa: BLE001 -- the legacy wording still serves every reader
        return ((f"{experiment['name']}: " if experiment else "")
                + f"run {run_id} on {host} ended with exit {code}"
                + (f" ({stop})" if stop else "")
                + (f"; started by attempt {provenance.get('attempt_id')} in route {route.get('route_id')}"
                   if provenance.get("notify") else "")
                + observation
                + f"; read it with: compute-hosts tail {run_id}")


def _report_run_end(run_dir, code, last_observation, now, curves=None):
    try:
        meta = json.loads((run_dir / "meta.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return 0
    if ((meta.get("provenance") or {}).get("resource") is not None):
        with contextlib.suppress(OSError, ValueError, TypeError):
            _record_compute_outputs(run_dir, meta)
    final_observation = _observe_compute_experiment({**meta, "output_dir": meta.get("output_dir") or curves},
                                                    run_dir, now(), final=True, code=code) \
        or last_observation
    provenance = meta.get("provenance") or {}
    route = provenance.get("route") or {}
    run_id = meta.get("run_id") or run_dir.name
    # A normal end that took under about a minute or reported no metric is quiet: the delivered text
    # counts it on the one routine line instead of giving it its own.
    quiet = False
    try:
        import session_notice
        quiet_seconds = getattr(session_notice, "QUIET_RUN_SECONDS", None)
        quiet = bool(code == 0 and quiet_seconds and (not _observation_has_metric(final_observation)
                                                      or _run_seconds(meta, now()) < quiet_seconds))
    except Exception:  # noqa: BLE001 -- without the notice module the end is simply not quiet
        pass
    notice_targets = []
    try:
        import resource_progress
        # While the worker that started the run is still open it reads and reports this end itself, so
        # its supervisor takes a quiet end by the same attempt-parent lineage as any other child's: it
        # waits for the supervisor's next delivery (session_notice). A finished worker, or any end that
        # is not quiet, leaves the lineage off and the supervisor hears it at once.
        attempt = provenance.get("attempt_id") if quiet and _worker_attempt_open(provenance) else None
        notice_targets = resource_progress._notice_targets({
            key: ({**provenance[key], "attempt_id": attempt}
                  if attempt and isinstance(provenance.get(key), dict) else provenance.get(key))
            for key in ("session", "notify")})
    except Exception:
        pass
    if not notice_targets:
        return 0
    stop = _read_stop_reason(run_dir)
    # The catalog name leads the notice (`{name}: run …`).  `dispatch_session_sweep` accepts that optional
    # prefix (`_COMPUTE_RUN_NOTICE_RE`), so a named notice is recognized and folded like an unnamed one and
    # the folded summary carries the name.  An unnamed run's text is unchanged.
    experiment = _catalog_identity(_meta_artifact_root(meta), run_id, _meta_row_id(meta))
    text = _run_end_text(experiment, run_id, meta.get("host", "-"), code, stop,
                         provenance, route, final_observation)
    headline = None
    with contextlib.suppress(Exception):       # the notice goes without it
        headline = resource_progress._run_headline(
            {"run_id": run_id, "exit_code": code, "cancel_requested": stop == STOP_REASON_DEFAULT,
             "route": route.get("route_file")},
            "final", {**((final_observation or {}).get("observation") or {}), "elapsed_seconds": _run_seconds(meta, now())},
            {"info": experiment})
    here = str(Path(__file__).resolve().parent)
    if here not in sys.path:
        sys.path.insert(0, here)
    try:
        import session_notice
        notify = session_notice.notify
        subject = "compute run, quiet" if quiet else "compute run"
        host = meta.get("host") if isinstance(meta.get("host"), str) and meta.get("host") else None
        for target in notice_targets:
            if isinstance(target, dict):
                harness, session_id = target.get("harness"), target.get("session_id")
                lineage = target.get("lineage")
            else:
                harness, session_id = target
                lineage = None
            # The end's code and host ride the receipt as fields, so the notice is judged by them
            # and not by its words (`session_notice.RUN_FIELDS`).
            kept = notify(harness, session_id,
                          key=_run_end_key(run_id, harness, session_id),
                          subject=subject, text=text, route_id=route.get("route_id") or "route-free",
                          required_action="report-to-user", lineage=lineage, exit_code=code, host=host,
                          headline=headline)
            line = _told_line(harness, session_id)
            if kept and line:
                with contextlib.suppress(OSError), (run_dir / END_TOLD).open("a", encoding="utf-8") as told:
                    told.write(line + "\n")
    except Exception:  # noqa: BLE001 -- the run and its exit code are already recorded
        return 0
    return 0


def _worker_attempt_open(provenance):
    """Whether the registered worker that started this run still has its attempt open.

    The registry's own row decides. A run whose notice was handed over by `claim` belongs to the
    session that took it (a waiting owner), not to the worker's supervisor, and a registry that
    cannot be read counts as not open: both leave the notice immediate."""
    attempt, jobs = provenance.get("attempt_id"), os.environ.get("AGENT_DISPATCH_JOBS")
    if not (provenance.get("notify") and attempt and jobs) or provenance.get("recipient_handovers"):
        return False
    try:
        from dispatch_completion_join import OPEN_STATES, exact_attempt_row
        return exact_attempt_row(Path(jobs), str(attempt)).status in OPEN_STATES
    except Exception:  # noqa: BLE001 -- unknown means the supervisor is told at once, as before
        return False


def _observation_has_metric(result):
    observation = result.get("observation") if isinstance(result, dict) else None
    summary = observation.get("summary") if isinstance(observation, dict) else None
    return isinstance(summary, dict) and bool(summary.get("latest") or summary.get("latest_metrics"))


def _run_seconds(meta, now):
    """How long the run took by its recorded start, or infinity when that is unknown."""
    try:
        started = datetime.datetime.fromisoformat(str(meta.get("started_at"))).timestamp()
    except (TypeError, ValueError, OverflowError):
        return float("inf")
    return max(0.0, float(now) - started)


def _run_state(config, run_id):
    run_dir = config["run_root"] / run_id
    meta = {}
    meta_path = run_dir / "meta.json"
    has_metadata = meta_path.is_file()
    if has_metadata:
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            meta = {}
    exit_code = None
    exit_path = run_dir / "exit_code"
    if exit_path.is_file():
        try:
            exit_code = int(exit_path.read_text(encoding="utf-8").strip())
        except (OSError, ValueError):
            exit_code = None
    stop_reason = _read_stop_reason(run_dir)
    # Launch writes metadata only after the remote receipt. An empty legacy
    # directory and an in-flight launch are both unconfirmed, never proof of
    # running or failure. Keep this observation read-only and age-independent:
    # `state` is what callers act on (a route close still stops a quiet run).
    # `quiet_since` only tells that nothing was written past RUN_QUIET_SECONDS,
    # so the run is no longer watched and listings show its end as unknown.
    quiet_since = (_run_quiet_since(run_dir, time.time())
                   if has_metadata and exit_code is None and not stop_reason else None)
    state = ("finished" if exit_code is not None else
             "stopped" if stop_reason else
             "running" if has_metadata else "unknown")
    receipt = None
    receipt_path = run_dir / "launch-receipt.json"
    if receipt_path.is_file():
        try:
            candidate = json.loads(receipt_path.read_text(encoding="utf-8"))
            if (isinstance(candidate, dict) and candidate.get("schema_version") == 1
                    and candidate.get("run_id") == run_id
                    and isinstance(candidate.get("identity"), dict)):
                receipt = candidate
        except (OSError, ValueError):
            pass
    experiment_record = None
    experiment_record_path = None
    provenance = meta.get("provenance") if isinstance(meta.get("provenance"), dict) else {}
    route = provenance.get("route") if isinstance(provenance.get("route"), dict) else {}
    resource = provenance.get("resource") if isinstance(provenance.get("resource"), dict) else {}
    artifact_root = _meta_artifact_root(meta)
    if artifact_root:
        try:
            import resource_progress
            experiment_record_path = resource_progress.public_record_path(artifact_root, run_id)
            experiment_record = resource_progress.read_public_run_record(artifact_root, run_id)
        except (OSError, ValueError, TypeError):
            pass
    return {"run_id": run_id, "dir": run_dir, "meta": meta,
            "exit_code": exit_code, "stop_reason": stop_reason,
            "launch_receipt": receipt,
            "experiment_observation": experiment_record,
            "experiment_record_path": str(experiment_record_path) if experiment_record_path else None,
            "artifact_root": str(artifact_root) if artifact_root else None,
            "quiet_since": _iso_time(quiet_since) if quiet_since is not None else None,
            "state": state}


def observe_run_quiescence(config, run_id, expected=None, *, remote_call=None, cancelled=False):
    """Validate bound execution identity and a fresh remote process-group observation.

    Cancellation needs no successful result files; adoption keeps its full
    exit/output checks. Both require a finished receipt and an empty group.
    """
    if not isinstance(run_id, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", run_id):
        return {"state": "unknown", "reason": "compute-run-id-invalid"}
    run_dir = Path(config["run_root"]) / run_id
    # A route-direct receipt has no outputs.json: its output rows were hashed
    # from the route-declared paths at adoption and are rechecked here.
    direct = _route_direct_contract(expected)
    try:
        names = ("meta.json", "launch-receipt.json") if cancelled else (
            ("meta.json", "exit_code", "launch-receipt.json") if direct else
            ("meta.json", "exit_code", "launch-receipt.json", "outputs.json"))
        paths = {name: run_dir / name for name in names}
        for path in paths.values():
            info = path.lstat()
            if not stat.S_ISREG(info.st_mode) or path.is_symlink():
                return {"state": "unknown", "reason": "compute-run-file-unsafe"}
        raw = {name: path.read_bytes() for name, path in paths.items()}
        meta = json.loads(raw["meta.json"])
        receipt = json.loads(raw["launch-receipt.json"])
        exit_code = None
        if not cancelled:
            output_receipt = None if direct else json.loads(raw["outputs.json"])
            exit_code = int(raw["exit_code"].decode("ascii").strip())
    except (OSError, UnicodeError, ValueError, TypeError):
        return {"state": "unknown", "reason": "compute-run-evidence-unavailable"}
    hash_files = {"meta_sha256": "meta.json", "receipt_sha256": "launch-receipt.json"}
    if not cancelled:
        hash_files.update(exit_sha256="exit_code")
        if not direct:
            hash_files.update(outputs_sha256="outputs.json")
    hashes = {key: hashlib.sha256(raw[name]).hexdigest() for key, name in hash_files.items()}
    if expected and any(expected.get(key) != value for key, value in hashes.items()):
        return {"state": "unknown", "reason": "compute-run-evidence-changed", **hashes}
    if not isinstance(meta, dict) or not isinstance(receipt, dict):
        return {"state": "unknown", "reason": "compute-run-evidence-malformed", **hashes}
    identity = receipt.get("identity")
    contract = meta.get("execution_contract")
    resource_parent = (meta.get("provenance") or {}).get("resource")
    parent_contract = resource_parent.get("contract") if isinstance(resource_parent, dict) else None
    if direct:
        terminal_incomplete = (
            meta.get("run_id") != run_id or not isinstance(receipt.get("host"), str)
            or not receipt.get("host")
            or _route_direct_meta_differences(meta, direct)
            or receipt.get("schema_version") != 1
            or receipt.get("run_id") != run_id or receipt.get("state") != "finished"
            or (not cancelled and (receipt.get("exit_code") != exit_code or exit_code != 0))
            or not isinstance(identity, dict)
            or not all(identity.get(key) not in (None, "") for key in
                       ("pid", "starttime", "process_group", "pid_namespace", "boot_id")))
        if terminal_incomplete:
            return {"state": "not-quiescent", "reason": "compute-run-terminal-evidence-incomplete",
                    **hashes}
        if not cancelled:
            if _read_stop_reason(run_dir):
                return {"state": "not-quiescent", "reason": "compute-run-stopped", **hashes}
            output_rows = expected.get("outputs")
            if expected.get("outputs_sha256") != _canonical_sha256(output_rows):
                return {"state": "not-quiescent", "reason": "compute-run-output-receipt-invalid",
                        "differences": [{"field": "outputs.receipt",
                                         "expected": expected.get("outputs_sha256"),
                                         "actual": _canonical_sha256(output_rows)}],
                        "retryable": False,
                        "next_action": "preserve the adopted row and verify its output rows", **hashes}
            changed = _route_direct_output_differences(direct.get("artifact_base"), output_rows)
            if changed:
                return {"state": "not-quiescent", "reason": "compute-run-output-changed",
                        "differences": changed, "retryable": False,
                        "next_action": "restore the original completed compute output before replaying",
                        **hashes}
    elif (meta.get("run_id") != run_id or not isinstance(receipt.get("host"), str)
            or not receipt.get("host")
            or not isinstance(contract, dict)
            or contract != (expected or {}).get("contract")
            or meta.get("contract_sha256") != hashlib.sha256(json.dumps(
                contract, ensure_ascii=False, sort_keys=True, separators=(",", ":")
            ).encode("utf-8")).hexdigest()
            or not isinstance(parent_contract, dict)
            or contract.get("resource_parent") != parent_contract
            or resource_parent != (expected or {}).get("provenance")
            or receipt.get("schema_version") != 1
            or receipt.get("run_id") != run_id or receipt.get("state") != "finished"
            or (not cancelled and (receipt.get("exit_code") != exit_code or exit_code != 0))
            or not isinstance(identity, dict)
            or not all(identity.get(key) not in (None, "") for key in
                       ("pid", "starttime", "process_group", "pid_namespace", "boot_id"))):
        return {"state": "not-quiescent", "reason": "compute-run-terminal-evidence-incomplete", **hashes}
    if not cancelled and not direct:
        if _read_stop_reason(run_dir):
            return {"state": "not-quiescent", "reason": "compute-run-stopped", **hashes}
        parent_contract = ((meta.get("execution_contract") or {}).get("resource_parent") or {})
        expected_outputs = parent_contract.get("declared_outputs")
        output_rows = output_receipt.get("outputs") if isinstance(output_receipt, dict) else None
        if (not isinstance(output_receipt, dict) or output_receipt.get("schema_version") != 1
                or output_receipt.get("run_id") != run_id):
            return {"state": "not-quiescent", "reason": "compute-run-output-receipt-invalid",
                    "differences": [{"field": "outputs.receipt", "expected": {
                        "schema_version": 1, "run_id": run_id}, "actual": {
                        "schema_version": output_receipt.get("schema_version")
                        if isinstance(output_receipt, dict) else None,
                        "run_id": output_receipt.get("run_id")
                        if isinstance(output_receipt, dict) else None}}],
                    "retryable": False,
                    "next_action": "preserve and verify the original compute output receipt", **hashes}
        output_check = validate_compute_outputs(
            parent_contract.get("artifact_base"), expected_outputs, output_rows)
        if not output_check.get("ok"):
            return {"state": "not-quiescent", "reason": output_check.get("reason"),
                    "differences": output_check.get("differences"),
                    "retryable": output_check.get("retryable", False),
                    "next_action": output_check.get("next_action"), **hashes}
    host = next((record for name, record in config["hosts"].items()
                 if name == meta.get("host")), None)
    if not isinstance(host, dict):
        return {"state": "unknown", "reason": "compute-run-host-unconfigured", **hashes}
    remote_identity = {**identity, "host": receipt["host"]}
    probe = r'''import json, os, socket, sys
expected=json.loads(sys.argv[1])
def result(state, reason): print(json.dumps({"state":state,"reason":reason})); raise SystemExit(0)
try:
    host=socket.gethostname().lower().split(".")[0]
    if host != expected["host"]:
        result("unknown","compute-run-hostname-changed")
    boot=open("/proc/sys/kernel/random/boot_id").read().strip()
    namespace=os.readlink("/proc/self/ns/pid")
    if boot != str(expected["boot_id"]) or namespace != expected["pid_namespace"]:
        result("unknown","compute-run-host-generation-changed")
    pid=int(expected["pid"]); group=int(expected["process_group"])
    proc="/proc/%d" % pid
    if os.path.exists(proc):
        raw=open(proc+"/stat").read(); fields=raw.rsplit(") ",1)[1].split()
        if fields[19] != str(expected["starttime"]) or int(fields[2]) != group:
            result("unknown","compute-run-leader-identity-changed")
    members=[]
    for name in os.listdir("/proc"):
        if not name.isdigit(): continue
        try:
            raw=open("/proc/"+name+"/stat").read(); fields=raw.rsplit(") ",1)[1].split()
            if int(fields[2]) == group and fields[0] not in ("Z","X"):
                members.append(name)
        except FileNotFoundError: pass
        except PermissionError: result("unknown","compute-run-procfs-inaccessible")
    result("populated" if members else "empty","compute-run-process-group-populated" if members else "compute-run-process-group-empty")
except (OSError, ValueError, IndexError, KeyError, TypeError):
    result("unknown","compute-run-observation-unavailable")
'''
    call = remote if remote_call is None else remote_call
    try:
        result = call(host, "python3 -c " + shlex.quote(probe) + " "
                      + shlex.quote(json.dumps(remote_identity, sort_keys=True)), timeout=PROBE_TIMEOUT)
        observation = json.loads(result.stdout.strip().splitlines()[-1]) if result.returncode == 0 else {}
    except (OSError, ValueError, IndexError, subprocess.SubprocessError):
        observation = {}
    if observation.get("state") != "empty":
        return {"state": "not-quiescent" if observation.get("state") == "populated" else "unknown",
                "reason": observation.get("reason") or "compute-run-observation-unavailable", **hashes}
    return {"state": "quiescent", "reason": observation["reason"],
            "identity": identity, "exit_code": exit_code, **hashes}


ROUTE_DIRECT_CONTRACT_KIND = "route-direct-v1"


def _canonical_sha256(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True,
                                     separators=(",", ":")).encode("utf-8")).hexdigest()


def _route_direct_contract(expected):
    """The adoption contract of a run launched directly under route provenance."""
    contract = (expected or {}).get("contract") if isinstance(expected, dict) else None
    if isinstance(contract, dict) and contract.get("kind") == ROUTE_DIRECT_CONTRACT_KIND:
        return contract
    return None


def _route_direct_meta_differences(meta, contract):
    """A route-direct run carries route provenance and no resource contract at all."""
    provenance = meta.get("provenance") if isinstance(meta.get("provenance"), dict) else {}
    route = provenance.get("route") if isinstance(provenance.get("route"), dict) else {}
    expected = (contract or {}).get("route") or {}
    differences = []
    if provenance.get("resource") is not None or meta.get("execution_contract") \
            or meta.get("contract_sha256") is not None:
        differences.append({"field": "meta.execution_contract", "expected": None,
                            "actual": "resource contract present"})
    for key in ("route_id", "route_file"):
        if route.get(key) != expected.get(key):
            differences.append({"field": "meta.provenance.route." + key,
                                "expected": expected.get(key), "actual": route.get(key)})
    if provenance.get("attempt_id") != (contract or {}).get("attempt_id"):
        differences.append({"field": "meta.provenance.attempt_id",
                            "expected": (contract or {}).get("attempt_id"),
                            "actual": provenance.get("attempt_id")})
    for key in ("command", "cwd", "host"):
        if meta.get(key) != (contract or {}).get(key):
            differences.append({"field": "meta." + key, "expected": (contract or {}).get(key),
                                "actual": meta.get(key)})
    return differences


def _route_direct_output_differences(base, rows):
    """Recheck the output bytes a route-direct receipt recorded as present."""
    differences = []
    for row in rows if isinstance(rows, list) else []:
        if not isinstance(row, dict) or row.get("state") != "present":
            continue
        try:
            actual = dict(zip(("sha256", "size"), _hash_compute_output(base, row["path"])))
        except ComputeOutputError as error:
            actual = {"error": error.reason}
        if actual != {"sha256": row.get("sha256"), "size": row.get("size")}:
            differences.append({"field": "outputs." + str(row.get("path")),
                                "expected": {"sha256": row.get("sha256"), "size": row.get("size")},
                                "actual": actual})
    return differences


def route_direct_execution_record(config, run_id, binding):
    """Build adoption evidence for a finished run launched directly under route provenance.

    Such a run (`compute-hosts run` inside a route owner, outside the route
    resource-runner) has no resource contract and no outputs.json. The caller
    has already bound it to one route node; this reads the run's own receipt,
    hashes the node's declared outputs now, and requires the same fresh empty
    process-group observation as every other adoption.
    """
    run_dir = Path(config["run_root"]) / run_id
    try:
        raw = {}
        for name in ("meta.json", "exit_code", "launch-receipt.json"):
            path = run_dir / name
            info = path.lstat()
            if not stat.S_ISREG(info.st_mode) or path.is_symlink():
                return {"state": "unknown", "reason": "compute-run-file-unsafe"}
            raw[name] = path.read_bytes()
        meta = json.loads(raw["meta.json"])
        receipt = json.loads(raw["launch-receipt.json"])
        exit_code = int(raw["exit_code"].decode("ascii").strip())
    except FileNotFoundError:
        return {"state": "not-quiescent", "reason": "compute-run-terminal-evidence-incomplete",
                "next_action": "wait for the run to finish and write its exit receipt"}
    except (OSError, UnicodeError, ValueError, TypeError):
        return {"state": "unknown", "reason": "compute-run-evidence-unavailable"}
    if not isinstance(meta, dict) or not isinstance(receipt, dict):
        return {"state": "unknown", "reason": "compute-run-evidence-malformed"}
    if _read_stop_reason(run_dir):
        return {"state": "not-quiescent", "reason": "compute-run-stopped"}
    if exit_code != 0 or receipt.get("exit_code") != 0:
        return {"state": "unavailable", "reason": "compute-run-exit-not-zero",
                "differences": [{"field": "compute-run.exit_code", "expected": 0,
                                 "actual": {"exit_code": exit_code,
                                            "receipt_exit_code": receipt.get("exit_code")}}],
                "next_action": "a failed run is not full-run evidence; run it through the route resource-runner"}
    provenance = meta.get("provenance") if isinstance(meta.get("provenance"), dict) else {}
    contract = {
        "kind": ROUTE_DIRECT_CONTRACT_KIND,
        "route": {key: binding["route"][key] for key in ("route_id", "route_file", "route_hash")},
        "node": binding["node"], "attempt_id": provenance.get("attempt_id"),
        "artifact_base": str(binding["artifact_base"]),
        "declared_outputs": list(binding["declared_outputs"]),
        "inputs": binding.get("inputs") or [],
        "command": meta.get("command"), "cwd": meta.get("cwd"), "host": meta.get("host"),
        "gpus": meta.get("gpus"), "share": meta.get("share"),
        "record": binding.get("record") or {},
    }
    # Declared outputs that exist now are hashed into the receipt; a missing
    # or undeclared output is recorded as such, not refused.
    try:
        expanded = _expand_compute_outputs(contract["artifact_base"], contract["declared_outputs"])
        rows = []
        for relative in expanded["receipt_paths"]:
            if relative in expanded["missing_patterns"]:
                rows.append({"path": relative, "state": "missing"})
                continue
            digest, size = _hash_compute_output(contract["artifact_base"], relative)
            rows.append({"path": relative, "sha256": digest, "size": size, "state": "present"})
    except ComputeOutputError as error:
        rows = [{"state": "unavailable", "reason": error.reason}]
    execution = {
        "kind": "compute-hosts", "run_id": run_id,
        "run_root": str(Path(config["run_root"]).resolve(strict=True)),
        "host": meta.get("host"), "remote_host": receipt.get("host"),
        "meta_sha256": hashlib.sha256(raw["meta.json"]).hexdigest(),
        "exit_sha256": hashlib.sha256(raw["exit_code"]).hexdigest(),
        "receipt_sha256": hashlib.sha256(raw["launch-receipt.json"]).hexdigest(),
        "outputs_sha256": _canonical_sha256(rows), "outputs": rows,
        "contract_sha256": _canonical_sha256(contract), "contract": contract,
        "receipt_state": receipt.get("state"), "identity": receipt.get("identity"),
        "provenance": {**contract["route"], "node": binding["node"],
                       "registry": str(binding["registry"]), "attempt_id": contract["attempt_id"],
                       "source": ROUTE_DIRECT_CONTRACT_KIND, "meta_provenance": provenance},
        "started_at": receipt.get("started_at"), "ended_at": receipt.get("ended_at"),
    }
    observation = observe_run_quiescence(config, run_id, expected=execution)
    if observation.get("state") != "quiescent":
        return {"state": observation.get("state", "unknown"),
                "reason": observation.get("reason", "compute-run-not-quiescent"),
                "differences": observation.get("differences"),
                "next_action": observation.get("next_action"),
                "retryable": observation.get("retryable", False),
                "execution": execution}
    return {"state": "quiescent", "execution": execution,
            "observation": observation, "run_dir": str(run_dir)}


def execution_record(config, run_id):
    """Build adoption evidence only from a complete, freshly quiescent run."""
    state = _run_state(config, run_id)
    meta = state.get("meta") or {}
    receipt = state.get("launch_receipt")
    provenance = meta.get("provenance") or {}
    parent = provenance.get("resource")
    contract = meta.get("execution_contract")
    if (not isinstance(parent, dict) or not isinstance(contract, dict)
            or not isinstance(meta.get("contract_sha256"), str)
            or parent.get("run_id") != parent.get("contract", {}).get("run_id")
            or contract.get("resource_parent") != parent.get("contract")
            or contract.get("route", {}).get("route_id") != parent.get("route_id")
            or contract.get("route", {}).get("route_hash") != parent.get("route_hash")):
        return {"state": "unavailable", "reason": "compute-run-contract-unavailable"}
    canonical_contract = json.dumps(contract, ensure_ascii=False, sort_keys=True,
                                    separators=(",", ":")).encode("utf-8")
    contract_sha = hashlib.sha256(canonical_contract).hexdigest()
    if contract_sha != meta.get("contract_sha256") or state.get("stop_reason"):
        return {"state": "unavailable", "reason": "compute-run-contract-or-stop-mismatch"}
    run_dir = Path(config["run_root"]) / run_id
    try:
        meta_raw = (run_dir / "meta.json").read_bytes()
        exit_raw = (run_dir / "exit_code").read_bytes()
        receipt_raw = (run_dir / "launch-receipt.json").read_bytes()
        outputs_raw = (run_dir / "outputs.json").read_bytes()
        receipt = json.loads(receipt_raw)
        output_receipt = json.loads(outputs_raw)
        exit_code = int(exit_raw.decode("ascii").strip())
    except (OSError, UnicodeError, ValueError, TypeError):
        return {"state": "unavailable", "reason": "compute-run-files-unavailable"}
    if (exit_code != 0 or state.get("exit_code") != 0 or not isinstance(receipt, dict)
            or receipt.get("state") != "finished" or receipt.get("exit_code") != 0):
        return {"state": "unavailable", "reason": "compute-run-exit-not-zero"}
    execution = {
        "kind": "compute-hosts", "run_id": run_id,
        "run_root": str(Path(config["run_root"]).resolve(strict=True)),
        "host": meta.get("host"), "remote_host": receipt.get("host"),
        "meta_sha256": hashlib.sha256(meta_raw).hexdigest(),
        "exit_sha256": hashlib.sha256(exit_raw).hexdigest(),
        "receipt_sha256": hashlib.sha256(receipt_raw).hexdigest(),
        "outputs_sha256": hashlib.sha256(outputs_raw).hexdigest(),
        "outputs": output_receipt.get("outputs") if isinstance(output_receipt, dict) else None,
        "contract_sha256": contract_sha, "contract": contract,
        "receipt_state": receipt.get("state"), "identity": receipt.get("identity"),
        "provenance": parent, "started_at": receipt.get("started_at"),
        "ended_at": receipt.get("ended_at"),
    }
    observation = observe_run_quiescence(config, run_id, expected=execution)
    if observation.get("state") != "quiescent":
        return {"state": observation.get("state", "unknown"),
                "reason": observation.get("reason", "compute-run-not-quiescent"),
                "differences": observation.get("differences"),
                "next_action": observation.get("next_action"),
                "retryable": observation.get("retryable", False),
                "execution": execution}
    return {"state": "quiescent", "execution": execution,
            "observation": observation, "run_dir": str(run_dir)}


def run_snapshot_differences(config, run_id, execution):
    """Explain a local receipt/output drift at the short publication boundary."""
    run_dir = Path(config["run_root"]) / run_id
    direct = _route_direct_contract(execution)
    names = {"meta_sha256": "meta.json", "exit_sha256": "exit_code",
             "receipt_sha256": "launch-receipt.json", "outputs_sha256": "outputs.json"}
    if direct:
        names.pop("outputs_sha256")
    differences = []
    raw_files = {}
    try:
        for field, name in names.items():
            path = run_dir / name
            try:
                info = path.lstat()
                if not stat.S_ISREG(info.st_mode) or path.is_symlink():
                    actual = "unsafe-or-non-regular"
                else:
                    raw = path.read_bytes()
                    raw_files[name] = raw
                    actual = hashlib.sha256(raw).hexdigest()
            except OSError as error:
                actual = type(error).__name__
            if actual != execution.get(field):
                differences.append({"field": "compute_run." + field,
                                    "expected": execution.get(field), "actual": actual})
        if direct:
            try:
                differences.extend(_route_direct_meta_differences(
                    json.loads(raw_files["meta.json"]), direct))
            except (KeyError, TypeError, ValueError):
                differences.append({"field": "execution.contract", "expected": direct,
                                    "actual": "unreadable-or-malformed"})
            if execution.get("outputs_sha256") != _canonical_sha256(execution.get("outputs")):
                differences.append({"field": "compute_run.outputs_sha256",
                                    "expected": execution.get("outputs_sha256"),
                                    "actual": _canonical_sha256(execution.get("outputs"))})
            differences.extend(_route_direct_output_differences(
                direct.get("artifact_base"), execution.get("outputs")))
            stop_reason = _read_stop_reason(run_dir)
            if stop_reason is not None:
                differences.append({"field": "compute_run.stop_reason", "expected": None,
                                    "actual": stop_reason})
            return differences
        try:
            current_meta = json.loads(raw_files["meta.json"])
            expected_contract = execution.get("contract") or {}
            actual_contract = current_meta.get("execution_contract")
            if actual_contract != expected_contract:
                expected_parent = (expected_contract.get("resource_parent") or {})
                actual_parent = ((actual_contract or {}).get("resource_parent") or {})
                if expected_parent.get("declared_outputs") != actual_parent.get("declared_outputs"):
                    differences.append({"field": "declared_outputs",
                                        "expected": expected_parent.get("declared_outputs"),
                                        "actual": actual_parent.get("declared_outputs")})
                else:
                    differences.append({"field": "execution.contract",
                                        "expected": expected_contract, "actual": actual_contract})
        except (AttributeError, KeyError, TypeError, ValueError):
            if "meta.json" in raw_files:
                differences.append({"field": "execution.contract",
                                    "expected": execution.get("contract"),
                                    "actual": "unreadable-or-malformed"})
        try:
            receipt_rows = json.loads(raw_files["outputs.json"]).get("outputs")
            if receipt_rows != execution.get("outputs"):
                differences.append({"field": "execution.outputs",
                                    "expected": execution.get("outputs"),
                                    "actual": receipt_rows})
        except (AttributeError, KeyError, TypeError, ValueError):
            if "outputs.json" in raw_files:
                differences.append({"field": "execution.outputs",
                                    "expected": execution.get("outputs"),
                                    "actual": "unreadable-or-malformed"})
        outputs = execution.get("outputs")
        contract = execution.get("contract") or {}
        parent = contract.get("resource_parent") or {}
        output_check = validate_compute_outputs(
            parent["artifact_base"], parent.get("declared_outputs"), outputs)
        if not output_check.get("ok"):
            differences.extend(output_check.get("differences") or [{
                "field": "outputs", "expected": "current sealed output set",
                "actual": output_check.get("reason")}])
        stop_reason = _read_stop_reason(run_dir)
        if stop_reason is not None:
            differences.append({"field": "compute_run.stop_reason", "expected": None,
                                "actual": stop_reason})
    except (OSError, KeyError, TypeError, ValueError) as error:
        differences.append({"field": "compute_run.snapshot", "expected": "current sealed snapshot",
                            "actual": type(error).__name__})
    return differences


def run_snapshot_current(config, run_id, execution):
    """Cheap local byte recheck for the short registry/ledger publication lock."""
    return not run_snapshot_differences(config, run_id, execution)


def _stop_reason_path(run_dir):
    return Path(run_dir) / STOP_REASON_FILENAME


def _read_stop_reason(run_dir):
    try:
        text = _stop_reason_path(run_dir).read_text(
            encoding="utf-8", errors="replace").strip()
    except OSError:
        return None
    if not text:
        return None
    return text.splitlines()[0][:64]


def _record_stop(run_dir, exit_code=STOP_EXIT_CODE, reason=STOP_REASON_DEFAULT):
    """Record a stop without overwriting a natural finish.

    The exit file is written only when the run shell did not write one
    (the tmux kill lands first). A concurrent natural finish that appears
    between the kill and this call is left alone. Returns True when the
    exit file was written by this call.
    """
    run_dir = Path(run_dir)
    run_dir.mkdir(parents=True, exist_ok=True)
    exit_path = run_dir / "exit_code"
    wrote_exit = False
    if not exit_path.is_file():
        try:
            exit_path.write_text(f"{exit_code}\n", encoding="utf-8")
            wrote_exit = True
        except OSError:
            return False
    else:
        try:
            int(exit_path.read_text(encoding="utf-8").strip())
        except (OSError, ValueError):
            try:
                exit_path.write_text(f"{exit_code}\n", encoding="utf-8")
                wrote_exit = True
            except OSError:
                return False
    if wrote_exit and reason:
        try:
            _stop_reason_path(run_dir).write_text(f"{reason}\n",
                                                  encoding="utf-8")
        except OSError:
            pass
    return wrote_exit


def _tmux_command_prefix(transport=_LEGACY_TMUX_TRANSPORT):
    """Select only the recorded Hearting server; missing metadata is legacy."""
    if transport is _LEGACY_TMUX_TRANSPORT:
        return ["tmux"]
    if not isinstance(transport, dict):
        return None
    kind = transport.get("kind")
    if kind == "nohup-v1":
        return None
    server = transport.get("server")
    if (kind == "hearting-tmux-v1" and isinstance(server, str)
            and re.fullmatch(r"hearting-[0-9a-f]{20}", server)):
        return ["tmux", "-L", server]
    return None


def _tmux_session_alive(
    host, run_id, timeout=CONNECT_TIMEOUT, transport=_LEGACY_TMUX_TRANSPORT
):
    """Best-effort tmux liveness: True/False, or None when unknown.

    Unknown covers a missing tmux binary (e.g. nohup-backed runs), an
    unreachable host, or any probe failure: the caller must keep showing
    "running" rather than declaring the run gone.
    """
    prefix = _tmux_command_prefix(transport)
    if prefix is None:
        return None
    command = " ".join(shlex.quote(part) for part in prefix)
    script = (f"command -v tmux >/dev/null 2>&1 || exit 2; "
              f"{command} has-session -t {shlex.quote(run_id)} 2>/dev/null")
    try:
        result = remote(host, script, timeout=timeout)
    except Exception:
        return None
    if result.returncode == 0:
        return True
    if result.returncode == 1:
        return False
    return None


def _pad_cells(text, width):
    """`text` cut or padded to `width` terminal cells (Korean names are two cells a character)."""
    import unicodedata
    out, used = [], 0
    for char in text:
        cells = 2 if unicodedata.east_asian_width(char) in ("W", "F") else 1
        if used + cells > width:
            break
        out.append(char)
        used += cells
    return "".join(out) + " " * (width - used)


def cmd_runs(args):
    config = load_config()
    _refuse_namespace_self(config, "runs")
    root = config["run_root"]
    if not root.is_dir():
        print(f"no runs yet: {root}")
        return 0
    candidates = []
    stamp_pattern = re.compile(r"-(\d{8}-\d{6})(?=-|$)")
    with os.scandir(root) as entries:
        names = [entry.name for entry in entries
                 if not entry.name.startswith(".") and entry.is_dir()]
    for name in names:
        matches = list(stamp_pattern.finditer(name))
        # Multiple timestamps could be part of a host or a label. Metadata
        # resolves that ambiguity; ordinary generated names need no NAS read.
        meta = {}
        if len(matches) != 1:
            try:
                meta = json.loads((root / name / "meta.json").read_text(encoding="utf-8"))
                if not isinstance(meta, dict):
                    meta = {}
            except (OSError, ValueError):
                meta = {}
            host = meta.get("host")
            prefix = re.escape(host) if isinstance(host, str) and host else r".+?"
            match = re.match(r"^" + prefix + r"-(\d{8}-\d{6})(?:-|$)", name)
            if args.host and host != args.host:
                continue
        else:
            match = matches[0]
            if args.host and name[:match.start()] != args.host:
                continue
        stamp = None
        if match:
            try:
                stamp = datetime.datetime.strptime(match.group(1), "%Y%m%d-%H%M%S").timestamp()
            except ValueError:
                pass
        else:
            try:
                stamp = datetime.datetime.fromisoformat(str(meta.get("started_at"))).timestamp()
            except (ValueError, OverflowError, OSError):
                pass
        candidates.append((stamp is None, -stamp if stamp is not None else 0, name))
    rows = []
    for _, _, name in sorted(candidates):
        state = _run_state(config, name)
        if args.host and state["meta"].get("host") != args.host:
            continue
        rows.append(state)
        if len(rows) >= args.limit:
            break
    catalogs = {}
    for row in rows:
        row["experiment"] = _catalog_identity(row.get("artifact_root"), row["run_id"],
                                              _meta_row_id(row["meta"]), catalogs)
        if row["state"] == "running":
            host_name = row["meta"].get("host")
            alive = None
            if host_name:
                try:
                    (_name, host), = _select(config, [host_name])
                except ConfigError:
                    alive = None
                else:
                    transport = row["meta"].get(
                        "tmux_transport", _LEGACY_TMUX_TRANSPORT
                    )
                    alive = _tmux_session_alive(
                        host, row["run_id"], transport=transport
                    )
            row["stale"] = (alive is False)
            # A quiet run reads as unknown unless its session is seen either way.
            row["state"] = ("stopped" if alive is False else "running"
                            if alive or not row.get("quiet_since") else "unknown")
        else:
            row["stale"] = False
    if args.json:
        print(json.dumps([{k: (str(v) if k == "dir" else v)
                           for k, v in row.items() if k not in ("session_alive", "artifact_root")}
                          for row in rows],
                         ensure_ascii=False, sort_keys=True))
        return 0
    for row in rows:
        if row["exit_code"] is not None:
            reason = row.get("stop_reason")
            tail = (f"exit {row['exit_code']} ({reason})" if reason
                    else f"exit {row['exit_code']}")
        elif row.get("stale"):
            tail = "stopped (gone)"
        elif row.get("stop_reason"):
            tail = f"stopped ({row['stop_reason']})"
        elif row["state"] == "unknown" and row.get("quiet_since"):
            tail = f"unknown (no activity since {row['quiet_since'][:10]})"
        else:
            tail = row["state"]
        command = " ".join(row["meta"].get("command") or [])
        name = (row.get("experiment") or {}).get("name") or "-"
        print(f"  {row['run_id']:<34} {tail:<20} {_pad_cells(name, 24)} {command[:60]}")
    if not rows:
        print("  (none)")
    return 0


def cmd_tail(args):
    config = load_config()
    _refuse_namespace_self(config, "tail")
    state = _run_state(config, args.run_id)
    log = state["dir"] / "log"
    if not log.is_file():
        log = state["dir"] / "launch.log"
        if not log.is_file():
            print(f"no log yet: {state['dir'] / 'log'}", file=sys.stderr)
            return 1
    lines = log.read_text(encoding="utf-8", errors="replace").splitlines()
    for line in lines[-args.lines:]:
        print(line)
    if state["exit_code"] is not None:
        reason = state.get("stop_reason")
        suffix = f" ({reason})" if reason else ""
        print(f"-- finished, exit {state['exit_code']}{suffix} --")
    return 0


def cmd_stop(args):
    config = load_config()
    _refuse_namespace_self(config, "stop")
    state = _run_state(config, args.run_id)
    host_name = state["meta"].get("host")
    if not host_name:
        print(f"unknown host for {args.run_id}", file=sys.stderr)
        return 1
    (name, host), = _select(config, [host_name])
    transport = state["meta"].get("tmux_transport", _LEGACY_TMUX_TRANSPORT)
    prefix = _tmux_command_prefix(transport)
    if prefix is None:
        print(f"unknown tmux transport for {args.run_id}; leaving the run untouched",
              file=sys.stderr)
        return 1
    command = " ".join(shlex.quote(part) for part in prefix)
    result = remote(host, f"{command} kill-session -t {shlex.quote(args.run_id)} "
                          f"2>/dev/null && echo stopped || echo 'not running'")
    output = (result.stdout or result.stderr).strip()
    print(output)
    if result.returncode != 0:
        return 0
    killed = "stopped" in output.splitlines()
    if killed:
        should_record = True
    else:
        # Already no session (legacy stale or finished): record only when
        # tmux is present and confirms the session is gone, never for
        # unknown hosts (missing tmux, unreachable) where a nohup-backed
        # run may still be alive.
        should_record = (_tmux_session_alive(
            host, args.run_id, transport=transport
        ) is False)
    if should_record:
        fresh = _run_state(config, args.run_id)
        if fresh["exit_code"] is None and not fresh.get("stop_reason"):
            try:
                _record_stop(fresh["dir"])
            except OSError as exc:
                print(f"note: could not record stop: {exc}", file=sys.stderr)
    return 0


def build_parser():
    parser = argparse.ArgumentParser(
        prog="compute-hosts", description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)

    p_list = sub.add_parser("list", help="Inventory with live reachability and CPU/GPU state")
    p_list.add_argument("hosts", nargs="*")
    p_list.add_argument("--static", action="store_true", help="Skip the live probe")
    p_list.add_argument("--json", action="store_true")
    p_list.set_defaults(func=cmd_list)

    p_probe = sub.add_parser(
        "probe", help="Measure reachability, CPU/GPUs, and process owners")
    p_probe.add_argument("hosts", nargs="*")
    p_probe.add_argument("--json", action="store_true")
    p_probe.set_defaults(func=cmd_probe)

    p_self = sub.add_parser("self", help="Measure this machine without an inventory")
    p_self.add_argument("--json", action="store_true")
    p_self.set_defaults(func=cmd_self)

    p_claim = sub.add_parser(
        "claim", help="Bind a detached root PID and its live run notices to a session")
    p_claim.add_argument("host")
    p_claim.add_argument("pid", type=int)
    p_claim.add_argument("--harness", choices=("claude", "codex", "opencode"),
                         help="default: this session's harness")
    p_claim.add_argument("--session", help="default: this session's id")
    p_claim.add_argument("--json", action="store_true")
    p_claim.set_defaults(func=cmd_claim)

    p_run = sub.add_parser("run", help="Start a detached command on a host")
    p_run.add_argument("host")
    p_run.add_argument("--env", help="conda environment to activate")
    p_run.add_argument("--cwd", help="working directory on that host")
    p_run.add_argument("--gpus", help="value for CUDA_VISIBLE_DEVICES")
    p_run.add_argument("--share", action="store_true", help="Allow intentional GPU sharing")
    p_run.add_argument("--name", help="label appended to the run id")
    p_run.add_argument("--output-dir", help="folder on that host where the run's curves or progress file appear (without it, a GPU run is looked up by the tensorboard file it holds open)")
    p_run.add_argument("--total-epochs", type=_epoch_count, help="epochs this run will train; its notices and tables then say when it ends")
    p_run.add_argument("--wait", action="store_true", default=os.environ.get("HEARTING_COMPUTE_WAIT") == "1",
                       help="stay until it ends and exit with its exit code (a smoke check always does)")
    p_run.add_argument("--dry-run", action="store_true")
    p_run.add_argument("--json", action="store_true")
    p_run.add_argument("command", nargs="*")
    p_run.set_defaults(func=cmd_run)

    p_total = sub.add_parser("total-epochs", help="Record (or correct) a running run's total epochs")
    p_total.add_argument("run_id")
    p_total.add_argument("total_epochs", type=_epoch_count, metavar="N")
    p_total.set_defaults(func=cmd_total_epochs)

    p_runs = sub.add_parser("runs", help="List recent runs and their state")
    p_runs.add_argument("--host")
    p_runs.add_argument("--limit", type=int, default=20)
    p_runs.add_argument("--json", action="store_true")
    p_runs.set_defaults(func=cmd_runs)

    p_tail = sub.add_parser("tail", help="Show the end of a run's log")
    p_tail.add_argument("run_id")
    p_tail.add_argument("--lines", type=int, default=40)
    p_tail.set_defaults(func=cmd_tail)

    p_stop = sub.add_parser("stop", help="Stop a detached run")
    p_stop.add_argument("run_id")
    p_stop.set_defaults(func=cmd_stop)

    # Internal: the completion watch `run` starts for an interactive session.
    p_watch = sub.add_parser("watch-run", help=argparse.SUPPRESS)
    p_watch.add_argument("run_dir")
    p_watch.set_defaults(func=cmd_watch_run)
    return parser


def parse_argv(argv=None):
    """Parse one compute-hosts invocation without executing its subcommand."""
    argv = list(sys.argv[1:] if argv is None else argv)
    # Everything after the first bare `--` is the command to run verbatim.
    # argparse.REMAINDER would capture this utility's own options too, so the
    # split happens before parsing rather than after.
    trailing = []
    if "--" in argv:
        cut = argv.index("--")
        argv, trailing = argv[:cut], argv[cut + 1:]
    args = build_parser().parse_args(argv)
    if getattr(args, "command", None) is not None:
        args.command = list(args.command) + trailing
    return args


def parse_run_invocation(argv):
    """Parse the sealed `compute-hosts run` argv, including its executable."""
    argv = list(argv)
    if not argv:
        raise ValueError("compute-hosts argv is empty")
    first = Path(argv[0]).name
    if first in {"compute-hosts", "compute-hosts.py"}:
        argv = argv[1:]
    elif (len(argv) >= 2 and first.startswith("python")
          and Path(argv[1]).name == "compute-hosts.py"):
        argv = argv[2:]
    elif first == "run":
        pass
    else:
        raise ValueError("argv does not invoke compute-hosts")
    args = parse_argv(argv)
    if (getattr(args, "func", None) is not cmd_run
            or not isinstance(getattr(args, "command", None), list)
            or not args.command or getattr(args, "dry_run", False)):
        raise ValueError("argv is not a payload-bearing compute-hosts run")
    return args


def main(argv=None):
    args = parse_argv(argv)
    try:
        return args.func(args)
    except ConfigError as exc:
        print(f"compute-hosts: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
