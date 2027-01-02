#!/usr/bin/env python3
"""Shared discovery and exact-identity liveness for detached lab resources."""
from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import sys
import stat
import tempfile
import time
import uuid
import functools
import subprocess
import threading
import copy
from collections import OrderedDict
from contextlib import contextmanager, suppress
from contextvars import ContextVar
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import process_row  # noqa: E402
from dispatch_contract import resolve_agent_home as _resolve_agent_home  # noqa: E402
from dispatch_contract import resolve_dispatch_state_root as _resolve_dispatch_state_root  # noqa: E402

INDEX_SCHEMA = 1
REGISTRY_SCHEMA = 1
IDENTITY_KEYS = ("pid", "starttime", "command_hash")
# A row that waits for files (`resource_file_wait`): no process of its own, only the supervisor looking.
FILE_WAIT_POLICY = "file-wait"
_LEGACY_RESOURCE_IDENTITY_CACHE: dict[str, tuple[tuple[str, int, int], dict[str, list[dict]]]] = {}
_PASSIVE_READ = ContextVar("resource_passive_read", default=None)


class ResourceReadCache:
    """Pure parses for the read-only Fleet observer, never writer-owned documents."""

    def __init__(self):
        self.entries, self.bytes = OrderedDict(), 0
        self.generations = {}
        self.hits = self.misses = 0
        self.lock = threading.RLock()

    def read(self, key, raw, dependencies, load):
        with self.lock:
            previous = self.entries.get(key)
            if (previous is not None and previous[0] == raw
                    and len(previous[1]) == len(dependencies)
                    and all(a is b for a, b in zip(previous[1], dependencies))):
                self.entries.move_to_end(key)
                self.hits += 1
                return previous[2]
        self.misses += 1
        value = load()
        with self.lock:
            old = self.entries.pop(key, None)
            self.generations.pop(key, None)
            if old is not None:
                self.bytes -= len(old[0])
            if len(raw) <= 4 * 1024 * 1024:
                self.entries[key] = (raw, dependencies, value)
                self.bytes += len(raw)
            while len(self.entries) > 4096 or self.bytes > 32 * 1024 * 1024:
                _key, old = self.entries.popitem(last=False)
                self.generations.pop(_key, None)
                self.bytes -= len(old[0])
        return value

    def route_document(self, path):
        key = ('route-document', os.fspath(path))
        info = path.stat()
        generation = (info.st_dev, info.st_ino, info.st_mode, info.st_size,
                      info.st_mtime_ns, info.st_ctime_ns, Path.read_text, json.loads)
        with self.lock:
            previous = self.entries.get(key)
            if previous is not None and self.generations.get(key) == generation:
                self.entries.move_to_end(key)
                return previous[2]
        raw = path.read_text(encoding='utf-8')
        value = self.read(key, raw.encode('utf-8'), (json.loads,), lambda: json.loads(raw))
        after = path.stat()
        if generation[:6] == (after.st_dev, after.st_ino, after.st_mode, after.st_size,
                              after.st_mtime_ns, after.st_ctime_ns):
            with self.lock:
                previous = self.entries.get(key)
                if previous is not None and previous[2] is value:
                    self.generations[key] = generation
        return value


@contextmanager
def passive_read_scope(cache):
    scope = {'cache': cache, 'memo': {}, 'handles': {}}
    token = _PASSIVE_READ.set(scope)
    try:
        yield
    finally:
        for handle in scope['handles'].values():
            if handle is not None:
                with suppress(OSError):
                    handle.close()
        _PASSIVE_READ.reset(token)


def passive_parse(key, raw, dependencies, load):
    scope = _PASSIVE_READ.get()
    return scope['cache'].read(key, raw, dependencies, load) if scope is not None else load()


def passive_memo(key, load):
    scope = _PASSIVE_READ.get()
    if scope is None:
        return load()
    if key not in scope['memo']:
        scope['memo'][key] = load()
    return scope['memo'][key]


def passive_read_active():
    return _PASSIVE_READ.get() is not None


def passive_parent_identity(path):
    """Share initial directory observations; callers still close with fresh stats."""
    scope = _PASSIVE_READ.get()
    reads = scope.get('parent-identities') if scope is not None else None
    if scope is not None and reads is None:
        from runtime_observation import ProjectionCache
        reads = scope['parent-identities'] = ProjectionCache(max_entries=1024, max_bytes=384 * 1024)
    key = (os.fspath(path), Path.lstat)
    if reads is not None and key in reads:
        reads.move_to_end(key)
        return reads[key]
    info = Path(path).lstat()
    identity = (info.st_dev, info.st_ino, info.st_mode)
    if reads is not None:
        from runtime_observation import retained_size
        reads.remember(key, identity, weight=retained_size((key, identity)) + 128)
    return identity


def passive_handle(key, load):
    scope = _PASSIVE_READ.get()
    if scope is None:
        return None
    if key not in scope['handles']:
        scope['handles'][key] = load()
    return scope['handles'][key]


def agent_home() -> Path:
    codex_home = Path(os.environ.get("CODEX_HOME", Path.home() / ".codex"))
    return _resolve_agent_home(runtime_pointer=codex_home / "hearting")


def default_index_path() -> Path:
    override = os.environ.get("AGENT_RESOURCE_RUN_INDEX")
    return Path(override).expanduser().resolve(strict=False) if override else (
        _resolve_dispatch_state_root(agent_home()) / "resource-runs.index.json"
    )


def route_registry_path(output_dir: str | Path) -> Path:
    """The route's existing detached-run journal beside its cycle outputs."""
    return Path(output_dir) / "resource-runs.json"


def proc_identity(pid) -> dict | None:
    try:
        pid = int(pid)
        stat = Path(f"/proc/{pid}/stat")
        cmdline = Path(f"/proc/{pid}/cmdline")
        raw_stat = stat.read_text(encoding="utf-8")
        # comm is parenthesized and may itself contain spaces or ')'; parse
        # fields after the final ') ' so Linux field 22 stays rest[19].
        fields = raw_stat.rsplit(") ", 1)[1].split()
        command = cmdline.read_bytes()
        if len(fields) <= 19 or not command:
            return None
        return {
            "pid": pid,
            "starttime": fields[19],
            "command_hash": hashlib.sha256(command).hexdigest(),
            **boot_identity(),
        }
    except (OSError, TypeError, ValueError, IndexError):
        return None


def launched_identity(proc, attempts: int = 20, delay: float = 0.01) -> dict | None:
    """proc_identity() of a child this process has just started.

    Popen returns once exec has closed the child's close-on-exec pipe, before the
    kernel sets up the new program's arguments, so /proc/<pid>/cmdline can still be
    empty. Retry briefly, and stop as soon as the child has exited.
    """
    for _ in range(attempts):
        identity = proc_identity(proc.pid)
        if identity or proc.poll() is not None:
            return identity
        time.sleep(delay)
    return None


def kernel_boot_id() -> str | None:
    """Observe the current kernel without requiring a host identity."""
    return passive_memo('kernel-boot-id', _read_kernel_boot_id)


def _read_kernel_boot_id() -> str | None:
    try:
        if sys.platform == 'darwin':
            return str(uuid.UUID(process_row.boot_session() or ''))
        return str(uuid.UUID(Path('/proc/sys/kernel/random/boot_id').read_text().strip()))
    except (OSError, ValueError):
        return None


def boot_identity() -> dict:
    return dict(passive_memo('boot-identity', _read_boot_identity))


def _read_boot_identity() -> dict:
    """Bind new local resource identities to their host and kernel lifetime."""
    try:
        boot = kernel_boot_id()
        if not boot:
            return {}
        if sys.platform == 'darwin':
            # A Mac's host name follows the network it is on; its hardware identifier does not.
            machine = process_row.machine_id()
            return {'boot_id': boot, 'boot_host': machine + ':macos'} if machine else {}
        machine = Path('/etc/machine-id').read_text().strip()
        host = Path('/proc/sys/kernel/hostname').read_text().strip()
        if len(machine) != 32 or not all(c in '0123456789abcdef' for c in machine) or not host:
            return {}
        return {'boot_id': boot, 'boot_host': machine + ':' + host}
    except (OSError, ValueError):
        return {}


@functools.lru_cache(maxsize=4)
def local_boot_history(current_boot: str) -> frozenset[str]:
    """Read this machine's existing boot journal, never another host's namespace."""
    try:
        result = subprocess.run(['journalctl', '--list-boots', '--no-pager', '--quiet'],
                                capture_output=True, text=True, timeout=2)
        if result.returncode != 0:
            return frozenset()
        boots = set()
        for line in result.stdout.splitlines():
            fields = line.split()
            if len(fields) > 1 and fields[0].lstrip('-').isdigit():
                boots.add(str(uuid.UUID(fields[1])))
        return frozenset(boots) if current_boot in boots else frozenset()
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return frozenset()


def previous_boot_evidence(identity: dict) -> dict | None:
    """The shared owner/resource/governor proof of this host's past kernel, or of a host whose state was
    restored here and that the person declared stopped (`restore --source-fenced`)."""
    if not isinstance(identity, dict):
        return None
    current = boot_identity()
    try:
        old = str(uuid.UUID(identity['boot_id']))
    except (KeyError, ValueError, TypeError, AttributeError):
        return None
    if not current or old == current['boot_id']:
        return None
    if 'boot_host' in identity:
        local = identity['boot_host'] == current['boot_host']
    else:
        local = old in local_boot_history(current['boot_id'])
    if not local and not _stopped_source(identity, old):
        return None
    return {'previous_boot_id': old, **current}


def _stopped_source(identity: dict, boot: str) -> bool:
    """Only the boots the source had when its state was saved: work it starts after it returns is not dead."""
    from dispatch_contract_roots import recovered_sources
    try:
        sources = recovered_sources(_resolve_dispatch_state_root(_resolve_agent_home()))
    except (OSError, ValueError):
        return False
    return any(source.get('fenced') is True and boot in (source.get('boots') or ())
               and identity.get('boot_host', source.get('boot_host')) == source.get('boot_host')
               for source in sources)


def recorded_governor_identity(worker: dict) -> dict | None:
    """Read the exact worker's retained claim; ambiguous identities stay unknown."""
    if not all(worker.get(key) for key in ('artifact_root', 'pid', 'pid_start', 'pid_ns')):
        return None
    try:
        path = Path(worker['artifact_root']) / '.runtime/model-worker-governor/state.json'
        if passive_read_active():
            # Many historical resources name the same owner/claim journal.
            # Observe its text afresh once per scan, then reuse only its pure
            # parse when those bytes and the parser are unchanged.
            scope = _PASSIVE_READ.get()
            reads = scope.get('governor-text')
            if reads is None:
                from runtime_observation import ProjectionCache
                reads = scope['governor-text'] = ProjectionCache(max_entries=32, max_bytes=1024 * 1024)
            key = (str(path), Path.read_text)
            observed = reads.get(key)
            if observed is None:
                raw = path.read_text()
                observed = raw, raw.encode('utf-8')
                reads.remember(key, observed, weight=sum(map(sys.getsizeof, observed))
                               + sys.getsizeof(key) + sys.getsizeof(key[0]) + 128)
            else:
                reads.move_to_end(key)
            raw, encoded = observed
            state = passive_parse(('governor-document', str(path)), encoded,
                                  (json.loads,), lambda: json.loads(raw))
        else:
            state = json.loads(path.read_text())
        identities = {}
        for claim in state.get('claims', {}).values():
            identity = claim.get('claimant_identity') or {}
            if (str(identity.get('pid')) == worker['pid']
                    and str(identity.get('starttime')) == worker['pid_start']
                    and f"pid:[{identity.get('pid_namespace')}]" == worker['pid_ns']):
                for field, key in (('claimant_pid', 'pid'), ('claimant_starttime', 'starttime')):
                    if field in claim and str(claim[field]) != str(identity.get(key)):
                        return {'boot_id': None}
                witness = claim.get('claimant_witness')
                if isinstance(witness, dict) and 'identity' in witness and witness['identity'] != identity:
                    return {'boot_id': None}
                try:
                    boot = str(uuid.UUID(identity['boot_id']))
                except (KeyError, ValueError, TypeError, AttributeError):
                    return {'boot_id': None}
                identities[(boot, identity.get('boot_host'))] = {**identity, 'boot_id': boot}
        if len(identities) > 1:
            return {'boot_id': None}
        value = next(iter(identities.values())) if identities else None
        return copy.deepcopy(value) if passive_read_active() else value
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None


def legacy_resource_identity(run: dict) -> dict | None:
    """Use the exact recorded owner's governor identity for pre-UUID resources."""
    try:
        from dispatch_contract import parse_registry_metadata
        wait = run['owner_wait']
        aid = run['parent_attempt_id']
        if (wait.get('parent_attempt_id') != aid or wait.get('jobs') != run['jobs']
                or not wait.get('owner_pid') or not wait.get('owner_start')):
            return None
        jobs_path = Path(run['jobs'])
        path = str(jobs_path)
        import dispatch_registry_cache
        pinned_view = (dispatch_registry_cache.current_registry_view(jobs_path)
                       if dispatch_registry_cache.registry_scope_active() else None)
        if pinned_view is not None:
            # Strict read_text() refused damaged text; the pinned lines are its decode.
            if pinned_view.has_invalid_utf8:
                return None
            signature = (path, *pinned_view.signature)
        else:
            try:
                info = jobs_path.stat()
                signature = (path, info.st_size, info.st_mtime_ns)
            except OSError:
                signature = None
        cached = _LEGACY_RESOURCE_IDENTITY_CACHE.get(path)
        if signature is not None and cached is not None and cached[0] == signature:
            owners_by_attempt = cached[1]
        else:
            owners_by_attempt: dict[str, list[dict]] = {}
            if pinned_view is None:
                for line in jobs_path.read_text().splitlines():
                    fields = line.split('\t')
                    if len(fields) == 6:
                        meta = parse_registry_metadata(fields[5])
                        attempt_id = meta.get('attempt_id')
                        if attempt_id:
                            owners_by_attempt.setdefault(attempt_id, []).append(meta)
            if signature is not None:
                _LEGACY_RESOURCE_IDENTITY_CACHE[path] = (signature, owners_by_attempt)
        if pinned_view is not None and aid and aid not in owners_by_attempt:
            # Inspect already split fields only on a miss. Materializing every
            # historical raw line before the cache lookup copied the complete
            # registry even when this exact owner's generation was unchanged.
            needle = 'attempt_id=' + aid
            field_rows = ((record.fields for record in pinned_view.records)
                          if pinned_view._prefix_reuse_eligible and not pinned_view.has_partial_tail
                          else (line.split('\t') for line in
                                dispatch_registry_cache.registry_text_lines(jobs_path)))
            owners_by_attempt[aid] = [
                meta for fields in field_rows if len(fields) == 6 and needle in fields[5]
                for meta in (parse_registry_metadata(fields[5]),)
                if meta.get('attempt_id') == aid]
        owners = owners_by_attempt.get(aid, [])
        if len(owners) != 1:
            return None
        owner = owners[0]
        if (owner.get('worker_type') != 'owner' or owner.get('owner_route_file') != run['route']
                or owner.get('owner_route_id') != wait.get('route_id')
                or owner.get('owner_route_hash') != wait.get('route_hash')
                or owner.get('pid') != str(wait['owner_pid'])
                or owner.get('pid_start') != str(wait['owner_start'])
                or owner.get('pid_ns') != run.get('pid_namespace')):
            return None
        return recorded_governor_identity(owner)
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None


def reboot_evidence(run: dict) -> dict | None:
    """Positive local boot change; missing/unobservable identities are not death.

    Older local runner rows have no boot UUID. Their recorded start ticks beyond
    this kernel's uptime, together with a launch epoch before this boot and the
    exact owner boot in this host's journal, prove a local previous-boot run.
    """
    if run.get('boot_id') or run.get('boot_host'):
        # Partial resource hints never replace its exact legacy owner binding.
        return previous_boot_evidence(run) if run.get('boot_host') else None
    if (run.get('resource_policy') not in {'supervised-owner', 'verified-resume'}
            or not run.get('started_at') or not run.get('starttime') or not run.get('owner_wait')):
        return None
    try:
        boot = _boot_epoch()
        uptime = passive_memo(('resource-uptime', Path.read_text),
                              lambda: float(Path('/proc/uptime').read_text().split()[0]))
        start, launched = int(run['starttime']), float(run['started_at'])
        if (boot and 0 < launched < boot and start > uptime * os.sysconf('SC_CLK_TCK')
                and run.get('pid_namespace') == os.readlink('/proc/self/ns/pid')):
            proof = previous_boot_evidence(legacy_resource_identity(run))
            if proof:
                return {**proof, 'reason': 'boot-clock-reset'}
    except (OSError, KeyError, ValueError, TypeError, IndexError):
        pass
    return None


def _owned_wrapper_awaiting_reap(run, pid, identity_reader):
    """Recognize only this controller's exact unreaped child, never exit success.

    A zombie has no cmdline. Its stable kernel PID/start/parent/group tuple plus
    the still-exact controller distinguishes it from an unreadable live PID.
    The parent retains the actual Popen handle and owns the wait; observers do
    not reconstruct a handle or signal this PID.
    """
    owner = run.get("owner_wait")
    controller = run.get("launch_controller")
    if (run.get("resource_policy") != "supervised-owner"
            or not isinstance(owner, dict) or owner.get("launch_scope") != "codex-owner-controller"
            or run.get("launch_state") != "started" or not isinstance(controller, dict)
            or run.get("pid_namespace") != controller.get("pid_namespace")
            or not run.get("pid_namespace")):
        return False
    try:
        parent = int(controller["pid"])
        if (isinstance(controller["pid"], bool) or parent <= 0 or pid <= 0
                or int(run["process_group"]) != pid
                or os.readlink(f"/proc/{parent}/ns/pid") != run["pid_namespace"]):
            return False
        current_parent = identity_reader(parent)
        if not current_parent or any(str(current_parent[key]) != str(controller[key]) for key in IDENTITY_KEYS):
            return False
        path = Path(f"/proc/{pid}/stat")
        before = path.read_text(encoding="utf-8")
        fields = before.rsplit(") ", 1)[1].split()
        if (int(before.split(" ", 1)[0]) != pid or fields[0] != "Z"
                or int(fields[1]) != parent or int(fields[2]) != pid
                or fields[19] != str(run["starttime"])
                or Path(f"/proc/{pid}/cmdline").read_bytes() != b""):
            return False
        # A concurrent reap or PID reuse cannot turn this observation into a
        # terminal result. Recheck both kernel child and recorded parent.
        after = path.read_text(encoding="utf-8")
        return (after == before and identity_reader(parent) == current_parent)
    except (OSError, KeyError, TypeError, ValueError, IndexError):
        return False


_PF_EXITING = 0x4


def _detached_wrapper_exited(run, pid):
    """One stat read for a recorded process whose full identity is unreadable.

    None when the PID is gone. True when the run's exact single-threaded
    process is still in /proc only because it exited: a zombie (or one being
    reaped) waiting for whatever reaper adopted the detached wrapper, or a
    process past exit_mm, which has already emptied its cmdline. Its exit proof
    is the sentinel it wrote before exiting, so it is exited, not unreadable.
    While a controller-launched process is still its controller's child (the
    same stat names that PID as parent), only that controller collects it: the
    exact-owner rule above answers, and this says nothing. Once its kernel
    parent is anyone else the controller died and an adopter reaps it, so the
    same rule as a detached wrapper applies.
    """
    controller = run.get("launch_controller")
    try:
        raw = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
    except FileNotFoundError:
        if sys.platform == "darwin":  # no /proc: the file says nothing about the process
            return None if process_row.observed(pid)[0] == "missing" else False
        return None
    except (OSError, ValueError):
        return False
    try:
        fields = raw.rsplit(") ", 1)[1].split()
        if controller and (not isinstance(controller, dict) or isinstance(controller.get("pid"), bool)
                           or int(fields[1]) == int(controller["pid"])):
            return False
        exiting = fields[0] in {"Z", "X"} or int(fields[6]) & _PF_EXITING
        return bool(exiting and int(fields[17]) <= 1
                    and fields[19] == str(run.get("starttime")))
    except (IndexError, KeyError, TypeError, ValueError):
        return False


def _classify_file_wait(run, identity_reader):
    """A wait lives while it is open and the supervisor that looks for it does."""
    if run.get("status") != "running":
        return "exited", None, "file-wait-ended"
    watcher = run.get("watched_by")
    if not isinstance(watcher, dict):
        return "working", None, "file-wait-registered"  # its owner has not ended the turn yet
    try:
        if watcher.get("pid_namespace") != os.readlink("/proc/self/ns/pid"):
            return "stale", None, "process-namespace-mismatch"
    except OSError:
        return "stale", None, "process-namespace-unreadable"
    current = identity_reader(watcher.get("pid"))
    if current and all(str(current[key]) == str(watcher.get(key)) for key in IDENTITY_KEYS):
        return "working", None, "file-wait-watched"
    return "exited", None, "file-wait-watcher-absent"


# `classify_identity` reasons that say the recorded process itself is no longer there.
PROCESS_GONE_REASONS = frozenset({"process-absent", "process-exited-unreaped", "host-reboot", "process-identity-mismatch"})


def classify_identity(run: dict, identity_reader=proc_identity) -> tuple[str, dict | None, str]:
    """Return working/reaping/exited/stale without trusting registry status."""
    if not isinstance(run, dict):
        return "stale", None, "recorded-identity-incomplete"
    if run.get("resource_policy") == FILE_WAIT_POLICY:
        return _classify_file_wait(run, identity_reader)
    execution = run.get("execution")
    if isinstance(execution, dict) and execution.get("kind") == "compute-hosts":
        # Shared classification is used by surveys and writer-lock callbacks:
        # it may consume only the recorded receipt and must never probe SSH.
        # A recorded finished receipt is deliberately stale here; terminal
        # authority requires the explicit fresh observer at its decision point.
        receipt_state = execution.get("receipt_state")
        if receipt_state == "running" and run.get("status") == "running":
            return "working", None, "compute-hosts-recorded-running"
        return "stale", None, "compute-hosts-recorded-state-non-authoritative"
    if (not any(run.get(key) is not None for key in IDENTITY_KEYS)
            and resource_never_started(run)):
        return "exited", None, "launcher-recorded-not-started"
    if any(run.get(key) in (None, "") for key in IDENTITY_KEYS):
        return "stale", None, "recorded-identity-incomplete"
    try:
        pid = int(run["pid"])
    except (TypeError, ValueError):
        return "stale", None, "recorded-pid-invalid"
    if reboot_evidence(run):
        return "exited", None, "host-reboot"
    if run.get("pid_namespace") is not None:
        try:
            if run["pid_namespace"] != os.readlink("/proc/self/ns/pid"):
                return "stale", None, "process-namespace-mismatch"
        except OSError:
            return "stale", None, "process-namespace-unreadable"
    current = identity_reader(pid)
    if current is None:
        if _owned_wrapper_awaiting_reap(run, pid, identity_reader):
            return "reaping", None, "owned-wrapper-awaiting-reap"
        exited = _detached_wrapper_exited(run, pid)
        if exited is None:
            return "exited", None, "process-absent"
        if exited:
            return "exited", None, "process-exited-unreaped"
        return "stale", None, "process-identity-unreadable"
    if all(str(current[key]) == str(run[key]) for key in IDENTITY_KEYS):
        return "working", current, "exact-identity-match"
    return "stale", current, "process-identity-mismatch"


def resource_never_started(run: dict) -> bool:
    """Read the runner's pre-release failure, never infer it from disappearance.

    Old direct launchers wrote this failure before publishing any identity.
    A controller's observed crash after claim uses the same failure class but
    retains its claim; only the launcher itself can record `not-started` there.
    """
    if (run.get("resource_policy") not in {"verified-resume", "supervised-owner"}
            or run.get("status") != "failed" or run.get("workflow_state") != "FAILED_RETRYABLE"
            or run.get("failure_class") != "resource-launch-incomplete"
            or run.get("exit_code") is not None or not run.get("sentinel")
            or run.get("cancel_requested") or run.get("parent_close_requested")):
        return False
    try:
        Path(run["sentinel"]).lstat()
    except FileNotFoundError:
        pass
    except (OSError, TypeError, ValueError):
        return False
    else:
        return False
    identity = any(run.get(key) is not None for key in IDENTITY_KEYS)
    if run.get("launch_state") == "not-started":
        return not identity or classify_identity(run)[0] == "exited"
    return (run.get("launch_state") is None and not identity
            and not run.get("launch_controller") and not run.get("launch_argv"))


def resource_process_group_quiescent(run: dict) -> bool:
    """Prove a supervised resource's private process group has no live payloads."""
    execution = run.get("execution") if isinstance(run, dict) else None
    if isinstance(execution, dict) and execution.get("kind") == "compute-hosts":
        observed = compute_execution_observation(run)
        return observed.get("state") == "quiescent"
    if resource_never_started(run):
        return True
    # Older resource rows did not record namespace/process-group bindings.
    # Keep their existing exact PID/sentinel contract; the stronger group
    # observation applies wherever the runner recorded the identity it needs.
    if not run.get("pid_namespace") or run.get("process_group") is None:
        return True
    try:
        if classify_identity(run)[0] != "exited":
            return False
        pid = int(run["pid"])
        group = int(run["process_group"])
        if pid <= 0 or group != pid:
            return False
        namespace = os.readlink("/proc/self/ns/pid")
        if run.get("pid_namespace") != namespace:
            return False
        for process in Path("/proc").iterdir():
            if not process.name.isdigit():
                continue
            # A process that exits during the scan is gone, not unverifiable:
            # its entry vanishes (ENOENT) or its open stat file reads ESRCH.
            try:
                info = process.stat()
            except (FileNotFoundError, ProcessLookupError):
                continue
            except OSError:
                return False
            if info.st_uid != os.getuid():
                continue
            try:
                raw = (process / "stat").read_text(encoding="utf-8")
                fields = raw.rsplit(") ", 1)[1].split()
                process_group = int(fields[2])
                process_state = fields[0]
            except (FileNotFoundError, ProcessLookupError):
                continue
            except (OSError, IndexError, ValueError):
                return False
            if process_group == group and process_state != "Z":
                return False
        return True
    except (OSError, KeyError, TypeError, ValueError):
        return False


def compute_execution_identity(run: dict) -> str | None:
    """Return the stable compute identity only with a complete output receipt.

    ``outputs_sha256`` is required evidence, but remains outside the persisted
    identity string so existing adopted rows and completion markers keep their
    identity. Replay compares this digest separately before reusing that row.
    """
    execution = run.get("execution") if isinstance(run, dict) else None
    if not isinstance(execution, dict) or execution.get("kind") != "compute-hosts":
        return None
    required = ("run_id", "meta_sha256", "exit_sha256", "receipt_sha256",
                "outputs_sha256", "contract_sha256")
    if not all(isinstance(execution.get(key), str) and execution[key] for key in required):
        return None
    identity_fields = ("run_id", "meta_sha256", "exit_sha256", "receipt_sha256", "contract_sha256")
    return "compute-hosts:" + ":".join(str(execution[key]) for key in identity_fields)


def compute_execution_observation(run: dict) -> dict:
    """Re-read shared run evidence and make a fresh remote group observation."""
    execution = run.get("execution") if isinstance(run, dict) else None
    if not isinstance(execution, dict) or execution.get("kind") != "compute-hosts":
        return {"state": "unknown", "reason": "compute-run-execution-missing"}
    try:
        import importlib.util
        module_path = Path(__file__).with_name("compute-hosts.py")
        spec = importlib.util.spec_from_file_location("resource_compute_hosts", module_path)
        if spec is None or spec.loader is None:
            raise ImportError("compute-hosts loader unavailable")
        compute = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(compute)
        config = compute.load_config()
        if str(Path(config["run_root"]).resolve(strict=True)) != str(Path(execution["run_root"]).resolve(strict=True)):
            return {"state": "unknown", "reason": "compute-run-root-changed"}
        # A cancelled execution needs its bound identity and empty remote group,
        # not the successful outputs/exit receipt required for adoption.
        options = {"cancelled": True} if run.get("cancel_requested") is True else {}
        return compute.observe_run_quiescence(config, execution["run_id"], expected=execution, **options)
    except (OSError, ValueError, KeyError, TypeError, ImportError, AttributeError) as exc:
        return {"state": "unknown", "reason": "compute-run-observation-unavailable:" + type(exc).__name__}


def is_alive(run: dict, identity_reader=proc_identity) -> bool:
    return classify_identity(run, identity_reader=identity_reader)[0] == "working"


def _atomic_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as out:
            json.dump(payload, out, indent=2, sort_keys=True)
            out.write("\n")
            out.flush()
            os.fsync(out.fileno())
        os.replace(name, path)
        try:
            dfd = os.open(path.parent, os.O_RDONLY)
            try:
                os.fsync(dfd)
            finally:
                os.close(dfd)
        except OSError:
            pass
    finally:
        try:
            os.unlink(name)
        except FileNotFoundError:
            pass


def register_registry(registry, index_path=None, require_existing=True) -> dict:
    registry = Path(registry).expanduser().resolve(strict=False)
    if require_existing:
        data = json.loads(registry.read_text(encoding="utf-8"))
        if not isinstance(data, dict) or data.get("schema_version") != REGISTRY_SCHEMA \
                or not isinstance(data.get("runs"), dict):
            raise ValueError("invalid resource-run registry")
    index = Path(index_path or default_index_path()).expanduser().resolve(strict=False)
    index.parent.mkdir(parents=True, exist_ok=True)
    lock_path = Path(str(index) + ".lock")
    with lock_path.open("a+", encoding="utf-8") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            payload = json.loads(index.read_text(encoding="utf-8")) if index.exists() else {
                "schema_version": INDEX_SCHEMA, "registries": {}
            }
        except (OSError, ValueError, TypeError):
            raise ValueError("malformed resource-run global index")
        if not isinstance(payload, dict) or payload.get("schema_version") != INDEX_SCHEMA \
                or not isinstance(payload.get("registries"), dict):
            raise ValueError("invalid resource-run global index")
        key = hashlib.sha256(str(registry).encode("utf-8")).hexdigest()
        now = time.time()
        old = payload["registries"].get(key)
        payload["registries"][key] = {
            "path": str(registry),
            "registered_at": old.get("registered_at", now) if isinstance(old, dict) else now,
            "updated_at": now,
        }
        _atomic_json(index, payload)
    return payload["registries"][key]


def strict_json_loads(data):
    """Reject ambiguous object keys before any identity can be overwritten."""
    def unique(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError(f"duplicate-json-key:{key}")
            result[key] = value
        return result
    return json.loads(data, object_pairs_hook=unique)


def indexed_paths(index_path=None) -> tuple[list[Path], list[dict]]:
    index = Path(index_path or default_index_path())
    diagnostics = []
    try:
        payload = strict_json_loads(index.read_text(encoding="utf-8"))
        records = payload.get("registries") if isinstance(payload, dict) else None
        if payload.get("schema_version") != INDEX_SCHEMA or not isinstance(records, dict):
            raise ValueError("invalid-index-schema")
    except FileNotFoundError:
        return [], diagnostics
    except Exception as exc:
        return [], [{"kind": "malformed-index", "path": str(index), "error": str(exc)}]
    paths = []
    seen = set()
    for key, record in records.items():
        raw = record.get("path") if isinstance(record, dict) else None
        if not isinstance(raw, str) or not raw:
            diagnostics.append({"kind": "malformed-index-entry", "entry": str(key)})
            continue
        path = Path(raw).expanduser()
        if not path.is_absolute() or ".." in path.parts:
            diagnostics.append({"kind": "malformed-index-entry", "entry": str(key), "path": raw})
            continue
        marker = str(path)
        if marker not in seen:
            seen.add(marker)
            paths.append(path)
    return paths, diagnostics


def supervised_caller():
    """Return the indexed local supervised run whose payload started this process."""
    run_id = os.environ.get("HEARTING_RESOURCE_RUN_ID")
    raw_registry = os.environ.get("HEARTING_RESOURCE_REGISTRY")
    if not run_id or not raw_registry:
        return None
    registry = Path(raw_registry)
    try:
        if (not registry.is_absolute() or str(registry) != raw_registry
                or registry.resolve(strict=True) != registry or registry not in indexed_paths()[0]):
            return None
        source, data = read_registry_source(registry)
        if not data or source.get("resolved_path") != raw_registry:
            return None
        document = strict_json_loads(data)
        run = document["runs"][run_id]
        if (document.get("schema_version") != REGISTRY_SCHEMA or run.get("run_id") != run_id
                or run.get("resource_policy") != "supervised-owner" or run.get("status") != "running"
                or type(run.get("pid")) is not int or not run.get("pid_namespace")
                or not isinstance(run.get("jobs"), str) or not run["jobs"]
                or classify_identity(run)[2] != "exact-identity-match"):
            return None

        # The environment locates a record. Only a live process chain reaching
        # the recorded wrapper at its exact birth proves who called from it.
        caller_pid = os.getpid()
        pid = caller_pid
        wrapper_pid = run["pid"]
        expected_env = {
            b"HEARTING_RESOURCE_RUN_ID=": os.fsencode(run_id),
            b"HEARTING_RESOURCE_REGISTRY=": os.fsencode(raw_registry),
            b"AGENT_DISPATCH_JOBS=": os.fsencode(run["jobs"]),
        }
        previous_start = None
        for _ in range(64):
            proc = process_row.row(pid)
            if not proc or proc["state"] in {"Z", "X"} or proc["uid"] != os.geteuid():
                return None
            start = int(proc["start"])
            if previous_start is not None and start > previous_start:
                return None
            if pid == wrapper_pid:
                if (pid == caller_pid or proc["start"] != str(run["starttime"])
                        or process_row.process_namespace_identity(pid) != run["pid_namespace"]):
                    return None
            if pid != caller_pid:
                environ = process_row.environ(pid)
                if environ is None:
                    return None
                for prefix, value in expected_env.items():
                    entries = [entry for entry in environ if entry.startswith(prefix)]
                    if (entries or pid == wrapper_pid) and entries != [prefix + value]:
                        return None
            if pid == wrapper_pid:
                return (registry, run) if classify_identity(run)[2] == "exact-identity-match" else None
            if proc["parent"] <= 1 or proc["parent"] == pid:
                return None
            pid, previous_start = proc["parent"], start
    except (OSError, ValueError, TypeError, KeyError, AttributeError, RuntimeError):
        return None
    return None


_REGISTRY_GENERATIONS = {}
_REGISTRY_GENERATION_LIMIT = 1024
_REGISTRY_GENERATION_MAX_BYTES = 4 * 1024 * 1024


def read_registry_source(path: Path) -> tuple[dict, bytes | None]:
    """Read once with path identity; only ordinary ENOENT is a negative fact.

    Inspect links before resolving so a dangling link cannot become a missing
    ordinary target. Directory identity (not mtime) also detects ancestor swaps.
    """
    path = path.expanduser().absolute()
    parents = []
    current = Path(path.anchor)
    for part in path.parts[1:]:
        current = current / part
        try:
            info = current.lstat()
        except FileNotFoundError:
            return {"kind": "missing", "path": str(path), "missing_at": str(current),
                    "reason": "missing-registry", "ancestors": parents}, None
        entry = {"path": str(current), "device": info.st_dev, "inode": info.st_ino}
        if stat.S_ISLNK(info.st_mode):
            entry["link"] = os.readlink(current)
            try:
                target = current.resolve(strict=True)
            except (OSError, RuntimeError) as exc:
                raise ValueError(f"registry-link-unverifiable:{current}") from exc
            entry["target"] = str(target)
        if current != path:
            if not (stat.S_ISDIR(info.st_mode) or "link" in entry and current.is_dir()):
                raise ValueError(f"registry-ancestor-not-directory:{current}")
            parents.append(entry)
    # A link-free path whose regular leaf keeps its full generation since a
    # verified read names the same bytes; reuse them instead of re-reading NFS.
    generation = (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
    if (stat.S_ISREG(info.st_mode) and ".." not in path.parts
            and not any("link" in item for item in (*parents, entry))):
        cached = _REGISTRY_GENERATIONS.get(str(path))
        if cached is not None and cached[0] == generation:
            digest, data = cached[1], cached[2]
            return {"kind": "file", "path": str(path), "resolved_path": str(path),
                    "device": info.st_dev, "inode": info.st_ino, "ancestors": parents,
                    "leaf": entry, "sha256": digest, "size": len(data)}, data
    resolved = path.resolve(strict=True)
    # NONBLOCK also prevents a raced FIFO replacement from hanging the scan.
    fd = os.open(resolved, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    with os.fdopen(fd, "rb") as stream:
        first = os.fstat(stream.fileno())
        if not stat.S_ISREG(first.st_mode):
            raise ValueError(f"registry-not-file:{path}")
        data = stream.read()
        last = os.fstat(stream.fileno())
    signature = lambda value: (value.st_dev, value.st_ino, value.st_size, value.st_mtime_ns, value.st_ctime_ns)
    if signature(first) != signature(last) or signature(last) != signature(resolved.stat()):
        raise ValueError(f"registry-changed-during-read:{path}")
    # The logical path and each ancestor must still name the object just read.
    for observed in [*parents, entry]:
        current_path = Path(observed["path"])
        current_info = current_path.lstat()
        if (current_info.st_dev, current_info.st_ino) != (observed["device"], observed["inode"]):
            raise ValueError(f"registry-path-changed-during-read:{path}")
        if "link" in observed and (os.readlink(current_path) != observed["link"]
                or str(current_path.resolve(strict=True)) != observed["target"]):
            raise ValueError(f"registry-link-changed-during-read:{path}")
    if path.resolve(strict=True) != resolved:
        raise ValueError(f"registry-path-changed-during-read:{path}")
    digest = "sha256:" + hashlib.sha256(data).hexdigest()
    if (str(resolved) == str(path) and len(data) <= _REGISTRY_GENERATION_MAX_BYTES
            and not any("link" in item for item in (*parents, entry))):
        if len(_REGISTRY_GENERATIONS) >= _REGISTRY_GENERATION_LIMIT and str(path) not in _REGISTRY_GENERATIONS:
            _REGISTRY_GENERATIONS.pop(next(iter(_REGISTRY_GENERATIONS)))
        _REGISTRY_GENERATIONS[str(path)] = (
            (last.st_dev, last.st_ino, last.st_size, last.st_mtime_ns, last.st_ctime_ns), digest, data)
    return {"kind": "file", "path": str(path), "resolved_path": str(resolved),
            "device": last.st_dev, "inode": last.st_ino, "ancestors": parents,
            "leaf": entry, "sha256": digest,
            "size": len(data)}, data


def _boot_epoch() -> float | None:
    return passive_memo('boot-epoch', _read_boot_epoch)


def _read_boot_epoch() -> float | None:
    try:
        for line in Path("/proc/stat").read_text(encoding="utf-8").splitlines():
            if line.startswith("btime "):
                return float(line.split()[1])
    except (OSError, ValueError, IndexError):
        pass
    return None


def _start_epoch(run: dict) -> float | None:
    value = run.get("started_at")
    if isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0:
        return float(value)
    try:
        boot = _boot_epoch()
        return boot + float(run["starttime"]) / float(os.sysconf("SC_CLK_TCK")) if boot else None
    except (KeyError, TypeError, ValueError, OSError):
        return None


def normalize_run(run_id: str, run: dict, registry: Path, identity_reader=proc_identity,
                  now=None) -> dict:
    now = time.time() if now is None else float(now)
    execution = run.get("execution") if isinstance(run, dict) else None
    if isinstance(execution, dict) and execution.get("kind") == "compute-hosts":
        # Status display consumes the already-recorded remote receipt. Authority
        # decisions use the explicit fresh observer and never probe local /proc.
        receipt_state = execution.get("receipt_state")
        liveness = "working" if receipt_state == "running" else (
            "exited" if receipt_state == "finished" else "stale")
        current, reason = None, "compute-hosts-recorded-receipt"
    else:
        liveness, current, reason = classify_identity(run, identity_reader=identity_reader)
    cwd = run.get("cwd") if isinstance(run.get("cwd"), str) else ""
    log_path = run.get("log") or run.get("log_path")
    log_updated_at = None
    log_mtime = None
    log_size = None
    if isinstance(log_path, str) and log_path:
        try:
            log_stat = Path(log_path).stat()
            log_mtime = log_stat.st_mtime
            log_size = log_stat.st_size
            if log_stat.st_size > 0:
                log_updated_at = log_mtime
        except OSError:
            pass
    started_at = _start_epoch(run)
    end = now if liveness == "working" else (
        run.get("ended_at") if isinstance(run.get("ended_at"), (int, float)) else log_mtime
    )
    elapsed_min = max(0, int((float(end) - started_at) / 60)) if started_at and end else None
    training_progress = None
    remote_training = []
    local_placement = None
    from resource_progress import read_progress
    progress = read_progress({**run, "run_id": str(run_id)}, now)
    if liveness == "working" and run.get("resource_policy") != FILE_WAIT_POLICY:
        from resource_progress import collect as collect_progress, remote_candidates
        from resource_placement import observe as observe_placement
        local_placement = observe_placement({**run, "run_id": str(run_id)})
        training_progress = collect_progress(run, registry, now)
        remote_training = remote_candidates(run, registry, now)
    experiment_observation = None
    artifact_root = run.get("artifact_root")
    if not artifact_root and isinstance(run.get("route"), str):
        try:
            route_path = Path(run["route"])
            if route_path.is_absolute() and not route_path.is_symlink():
                scope = _PASSIVE_READ.get()
                route_doc = (passive_memo(('route-document', os.fspath(route_path)),
                             lambda: scope['cache'].route_document(route_path)) if scope is not None
                             else json.loads(route_path.read_text(encoding="utf-8")))
                if (not run.get("route_id") or route_doc.get("route_id") == run.get("route_id")):
                    artifact_root = route_doc.get("artifact_root")
        except (OSError, ValueError, TypeError):
            pass
    observation_meta = run.get("observation") if isinstance(run.get("observation"), dict) else {}
    has_source_bindings = isinstance(observation_meta.get("source_bindings"), list) \
        and bool(observation_meta.get("source_bindings"))
    if (artifact_root or run.get("output_dir")
            or (training_progress and training_progress.get("directory"))
            or has_source_bindings or liveness == "stale"):
        from resource_progress import read_experiment_observation
        observation_rows = []
        if training_progress and training_progress.get("directory"):
            observation_rows.append((training_progress.get("directory"),
                training_progress.get("arm") or training_progress.get("pid"),
                training_progress.get("row_started_at")))
        for candidate in remote_training:
            if candidate.get("directory"):
                observation_rows.append((candidate["directory"],
                    candidate.get("arm") or candidate.get("compute_run_id") or candidate.get("pid"),
                    candidate.get("row_started_at")))
        if not observation_rows and run.get("output_dir"):
            observation_rows.append((run["output_dir"], run.get("row_id") or "run", started_at))
        if not observation_rows and (liveness == "working" or has_source_bindings):
            observation_rows.append((None, run.get("row_id") or "run", started_at))
        elif not observation_rows and liveness == "stale":
            # A prior exact observation can outlive local process visibility.
            # The bounded reader derives the state path from run/process/
            # execution/row identity and never creates state; retain only
            # exact state that already contains source or admission history.
            candidate_run = {**run, "run_id": str(run_id), "artifact_root": artifact_root}
            row_key = run.get("row_id") or "run"
            result = read_experiment_observation(candidate_run, registry, str(row_key))
            if (result and result.get("available")
                    and result.get("has_persisted_observation")):
                experiment_observation = result
        for metric_root, row_key, row_start in observation_rows:
            candidate_run = {**run, "run_id": str(run_id), "artifact_root": artifact_root}
            if row_start is None and str(row_key) != "run":
                candidate_run.pop("started_at", None)
            else:
                candidate_run["started_at"] = row_start if row_start is not None else started_at
            result = read_experiment_observation(candidate_run, registry, str(row_key))
            if result and result.get("available"):
                experiment_observation = result
    public_observation = None
    if artifact_root:
        from resource_progress import read_public_run_record
        public_observation = read_public_run_record(artifact_root, str(run_id))
    return {
        "job_type": "resource", "resource_class": "lab", "run_id": str(run_id),
        "resource_policy": run.get("resource_policy"), "observer_of": run.get("observer_of"),
        "wait_files": run.get("wait_files"),
        "cwd": cwd, "elapsed_min": elapsed_min, "liveness": liveness,
        "pid": run.get("pid"), "starttime": run.get("starttime"),
        "command_hash": run.get("command_hash"), "process_group": run.get("process_group"),
        "pid_namespace": run.get("pid_namespace"),
        "execution": execution,
        "compute_run_id": execution.get("run_id") if isinstance(execution, dict) else None,
        "compute_host": execution.get("host") if isinstance(execution, dict) else None,
        "command": (run["command"] if isinstance(run.get("command"), list)
                    and all(isinstance(arg, str) for arg in run["command"]) else None),
        "registry_status": run.get("status"), "registry_path": str(registry),
        "log_path": log_path, "log_updated_at": log_updated_at, "log_size": log_size,
        "route": run.get("route"), "node": run.get("node"),
        # Root-scoped quiescence consumes these as additive attribution inputs.
        # Existing resource-runner rows carry only route/node; newer ad-hoc
        # registrars may carry an explicit root or the route's expected identity.
        "artifact_root": artifact_root,
        "route_file": run.get("route_file"),
        "route_id": run.get("route_id"), "route_hash": run.get("route_hash"),
        "route_node": run.get("route_node"),
        "config_ref": run.get("config_ref"), "config_sha256": run.get("config_sha256"),
        "source_commit": run.get("source_commit"), "source_dirty": run.get("source_dirty"),
        "source_git_state": run.get("source_git_state"), "started_at": started_at,
        "training_progress": training_progress,
        "experiment_observation": experiment_observation,
        "experiment_run_record": public_observation,
        "progress_file": run.get("progress_file"), "progress": progress,
        "remote_training": remote_training,
        "local_placement": local_placement,
        # Tracked-workflow projection (OPERATIONS §5.12): a resource row must expose why
        # it ended and who owns it, not just whether a PID is still there.
        "workflow_state": run.get("workflow_state"),
        "exit_code": run.get("exit_code"),
        "ended_at": run.get("ended_at") if isinstance(run.get("ended_at"), (int, float)) else None,
        "failure_class": run.get("failure_class"),
        "parent_attempt_id": run.get("parent_attempt_id"),
        "sentinel": run.get("sentinel"),
        "state_evidence": {"reason": reason, "current_identity": current},
    }


def observe_run_if_due(run_id: str, run: dict, registry: Path, *, now=None,
                       interval_seconds=60.0):
    """Advance local observation from the explicit supervisor polling owner."""
    now = time.time() if now is None else float(now)
    view = normalize_run(run_id, run, Path(registry), identity_reader=proc_identity, now=now)
    from resource_progress import observe_experiment
    artifact_root = view.get("artifact_root")
    observation_meta = run.get("observation") if isinstance(run.get("observation"), dict) else {}
    has_source_bindings = isinstance(observation_meta.get("source_bindings"), list) \
        and bool(observation_meta.get("source_bindings"))
    prior_observation = view.get("experiment_observation")
    has_persisted_observation = (view.get("liveness") == "stale"
        and isinstance(prior_observation, dict)
        and prior_observation.get("has_persisted_observation") is True)
    if not (artifact_root or run.get("output_dir")
            or (view.get("training_progress") or {}).get("directory")
            or has_source_bindings or has_persisted_observation):
        return view
    started_at = view.get("started_at")
    if view.get("liveness") == "stale":
        # The host-local boot clock cannot anchor an unverified or foreign
        # process namespace. Preserve only an explicit registry row clock.
        recorded_start = run.get("started_at")
        started_at = (recorded_start if isinstance(recorded_start, (int, float))
                      and not isinstance(recorded_start, bool) else None)
    progress = view.get("progress")
    training_progress = view.get("training_progress")
    remote_training = view.get("remote_training") or []
    observation_rows = []
    if training_progress and training_progress.get("directory"):
        observation_rows.append((training_progress.get("directory"),
            training_progress.get("arm") or training_progress.get("pid"),
            training_progress.get("row_started_at"), progress if len(remote_training) == 0 else None))
    for candidate in remote_training:
        if candidate.get("directory"):
            observation_rows.append((candidate["directory"],
                candidate.get("arm") or candidate.get("compute_run_id") or candidate.get("pid"),
                candidate.get("row_started_at"), None))
    if not observation_rows and run.get("output_dir"):
        observation_rows.append((run["output_dir"], run.get("row_id") or "run", started_at, progress))
    if not observation_rows and (view.get("liveness") in {"working", "exited"}
                                 or has_source_bindings or has_persisted_observation):
        observation_rows.append((None, run.get("row_id") or "run", started_at, progress))
    for metric_root, row_key, row_start, row_progress in observation_rows:
        candidate_run = {**run, "run_id": str(run_id), "artifact_root": artifact_root}
        if row_start is None and str(row_key) != "run":
            candidate_run.pop("started_at", None)
        else:
            candidate_run["started_at"] = row_start if row_start is not None else started_at
        final = False
        execution = run.get("execution") if isinstance(run.get("execution"), dict) else {}
        if view.get("liveness") != "working" and execution.get("kind") != "compute-hosts":
            # Process disappearance is not an execution result. Reuse the existing
            # lifecycle authority, which requires its exact exit/sentinel (or its
            # positive never-started classification) before this writer can finalize.
            try:
                from route_authority import resource_predecessor_finished
                final = bool(resource_predecessor_finished(run))
            except Exception:  # noqa: BLE001 -- observation cannot alter run lifecycle
                final = False
        if not final:
            # A lifecycle row may carry a provisional end timestamp after an
            # unverifiable disappearance. Keep that out of the experiment view
            # until the existing exact-terminal authority confirms completion.
            candidate_run.pop("ended_at", None)
        elif run.get("status") in {None, "running"}:
            # Its own exit record proved this end; the row takes that record over only when
            # somebody settles it, a few seconds or an hour later. The result is known now.
            from dispatch_resource_wait import supervisor
            code = supervisor().runner().read_sentinel(run.get("sentinel"))
            if code is not None:
                candidate_run.update(exit_code=code, status="succeeded" if code == 0 else "failed")
        public_status = view.get("liveness")
        if not final and public_status == "exited":
            # Process absence without its exact exit evidence leaves the result
            # unknown; liveness alone is not a terminal experiment status.
            public_status = "unknown"
        observe_experiment(candidate_run, Path(registry), now, root=metric_root,
            row_key=str(row_key), started_at=row_start,
            planned_seconds=run.get("planned_seconds"),
            progress=({key: row_progress.get(key) for key in
                       ("completed", "total", "unit", "updated_at", "age_s")
                       if key in row_progress} if isinstance(row_progress, dict) else None),
            final=final,
            status=((candidate_run.get("status") if candidate_run.get("status") not in {None, "running"}
                     else view.get("liveness")) if final else public_status),
            poll_interval_seconds=interval_seconds,
            # The process identity was just confirmed live: the observer is watching it.
            alive=not final and view.get("liveness") == "working",
            gone=not final and (view.get("state_evidence") or {}).get("reason") in PROCESS_GONE_REASONS)
    return normalize_run(run_id, run, Path(registry), identity_reader=proc_identity, now=now)


def scan(index_path=None, identity_reader=proc_identity, now=None,
         observed_sources: list[dict] | None = None, keep=None) -> tuple[list[dict], list[dict]]:
    """``keep(run)`` skips normalizing runs a scoped caller will not show (the count is
    left on ``scan.last_skipped``); ``keep=None`` reads every run."""
    paths, diagnostics = indexed_paths(index_path)
    rows = []
    skipped = 0
    for registry in paths:
        try:
            source, data = read_registry_source(registry)
            if observed_sources is not None:
                observed_sources.append(source)
            if data is None:
                diagnostics.append({"kind": "missing-registry", "path": str(registry),
                                    "reason": "registered-path-absent", "blocking": False})
                continue
            payload = passive_parse(('registry', str(registry)), data,
                                    (strict_json_loads,), lambda: strict_json_loads(data))
            runs = payload.get("runs") if isinstance(payload, dict) else None
            if payload.get("schema_version") != REGISTRY_SCHEMA or not isinstance(runs, dict):
                raise ValueError("invalid-registry-schema")
        except Exception as exc:
            diagnostics.append({"kind": "malformed-registry", "path": str(registry),
                                "error": str(exc)})
            continue
        for run_id, run in runs.items():
            try:
                if not isinstance(run_id, str) or not isinstance(run, dict):
                    raise ValueError("invalid-run-row")
                if keep is not None and not keep(run):
                    skipped += 1
                    continue
                rows.append(normalize_run(run_id, run, registry, identity_reader, now))
            except Exception as exc:
                diagnostics.append({"kind": "malformed-run", "path": str(registry),
                                    "run_id": str(run_id), "error": str(exc)})
    scan.last_skipped = skipped
    return rows, diagnostics


scan.last_skipped = 0


def counts(index_path=None) -> dict:
    rows, diagnostics = scan(index_path=index_path)
    missing = sum(row.get("kind") == "missing-registry" for row in diagnostics)
    result = {"working": 0, "stale": 0, "exited": 0,
              "malformed": len(diagnostics) - missing, "missing": missing}
    for row in rows:
        if row["liveness"] in result:
            result[row["liveness"]] += 1
    return result


def main(argv=None) -> int:
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="command", required=True)
    p_count = sub.add_parser("counts")
    p_count.add_argument("--index")
    p_count.add_argument("--format", choices=("json", "shell"), default="json")
    args = parser.parse_args(argv)
    if args.command == "counts":
        result = counts(args.index)
        if args.format == "shell":
            for key in ("working", "stale", "exited", "malformed"):
                print(f"{key}={result[key]}")
        else:
            print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
