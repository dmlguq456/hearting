#!/usr/bin/env python3
"""Retained ordinary notices delivered by the existing native peer courier."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re

import dispatch_pending_delivery as pending_delivery

KIND = "notice"
MAX_TEXT = 600
# A registered payload's peer prompt keeps its literal body in the same
# retained record. Ordinary notices and answers keep their smaller envelope.
RESOURCE_PROMPT_BYTES = 16 * 1024
RESOURCE_PROMPT_KEY = re.compile(r"^resource-prompt:[0-9a-f]{64}$")
RESOURCE_RUN_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
KEYS = frozenset({"schema_version", "kind", "subject", "text", "required_action", "key"})
# A compute run's end notice also states how and where the run ended (`compute-hosts`), so its
# readers judge it by these fields instead of its words. Both are optional: a notice written
# before them carries neither and is still read from its text (`compute_run_exit`).
RUN_FIELDS = frozenset({"exit_code", "host"})
# What an experiment's notice says first, for the person who sees it: which run, and what became of it
# (`resource_progress._run_headline`). Optional; the notice's own text does not depend on it.
HEADLINE = "headline"
LINEAGE_PREFIX = "session-notice-lineage-v1:"
# The one existing key shape a finished experiment run writes
# (``resource_progress.observe_experiment``). Classification and the send-time
# supersede check read only these receipt fields; nothing here is new state.
EXPERIMENT_FINAL_KEY = re.compile(r"^experiment:(?P<run_id>[^:]+):final:")
TERMINAL_ACTIONS = frozenset({"report-to-user"})
# The four classes of a notice (`classify`). `attention` needs a decision (a failure, a new
# or changed experiment attention): it wakes a resting recipient and is shown first.
# `routine` is an experiment's normal checkpoint or normal end: it never wakes, and a
# delivery shows such notices together on one line. `terminal` is any other completion to
# report; `progress` is everything else (an attention re-posted at a checkpoint included).
ATTENTION = "attention"
TERMINAL = "terminal"
ROUTINE = "routine"
PROGRESS = "progress"


def _registry(jobs=None) -> Path:
    if jobs:
        return Path(jobs)
    from dispatch_contract import stable_state_root
    return Path(os.environ.get("AGENT_DISPATCH_JOBS") or stable_state_root(os.environ) / "jobs.log")


def receipt_digest(receipt: dict) -> str:
    return pending_delivery._canonical_receipt_digest(receipt)


def validate(receipt: dict) -> dict:
    extra = set(receipt) - KEYS if isinstance(receipt, dict) else {""}
    resource_prompt = extra == {"resource_run_id"}
    if (not isinstance(receipt, dict) or not KEYS <= set(receipt)
            or not (extra <= {"answer_binding"} or extra <= RUN_FIELDS | {HEADLINE} or resource_prompt)
            or receipt.get("kind") != KIND
            or receipt.get("schema_version") != 1
            or any(not isinstance(receipt[key], str) or not receipt[key]
                   for key in ("subject", "text", "required_action", "key"))
            or (not resource_prompt and len(receipt["text"]) > MAX_TEXT)
            or ("exit_code" in receipt and type(receipt["exit_code"]) is not int)
            or ("host" in receipt and (not isinstance(receipt["host"], str) or not receipt["host"]))
            or (HEADLINE in receipt and (not isinstance(receipt[HEADLINE], str) or len(receipt[HEADLINE]) > 200
                or receipt[HEADLINE].splitlines() != [receipt[HEADLINE]]))):
        raise ValueError("notice-shape-invalid")
    if "answer_binding" in receipt:
        import human_wait_state as waits
        binding = receipt["answer_binding"]
        if (not waits.message_binding_valid(binding)
                or receipt["key"] != "question-answer:" + binding["request_id"]
                or receipt["subject"] != "Question answer" or receipt["text"] != "private-answer"
                or receipt["required_action"] != "read-question-answer"):
            raise ValueError("notice-answer-binding-invalid")
    if resource_prompt:
        if (not isinstance(receipt["resource_run_id"], str)
                or not RESOURCE_RUN_ID.fullmatch(receipt["resource_run_id"])
                or not RESOURCE_PROMPT_KEY.fullmatch(receipt["key"])
                or receipt["subject"] != "Run progress" or receipt["required_action"] != "read-notice"
                or len(receipt["text"].encode("utf-8")) > RESOURCE_PROMPT_BYTES):
            raise ValueError("resource-prompt-invalid")
    elif len(json.dumps(receipt, sort_keys=True, separators=(",", ":")).encode("utf-8")) > pending_delivery.MAX_RECEIPT_BYTES:
        raise ValueError("notice-receipt-too-large")
    return dict(receipt)


def _lineage(value, harness, session_id):
    if not isinstance(value, dict):
        value = {"kind": "provenance", "harness": harness, "session_id": session_id}
    kind = value.get("kind")
    required = ({"kind", "harness", "session_id", "attempt_id"}
                if kind in {"attempt-parent", "owner-session"}
                else {"kind", "harness", "session_id"})
    if (set(value) != required or value.get("harness") != harness
            or value.get("session_id") != session_id
            or kind not in {"provenance", "attempt-parent", "owner-session"}
            or (kind in {"attempt-parent", "owner-session"}
                and (not isinstance(value.get("attempt_id"), str) or not value["attempt_id"]))):
        raise ValueError("notice-lineage-invalid")
    return dict(value)


def _retain(jobs: Path, carrier: str, harness: str, session_id: str,
            record: dict, *, ensure_runner=True):
    import peer_obligations
    storage = record.get("_storage_key") or session_id
    jobs, lineage = pending_lineage(record, harness, storage, jobs)
    identity = {"jobs": str(jobs), "storage_recipient": storage,
                "recipient_harness": harness, "recipient_session_id": lineage["session_id"],
                "lineage": lineage}
    store = peer_obligations.ObligationStore(jobs.parent)
    legacy_identity = {"state_root": str(jobs.parent), "storage_sid": storage,
                       "harness": harness, "delivery_id": record["delivery_id"],
                       "receipt_digest": record["receipt_digest"]}
    duty = store.get(peer_obligations.stable_duty_id("session-notice", legacy_identity)) or store.create(
        peer_obligations.stable_duty_id("run-notice", identity, record["delivery_id"]),
        "run-notice", identity,
        {"carrier": carrier, "delivery_id": record["delivery_id"],
         "receipt_digest": record["receipt_digest"],
         "route_id": record.get("route_id") or "route-free", "route_node": "notice"})
    if ensure_runner and duty.get("state") not in {"complete", "cancelled"}:
        if not peer_obligations.ensure_normal_runner(jobs.parent):
            peer_obligations.request_dispatch_reconciliation(jobs.parent)
    return duty


def _stored_lineage(jobs: Path, lineage: dict) -> str:
    return LINEAGE_PREFIX + json.dumps({"jobs": str(jobs), "binding": lineage},
        sort_keys=True, separators=(",", ":"), ensure_ascii=False)


TAKER_PREFIX = "session-notice-taker-v1:"


def answer_taker(record: dict) -> tuple | None:
    """``(harness, session id)`` of the window that took a closed window's question on by answering it: whom this answer
    is for, kept beside its lineage as it was sent. None for any other delivery."""
    for value in record.get("lineage") or ():
        if isinstance(value, str) and value.startswith(TAKER_PREFIX):
            harness, _, sid = value[len(TAKER_PREFIX):].partition(":")
            return harness, sid
    return None


def pending_lineage(record, harness, storage, jobs=None):
    """Read the original notice authority; old notices keep their storage provenance."""
    validate_pending_record(record)
    from harness_capabilities import parent_completion
    if (not storage or parent_completion(harness).get("carrier") != record.get("recipient_kind")
            or record.get("recipient_digest") != pending_delivery.recipient_digest(storage)):
        raise ValueError("notice-storage-lineage-conflict")
    values = [value[len(LINEAGE_PREFIX):] for value in record.get("lineage", [])
              if isinstance(value, str) and value.startswith(LINEAGE_PREFIX)]
    if not values:
        tag = "notice-" + hashlib.sha256(f"{KIND}\0{record['receipt']['key']}".encode()).hexdigest()[:32]
        if (record.get("attempt_ids") != [tag] or record.get("parent_attempt_id") != tag
                or record.get("row_revisions") != {tag: KIND}):
            raise ValueError("notice-lineage-missing")
    if len(values) > 1:
        raise ValueError("notice-lineage-ambiguous")
    stored = json.loads(values[0]) if values else None
    if values and not isinstance(stored, dict):
        raise ValueError("notice-lineage-invalid")
    if isinstance(stored, dict) and set(stored) == {"jobs", "binding"}:
        raw_jobs = stored["jobs"]
        if not isinstance(raw_jobs, str) or not Path(raw_jobs).is_absolute() or Path(raw_jobs).is_symlink():
            raise ValueError("notice-registry-invalid")
        recorded_jobs = Path(raw_jobs).resolve(strict=False)
        if jobs is not None and recorded_jobs.parent != Path(jobs).resolve(strict=False).parent:
            raise ValueError("notice-registry-conflict")
        jobs, stored = recorded_jobs, stored["binding"]
        if not isinstance(stored, dict):
            raise ValueError("notice-lineage-invalid")
    lineage = _lineage(stored, harness, storage)
    if "resource_run_id" in record["receipt"] and lineage["kind"] != "attempt-parent":
        raise ValueError("resource-prompt-requires-registered-parent")
    return (Path(jobs) if jobs is not None else None), lineage


def publish_resource_prompt(harness, session_id, text):
    """Return the retained notice and whether this proven caller created it."""
    from dispatch_completion_join import exact_attempt_row
    from dispatch_contract import attempt_identity_lineage
    from dispatch_seat_handover import eligible_row, route_identity, _registered_parent_harness
    from harness_capabilities import parent_completion
    from resource_run_registry import supervised_caller

    source = supervised_caller()
    if source is None:
        return None
    registry, run = source
    run_id = run["run_id"]
    if not RESOURCE_RUN_ID.fullmatch(run_id) or len(text.encode("utf-8")) > RESOURCE_PROMPT_BYTES:
        return None
    owner = run.get("owner_wait")
    attempt = run.get("parent_attempt_id")
    jobs = Path(run["jobs"])
    try:
        if (not isinstance(owner, dict) or not isinstance(attempt, str) or not attempt
                or owner.get("parent_attempt_id") != attempt or owner.get("jobs") != str(jobs)
                or not jobs.is_absolute() or str(jobs.resolve(strict=True)) != run["jobs"]
                or not jobs.is_file()):
            return None
        meta = exact_attempt_row(jobs, attempt).metadata
        route_id, route_hash, _ = route_identity(meta)
        owner_birth = (str(owner.get("owner_pid", "")), str(owner.get("owner_start", "")))
        if (not eligible_row(meta) or meta.get("registered_worker") != "1"
                or meta.get("worker_type") != "owner"
                or owner_birth not in attempt_identity_lineage(meta)
                or (owner.get("harness") is not None and owner["harness"] != meta.get("harness"))
                or (owner.get("route_id"), owner.get("route_hash")) != (route_id, route_hash)
                or run.get("route") != (meta.get("owner_route_file") or meta.get("route_file"))
                or meta.get("parent_sid") != session_id or _registered_parent_harness(meta) != harness
                or meta.get("parent_completion_delivery") != parent_completion(harness).get("carrier")):
            return None
    except (OSError, ValueError, TypeError, KeyError, RuntimeError):
        return None

    # The command has no event identifier. An earlier matching notice may be
    # a retry or a separate event, even if the input came from a different file.
    # Keep one delivery and report whether this call actually created it.
    identity = [str(registry), run_id, run.get("boot_id"), run["pid_namespace"], run["pid"], run["starttime"],
                attempt, harness, session_id, text]
    key = hashlib.sha256(json.dumps(identity, ensure_ascii=False).encode()).hexdigest()
    lineage = {"kind": "attempt-parent", "attempt_id": attempt,
               "harness": harness, "session_id": session_id}
    materialized = []
    record = notify(harness, session_id, key="resource-prompt:" + key,
                    subject="Run progress", text=text, jobs=jobs, lineage=lineage,
                    route_id=route_id, _resource_run_id=run_id, _materialized=materialized)
    if record is None:
        raise ValueError("resource-prompt-storage-unavailable")
    return record, bool(materialized)


def _within_limit(receipt: dict) -> dict:
    """The valid receipt, the name in its headline cut to what the whole leaves for it; a headline
    that fits at no length is left out, so it never keeps the notice itself from going."""
    while True:
        try:
            return validate(receipt)
        except ValueError as exc:
            if str(exc) != "notice-receipt-too-large" or HEADLINE not in receipt:
                raise
        name = re.search(r"(?<=[「‘])[^」’]{9,}?(?=…?[」’])", receipt[HEADLINE])
        if name is None:
            del receipt[HEADLINE]
        else:
            receipt[HEADLINE] = re.sub("…+", "…", receipt[HEADLINE].replace(
                name[0], name[0][:len(name[0]) * 2 // 3].rstrip() + "…", 1))


def notify(harness: str, session_id: str, *, key: str, subject: str, text: str,
           required_action: str = "read-notice", route_id: str = "route-free", jobs=None,
           lineage=None, exact_text=False, answer_binding=None, taker: tuple | None = None,
           exit_code: int | None = None, host: str | None = None, headline: str | None = None,
           _resource_run_id: str | None = None, _materialized: list[str] | None = None) -> dict | None:
    """Store one immutable notice and wake the existing normal runner.

    `taker`: the `(harness, session id)` a closed window's question went to with this answer (`answer_taker`).
    A compute run's end passes its `exit_code` and `host`; they ride the receipt as the
    `RUN_FIELDS` its readers judge it by, the same shape for every harness's carrier."""
    from harness_capabilities import parent_completion
    carrier = parent_completion(harness).get("carrier")
    if not carrier or not session_id or carrier not in pending_delivery.RECIPIENT_KINDS:
        return None
    raw_jobs = _registry(jobs).expanduser()
    if raw_jobs.is_symlink():
        return None
    jobs_path = raw_jobs.resolve(strict=False)
    binding = _lineage(lineage, harness, session_id)
    if exact_text:
        import human_wait_state as waits
        if waits._message_answer_error(text):
            raise ValueError(waits._message_answer_error(text))
        if (not answer_binding or answer_binding.get("harness") != harness
                or answer_binding.get("session_id") != session_id
                or waits.message_answer_body(answer_binding, current=True) != text):
            raise ValueError("notice-answer-body-conflict")
    elif answer_binding is not None:
        raise ValueError("notice-answer-exact-text-required")
    receipt = {"schema_version": 1, "kind": KIND, "subject": subject,
               "text": "private-answer" if exact_text else " ".join(text.split())[:MAX_TEXT],
               "required_action": required_action, "key": key}
    if _resource_run_id is not None:
        if binding["kind"] != "attempt-parent":
            raise ValueError("resource-prompt-requires-registered-parent")
        receipt.update(text=text, resource_run_id=_resource_run_id)
    if exact_text:
        receipt["answer_binding"] = dict(answer_binding)
    receipt.update((name, value) for name, value in (("exit_code", exit_code), ("host", host), (HEADLINE, headline))
                   if value is not None)
    receipt = _within_limit(receipt)
    digest = hashlib.sha256(f"{KIND}\0{key}".encode()).hexdigest()
    delivery_id = "delivery-" + digest
    root = jobs_path.parent
    record = pending_delivery.read(root, session_id, delivery_id)
    if answer_binding is not None and _ended_undelivered(record) and (
            (record["receipt"].get("answer_binding") or {}).get("action_id") != answer_binding["action_id"]):
        # The question's earlier answer never arrived and its record stays as it ended; this
        # answer is a new action and goes as its own delivery (`release_undelivered_answer`).
        delivery_id = "delivery-" + hashlib.sha256(
            f"{KIND}\0{key}\0{answer_binding['action_id']}".encode()).hexdigest()
        record = pending_delivery.read(root, session_id, delivery_id)
    if record is None:
        record = pending_delivery.create(
            root, recipient_kind=carrier, recipient_key=session_id,
            delivery_id=delivery_id, session_generation="", session_generation_supported="0",
            attempt_ids=[], parent_attempt_id="", route_id=route_id or "route-free",
            route_node=KIND, receipt=receipt, receipt_digest=receipt_digest(receipt),
            row_revisions={},
            lineage=[_stored_lineage(jobs_path, binding), *([TAKER_PREFIX + ":".join(taker)] if taker else [])],
            materialized=_materialized)
    elif (record.get("receipt_digest") != receipt_digest(receipt)
          or record.get("recipient_kind") != carrier):
        raise ValueError("notice-key-identity-conflict")
    if _resource_run_id is not None and (
            pending_lineage(record, harness, session_id, jobs_path) != (jobs_path, binding)
            or record.get("route_id") != route_id):
        raise ValueError("resource-prompt-lineage-conflict")
    _retain(jobs_path, carrier, harness, session_id, record)
    return record


def kept(session_id: str, key: str, jobs=None) -> bool:
    """Whether this server holds the notice `notify` stored for the session under `key`."""
    digest = hashlib.sha256(f"{KIND}\0{key}".encode()).hexdigest()
    root = _registry(jobs).expanduser().resolve(strict=False).parent
    return pending_delivery.read(root, session_id, "delivery-" + digest) is not None


def retain_pending(jobs, record) -> bool:
    """Rebuild a retained duty from the exact pending record during recovery."""
    jobs_path = Path(jobs).expanduser().resolve(strict=False)
    try:
        receipt = validate(record.get("receipt"))
        if record.get("receipt_digest") != receipt_digest(receipt):
            return False
        carrier = record.get("recipient_kind")
        from harness_capabilities import HARNESSES, parent_completion
        harness = next((name for name in HARNESSES
                        if parent_completion(name).get("carrier") == carrier), None)
        storage = record.get("_storage_key")
        if not harness or not storage:
            return False
        _retain(jobs_path, carrier, harness, storage, record,
                ensure_runner=False)
        return True
    except (OSError, ValueError, TypeError, KeyError, RuntimeError):
        return False


# The one delivery end that proves the session got nothing: a courier refused the delivery it had
# claimed before handing anything over (`keep_claim`), or the session's own conversation, read from
# the hand-over on, does not hold it (`NOT_RECEIVED`, `peer_obligations.settle_handed_answer`).
# `acked` reached it; an open record (`sent-ambiguous` included) may still; `expired` is an
# operator's recovery, which also takes a delivery a queue may already hold, so it stays "sent" as
# before.
UNDELIVERED = frozenset({"rejected"})
# Why an answer handed to its session's window is the person's to give again; their question says so.
NOT_RECEIVED = "answer-not-received"


def _ended_undelivered(record) -> bool:
    return (isinstance(record, dict) and record.get("state") in UNDELIVERED
            and isinstance(record.get("receipt"), dict))


def release_undelivered_answer(record) -> bool:
    """A person's answer whose delivery ended without arriving is the person's to give again.

    "Answer sent" holds only while that delivery can still arrive. Once its record ended
    `rejected`, whichever release's courier ended it, the exact action it carried leaves the
    answer record (the existing `_release_unsubmitted_selected_action`): the question counts and
    can be answered again, and the next answer goes as a new delivery (`notify`); the ended record
    stays as its receipt. Only a claim still `submitted` for that exact action is released, so an
    answer the session received or applied, an answer whose delivery result is unconfirmed
    (`unknown`), a later answer and a question answered elsewhere stay as they are, and reading
    the same record again changes nothing.
    """
    if not _ended_undelivered(record) or "answer_binding" not in record["receipt"]:
        return False
    import human_wait_state as waits
    binding = record["receipt"]["answer_binding"]
    if not waits.message_binding_valid(binding):
        return False
    envelope = {key: binding[key] for key in ("harness", "session_id", "request_id", "question_id")}
    envelope["turn_id"] = None
    try:
        return bool(waits._release_unsubmitted_selected_action(
            envelope, binding["action_id"],
            {"status": record["state"], "reason": record.get("expiry_reason") or record["state"]}))
    except (OSError, ValueError, TypeError):
        return False


def render_text(receipt: dict) -> str:
    try:
        receipt = validate(receipt)
    except ValueError:
        return "notice=unreadable"
    if "resource_run_id" in receipt:
        return f"Run progress (run={receipt['resource_run_id']}):\n{receipt['text']}\n"
    body = f"{receipt['subject']}: {receipt['text']} (required_action={receipt['required_action']})"
    return receipt[HEADLINE] + "\n" + body if HEADLINE in receipt else body


QUESTION_KEY = "_taken_over_question"


def _closed_window_question(asked: dict) -> str:
    """What the window that answered a closed window's question is told before the answer (12-29): who asked and where it
    worked, and the whole question with its choices, for an agent that knows nothing of that work."""
    question = ((asked.get("detail") or {}).get("questions") or [{}])[0]
    number = f"[{asked['window']}], " if isinstance(asked.get("window"), str) else ""
    lines = [f"The window that asked the question below ({number}{asked.get('harness')} session "
             f"{asked.get('session_id')}, working in {asked.get('cwd')}) has closed and no window took its seat. "
             "The person answered it in this window, so what was waiting for the answer is yours to carry on: "
             "read that session's work first where the question is not enough.",
             "Its question:", str(question.get("question") or asked.get("question") or "")]
    described = question.get("choice_descriptions") or {}
    for number, choice in enumerate(question.get("choices") or (), 1):
        lines.append(f"{number}) {choice}" + (f": {described[choice]}" if described.get(choice) else ""))
    return "\n".join(lines) + "\n"


def taken_over_question(record: dict, recipient: tuple) -> dict:
    """What a courier's view says of whose this was, for ``recipient``, the ``(harness, sid)`` about to take it.

    ``{QUESTION_KEY: words}`` for an answer whose question it did not ask: the whole question of a closed window for
    the one that took it on, else one line of it; that line too for a question it only wrote in a reply, whose id it
    never saw. The supervisor's mark for a run's end notice it takes as a supervisor
    (``dispatch_seat_handover.supervised_end``); ``{}`` for any other record. A receipt marker the question quotes
    loses its head: only the delivery's own line is one."""
    binding = record["receipt"].get("answer_binding")
    if not binding:
        from dispatch_seat_handover import supervised_end
        return supervised_end(record, recipient)
    import human_wait_state as waits
    from dispatch_recipient_receipt import MARKER_RE
    asked = waits._read(waits._signal_path(binding)) or {}
    own = (binding["harness"], binding["session_id"]) == tuple(recipient)
    if own and asked.get("origin") != waits.REPLY_ORIGIN:
        return {}
    if not own and answer_taker(record):
        words = _closed_window_question(asked)
    elif words := waits.question_line(asked.get("question")):
        words = f"Question {'your reply' if own else 'the session before you'} asked the person: {words}\n"
    return {QUESTION_KEY: MARKER_RE.sub(r"\1", words)}


def consumer_text(receipt: dict) -> str:
    """Only the private native payload resolves the answer body; summaries use render_text."""
    receipt = validate(receipt)
    if "answer_binding" not in receipt:
        return render_text(receipt)
    import human_wait_state as waits
    body = waits.message_answer_body(receipt["answer_binding"])
    return f"{receipt['subject']} (request={receipt['answer_binding']['request_id']}):\n{body}"


def _is_answer(record) -> bool:
    receipt = record.get("receipt") if isinstance(record, dict) else None
    return isinstance(receipt, dict) and "answer_binding" in receipt


def answered_order(record: dict) -> tuple:
    """Where a person's answer stands among a delivery's answers: the order they were given.

    An answer's delivery record is created as it is submitted (`notify`), so its existing
    ``created_at_ns`` is that order; equal values fall back to the delivery id."""
    created = record.get("created_at_ns")
    return (created if type(created) is int else 0, str(record.get("delivery_id", "")))


def in_answered_order(items: list, record=lambda item: item) -> list:
    """``items`` with the person's answers in the order they were given, in the places answers held.

    Every other item keeps its place. The courier picks a recipient's batch and the delivered
    text places its answers with this one order, so the session reads them as they were given."""
    answers = iter(sorted((item for item in items if _is_answer(record(item))),
                          key=lambda item: answered_order(record(item))))
    return [next(answers) if _is_answer(record(item)) else item for item in items]


# The same kept-answer wait when the ended owner's exit cleanup is still being confirmed rather
# than its process alive (`capacity_auto_resume._notify`): one delivery policy for both.
CAPACITY_SETTLING_SUBJECT = {"capacity resume: live process waiting": "capacity resume: exit cleanup waiting",
                             "capacity resume: report live process": "capacity resume: report unconfirmed exit cleanup"}


def capacity_live_notice(receipt: dict, subject: str, action: str) -> bool:
    return (isinstance(receipt, dict) and str(receipt.get("key", "")).startswith("capacity-resume:")
            and receipt.get("subject") in {subject, CAPACITY_SETTLING_SUBJECT.get(subject)}
            and receipt.get("required_action") == action)


def classify(receipt: dict) -> str:
    """`attention`, `terminal`, `routine` or `progress`, from existing receipt fields only.

    One helper for the whole notice path: the runner's group selection and batch order,
    the delivered text's order and its one routine line, and whether a resting recipient
    is woken (`wakes_resting_recipient`) all ask this, so a notice cannot be urgent for one
    and routine for another. An experiment final reads the runner-published run state
    (`_run_state`); a final whose outcome is not known yet is `attention`, never routine.
    """
    try:
        receipt = validate(receipt)
    except ValueError:
        return PROGRESS
    key, subject = receipt["key"], receipt["subject"]
    if capacity_live_notice(receipt, "capacity resume: report live process", "report-to-user"):
        return ATTENTION
    if EXPERIMENT_ATTENTION_KEY.match(key):
        return ATTENTION
    if EXPERIMENT_FINAL_KEY.match(key):
        if QUIET_SUBJECT.fullmatch(subject):
            return ROUTINE  # its producer saw it succeed (`quiet_subject`)
        run = _run_state({"receipt": receipt})
        return ROUTINE if isinstance(run, dict) and run.get("status") == "succeeded" else ATTENTION
    if key.startswith("compute-run:"):
        # Only the run's own `exit_code` field (or, in an older notice, its own end phrase) says
        # how it ended; one that cannot be read is no normal end.
        return ROUTINE if compute_run_exit(receipt) == 0 else ATTENTION
    if EXPERIMENT_CHECKPOINT_KEY.match(key):
        return ROUTINE
    if receipt["required_action"] in TERMINAL_ACTIONS or subject.startswith("experiment final"):
        return TERMINAL
    return PROGRESS


# A new or changed attention only. The producer (`resource_progress`) posts the same
# attention again at a periodic checkpoint as `attention-checkpoint:`, which is not this.
EXPERIMENT_ATTENTION_KEY = re.compile(r"^experiment:[^:]+:attention:")
EXPERIMENT_CHECKPOINT_KEY = re.compile(r"^experiment:[^:]+:checkpoint:")
# `compute-hosts` words a run's end `[<catalog name>: ]run <id> on <host> ended with exit <code>`,
# the id being the one its key `compute-run:<id>[:…]` carries. The name in front is free text and
# may hold the same words, so every token after that phrase of this run is collected, number or not
# (a token runs to the next space, `;`, `,`, `:` or the end), and `compute_run_exit` accepts only
# the one case where all of them are whole integers of one value.
# Field-less receipts only: a receipt carrying exit_code/host is judged by its fields, in any language.
COMPUTE_RUN_EXIT = r"run {run_id} on [^\s;]+ ended with exit (?P<token>[^\s;,:]*)"
WHOLE_INTEGER = re.compile(r"-?[0-9]+")


def compute_run_exit(receipt: dict) -> int | None:
    """The exit code a compute run's end notice states for its own run, or ``None``.

    A notice that carries the `exit_code` field is judged by that field alone, whatever its
    words say (a field that is not a whole integer is ``None``). An older notice without it is
    read from its text: every token after the run's end phrase is collected. The code is returned
    only when there is at least one, all are whole integers, and all have the same value; anything
    else (no phrase, a token that is not an integer such as `None` or `0unknown`, differing values)
    is ``None``, so a name that repeats the phrase cannot pass for the real end. A signal end
    (`exit -9`) is read as the negative code it is.
    """
    parts = str(receipt.get("key") or "").split(":")
    if len(parts) < 2 or parts[0] != "compute-run" or not parts[1]:
        return None
    if "exit_code" in receipt:
        return receipt["exit_code"] if type(receipt["exit_code"]) is int else None
    pattern = re.compile(COMPUTE_RUN_EXIT.format(run_id=re.escape(parts[1])))
    tokens = [match.group("token") for match in pattern.finditer(str(receipt.get("text") or ""))]
    if not tokens or not all(WHOLE_INTEGER.fullmatch(token) for token in tokens):
        return None
    codes = {int(token) for token in tokens}
    return codes.pop() if len(codes) == 1 else None


# A normal end of a run shorter than this, or a normal checkpoint or end that carries no
# metric, is quiet. The observer looks every 60 s, and a run's end is seen at the next look,
# so a run that took under about a minute is seen ending within two looks.
QUIET_RUN_SECONDS = 120
QUIET_SUBJECT = re.compile(
    r"(?:experiment (?:final|checkpoint)|compute run), quiet(?: \([0-9]+/[0-9]+\))?")


def quiet_subject(subject: str) -> str:
    """The subject a producer gives a quiet routine notice (it must already know it is routine:
    a checkpoint, or an end it saw succeed). `experiment final (1/1)` → `experiment final, quiet (1/1)`."""
    head, sep, part = subject.partition(" (")
    return f"{head}, quiet{sep}{part}"


def is_quiet(receipt: dict) -> bool:
    """A routine notice its producer called quiet: a short run's normal end, or a normal
    checkpoint or end with no metric. It is never shown on its own line."""
    try:
        return (classify(receipt) == ROUTINE
                and QUIET_SUBJECT.fullmatch(validate(receipt)["subject"]) is not None)
    except ValueError:
        return False


def wakes_resting_recipient(record: dict) -> bool:
    """Whether a resting recipient is woken for this notice instead of waiting for its next input.

    Exactly the `attention` class: an experiment's new or changed attention, a final that did
    not succeed (or whose outcome is not known) and a compute run whose own end phrase does not
    say exit 0 (a nonzero or negative exit, or none it can read).
    A normal finish, a periodic checkpoint and the same attention re-posted at a checkpoint wait
    for the next input as before, so an unchanged attention costs no further model turn.
    """
    receipt = record.get("receipt") if isinstance(record, dict) else None
    return classify(receipt) == ATTENTION


def waits_for_next_delivery(record: dict, harness: str, storage: str, jobs=None) -> bool:
    """A quiet notice to the session that supervises the run's owner starts no turn of its own.

    It stays owed and rides the next delivery to that session (inside its one routine line)
    or the session's next input. A session that started the run itself (`provenance`) or the
    owner (`owner-session`) still gets it as before: it may be waiting for exactly this end.
    """
    receipt = record.get("receipt") if isinstance(record, dict) else None
    if capacity_live_notice(receipt, "capacity resume: live process waiting", "read-notice"):
        return True
    if not is_quiet(receipt):
        return False
    try:
        _jobs, lineage = pending_lineage(record, harness, storage, jobs)
    except (OSError, ValueError, TypeError, KeyError, RuntimeError):
        return False
    return lineage.get("kind") == "attempt-parent"


def _run_state(record: dict):
    """The runner-published state for this run notice, or ``None``.

    ``run-states.json`` is the one cheap derived observation the obligation
    runner publishes; this path never opens a run registry or a jobs log on its
    own account (the completion projection below reads its own exact row).
    """
    receipt = record.get("receipt") if isinstance(record.get("receipt"), dict) else {}
    key = receipt.get("key")
    if not isinstance(key, str):
        return None
    match = EXPERIMENT_FINAL_KEY.match(key)
    if match is None:
        return None
    try:
        import dispatch_recipient_inbox as inbox
        payload = inbox.read_run_states(inbox.dispatch_inbox_root())
    except (OSError, ValueError, TypeError):
        return None
    runs = payload.get("runs") if isinstance(payload, dict) else None
    run = runs.get(match.group("run_id")) if isinstance(runs, dict) else None
    return run if isinstance(run, dict) else None


def _run_notice_superseded(record: dict, *, notice_context=None):
    """``True`` only when the exact parent completion already covers this run notice.

    Chain (owner note N1): notice key -> run id -> the runner's published run
    state -> the recorded parent attempt and its jobs -> the existing exact
    completion projection. Any unreadable, missing or ambiguous step returns
    ``None`` (unknown), and an unknown notice is never folded.
    """
    run = _run_state(record)
    if run is None:
        return None
    status = run.get("status")
    if not isinstance(status, str) or not status or status == "running":
        return None
    attempt = run.get("parent_attempt_id")
    jobs = run.get("jobs")
    if not isinstance(attempt, str) or not attempt or not isinstance(jobs, str) or not jobs:
        return None
    try:
        from dispatch_completion_join import current_attempt_row
        from dispatch_seat_handover import effective_parent
        jobs_path = Path(jobs).resolve(strict=True)
        row = current_attempt_row(jobs_path, attempt)
        if row is None:
            return None
        target = effective_parent(row.metadata, jobs_path)
        if not target:
            return None
        from dispatch_supervision import _recorded_completion_result
        completion = {"job_registry": str(jobs_path), "recipient_thread_id": target,
                      "monitored_attempt_ids": [attempt]}
        result = _recorded_completion_result(completion, require_ack=False,
                                             notice_context=notice_context)
    except (OSError, ValueError, KeyError, TypeError, RuntimeError):
        return None
    return True if result is not None else None


def fold_summary(record: dict) -> str | None:
    """The one-line replacement for a folded run notice, or ``None``.

    Only a notice whose run already ended folds; the parent completion receipt
    remains the primary replacement and this line is what a body that also
    carries other notices can show instead of the stale individual notice.
    """
    run = _run_state(record)
    if run is None:
        return None
    status = run.get("status")
    if not isinstance(status, str) or not status or status == "running":
        return None
    receipt = record.get("receipt") if isinstance(record.get("receipt"), dict) else {}
    match = EXPERIMENT_FINAL_KEY.match(str(receipt.get("key") or ""))
    run_id = match.group("run_id") if match else "unknown"
    exit_code = run.get("exit_code")
    exit_text = "unknown" if exit_code is None else str(exit_code)
    return f"compute run summary: run {run_id} status={status} exit={exit_text}"


def notice_is_current(record: dict, *, jobs=None, notice_context=None) -> bool:
    """A notice is retired by its delivery, never by registry state, except a
    role-bound steward-check notice, which its own duty keeps current, and a
    run notice whose exact parent completion is already recorded."""
    try:
        receipt = validate(record.get("receipt"))
    except ValueError:
        return False
    if receipt["key"].startswith("native-resume-v1:"):
        import session_resume
        return session_resume.current(record)
    if "answer_binding" in receipt:
        try:
            import human_wait_state as waits
            binding = receipt["answer_binding"]
            waits.message_answer_body(binding, current=True)
            # The window the answer was bound to: proved changed refuses (keep_claim
            # ends it and the question stands again); could-not-read only defers.
            envelope = {key: binding[key]
                        for key in ("harness", "session_id", "request_id", "question_id")}
            envelope["turn_id"] = None
            entry, known = waits._selected_lookup(envelope)
            if not known or entry is None:
                return True
            return waits._answer_attachment_current(
                entry.get("answer_attachment"), envelope) is not False
        except OSError:
            # One failed read only defers: the pre-send record is still pending, so
            # retention cannot prune it, and the next pass reads it again. A proved
            # end (ValueError/TypeError below) is the only refusal.
            return True
        except (ValueError, TypeError):
            return False
    if receipt["key"].startswith("steward-check:"):
        try:
            import steward_check
            return bool(steward_check.notice_is_current(record))
        except Exception:  # noqa: BLE001 - unknown evidence stays recoverable
            return True
    if receipt["key"].startswith(PANEL_KEY_PREFIX):
        try:
            return _panel_notice_current(record, receipt["key"], jobs)
        except Exception:  # noqa: BLE001 - unknown evidence stays recoverable
            return True
    return _run_notice_superseded(record, notice_context=notice_context) is not True


# A steward panel notice (`session_shell._tell_runtime`, 12-11): what the person changed in the panel, told to a steward.
# Its keys are one family per steward, `steward-panel:<harness>:<session>:<ns>:<n>`, and the newest of the family stands for
# every older one not delivered yet: the panel writes it to say where the steward stands now when one still waits. An older
# one is no longer current once a newer one exists, so a carrier never shows two of them, out of order, in one delivery.
PANEL_KEY_PREFIX = "steward-panel:"
_PANEL_KEY = re.compile(r"steward-panel:(?P<harness>[a-z]+):(?P<sid>[^:\s]+):(?P<stamp>[0-9]+):(?P<index>[0-9]+)")


def panel_key(harness: str, session_id: str, stamp: int, index: int) -> str:
    return f"{PANEL_KEY_PREFIX}{harness}:{session_id}:{int(stamp)}:{int(index)}"


def _panel_order(key):
    found = _PANEL_KEY.fullmatch(str(key or ""))
    return (found["harness"], found["sid"], (int(found["stamp"]), int(found["index"]))) if found else None


def panel_notices(harness: str, session_id: str, *, jobs=None, root=None) -> list:
    """Every steward panel notice kept for this steward, oldest first: ``[(order, record)]``, whatever its state."""
    root = Path(root) if root is not None else _registry(jobs).expanduser().resolve(strict=False).parent
    found = []
    for path in pending_delivery.record_directory(root, session_id).glob("delivery-*.json"):
        if not re.fullmatch(r"delivery-[0-9a-f]{64}", path.stem):
            continue
        try:
            record = pending_delivery.read(root, session_id, path.stem)
        except (OSError, ValueError, pending_delivery.PendingDeliveryError):
            continue
        order = _panel_order(((record or {}).get("receipt") or {}).get("key"))
        if order and order[:2] == (harness, session_id):
            found.append((order[2], record))
    return sorted(found, key=lambda item: item[0])


def _record_root(record: dict, jobs=None) -> Path:
    """The root a notice record was stored under (its own lineage names the registry), else this process's."""
    for value in record.get("lineage") or ():
        if isinstance(value, str) and value.startswith(LINEAGE_PREFIX):
            stored = json.loads(value[len(LINEAGE_PREFIX):])
            if isinstance(stored, dict) and isinstance(stored.get("jobs"), str) and Path(stored["jobs"]).is_absolute():
                return Path(stored["jobs"]).parent
    return _registry(jobs).expanduser().resolve(strict=False).parent


def _panel_notice_current(record: dict, key: str, jobs=None) -> bool:
    order = _panel_order(key)
    if order is None:
        return True
    harness, session_id, mine = order
    return not any(found > mine for found, _record in panel_notices(harness, session_id, root=_record_root(record, jobs)))


def context(receipt: dict, delivery_id: str) -> dict:
    return {"kind": KIND, "delivery_id": delivery_id, "text": render_text(receipt)}


def gateway_delivery_id(receipt: dict) -> str:
    return "delivery-" + hashlib.sha256(f"{KIND}\0{validate(receipt)['key']}".encode()).hexdigest()


def validate_pending_record(record: dict, **_kwargs) -> dict:
    receipt = validate(record.get("receipt"))
    if record.get("receipt_digest") != receipt_digest(receipt):
        raise ValueError("notice-digest-mismatch")
    return receipt
