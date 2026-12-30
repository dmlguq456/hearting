#!/usr/bin/env python3
"""The line a delivery opens with: what happened, for the person who sees it in the window.

A window that shows a delivery whole (a Codex queue or gateway message, an OpenCode prompt, a Claude one with no short
form) used to open with what the agent is told. That text stays as it was, under this one line
(``notice_text.with_first_line``), so whatever reads a sent text looks under the line and finds the text it always knew.

The words are those of the short window line (``dispatch_session_sweep.delivery_display_text``: a finished work, an
answer, a run's own headline); a kind that has no short line gets one of the same form. They are read from the stored
record, from the delivered text and, for a work's name, from the registry row and the sealed route it names, so the same
text gets the same line again. A line that cannot be made is "": the text goes as it is.
"""
from __future__ import annotations

import re
from pathlib import Path

import notice_text

NAME_CHARS = 40                 # as the short window line cuts a work's name (`work_intent.completion_line`)
# What each kind asks of the person: the first of these is the one shown for a delivery that holds several.
WAITS, LOOK, NEWS = 0, 1, 2

# `notice.first.<name>` in the catalog, and the English it falls back to.
WORDS = {
    "gate": "Waiting for your word: {name}",
    "gate_questions": "Waiting for your answer: {name} — {count} question(s)",
    "work_done": "Work done: {name}",
    "step_done": "One step done: {name}",
    "review_blocks": "Review done: {name} — there is something to fix",
    "work_blocked": "Work held up: {name}",
    "work_failed": "Work failed: {name}",
    "work_no_result": "Work ended without a result: {name}",
    "work_open": "Work not closed yet: {name}",
    "work_closed": "Work closed: {name}",
    "turn_goes_on": "{line} · the turn it came in was cut off and goes on",
    "look": "Needs a look: {name} — {what}",
    "goes_on": "News: {name} — {what}",
    # What a supervision notice says of its work, by its reason.
    "join-deadline": "it has not ended after a long wait",
    "process-unverifiable": "whether it still runs could not be read",
    "join-observer-failed": "what watched for its end stopped",
    "supervisor-exited": "what looked after it stopped",
    "terminal-evidence-conflict": "its result and its record do not agree",
    "workflow-completion-pending": "its result is in, and closing it is not done yet",
    "closure-blocked": "its result is in, and closing it is held up",
    "watch-deadline": "it did not end within a day of watching",
    "receiver-unavailable": "word of its end could not be handed over",
    "parent-session-ended": "the window that gave it out has ended, and it goes on",
    "answer-awaiting-parent": "an answer came, and this window has to carry it on",
    "owner-input-undelivered": "whether what was sent to it arrived is not known",
    "no-progress": "carrying it on has not begun",
    "attempt-stalled": "nothing has moved for a while",
    "unit-capacity-wait": "it stopped at a usage limit",
    "supervision_cleanup": "its result is in, and what it started is still being cleared away",
    "supervision_settling": "it finished, and something it started is still running",
    "supervision_goes_on": "it was held up, and goes on by itself",
    # The steward's periodic check, by what it asks for.
    "release-if-idle": "Supervision check: no session and no work is left to look after",
    "tidy-and-release": "Supervision check: every session looked after has finished",
    "assign-next": "Supervision check: there is work to hand out next",
    "assign-next_named": "Supervision check: there is work to hand out next — {name}",
    "run-steward-check": "Supervision check: it is time to look over the sessions looked after",
    # Work that waited for room (`capacity_auto_resume`), by the state it came to.
    "room_running": "Work that waited for room goes on again",
    "room_completed": "Work that waited for room has ended",
    "room_needs-interview": "Work that waited for room now waits for the person's answer",
    "room_waiting-capacity": "Work that waited for room waits again",
    "room_look": "Work that waited for room did not go on: it needs a look",
    "run_ok": "Run done: {name}",
    "run_failed": "Run failed: {name} — exit code {code}",
    "run_ended": "Run ended: {name} — its exit code could not be read",
    "run_moved": "News of a run now goes to another window: {name}",
    "run_news": "News of a run: {name}",
    "run_over": "Run ended: {name}",
    "run_look": "A run needs a look: {name}",
    "deploy": "Ready to put up: this window checks it and does it",
    # Any other notice, by the family its key names.
    "batch-expired": "An old watch on work was closed: it was more than 14 days old",
    "native-resume-v1": "The window opened again: the work that broke off goes on",
    "route-resume-blocked": "The window opened again, but its work could not be started again",
    "frame-answer": "The question about the direction was answered: the work can go on",
    "steward-panel": "The panel changed which sessions are supervised",
    "other": "There is news: it is below",
}
_FAMILIES = ("batch-expired", "native-resume-v1", "route-resume-blocked", "frame-answer", "steward-panel")


def first_line(batches, body: str, lang: str | None = None) -> str:
    """The line for ``body``, the text of the records of ``batches`` (``[(state root, records)]``), or "".

    It tells of the record that asks most of the person, and with more than one, how many there are. "" too when the
    text already opens with the line of the runs it is about."""
    try:
        import dispatch_session_sweep as sweep
        lang = lang or notice_text.language()
        records = [(Path(root), record) for root, members in batches for record in members]
        if not body or not records:
            return ""
        notices = [record for _root, record in records if _receipt(record).get("kind") == "notice"]
        if len(notices) == len(records) and notice_text.under_first_line(body) != body:
            return ""
        overtaken, told = sweep._overtaken(notices), {sweep._event(one) for one in notices if sweep._headline(one)}
        found: dict[tuple, tuple] = {}
        for root, record in records:
            receipt = _receipt(record)
            answer = "answer_binding" in receipt
            run = receipt.get("kind") == "notice" and not answer
            if run and (id(record) in overtaken or not sweep._headline(record) and sweep._event(record) in told):
                continue
            rank, words = _words(root, record, body, lang)
            delivery, created = str(record.get("delivery_id") or id(record)), record.get("created_at_ns")
            # Never the order the records came in: whoever asks again may hold them in another.
            order = (rank, 0 if answer else 2 if run else 1, created if answer and type(created) is int else 0, delivery)
            event = (str(root), sweep._event(record) if run else delivery)
            if event not in found or order < found[event][0]:
                found[event] = (order, _plain(words), sweep._headline(record) if run else "")
        if not found:
            return ""
        _order, lead, headline = min(found.values())
        if len(found) == 1:
            return headline or notice_text.text("notice.headline.opening", "Hearting notice — ", lang) + lead
        return notice_text.text("notice.headline.batch", "Hearting notices — {count}, {attention} to look at: {headline}",
                                lang, count=len(found), attention=sum(row[0][0] != NEWS for row in found.values()),
                                headline=lead)
    except Exception:  # noqa: BLE001 -- the text goes as it is
        return ""


def receipt_first_line(receipt: dict, body: str, jobs=None, lang: str | None = None) -> str:
    """:func:`first_line` for a carrier that holds one receipt and no stored record."""
    try:
        jobs = Path(jobs or receipt["job_registry"])
        return first_line([(jobs.parent, [{"receipt": {**receipt, "job_registry": str(jobs)}}])], body, lang)
    except (KeyError, TypeError, ValueError):
        return ""


def turn_goes_on(line: str, lang: str | None = None) -> str:
    """The same line for the text that goes on with the turn the delivery came in."""
    return say("turn_goes_on", lang, line=line) if line else ""


def is_its_line(text: str, batches) -> bool:
    """Whether the line ``text`` opens with is the one Hearting puts above these records' text. The person can type a
    line like it, or change it in a text they paste: such a text is theirs."""
    import dispatch_session_sweep as sweep
    line, body = text.partition("\n")[0], notice_text.under_first_line(text)
    if body == text:
        return False
    several = notice_text.forms("notice.headline.batch_opening", "Hearting notices — ")
    for _root, members in batches:
        for headline in filter(None, map(sweep._headline, members)):
            if line == headline or line.startswith(several) and line.endswith(": " + sweep._headline_words(headline)):
                return True
    return any(line == first_line(batches, body, lang) for lang in notice_text.languages())


def say(name: str, lang: str | None = None, /, **fields) -> str:
    return notice_text.text("notice.first." + name, WORDS[name], lang, **fields)


def _receipt(record: dict) -> dict:
    return record["receipt"] if isinstance(record.get("receipt"), dict) else {}


def _plain(words: str) -> str:
    """One line that no reader takes for a receipt: a marker an answer or a request quotes loses its name."""
    words = re.sub(r"HEARTING_RECEIPT_V1|AGENT_HARNESS_[A-Z0-9_]+", "", words)
    return " ".join("".join(ch if ch.isprintable() else " " for ch in words).split())


def _short(name: str) -> str:
    name = _plain(name)
    return name if len(name) <= NAME_CHARS else name[:NAME_CHARS - 1].rstrip() + "…"


def _words(root: Path, record: dict, body: str, lang: str) -> tuple[int, str]:
    """``(what it asks of the person, what happened)`` for one record."""
    import dispatch_session_sweep as sweep
    receipt = _receipt(record)
    if receipt.get("kind") == "notice":
        return _notice(record, receipt, lang)
    if receipt.get("kind") == "supervision":
        return _supervision(root, record, receipt, body, lang)
    if sweep.is_human_gate_record(record):
        name = _asked_for(receipt.get("route_file")) or _work(root, record)[0]
        asked = receipt.get("questions")
        return WAITS, (say("gate_questions", lang, name=name, count=asked) if type(asked) is int and asked > 0 else
                       say("gate", lang, name=name))
    return _completion(root, record, receipt, body, lang)


def _asked_for(route_file) -> str:
    """What the person asked of the work, from its sealed route; "" when that cannot be read."""
    if not isinstance(route_file, str) or not route_file:
        return ""
    import goal_line
    return _short(goal_line._asked_for(route_file))


def _work(root: Path, record: dict, attempt: str = "") -> tuple[str, dict]:
    """``(name, row metadata)`` of an attempt of the record: what was asked for, else the title it was started under."""
    from dispatch_completion_join import exact_attempt_row
    from dispatch_session_sweep import record_jobs
    receipt = record["receipt"]
    row = exact_attempt_row(record_jobs(root, record), attempt or receipt.get("owner_attempt_id")
                            or receipt["children"][0]["attempt_id"])
    meta = row.metadata
    return _asked_for(meta.get("owner_route_file") or meta.get("route_file")) or _short(row.slug), meta


def _completion(root: Path, record: dict, receipt: dict, body: str, lang: str) -> tuple[int, str]:
    from dispatch_attempt_policy import REVIEW_BLOCKING_NOTE, readable_result
    from dispatch_contract_rows import finishes_route
    from dispatch_receipt_identity import settled_parent_close
    import work_intent
    children = receipt["children"]
    if settled_parent_close(children):
        return NEWS, say("work_closed", lang, name=_work(root, record)[0])
    left = [child for child in children if child.get("required_action") != "advance-completed"
            or child.get("delivery_classification") == "attention"]
    if not left:
        t, route = work_intent._ui_text().translator(lang), record.get("route_id")
        for summary in work_intent.split_completion_summaries(body):
            if not route or route in summary.partition("\n")[0]:
                if line := work_intent.completion_line(summary, t):
                    return NEWS, line.removeprefix("↳ ")
        name, meta = _work(root, record)
        return NEWS, say("work_done" if finishes_route(meta) else "step_done", lang, name=name)
    child = left[0]
    name, meta = _work(root, record, child["attempt_id"])
    if f"Owner {child['attempt_id']} paused at human gate " in body:
        return WAITS, say("gate", lang, name=name)
    if child.get("delivery_classification") == "cancelled":
        return NEWS, say("work_closed", lang, name=name)
    verdict = readable_result(meta)
    return LOOK, say("review_blocks" if meta.get("note") == REVIEW_BLOCKING_NOTE else
                     "work_blocked" if verdict == "BLOCKED" else "work_failed" if verdict == "FAIL" else
                     "work_no_result" if child.get("required_action") == "inspect-done-failure" else "work_open",
                     lang, name=name)


def _supervision(root: Path, record: dict, receipt: dict, body: str, lang: str) -> tuple[int, str]:
    import dispatch_supervision as supervision
    # Its text was worded from the live registry: the line says what that text says.
    marker = body.find(f"HEARTING_RECEIPT_V1 {record.get('delivery_id')} ")
    own = body if marker < 0 else body[max(0, body.rfind("\nHEARTING_RECEIPT_V1 ", 0, marker)):marker]
    name = _work(root, record)[0]
    passing = ("supervision_cleanup" if supervision.CLEANUP_ONLY_WORDS in own else
               "supervision_settling" if supervision.SETTLING_HEAD in own else
               "supervision_goes_on" if any(words in own for words in supervision.goes_on_words()) else
               receipt["reason"] if receipt["reason"] == "parent-session-ended" else "")
    if passing:
        return NEWS, say("goes_on", lang, name=name, what=say(passing, lang))
    return LOOK, say("look", lang, name=name, what=say(receipt["reason"], lang))


def _notice(record: dict, receipt: dict, lang: str) -> tuple[int, str]:
    import dispatch_session_sweep as sweep
    import session_notice
    if "answer_binding" in receipt:
        import work_intent
        return NEWS, sweep.answered_line(receipt["answer_binding"],
                                         work_intent._ui_text().translator(lang)).removeprefix("↳ ")
    rank = LOOK if session_notice.classify(receipt) == session_notice.ATTENTION else NEWS
    if sweep._headline(record):
        return rank, sweep._headline_words(sweep._headline(record))
    key, action = str(receipt.get("key") or ""), receipt.get("required_action")
    family = key.partition(":")[0]
    if family == "steward-check" and action in WORDS:
        # The first work its text names (`steward_check.next_actions`).
        work = re.search(r"\b(?:open|awaiting user decision): (.+?) → ", receipt["text"]) if action == "assign-next" else None
        return rank, say("assign-next_named", lang, name=_short(work[1])) if work else say(action, lang)
    if family == "capacity-resume":
        state = re.search(r": state ([a-z-]+)", receipt["text"])
        name = "room_" + state[1] if state else ""
        return rank, say(name if name in WORDS else "room_look", lang)
    if family == "compute-run":
        name, code = _short(sweep._notice_run(record)[1]), session_notice.compute_run_exit(receipt)
        return rank, (say("run_ended", lang, name=name) if code is None else say("run_ok", lang, name=name) if code == 0
                      else say("run_failed", lang, name=name, code=code))
    if family in ("compute-run-claim", "experiment") or "resource_run_id" in receipt:
        name = _short(receipt.get("resource_run_id") or key.split(":")[1])
        return rank, say("run_moved" if family == "compute-run-claim" else
                         "run_over" if session_notice.EXPERIMENT_FINAL_KEY.match(key) else
                         "run_look" if session_notice.EXPERIMENT_ATTENTION_KEY.match(key) else "run_news", lang, name=name)
    if key.startswith("parent-deploy-"):
        return LOOK, say("deploy", lang)
    return rank, say(family if family in _FAMILIES else "other", lang)
