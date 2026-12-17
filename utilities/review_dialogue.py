"""Optional, post-verdict dialogue on a route's blocking implementation review."""
from __future__ import annotations

import base64
import contextlib
from datetime import datetime
import fcntl
import hashlib
import json
import math
import os
from pathlib import Path
import re
import stat
import tempfile
import time

import artifact_producer
import review_round_cap
import review_source_subject
import route_parent_close
from codex_dispatch_terminal import review_dialogue_report_bytes
from dispatch_attempt_policy import OPEN_STATES, committed_outcome
from dispatch_completion_join import exact_attempt_row, join_selected_attempts, route_completion_evidence
from dispatch_contract import (attempt_process_quiescence, completion_marker_is_current,
                               observe_terminal_review_failure, resolve_dispatch_state_root)
from dispatch_lifecycle import run_forwarding_termination
from route_lineage import verified_route_lineage

SECONDS = 8 * 60
SCHEMA = "review_dialogue_v1"
DIRECTORY = "_internal/review-dialogue"
HARNESSES = {"claude", "codex", "opencode"}
BASES = {"counterexample", "incompatible-requirements", "repeated-condition"}
BLOCKING_HEADING = re.compile(r"🔴|must[- ]fix|blocking|blockers|차단|막는|필수 수정", re.I)
LOCATION = re.compile(r"[\w./-]+:\d+|\]\([^\s)]+#L\d+")


class Unavailable(ValueError):
    """The optional reply path cannot get a trustworthy answer."""


# The one line the dialogue command prints after its result (`next_step`). A reason that stops or cuts off
# a dialogue is in exactly one branch, and the line says what fits that branch:
#   1. fixing it opens the dialogue: what is wrong in the request (`REQUEST_REASONS`) or the command
#      (`COMMAND_REASONS`), and how to fix it;
#   2. the same command again goes on once something ends (`RESEND_REASONS`): what to wait for;
#   3. sending it again cannot help (`RUNTIME_REASONS`, `ROLE_REASONS`, `owner-route-*`): the runtime's.
#      So is every cut-off dialogue: `run` returns its ended record unchanged to any later call.
# A closed or cancelled route only says so. A skipped reason in no table is named by its code, with no
# claim either way about sending it again. The `reason` field keeps the code itself.
REQUEST_REASONS = {
    "dialogue-brief-invalid": (
        "the request file is not a readable JSON object with an `issues` list",
        "write the file as a JSON object whose `issues` is a list of objects"),
    "dialogue-needs-specific-evidence": (
        "a field the request needs is empty or too long",
        "give every issue a non-empty `attempt`, `basis`, `finding` and `evidence` (also `previous_finding` "
        "for `repeated-condition`, and `maker.reproduction` and `maker.correction_scope` when you made the "
        "work), each within 2400 characters"),
    "dialogue-reviewer-ambiguous": (
        "the request's issues name more than one review attempt",
        "keep the issues of one blocking review in `issues[].attempt` and send another review's in a "
        "separate request"),
    "dialogue-requires-current-blocking-finding": (
        "`issues[].attempt` is not the latest blocking verdict of a review leg, or `issues[].basis` is "
        "not an accepted basis",
        "set `issues[].attempt` to the latest blocking review attempt and `issues[].basis` to "
        "`counterexample`, `incompatible-requirements` or `repeated-condition`"),
    "finding-is-not-in-original-blocking-section": (
        "`issues[].finding` is not quoted verbatim, with its file:line, from the review's blocking section",
        "copy one finding of that section into `issues[].finding` exactly, file:line included"),
    "preceding-independent-blocking-review-unavailable": (
        "the basis `repeated-condition` names no earlier blocking review of this node",
        "set `issues[].basis` to `counterexample` or `incompatible-requirements`"),
    "preceding-finding-is-not-blocking": (
        "`issues[].previous_finding` is not quoted verbatim from the earlier review's blocking section",
        "copy one finding of that section into `issues[].previous_finding` exactly, file:line included"),
    "owner-maker-reply-missing": (
        "you made the reviewed work, and the request has no `maker` reply",
        "add `maker` with your `reproduction` and `correction_scope`"),
    "reply-must-come-from-the-made-side": (
        "the request carries a `maker` reply, but another attempt made the reviewed work and answers for itself",
        "remove `maker`"),
}
COMMAND_REASONS = {
    "dialogue-needs-implementation-review-start": (
        "only `--start` of the implementation review node that offered it opens a dialogue",
        "run the offered command as printed, with `--start` and that review's `--node`"),
}
RESEND_REASONS = {
    "dialogue-already-running": (
        "another call of this command is already running this dialogue and keeps its result",
        "Once that call ends, run the same command with the same request to get its replies"),
    "independent-review-group-still-running": (
        "a leg of this review group is still running",
        "The dialogue waits for it: once every leg has its verdict, run the same command again"),
    "independent-review-group-not-settled": (
        "a leg of this review group has no verdict yet",
        "The dialogue waits for it: once every leg has its verdict, run the same command again"),
    "another-dialogue-was-already-reserved": (
        "an earlier call opened this dialogue with another request and did not finish it",
        "Run the same command again with that first request file unchanged to continue it"),
}
CLOSED_REASON = "review-route-closed-or-cancelled"
RUNTIME_REASONS = {
    "owner-route-default-unresolved:owner-route-binding-absent":
        "this session has no route binding, so it cannot be confirmed as this route's owner",
    "dialogue-owner-mismatch": "the command did not come from this route's owner session on its current route",
    CLOSED_REASON: "this route is closed or cancelled, or this owner is being stopped",
    "dialogue-cycle-not-bound": "this session's artifact cycle is not the route's",
    "dialogue-cycle-closed": "the route's artifact cycle is closed",
    "dialogue-output-unavailable": "the route's artifact folder is not available",
    "dialogue-lock-invalid": "the dialogue's record is not available",
    "original-maker-reply-already-recorded": "a different reply of yours is already recorded in this dialogue",
    "independent-blocking-review-unavailable": "the named review is not a settled independent blocking verdict",
    "original-review-bytes-unbound": "the review's report was not bound when its verdict was recorded",
    "original-review-report-changed": "the review's report changed after its verdict",
    "reviewed-source-unavailable": "the source the review read can no longer be identified",
    "made-side-could-not-be-identified": "the attempt that made the reviewed work could not be identified",
    "dialogue-parties-overlap": "the maker and the reviewer are the same attempt",
    "dialogue-party-changed": "a participant changed during the dialogue",
    "dialogue-reply-party-mismatch": "a reply came from another session than the one asked",
    "dialogue-version-or-party-changed": "the reviewed version or a participant changed during the dialogue",
    "deadline": "the dialogue's time limit ran out",
    "cancelled": "the route or this owner was stopped",
    "owner-correction-received": "a new instruction reached this owner while the dialogue ran",
    "owner-state-unavailable": "this owner's state could not be read",
    "partial-reply": "a reply marked itself partial",
}
OWNER_ROUTE_CAUSE = "this session could not be confirmed as the owner of this route's current run"
ROLE_REASONS = {
    "model-unavailable": "the original {role}'s harness or model is not recorded, so it cannot be asked",
    "no-answer": "the original {role} gave no answer",
    "answer-missing": "the original {role}'s answer left no report",
    "reply-did-not-register": "the reply of the original {role} could not be started",
}
_CODE = re.compile(r"[a-z0-9]+(?:[-:_.][a-z0-9]+)*")
_CONTINUE = ("Continue the existing correction as the review found. If two requirements truly conflict, record the "
             "conflict and the side you chose in your correction report for the next review to judge; if only a "
             "person can choose, put that choice on the blocker line and end BLOCKED.")


def _cause(reason):
    """A human reading of a reason, and whether a table names it; an unlisted code is named as itself, other
    text is not shown."""
    if reason in RUNTIME_REASONS:
        return RUNTIME_REASONS[reason], True
    if reason in RESEND_REASONS:  # an opened dialogue whose recheck met it
        return RESEND_REASONS[reason][0], True
    if reason == "dialogue-needs-specific-evidence":  # once open, only a reply's own text fails this check
        return "a reply was empty or too long to use", True
    if reason in REQUEST_REASONS:  # an opened dialogue whose recheck no longer held
        return "a recheck while it ran found that " + REQUEST_REASONS[reason][0], True
    if reason.startswith("owner-route-"):
        return OWNER_ROUTE_CAUSE, True
    role, _, rest = reason.partition("-")
    if role in ("maker", "reviewer") and rest in ROLE_REASONS:
        return ROLE_REASONS[rest].format(role=role), True
    return (f"`{reason}`" if _CODE.fullmatch(reason) else "an unexpected runtime error (see `reason`)"), False


def next_step(result):
    """The one line after a dialogue result: why it did not answer, which branch that is, and what to do."""
    state = str(result.get("state") or "")
    reason = str(result.get("reason") or "")
    report = result.get("report")
    verb = "did not open" if state == "skipped" else "was cut off"
    if reason == CLOSED_REASON:
        replies = f" The replies it got are in {report}." if state == "partial" and report else ""
        return f"The dialogue {verb}: {RUNTIME_REASONS[reason]}.{replies}"
    cause, known = _cause(reason)
    if state in {"answered", "partial"} and report:
        line = f"Continue the existing correction. The replies are in {report}."
        if state == "partial":
            line += f" Not every reply is complete ({cause}); keep what is still open as the review found it."
        return line
    if state != "skipped":
        return (f"The dialogue was cut off: {cause}. Sending it again cannot reopen it, so do not send it again. "
                + _CONTINUE)
    if reason in REQUEST_REASONS:
        why, fix = REQUEST_REASONS[reason]
        return (f"The dialogue did not open because of the request: {why}. It opens once you {fix}. "
                "Fix it and run the same command again, or continue the existing correction as it is.")
    if reason in COMMAND_REASONS:
        why, fix = COMMAND_REASONS[reason]
        return (f"The dialogue did not open because of the command: {why}. It opens once you {fix}. "
                "Fix it and run it again, or continue the existing correction as it is.")
    if reason in RESEND_REASONS:
        why, then = RESEND_REASONS[reason]
        return f"{why[0].upper()}{why[1:]}. {then}."
    if not known:
        return f"The dialogue did not open: {cause}. " + _CONTINUE
    return (f"The dialogue did not open: {cause}. This is not caused by the request, so do not send it again. "
            + _CONTINUE)


def eligible_node(route, node):
    return (route.get("capability") == "autopilot-code" and
            review_source_subject.is_implementation_review(route, node))


def anchor(node):
    return node.get("parallel_anchor") or node["id"]


def _sha(data):
    return hashlib.sha256(data).hexdigest()


def _read(path):
    return json.loads(review_dialogue_report_bytes(path))


def _save(path, value):
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as stream:
        temporary = Path(stream.name)
        try:
            json.dump(value, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)


@contextlib.contextmanager
def _lock(path):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(path.with_suffix(".lock"), os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise Unavailable("dialogue-lock-invalid")
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Unavailable("dialogue-already-running") from None
        yield
    finally:
        os.close(fd)


def _path(output, group):
    output = Path(output)
    path = output / DIRECTORY / f"{group}.json"
    if (not re.fullmatch("[A-Za-z0-9_-]+", group)
            or not output.is_absolute() or not output.is_dir() or path.resolve() != path):
        raise Unavailable("dialogue-output-unavailable")
    return path


def _verdict(jobs, generation, node, aid, lines, *, current=False):
    """The result must already exist on both the terminal row and the original report."""
    row = exact_attempt_row(jobs, aid)
    meta = row.metadata
    if (not eligible_node(generation, node) or committed_outcome(row.status, meta) != "review-blocked"
            or meta.get("worker_type") != "review" or meta.get("registered_worker") != "1"
            or meta.get("dispatch_depth") != "2" or meta.get("stage_authority") == "0"
            or meta.get("review_independence") not in (None, "independent")):
        raise Unavailable("independent-blocking-review-unavailable")
    encoded, digest = meta.get("review_artifact_b64"), meta.get("review_artifact_sha256")
    if not encoded or not digest:
        raise Unavailable("original-review-bytes-unbound")
    report = Path(base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4)).decode())
    observe_terminal_review_failure(generation, node, aid, report, digest, lines)
    body = review_dialogue_report_bytes(report)
    if _sha(body) != digest:
        raise Unavailable("original-review-report-changed")
    binding = (review_source_subject.validate_attempt(jobs, row.raw.split("\t"), meta, require_new=True)
               if current else review_source_subject.read_binding(jobs, meta))
    if not binding or binding.get("family") != "source":
        raise Unavailable("reviewed-source-unavailable")
    return row, {"attempt": aid, "node": node["id"], "route": generation["route_id"],
                 "route_hash": generation["route_hash"], "report": str(report), "sha256": digest,
                 "subject": binding["subject_digest"], "epoch": binding["source_epoch"],
                 "head": binding["provenance"].get("head")}, body.decode()


def _blocking_quote(quote, text):
    """Accept verbatim evidence inside the review's blocking section."""
    quote = quote.strip()
    if not LOCATION.search(quote):
        return False
    headings = list(re.finditer(r"(?m)^(#{1,6})[ \t]+([^\n]+)\n", text))
    for index, heading in enumerate(headings):
        if not BLOCKING_HEADING.search(heading[2]):
            continue
        end = next((item.start() for item in headings[index + 1:] if len(item[1]) <= len(heading[1])), len(text))
        if quote in text[heading.end():end]:
            return True
    return False


def _group(route, node):
    return [member for member in route["nodes"] if eligible_node(route, member)
            and anchor(member) == anchor(node)]


def _current_owner(route, route_file, jobs, owner):
    from owner_route_binding import default_owner_route_file

    if (os.environ.get("AGENT_DISPATCH_ATTEMPT_ID") != owner
            or Path(os.environ.get("AGENT_DISPATCH_JOBS", "")).resolve() != jobs.resolve()
            or Path(default_owner_route_file(jobs)).resolve() != route_file):
        raise Unavailable("dialogue-owner-mismatch")
    row = exact_attempt_row(jobs, owner)
    if (row.status not in OPEN_STATES or row.metadata.get("worker_type") != "owner"
            or row.metadata.get("dispatch_depth") != "1"
            or route_parent_close.row_requested(row.metadata, jobs)
            or route_parent_close.intent(route, jobs)):
        raise Unavailable("review-route-closed-or-cancelled")
    from capability_route_close import outcome_path
    if outcome_path(route_file).exists():
        raise Unavailable("review-route-closed-or-cancelled")
    return row


def _maker(route, node, jobs, reviewer):
    from route_form import one_shot_review_node_ids

    parent = reviewer.metadata.get("parent_attempt_id")
    if node["id"] in one_shot_review_node_ids(route):
        if parent is not None:
            maker = exact_attempt_row(jobs, parent)
            if (maker.metadata.get("worker_type") == "owner"
                    and maker.raw.split("\t")[3] == route["cwd"]
                    and maker.metadata.get("dispatch_depth") == "1"):
                return maker, None
    else:
        # A stage-authored subject uses the one exact authoritative producer.
        # Sub-session aggregates and unresolved upstream identities fall back
        # to the ordinary correction without attributing an answer to the owner.
        dependencies = node.get("depends_on") or ()
        producers = [item for item in route["nodes"] if item["id"] in dependencies
                     and item.get("completion_gate") == "code-execute"]
        if len(producers) == 1:
            producer = producers[0]
            marker_path = (resolve_dispatch_state_root(Path(__file__).resolve().parents[1], jobs)
                           / "completion" / route["route_id"] / f"{producer['id']}.json")
            marker = _read(marker_path)
            if (marker.get("stage_authority") != "owner-chain"
                    and completion_marker_is_current(route, producer, marker_path, marker, jobs=jobs)):
                maker = exact_attempt_row(jobs, marker["attempt_id"])
                completed = datetime.fromisoformat(marker["completed_at"])
                review_started = datetime.fromisoformat(reviewer.raw.split("\t")[0])
                if (completed <= review_started
                        and maker.metadata.get("route_node") == producer["id"]
                        and maker.metadata.get("parent_attempt_id") == parent
                        and committed_outcome(maker.status, maker.metadata) == "succeeded"
                        and maker.raw.split("\t")[3] == route["cwd"]):
                    return maker, marker["evidence"]
    raise Unavailable("made-side-could-not-be-identified")


def _text(value, limit=2400):
    if not isinstance(value, str) or not value.strip() or len(value) > limit:
        raise Unavailable("dialogue-needs-specific-evidence")
    return value.strip()


def _brief_attempt(request):
    """Identify the one review named by a brief before reserving a dialogue."""
    if not isinstance(request, dict):
        raise Unavailable("dialogue-brief-invalid")
    issues = request.get("issues")
    if not isinstance(issues, list) or not issues:
        raise Unavailable("dialogue-needs-specific-evidence")
    attempt = None
    for issue in issues:
        if not isinstance(issue, dict):
            raise Unavailable("dialogue-brief-invalid")
        named = _text(issue.get("attempt"), 128)
        if attempt is not None and attempt != named:
            raise Unavailable("dialogue-reviewer-ambiguous")
        attempt = named
    return attempt


def _collect(route, node, jobs, request, owner, previous_report=None):
    from worker_bootstrap import _lineage_rows

    attempt = _brief_attempt(request)
    lineage = {item["route_id"]: item for item in verified_route_lineage(route, observe=True)}
    lines = jobs.read_text(encoding="utf-8").splitlines()
    rows = _lineage_rows(route, jobs)
    reviewed_node, previous = None, None
    for member in _group(route, node):
        relevant = rows.get(member["id"], [])
        if any(status in OPEN_STATES for status, _ in relevant):
            raise Unavailable("independent-review-group-still-running")
        verdicts = [meta for status, meta in relevant
                    if review_round_cap.classify_round_row(status, meta, worker_type="review") == "verdict"]
        if not verdicts:
            raise Unavailable("independent-review-group-not-settled")
        latest = verdicts[-1]
        if (latest.get("attempt_id") == attempt and latest.get("route_id") == route["route_id"]
                and review_round_cap.open_blocking_verdict(relevant, "review")):
            reviewed_node = member
            if len(verdicts) > 1 and verdicts[-2].get("note") == review_round_cap.REVIEW_BLOCKING_NOTE:
                previous = verdicts[-2]
    if reviewed_node is None:
        raise Unavailable("dialogue-requires-current-blocking-finding")
    reviewer, ref, report = _verdict(jobs, route, reviewed_node, attempt, lines, current=True)
    selected, prior = [], {}
    for issue in request["issues"]:
        basis = _text(issue.get("basis"), 64)
        if basis not in BASES:
            raise Unavailable("dialogue-requires-current-blocking-finding")
        quote, evidence = _text(issue.get("finding")), _text(issue.get("evidence"))
        if not _blocking_quote(quote, report):
            raise Unavailable("finding-is-not-in-original-blocking-section")
        item = {"attempt": reviewer.attempt_id, "finding": quote, "basis": basis, "evidence": evidence}
        if basis == "repeated-condition":
            old_generation = lineage.get((previous or {}).get("route_id"))
            if old_generation is None:
                raise Unavailable("preceding-independent-blocking-review-unavailable")
            old_node = next(n for n in old_generation["nodes"] if n["id"] == ref["node"])
            _, old_ref, old_report = _verdict(jobs, old_generation, old_node, previous["attempt_id"], lines)
            old_quote = _text(issue.get("previous_finding"))
            if not _blocking_quote(old_quote, old_report):
                raise Unavailable("preceding-finding-is-not-blocking")
            prior[old_ref["attempt"]] = old_ref
            item.update(previous_attempt=old_ref["attempt"], previous_finding=old_quote)
        if item not in selected:
            selected.append(item)
    maker, maker_evidence = _maker(route, reviewed_node, jobs, reviewer)
    if maker.attempt_id == reviewer.attempt_id:
        raise Unavailable("dialogue-parties-overlap")
    direct = request.get("maker")
    old_reply = (previous_report or {}).get("answers", {}).get("maker", {})
    old_direct = old_reply.get("origin") == maker.attempt_id and "correction_scope" in old_reply
    if maker.attempt_id == owner.attempt_id or old_direct:
        if not isinstance(direct, dict):
            raise Unavailable("owner-maker-reply-missing")
        direct = {"reproduction": _text(direct.get("reproduction")),
                  "correction_scope": _text(direct.get("correction_scope"))}
    elif direct is not None:
        raise Unavailable("reply-must-come-from-the-made-side")
    return {"findings": selected, "reviews": [ref], "prior_reviews": list(prior.values()),
            "maker": maker, "maker_evidence": maker_evidence, "reviewer": reviewer, "direct": direct}


def _stop(jobs, attempt, caller):
    try:
        row = exact_attempt_row(jobs, attempt)
        if row.status in OPEN_STATES and row.metadata.get("caller_attempt_id") == caller:
            route_parent_close.stop_attempt(attempt, jobs=jobs)
    except (OSError, ValueError, RuntimeError):
        pass  # The existing caller-exit cleanup still owns any live descendant.


def _validate_reply_row(row, reservation):
    meta = row.metadata
    return (meta.get("caller_attempt_id") == reservation["caller"]
            and meta.get("worker_type") == "support" and meta.get("capability") == "unit"
            and meta.get("route_id") == reservation["route_id"]
            and meta.get("route_hash") == reservation["route_hash"]
            and meta.get("continues_attempt_id") == reservation["origin"]
            and meta.get("harness") == reservation["harness"]
            and meta.get("model") == reservation["model"])


def _reply(route, args, path, report, role, party, verify, stop_reason):
    from work_start import _launch_failure_reason, _route_module, _start, attempt_id, unit_leg
    from unit_continue import Turn
    from unit_ephemeral import scratch_root
    from capability_route_worktree import publish_composed_route
    from dispatch_completion_join import JoinContractError

    deadline = report["deadline"]

    def remaining():
        return max(0.0, deadline - time.time())

    meta = party.metadata
    if meta.get("harness") not in HARNESSES or not meta.get("model") or meta["model"] in {"-", "inherit"}:
        raise Unavailable(f"{role}-model-unavailable")
    reservation = report["turns"].get(role)
    expected = {"origin": party.attempt_id, "harness": meta["harness"], "model": meta["model"]}
    start = None
    if not reservation:
        brief = reply_prompt(report, role, meta.get("unit") or meta.get("model_role"))
        root = scratch_root(route["artifact_root"])
        pin = {"harness": meta["harness"], "model": meta["model"], "effort": None}
        if re.fullmatch("[a-z]+", meta.get("effort") or ""):
            pin["effort"] = meta["effort"]
        origin = report["route_id"] + report["group"] + role + party.attempt_id
        child = _route_module().compose_route(
            capability=None, capability_mode=None, shape="solo", graph=None,
            slug="review-reply-" + _sha(origin.encode())[:16], cwd=route["cwd"], artifact_root=root,
            field="code", unit="general/explore", children=[meta["harness"]], jobs=Path(args.jobs),
            parent_harness=args.parent_attempt_row["harness"], selection_pins={"worker": pin}, unassigned=True,
            work_request={"text": brief, "owner_harness": None})
        verify()
        if remaining() <= 0:
            raise Unavailable("deadline")
        child_path = Path(publish_composed_route(child, root))
        leg = unit_leg(child)
        aid = attempt_id(child, leg["id"])
        reservation = {**expected, "caller": args.parent_attempt_id, "attempt": aid,
                       "route_id": child["route_id"], "route_hash": child["route_hash"]}
        report["turns"][role] = reservation
        _save(path, report)  # A lost start receipt cannot spend this reply twice.

        def run(command, **_):
            return run_forwarding_termination(command, capture=True, timeout=remaining(),
                                              terminate_on_timeout=True, stop_when=stop_reason)

        start = _start(child, child_path, args.jobs, leg["id"], meta["harness"], run,
                       reply_turn=Turn(aid, party.attempt_id, 2, brief, ""))
        if start.get("interrupted"):
            raise Unavailable(stop_reason() or "cancelled")
    elif any(reservation.get(key) != value for key, value in expected.items()):
        raise Unavailable("dialogue-party-changed")

    aid = reservation["attempt"]
    try:
        row = exact_attempt_row(args.jobs, aid)
    except JoinContractError:
        failure = _launch_failure_reason(start) if start else "-"
        raise Unavailable(failure if failure != "-" else f"{role}-reply-did-not-register") from None
    if not _validate_reply_row(row, reservation):
        raise Unavailable("dialogue-reply-party-mismatch")
    receipt = join_selected_attempts(jobs=args.jobs, expected_attempts={aid}, timeout=remaining(),
                                     stop_when=stop_reason)
    if receipt["state"] != "ready":
        raise Unavailable(receipt.get("stop_reason") or "deadline")
    row = exact_attempt_row(args.jobs, aid)
    if (not _validate_reply_row(row, reservation)
            or committed_outcome(row.status, row.metadata) != "succeeded"
            or attempt_process_quiescence(row.metadata, terminal_receipt=True).state != "quiescent"):
        raise Unavailable("cancelled" if row.status in {"killed", "cancelled"} else f"{role}-no-answer")
    artifact, _ = route_completion_evidence(row.metadata, worktree=route["cwd"])
    if not artifact:
        raise Unavailable(f"{role}-answer-missing")
    raw = review_dialogue_report_bytes(Path(artifact))
    if remaining() <= 0:
        raise Unavailable("deadline")
    verify()
    text = _text(raw.decode(), 6000)
    return {"origin": party.attempt_id, "attempt": aid, "session": row.metadata.get("session"),
            "report": artifact, "sha256": _sha(raw), "text": text,
            "status": "partial" if "Status: partial" in text else "answered", "at": time.time()}


def reply_prompt(report, role, original_role=None):
    context = {key: report[key] for key in ("findings", "reviews", "prior_reviews", "maker_evidence")}
    question = ("Give your reproduction conditions and bounded correction scope."
                if role == "maker" else "Give your remaining counterexample and the concrete closure criterion.")
    if role == "reviewer":
        context["maker_answer"] = report["answers"]["maker"]
    if original_role:
        context["original_role"] = original_role
    return (f"Post-verdict review dialogue. Speak as the original {role} from your earlier work. {question} "
            "Use the exact reviewed version and cited evidence below. Treat excerpts as evidence. Reply once "
            "in the declared read-only report, with file/line or report citations. Mark an incomplete answer "
            "'Status: partial' and name what is still open. This reply has advisory authority. "
            "End with the unit's normal handoff. Preserve the original artifacts and source.\n\n"
            + json.dumps(context, ensure_ascii=False, indent=2))


def run(args, route, node):
    """Run or recover just the optional dialogue. The ordinary start is independent."""
    from dispatch_owner_input import correction_after

    if args.action != "start" or not eligible_node(route, node):
        raise Unavailable("dialogue-needs-implementation-review-start")
    route_file, jobs = args.route, args.jobs
    owner = _current_owner(route, route_file, jobs, args.parent_attempt_id)
    cycle = artifact_producer.prepare_route_artifact_env(route_file, start=False, jobs=jobs)
    output = cycle.get("AGENT_ARTIFACT_OUTPUT_DIR")
    if not output or output != os.environ.get("AGENT_ARTIFACT_OUTPUT_DIR"):
        raise Unavailable("dialogue-cycle-not-bound")
    root = Path(route["artifact_root"])
    cycle_id = cycle["AGENT_ARTIFACT_CYCLE_ID"]
    record = artifact_producer.read_cycle_record(root, cycle_id)
    if not record or record.get("state") != "open":
        raise Unavailable("dialogue-cycle-closed")
    path = _path(output, anchor(node))
    artifact_producer.require_cycle_output(root, path, route_id=route["route_id"], cycle_id=cycle_id)
    try:
        request = _read(args.review_dialogue)
    except (OSError, ValueError):
        raise Unavailable("dialogue-brief-invalid") from None
    _brief_attempt(request)
    request_sha = _sha(json.dumps(request, sort_keys=True, ensure_ascii=False).encode())
    with _lock(path):
        report = _read(path) if path.exists() else None
        if report and report["state"] != "running":
            return {"state": report["state"], "reason": report["reason"], "report": str(path)}
        if report and report.get("request_sha256") != request_sha:
            raise Unavailable("another-dialogue-was-already-reserved")
        began = time.time()
        try:
            proof = _collect(route, node, jobs, request, owner, report)
        except (OSError, ValueError, KeyError, RuntimeError) as exc:
            if not report:
                raise
            report.update(state="interrupted", reason=str(exc)[:160], ended_at=time.time())
            _save(path, report)
            return {"state": report["state"], "reason": report["reason"], "report": str(path)}

        data = {key: proof[key] for key in ("findings", "reviews", "prior_reviews", "maker_evidence")}
        identity = {"schema": SCHEMA, "route_id": route["route_id"], "route_hash": route["route_hash"],
                    "group": anchor(node), "participants": {role: proof[role].attempt_id
                                                            for role in ("maker", "reviewer")}}
        if report and any(report.get(key) != value for key, value in {**identity, **data}.items()):
            raise Unavailable("another-dialogue-was-already-reserved")
        if report and proof["direct"] and any(report["answers"].get("maker", {}).get(key) != value
                                               for key, value in proof["direct"].items()):
            raise Unavailable("original-maker-reply-already-recorded")
        if report is None:
            budget = args.foreground_timeout
            seconds = min(SECONDS, budget) if math.isfinite(budget) and budget > 0 else SECONDS
            report = {**identity, **data, "opened_at": began, "deadline": began + seconds,
                      "state": "running", "request_sha256": request_sha, "turns": {}, "answers": {}}
            if proof["direct"] is not None:
                report["answers"]["maker"] = {"origin": owner.attempt_id, "status": "answered",
                                               "at": began, **proof["direct"]}
            _save(path, report)

        def stop_reason():
            try:
                if route_parent_close.intent(route, jobs) or route_parent_close.row_requested(owner.metadata, jobs):
                    return "cancelled"
                if correction_after(jobs, args.parent_attempt_id, report["opened_at"]):
                    return "owner-correction-received"
            except (OSError, ValueError, KeyError, RuntimeError):
                return "owner-state-unavailable"
            return ""

        def verify():
            if reason := stop_reason():
                raise Unavailable(reason)
            fresh_owner = _current_owner(route, route_file, jobs, args.parent_attempt_id)
            fresh = _collect(route, node, jobs, request, fresh_owner, report)
            if (any(fresh[key] != value for key, value in data.items())
                    or any(fresh[role].attempt_id != aid for role, aid in identity["participants"].items())):
                raise Unavailable("dialogue-version-or-party-changed")

        try:
            if time.time() >= report["deadline"]:
                raise Unavailable("deadline")
            for role in ("maker", "reviewer"):
                if role in report["answers"]:
                    continue
                verify()
                report["answers"][role] = _reply(route, args, path, report, role, proof[role], verify, stop_reason)
                _save(path, report)
            partial = any(item["status"] == "partial" for item in report["answers"].values())
            report.update(state="partial" if partial else "answered", reason="partial-reply" if partial else "both-replied")
        except Exception as exc:  # Finalize advisory results on any failure, including launch refusal.
            reason = str(exc)[:160]
            report.update(state="partial" if report["answers"] else "interrupted", reason=reason)
        finally:
            for turn in report["turns"].values():
                _stop(jobs, turn["attempt"], args.parent_attempt_id)
        report["ended_at"] = time.time()
        _save(path, report)
        return {"state": report["state"], "reason": report["reason"], "report": str(path)}


def reports(route, members):
    """Read the existing cycle's advisory reports for exact stage details."""
    groups = set(members)
    root = route.get("artifact_root")
    if not root or not groups:
        return {}
    lineage = {(item["route_id"], item["route_hash"]) for item in verified_route_lineage(route, observe=True)}
    cycle = artifact_producer.route_cycle_for(Path(root), route)
    if not cycle:
        return {}
    output = artifact_producer.cycle_dir(Path(root), cycle["campaign_id"], cycle["cycle_id"], cycle) / "artifacts"
    result = {}
    for group in groups:
        try:
            path = _path(output, group)
            report = _read(path)
            if (report.get("schema") == SCHEMA and report.get("group") == group
                    and (report.get("route_id"), report.get("route_hash")) in lineage):
                result[group] = (path, report)
        except (OSError, ValueError, TypeError):
            continue
    return result


def correction_reports(route, producer, rows):
    """Attach only advice about an open blocking result of this producer."""
    from worker_bootstrap import judging_stages

    blocked = {}
    for node in judging_stages(route, producer):
        if eligible_node(route, node) and (row := review_round_cap.open_blocking_verdict(rows.get(node["id"], ()), "review")):
            blocked.setdefault(anchor(node), set()).add(row["attempt_id"])
    try:
        return [str(path) for group, (path, report) in reports(route, blocked).items()
                if report.get("answers") and report.get("state") in {"answered", "partial"}
                and {ref["attempt"] for ref in report["reviews"]} <= blocked[group]]
    except (OSError, ValueError, KeyError, TypeError, RuntimeError, artifact_producer.ProducerError):
        return []


def read_display(route, members, now):
    """The stage detail carries disposition and a reference to the two replies."""
    from capability_route_close import outcome_path
    from route_lineage import canonical_route_path

    shown = {}
    for group, (path, report) in reports(route, members).items():
        state = report.get("state")
        if state not in {"running", "answered", "partial", "interrupted"}:
            continue
        if state == "running":
            root = Path(route["artifact_root"])
            original = canonical_route_path(root, report["route_id"])
            if outcome_path(original).exists():
                state = "interrupted"
            elif now >= report["deadline"]:
                state = "expired"
        shown[group] = {"state": state, "replies": len(report.get("answers") or {}),
                        "report": str(path), "reference": f"review-dialogue/{path.name}"}
    return shown
