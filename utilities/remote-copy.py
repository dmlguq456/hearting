#!/usr/bin/env python3
"""Restore checks on a local copy without the remote; a remote full copy only inside a provider-enforced budget.

``hearting run remote-copy isolate [--cwd DIR] [--writable DIR]... [--read PATH]... [--keep-env NAME]... -- CMD...``
    Runs CMD and every process it starts in an OS network namespace that holds only loopback
    (bubblewrap ``--unshare-net``), with an allow-listed environment and an empty private HOME,
    so a local restore check reaches no production service and sees no production credential.
    The namespace is probed first. Where bubblewrap cannot nest but this process's own namespace
    already holds loopback alone (a Codex workspace sandbox), that observation is used instead
    (``inherited-netns``: the HOME variable is private, the person's files stay readable by path).
    When neither can be confirmed CMD does not run (``isolation-unavailable``, exit 4). Nothing is
    ever reported isolated that was not.

``hearting run remote-copy fetch --provider P --organization O --target T -- CMD...``
    The one managed way to pull a full remote copy. Before CMD starts, under one lock per
    provider and organization, the quota reader the person configured for that provider and
    organization (``${XDG_CONFIG_HOME:-$HOME/.config}/hearting/remote-copy.json``) is run and
    must report, for the same provider, organization and target, in bytes: the billing period,
    the remaining amount, when it was observed, and the transfer cap the provider itself
    enforces for this operation (``enforced_cap_bytes``). CMD starts only when that cap fits in
    the remaining amount less every reservation still held in the organization and the margin.
    Otherwise nothing remote is called (exit 3). A reservation ends with CMD and is released only
    by a later reading observed at least ``settle_lag_seconds`` after that end, so a retry with
    another client, or a second run at the same time, counts against the same budget.

``hearting run remote-copy status``
    Prints the reservations kept per organization.

A general consent to a restore test is not consent to charges, overage or a read stop, and no
option skips the judgment. Without a reader and an enforced cap the remote copy stays closed and
only the local part runs. The guarantee covers what runs through this tool; Hearting does not
block the person's other work, shells outside Hearting, or other users of the organization
(stage-dispatch ``REMOTE-COPY-CONTRACT``).
"""
from __future__ import annotations

import argparse
import contextlib
import datetime
import fcntl
import hashlib
import json
import os
from pathlib import Path
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
import uuid

SCHEMA_VERSION = 1
EXIT_USAGE = 2
EXIT_REFUSED = 3
EXIT_UNAVAILABLE = 4
DEFAULT_MAX_AGE_SECONDS = 300
DEFAULT_SETTLE_LAG_SECONDS = 600
DEFAULT_READER_TIMEOUT_SECONDS = 20
CLOCK_SKEW_SECONDS = 60
MAX_READER_OUTPUT = 64 * 1024
MAX_CONFIG_BYTES = 256 * 1024
ENV_KEEP = ("PATH", "LANG", "LANGUAGE", "LC_ALL", "LC_CTYPE", "LC_MESSAGES", "TERM", "TZ",
            "PYTHONDONTWRITEBYTECODE", "PYTHONIOENCODING")
PRIVATE_HOME = "/tmp/home"


class Refusal(Exception):
    """A typed refusal: the reason token and the facts behind it."""

    def __init__(self, reason, **facts):
        super().__init__(reason)
        self.reason = reason
        self.facts = facts


def _now():
    return time.time()


def _iso(seconds):
    return datetime.datetime.fromtimestamp(seconds, datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_time(value, field):
    if not isinstance(value, str) or not value.strip():
        raise Refusal("quota-reading-invalid", field=field)
    try:
        moment = datetime.datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        raise Refusal("quota-reading-invalid", field=field) from None
    if moment.tzinfo is None:
        raise Refusal("quota-reading-invalid", field=field, detail="time without a zone")
    return moment.timestamp()


def _whole(value, field, *, positive=False):
    if type(value) is not int or value < (1 if positive else 0):
        raise Refusal("quota-reading-invalid", field=field)
    return value


OVERRIDES = ("REMOTE_COPY_CONFIG", "REMOTE_COPY_STATE", "REMOTE_COPY_BWRAP")


def _emit(receipt, path=None):
    overrides = sorted(name for name in OVERRIDES if name in os.environ)
    if overrides:
        receipt = {**receipt, "overrides": overrides}
    line = json.dumps(receipt, ensure_ascii=False, sort_keys=True)
    print("remote-copy: " + line, file=sys.stderr, flush=True)
    if path:
        Path(path).write_text(line + "\n", encoding="utf-8")


# --------------------------------------------------------------------------- isolate

def _bwrap():
    configured = os.environ.get("REMOTE_COPY_BWRAP")
    if configured is not None:
        return configured if configured and os.access(configured, os.X_OK) else None
    return shutil.which("bwrap")


def _covers(root, path):
    try:
        Path(path).relative_to(root)
        return True
    except ValueError:
        return False


def sandbox_argv(bwrap, *, cwd, writable=(), reads=(), keep_env=(), environ=None):
    """The bubblewrap prefix: no network but loopback, no inherited environment, an empty HOME.

    ``/tmp`` and ``/run`` are empty too: a network namespace does not stop a file socket (the
    session bus, a docker socket, a local proxy), so the usual places for them are hidden. A
    file socket kept elsewhere stays reachable, and the receipt says so (``unix_sockets``)."""
    environ = os.environ if environ is None else environ
    home = Path(environ.get("HOME") or str(Path.home())).resolve(strict=False)
    binds = [Path(cwd).resolve(strict=True), *(Path(p).resolve(strict=True) for p in writable)]
    for root in binds:
        if root == Path("/") or _covers(root, home):
            raise Refusal("isolation-root-covers-home", root=str(root))
    argv = [bwrap, "--die-with-parent", "--new-session", "--unshare-net", "--unshare-ipc",
            "--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc", "--tmpfs", "/tmp", "--tmpfs", "/run"]
    if home != Path("/") and home.is_dir():
        # The person's HOME holds CLI settings and tokens: an empty one stands in its place.
        argv += ["--tmpfs", str(home)]
    for path in reads:
        shown = Path(os.path.abspath(path))
        if not os.path.lexists(shown):
            raise Refusal("isolation-read-missing", path=str(shown))
        argv += ["--ro-bind", str(shown), str(shown)]
    for root in binds:
        argv += ["--bind", str(root), str(root)]
    argv += ["--dir", PRIVATE_HOME, "--clearenv"]
    for name in (*ENV_KEEP, *keep_env):
        if name in environ and name != "HOME":
            argv += ["--setenv", name, environ[name]]
    argv += ["--setenv", "HOME", PRIVATE_HOME, "--setenv", "TMPDIR", "/tmp", "--chdir", str(binds[0])]
    return argv


_PROBE = 'tail -n +3 /proc/net/dev | cut -d: -f1 | tr -d " "; echo "--home--"; ls -A "$HOME"'


def probe(prefix):
    """What the namespace actually holds: its network interfaces and HOME entries, or None."""
    try:
        done = subprocess.run([*prefix, "--", "/bin/sh", "-c", _PROBE], capture_output=True,
                              text=True, timeout=20)
    except (OSError, subprocess.SubprocessError):
        return None
    if done.returncode != 0 or "--home--" not in done.stdout.splitlines():
        return None
    lines = done.stdout.splitlines()
    split = lines.index("--home--")
    return {"interfaces": sorted(line for line in lines[:split] if line),
            "home": [line for line in lines[split + 1:] if line]}


def current_interfaces(path="/proc/self/net/dev"):
    """The network interfaces this process's own namespace holds, or None when unreadable."""
    try:
        lines = Path(path).read_text().splitlines()[2:]
    except OSError:
        return None
    return sorted(line.split(":", 1)[0].strip() for line in lines if ":" in line)


def _inherited_env(keep_env, home, environ=None):
    environ = os.environ if environ is None else environ
    env = {name: environ[name] for name in (*ENV_KEEP, *keep_env) if name in environ and name != "HOME"}
    env.update(HOME=home, TMPDIR=home)
    return env


def isolate(args):
    receipt = {"schema_version": SCHEMA_VERSION, "action": "isolate", "command": args.command[0]}
    bwrap = _bwrap()
    cwd = args.cwd or os.getcwd()
    prefix = unavailable = None
    try:
        if bwrap:
            prefix = sandbox_argv(bwrap, cwd=cwd, writable=args.writable, reads=args.read, keep_env=args.keep_env)
            seen = probe(prefix)
            if seen is None:
                prefix, unavailable = None, "the network namespace could not be started"
            elif seen.get("interfaces") != ["lo"]:
                raise Refusal("isolation-unavailable", detail="interfaces other than loopback",
                              interfaces=seen.get("interfaces"))
            elif seen.get("home"):
                raise Refusal("isolation-unavailable", detail="private HOME is not empty")
        else:
            unavailable = "bubblewrap (bwrap) not found"
        if prefix is None:
            # bubblewrap cannot nest inside some sandboxes (a Codex workspace sandbox): this
            # process's own namespace may already hold loopback alone. Observed, it is used.
            own = current_interfaces()
            if own != ["lo"]:
                raise Refusal("isolation-unavailable", detail=unavailable, interfaces=own)
            Path(cwd).resolve(strict=True)
            try:
                private_home = tempfile.mkdtemp(prefix="remote-copy-home-")
            except OSError:
                private_home = tempfile.mkdtemp(prefix="remote-copy-home-", dir=cwd)
    except Refusal as refusal:
        receipt.update(outcome="refused", reason=refusal.reason, **refusal.facts, ran=False)
        _emit(receipt, args.receipt)
        return EXIT_UNAVAILABLE
    except OSError as exc:
        receipt.update(outcome="refused", reason="isolation-unavailable", detail=str(exc), ran=False)
        _emit(receipt, args.receipt)
        return EXIT_UNAVAILABLE
    receipt.update(network_interfaces=["lo"], environment="allow-list", kept_env=sorted(set(args.keep_env)), ran=True)
    if prefix is not None:
        receipt.update(isolation="os-netns", home="private-empty", unix_sockets="run-and-tmp-hidden")
        done = subprocess.run([*prefix, "--", *args.command])
    else:
        # The person's files stay readable by path here; only the HOME variable is private.
        receipt.update(isolation="inherited-netns", home="private-env", unix_sockets="host",
                       private_home=private_home, bwrap=unavailable)
        try:
            done = subprocess.run(args.command, cwd=cwd, env=_inherited_env(args.keep_env, private_home))
        finally:
            shutil.rmtree(private_home, ignore_errors=True)
    receipt.update(outcome="ran", exit_code=done.returncode)
    _emit(receipt, args.receipt)
    return done.returncode


# --------------------------------------------------------------------------- fetch

def config_path():
    override = os.environ.get("REMOTE_COPY_CONFIG")
    if override:
        return Path(override).expanduser()
    root = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(root).expanduser() / "hearting" / "remote-copy.json"


def state_root():
    override = os.environ.get("REMOTE_COPY_STATE")
    if override:
        return Path(override).expanduser()
    root = os.environ.get("XDG_STATE_HOME") or str(Path.home() / ".local" / "state")
    return Path(root).expanduser() / "hearting" / "remote-copy"


def provider_entry(provider, organization):
    """The person's configured reader for this provider and organization, or a refusal."""
    path = config_path()
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        raise Refusal("quota-source-unknown", config=str(path), detail="no remote-copy configuration") from None
    except OSError as exc:
        raise Refusal("quota-source-unknown", config=str(path), detail=str(exc)) from None
    if len(raw) > MAX_CONFIG_BYTES:
        raise Refusal("quota-source-unknown", config=str(path), detail="configuration too large")
    try:
        value = json.loads(raw)
    except ValueError:
        raise Refusal("quota-source-unknown", config=str(path), detail="configuration is not JSON") from None
    rows = value.get("providers") if isinstance(value, dict) and value.get("schema_version") == 1 else None
    if not isinstance(rows, list):
        raise Refusal("quota-source-unknown", config=str(path), detail="no providers list")
    matches = [row for row in rows if isinstance(row, dict) and row.get("provider") == provider
               and row.get("organization") == organization]
    if len(matches) != 1:
        raise Refusal("quota-source-unknown", config=str(path),
                      detail="no single reader for this provider and organization")
    entry = matches[0]
    reader = entry.get("quota_reader")
    if not isinstance(reader, list) or not reader or not all(isinstance(part, str) and part for part in reader):
        raise Refusal("quota-source-unknown", config=str(path), detail="quota_reader is not an argv list")

    def bounded(name, default, low, high):
        # A margin has no default: it is the production use the transfer must leave room for.
        number = entry.get(name, default)
        if type(number) is not int or not low <= number <= high:
            raise Refusal("quota-source-unknown", config=str(path), detail=f"{name} missing or out of range")
        return number
    return {"quota_reader": reader,
            "max_age_seconds": bounded("max_age_seconds", DEFAULT_MAX_AGE_SECONDS, 1, 3600),
            "settle_lag_seconds": bounded("settle_lag_seconds", DEFAULT_SETTLE_LAG_SECONDS, 0, 7 * 86400),
            "reserve_margin_bytes": bounded("reserve_margin_bytes", None, 0, 1 << 62),
            "reader_timeout_seconds": bounded("reader_timeout_seconds", DEFAULT_READER_TIMEOUT_SECONDS, 1, 300)}


def read_quota(entry, provider, organization, target, now):
    """Run the configured reader and return its checked reading, or a refusal."""
    env = {**os.environ, "REMOTE_COPY_PROVIDER": provider, "REMOTE_COPY_ORGANIZATION": organization,
           "REMOTE_COPY_TARGET": target}
    try:
        done = subprocess.run(entry["quota_reader"], env=env, capture_output=True,
                              timeout=entry["reader_timeout_seconds"])
    except (OSError, subprocess.SubprocessError) as exc:
        raise Refusal("quota-read-failed", detail=type(exc).__name__) from None
    if done.returncode != 0:
        raise Refusal("quota-read-failed", detail=f"reader exit {done.returncode}")
    if len(done.stdout) > MAX_READER_OUTPUT:
        raise Refusal("quota-read-failed", detail="reader output too large")
    try:
        reading = json.loads(done.stdout)
    except ValueError:
        raise Refusal("quota-read-failed", detail="reader output is not JSON") from None
    if not isinstance(reading, dict):
        raise Refusal("quota-read-failed", detail="reader output is not an object")
    for name, want in (("provider", provider), ("organization", organization), ("target", target)):
        if reading.get(name) != want:
            raise Refusal("quota-target-mismatch", field=name, expected=want, read=reading.get(name))
    if reading.get("unit") != "bytes":
        raise Refusal("quota-unit-unsupported", unit=reading.get("unit"))
    observed = _parse_time(reading.get("observed_at"), "observed_at")
    start = _parse_time(reading.get("period_start"), "period_start")
    end = _parse_time(reading.get("period_end"), "period_end")
    remaining = _whole(reading.get("remaining_bytes"), "remaining_bytes")
    age = now - observed
    if age > entry["max_age_seconds"] or age < -CLOCK_SKEW_SECONDS:
        raise Refusal("quota-stale", observed_at=_iso(observed), age_seconds=int(age),
                      max_age_seconds=entry["max_age_seconds"])
    if not start <= now < end:
        raise Refusal("quota-period-expired", period_start=_iso(start), period_end=_iso(end))
    cap = reading.get("enforced_cap_bytes")
    if cap is None:
        raise Refusal("transfer-cap-unenforceable",
                      detail="the provider enforces no transfer cap for this operation")
    cap = _whole(cap, "enforced_cap_bytes", positive=True)
    return {"observed_at": observed, "period_start": start, "period_end": end,
            "remaining_bytes": remaining, "enforced_cap_bytes": cap}


def _ledger_paths(provider, organization):
    key = hashlib.sha256(json.dumps([provider, organization]).encode("utf-8")).hexdigest()[:32]
    root = state_root()
    return root / f"{key}.json", root / f"{key}.lock"


@contextlib.contextmanager
def _locked(path):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with open(path, "a+b") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def _load_ledger(path, provider, organization):
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {"schema_version": SCHEMA_VERSION, "provider": provider, "organization": organization,
                "reservations": []}
    except (OSError, ValueError):
        # An unreadable ledger may hold live reservations: nothing new is reserved over it.
        raise Refusal("reservation-ledger-unreadable", ledger=str(path)) from None
    if (not isinstance(value, dict) or value.get("schema_version") != SCHEMA_VERSION
            or not isinstance(value.get("reservations"), list)):
        raise Refusal("reservation-ledger-unreadable", ledger=str(path))
    return value


def _write_ledger(path, value):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".ledger.", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(value, handle, ensure_ascii=False, sort_keys=True, indent=1)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


def _process_start(pid):
    try:
        fields = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
        return fields[19]
    except (OSError, IndexError):
        return None


def _group_alive(pgid, leader_start):
    """Whether the transport's process group still has a member.

    The kernel does not hand a process-group id to a new process while that group has members, so a
    live leader with another start time means the old group is gone and its number was reused."""
    if type(pgid) is not int or pgid <= 1:
        return False
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    start = _process_start(pgid)
    return start is None or leader_start is None or start == leader_start


def _alive(row):
    """A reservation runs while its managing process or its transport's process group lives."""
    pid = row.get("pid")
    if type(pid) is int and pid > 0 and _process_start(pid) == row.get("pid_start"):
        return True
    return _group_alive(row.get("pgid"), row.get("pgid_start"))


def settle(ledger, reading, entry, now):
    """Close what ended, release what a later reading covers; return the bytes still held."""
    held = 0
    for row in ledger["reservations"]:
        if row.get("state") == "running" and not _alive(row):
            # Its process is gone without recording an end: the end is when that was seen.
            row.update(state="ended", ended_at=now, exit_code=None, end_observed="process-gone")
        if row.get("state") == "ended":
            period_over = isinstance(row.get("period_end"), (int, float)) and row["period_end"] <= now
            covered = (isinstance(row.get("ended_at"), (int, float))
                       and reading["observed_at"] >= row["ended_at"] + entry["settle_lag_seconds"])
            if period_over or covered:
                row.update(state="settled", settled_at=now,
                           settled_by="period-ended" if period_over else "later-reading")
        if row.get("state") in ("running", "ended"):
            held += int(row.get("cap_bytes") or 0)
    ledger["reservations"] = [row for row in ledger["reservations"]
                              if row.get("state") not in ("settled", "cancelled")
                              or now - row.get("settled_at", now) < 30 * 86400]
    return held


# The waiting process becomes CMD in place; its group id and start time survive
# exec. Only the manager can release it. Even SIGKILL before publication closes
# the socket, so an unrecorded group cannot issue a transfer. The other direction
# reports exec errors; successful exec closes the descriptor automatically.
_WAIT_FOR_RESERVATION = """
import os, signal, sys
fd = int(sys.argv[1])
os.set_inheritable(fd, False)
if os.read(fd, 1) != b'1':
    os._exit(125)
signal.signal(signal.SIGPIPE, signal.SIG_DFL)
try:
    os.execvp(sys.argv[2], sys.argv[2:])
except OSError as exc:
    os.write(fd, str(exc.errno).encode())
    os._exit(126)
"""


def _start_reserved(command, ledger_path, ledger, reservation, stack, stopping):
    """Called under the quota lock. Publish one complete row before letting CMD run."""
    env = {**os.environ, "REMOTE_COPY_RESERVATION": reservation["id"],
           "REMOTE_COPY_CAP_BYTES": str(reservation["cap_bytes"])}
    try:
        channel, child = socket.socketpair()
        stack.enter_context(channel)
        with child:
            fd = child.fileno()
            process = subprocess.Popen([sys.executable, "-I", "-S", "-c", _WAIT_FOR_RESERVATION,
                                        str(fd), *command], env=env, pass_fds=(fd,), start_new_session=True)
    except OSError as exc:
        raise Refusal("transport-start-failed", detail=str(exc)) from exc
    reservation.update(pgid=process.pid, pgid_start=_process_start(process.pid))
    ledger["reservations"].append(reservation)
    try:
        _write_ledger(ledger_path, ledger)
    except OSError as exc:
        channel.close()
        process.wait()
        raise Refusal("transport-start-failed", detail=str(exc)) from exc
    if stopping():
        # The command has not been released. No transfer needs a settlement delay.
        channel.close()
        process.wait()
        reservation.update(state="cancelled", settled_at=_now(), cancelled="stopped-before-start")
        _write_ledger(ledger_path, ledger)
        return None, None
    try:
        channel.sendall(b"1")
    except OSError as exc:
        channel.close()
        process.wait()
        reservation.update(state="cancelled", settled_at=_now(), cancelled="transport-start-failed")
        _write_ledger(ledger_path, ledger)
        raise Refusal("transport-start-failed", detail=str(exc)) from exc
    return process, channel


def fetch(args):
    with contextlib.ExitStack() as stack:
        return _fetch(args, stack)


def _fetch(args, stack):
    receipt = {"schema_version": SCHEMA_VERSION, "action": "fetch", "provider": args.provider,
               "organization": args.organization, "target": args.target, "command": args.command[0]}
    ledger_path, lock_path = _ledger_paths(args.provider, args.organization)
    stopped = None
    waiting = False

    def request_stop(signum, _frame):
        # Defer interruption until we have a process handle and no ledger lock.
        # A second signal must not interrupt group cleanup or accounting.
        nonlocal stopped
        if stopped is None:
            stopped = signum
            if waiting:
                raise _Stopped

    try:
        entry = provider_entry(args.provider, args.organization)
        with _locked(lock_path):
            now = _now()
            reading = read_quota(entry, args.provider, args.organization, args.target, now)
            ledger = _load_ledger(ledger_path, args.provider, args.organization)
            held = settle(ledger, reading, entry, now)
            available = reading["remaining_bytes"] - held - entry["reserve_margin_bytes"]
            need = reading["enforced_cap_bytes"]
            receipt.update(remaining_bytes=reading["remaining_bytes"], held_bytes=held,
                           margin_bytes=entry["reserve_margin_bytes"], enforced_cap_bytes=need,
                           observed_at=_iso(reading["observed_at"]), period_end=_iso(reading["period_end"]))
            if need > available:
                _write_ledger(ledger_path, ledger)
                raise Refusal("quota-insufficient", available_bytes=max(available, 0))
            reservation = {"id": "rsv-" + uuid.uuid4().hex[:16], "target": args.target, "state": "running",
                           "cap_bytes": need, "started_at": now, "period_end": reading["period_end"],
                           "pid": os.getpid(), "pid_start": _process_start(os.getpid()),
                           "command_sha256": hashlib.sha256(
                               json.dumps(args.command).encode("utf-8")).hexdigest()}
            receipt.update(reservation=reservation["id"])
            for sig in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT):
                if signal.getsignal(sig) != signal.SIG_IGN:
                    previous = signal.signal(sig, request_stop)
                    stack.callback(signal.signal, sig, previous)
            process, channel = _start_reserved(args.command, ledger_path, ledger, reservation,
                                               stack, lambda: stopped is not None)
    except Refusal as refusal:
        receipt.update(outcome="refused", reason=refusal.reason, **refusal.facts, remote_calls_started=0)
        _emit(receipt, args.receipt)
        return EXIT_REFUSED

    if process is None:
        receipt.update(outcome="stopped", reservation_state="cancelled", signal=stopped, remote_calls_started=0)
        _emit(receipt, args.receipt)
        return 128 + stopped

    def mark(**fields):
        with contextlib.suppress(Refusal, OSError), _locked(lock_path):
            ledger = _load_ledger(ledger_path, args.provider, args.organization)
            for row in ledger["reservations"]:
                if row.get("id") == reservation["id"] and row.get("state") == "running":
                    row.update(**fields)
            _write_ledger(ledger_path, ledger)

    pgid = process.pid
    code = None
    failure = b""
    try:
        waiting = True
        if stopped is not None:
            raise _Stopped
        with contextlib.suppress(ConnectionResetError):
            failure = channel.recv(64)
        code = process.wait()
        # Background children the command left behind are still the transfer.
        while _group_alive(pgid, None):
            time.sleep(0.5)
    except _Stopped:
        _stop_group(pgid, process)
    finally:
        waiting = False
    if failure:
        mark(state="cancelled", settled_at=_now(), cancelled="transport-start-failed")
        receipt.update(outcome="refused", reason="transport-start-failed", detail=os.strerror(int(failure)),
                       remote_calls_started=0)
        _emit(receipt, args.receipt)
        return EXIT_REFUSED
    if _group_alive(pgid, None):
        receipt.update(outcome="stopped", reservation_state="running-group-left", signal=stopped)
    else:
        mark(state="ended", ended_at=_now(), exit_code=code, end_observed="stopped" if stopped else "exited")
        receipt.update(outcome="stopped" if stopped else "ran", exit_code=code,
                       reservation_state="ended-unsettled", **({"signal": stopped} if stopped else {}))
    _emit(receipt, args.receipt)
    return 128 + stopped if stopped else code


class _Stopped(Exception):
    pass


def _stop_group(pgid, process, grace=10.0):
    """Stop the whole transport group: TERM, then KILL what is left after ``grace`` seconds."""
    with contextlib.suppress(OSError):
        os.killpg(pgid, signal.SIGTERM)
    end = time.monotonic() + grace
    while time.monotonic() < end and _group_alive(pgid, None):
        with contextlib.suppress(Exception):
            process.wait(timeout=0.2)
        time.sleep(0.1)
    if _group_alive(pgid, None):
        with contextlib.suppress(OSError):
            os.killpg(pgid, signal.SIGKILL)
        with contextlib.suppress(Exception):
            process.wait(timeout=5)


def status(args):
    root = state_root()
    rows = []
    for path in sorted(root.glob("*.json")) if root.is_dir() else ():
        with contextlib.suppress(OSError, ValueError):
            value = json.loads(path.read_text(encoding="utf-8"))
            rows.append({"provider": value.get("provider"), "organization": value.get("organization"),
                         "reservations": value.get("reservations", [])})
    print(json.dumps({"schema_version": SCHEMA_VERSION, "ledgers": rows}, ensure_ascii=False, indent=1))
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(prog="hearting run remote-copy", description=__doc__.split("\n\n")[0])
    sub = parser.add_subparsers(dest="action", required=True)
    iso = sub.add_parser("isolate", help="run a local restore check with no network but loopback")
    iso.add_argument("--cwd", help="the working folder, bound writable (default: the current folder)")
    iso.add_argument("--writable", action="append", default=[], help="another folder bound writable")
    iso.add_argument("--read", action="append", default=[], help="a path under the hidden HOME to show read-only")
    iso.add_argument("--keep-env", action="append", default=[], help="an environment variable to pass")
    iso.add_argument("--receipt", help="also write the receipt JSON to this file")
    iso.add_argument("command", nargs=argparse.REMAINDER)
    get = sub.add_parser("fetch", help="pull a remote copy only within the provider-enforced budget")
    for name in ("provider", "organization", "target"):
        get.add_argument(f"--{name}", required=True)
    get.add_argument("--receipt", help="also write the receipt JSON to this file")
    get.add_argument("command", nargs=argparse.REMAINDER)
    sub.add_parser("status", help="show the reservations kept per organization")
    args = parser.parse_args(argv)
    if args.action == "status":
        return status(args)
    if args.command and args.command[0] == "--":
        args.command = args.command[1:]
    if not args.command:
        parser.error("give the command after --")
    return isolate(args) if args.action == "isolate" else fetch(args)


if __name__ == "__main__":
    sys.exit(main())
