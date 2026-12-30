#!/usr/bin/env python3
"""A reopened session takes over the routes and watches it left running, with no hand command.

The one caller is the session-shell entry (`utilities/session-shell/entry.py`):
every harness's window passes through its `main`, and a reopening command there
detaches this module's `run`. The lookup of this session's still-running routes
and the once-per-opening mark live in `run`, so no hook timeout (the
SessionStart hook's 5 seconds) and no harness's first-turn start can lose the
takeover, and two openings of the same session cannot start a route twice.
`run` then does what a person did by hand for each such route:
`capability-route.py start --route <file>`. A route that was only composed, or
whose owner already ended, stays for a person's own `start`. Every existing
gate (verify, route-chain record, start receipt, human-gate) runs unchanged;
nothing here decides ownership. Failures are recorded for diagnosis; a start
the route itself refused (its result state is `needs-attention`, exit code
still 0) also reaches the resumed session once through the existing notice
flow, so a blocked takeover is never recorded as started.
"""
from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import time

import process_row

try:  # ends a detached child with the test that started it; no-op outside tests
    from detached_lifetime import bind as end_with_test
except ImportError:  # a partial tree without it: no record
    def end_with_test(child):
        return child

HARNESSES = ("claude", "codex", "opencode")
EVENT = "route-resume"
START_TIMEOUT = 120
# For a sidless reopening command the detached `run` waits for the native
# process to prove its session id; that wait runs in the detached child, never
# in the window's entry. Nothing waits for the hook's ledger row: this opening
# is identified by the entry process itself (see `_launch_key`).
SID_WAIT_S = 180.0
_POLL_S = 0.25
SPAWN_MARKER = "HEARTING_ROUTE_RESUME_SPAWNED"
# Markers that make a child look like a dispatched worker or another harness's session.
_WORKER_ENV = ("AGENT_DISPATCH_DEPTH", "AGENT_DISPATCH_CHILD", "AGENT_DISPATCH_CURRENT_HARNESS",
               "AGENT_SESSION_ROLE")


def _utilities():
    return Path(__file__).resolve().parent


def _tools():
    tools = str(Path(__file__).resolve().parents[1] / "tools")
    if tools not in sys.path:
        sys.path.insert(0, tools)


LIVE = frozenset({"open", "running"})


def _identity(route_file):
    try:
        value = json.loads(Path(route_file).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return value if isinstance(value, dict) and isinstance(value.get("route_id"), str) else None


def _running_here(view, sid, route, jobs):
    """This session answers for `route` (it launched an attempt of it and did not hand it on), and that work
    has not ended.

    The latest owner attempt decides for a route that has one (`done`, `killed` or
    `cancelled` ends it); a route without an owner counts while any attempt runs."""
    rid, digest = route["route_id"], route.get("route_hash")
    latest = {}
    for record in view.route_alias_candidates(rid):
        meta = record.completion_metadata()
        if rid not in (meta.get("route_id"), meta.get("owner_route_id")):
            continue
        if digest and digest not in (meta.get("route_hash"), meta.get("owner_route_hash")):
            continue
        latest[meta.get("attempt_id") or record.order] = (record.order, record.status, meta)
    rows = sorted(latest.values(), key=lambda row: row[0])
    from dispatch_seat_handover import effective_parent, eligible_row
    metas = [meta for _order, _status, meta in rows]
    if not any((effective_parent(meta, jobs) or meta.get("parent_sid")) == sid
               for meta in [meta for meta in metas if eligible_row(meta)] or metas):
        return False
    owners = [status for _order, status, meta in rows if meta.get("worker_type") == "owner"]
    if owners:
        return owners[-1] in LIVE
    return any(status in LIVE for _order, status, _meta in rows)


def open_routes(harness, sid, *, jobs=None):
    """Route files this session launched or was handed, oldest first, whose launched work still runs.

    Both come from what a recovery snapshot carries, so a window reopened on another server finds its own work
    too: the dispatch registry names the session that launched each attempt, and the hand-off lineage the one that
    holds it now. Of those only a route with no outcome yet, whose latest owner (or, without one, any attempt) is
    `open`/`running`, is left. A composed-only route has no attempt and is left alone.
    """
    _tools()
    import capability_route_close
    import session_notice
    from dispatch_registry_cache import registry_view
    registry = session_notice._registry(jobs)
    if not registry.is_file():
        return []
    view = registry_view(registry)
    launched = [record.completion_metadata() for record in view.completion_parent_records(sid)]
    try:
        from dispatch_seat_handover import handed_route_holders, lineage_graph
        graph = lineage_graph()
        handed = {rid: held["ts"] for rid, held in handed_route_holders(graph).items()
                  if (held["harness"], held["session_id"]) == (harness, sid)}
        if (harness, sid) in graph.unread:  # whether it still holds what it was handed is unknown
            launched = [meta for meta in launched if (meta.get("owner_route_id") or meta.get("route_id")) not in handed]
            handed = {}
    except (OSError, ValueError, TypeError):
        handed = {}  # an unreadable hand-off starts nothing; the next opening looks again
    received = [record.completion_metadata() for rid in sorted(handed, key=handed.get)
                for record in view.route_alias_candidates(rid)]
    seen, found = set(), []
    for path in (meta.get("owner_route_file") or meta.get("route_file") for meta in launched + received):
        if not isinstance(path, str) or path in seen:
            continue
        seen.add(path)
        if not Path(path).is_file() or capability_route_close.outcome_path(path).is_file():
            continue
        route = _identity(path)
        if route is not None and _running_here(view, sid, route, registry):
            found.append(path)
    return found


def child_env(harness, sid, env=None):
    """The environment a depth-0 `start` needs to anchor on exactly this session."""
    from harness_capabilities import session_env
    declared = session_env()
    child = dict(os.environ if env is None else env)
    for name in _WORKER_ENV:
        child.pop(name, None)
    for names in declared.values():
        for name in names:
            child.pop(name, None)
    child[declared[harness][0]] = sid
    child["AGENT_DISPATCH_CALLER_HARNESS"] = harness
    return child


_CLAUDE_VALUE_OPTIONS = frozenset(
    "--model -m --effort --permission-mode --settings --setting-sources --mcp-config "
    "--agent --add-dir --system-prompt --append-system-prompt --allowedTools "
    "--disallowedTools --session-id --remote-auth-token-env --profile --config "
    "--tools --input-format --output-format".split())
_CODEX_VALUE_OPTIONS = frozenset(
    "-c --config --model --sandbox --ask-for-approval --color --cd -C --profile "
    "--add-dir -a -s --remote --enable --disable".split())
_OPENCODE_VALUE_OPTIONS = frozenset(
    "--model -m --agent --variant --format --dir -D --file -f --prompt "
    "--hostname --port --log-level --cors".split())
# OpenCode words that open no session of their own here (the entry's own list):
# a headless `run -s <sid>` executes in the session, it does not reopen a window.
_OPENCODE_UTILITY = frozenset(
    "run serve web auth models mcp upgrade uninstall stats export import db debug github acp agent".split())


def resume_command(harness, args):
    """(is_reopening, sid) for a native argv; sid is None for a sidless reopening.

    A sidless form (`--continue`, `--last`, a bare `codex resume`) reopens the
    most recent conversation but names no id at entry time; the detached `run`
    resolves it from the native process instead. A fork (a new conversation
    copied from an old one) and a fresh start are not reopenings.
    """
    args = [str(a) for a in args]
    if harness == "claude":
        resume, sid, i = False, None, 0
        while i < len(args):
            token = args[i]
            if token == "--":
                break
            if token == "--fork-session" or token in {"-h", "--help", "-V", "--version"}:
                return False, None
            if token in {"--resume", "-r", "--session", "--resume-session"}:
                resume = True
                if i + 1 < len(args) and not args[i + 1].startswith("-"):
                    sid, i = args[i + 1], i + 2
                else:
                    i += 1
                continue
            if token.startswith(("--resume=", "--session=", "--resume-session=")):
                resume, sid = True, token.split("=", 1)[1] or None
            elif token in {"--continue", "-c"}:
                resume = True
            elif token in _CLAUDE_VALUE_OPTIONS and "=" not in token:
                i += 1
            i += 1
        return resume, sid if resume else None
    if harness == "codex":
        command, rest, i = None, [], 0
        while i < len(args):
            token = args[i]
            if token == "--":
                if i + 1 < len(args):
                    command, rest = args[i + 1], args[i + 2:]
                break
            if token.startswith("-"):
                i += 2 if token in _CODEX_VALUE_OPTIONS and "=" not in token else 1
                continue
            command, rest = token, args[i + 1:]
            break
        if command != "resume" or "--fork" in rest:
            return False, None
        sid, j = None, 0
        while j < len(rest):
            token = rest[j]
            if token == "--":
                if j + 1 < len(rest):
                    sid = rest[j + 1]
                break
            if token == "--last":
                return True, None
            if not token.startswith("-"):
                sid = token
                break
            j += 2 if token in _CODEX_VALUE_OPTIONS and "=" not in token else 1
        return True, sid
    if harness == "opencode":
        resume, sid, i = False, None, 0
        while i < len(args):
            token = args[i]
            if token == "--":
                break
            if token in {"--fork", "--fork=true", "-h", "--help", "-V", "--version"}:
                return False, None
            if token in {"--session", "-s"}:
                resume = True
                if i + 1 < len(args) and not args[i + 1].startswith("-"):
                    sid, i = args[i + 1], i + 2
                else:
                    i += 1
                continue
            if token.startswith(("--session=", "-s=")):
                resume, sid = True, token.split("=", 1)[1] or None
            elif token in {"--continue", "--last", "-c"}:
                resume = True
            elif token in _OPENCODE_VALUE_OPTIONS and "=" not in token:
                i += 1
            elif not token.startswith("-") and token in _OPENCODE_UTILITY and not resume:
                return False, None
            i += 1
        return resume, sid if resume else None
    return False, None


def spawn_from_entry(harness, native_args, *, env=None, parent_pid=None):
    """Detach `run` for a reopening command entering through the session shell.

    The entry point of every harness window; it never waits for the takeover
    and never raises, so a failure here still opens the session normally.
    `parent_pid` is the entry process: after the entry execs the native CLI it
    is that process, and through the PTY owner it is the native CLI's parent,
    which is how a sidless reopening resolves its session id in `run`.
    """
    try:
        if harness not in HARNESSES:
            return False
        resume, sid = resume_command(harness, native_args)
        if not resume:
            return False
        env = os.environ if env is None else env
        if env.get(SPAWN_MARKER):
            return False
        import session_tidy as tidy
        if tidy.is_worker(env):
            return False
        command = [sys.executable, str(Path(__file__).resolve()), "run", "--harness", harness]
        if sid:
            command += ["--sid", sid]
        if isinstance(parent_pid, int) and parent_pid > 1:
            command += ["--parent-pid", str(parent_pid)]
        elif not sid:
            return False
        end_with_test(subprocess.Popen(
            command, env=dict(env), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, close_fds=True, start_new_session=True))
        return True
    except Exception:
        return False


def _launch_key(pid):
    """This opening's identity: the entry process's pid and birth tick.

    The entry already has both before anything else runs, so deduping on them
    needs no ledger row from a later hook (which may run seconds late, at the
    first turn, or never when cancelled): a re-exec of the same entry process
    keeps pid and birth, so it is automatically the same opening, and every
    other opening — even one whose hook was cancelled twice — is a new one.
    """
    return {"pid": pid, "start": (process_row.row(pid) or {}).get("start")}


def _claim_once(harness, sid, launch):
    """Record this opening's takeover under the seat lock; False if already recorded.

    Only the same opening (same entry process) is refused. Whether a later,
    different opening may start the same route again is `start`'s own judgment
    (a second `start` on a live owner is a no-op there), so no time window or
    extra mark is added here to refuse it.
    """
    try:
        import session_tidy as tidy
        import session_resume
        seat = session_resume._seat(harness, sid)
        with tidy.session_state_lock(seat):
            _seat_key, _raw, rows = session_resume._ledger(harness, sid)
            if any(r.get("event") == EVENT and (r.get("harness"), r.get("sid")) == (harness, sid)
                   and r.get("launch_process") == launch for r in rows):
                return False
            tidy._append_ledger_entry(seat, {"event": EVENT, "harness": harness, "sid": sid,
                                             "ts": time.time(), "launch_process": launch})
        return True
    except Exception:
        return False


def _direct_children(pid):
    if sys.platform == "darwin":
        return sorted(process_row.children(pid) or ())
    children = []
    try:
        entries = list(Path("/proc").iterdir())
    except OSError:
        return children
    for entry in entries:
        if not entry.name.isdigit():
            continue
        try:
            fields = (entry / "stat").read_bytes().rsplit(b") ", 1)[1].split()
            if int(fields[1]) == pid:
                children.append(int(entry.name))
        except (OSError, ValueError, IndexError):
            continue
    return children


def _looks_like(harness, pid):
    argv = process_row.argv(pid)
    if argv and argv[0] and Path(argv[0].decode("utf-8", "replace")).name == harness:
        return True
    if sys.platform == "darwin":
        return process_row.name(pid) == harness
    try:
        return (Path("/proc") / str(pid) / "comm").read_text().strip() == harness
    except OSError:
        return False


def _proven_sid(harness, pid):
    try:
        _tools()
        from fleet.process_identity import process_identity
        record = process_identity(pid, harness)
        if record.session_id and record.confidence == "proven":
            return record.session_id
    except Exception:
        pass
    return None


def _wait_sid(harness, parent_pid, timeout=None):
    """The session id a sidless reopening proves for the entry's native process.

    Candidates are the entry process itself (it execs the native CLI on the
    plain path) and its direct children (the PTY-owned native CLI). Nothing is
    guessed from timestamps or the newest session: only a proven identity of
    one of those exact processes counts, and expiry (the window closed first)
    simply takes over nothing.
    """
    deadline = time.monotonic() + max(0.0, SID_WAIT_S if timeout is None else timeout)
    while True:
        candidates = [parent_pid, *_direct_children(parent_pid)]
        for pid in candidates:
            if _looks_like(harness, pid):
                sid = _proven_sid(harness, pid)
                if sid:
                    return sid
        if not process_row.exists(parent_pid) and not _direct_children(parent_pid):
            return None
        if time.monotonic() >= deadline:
            return None
        time.sleep(_POLL_S)


def _result_path(harness, sid):
    import session_tidy as tidy
    digest = hashlib.sha256(sid.encode("utf-8")).hexdigest()[:16]
    return tidy.state_root() / "route-resume" / f"{harness}-{digest}.json"


def _record(harness, sid, results):
    """Diagnostic only; nothing reads it back."""
    import session_tidy as tidy
    path = _result_path(harness, sid)
    tidy.ensure_dir(path.parent)
    tmp = path.with_name(path.name + f".{os.getpid()}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as handle:
        json.dump({"harness": harness, "routes": results}, handle, ensure_ascii=False, indent=1)
    os.replace(tmp, path)


def _start_result(stdout):
    """The start result's JSON object (the first stdout line that is one), or None."""
    for line in (stdout or "").splitlines():
        text = line.strip()
        if not text.startswith("{"):
            continue
        try:
            value = json.loads(text)
        except ValueError:
            continue
        if isinstance(value, dict) and isinstance(value.get("state"), str):
            return value
    return None


def _start_one(route_file, env=None):
    command = [sys.executable, str(_utilities() / "capability-route.py"), "start", "--route", route_file]
    entry = {"route_file": route_file}
    from parent_next_directive import RUNTIME_READER_ENV
    try:
        done = subprocess.run(command, stdin=subprocess.DEVNULL, capture_output=True, text=True,
                              timeout=START_TIMEOUT,
                              env={**(os.environ if env is None else env), RUNTIME_READER_ENV: "1"})
        entry["returncode"] = done.returncode
        result = _start_result(done.stdout)
        if done.returncode != 0:
            entry["state"] = "refused"
            entry["reason"] = (done.stderr or done.stdout or "").strip()[-300:]
        elif result is not None and result.get("state") == "needs-attention":
            # `start` reports a refusal in its result state and still exits 0;
            # the exit code alone would record a blocked takeover as started.
            entry["state"] = "needs-attention"
            entry["result_state"] = result["state"]
            entry["reason"] = str(result.get("reason") or result.get("next_step")
                                  or "start needs attention")[:300]
            if result.get("required_action"):
                entry["required_action"] = result["required_action"]
        else:
            entry["state"] = "started"
            if result is not None:
                entry["result_state"] = result["state"]
    except subprocess.TimeoutExpired:
        entry.update(returncode=None, state="timeout", reason=f"start exceeded {START_TIMEOUT}s")
    except OSError as exc:
        entry.update(returncode=None, state="error", reason=str(exc)[:300])
    return entry


def _notify_blocked(harness, sid, entry):
    """Tell the reopened session once that this route's takeover was blocked.

    The existing notice path dedupes by key, so repeating the takeover keeps the
    one notice; a failure to notify never fails the walk.
    """
    try:
        import session_notice
        import session_tidy as tidy
        route_id = entry.get("route_id") or "route-free"
        reason = entry.get("reason") or entry.get("state")
        translate = tidy._ui_translator()
        session_notice.notify(
            harness, sid, key=f"route-resume-blocked:{route_id}",
            subject=translate("route-resume.blocked.subject"),
            text=translate("route-resume.blocked.text", route_id=route_id, reason=reason),
            required_action=entry.get("required_action") or "read-notice",
            route_id=route_id)
    except Exception:
        pass


def run(harness, sid=None, *, parent_pid=None):
    """Take over this session's running routes, once per opening.

    The lookup and the once-mark are here, in the detached child the entry
    spawns: no running route means no mark and no start; this same opening
    (the entry process, re-exec included) starts nothing twice, while a later
    different opening proceeds and leaves the repeat question to `start`
    itself. Each start runs anchored on exactly this session, oldest first,
    so the newest receipt is saved last.
    """
    if harness not in HARNESSES:
        return []
    if not sid and isinstance(parent_pid, int) and parent_pid > 1:
        sid = _wait_sid(harness, parent_pid)
    if not isinstance(sid, str) or not sid:
        return []
    routes = open_routes(harness, sid)
    if not routes:
        return []
    launch_pid = parent_pid if isinstance(parent_pid, int) and parent_pid > 1 else os.getpid()
    if not _claim_once(harness, sid, _launch_key(launch_pid)):
        return []
    env = child_env(harness, sid)
    results = []
    for route_file in routes:
        entry = _start_one(route_file, env=env)
        try:
            entry["route_id"] = json.loads(Path(route_file).read_text()).get("route_id")
        except (OSError, ValueError, AttributeError):
            entry["route_id"] = None
        if entry["state"] == "needs-attention":
            _notify_blocked(harness, sid, entry)
        results.append(entry)
    try:
        _record(harness, sid, results)
    except Exception:
        pass
    return results


def _register_codex(sid):
    """Have Herdr told which conversation a reopened Codex window shows.

    Codex runs its start hook at the first turn. Until then a saved layout held no
    conversation for the window, so it could not be reopened elsewhere."""
    try:
        if os.environ.get("HERDR_PANE_ID"):
            _tools()
            from fleet.herdr_projection import _defer_until_proven
            _defer_until_proven(sid, True, reopened=True)
    except Exception:
        pass


def _cut_codex_turn_goes_on(sid, parent_pid):
    """A Codex window whose turn a restart cut is told so once it is open, as the other two are by their own start."""
    try:
        if sid and parent_pid and _wait_sid("codex", parent_pid) == sid:
            _tools()
            from fleet.collectors import codex
            import session_resume
            session_resume.codex_reopened(sid, _launch_key(parent_pid), codex._control_socket(os.environ),
                                          cwd=os.getcwd())
    except Exception:
        pass


def _watches_go_on(harness, parent_pid):
    """Watches between this session and another that a closed process ended go on, once it is proven open."""
    try:
        sid = _wait_sid(harness, parent_pid) if parent_pid else None
        if sid:
            spec = importlib.util.spec_from_file_location("_reopened_steward", _utilities() / "peer-steward.py")
            steward = importlib.util.module_from_spec(spec)
            sys.modules[spec.name] = steward
            spec.loader.exec_module(steward)
            steward.session_reopened(harness, sid)
    except Exception:
        pass


def main(argv=None):
    parser = argparse.ArgumentParser(allow_abbrev=False)
    sub = parser.add_subparsers(dest="cmd", required=True)
    runner = sub.add_parser("run")
    runner.add_argument("--harness", required=True, choices=HARNESSES)
    runner.add_argument("--sid")
    runner.add_argument("--parent-pid", type=int)
    args = parser.parse_args(argv)
    if not args.sid and not args.parent_pid:
        parser.error("run requires --sid or --parent-pid")
    if args.harness == "codex" and args.sid:
        _register_codex(args.sid)
    # Beside the routes: a start takes seconds each, and a watch waits for the session to be open.
    beside = [threading.Thread(target=_watches_go_on, args=(args.harness, args.parent_pid))]
    if args.harness == "codex":
        beside.append(threading.Thread(target=_cut_codex_turn_goes_on, args=(args.sid, args.parent_pid)))
    for thread in beside:
        thread.start()
    try:
        run(args.harness, args.sid, parent_pid=args.parent_pid)
    except Exception:
        pass
    for thread in beside:
        thread.join()
    return 0


if __name__ == "__main__":
    sys.path.insert(0, str(_utilities()))
    raise SystemExit(main())
