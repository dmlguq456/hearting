"""A registered wait for files another run is still making. It runs nothing.

The owner registers the files once (`resource-runner.py await-files`) and ends its turn. The
owner's supervisor, already looping in `dispatch_resource_wait`, looks at the files and wakes
that owner through the ordinary resource receipt. The run registry's row is the one record:
what is waited for, which supervisor looks, how the wait ended and whether the owner was told.
A wait never settles a route stage, holds no GPU and only reads the files.
"""
from __future__ import annotations

from functools import lru_cache
import hashlib
import json
import os
from pathlib import Path
import shlex
import stat
import time

from parent_next_directive import entrypoint
import resource_run_registry as RR
from resource_run_registry import FILE_WAIT_POLICY as POLICY

# The gap between the two looks that must agree. Long enough that a writer pausing between
# blocks, or a network mount's cached attributes, does not read as a finished file.
LOOK_SECONDS = 30.0
READY, PRODUCER_ENDED, EXPIRED = "files-ready", "producer-ended-without-files", "file-wait-expired"
CANCELLED = "file-wait-cancelled"
REASONS = frozenset({READY, PRODUCER_ENDED, EXPIRED, CANCELLED})


def offered(route, node):
    """The stage an owner is told it can wait before: a smoke, or an experiment its owner makes alone."""
    return (node.get("completion_gate") == "hash-bound-smoke"
            or route.get("capability") == "autopilot-lab" and node.get("id") == "one-shot")


def is_wait(row):
    return isinstance(row, dict) and row.get("resource_policy") == POLICY


def seen(files):
    """What each file is now: ``[size, mtime_ns, inode]``, or None when missing, empty or unreadable."""
    found = []
    for name in files:
        try:
            # Opening asks a network mount for the current attributes, not its cached ones.
            handle = os.open(name, os.O_RDONLY | os.O_NONBLOCK)
        except OSError:
            found.append(None)
            continue
        try:
            info = os.fstat(handle)
        finally:
            os.close(handle)
        found.append([info.st_size, info.st_mtime_ns, info.st_ino]
                     if stat.S_ISREG(info.st_mode) and info.st_size > 0 else None)
    return found


def out_now(files, *, sleep=time.sleep):
    """The files as they are when all were finished well before now, else None (register the wait)."""
    first = seen(files)
    if not all(first) or any(time.time() - item[1] / 1e9 < LOOK_SECONDS for item in first):
        return None
    sleep(1)
    return first if seen(files) == first else None


@lru_cache(maxsize=1)
def _compute():
    import route_parent_close
    return route_parent_close._compute()


def producer_state(run_id):
    """``running``, ``ended`` or ``unknown``, from the named run's own record alone."""
    if not run_id:
        return "unknown"
    try:
        compute = _compute()
        state = compute._run_state(compute.load_config(), run_id)["state"]
        if state != "unknown":
            return "ended" if state in {"finished", "stopped"} else "running"
    except Exception:  # noqa: BLE001 -- no readable compute record is not an end
        pass
    try:
        ended = []
        for registry in RR.indexed_paths()[0]:
            _source, raw = RR.read_registry_source(registry)
            row = (RR.strict_json_loads(raw).get("runs") or {}).get(run_id) if raw is not None else None
            if isinstance(row, dict) and not is_wait(row):
                ended.append(row.get("status") in {"succeeded", "failed"}
                             or RR.classify_identity(row)[0] == "exited")
        return "unknown" if not ended else "ended" if all(ended) else "running"
    except (OSError, ValueError, TypeError, AttributeError):
        return "unknown"


def _pointers(ledger):
    return ledger.root / "file-waits"


def _read(ledger):
    """``(pointer, row)`` of each wait this ledger points to. A pointer without its row is no wait."""
    found = []
    for path in sorted(_pointers(ledger).glob("*.json")):
        pointer = json.loads(path.read_text(encoding="utf-8"))
        try:
            text = Path(pointer["resource_registry"]).read_text(encoding="utf-8")
        except FileNotFoundError:
            continue
        row = json.loads(text)["runs"].get(pointer["predecessor_id"])
        if is_wait(row):
            found.append((pointer, row))
    return found


def _ledgers(route, jobs):
    """The route's own ledger, then those of the owners whose pin handoffs led to it."""
    import route_lineage
    from dispatch_resource_wait import supervisor
    yield supervisor().ledger_for(route, str(jobs))
    if str(route.get("reason") or "").startswith("owner-pin-handoff:"):
        lineage = route_lineage.verified_route_lineage(route, observe=True)
        for child, ancestor in zip(lineage, lineage[1:]):
            if not str(child.get("reason") or "").startswith("owner-pin-handoff:"):
                break
            yield supervisor().ledger_for(ancestor, str(jobs))


def close(route, jobs):
    """The route ended: its open waits end with it and nobody is woken for them."""
    try:
        for ledger in _ledgers(route, jobs):
            for pointer, row in _read(ledger):
                if row.get("status") == "running":
                    end(pointer["resource_registry"], row["run_id"], failure=CANCELLED, told=True)
    except (OSError, ValueError, KeyError, TypeError):
        pass  # display only: no supervisor looks for a closed route's owner


def _point(ledger, pointer):
    import workflow_state as WS
    path = _pointers(ledger) / (pointer["predecessor_id"] + ".json")
    if not path.is_file():
        path.parent.mkdir(parents=True, exist_ok=True)
        WS._atomic_write(path, json.dumps(pointer, sort_keys=True) + "\n")


def _update(registry, run_id, change):
    """Apply ``change(row)`` to one wait under the registry lock; the row as it is afterwards."""
    from dispatch_resource_wait import supervisor

    def apply(data):
        row = data["runs"].get(run_id)
        if is_wait(row):
            change(row)
        return row
    return supervisor().runner().locked_update(registry, apply)


def end(registry, run_id, *, failure=None, files=None, told=False):
    """Record how an open wait ended; the first end stands. `told`: nobody is to be woken for it."""
    def change(row):
        if row.get("status") == "running":
            row.update(status="failed" if failure else "succeeded", failure_class=failure,
                       ended_at=time.time(), files_seen=files, **({"told_at": time.time()} if told else {}))
    return _update(registry, run_id, change)


def register(args, route, route_file, registry):
    """One wait per route, stage and set of files; repeating the command changes nothing else."""
    import dispatch_resource_wait as OWNER
    files = sorted({os.path.abspath(os.path.expanduser(name)) for name in args.files})
    node = next((node for node in route.get("nodes") or [] if node.get("id") == args.node), None)
    if node is None or node.get("kind") == "resource-runner":
        raise ValueError(f"await-files: {args.node} is " + ("no stage of this route" if node is None else
                         "a resource run, which starts from its smoke; name that smoke stage"))
    folders = [name for name in files if os.path.isdir(name)]
    if folders:
        raise ValueError("await-files: name the file, not its folder: " + ", ".join(folders))
    found = out_now(files)
    if found:
        return {"state": "files-out", "files": described(files, found), "waiting": False,
                "next_step": next_step(route, route_file, args.node)}
    binding = OWNER.start_binding(route, route_file, args, os.environ)
    if binding is None:
        raise ValueError("await-files: only a supervised route owner can be woken; "
                         "run it from the owner's own turn")
    sup = OWNER.supervisor()
    ledger = sup.ledger_for(route, args.jobs)
    try:
        mine = [(pointer, row) for pointer, row in held(
                    route, args.jobs, owner_attempt_id=args.parent_attempt_id, session_id=binding["session_id"])
                if row["status"] == "running" and (row["node"], row["wait_files"]) == (args.node, files)]
    except OWNER.HolderUnobserved as error:
        raise ValueError(f"await-files: the waits this route already has cannot be read now ({error}); "
                         "run the same command again") from error
    base = "wait-%s-%s" % ("".join(c if c.isalnum() else "-" for c in args.node), hashlib.sha256(
        json.dumps([route["route_id"], args.node, files]).encode()).hexdigest()[:12])
    now = time.time()
    # By default the limit Hearting already keeps a silent run watched for.
    seconds = args.hours * 3600 if args.hours else _compute().RUN_QUIET_SECONDS

    if mine:
        # Also one an earlier owner of this route registered, under its own id and registry.
        registry, base = Path(mine[0][0]["resource_registry"]), mine[0][1]["run_id"]

    def reserve(data):
        run_id, ordinal = base, 0
        while (row := data["runs"].get(run_id)) and row.get("status") != "running":
            ordinal += 1
            run_id = f"{base}__a{ordinal}"
        # The pointer comes first: one without its row is no wait, a row nobody can find is a lost one.
        _point(ledger, {"node": args.node, "predecessor_kind": "resource", "predecessor_id": run_id,
                        "resource_registry": str(registry), "jobs": args.jobs, "route_file": str(route_file),
                        "route_id": route["route_id"], "route_hash": route["route_hash"]})
        if row:
            if not mine:  # left open by an owner that is gone and handed nothing over: it is this owner's now
                row.update(parent_attempt_id=args.parent_attempt_id, owner_wait=binding, wait_until=now + seconds)
            row.update({"producer": args.producer} if args.producer else {},
                       **({"wait_until": now + seconds} if args.hours else {}))
            return row, True
        data["runs"][run_id] = row = {
            "run_id": run_id, "resource_policy": POLICY, "status": "running", "node": args.node,
            "route": str(route_file), "route_id": route["route_id"], "jobs": args.jobs,
            "cwd": route.get("cwd"), "artifact_root": route.get("artifact_root"),
            "campaign_id": os.environ.get("AGENT_ARTIFACT_CAMPAIGN_ID") or None,
            "cycle_id": os.environ.get("AGENT_ARTIFACT_CYCLE_ID") or None,
            "parent_attempt_id": args.parent_attempt_id, "owner_wait": binding,
            "wait_files": files, "producer": args.producer, "started_at": now, "wait_until": now + seconds}
        return row, False

    with ledger.lock():
        if sup.resource_continuation_cancelled(route, ledger):
            raise ValueError("resource-parent-close-requested")
        row, repeated = sup.runner().locked_update(registry, reserve)
    RR.register_registry(registry)
    return {"state": "waiting", "waiting": True, "repeated": repeated, "run_id": row["run_id"],
            "files": files, "producer": row["producer"], "wait_until": _clock(row["wait_until"]),
            **({"producer_state": producer_state(row["producer"])} if row["producer"] else {}),
            "required_action": "yield-owner-turn", "workflow_complete": False,
            "stop_command": shlex.join(["python3", entrypoint(Path(__file__).parents[1], "utilities/resource-runner.py"),
                                        "--registry", str(registry), "stop", "--run-id", row["run_id"]]),
            "next_step": "End this turn with `runtime_wait: registered-children`; the runtime wakes you once, when "
                         "the files are out, their run ends without them, or the wait's limit passes."}


def held(route, jobs, *, owner_attempt_id, session_id):
    """``(pointer, row)`` of each wait this owner's route holds and has not been told the end of."""
    import dispatch_resource_wait as OWNER
    try:
        waits = {}
        for ledger in _ledgers(route, jobs):
            for pointer, row in _read(ledger):
                waits.setdefault((pointer["resource_registry"], row["run_id"]), (pointer, row))
        result = []
        for _key, (pointer, row) in sorted(waits.items()):
            if row.get("told_at"):
                continue
            holder = OWNER.resource_holder(row)
            if not holder.get("observed", True):
                raise OWNER.HolderUnobserved("holder-unobserved:" + str(holder.get("unobserved_reason")))
            if OWNER.current_responsibility(
                    row, route=route, owner_attempt_id=owner_attempt_id,
                    session_id=session_id, jobs=str(jobs)) is not None:
                result.append((pointer, row))
        return result
    except (OSError, ValueError, KeyError, TypeError) as error:
        raise OWNER.HolderUnobserved("file-wait-unobserved:" + type(error).__name__) from error


def watch(ledger, waits):
    """This supervisor now does the looking: name it on each open wait it holds."""
    identity = RR.proc_identity(os.getpid())
    if not identity:
        return
    identity = {**{key: identity[key] for key in RR.IDENTITY_KEYS},
                "pid_namespace": os.readlink("/proc/self/ns/pid")}
    for pointer, row in waits:
        _point(ledger, pointer)  # a pin handoff's successor keeps the wait in its own ledger too
        if row.get("status") == "running" and row.get("watched_by") != identity:
            _update(pointer["resource_registry"], row["run_id"],
                    lambda current: current.update(watched_by=identity))


def look(looks, pointer, row):
    """One look at an open wait: its row once it ended, None while it goes on.

    `looks` is the calling supervisor's own memory of the look before. A restarted
    supervisor starts again with a first look, so it can only answer later, never early.
    """
    if row.get("status") != "running":
        return row
    key = (pointer["resource_registry"], row["run_id"])
    before = looks.get(key)
    if before and time.monotonic() - before["at"] < LOOK_SECONDS:
        return None
    # The run's end is read before the files: what it wrote last is then already there to see.
    ended = producer_state(row.get("producer")) == "ended"
    now = seen(row["wait_files"])
    looks[key] = {"at": time.monotonic(), "seen": now, "ended": ended}
    if before is None:
        return None
    if all(now) and now == before["seen"]:
        failure = None
    elif ended and before["ended"] and not all(now):
        failure = PRODUCER_ENDED
    elif time.time() >= row["wait_until"]:
        failure = EXPIRED
    else:
        return None
    return end(*key, failure=failure, files=now)


def _clock(epoch):
    return time.strftime("%Y-%m-%d %H:%M:%S %z", time.localtime(epoch))


def described(files, found):
    return [f"{name} — " + (f"{item[0]} bytes, written {_clock(item[1] / 1e9)}" if item else "not there")
            for name, item in zip(files, found or [None] * len(files))]


def next_step(route, route_file, node_id):
    import worker_bootstrap as WB
    node = next(node for node in route["nodes"] if node.get("id") == node_id)
    if not WB._dispatchable_stage(node):
        return f"go on with {node_id} yourself"
    ready = WB.owner_prepares(node)
    return (f"once {ready} are in place, " if ready else "") + f"start {node_id} with `{WB.route_start_command(route_file, node_id)}`"


def outcome(route, route_file, row):
    """``(state, exit_code, reason, text)`` of an ended wait for the owner's receipt."""
    reason = row.get("failure_class") or READY
    said = {READY: "The files you waited for are out.",
            PRODUCER_ENDED: f"The run that makes the files ({row.get('producer')}) ended and they are not all there.",
            EXPIRED: "The wait's limit passed and the files are not all there, or still change.",
            CANCELLED: "The wait was cancelled."}[reason]
    lines = ["\n" + said, *("- " + line for line in described(row["wait_files"], row.get("files_seen"))
                            if reason != CANCELLED)]
    if reason == READY:
        lines.append("Next: " + next_step(route, route_file, row["node"]) + ".")
    else:
        lines.append(f"Do not go on with {row['node']} as if they were there. Read that run's own record, then go on with what your "
                     "assignment allows; the same await-files command waits again.")
    lines.append(f"This ends only the wait: {row['node']} is not complete, and the smoke attestation, sealed config "
                 "and GPU rules apply as before.")
    return ("succeeded" if reason == READY else "cancelled" if reason == CANCELLED else "needs-attention",
            0 if reason == READY else None, reason, "\n".join(lines))


def told(receipt):
    """The owner took this end: no later owner of the route is woken for it again."""
    from dispatch_resource_wait import supervisor
    try:
        ledger = supervisor().ledger_for(receipt, receipt["jobs"])
        path = _pointers(ledger) / (receipt["run_id"] + ".json")
        if path.is_file():
            _update(json.loads(path.read_text(encoding="utf-8"))["resource_registry"], receipt["run_id"],
                    lambda row: row.setdefault("told_at", time.time()))
    except (OSError, ValueError, KeyError, TypeError):
        pass  # the owner's own delivery record already stands
