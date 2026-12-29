"""The direction check of a framed route (``frame-review``), read from the records it already writes (12-16).

The panel's work tab shows it as a DISCUSSION box. Nothing here is recorded or changed: the facts come from the
route's own cycle (``shards/frame/round-N/{interview,answers}.json``, ``shards/frame/intent.md`` and
``shards/frame/route-decision.json``) and from the route's workflow ledger, where the gate's raise and release stand.
A record that is missing, broken or not a file, or that belongs to another route or round, gives no facts (``None``),
and the panel keeps the route line it drew before.

What the box says is only what the records show (the review of #2530):

- ``open`` only while the ledger holds this round's ``frame-review`` raised, ``done`` only once it released it to go on;
  a check whose ledger is not read says neither (the route line stays).
- who decided is the answer's own source (``actor_kind``), never words in a document's body.
- the conclusion is what the person picked, by the supervisor's rule (12-16, :func:`_conclusion`).
- the next work only once its start is recorded in the route decision, and only from a decision of this route.

Reading stays cheap however many routes stand: a record is read again only when its file changed, the cycle of a
route is looked for once (again only when the producer's cycle records changed), and what a pass no longer uses is
let go at the next pass (:func:`begin_pass`). A file is opened without waiting (a FIFO never holds the pass), and a
record not yet written is not looked for elsewhere: it is missing until a later pass finds it in its place.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import sys
from collections import OrderedDict
from pathlib import Path

_UTILITIES = str(Path(__file__).resolve().parents[2] / "utilities")
_ROUND = re.compile(r"round-([1-9][0-9]{0,2})\Z")
_ROUTE_ID = re.compile(r"[A-Za-z0-9_-]{1,64}\Z")
_INTENT_BYTES = 256 * 1024
_JOURNAL_BYTES = 4 * 1024 * 1024
_TEXT = 200
_RECOMMENDED = re.compile(r"\s*[(（](?:권장|recommended)[)）]\s*\Z", re.I)
# The answer words a route option's name may be alone (12-16, the supervisor's rule for 「결론:」): an option named
# only "go on" stands for the proposal, one named only "no" for 제안 거절, any other name is shown as it is. One table,
# in the languages of the screen-text catalog (`tools/i18n/messages.json`: en, ko); a word not here is never guessed.
ANSWER_WORDS = {
    "en": {"yes": ("yes", "proceed", "go ahead", "ok", "okay"), "lead": ("yes,",), "tail": ("as proposed", "as is"),
           "no": ("no",)},
    "ko": {"yes": ("진행", "진행해", "진행한다", "진행합니다", "예", "네"),
           "lead": ("이대로", "그대로", "제안대로", "권장대로", "권장안대로", "기존 지시대로", "예,", "네,"), "tail": (),
           "exact_yes": ("예, 권장안대로", "네, 권장안대로", "예, 제안대로", "네, 제안대로",
                         "예, 권장안대로 진행", "네, 권장안대로 진행", "예, 제안대로 진행", "네, 제안대로 진행"),
           "no": ("아니오", "아니요", "아니")},
}
_YES = frozenset(" ".join(part for part in (lead, core, tail) if part)
                 for words in ANSWER_WORDS.values() for core in words["yes"]
                 for lead in ("", *words["lead"]) for tail in ("", *words["tail"]))
# Complete phrases do not take another lead or tail.
_YES |= frozenset(phrase for words in ANSWER_WORDS.values() for phrase in words.get("exact_yes", ()))
_NO = frozenset(word for words in ANSWER_WORDS.values() for word in words["no"])
_EMPTY_OPEN = re.compile(r"(?i)\A(?:none(?: recorded)?|-|없음|해당 없음)[.。]?\Z")
_KEEP = 4096                    # the most any cache holds, whether passes are marked or not

_pass = 0
_FILES = OrderedDict()          # (path, reading) -> [generation, parsed value or the error it gave, pass]
_CYCLES = OrderedDict()         # (root, route id, route hash) -> [artifacts folder | None, producer generation, pass]
_LISTS = OrderedDict()          # (folder, what) -> [generation, value, pass]: a frame folder's rounds
_ROOTS = OrderedDict()          # (route id, registries) -> [state roots, pass]


def begin_pass():
    """One observation pass begins: what neither this pass nor the last one used is let go."""
    global _pass
    _pass += 1
    for cache in (_FILES, _CYCLES, _LISTS, _ROOTS):
        for key in [key for key, held in cache.items() if held[-1] < _pass - 1]:
            del cache[key]


def _keep(cache, key, value):
    cache[key] = value
    cache.move_to_end(key)
    while len(cache) > _KEEP:
        cache.popitem(last=False)


def _used(cache, key):
    held = cache[key]
    held[-1] = _pass
    cache.move_to_end(key)
    return held


def _utilities():
    if _UTILITIES not in sys.path:
        sys.path.insert(0, _UTILITIES)


# -- reading ------------------------------------------------------------------------------------------------------

def _generation(st):
    return (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)


def _open_regular(path, limit):
    """``(bytes, generation)`` of the regular file ``path``, at most ``limit`` bytes. A link is not followed, and anything
    but a file (a FIFO, a device) is opened without waiting and refused (as ``session_board._read_file`` reads)."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_CLOEXEC", 0)
    fd = os.open(path, flags)
    with os.fdopen(fd, "rb") as stream:
        before = os.fstat(fd)
        if not stat.S_ISREG(before.st_mode):
            raise OSError(f"{path}: not a file")
        if before.st_size > limit:
            raise ValueError("record-too-large")
        raw = stream.read(limit + 1)
    if len(raw) > limit:
        raise ValueError("record-too-large")
    return raw, _generation(before)


def _cached(path, limit, parse):
    """``parse(bytes)`` of the record ``path``; ``None`` where there is none. The file is read again only when it changed
    (its inode, size or times); a record that failed to read or parse fails again without being read again."""
    key = (str(path), parse.__name__)
    try:
        st = os.lstat(key[0])
    except FileNotFoundError:
        _FILES.pop(key, None)
        return None
    if not stat.S_ISREG(st.st_mode):
        raise OSError(f"{key[0]}: not a file")
    if key in _FILES and _FILES[key][0] == _generation(st):
        value = _used(_FILES, key)[1]
    else:
        try:
            raw, generation = _open_regular(key[0], limit)
        except FileNotFoundError:
            return None
        try:
            value = parse(raw)
        except Exception as exc:     # kept, so a broken record is not read again until it changes
            value = exc
        _keep(_FILES, key, [generation, value, _pass])
    if isinstance(value, Exception):
        raise value
    return value


def _json(raw):
    return json.loads(raw.decode("utf-8"))


def _json_digest(raw):
    return json.loads(raw.decode("utf-8")), hashlib.sha256(raw).hexdigest()


def _text_digest(raw):
    return raw.decode("utf-8"), hashlib.sha256(raw).hexdigest()


def _journal(raw):
    """The ledger's rows as ``WorkflowLedger.journal`` reads them: a torn last line is left off."""
    rows = []
    for line in raw.decode("utf-8", "replace").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict):
            rows.append(row)
    return rows


def _listed(folder, kind, make):
    """``make()`` for ``folder``, made again only when the folder's own entries changed; ``None`` without the folder."""
    key = (str(folder), kind)
    try:
        generation = _generation(os.stat(key[0]))
    except (FileNotFoundError, NotADirectoryError):
        _LISTS.pop(key, None)
        return None
    if key in _LISTS and _LISTS[key][0] == generation:
        return _used(_LISTS, key)[1]
    value = make()
    _keep(_LISTS, key, [generation, value, _pass])
    return value


# -- prose --------------------------------------------------------------------------------------------------------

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


def _front(document):
    """The ``key: value`` lines of a document's front matter (between its first two ``---`` lines), nothing else."""
    lines = document.split("\n")
    if not lines or lines[0].strip() != "---":
        return {}
    fields = {}
    for line in lines[1:]:
        if line.strip() == "---":
            return fields
        match = re.fullmatch(r"([A-Za-z_][\w-]*):\s*(.*?)\s*", line)
        if match:
            fields.setdefault(match[1], match[2])
    return {}


# -- where the records are ----------------------------------------------------------------------------------------

def _cycle_output(record):
    """``(artifact root, artifacts folder)`` of the cycle the framed route began, or ``(root, None)``. A folder found
    is kept while it stands; a cycle not found is looked for again only once the producer's cycle records changed."""
    _utilities()
    import artifact_producer
    root = Path(str(record["artifact_root"])).resolve()
    key = (str(root), str(record.get("route_id")), str(record.get("route_hash")))
    try:
        produced = _generation(os.stat(artifact_producer.producer_dir(root) / "cycles"))
    except OSError:
        produced = None
    if key in _CYCLES:
        output, seen = _CYCLES[key][:2]
        if (output is not None and output.is_dir()) or (output is None and seen == produced):
            _used(_CYCLES, key)
            return root, output
    output = None
    try:
        # Fleet's loader adds its own ``_fleet_*`` notes to the route document; the lineage check hashes the sealed one.
        cycle = artifact_producer.route_cycle_for(root, {k: v for k, v in record.items() if not str(k).startswith("_")})
        if cycle and not cycle.get("deleted_at"):
            output = artifact_producer.cycle_dir(root, cycle["campaign_id"], cycle["cycle_id"], cycle) / "artifacts"
    except Exception:           # an ambiguous or unreadable cycle: none, until the producer's records change
        output = None
    _keep(_CYCLES, key, [output, produced, _pass])
    return root, output


def _latest_round(frame):
    """``(folder, number)`` of the latest round that asked a question, or ``(None, 0)``."""
    def rounds():
        with os.scandir(frame) as entries:
            return sorted((int(match.group(1)) for match in map(_ROUND.match, (entry.name for entry in entries)) if match),
                          reverse=True)
    for number in _listed(frame, "rounds", rounds) or ():
        folder = frame / f"round-{number}"
        try:
            if stat.S_ISREG(os.lstat(folder / "interview.json").st_mode):
                return folder, number
        except OSError:
            continue
    return None, 0


def _journal_paths(record, jobs):
    """The route's workflow ledger (``<dispatch state>/workflow/<route>/journal.jsonl``) in Fleet's state-root order."""
    from . import route as route_reader
    rid = record["route_id"]
    owned = [job for job in jobs or () if getattr(job, "route_id", None) == rid]
    key = (rid, tuple(sorted((str(getattr(job, "_registry_path", "") or ""), str(getattr(job, "_launch_home", "") or ""))
                             for job in owned)))
    if key in _ROOTS:
        roots = _used(_ROOTS, key)[0]
    else:
        roots = tuple(route_reader._route_state_roots(rid, owned))
        _keep(_ROOTS, key, [roots, _pass])
    return [Path(root) / "workflow" / rid / "journal.jsonl" for root in roots]


def _release(record, jobs):
    """The ``frame-review`` gate as the route's ledger says it stands (``human_gate_resolution``); ``None`` unread."""
    _utilities()
    import workflow_state as WS
    rid, rhash = record["route_id"], record.get("route_hash")
    for path in _journal_paths(record, jobs):
        rows = _cached(path, _JOURNAL_BYTES, _journal)
        if rows is None:
            continue
        rows = [row for row in rows if row.get("route_id") == rid and (not rhash or row.get("route_hash") == rhash)]
        return WS.human_gate_resolution(rows, "frame-review")
    return None


def _this_round(release, folder, digest):
    """Whether the gate's latest raise asked this round's question (its digest, else the round's own file name)."""
    if release.get("artifact_sha256"):
        return release["artifact_sha256"] == digest
    artifact = release.get("artifact")
    if not isinstance(artifact, str) or not artifact:
        return False
    path = Path(artifact)
    return path.name == "interview.json" and path.parent.name == folder.name


# -- what was decided ---------------------------------------------------------------------------------------------

def _decided(questions, answers):
    import frame_interview as FI
    given = answers.get("answers") if isinstance(answers.get("answers"), dict) else {}
    states = [FI.resolve_answer(question, given.get(question.get("id")))["state"] for question in questions]
    return sum(1 for state in states if state != "unanswered")


def _route_answer(interview, questions, answers):
    """``(state, label, question id)`` of the route question's answer: the registered question (``route_proposals``),
    else a question with the runtime's route question id; ``(None, None, None)`` without one."""
    import frame_interview as FI
    choice = FI.route_choice(interview, answers)
    if choice is not None:
        return choice["state"], choice["label"], interview["route_proposals"].get("question")
    question = next((q for q in questions if q.get("id") == FI.ROUTE_QUESTION_ID), None)
    if question is None:
        return None, None, None
    given = answers.get("answers") if isinstance(answers.get("answers"), dict) else {}
    chosen = FI.resolve_answer(question, given.get(FI.ROUTE_QUESTION_ID))
    return {"chosen": "selected"}.get(chosen["state"], chosen["state"]), chosen["label"], FI.ROUTE_QUESTION_ID


def answer_word(label):
    """``"yes"`` or ``"no"`` where an option's name is only an answer word (:data:`ANSWER_WORDS`; a mark such as
    ``(권장)`` and an end stop aside), else ``None``."""
    name = " ".join(_RECOMMENDED.sub("", str(label or "")).strip().rstrip(".!。").split()).casefold()
    return "yes" if name in _YES else "no" if name in _NO else None


def _conclusion(interview, questions, answers):
    """``(text, declined, rule)``: the 「결론:」 line, by the supervisor's rule (12-16), the first that holds:

    가 ``off-menu``: the person answered the route question in words outside its options: those words.
    나 ``correction``: the understanding was not confirmed (``understanding_confirmed`` false) and a correction written.
    다 ``proposal``: the option chosen is named only "go on" (:func:`answer_word`): the proposal's first sentence, a note
       beside it notwithstanding (it says why, not what); a record without that sentence has no line.
    라 ``declined``: the option chosen is named only "no": 제안 거절 (``declined``; the panel's word).
    마 ``name``: any other option chosen: its name as it is, recommended or not, never with 제안 거절 before it.
    바 ``none``: none of these: no line.

    The runtime's ``declined`` (no route starts on its own from that option) does not pick the words."""
    state, label, qid = _route_answer(interview, questions, answers)
    given = answers.get("answers") if isinstance(answers.get("answers"), dict) else {}
    entry = given.get(qid) if qid and isinstance(given.get(qid), dict) else {}
    note, correction = _first_sentence(entry.get("note")), _first_sentence(answers.get("correction"))
    if state == "off-menu" and note:
        return note, False, "off-menu"
    if answers.get("understanding_confirmed") is False and correction:
        return correction, False, "correction"
    if state in ("selected", "declined") and label:
        word = answer_word(label)
        if word == "yes":
            brief = interview.get("brief") if isinstance(interview.get("brief"), dict) else {}
            proposed = _first_sentence(brief.get("outcome"))
            return proposed, False, "proposal" if proposed else "none"
        if word == "no":
            return "", True, "declined"
        return _plain(_RECOMMENDED.sub("", str(label))), False, "name"
    return "", False, "none"


def _actor(answers, release, folder, frame, root, rid, number):
    """Who answered: the answer's own ``actor_kind``; an older answer without one takes the release's, else the agreed
    intent's front matter where it names this route and round. Never the words of a document's body."""
    import frame_interview as FI
    for kind in (answers.get("actor_kind"), (release or {}).get("actor_kind")):
        if kind in FI.ANSWER_ACTOR_KINDS and kind != "unknown":
            return kind
    for path in (folder / "intent.md", frame / "intent.md"):
        found = _cached(path, _INTENT_BYTES, _text_digest)
        if found is None:
            continue
        fields = _front(found[0])
        if fields.get("route_id") == rid and fields.get("round") == str(number):
            return fields.get("actor_kind")
    return None


def _next_work(frame, root, record, interview, answers):
    """``{"route_id", "capability", "shape", "intensity", "field"}`` of the work this decision started, ``{}`` while its
    start is not recorded or the decision is not this route's. A decision record that is broken raises."""
    _utilities()
    import frame_interview as FI
    import route_plan as RP
    found = _cached(frame / RP.RECORD_RELATIVE.rsplit("/", 1)[-1], RP.MAX_RECORD_BYTES, _json)
    if found is None:
        return {}
    value = RP.validate_record(found)
    decision = value["decision"]
    bound = decision["frame_route"]
    if bound.get("route_id") != record["route_id"] or (record.get("route_hash") and bound.get("route_hash") != record["route_hash"]):
        return {}
    choice = FI.route_choice(interview, answers)
    if choice is not None and choice["state"] == "selected" and decision["selected"] != choice["label"]:
        return {}
    intent = decision.get("intent") if isinstance(decision.get("intent"), dict) else {}
    agreed = _cached(frame / "intent.md", _INTENT_BYTES, _text_digest)
    if agreed is None or intent.get("sha256") != agreed[1]:
        return {}
    first = value.get("first_leg") if isinstance(value.get("first_leg"), dict) else {}
    receipt = first.get("start_receipt")
    encoded = json.dumps(receipt, sort_keys=True, ensure_ascii=False)
    if receipt is None or first.get("receipt_digest") != "sha256:" + hashlib.sha256(encoded.encode("utf-8")).hexdigest():
        return {}                               # bound, perhaps, but its start is not recorded
    route_id = (first.get("route") or {}).get("route_id") if isinstance(first.get("route"), dict) else None
    if not isinstance(route_id, str) or not _ROUTE_ID.match(route_id):
        return {}
    compose = decision.get("first_leg_compose") if isinstance(decision.get("first_leg_compose"), dict) else {}
    proposal = decision.get("proposal") if isinstance(decision.get("proposal"), dict) else {}
    legs = proposal.get("legs") if isinstance(proposal.get("legs"), list) else []
    leg = legs[0] if legs and isinstance(legs[0], dict) else {}
    return {"route_id": route_id, **{key: str(compose.get(key) or leg.get(key) or "")[:64]
                                     for key in ("capability", "shape", "intensity", "field")}}


def facts(record, jobs=()):
    """The direction check of the framed route ``record`` (its route document), or ``None``. ``jobs``: Fleet's rows of
    that route, which name the registry whose ledger holds its gate.

    ``{"state": "open", "questions": n, "ask": <first question>}`` while the ledger holds this round's gate raised;
    ``{"state": "done", "decided": n, "on_behalf": bool, "result": str, "declined": bool, "remaining": str, "next": {...}}``
    once the ledger released it to go on."""
    try:
        found = _facts(record, jobs)
        if found is not None:
            # A string the panel's projection could not write (an unpaired surrogate) costs only this box.
            json.dumps(found, ensure_ascii=False).encode("utf-8")
        return found
    except Exception:       # a record that cannot be read never breaks the panel; the route line stays
        return None


def _facts(record, jobs):
    _utilities()
    import frame_interview as FI
    rid = record.get("route_id")
    if not isinstance(rid, str) or not _ROUTE_ID.match(rid):
        return None
    root, output = _cycle_output(record)
    if output is None:
        return None
    frame = output / "shards" / "frame"
    folder, number = _latest_round(frame)
    if folder is None:
        return None
    interview, digest = _cached(folder / "interview.json", FI.MAX_INTERVIEW_BYTES, _json_digest) or (None, "")
    if not isinstance(interview, dict) or not isinstance(interview.get("questions"), list):
        return None
    if interview.get("route_id") != rid or interview.get("round", number) != number:
        return None
    questions = [q for q in interview["questions"] if isinstance(q, dict)]
    release = _release(record, jobs)
    status = (release or {}).get("status")
    ours = status not in (None, "not-raised") and _this_round(release, folder, digest)
    if ours and status == "blocked":
        ask = questions[0].get("question") if questions else interview.get("understanding")
        return {"state": "open", "questions": len(questions), "ask": _first_sentence(ask)}
    if not (ours and status == "proceed"):
        return None                 # no ledger read, not raised, revised or stopped, or another round's gate
    answered = folder / "answers.json"
    answers = release.get("answers")
    if not isinstance(answers, dict):
        answers = _cached(answered, FI.MAX_ANSWERS_BYTES, _json)
    if not isinstance(answers, dict):
        return None
    if answers.get("route_id") not in (None, rid) or answers.get("round") not in (None, number):
        return None
    result, declined, _rule = _conclusion(interview, questions, answers)
    brief = interview.get("brief") if isinstance(interview.get("brief"), dict) else {}
    remaining = _first_sentence(brief.get("open"))
    return {"state": "done", "decided": _decided(questions, answers),
            "on_behalf": _actor(answers, release, folder, frame, root, rid, number) == "supervisor",
            "result": result, "declined": declined,
            "remaining": "" if _EMPTY_OPEN.match(remaining) else remaining,
            "next": _next_work(frame, root, record, interview, answers)}
