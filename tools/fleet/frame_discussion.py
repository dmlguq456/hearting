"""The direction check of a framed route (``frame-review``), read from the records it already writes (12-16).

The panel's work tab shows it as a DISCUSSION box. Nothing here is recorded or changed: the facts come from the
route's own cycle, ``shards/frame/round-N/{interview,answers}.json``, ``shards/frame/intent.md`` and
``shards/frame/route-decision.json``. A record that is missing or cannot be read gives no facts (``None``), and
the panel keeps the route line it drew before.
"""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path

_UTILITIES = str(Path(__file__).resolve().parents[2] / "utilities")
_ROUND = re.compile(r"round-([1-9][0-9]{0,2})\Z")
_INTENT_BYTES = 256 * 1024
_DECISION_BYTES = 1024 * 1024
_TEXT = 200
# A route option that only says "go on" names no conclusion; the agreed Proposed Outcome speaks then.
_BARE_LABEL = re.compile(r"(?i)\A(?:(?:이대로|그대로|제안대로|기존 지시대로) )?(?:진행|예|네|아니오|yes|no|proceed)\Z")
_RECOMMENDED = re.compile(r"\s*[(（](?:권장|recommended)[)）]\s*\Z", re.I)
_CYCLES = {}                    # (artifact root, route id) -> its cycle's ``artifacts`` folder, once found
_CYCLE_LIMIT = 64
_EMPTY_OPEN = re.compile(r"(?i)\A(?:none(?: recorded)?|-|없음|해당 없음)[.。]?\Z")


def _plain(value, limit=_TEXT):
    """One line of record prose without its markdown marks."""
    text = re.sub(r"[\x00-\x1f\x7f-\x9f]+", " ", str(value or ""))
    text = re.sub(r"\*\*|__|`", "", text)
    text = re.sub(r"\A\s*(?:#{1,6}\s+|>\s*|[-*]\s+|[0-9]{1,2}[.)]\s+|\([0-9]{1,2}\)\s*)", "", text)
    return " ".join(text.split())[:limit]


def _first_sentence(value):
    """The first sentence of the first non-blank line of ``value``."""
    line = next((line for line in str(value or "").splitlines() if line.strip()), "")
    text = _plain(line, 2000)
    end = re.search(r"(?<=[^0-9\s][.!?。])\s", text)
    return (text[:end.start()] if end else text)[:_TEXT]


def _section(document, title):
    """The body of one ``## title`` section of the agreed intent."""
    match = re.search(r"^## " + re.escape(title) + r"[ \t]*\n(.*?)(?=^## |\Z)", document, re.M | re.S)
    return match.group(1) if match else ""


def _read(path, limit):
    with Path(path).open("rb") as stream:
        raw = stream.read(limit + 1)
    if len(raw) > limit:
        raise ValueError("record-too-large")
    return raw.decode("utf-8")


def _cycle_output(record):
    """``(artifact root, artifacts folder)`` of the cycle the framed route began, or ``(None, None)``. Finding the cycle
    reads the producer's records, so a folder found is kept while it stands."""
    if _UTILITIES not in sys.path:
        sys.path.insert(0, _UTILITIES)
    import artifact_producer
    root = Path(str(record["artifact_root"])).resolve()
    key = (str(root), str(record.get("route_id")))
    output = _CYCLES.get(key)
    if output is not None and output.is_dir():
        return root, output
    # Fleet's loader adds its own ``_fleet_*`` notes to the route document; the lineage check hashes the sealed one.
    cycle = artifact_producer.route_cycle_for(root, {k: v for k, v in record.items() if not str(k).startswith("_")})
    if not cycle or cycle.get("deleted_at"):
        return None, None
    output = artifact_producer.cycle_dir(root, cycle["campaign_id"], cycle["cycle_id"], cycle) / "artifacts"
    if len(_CYCLES) >= _CYCLE_LIMIT:
        _CYCLES.pop(next(iter(_CYCLES)))
    _CYCLES[key] = output
    return root, output


def _placed(path, root):
    """A file the cycle recorded as moved is still that record."""
    if not path.exists():
        import artifact_producer
        moved = artifact_producer.resolve_placed_output(path)
        if moved != path and moved.is_relative_to(root):
            return moved
    return path


def _latest_round(frame):
    """``(folder, number)`` of the latest round that asked a question, or ``(None, 0)``."""
    best, folder = 0, None
    if frame.is_dir():
        for entry in frame.iterdir():
            match = _ROUND.match(entry.name)
            if match and int(match.group(1)) > best and (entry / "interview.json").is_file():
                best, folder = int(match.group(1)), entry
    return folder, best


def _decided(questions, answers):
    import frame_interview as FI
    given = answers.get("answers") if isinstance(answers.get("answers"), dict) else {}
    states = [FI.resolve_answer(question, given.get(question.get("id")))["state"] for question in questions]
    return sum(1 for state in states if state != "unanswered")


def _conclusion(questions, answers, intent):
    """The chosen route option's name; where it only says "go on" (or none was chosen), the agreed
    outcome's first sentence."""
    import frame_interview as FI
    given = answers.get("answers") if isinstance(answers.get("answers"), dict) else {}
    label = ""
    question = next((q for q in questions if q.get("id") == FI.ROUTE_QUESTION_ID), None)
    if question is not None:
        chosen = FI.resolve_answer(question, given.get(FI.ROUTE_QUESTION_ID))
        label = _plain(_RECOMMENDED.sub("", str(chosen["label"] or "")))
    if label and not _BARE_LABEL.match(label):
        return label
    return _first_sentence(_section(intent, "Proposed Outcome")) or label


def _next_work(frame, root):
    """``{"route_id", "capability", "shape", "intensity", "field"}`` of the work the decision started."""
    path = _placed(frame / "route-decision.json", root)
    if not path.is_file():
        return {}
    value = json.loads(_read(path, _DECISION_BYTES))
    first = value.get("first_leg") if isinstance(value, dict) else None
    bound = first.get("route") if isinstance(first, dict) else None
    route_id = bound.get("route_id") if isinstance(bound, dict) else None
    if not isinstance(route_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", route_id):
        return {}
    decision = value.get("decision") if isinstance(value.get("decision"), dict) else {}
    compose = decision.get("first_leg_compose") if isinstance(decision.get("first_leg_compose"), dict) else {}
    proposal = decision.get("proposal") if isinstance(decision.get("proposal"), dict) else {}
    legs = proposal.get("legs") if isinstance(proposal.get("legs"), list) else []
    leg = legs[0] if legs and isinstance(legs[0], dict) else {}
    return {"route_id": route_id, **{key: str(compose.get(key) or leg.get(key) or "")[:64]
                                     for key in ("capability", "shape", "intensity", "field")}}


def facts(record):
    """The direction check of the framed route ``record`` (its route document), or ``None``.

    ``{"state": "open", "questions": n, "ask": <first question>}`` while the latest round has no answer;
    ``{"state": "done", "decided": n, "on_behalf": bool, "result": str, "remaining": str, "next": {...}}``
    once its agreed intent stands."""
    try:
        if _UTILITIES not in sys.path:
            sys.path.insert(0, _UTILITIES)
        import frame_interview as FI
        root, output = _cycle_output(record)
        if output is None:
            return None
        frame = output / "shards" / "frame"
        folder, _round = _latest_round(frame)
        if folder is None:
            return None
        interview = FI.load_json_file(folder / "interview.json")
        if not isinstance(interview, dict) or not isinstance(interview.get("questions"), list):
            return None
        if interview.get("route_id") not in (None, record.get("route_id")):
            return None
        questions = [q for q in interview["questions"] if isinstance(q, dict)]
        answered = folder / "answers.json"
        if not answered.exists():
            ask = questions[0].get("question") if questions else interview.get("understanding")
            return {"state": "open", "questions": len(questions), "ask": _first_sentence(ask)}
        answers = FI.load_json_file(answered, max_bytes=FI.MAX_ANSWERS_BYTES, kind="answers")
        path = _placed(frame / "intent.md", root)
        # No agreed intent: the answer asked for a revision or a stop, and nothing concluded.
        if not isinstance(answers, dict) or not path.is_file():
            return None
        intent = _read(path, _INTENT_BYTES)
        remaining = _first_sentence(_section(intent, "Open Questions"))
        brief = interview.get("brief") if isinstance(interview.get("brief"), dict) else {}
        remaining = remaining or _first_sentence(brief.get("open"))
        return {"state": "done", "decided": _decided(questions, answers),
                "on_behalf": answers.get("actor_kind") == "supervisor"
                or bool(re.search(r"^status: agreed-on-behalf", intent, re.M)),
                "result": _conclusion(questions, answers, intent),
                "remaining": "" if _EMPTY_OPEN.match(remaining) else remaining,
                "next": _next_work(frame, root)}
    except Exception:       # a record that cannot be read never breaks the panel; the route line stays
        return None
