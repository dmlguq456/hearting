#!/usr/bin/env python3
"""Review convergence: judge a review lineage by what its findings did, not by how many rounds ran.

CONVENTIONS §1.1 and the stage-dispatch PRD "검토 수렴" section (2026-12-16). Each Markdown review
report ends with one ``review-ledger`` JSON fence (``roles/worker-types/review.md``)::

    {"prior": {"<qualified id>": "closed" | "open" | "regressed"},
     "findings": [{"id": "F1", "when": "usual", "seen": "<what makes it usual>", "then": "wrong",
                   "blocking": true, "origin": "first" | "delta" | "late", "title": "<short>"}]}

``when`` and ``then`` are the review stance's two words (``roles/units/_shared/stance.md``) and
decide ``blocking``; a ledger written before them is read by its own ``blocking``. ``seen`` is the
reviewer's ground for ``usual``: kept, never judged here.

The runtime qualifies a report's own ids with its attempt (``<8 hex>.F1``) and hands the open
and earlier-closed ids to the next round, so a reviewer names the same failure the same way.
The ledger lives inside the existing review report; nothing else is stored. It is read only from
the exact bytes the verdict's row recorded (``review_artifact_sha256``).

`assess` folds one review leg's lineage (its verdict rows in registry order) into the decision
the shared admission needs after its latest verdict:

* An *episode* is the run of blocking verdicts since the lineage's last PASS (or a list the
  owner disposed by owner-closure). A PASS closes every open finding of the episode.
* The first verdict of an episode opens its blocking findings. Every later verdict is a check of
  that list and is classified by the same failure, never by counts:
  ``alternation`` (a finding closed earlier came back), ``repeat`` (a finding stayed open
  through two corrections), ``expansion`` (corrections opened new blockers in two checks of the
  episode), ``no-progress`` (nothing closed) or ``unproven`` (no readable ledger to judge).
  A check with none of these is progress.
* Admission after a blocking verdict: within the tier's unconditional corrections (the sealed
  review cap) a closure check is admitted; beyond it a closure check is admitted while the
  latest check progressed. A stall admits exactly one last independent check of corrected
  content (``cause_check``) after the owner re-examines cause, design or ownership; a blocking
  result of that check, or a finding that regresses twice, ends the episode (``terminal``).
* An ended episode of a solo route's review opens again only from outside the owner's work: a
  correction the parent session sent after it, once it restarted the owner (``corrected``), starts
  one new episode whose list is what the ended one left open.

Finite by construction: in progress mode an open finding survives at most one more check and an
episode admits new blockers in at most one check, so the checks are bounded by the findings
themselves; the cause check happens once per episode, and each parent correction gives one episode.
"""

from __future__ import annotations

import base64
from collections import Counter
import hashlib
from dataclasses import dataclass, field
import json
import tempfile
from pathlib import Path
import re
from typing import Callable, Iterable, Mapping

LEDGER_FENCE = "review-ledger"
STATUSES = frozenset({"closed", "open", "regressed"})
ORIGINS = frozenset({"first", "delta", "late"})
WHEN = frozenset({"usual", "rare", "made"})
THEN = frozenset({"lost", "wrong", "slow", "look", "rule"})
BLOCKS = frozenset({("usual", "lost"), ("usual", "wrong"), ("rare", "lost")})
STALLS = ("alternation", "repeat", "expansion", "no-progress", "unproven")
RENDER_LIMIT = 40

_FENCE_RE = re.compile(r"^[ \t]*(```+|~~~+)[ \t]*" + re.escape(LEDGER_FENCE) + r"[ \t]*\n(.*?)^[ \t]*\1[ \t]*$",
                       re.MULTILINE | re.DOTALL)


def short_attempt(attempt_id: str) -> str:
    """The 8-hex prefix that qualifies a report's finding ids."""
    value = str(attempt_id or "")
    if value.startswith("att-"):
        value = value[4:]
    return value[:8] or "unknown"


def qualify(attempt_id: str, local_id: str) -> str:
    return f"{short_attempt(attempt_id)}.{str(local_id).strip()}"


def _word(value, words: frozenset) -> str:
    value = value.strip().lower() if isinstance(value, str) else ""
    return value if value in words else ""


def parse_ledger(text: str) -> dict | None:
    """The last ``review-ledger`` fence of a report as ``{"prior": {...}, "findings": [...]}``.

    Unknown statuses and malformed entries are dropped; a fence that is not a JSON object is no
    ledger at all (None), which the assessment reads as ``unproven``.
    """
    matches = list(_FENCE_RE.finditer(text or ""))
    if not matches:
        return None
    try:
        data = json.loads(matches[-1].group(2))
    except ValueError:
        return None
    if not isinstance(data, Mapping):
        return None
    prior = {}
    raw_prior = data.get("prior")
    if isinstance(raw_prior, Mapping):
        for key, status in raw_prior.items():
            if isinstance(key, str) and key.strip() and isinstance(status, str) and status.strip() in STATUSES:
                prior[key.strip()] = status.strip()
    findings = []
    raw_findings = data.get("findings")
    if isinstance(raw_findings, list):
        for item in raw_findings:
            if not isinstance(item, Mapping):
                continue
            local = item.get("id")
            if not isinstance(local, (str, int)) or not str(local).strip():
                continue
            origin = item.get("origin")
            when, then = _word(item.get("when"), WHEN), _word(item.get("then"), THEN)
            findings.append({
                "id": str(local).strip(),
                "blocking": (when, then) in BLOCKS if when and then else item.get("blocking") is True,
                "when": when,
                "then": then,
                "seen": str(item.get("seen") or "")[:200],
                "origin": origin if origin in ORIGINS else "",
                "title": str(item.get("title") or "")[:200],
            })
    return {"prior": prior, "findings": findings}


def _decoded(encoded: str) -> Path | None:
    try:
        return Path(base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4)).decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return None


def _matching_bytes(path: Path, digest: str) -> bytes | None:
    from codex_dispatch_terminal import review_dialogue_report_bytes
    try:
        raw = review_dialogue_report_bytes(path)
    except (OSError, ValueError):
        return None
    return raw if hashlib.sha256(raw).hexdigest() == digest else None


def handoff_report(metadata: Mapping, jobs=None, *, preserve=False) -> Path | None:
    """Find the report the last verdict actually judged, for context only.

    Fixed-format outputs are reused by the next writer. Before launching it,
    preserve the bounded, digest-checked FAIL beside its attempt binding.
    Completion and downstream readers still use the declared output.
    """
    encoded = metadata.get("review_artifact_b64")
    path = _decoded(str(encoded)) if encoded else None
    if path is None:
        return None
    digest = metadata.get("review_artifact_sha256")
    fixed = path.suffix.lower() in {".json", ".yaml", ".yml"}
    if not digest:
        # Older Markdown reports have their own revision paths. A reused
        # structured path without a byte binding cannot identify a verdict.
        return path if not fixed and path.is_file() else None
    if not fixed or not jobs:
        return path if _matching_bytes(path, digest) is not None else None
    from review_source_subject import binding_path
    try:
        binding = binding_path(jobs, metadata.get("attempt_id"))
        saved = binding.with_suffix(".blocking" + path.suffix.lower())
        if _matching_bytes(saved, digest) is not None:
            return saved
        raw = _matching_bytes(path, digest)
        if raw is None:
            return None
        if not preserve:
            return path
        saved.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=saved.parent) as folder:
            tmp = Path(folder) / "report"
            tmp.touch(mode=0o600)
            tmp.write_bytes(raw)
            tmp.replace(saved)
        return saved
    except (OSError, ValueError):
        return None


def read_ledger(metadata: Mapping) -> dict | None:
    """The ledger of the exact review report a registry row names, or None.

    The row records the report (`review_artifact_b64`) and the bytes it ended with
    (`review_artifact_sha256`). A report whose bytes differ (overwritten by a later round,
    edited) or that has no recorded digest cannot stand for that verdict: None, read as
    ``unproven`` -- never another round's findings under this verdict's name.
    """
    encoded = str((metadata or {}).get("review_artifact_b64") or "")
    digest = str((metadata or {}).get("review_artifact_sha256") or "")
    path = _decoded(encoded) if encoded else None
    if path is None or not digest:
        return None
    raw = _matching_bytes(path, digest)
    return parse_ledger(raw.decode("utf-8", errors="replace")) if raw is not None else None



@dataclass(frozen=True)
class Convergence:
    """What the lineage's findings say about the next review of corrected content.

    `open_list` is True when the latest verdict is a blocking list nobody disposed. Then
    `admits` says whether a closure check of corrected content may start; `cause_check` marks
    it as the episode's one last check after a stall; `terminal` means no further check.
    """
    open_list: bool = False
    last_pass: bool = False
    episode_verdicts: int = 0
    admits: bool = True
    cause_check: bool = False
    terminal: bool = False
    stall: str = ""
    evidence: tuple = ()
    open_findings: tuple = ()      # ((qid, carried_checks, title), ...)
    closed_findings: tuple = ()    # (qid, ...), closed earlier in the lineage
    tracking: tuple = ()           # (("late", n), ("reversals", n), ...)
    first_attempt: str = ""
    last_attempt: str = ""

    @property
    def state(self) -> str:
        if not self.open_list:
            return "none"
        if self.terminal:
            return "terminal"
        return "cause-check" if self.cause_check else "progressing"


@dataclass
class _Episode:
    verdicts: int = 0
    known: bool = True
    open: dict = field(default_factory=dict)
    checks_with_new: int = 0
    stall: str = ""
    evidence: list = field(default_factory=list)
    cause_pending: bool = False
    cause_used: bool = False
    cause_stall: str = ""
    cause_evidence: list = field(default_factory=list)
    terminal: bool = False
    first_attempt: str = ""


def _blocking_kind(status, meta, worker_type) -> str:
    """"pass", "open", "disposed" or "" (not a verdict) for one registry row."""
    import review_round_cap as ROUND
    if ROUND.classify_round_row(status, meta, worker_type=meta.get("worker_type") or worker_type) != "verdict":
        return ""
    if not ROUND._last_round_blocking_verdict([(status, meta)], worker_type):
        return "pass"
    from dispatch_contract import owner_closure_shape
    return "disposed" if owner_closure_shape(meta) else "open"


def assess(rows: Iterable, *, cap: int, worker_type: str = "review",
           ledger_of: Callable[[Mapping], dict | None] | None = None,
           corrected: Callable[[Mapping], bool] | None = None) -> Convergence:
    """Fold one leg's lineage rows ``(status, metadata)`` into the next-round convergence.

    ``corrected(verdict)`` says whether the parent session's correction restarted the owner after
    the verdict that ended an episode; it is asked only for such a verdict."""
    ledger_of = ledger_of or read_ledger
    closed_ever: dict[str, str] = {}
    regressions: Counter = Counter()
    titles: dict[str, str] = {}
    tracking = Counter()
    episode: _Episode | None = None
    after_pass = False
    last_pass = False
    last_attempt = ""
    for status, meta in rows:
        kind = _blocking_kind(status, meta, worker_type)
        if not kind:
            continue
        attempt = str(meta.get("attempt_id") or "")
        last_attempt = attempt
        if kind == "pass":
            if episode is not None and episode.known:
                for qid in episode.open:
                    closed_ever.setdefault(qid, attempt)
            episode, after_pass, last_pass = None, True, True
            continue
        last_pass = False
        if kind == "disposed":
            episode, after_pass = None, False
            continue
        ledger = ledger_of(meta)
        if ledger is not None:
            for item in ledger["findings"]:
                if item["title"]:
                    titles.setdefault(qualify(attempt, item["id"]), item["title"])
        if episode is None:
            episode = _Episode(first_attempt=attempt)
            _open_episode(episode, ledger, attempt, closed_ever, regressions, tracking, after_pass)
        else:
            _check(episode, ledger, attempt, closed_ever, regressions, tracking)
        after_pass = False
        _admission(episode, cap, regressions)
        if episode.terminal and corrected is not None and corrected(meta):
            # The ended list, as its last verdict left it, is the new episode's opening list.
            episode = _Episode(verdicts=1, known=episode.known, open=dict.fromkeys(episode.open, 0),
                               first_attempt=attempt)
            regressions.clear()
            _admission(episode, cap, regressions)
    if episode is None:
        return Convergence(open_list=False, last_pass=last_pass, closed_findings=tuple(closed_ever),
                           tracking=tuple(sorted((key, count) for key, count in tracking.items() if count)), last_attempt=last_attempt)
    return Convergence(
        open_list=True, episode_verdicts=episode.verdicts,
        admits=not episode.terminal, cause_check=episode.cause_pending and not episode.terminal,
        terminal=episode.terminal, stall=episode.stall, evidence=tuple(episode.evidence),
        open_findings=tuple((qid, carried, titles.get(qid, "")) for qid, carried in episode.open.items()),
        closed_findings=tuple(closed_ever), tracking=tuple(sorted((key, count) for key, count in tracking.items() if count)),
        first_attempt=episode.first_attempt, last_attempt=last_attempt)


def _resolve_prior(statuses, known):
    """Map `prior` keys onto the qualified ids the runtime listed.

    A key written as in its own report (`F2`) stands for a listed id only when exactly one listed id
    has that local part; anything else stays as written (and matches nothing).
    """
    resolved = {}
    for key, status in statuses.items():
        if key not in known and "." not in key:
            matches = [qid for qid in known if qid.split(".", 1)[-1] == key]
            if len(matches) == 1:
                key = matches[0]
        resolved.setdefault(key, status)
    return resolved


def _open_episode(episode, ledger, attempt, closed_ever, regressions, tracking, after_pass):
    episode.verdicts = 1
    episode.stall = ""
    episode.evidence = []
    if ledger is None:
        episode.known = False
        episode.open = {}
        return
    statuses = _resolve_prior(ledger["prior"], set(closed_ever))
    came_back = [qid for qid, status in statuses.items() if status == "regressed" and qid in closed_ever]
    for qid in came_back:
        regressions[qid] += 1
        closed_ever.pop(qid, None)
    blocking = [item for item in ledger["findings"] if item["blocking"]]
    episode.open = {qid: 0 for qid in came_back}
    episode.open.update({qualify(attempt, item["id"]): 0 for item in blocking})
    late = sum(1 for item in blocking if item["origin"] == "late")
    tracking["late"] += late
    tracking["regressions"] += len(came_back)
    if after_pass and late:
        tracking["reversals"] += 1
    if not episode.open:
        episode.known = False  # a blocking verdict whose ledger lists no blocker cannot be followed
    if came_back:
        episode.stall = "alternation"
        episode.evidence = [f"{qid} regressed" for qid in came_back]


def _check(episode, ledger, attempt, closed_ever, regressions, tracking):
    episode.verdicts += 1
    if episode.cause_pending:
        # The one last check after a stall blocked too: the episode ends here.
        episode.terminal = True
    if ledger is None or not episode.known:
        episode.stall = "unproven"
        episode.evidence = [f"{short_attempt(attempt)} has no readable review-ledger" if ledger is None
                            else "the prior blocking report has no readable review-ledger"]
        if ledger is not None:
            episode.known = True
            episode.open = {qualify(attempt, item["id"]): 0 for item in ledger["findings"] if item["blocking"]}
            if any(item["blocking"] for item in ledger["findings"]):
                episode.checks_with_new += 1
        return
    statuses = _resolve_prior(ledger["prior"], set(episode.open) | set(closed_ever))
    closed = [qid for qid in episode.open if statuses.get(qid) == "closed"]
    regressed_open = [qid for qid in episode.open if statuses.get(qid) == "regressed"]
    still = [qid for qid in episode.open if statuses.get(qid, "open") == "open"]
    came_back = [qid for qid, status in statuses.items()
                 if status == "regressed" and qid in closed_ever and qid not in episode.open]
    new = [item for item in ledger["findings"] if item["blocking"]]
    repeat = [qid for qid in still if episode.open[qid] >= 1]
    for qid in came_back + regressed_open:
        regressions[qid] += 1
    evidence = ([f"{qid} regressed" for qid in came_back + regressed_open]
                + [f"{qid} still open after {episode.open[qid] + 1} corrections" for qid in repeat])
    if new and episode.checks_with_new >= 1:
        evidence.append(f"{short_attempt(attempt)} opened {len(new)} new blocker(s) after an earlier check already did")
    if not closed:
        evidence.append(f"{short_attempt(attempt)} closed none of {len(episode.open)} open finding(s)")
    stall = ("alternation" if came_back or regressed_open else "repeat" if repeat
             else "expansion" if new and episode.checks_with_new >= 1 else "no-progress" if not closed else "")
    tracking["repeats"] += len(repeat)
    tracking["regressions"] += len(came_back) + len(regressed_open)
    tracking["late"] += sum(1 for item in new if item["origin"] == "late")
    for qid in closed:
        closed_ever.setdefault(qid, attempt)
    for qid in came_back:
        closed_ever.pop(qid, None)
    episode.open = {**{qid: episode.open[qid] + 1 for qid in still},
                    **{qid: 0 for qid in regressed_open + came_back},
                    **{qualify(attempt, item["id"]): 0 for item in new}}
    if new:
        episode.checks_with_new += 1
    if not episode.open:
        episode.known = False  # blocking, yet its ledger leaves nothing open: the next check cannot follow it
    episode.stall = stall
    episode.evidence = evidence if stall else []


def _admission(episode, cap, regressions):
    """Decide the next round after the episode's latest blocking verdict (in place)."""
    episode.cause_pending = False
    twice = sorted(qid for qid, count in regressions.items() if count >= 2)
    if twice:
        episode.terminal = True
        episode.stall = "alternation"
        episode.evidence = [f"{qid} regressed twice" for qid in twice] + [
            item for item in episode.evidence if "regressed twice" not in item]
        return
    if episode.terminal:
        if not episode.stall:
            episode.stall = episode.cause_stall
        episode.evidence = list(episode.evidence) + [
            f"the last check after the {episode.cause_stall or 'earlier'} stall still blocks"] + [
            item for item in episode.cause_evidence if item not in episode.evidence]
        return
    if episode.verdicts < cap and episode.stall != "alternation":
        return  # within the tier's unconditional corrections
    if episode.verdicts == 1 and not episode.stall:
        # No check has judged a correction yet and the tier grants none unconditionally.
        episode.stall = "unproven"
        episode.evidence = ["no check has judged a correction of this list yet"]
    if not episode.stall:
        return  # progressing
    if not episode.cause_used:
        episode.cause_used = True
        episode.cause_pending = True
        episode.cause_stall = episode.stall
        episode.cause_evidence = list(episode.evidence)
        return
    episode.terminal = True


def tracking_text(conv: Convergence) -> str:
    counts = dict(conv.tracking)
    parts = [f"{label} {counts[key]}" for key, label in (
        ("repeats", "repeated open findings"), ("late", "late findings"),
        ("reversals", "blocks after a PASS on unchanged material"), ("regressions", "regressions"))
        if counts.get(key)]
    return "; ".join(parts)


def owner_text(conv: Convergence | None) -> str:
    """One sentence for the owner's notice or a refused start; empty when nothing stalled."""
    if conv is None or not conv.open_list or not conv.stall:
        return ""
    evidence = "; ".join(conv.evidence[:6])
    label = {"alternation": "a closed finding came back", "repeat": "the same finding stayed open",
             "expansion": "corrections keep opening new blockers", "no-progress": "no finding was closed",
             "unproven": "progress is not proven: no readable review-ledger, or no check of a correction yet"}[conv.stall]
    if conv.terminal:
        return (f"Review convergence ended ({conv.stall}: {label}; {evidence}). No further closure check is "
                "admitted for this list; the existing reports keep every finding.")
    if conv.cause_check:
        return (f"Review convergence stalled ({conv.stall}: {label}; {evidence}). Re-examine the cause, design or "
                "scope behind these findings (or hand the correction to another owner) instead of patching again; "
                "the next check of corrected content is the last independent check of this list.")
    return ""


def findings_text(convs: Iterable[Convergence]) -> str:
    """The open findings of these lists by id and title, for the one who decides their fix."""
    found = [item for conv in convs for item in conv.open_findings]
    more = len(found) - RENDER_LIMIT
    return ", ".join(f"`{qid}`" + (f" ({title})" if title else "") for qid, _carried, title in found[:RENDER_LIMIT]
                     ) + (f" (+{more} more in the review reports)" if more > 0 else "")


def ended_for_owner(route: Mapping, jobs, owner: str) -> list[Convergence]:
    """The open review lists a solo route's owner left when one of them had ended, else [].

    Read as of that owner's end: what a later owner's reviews or a later correction did is left out,
    so the answer stays the same once the work goes on."""
    from dispatch_replacement import parent_corrected, verified_replacement_history
    from review_round_cap import max_review_rounds
    from route_form import one_shot_review_nodes
    from worker_bootstrap import _lineage_rows
    nodes = [node for node in one_shot_review_nodes(route) if node.get("kind") == "review-worker"]
    if not nodes:
        return []
    cap = (route.get("continuation_budget") or {}).get("review_round_cap")
    if cap is None:
        cap = max_review_rounds(route["effective_intensity"])
    later = verified_replacement_history(jobs, owner) - {owner}
    lineage = _lineage_rows(route, jobs)
    lists = [assess([(status, meta) for status, meta in lineage.get(node["id"], ())
                     if meta.get("parent_attempt_id") not in later], cap=cap,
                    corrected=lambda verdict: parent_corrected(jobs, verdict, owner)) for node in nodes]
    return [conv for conv in lists if conv.open_list] if any(conv.terminal for conv in lists) else []


def reviewer_text(conv: Convergence | None, round_kind: str) -> str:
    """The convergence part of a reviewer's round protocol (ids to report on)."""
    if conv is None:
        return ""
    lines = []
    if conv.open_list and conv.open_findings:
        shown = conv.open_findings[:RENDER_LIMIT]
        listed = ", ".join(f"`{qid}`" + (f" ({title})" if title else "") + (
            f" [open through {carried} correction(s)]" if carried else "") for qid, carried, title in shown)
        more = len(conv.open_findings) - len(shown)
        lines.append("- Open blocking findings to report on in `prior` (closed/open/regressed): " + listed
                     + (f" (+{more} more in the prior reports)" if more > 0 else ""))
    elif conv.open_list:
        lines.append("- The prior blocking report lists no 🔴 in a readable review-ledger: name each of its 🔴 items with "
                     "its status in your report and, for Markdown, list your own blockers in the ledger.")
    if conv.closed_findings:
        shown = conv.closed_findings[-RENDER_LIMIT:]
        lines.append("- Findings closed earlier in this lineage (add one to `prior` as `regressed` only if it came "
                     "back): " + ", ".join(f"`{qid}`" for qid in shown))
    if conv.cause_check:
        lines.append(f"- This is the last independent check of this list: the lineage stalled ({conv.stall}: "
                     + "; ".join(conv.evidence[:6]) + "). Judge whether the change removes the cause (design or "
                     "scope) rather than patching again; a blocking verdict here ends the corrections and the "
                     "owner reports the remaining findings.")
    track = tracking_text(conv)
    if track:
        lines.append(f"- Lineage record so far: {track}.")
    return "".join(line + "\n" for line in lines)
