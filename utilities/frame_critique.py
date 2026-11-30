"""Run and retain an advisory cross-critique of two completed frame briefs."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time

import artifact_producer
from artifact_receipt import _write_once
from capability_route_markers import completion_dir
from codex_dispatch_terminal import review_dialogue_report_bytes as report_bytes
from dispatch_attempt_policy import OPEN_STATES, committed_outcome
from dispatch_completion_join import JoinContractError, exact_attempt_row, join_selected_attempts, route_completion_evidence
from dispatch_contract import attempt_process_quiescence, completion_attempt_readiness, completion_marker_is_current
from dispatch_lifecycle import DETACHED, run_forwarding_termination, select_launch_lifecycle
import route_authority
import route_parent_close
from route_plan import FRAME_PAIR, RECORD_RELATIVE, frame_legs
import unit_continue
import work_intent
import workflow_state

SECONDS = 8 * 60
DIRECTORY = "_internal/frame-cross-critique"
CANDIDATE = re.compile(r"^Cross-critique: (state-schema|approval-recovery|shared-harness) \| (\S[^\r\n]{0,399})$",
                       re.MULTILINE)
NATIVE_PROVIDERS = {"claude": "anthropic", "codex": "openai"}
REPORT_HEADER = b"# Frame cross-critique\n\n```json\n"
REPORT_BODY = b"\n```\n\n"


def _read(path):
    return json.loads(report_bytes(path))


def _save(path, data):
    return _write_once(path.parent, path, (json.dumps(data, ensure_ascii=False, indent=2) + "\n").encode())


def _location(route):
    root = Path(route["artifact_root"]).resolve()
    cycle = artifact_producer.route_cycle_for(root, route)
    if not cycle or cycle.get("deleted_at"):
        raise ValueError("frame-cycle-unavailable")
    output = artifact_producer.cycle_dir(root, cycle["campaign_id"], cycle["cycle_id"], cycle) / "artifacts"
    route_id = route["route_id"]
    if not re.fullmatch(r"rt-[a-f0-9]{16}", route_id):
        raise ValueError("frame-route-unavailable")
    directory = output / DIRECTORY / route_id
    if not output.is_dir() or directory.resolve() != directory:
        raise ValueError("frame-report-location-unavailable")
    return cycle, output, directory


def _model(metadata):
    harness, model = metadata.get("harness"), metadata.get("model")
    if not model or model.lower() in {"-", "inherit", "default", "auto", "unknown"}:
        raise ValueError("frame-model-unavailable")
    provider, slash, leaf = model.partition("/")
    if harness in NATIVE_PROVIDERS:
        provider, leaf = NATIVE_PROVIDERS[harness], model
    elif harness != "opencode" or not (provider and slash and leaf):
        raise ValueError("frame-provider-unavailable")
    name = leaf.rsplit("/", 1)[-1].lower()
    # Claude's native aliases and an OpenCode copy of the same family cannot prove diversity.
    canonical = re.match(r"(?:claude[- ])?(opus|sonnet|haiku|fable)\b", name)
    return provider, canonical[1] if canonical else name


def _drafts(route, jobs, output, parent):
    drafts, bodies, models, candidates = [], [], [], []
    for name in FRAME_PAIR:
        node = next(node for node in route["nodes"] if node["id"] == name)
        marker_path = completion_dir(route["route_id"], jobs=jobs) / f"{name}.json"
        marker = _read(marker_path)
        row = exact_attempt_row(jobs, marker["attempt_id"])
        meta = row.metadata
        if ((meta.get("route_id"), meta.get("route_hash"), meta.get("route_node"),
             meta.get("artifact_root"), meta.get("worker_type"), meta.get("launch_started")) !=
                (route["route_id"], route["route_hash"], name, route["artifact_root"], "frame", "1")
                or marker.get("stage_authority") is not None or marker.get("registered_worker") is not True
                or not route_authority.owns(meta, parent, jobs)
                or completion_attempt_readiness(route, node, marker, jobs).state != "ready"
                or not completion_marker_is_current(route, node, marker_path, marker, jobs=jobs)):
            raise ValueError("frame-draft-completion-unproven")
        evidence = marker["evidence"]
        path = output / "shards" / name / "direction-brief.md"
        if path != Path(evidence["path"]) or path.resolve() != path:
            raise ValueError("frame-draft-path-mismatch")
        raw = report_bytes(path)
        if hashlib.sha256(raw).hexdigest() != evidence["sha256"]:
            raise ValueError("frame-draft-changed")
        body = raw.decode()
        match = CANDIDATE.findall(body)
        if len(match) != 1:
            raise ValueError("frame-choice-not-identified")
        candidates.append(match[0][0])
        provider, identifier = _model(meta)
        models.append(identifier)
        drafts.append({"node": name, "attempt": row.attempt_id, "unit": meta["unit"], "path": str(path),
                       "sha256": evidence["sha256"], "completed_at": marker["completed_at"],
                       "harness": meta["harness"], "provider": provider, "model": meta["model"],
                       "effort": meta.get("effort") or meta.get("variant")})
        bodies.append(body)
    if candidates[0] != candidates[1] or models[0] == models[1]:
        raise ValueError("frame-choice-or-models-not-distinct")
    return drafts, bodies


def _gate_status(route, jobs):
    ledger = workflow_state.WorkflowLedger(route["route_id"], route["route_hash"], jobs=jobs)
    return workflow_state.human_gate_resolution(ledger.journal(), "frame-review")["status"]


def _record(route, directory):
    case = _read(directory / "round.json")
    if (case.get("route_id"), case.get("route_hash")) != (route["route_id"], route["route_hash"]):
        raise ValueError("frame-round-mismatch")
    return case


def _references(directory):
    reports = [directory / f"{name}.md" for name in FRAME_PAIR]
    return {"directory": str(directory), "round": str(directory / "round.json"),
            "reports": [str(path) for path in reports if path.is_file() and not path.is_symlink()]}


def _synthesis_open(route, jobs, output):
    # The interview is saved before the gate is raised. A restart in that gap
    # must not introduce new evidence into its already drafted choices.
    return (_gate_status(route, jobs) == "not-raised"
            and not any((output / "shards/frame").glob("*/interview.json"))
            and not (output / RECORD_RELATIVE).exists()
            and not work_intent.frame_correction_view(route)["total"]
            and not route_parent_close.intent(route, jobs))


def _synthesis_reports(route, jobs, directory, drafts):
    reports = []
    for own, peer in (drafts, drafts[::-1]):
        path = directory / f"{own['node']}.md"
        try:
            raw = report_bytes(path)
            if not raw.startswith(REPORT_HEADER):
                continue
            header, separator, body = raw[len(REPORT_HEADER):].partition(REPORT_BODY)
            if not separator or not body.strip():
                continue
            notes = json.loads(header)
            if (notes["reference_only"] is not False or notes["author"] != own or notes["peer"] != peer):
                continue
            row = exact_attempt_row(jobs, notes["reply_attempt"])
            meta = row.metadata
            if (committed_outcome(row.status, meta) != "succeeded"
                    or (meta.get("worker_type"), meta.get("capability"), meta.get("unit"),
                        meta.get("continues_attempt_id"), meta.get("harness"), meta.get("model")) !=
                    ("support", "unit", "general/explore", own["attempt"], own["harness"], own["model"])):
                continue
            artifact, _ = route_completion_evidence(meta, worktree=route["cwd"])
            if artifact and report_bytes(Path(artifact)) == body:
                reports.append(str(path))
        except (artifact_producer.ProducerError, JoinContractError, OSError, ValueError, KeyError, TypeError):
            continue  # An unusable reply does not affect the other author.
    return reports


def offer(route, route_file, jobs, attempts):
    """Leave the ordinary interview ready now. A lost or repeated launch cannot spend the round again."""
    if (frame_legs(route) != FRAME_PAIR or len(attempts) != 2
            or os.environ.get("AGENT_DISPATCH_CHILD") == "1"):
        return None
    try:
        from work_start import _current_parent_session_id, end_with_test

        cycle, output, directory = _location(route)
        if cycle["state"] != "open" or not _synthesis_open(route, jobs, output):
            return None
        reserved = (directory / "round.json").exists()
        if reserved and not _references(directory)["reports"]:
            return None
        if not reserved and select_launch_lifecycle() != DETACHED:
            return None  # A transient caller can only run the ordinary frame flow here.
        parent = _current_parent_session_id()
        drafts, _ = _drafts(route, jobs, output, parent)
        if {draft["attempt"] for draft in drafts} != set(attempts):
            return None
        if reserved:
            case = _record(route, directory)
            if case["cycle"] != cycle["cycle_id"] or case["drafts"] != drafts:
                return None
            reports = _synthesis_reports(route, jobs, directory, drafts)
            return {"reports": reports} if reports and _synthesis_open(route, jobs, output) else None
        directory.mkdir(parents=True, exist_ok=True)
        if not _save(directory / "round.json", {"route_id": route["route_id"], "route_hash": route["route_hash"],
                                                "cycle": cycle["cycle_id"], "drafts": drafts,
                                                "parent": parent,
                                                "parent_harness": route_authority.default_parent_harness("claude"),
                                                "deadline": time.time() + SECONDS,
                                                "deadline_monotonic": time.monotonic() + SECONDS}):
            return None
        try:
            child = subprocess.Popen([sys.executable, str(Path(__file__)), str(route_file), str(jobs)],
                                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                     start_new_session=True)
        except OSError:
            _save(directory / "results.json", {name: {"state": "not-launched"} for name in FRAME_PAIR})
            return None
        end_with_test(child)
        reports = _synthesis_reports(route, jobs, directory, drafts)
        return {"reports": reports} if _synthesis_open(route, jobs, output) else None
    except Exception:  # Advisory evidence or launch trouble must never delay the original choices.
        return None


def display(route):
    """Existing detail link. A report that arrives after a selection stays readable here."""
    if frame_legs(route) != FRAME_PAIR:
        return None
    try:
        _cycle, _, directory = _location(route)
        _record(route, directory)
        return _references(directory)
    except (artifact_producer.ProducerError, OSError, ValueError, KeyError, TypeError, RuntimeError):
        return None


def _critique(route, jobs, case, output, directory, root, drafts, bodies, index, stop):
    from capability_route_worktree import publish_composed_route
    from dispatch_capacity_evidence import harness_hold
    from work_start import _launch_failure_reason, _route_module, _start, attempt_id, unit_leg

    own, peer = drafts[index], drafts[1 - index]
    harness, model = own["harness"], own["model"]
    def budget():
        return min(case["deadline"] - time.time(), case["deadline_monotonic"] - time.monotonic())

    if reason := stop():
        return {"state": reason}
    if harness_hold(jobs, harness, model=model):
        return {"state": "capacity"}
    brief = ("Post-draft frame cross-critique. Give one advisory report as the original "
             f"{own['unit']} author. Cite what to keep from the peer draft, concrete failure conditions, "
             "and evidence for both. Use the two exact drafts below as evidence. If the drafts address "
             "different choices or evidence is missing, mark 'Status: partial' and say what is missing. "
             "Keep other replies out of your comparison. "
             "Preserve both drafts, write only the declared read-only unit report, and use its normal handoff.\n\n"
             + json.dumps({"own": {**own, "text": bodies[index]},
                           "peer": {**peer, "text": bodies[1 - index]}}, ensure_ascii=False))
    # The existing unit launcher carries its sealed brief as an argv value.
    if len(brief.encode()) > 100_000:
        return {"state": "drafts-too-large-for-unit"}
    pin = {"harness": harness, "model": model, "effort": None}
    if re.fullmatch(r"[a-z]+", own["effort"] or ""):
        pin["effort"] = own["effort"]
    module = _route_module()
    candidates = [row for row in route.get("registered_headless_candidates") or () if row["harness"] == harness]
    child = module.compose_route(capability=None, capability_mode=None, shape="solo", graph=None,
        slug=unit_continue.frame_reply_slug({**route, "attempt_id": own["attempt"]}),
        cwd=route["cwd"], artifact_root=root, field="code", unit="general/explore", children=[harness],
        jobs=jobs, parent_harness=case["parent_harness"],
        registered_headless_evidence={"candidates": candidates} if candidates else None,
        selection_pins={"worker": pin}, unassigned=True,
        work_request={"text": brief, "owner_harness": None})
    child_path = Path(publish_composed_route(child, root))
    leg = unit_leg(child)
    aid = attempt_id(child, leg["id"])

    def run(command, **_):
        return run_forwarding_termination(command, capture=True, timeout=max(0, budget()),
                                           terminate_on_timeout=True, stop_when=stop)

    if reason := stop():
        return {"state": reason}
    remaining = budget()
    if remaining <= 0:
        return {"state": "expired"}
    launch = _start(child, child_path, jobs, leg["id"], None, run,
                    reply_turn=unit_continue.Turn(aid, own["attempt"], 2, "Compare the bound drafts once.", ""),
                    reply_timeout=remaining, reply_parent=(case["parent"], case["parent_harness"]))
    try:
        joined = join_selected_attempts(jobs=jobs, expected_attempts={aid}, timeout=max(0, budget()),
                                        stop_when=stop)
        row = exact_attempt_row(jobs, aid)
    except JoinContractError:
        reason = _launch_failure_reason(launch)
        return {"state": stop() or (reason if reason != "-" else "not-registered"), "attempt": aid}
    meta = row.metadata
    if ((meta.get("route_id"), meta.get("route_hash"), meta.get("continues_attempt_id"),
         meta.get("harness"), meta.get("model")) !=
            (child["route_id"], child["route_hash"], own["attempt"], harness, model)):
        return {"state": "reply-identity-mismatch", "attempt": aid}
    if joined["state"] != "ready" and row.status in OPEN_STATES:
        # A stop can reach the wrapper before its foreground waiter takes over.
        # Settle the exact registered reply through the usual attempt stop.
        stopped = route_parent_close.stop_attempt(aid, jobs=jobs)
        if stopped and stopped["state"] == "termination-pending":
            return {"state": "termination-pending", "attempt": aid}
        row = exact_attempt_row(jobs, aid)
        meta = row.metadata
    outcome = committed_outcome(row.status, meta)
    interrupted = joined["state"] == "interrupted"
    # Stop can win the observer's next check even after the exact attempt settled.
    # Keep that report as a reference without waiting for unfinished attempts.
    settled = joined["state"] == "ready" or (interrupted and outcome == "succeeded"
        and attempt_process_quiescence(meta, terminal_receipt=True).state == "quiescent")
    if not settled or outcome != "succeeded":
        state = stop() or ("unavailable" if outcome == "succeeded" else outcome)
        return {"state": state, "attempt": aid}
    artifact, reason = route_completion_evidence(meta, worktree=route["cwd"])
    if not artifact:
        return {"state": reason, "attempt": aid}
    body = report_bytes(Path(artifact))
    if not body.strip():
        return {"state": "empty-report", "attempt": aid}
    notes = {"author": own, "peer": peer, "reply_attempt": aid, "session": meta.get("session"),
             "reference_only": interrupted or bool(stop()) or not _synthesis_open(route, jobs, output)}
    target = directory / f"{own['node']}.md"
    _write_once(directory, target, REPORT_HEADER + json.dumps(notes, ensure_ascii=False, indent=2).encode()
                + REPORT_BODY + body)
    return {"state": "partial" if b"Status: partial" in body else "answered", "attempt": aid}


def _run(route_file, jobs):
    from capability_route_close import outcome_path
    from unit_ephemeral import scratch_root
    from work_start import _route_module

    route = _route_module().verify_route(_read(route_file))
    cycle, output, directory = _location(route)
    case = _record(route, directory)
    drafts, bodies = _drafts(route, jobs, output, case["parent"])
    if case["cycle"] != cycle["cycle_id"] or case["drafts"] != drafts:
        return

    def stop():
        if time.time() >= case["deadline"] or time.monotonic() >= case["deadline_monotonic"]:
            return "expired"
        try:
            closed = outcome_path(route_file)
            gate = _gate_status(route, jobs)
            if (route_parent_close.intent(route, jobs) or gate == "stop"
                    or (closed.exists() and _read(closed).get("terminal_gate_proven") is not True)):
                return "cancelled"
            if gate == "revise" or work_intent.frame_correction_view(route)["total"]:
                return "frame-revised"
        except (OSError, ValueError, RuntimeError):
            return "frame-state-unavailable"
        return ""

    if reason := stop():
        _save(directory / "results.json", {name: {"state": reason} for name in FRAME_PAIR})
        return
    root = scratch_root(route["artifact_root"])

    def reply(index):
        try:
            return _critique(route, jobs, case, output, directory, root, drafts, bodies, index, stop)
        except Exception as exc:
            return {"state": "unavailable", "reason": str(exc)[:200]}

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = dict(zip(FRAME_PAIR, executor.map(reply, range(2))))
    _save(directory / "results.json", results)


if __name__ == "__main__":
    _run(Path(sys.argv[1]), Path(sys.argv[2]))
