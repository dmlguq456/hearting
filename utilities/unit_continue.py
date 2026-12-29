"""Continue a unit route's worker: one more turn of the same route and node.

A unit route (`compose --start --unit <unit> …`) runs one registered leg. After it ends and the route
closes, `capability-route.py correct --route <id> --message-file <text>` asks for another turn: a new
attempt of the same route and node that wakes the previous turn's harness session when it can and starts
a fresh one (with the original brief and the previous result) when it cannot. The turn begins its own
artifact cycle, a child of the previous turn's (`artifact_producer.begin(fresh_cycle=…)`). A correction
after an interrupted attempt can finish its existing turn and report through replacement. This module
holds the kept text, turn chain, session decision, session transplant and prompt.
"""
from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import tempfile
import time
from typing import NamedTuple, Optional

from dispatch_contract_roots import dispatch_state_root
from context_alert import THRESHOLDS, claude_usage, codex_usage, input_tokens

STORE = "unit-continue"
TEXT_BYTES = 65536                                   # the same limit an owner's answer has
REQUEST_ID = re.compile(r"[A-Za-z0-9_-]{1,128}")     # the same id shape an owner's answer has
REASONS = ("session-missing", "harness-changed", "store-unsupported", "resume-refused", "context-boundary")


class ContinueError(ValueError):
    """A typed refusal: `str(error)` is the reason."""


# -- the kept text ------------------------------------------------------------------------------

def _store_path(jobs, route_id) -> Path:
    return dispatch_state_root(jobs) / STORE / f"{route_id}.json"


def _digest(value) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def entries(jobs, route_id) -> list:
    from dispatch_owner_input import correction_receipt
    return correction_receipt(_store_path(jobs, route_id)).get("requests", [])


def request_id_for(route_id, text) -> str:
    """The id a text has on a route when its sender names none: sending it twice is one request."""
    return "input-" + _digest([route_id, _digest(text)])[:32]


def submit(jobs, route_id, text, request_id=None, *, source_session=None, unit=None, seen=None) -> dict:
    """Keep `text` for the route's next turn: `{"entry": …, "duplicate": bool}`.

    `source_session` and `unit` (the `unit:<family/name>` label) are only noted on a new entry, for the sender's
    work-style record (`memory_work_labels`), and `seen` is the commit the text asks a review to look at
    (`review_seen`); they never decide anything here and a duplicate keeps its first.

    The same id with the same text is a duplicate (nothing new is kept); the same id with other text is
    refused. Without `request_id` the id is a digest of the text, so sending a file twice is one request."""
    if not isinstance(text, str) or not text.strip() or len(text.encode()) > TEXT_BYTES:
        raise ContinueError("correction-text-empty-or-oversized")
    digest = _digest(text)
    request_id = request_id or request_id_for(route_id, text)
    if not REQUEST_ID.fullmatch(request_id):
        raise ContinueError("correction-id-invalid")
    path = _store_path(jobs, route_id)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd = os.open(str(path) + ".lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        if path.is_symlink():
            raise ContinueError("unit-continue-state-unsafe")
        value = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {
            "schema": "unit_continue_v1", "route_id": route_id, "requests": []}
        old = next((item for item in value["requests"] if item["id"] == request_id), None)
        if old is not None:
            if old["digest"] != digest:
                raise ContinueError("correction-id-content-conflict")
            return {"entry": old, "duplicate": True}
        entry = {"id": request_id, "digest": digest, "text": text, "at": round(time.time(), 1)}
        if source_session:
            entry["source_session"] = source_session
        if unit:
            entry["unit"] = unit
        if seen:
            entry["seen"] = seen
        value["requests"].append(entry)
        handle, name = tempfile.mkstemp(prefix=".unit-continue-", dir=path.parent)
        with os.fdopen(handle, "w", encoding="utf-8") as stream:
            json.dump(value, stream, sort_keys=True)
        os.chmod(name, 0o600)
        os.replace(name, path)
        return {"entry": entry, "duplicate": False}
    finally:
        os.close(fd)


# -- the chain of turns ---------------------------------------------------------------------------

def attempt_id_for(route_id, node, request_id) -> str:
    """The attempt of the turn a kept request starts (the first turn's id is `work_start.attempt_id`)."""
    return "att-" + hashlib.sha256(f"{route_id}:{node}:{request_id}".encode()).hexdigest()[:32]


def turn_of(meta) -> int:
    try:
        return max(1, int(meta.get("turn") or 1))
    except (TypeError, ValueError):
        return 1


OWNER = "owner"   # the node name `work_start._slot` gives a route's owner


def chain(rows, route_id, node) -> list:
    """`[(attempt_id, status, meta)]` of the route's turns on `node`, oldest first. `rows` is `work_start._rows`.

    `node` OWNER is the route's depth-1 owners in registry order: a replacement owner (an answer, an
    observation, a usage limit) belongs to the turn it took over, a later request starts the next turn."""
    if node == OWNER:
        return [(aid, status, meta) for aid, (status, meta) in rows.items()
                if meta.get("worker_type") == "owner" and str(meta.get("dispatch_depth")) == "1"
                and route_id in {meta.get("owner_route_id"), meta.get("route_id")}]
    turns = [(aid, status, meta) for aid, (status, meta) in rows.items()
             if meta.get("route_id") == route_id and meta.get("route_node") == node
             and meta.get("worker_type") != "owner"]
    return sorted(turns, key=lambda item: turn_of(item[2]))      # stable: registry order within a turn


def last_turn(turns) -> int:
    return max((turn_of(meta) for _, _, meta in turns), default=0)


def recorded_leg(meta) -> bool:
    """The recording, read-only unit route can keep its session and continue."""
    from unit_ephemeral import is_scratch_root
    return bool(meta.get("capability") == "unit" and meta.get("workflow_completion") == "runtime-v1"
                and meta.get("dispatch_depth") == "1" and meta.get("route_node") == "unit"
                and meta.get("artifact_root") and not is_scratch_root(meta["artifact_root"]))


def request_bound(route, cycle=None) -> bool:
    return (route.get("route_plan") is not None or "parent_cycle_id" in route
            or bool((cycle or {}).get("request_binding")))


def interrupted_end(status, meta) -> bool:
    """A launched recorded attempt a parent's correction could continue after settlement."""
    from dispatch_attempt_policy import (committed_outcome, deferred_completion, finished_verdict,
                                         readable_result, terminal_conflict_pending, verdict_pass)
    return (status == "done" and meta.get("launch_started") == "1" and recorded_leg(meta)
            and all(meta.get(key) for key in ("route_id", "route_hash", "route_file"))
            and meta.get("failure_class") not in {"cancelled", "fail"}
            and meta.get("parent_close_requested") != "1" and not verdict_pass(meta)
            and deferred_completion(meta) != "pending" and not terminal_conflict_pending(meta)
            and (readable_result(meta) == "BLOCKED" and meta.get("note") == "dead-worker-blocked"
                 or not finished_verdict(status, meta) and committed_outcome(status, meta) != "succeeded"))


def interrupted_turn_options(source, argv, *, correction=None) -> dict:
    """A replacement keeps the logical turn and uses its request or the parent's correction."""
    from dispatch_attempt_policy import content_refusal
    from dispatch_supervisor_terminal import api_unreachable
    text = ("Do the requested work. Preserve any earlier completed findings."
            if content_refusal(source.get("provider_failure_kind")) else
            "Continue the unfinished work after a network outage. Preserve any earlier completed findings."
            if api_unreachable(source) else
            "Continue the unfinished work after the usage limit. Preserve any earlier completed findings.")
    for index, token in enumerate(argv):
        if token.startswith("--continuation-text="):
            text = token.split("=", 1)[1]
            break
        if token == "--continuation-text" and index + 1 < len(argv):
            text = argv[index + 1]       # The interrupted turn's own request, even across another capacity stop.
            break
    return {"--continues-attempt-id": source["attempt_id"], "--turn": str(turn_of(source)),
            "--continuation-text": text if correction is None else correction}


def continued_by_later_turn(jobs, meta, *, launched=False) -> bool:
    """Whether a later turn of this unit route has taken over from this attempt (a row names it as `continues_attempt_id`;
    with `launched`, only a later turn whose launch started counts, as a registration alone runs nothing).

    A turn so taken over has nothing left to settle: its closure record was set aside when the next turn
    reopened the route, and the route's end (and its closure) is the last turn's. Only a unit leg's row can
    be continued, and an owner only on a route that kept a later request for it (`correct` on its closed
    route), so every other row answers False without reading the registry."""
    attempt = meta.get("attempt_id")
    route_id = (meta.get("owner_route_id") or meta.get("route_id")) if meta.get("worker_type") == "owner" else meta.get("route_id")
    if not attempt or not route_id or not jobs:
        return False
    if meta.get("capability") != "unit" and not (meta.get("worker_type") == "owner" and _store_path(jobs, route_id).exists()):
        return False
    from dispatch_registry_cache import registry_view
    return any((row := record.completion_metadata()).get("continues_attempt_id") == attempt
               and (not launched or row.get("launch_started") == "1")
               for record in registry_view(Path(jobs)).route_alias_candidates(route_id))


def superseded_count(path, *, unit=False) -> int:
    """How many finished turns set their closure aside."""
    route_file = Path(path)
    paths = route_file.parent.glob(f"{route_file.stem}.superseded-*.outcome.json")
    count = 0
    for path in paths:
        with contextlib.suppress(FileNotFoundError):  # a refused launch can restore the closure
            if not unit or json.loads(path.read_text()).get("terminal_gate_proven") is not False:
                count += 1
    return count


class Turn(NamedTuple):
    attempt_id: str
    prev_attempt_id: str
    turn: int
    text: str
    request_id: str


def request_attempts(jobs, route_id, node, rows, requests) -> dict:
    """Use an ordinary turn's deterministic id or the launched replacement's pinned request."""
    from dispatch_replacement import unit_correction_attempts
    replacements = unit_correction_attempts(jobs, chain(rows, route_id, node)) if node != OWNER else {}
    started = {}
    for item in requests:
        aid = replacements.get((item["id"], item["digest"])) or attempt_id_for(route_id, node, item["id"])
        if aid in rows:
            started[item["id"]] = aid
    return started


def pending_requests(jobs, route_id, node, rows, *, requests=None) -> list:
    if requests is None:
        requests = entries(jobs, route_id)
    if not requests:
        return []
    started = request_attempts(jobs, route_id, node, rows, requests)
    return [item for item in requests if item["id"] not in started and _digest(item["text"]) == item["digest"]]


def next_turn(jobs, route, node, rows) -> Optional[Turn]:
    """The oldest kept request no turn has started yet, as the turn it would start (None when none)."""
    turns = chain(rows, route["route_id"], node)
    if not turns:
        return None
    entry = next(iter(pending_requests(jobs, route["route_id"], node, rows)), None)
    if entry is None:
        return None
    aid = attempt_id_for(route["route_id"], node, entry["id"])
    return Turn(aid, turns[-1][0], last_turn(turns) + 1, entry["text"], entry["id"])


def route_rows(jobs, route_id) -> dict:
    from dispatch_registry_cache import registry_view
    rows = {}
    for record in registry_view(Path(jobs)).route_alias_candidates(route_id):
        meta = record.completion_metadata()
        if meta.get("route_id") == route_id and meta.get("attempt_id"):
            rows[meta["attempt_id"]] = (record.status, meta)
    return rows


def waiting_request(jobs, meta) -> bool:
    """Whether a request kept for this unit leg's route has no turn yet (the end notice then names `start`)."""
    route_id, node = meta.get("route_id"), meta.get("route_node")
    if not route_id or not node:
        return False
    requests = entries(jobs, route_id)
    return bool(requests and pending_requests(jobs, route_id, node, route_rows(jobs, route_id), requests=requests))


def notice_lines(jobs, meta, agent_home=None) -> tuple:
    """`(head, note)` an end notice adds for a unit leg: for a continued turn, which turn it is and its session, and
    for a turn a started later turn took over, that it is not the latest result (`head`); for a route with a request
    still kept, the `start` that runs it (`note`). Either may be ''."""
    if meta.get("capability") != "unit":
        if meta.get("worker_type") == "owner" and meta.get("session"):
            # An owner that took over from an earlier owner of its route says which session it ran in.
            if meta.get("continues_attempt_id"):
                return f"Turn {meta.get('turn') or '?'} of this route (session: {meta['session']}).", ""
            return (f"This owner took over from {meta.get('automatic_retry_of') or 'an earlier owner'} "
                    f"(session: {meta['session']}).", "")
        return "", ""
    head = ""
    if meta.get("continues_attempt_id"):
        head = f"Turn {meta.get('turn') or '?'} of this unit route (session: {meta.get('session') or 'unknown'})."
    if jobs and continued_by_later_turn(jobs, meta, launched=True):
        # A late notice of a turn a later, started turn took over: its result is not the route's latest.
        head = (f"{head} A later turn continued it" if head else
                "An earlier turn of this unit route; a later turn continued it") + ", so this is not its latest result."
    note = ""
    if jobs and meta.get("route_file") and waiting_request(jobs, meta):
        from parent_next_directive import resume_command
        note = ("A request kept for this unit route is waiting for its next turn; run "
                + resume_command(Path(meta["route_file"]), jobs, agent_home=agent_home or Path(__file__).resolve().parents[1])
                + " to start it.")
    import discussion_guest      # a temporary member of a discussion (12-22): its answer is taken into the record here
    return head, "\n".join(filter(None, (note, discussion_guest.notice(meta))))


def ready_to_continue(jobs, route, path, node, rows) -> Optional[Turn]:
    """The next turn when it may start now, else None: the one judgment `_slot` and `_advance` share.

    It may start when a kept request has no turn yet, the last turn ended, and the route is either closed
    (closure recorded, completion settled, not closed by autoclose) or already reopened for it (a set-aside
    closure record is newer than the last turn's end: the count of them has caught up with the turns).
    A running turn, a turn that ended but whose route is not yet closed, and no request are all None."""
    turn = next_turn(jobs, route, node, rows)
    if turn is None:
        return None
    turns = chain(rows, route["route_id"], node)
    last_id, last_status, last_meta = turns[-1]
    if last_status != "done":
        return None
    from dispatch_notice_state import closed_outcome
    closed = closed_outcome(Path(path), route)
    if closed:
        if closed.get("autoclose") or closed.get("finish_pending"):
            return None
        if node != OWNER and closed.get("terminal_gate_proven") is False:
            return None   # a corrected interruption still belongs to this turn
        if node == OWNER and closed.get("terminal_gate_proven") is not True:
            return None
        from dispatch_terminal_commit import owner_completion_state
        # An owner's route takes a later request only after a PASS it settled; a unit route also after a FAIL.
        settled = {"complete"} if node == OWNER else {"complete", "not-applicable"}
        if owner_completion_state(jobs, last_status, last_meta).state not in settled:
            return None
        return turn
    return turn if superseded_count(path, unit=node != OWNER) >= last_turn(turns) else None


def reopen(path, *, expected=None) -> Optional[Path]:
    """Set the closure record aside so the route can start its next turn (never deletes it); the set-aside path."""
    from capability_route_close import _exclusive_lock, outcome_path, retire_stale_closure
    path = Path(path)
    if expected is None:
        return retire_stale_closure(path)
    # Share the lock used to promote an unproven outcome to a proven terminal result.
    with _exclusive_lock(path.with_name(f".{path.stem}.outcome.lock")):
        try:
            if json.loads(outcome_path(path).read_text()) == expected:
                return retire_stale_closure(path)
        except FileNotFoundError:
            pass
    return None


def restore_closure(path, set_aside) -> bool:
    """Put a closure `reopen` set aside back when the next turn did not start; never over a newer closure."""
    from capability_route_close import outcome_path
    try:
        os.link(set_aside, outcome_path(Path(path)))
    except OSError:
        return False        # the route was closed again meanwhile, or the set-aside record is gone: leave both
    with contextlib.suppress(OSError):
        os.unlink(set_aside)
    return True


# -- the session ------------------------------------------------------------------------------------

class SessionPlan(NamedTuple):
    kind: str                       # "resumed" | "fresh"
    reason: str                     # "" when resumed, else one of REASONS
    session_id: str
    source: str                     # the file to carry to the new home ("" when nothing moves)
    relative: str = ""              # that file's place under a worker home

    @property
    def row_value(self) -> str:
        return "resumed" if self.kind == "resumed" else f"fresh:{self.reason}"


# The session a supervised owner announces before its first turn (Claude and OpenCode supervisors).
SUPERVISOR_SESSION = re.compile(r'"type"\s*:\s*"dispatch\.supervisor\.session"[^\n]*?"session_id"\s*:\s*"([^"]+)"')


def session_id_of(meta) -> str:
    """The harness session a finished turn ran in ('' when it cannot be read)."""
    if meta.get("session_id"):
        return meta["session_id"]
    pattern = {"codex": r'"thread_id"\s*:\s*"([^"]+)"', "opencode": r'"sessionID"\s*:\s*"([^"]+)"',
               "claude": r'"session_id"\s*:\s*"([^"]+)"'}.get(meta.get("harness"))
    owner = meta.get("worker_type") == "owner"
    fallback = ""
    # A retained chain may span large JSONL logs. Stop at the native ID unless an
    # owner announcement can supersede it, and never read a pipe or linked file.
    try:
        fd = os.open(meta.get("log_file") or meta.get("log") or "", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, encoding="utf-8", errors="replace") as log:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                return ""
            for line in log:
                if owner and (announced := SUPERVISOR_SESSION.search(line)):
                    return announced.group(1)
                if pattern and not fallback and (found := re.search(pattern, line)):
                    fallback = found.group(1)
                    if not owner:
                        return fallback
    except OSError:
        return ""
    return fallback


def session_file(meta, session_id) -> Optional[Path]:
    """The one file that holds a turn's session in its worker home (Claude, Codex); None when absent."""
    home = meta.get("runtime_home") or ""
    if not session_id or not home or not os.path.isabs(home):
        return None
    root = Path(home)
    pattern = {"claude": f"projects/*/{session_id}.jsonl",
               "codex": f"sessions/*/*/*/rollout-*{session_id}.jsonl"}.get(meta.get("harness"))
    if pattern is None:
        return None
    return next((p for p in sorted(root.glob(pattern)) if p.is_file()), None)


def opencode_session_exists(session_id) -> bool:
    """OpenCode keeps sessions in one shared store; read it, because `session export` starts the person's
    shared service from this environment when none is running."""
    import opencode_runtime
    return opencode_runtime.read_session_observation(session_id, generation="v2")["state"] == "observed"


def ended_without_result(meta) -> bool:
    """Whether the runtime, not the model, ended this attempt with no result: its supervisor failed, its process
    was killed or went silent (`route_authority`'s `runtime` and `silent` ends). A usage limit is not one."""
    from dispatch_replacement import DEATH_NOTES
    from dispatch_supervisor_terminal import runtime_ended_without_result
    return runtime_ended_without_result(meta) or meta.get("note") in DEATH_NOTES


def session_plan(jobs, prev_attempt_id, harness, *, exists=None) -> SessionPlan:
    """Whether the turn after `prev_attempt_id` wakes its session on `harness`, or starts a fresh one.

    A session the runtime ended without a result (killed mid-tool, a supervisor error, a resume that failed)
    is not woken: the next attempt starts fresh, so one broken session is never retried in the same lineage."""
    exists = exists or opencode_session_exists
    from dispatch_completion_join import exact_attempt_row
    try:
        meta = exact_attempt_row(Path(jobs), prev_attempt_id).metadata
    except Exception:  # noqa: BLE001 -- an unreadable previous row is a missing session
        return SessionPlan("fresh", "session-missing", "", "")
    if meta.get("harness") != harness:
        return SessionPlan("fresh", "harness-changed", "", "")
    if ended_without_result(meta):
        return SessionPlan("fresh", "resume-refused", "", "")
    session_id = session_id_of(meta)
    if harness == "opencode":
        from opencode_runtime import is_v2
        if not is_v2():
            return SessionPlan("fresh", "store-unsupported", "", "")
        if session_id and exists(session_id):
            return SessionPlan("resumed", "", session_id, "")
        return SessionPlan("fresh", "session-missing", "", "")
    source = session_file(meta, session_id)
    if source is None:
        return SessionPlan("fresh", "session-missing", "", "")
    return SessionPlan("resumed", "", session_id, str(source), str(source.relative_to(meta["runtime_home"])))


def plan_for_args(args, jobs, harness) -> Optional[SessionPlan]:
    """The launch's session plan (None for a first turn), decided once and kept on `args`."""
    prev = getattr(args, "continues_attempt_id", None)
    if not prev:
        return None
    if getattr(args, "session_plan", None) is None:
        args.session_plan = session_plan(jobs, prev, harness)
    return args.session_plan


def owner_predecessor(args) -> str:
    """The earlier owner of the same route this owner launch takes over from: the one it replaces
    (`--automatic-retry-of`: an answer, an observation, a usage limit) or the turn it follows
    (`--continues-attempt-id`: a later request on a closed route). '' for a route's first owner."""
    if getattr(args, "worker_type", None) != "owner" or str(getattr(args, "dispatch_depth", "")) != "1":
        return ""
    return getattr(args, "automatic_retry_of", None) or getattr(args, "continues_attempt_id", None) or ""


def owner_last_context(jobs, prev, plan, harness) -> Optional[int]:
    """Last request input from the exact previous owner, bounded and unknown on missing evidence."""
    try:
        if harness == "claude":
            return claude_usage(plan.source, plan.session_id)
        if harness != "codex":
            return None  # OpenCode's existing context reader includes output, so it is not this measure.
        from dispatch_completion_join import exact_attempt_row
        meta = exact_attempt_row(Path(jobs), prev).metadata
        path = Path(meta.get("log_file") or meta.get("log") or "")
        with path.open("rb") as stream:
            stream.seek(0, os.SEEK_END)
            start = max(0, stream.tell() - 8 * 1024 * 1024)
            stream.seek(start)
            if start:
                stream.readline()
            lines = stream.read().splitlines()
        for line in reversed(lines):
            try:
                row = json.loads(line)
            except (ValueError, UnicodeDecodeError):
                continue
            if isinstance(row, dict) and row.get("type") == "dispatch.supervisor.token_usage":
                usage = row.get("token_usage")
                last = usage.get("last") if isinstance(usage, dict) else None
                return input_tokens(last, ("input_tokens",))
    except Exception:  # unreadable evidence falls back to the exact Codex rollout
        pass
    return codex_usage(plan.source, plan.session_id) if harness == "codex" else None


def owner_plan_for_args(args, jobs, harness, *, keeps_session=True) -> Optional[SessionPlan]:
    """The same session decision a unit turn uses, for an owner that takes over from an earlier owner.

    `keeps_session` False is a launch whose transport cannot wake a session (no supervisor): it starts fresh."""
    prev = owner_predecessor(args)
    if not prev:
        return None
    if getattr(args, "session_plan", None) is None:
        plan = session_plan(jobs, prev, harness)
        if plan.kind == "resumed" and not keeps_session:
            plan = SessionPlan("fresh", "resume-refused", "", "")
        if (plan.kind == "resumed" and getattr(args, "continues_attempt_id", None)
                and not getattr(args, "automatic_retry_of", None)):
            tokens = owner_last_context(jobs, prev, plan, harness)
            if tokens is not None and tokens > THRESHOLDS[1]:
                args.owner_previous_result = previous_result(jobs, prev)
                if args.owner_previous_result:
                    plan = SessionPlan("fresh", "context-boundary", "", "")
        args.session_plan = plan
    return args.session_plan


def transplant(plan, new_home) -> None:
    """Carry the one session file (and Claude's same-named folder) into the new worker home; never move the source."""
    if plan is None or plan.kind != "resumed" or not plan.source:
        return
    source = Path(plan.source)
    destination = Path(new_home) / plan.relative
    if destination.is_file() and os.path.samefile(source, destination):
        return      # the new attempt runs in the same home (a networked Codex owner's home is its worktree's): nothing moves
    destination.parent.mkdir(parents=True, exist_ok=True)
    try:
        shutil.copy2(source, destination)
        sibling = source.with_suffix("")
        if sibling.is_dir():
            shutil.copytree(sibling, destination.with_suffix(""), symlinks=True, dirs_exist_ok=True)
        if not destination.is_file() or destination.stat().st_size != source.stat().st_size:
            raise ContinueError("session-transplant-incomplete")
    except (OSError, ContinueError):
        # A partial copy would hold the session id a fresh start of this launch then uses.
        with contextlib.suppress(OSError):
            destination.unlink()
        raise


# -- the turn's prompt ------------------------------------------------------------------------------

def previous_result(jobs, prev_attempt_id, *, after_capacity=False) -> str:
    """The previous turn's sealed summary, crossing an interrupted turn if necessary."""
    from dispatch_completion_join import exact_attempt_row
    try:
        import work_intent
        meta = exact_attempt_row(Path(jobs), prev_attempt_id).metadata
        scope = ("route_id", "route_hash", "route_node")
        seen = set()
        while meta["attempt_id"] not in seen:
            aid = meta["attempt_id"]
            seen.add(aid)
            summary = work_intent.sealed_summary(meta, aid)
            if summary or not after_capacity or not meta.get("continues_attempt_id"):
                return summary
            prior = exact_attempt_row(Path(jobs), meta["continues_attempt_id"]).metadata
            if any(meta.get(key) != prior.get(key) for key in scope):
                break
            meta = prior
    except Exception:  # noqa: BLE001 -- no prior summary is a valid handoff
        pass
    return ""


def _interruption_context(jobs, args, number):
    """Use the observed stop and the requests of this logical turn in launch order."""
    from dispatch_completion_join import JoinContractError, exact_attempt_row
    from dispatch_attempt_policy import content_refusal
    from dispatch_replacement import UNIT_CORRECTED, death_kind, verified_unit_turn_claims
    requests = []
    opening = "The earlier attempt ended before completing the turn."
    try:
        row = exact_attempt_row(Path(jobs), args.continues_attempt_id)
        meta = row.metadata
        if content_refusal(meta.get("provider_failure_kind")):
            opening = "The earlier attempt ended without a result."
        elif death_kind(row.raw.split("\t"), meta, jobs=jobs) == "capacity":
            opening = "The worker stopped at a usage limit."
        scope = ("route_id", "route_hash", "route_node")
        if (meta.get("capability") != "unit" or turn_of(meta) != number
                or args.automatic_retry_of != row.attempt_id
                or any(getattr(args, key, meta[key]) != meta[key] for key in scope)):
            return opening, requests
        route_id, node = meta["route_id"], meta["route_node"]
        kept = {(item["id"], item["digest"]): item["text"] for item in entries(jobs, route_id)
                if _digest(item["text"]) == item["digest"]}
        if kept:
            origin, claims = verified_unit_turn_claims(jobs, row.attempt_id)
            refs = [ref for ref in kept if origin.get("launch_started") == "1"
                    and attempt_id_for(route_id, node, ref[0]) == origin["attempt_id"]]
            for claim in claims:
                proof = claim["proof"]
                if proof.get("death_kind") == UNIT_CORRECTED:
                    ref = proof["unit_correction"]
                    refs.append((ref["id"], ref["digest"]))
            requests = [kept[ref] for ref in dict.fromkeys(refs) if ref in kept]
    except (OSError, ValueError, KeyError, JoinContractError):
        pass  # Unverifiable history does not become instructions for this attempt.
    return opening, requests


def _resume_memory_metadata(args, jobs, predecessor, metadata_block):
    import worker_bootstrap as wb

    block = wb.memory_changes_block(jobs, predecessor, attempt_id=getattr(args, "attempt_id", ""),
                                    labels=list(wb._work_style_labels(args)),
                                    worktree=getattr(args, "worktree", None),
                                    owner_field_only=bool(owner_predecessor(args)))
    if block:
        return metadata_block.rstrip("\n") + f"\n\n{block}\n"
    return metadata_block


def turn_prompt(args, plan, metadata_block, brief, jobs) -> str:
    """What the continued turn is told. A woken session already holds the brief and the kernel's rules:
    it gets this turn's dispatch facts and text. A replacement finishes the existing report.
    A fresh session gets the original brief and the previous result with the text."""
    number = int(getattr(args, "turn", 0) or 2)
    text = getattr(args, "continuation_text", "") or ""
    interrupted = bool(getattr(args, "automatic_retry_of", None))
    resumed = plan is not None and plan.kind == "resumed"
    if resumed:
        metadata_block = _resume_memory_metadata(args, jobs, args.continues_attempt_id, metadata_block)
    previous = previous_result(jobs, args.continues_attempt_id, after_capacity=interrupted)
    carried = f"Previous turn's result (turn {number - 1}):\n{previous}\n\n" if previous else ""
    if interrupted:
        stop, earlier = _interruption_context(jobs, args, number)
        opening = f"{stop} Resume the interrupted turn"
        report = ("Finish the interrupted turn's report under artifact_output_dir. "
                  "If that file already exists, continue from what is there. Keep earlier findings.")
        if earlier and earlier[-1] == text:  # a capacity retry carries the last request again
            earlier.pop()
        if earlier:
            history = "\n\n".join(request.rstrip() for request in earlier)
            carried += f"Earlier requests for this turn, in order:\n{history}\n\n"
        request = f"{carried}Request for the interrupted turn:\n{text.rstrip()}\n"
        if resumed:
            return (f"{opening} in this session within the same scope. {report} End as before.\n\n"
                    f"{metadata_block}\n{request}")
        reason = plan.reason if plan else "session-missing"
        return (f"{brief.rstrip()}\n\n{opening} in a fresh session ({reason}) within the same scope. "
                f"{report}\n\n{request}")
    if resumed:
        return (f"This is turn {number} of the same assignment, in the same session. The dispatch facts below "
                f"are this turn's: write this turn's report under its artifact_output_dir, and keep the "
                f"earlier report as it is. End as before.\n\n{metadata_block}\n{carried}"
                f"Request for this turn:\n{text.rstrip()}\n")
    return (f"{brief.rstrip()}\n\nThis is turn {number} of this assignment; the earlier turn's session could "
            f"not be woken ({plan.reason if plan else 'session-missing'}), so you start fresh. Write this "
            f"turn's report under your artifact_output_dir and leave the earlier report as it is.\n\n"
            f"{carried}Request for this turn:\n{text.rstrip()}\n")


def is_review_reply(route, args):
    """Distinguish an advisory turn from ordinary follow-ups to user-named units."""
    if (not route.get("slug", "").startswith("review-reply-") or args.unit != "general/explore"
            or not args.continues_attempt_id):
        return False
    from dispatch_completion_join import JoinContractError, exact_attempt_row
    from unit_ephemeral import is_scratch_root
    try:
        origin = exact_attempt_row(args.jobs_path, args.continues_attempt_id)
        return (is_scratch_root(route.get("artifact_root")) and origin.raw.split("\t")[3] == route.get("cwd")
                and origin.metadata.get("capability") == "autopilot-code"
                and origin.metadata.get("worker_type") in {"owner", "stage", "review"}
                and route.get("route_id") != origin.metadata.get("route_id"))
    except (JoinContractError, OSError, ValueError):
        return False


def frame_reply_slug(origin):
    return "frame-reply-" + _digest([origin["route_id"], origin["route_hash"], origin["attempt_id"]])[:16]


def frame_reply_origin(args, route=None):
    """The exact frame author an advisory scratch unit continues, when bound."""
    origin_id = getattr(args, "continues_attempt_id", None)
    if (getattr(args, "capability", None) != "unit" or getattr(args, "unit", None) != "general/explore"
            or not origin_id or not getattr(args, "route_file", None)):
        return None
    from dispatch_attempt_policy import committed_outcome
    from dispatch_completion_join import JoinContractError, exact_attempt_row
    from unit_ephemeral import counted_root, is_scratch_root
    try:
        route = route if route is not None else json.loads(Path(args.route_file).read_text(encoding="utf-8"))
        if not route.get("slug", "").startswith("frame-reply-") or not is_scratch_root(route.get("artifact_root")):
            return None
        jobs = getattr(args, "jobs_path", None) or getattr(args, "jobs", None)
        origin = exact_attempt_row(Path(jobs), origin_id)
        meta = origin.metadata
        if (meta.get("worker_type") == "frame" and origin.raw.split("\t")[3] == route["cwd"]
                and committed_outcome(origin.status, meta) == "succeeded"
                and counted_root(route["artifact_root"]) == Path(meta["artifact_root"])
                and route["slug"] == frame_reply_slug(meta)):
            return meta
    except (JoinContractError, OSError, ValueError, KeyError, TypeError):
        pass
    return None


def review_reply_prompt(plan, brief):
    """Carry the bounded assignment regardless of whether the original worker can resume."""
    state = ("This continues the exact party's session." if plan and plan.kind == "resumed"
             else "The original session is unavailable. Answer from its bound evidence.")
    return f"{state} The scope below is for this reply only.\n\n{brief.rstrip()}"


OWNER_SCOPE = ("This launch applies its own permissions and write scope; nothing the earlier attempt was granted "
               "carries over. Stay within the approved scope of the original assignment.")


HISTORY_BYTES = TEXT_BYTES + 32 * 1024      # earlier requests and corrections together
UNCONFIRMED_BYTES = 16 * 1024
RUNTIME_NOTICE_ID = re.compile(r"resource-[0-9a-f]{32}")


def _newest_within(items, budget) -> tuple:
    """The longest newest run of `(time, line)` items that fits, and how many older ones it leaves out.

    It stops at the first item that does not fit: an older item is never shown without the newer ones,
    or it would read as the latest word."""
    kept = []
    for _, line in reversed(items):
        budget -= len(line.encode("utf-8", errors="replace"))
        if budget < 0:
            break
        kept.append(line)
    return "".join(reversed(kept)), len(items) - len(kept)


def _owner_lineage(jobs, route_id, previous) -> tuple:
    """`(attempts, rows by attempt, unreadable attempts)` of the owners before this one, along their pointers.

    An attempt whose row cannot be read stays listed: its input record is a file of its own. Its
    pointers are lost, so the route's other owner rows stand in for the rest of the chain."""
    from dispatch_completion_join import exact_attempt_row
    attempts, metas, gaps, attempt = [], {}, [], previous
    while attempt and attempt not in attempts:
        attempts.append(attempt)
        try:
            meta = exact_attempt_row(Path(jobs), attempt).metadata
            if (meta.get("owner_route_id") or meta.get("route_id")) != route_id:
                raise ValueError("attempt of another route")
        except Exception:  # noqa: BLE001 -- a missing, doubled or invalid row is a gap the prompt names
            gaps.append(attempt)
            break
        metas[attempt] = meta
        attempt = (meta.get("automatic_retry_of") or meta.get("replacement_original_attempt_id")
                   or meta.get("continues_attempt_id"))
    if gaps:
        try:
            from dispatch_registry_cache import registry_view
            rows = {}       # not `route_rows`: an owner row may name its route in `owner_route_id` only
            for record in registry_view(Path(jobs)).route_alias_candidates(route_id):
                meta = record.completion_metadata()
                if meta.get("attempt_id"):
                    rows[meta["attempt_id"]] = (record.status, meta)
            for aid, _, meta in chain(rows, route_id, OWNER):
                if aid not in metas:
                    metas[aid] = meta
                    if aid not in attempts:
                        attempts.append(aid)
        except Exception:  # noqa: BLE001 -- the gap is already named
            pass
    return attempts, metas, gaps


def owner_prior_context(jobs, route_id, previous, current, route_entries, *, own="", replaced=None,
                        carried=()) -> str:
    """What a fresh owner does not hold of this route: earlier turns' requests and its owners' corrections.

    One list, oldest first, so that the later of two differing items is plain. A correction is listed as one
    only when an owner is recorded to have received it; an uncertain delivery is listed apart as not an
    instruction, and anything left out or unreadable is named. `current` is the attempt whose request the
    caller gives itself (with `replaced`, the replaced turn's request stays in the list, in its place).
    `own` is this launch's attempt; `replaced` and `carried` are the replaced attempt and the refs this launch's
    recovery context holds."""
    from dispatch_owner_input import UNCONSUMED_STATES, _path, correction_receipt
    from dispatch_replacement import delivered_correction_refs
    attempts, metas, gaps = _owner_lineage(jobs, route_id, previous)
    attempts = [aid for aid in attempts if aid != own]     # a row already registered is not an earlier owner
    bad_requests, unreadable = set(), set()
    correction_receipt(_store_path(jobs, route_id), bad_requests)
    turn_ids = [attempt_id_for(route_id, OWNER, item["id"]) for item in route_entries]
    if current in turn_ids:
        earlier = route_entries[:turn_ids.index(current) + bool(replaced)]
    elif gaps or replaced:
        earlier = [item for item, aid in zip(route_entries, turn_ids) if aid != current]
    else:
        # Legacy launch metadata can omit the current attempt; only established predecessors are safe.
        earlier = [item for item, aid in zip(route_entries, turn_ids) if aid in attempts]
    confirmed, unconfirmed = [], []      # (time, order, line)

    def add(target, at, source, **fields):
        line = json.dumps(fields, ensure_ascii=False) + "\n"
        try:
            line.encode("utf-8")
        except UnicodeError:
            unreadable.add(source)
            return
        at = at if isinstance(at, (int, float)) else 0
        target.append(((at, len(confirmed) + len(unconfirmed)), line))

    for item in earlier:
        if _digest(item["text"]) != item["digest"]:
            bad_requests.add(str(_store_path(jobs, route_id)))
            continue
        add(confirmed, item.get("at"), str(_store_path(jobs, route_id)),
            kind="request", id=item["id"], text=item["text"])
    carried = {tuple(ref) for ref in carried}       # the recovery context of this launch already gives these
    given = set()
    for aid in attempts:
        if aid in metas:
            given.update(tuple(ref) for ref in delivered_correction_refs(jobs, aid, metas[aid]))
    paths = {}
    for aid in attempts:
        try:
            paths[aid] = _path(jobs, aid)
        except Exception:  # noqa: BLE001 -- a damaged pointer is not an attempt id; the gap names it
            continue
    undelivered = {}
    for aid, path in paths.items():
        receipt = correction_receipt(path, unreadable)
        if not receipt:
            continue
        if receipt.get("schema_version") != 1 or receipt.get("attempt_id") != aid:
            unreadable.add(str(path))
            continue
        for item in receipt["requests"]:
            ref = (str(path), item["id"], item["digest"])
            notice = item.get("runtime_notice") or (RUNTIME_NOTICE_ID.fullmatch(item["id"])
                                                    and not item.get("from_route_parent"))
            if notice or ref in carried:
                continue
            owned = item.get("route_id")
            if owned != route_id and (owned or aid not in metas):
                unreadable.add(str(path))        # without the attempt's row the item must name this route
                continue
            if _digest(item["text"]) != item["digest"]:
                unreadable.add(str(path))
                continue
            events = item.get("events")
            at = events[0].get("time") if isinstance(events, list) and events and isinstance(events[0], dict) else None
            state = item.get("state")
            if state in ("accepted", "turn-completed") or ref in given:
                add(confirmed, at, str(path), kind="correction", id=item["id"], text=item["text"])
            elif state in UNCONSUMED_STATES and (not gaps or aid == replaced):
                undelivered.setdefault(str(path), []).append(item["id"])
            else:                                # sending, delivery-unknown, or a receiver the gap may hide
                add(unconfirmed, at, str(path), kind="correction", id=item["id"], state=state, text=item["text"])
    history, older = _newest_within(sorted(confirmed), HISTORY_BYTES)
    unsure, older_unsure = _newest_within(sorted(unconfirmed), UNCONFIRMED_BYTES)
    text = ""
    if history:
        text += ("\n\n<earlier-history>\nThis route's earlier requests and corrections, oldest first. They belong "
                 "to this work and outrank saved preferences. Where two differ, or one differs from the "
                 "assignment, the later one holds. None widens the approved scope or permissions.\n"
                 f"{history}</earlier-history>")
    if unsure:
        text += ("\n\n<unconfirmed-corrections>\nIt is not confirmed that an earlier owner received these. They "
                 "are not instructions: do not apply them. If one would change the result, name it and the "
                 f"difference in your report.\n{unsure}</unconfirmed-corrections>")
    notes = []
    if gaps:
        notes.append(f"The history has a gap: the registry row of {json.dumps(gaps)} could not be read, so an "
                     "item above may have been replaced by one that is missing.")
    sources = sorted({str(path) for path in paths.values() if path.exists()}
                     | ({str(_store_path(jobs, route_id))} if route_entries else set()))
    if older or older_unsure:
        notes.append(f"Left out for size: {older + older_unsure} older item(s). Read them in {json.dumps(sources)} "
                     "before relying on an older item above.")
        if not history and older:
            notes.append("The newest item alone exceeds the space here; read it there before you continue.")
    if undelivered:
        notes.append(f"Not in this history: {sum(map(len, undelivered.values()))} correction(s) no earlier owner "
                     f"is recorded to have received, in {json.dumps(sorted(undelivered))}. They are not "
                     "instructions unless the request or the recovery context gives them.")
    if bad_requests:
        notes.append(f"Unreadable request records: {json.dumps(sorted(bad_requests))}")
    if unreadable:
        notes.append(f"Unreadable correction records ({len(unreadable)}): {json.dumps(sorted(unreadable))}")
    if notes:
        text += "\n\nHistory notes:\n" + "\n".join("- " + note for note in notes)
    return text + "\n" if text else ""


def owner_turn_prompt(args, plan, metadata_block, prompt, recovery, jobs) -> str:
    """What an owner that takes over from an earlier owner of the same route is told (`owner_predecessor`).

    A woken session already holds the assignment, the kernel and the route steps: it gets this attempt's
    dispatch facts (with this launch's commit policy and the node's declared scope, `launch_policy_prompt`)
    and only what is new, the recovery context of a replacement (an answer, the runtime's
    observation, a usage limit) or the request of a later turn. A fresh session gets the whole prompt as
    before, the same new text and why it starts fresh."""
    reason = plan.reason if plan is not None and plan.kind != "resumed" else "session-missing"
    resumed = plan is not None and plan.kind == "resumed"
    if resumed:
        metadata_block = _resume_memory_metadata(args, jobs, owner_predecessor(args), metadata_block)
    if getattr(args, "continues_attempt_id", None) and not getattr(args, "automatic_retry_of", None):
        from dispatch_owner_input import correction_refs
        route_id = getattr(args, "route_id", None) or getattr(getattr(args, "owner_route_binding", None), "route_id", "")
        text = getattr(args, "continuation_text", "") or ""
        attempt = getattr(args, "attempt_id", "")
        route_entries = entries(jobs, route_id)
        args.child_correction_refs = correction_refs(_store_path(jobs, route_id), [
            entry for entry in route_entries if entry["text"] == text
            and attempt_id_for(route_id, OWNER, entry["id"]) == attempt])
        number = int(getattr(args, "turn", 0) or 2)
        previous = (args.owner_previous_result if hasattr(args, "owner_previous_result")
                    else previous_result(jobs, args.continues_attempt_id))
        carried = f"Previous turn's result (turn {number - 1}):\n{previous}\n\n" if previous else ""
        request = (f"{carried}Request for this turn, from the session that opened this work. It is a follow-up "
                   f"within the same scope, not an approval of work beyond it:\n"
                   f"{text.rstrip()}\n")
        kept = "The earlier turn ended PASS; its report, review records and closure stay as they are."
        if resumed:
            return (f"This is turn {number} of the same assignment on the same route, in the same session. {kept} "
                    f"{OWNER_SCOPE} The dispatch facts below are this turn's: write this turn's report under its "
                    f"artifact_output_dir. End with the final handoff as before.\n\n{metadata_block}\n{request}")
        prior_context = owner_prior_context(jobs, route_id, args.continues_attempt_id, attempt, route_entries,
                                            own=attempt)
        why = ("The earlier session ended above the 700K work boundary, so you start fresh from the "
               "assignment and the previous turn's result" if reason == "context-boundary" else
               f"Its session could not be woken ({reason}), so you start fresh")
        # The request comes after the history: it is the latest instruction.
        return (f"{prompt.rstrip()}\n\nThis is turn {number} of this assignment. {kept} {why}; "
                f"write this turn's report under your artifact_output_dir."
                f"{prior_context}\n\n{request}")
    if resumed:
        if getattr(args, "automatic_retry_of", None):
            # The woken session holds the later request itself, but its children read this
            # launch's refs: carry that request's ref through the replacement lineage too.
            taken_over_turn(jobs, args.automatic_retry_of, args=args)
        # A retry without a recovery brief still needs a request after the dispatch facts.
        if not recovery:
            recovery = "\n\nRequest for the interrupted turn:\nContinue the existing assignment.\n"
        return (f"This continues the earlier owner's work on the same route, in its own session, as a new attempt. "
                f"{OWNER_SCOPE} The dispatch facts below are this attempt's. Read the context that follows, then "
                f"continue; end with the final handoff as before.\n\n{metadata_block}{recovery}")
    number, asked = taken_over_turn(jobs, args.automatic_retry_of, args=args)
    later = (f"The earlier owner was turn {number} of this route, a later request after the first turn ended PASS; "
             f"that turn's request:\n{asked.rstrip()}\n") if asked else ""
    route_id = getattr(args, "route_id", None) or getattr(getattr(args, "owner_route_binding", None), "route_id", "")
    route_entries = entries(jobs, route_id) if route_id else []
    prior_context = ""
    # The store exists only once the route took later requests; unreadable, it is named and corrections still go.
    if route_id and _store_path(jobs, route_id).exists():
        prior_context = owner_prior_context(
            jobs, route_id, args.automatic_retry_of, getattr(args, "turn_attempt_id", None), route_entries,
            own=getattr(args, "attempt_id", ""), replaced=args.automatic_retry_of,
            carried=getattr(args, "child_correction_refs", ()))
    if asked and (prior_context or recovery):
        later += ("If the recovery context or a later history entry confirms a correction to this request, "
                  "follow the latest confirmed correction. Otherwise follow the request as written.\n")
    return (f"{prompt}{prior_context}{recovery}{later}\nThe earlier owner's session could not be woken ({reason}), "
            "so this attempt starts fresh from the assignment and the recovery context above.\n")


def taken_over_turn(jobs, attempt, *, args=None) -> tuple:
    """`(turn, request text)` of the later owner turn `attempt` belongs to, through its replacements;
    `(1, "")` for a route's first turn or an unreadable row."""
    from dispatch_completion_join import exact_attempt_row
    seen = set()
    try:
        while attempt and attempt not in seen and len(seen) < 16:
            seen.add(attempt)
            meta = exact_attempt_row(Path(jobs), attempt).metadata
            if meta.get("continues_attempt_id"):
                route_id = meta.get("owner_route_id") or meta.get("route_id")
                entry = next((item for item in entries(jobs, route_id)
                              if attempt_id_for(route_id, OWNER, item["id"]) == attempt), None)
                if entry and args is not None:
                    from dispatch_owner_input import correction_refs
                    args.turn_attempt_id = attempt
                    args.child_correction_refs = (correction_refs(_store_path(jobs, route_id), [entry])
                                                  + list(getattr(args, "child_correction_refs", [])))
                return turn_of(meta), entry["text"] if entry else ""
            attempt = meta.get("automatic_retry_of") or meta.get("replacement_original_attempt_id")
    except Exception:  # noqa: BLE001 -- an unreadable lineage carries no later request
        pass
    return 1, ""


# -- how long a finished turn's worker home is kept ---------------------------------------------------

def keep_window(meta, rows, default, main_state="unknown") -> float:
    """Seconds a finished worker home waits before it may be removed (`default` for every home but one kind).

    The one kind is the last turn of a unit route that is still open to another turn: the home holds the
    session the next turn wakes. A turn a later turn already continued, and a route the runtime closed
    after it sat unused, keep the ordinary window. A leg a worker started is kept while that worker's row
    is live; a leg the main session started while that session lives (`main_state` live), for the
    ordinary window once it is gone (dead), and for the route's own unused-route window when it cannot
    be told (unknown). Live is capped at that same unused-route window, so a session left open for days
    does not keep every home it called. The two numbers are `route_autoclose`'s, not new ones."""
    if meta.get("capability") != "unit" or meta.get("workflow_completion") != "runtime-v1":
        return default
    attempt = meta.get("attempt_id")
    if any(other.meta.get("continues_attempt_id") == attempt for other in rows.values()):
        return default
    route_file = meta.get("route_file")
    try:
        closed = json.loads(Path(route_file).with_name(Path(route_file).stem + ".outcome.json").read_text())
    except (OSError, ValueError, TypeError):
        closed = None
    if isinstance(closed, dict) and closed.get("autoclose"):
        return default
    import route_autoclose
    caller = rows.get(meta.get("caller_attempt_id") or "")
    if meta.get("caller_attempt_id"):
        return route_autoclose.IDLE_SECONDS if caller is not None and caller.status in {"open", "running"} else default
    if main_state == "live":
        return route_autoclose.IDLE_SECONDS
    return route_autoclose.IDLE_SECONDS if main_state == "unknown" else route_autoclose.QUIET_SECONDS
