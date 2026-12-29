#!/usr/bin/env python3
"""The person's intent at the start of a route, kept beside it (WORKFLOW §0.4).

A route used to carry only the agent-written request (`work_request.text`). The
person's own words and the one-line goal it was cut from reached no owner or
worker unless a frame-review answer happened to sit on that same route. Two
values now travel with every route, neither of them part of its identity:

- `intent`, `why`, `scope`, `not_doing`, `done`: the agent's leading `의도:` /
  `왜:` / `범위:` / `안 할 것:` / `완료:` lines (or `Intent:` / `Why:` / `Scope:` /
  `Not doing:` / `Done:`) of the prompt file, read again from the sealed
  `work_request.text` whenever needed. With no intent line the request's first
  sentence is a marked draft. `why` is what the result is for; the agent marks
  it `(짐작)` / `(assumed)` when it is a reading and not the person's words.
- `original`: the person's words explicitly quoted in this route's task, with
  credentials masked. A recent session utterance alone cannot establish that
  it belongs to this task. The optional quotation is stored once in
  `.runtime/intent/<work key>.json` beside the route. Every leg of a framed route
  shares the frame route's record and never reads the session itself.

Every value is optional and every failure leaves only that value out: this is a
record and a carrier, never a gate or a required input.
"""
from __future__ import annotations

import json
import math
import os
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

MAX_ORIGINAL_CHARS = 600
RECORD_SCHEMA = "work_intent_original_v1"
_LABELS = {
    "intent": ("의도", "intent", "goal"),
    "why": ("왜", "이유", "목적", "why", "purpose"),
    "scope": ("범위", "scope"),
    "not_doing": ("안 할 것", "하지 않을 것", "not doing", "non-goals", "out of scope"),
    "done": ("완료", "done", "done when"),
}
_HEADER = re.compile(r"^\s*(?:[-*]\s+)?(?P<label>[^:：]{1,28})\s*[:：]\s*(?P<value>.*\S)?\s*$")
_NOT_HUMAN_PREFIXES = ("<environment_context", "<user_instructions", "<turn_aborted", "<user_shell_command")
# A bare answer to a card or question is not the request; the person's request is the prompt before it.
_APPROVAL = re.compile(
    r"^\s*(?:진행(?:해|해요|하자|해\s*줘|해\s*주세요)?|계속(?:해)?|네|예|응|ㅇㅇ|좋아(?:요)?|그래|오케이"
    r"|ok(?:ay)?|yes|y|proceed|go(?:\s+ahead)?|continue|lgtm)\s*(?:[(（](?:권장|recommended)[)）])?\s*[.!~]*\s*$",
    re.I)
_NOTICE_CONTINUATION = re.compile(
    r"\s*(?:(?:하던\s*)?(?:일|작업)(?:을|은)?\s*|작업\s*하던\s*거\s*)?"
    r"(?:이어서|재개|작업)\s*(?:해(?:요|\s*줘|\s*주세요)?|하자)\s*[.!~]*\s*"
)
# Credentials a pasted prompt may carry. URL userinfo and Bearer values are masked by
# `attempt_view.sanitize`; `sk-` keys as in `codex_parent_completion_replay._stderr_summary`;
# the token prefixes as in `tools/install/extensions.py` SECRET_PATTERNS.
_SECRETS = (
    re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----.*?(?:-----END [A-Z0-9 ]*PRIVATE KEY-----|\Z)", re.S),
    re.compile(r"\b(?:AKIA|ASIA)[A-Z0-9]{16}\b"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,255}\b"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,255}\b"),
    re.compile(r"\bglpat-[A-Za-z0-9_-]{20,255}\b"),
    re.compile(r"\bsk-[A-Za-z0-9_-]{12,}\b"),
    re.compile(r"\bxox[abposr]-[A-Za-z0-9-]{10,}\b"),
    # Common shapes the person's prompt lines can carry (the NOW timeline keeps their first lines
    # for seven days): a JWT, Google API and OAuth keys, Stripe, Hugging Face and npm tokens, a
    # Slack webhook, and an unlabeled AWS secret key (40 base64 characters with upper and lower
    # case and three digits, or a digit and a `/` or `+`; a lower-case SHA-1 or a long identifier stays).
    re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}"),
    re.compile(r"\bAIza[0-9A-Za-z_-]{35}(?![0-9A-Za-z_-])"),
    re.compile(r"\bya29\.[0-9A-Za-z_-]{20,}"),
    re.compile(r"\b[sr]k_(?:live|test)_[0-9A-Za-z]{16,}\b"),
    re.compile(r"\bhf_[A-Za-z0-9]{30,}\b"),
    re.compile(r"\bnpm_[A-Za-z0-9]{36}\b"),
    re.compile(r"https://hooks\.slack\.com/services/[A-Za-z0-9/_-]+"),
    re.compile(r"(?<![A-Za-z0-9/+=])(?=[A-Za-z0-9/+]{0,39}[A-Z])(?=[A-Za-z0-9/+]{0,39}[a-z])"
               r"(?=(?:[A-Za-z/+]*[0-9]){3}|[A-Za-z0-9]{0,39}[/+])(?=[A-Za-z/+]{0,39}[0-9])"
               r"[A-Za-z0-9/+]{40}(?![A-Za-z0-9/+=])"),
)
# ``NAME=value``/``name: value`` for a secret's usual names, also behind a prefix (``DB_PASSWORD=``,
# ``OPENAI_API_KEY=``, an Azure ``AccountKey=``, a JSON ``"secret_key": "…"``), and a Korean "비밀번호는 …"
# with an ASCII value. The prefix is bounded (up to four words of 32 characters): an open-ended
# ``(?:[A-Za-z0-9]+[_-])*`` restarts from every ``-``/``_`` and takes quadratic time on a long
# hyphenated run; a longer prefix still masks, from its last four words on.
_SECRET_ASSIGNMENT = re.compile(
    r"(?i)(?<![A-Za-z0-9])((?:[A-Za-z0-9]{1,32}[_-]){0,4}(?:api[_-]?key|secret[_-]?key|secret|token|password|passwd"
    r"|access[_-]?key|account[_-]?key|shared[_-]?access[_-]?key|private[_-]?key)[\"']?\s*[:=]\s*)[^\s,;]{6,}"
    r"|((?:비밀번호|패스워드)\s*(?:는|은|:|=)\s*)[\x21-\x7e]{4,}")


def _line(value, cap=None) -> str:
    text = " ".join(str(value or "").split())
    return text if cap is None or len(text) <= cap else text[:cap - 1].rstrip() + "…"


def _label(raw: str) -> str | None:
    key = " ".join(raw.replace("*", "").strip().lower().split())
    return next((name for name, labels in _LABELS.items() if key in labels), None)


def original_work_request(text: str) -> str:
    """Unwrap an agreed-intent-first leg before displaying or clipping its request."""
    # Leg prompts put the agreed answers first. The original request still owns
    # these display/intent fields; headings in the generated wrapper are not goals.
    if (text or "").startswith("## Agreed intent\n"):
        _, separator, original = text.partition("\n## Original work request\n\n")
        if separator and "\n## Frame briefs (read-only input)\n" in original:
            return original.rsplit("\n## Frame briefs (read-only input)\n", 1)[0].strip()
    return text or ""


# How far into a prompt file the header may start: a title or the person's
# words can precede it, but a label block buried in the body is not a header.
_HEADER_SEARCH_LINES = 40


def _label_block(lines: list[str], start: int) -> tuple[dict, int]:
    """The label lines of one block from `lines[start]`, and where its text resumes.

    Blank lines between label lines do not end the block (a header written as
    `의도:` / blank / `왜:` is still one block); the first other line does.
    The returned index is just after the block's last label line, so the text
    after the block keeps the blank lines that followed it.
    """
    found: dict = {}
    last = start - 1
    index = start
    while index < len(lines):
        raw = lines[index]
        if not raw.strip():
            index += 1
            continue
        match = _HEADER.match(raw)
        name = _label(match["label"]) if match else None
        if name is None:
            break
        last = index
        index += 1
        value = (match["value"] or "").replace("**", "").strip()
        if not value:
            continue
        if name == "not_doing":
            items = [_line(part) for part in re.split(r"\s*[;；]\s*", value) if part.strip()]
            found["not_doing"] = found.get("not_doing", []) + items
        elif name not in found:
            found[name] = _line(value)
    return found, last + 1


def _split_header(text: str) -> tuple[dict, str]:
    """The label lines of a prompt file and the text around them.

    A file that opens with its label lines keeps the reading it had. One that
    opens with a title or the person's words keeps those lines in the returned
    text, and its first label block starting within the first 40 lines is the
    header instead. With no such block the whole text is the returned text.
    """
    text = original_work_request(text)
    lines = (text or "").splitlines()
    leading = next((i for i, raw in enumerate(lines) if raw.strip()), 0)
    found, index = _label_block(lines, leading)
    if found:
        return found, "\n".join(lines[index:])
    for start, raw in enumerate(lines[:_HEADER_SEARCH_LINES]):
        if not raw.strip():
            continue
        match = _HEADER.match(raw)
        if match and _label(match["label"]) is not None:
            found, index = _label_block(lines, start)
            if found:
                return found, "\n".join(lines[:start] + lines[index:])
            break
    return {}, text or ""


def parse_header(text: str) -> dict:
    return _split_header(text)[0]


def draft(text: str) -> dict:
    """Intent fields from the prompt file alone: its header, else its first sentence."""
    found, body = _split_header(text)
    if found.get("intent"):
        return {**found, "basis": "header"}
    import frame_interview
    first = frame_interview.understanding_draft(body)
    if first:
        found = {**found, "intent": _line(first), "basis": "first-sentence"}
    return found


def redact_secrets(text: str) -> str:
    import attempt_view
    value = attempt_view.sanitize(text or "")
    for pattern in _SECRETS:
        value = pattern.sub("[redacted]", value)
    return _SECRET_ASSIGNMENT.sub(lambda match: (match.group(1) or match.group(2)) + "[redacted]", value)


# ---------------------------------------------------------------------------
# The person's words, read from the session record at the current prompt
# ---------------------------------------------------------------------------

def _human_prompt_boundary(harness: str, sid: str, cwd, environ) -> bool:
    """The current prompt boundary exists and carries no peer/runtime transfer origin."""
    import session_tidy
    seat = session_tidy.resolve_seat(harness, cwd or None, environ, sid, "")
    turn = session_tidy.read_json(session_tidy._prompt_seq_path(seat))
    return (isinstance(turn, dict) and turn.get("sid") == sid and turn.get("harness") == harness
            and type(turn.get("seq")) is int and not turn.get("request_origin"))


def _human_text(text: str) -> str:
    from fleet import refresh_title
    value = refresh_title._human_language_text(text or "")
    if not value or value.lstrip().startswith(_NOT_HUMAN_PREFIXES):
        return ""
    return value.strip()


def original_excerpt(cwd=None, environ=None) -> str:
    """The person's request at the current prompt, bounded and masked; empty whenever unsure."""
    environ = os.environ if environ is None else environ
    try:
        from session_identity import identity
        who = identity(environ)
        if not who.known or not who.session_id or who.harness not in ("claude", "codex", "opencode"):
            return ""
        if not _human_prompt_boundary(who.harness, who.session_id, cwd, environ):
            return ""
        # The shared prompt hook captures this boundary before later transcript
        # writes can move it. Older boundaries without a quote stay unknown.
        import session_tidy
        seat = session_tidy.resolve_seat(who.harness, cwd or None, environ, who.session_id, "")
        turn = session_tidy.read_json(session_tidy._prompt_seq_path(seat))
        text = turn.get("request_excerpt", "")
        if not isinstance(text, str):
            return ""
        text = redact_secrets(text).strip()
    except Exception:  # noqa: BLE001 -- the excerpt is optional; any failure leaves it out
        return ""
    if len(text) > MAX_ORIGINAL_CHARS:
        text = text[:MAX_ORIGINAL_CHARS - 1].rstrip() + "…"
    return text


def prompt_excerpt(text) -> str:
    """A bounded quote of this exact human boundary, never an earlier request."""
    text = _human_text(text) if isinstance(text, str) else ""
    if not text or _APPROVAL.fullmatch(text):
        return ""
    text = redact_secrets(text)
    return text if len(text) <= MAX_ORIGINAL_CHARS else text[:MAX_ORIGINAL_CHARS - 1].rstrip() + "…"


# ---------------------------------------------------------------------------
# The record beside the route: written once, outside the route's identity
# ---------------------------------------------------------------------------

def work_key(route) -> str | None:
    """The route whose start the person's words belong to: a leg's frame route, else itself."""
    plan = route.get("route_plan") if isinstance(route, dict) else None
    if plan is None:
        return route.get("route_id") if isinstance(route, dict) else None
    try:
        record = json.loads((Path(route["artifact_root"]) / plan["decision"]).read_text(encoding="utf-8"))
        key = record["decision"]["frame_route"]["route_id"]
    except (OSError, ValueError, KeyError, TypeError):
        return None
    return key if isinstance(key, str) and re.fullmatch(r"rt-[0-9a-f]{16}", key) else None


def record_path(route) -> Path | None:
    key = work_key(route)
    root = route.get("artifact_root") if isinstance(route, dict) else None
    if not key or not isinstance(root, str) or not re.fullmatch(r"rt-[0-9a-f]{16}", key):
        return None
    return Path(root) / ".runtime" / "intent" / f"{key}.json"


def frame_reference(route):
    """The exact frame identity/root, also for a leg with an absolute plan reference."""
    import route_plan as RP
    if RP.is_framed_route(route):
        return Path(route["artifact_root"]), route["route_id"], route["route_hash"]
    try:
        plan = route["route_plan"]
        binding = RP.read_route_plan(f"{plan['decision']}#{plan['index']}", route["artifact_root"])
        if binding["digest"] != plan["digest"]:
            return None
        decision = binding["record"]["decision"]
        return (Path(decision["first_leg_compose"]["context"]["artifact_root"]),
                decision["frame_route"]["route_id"], decision["frame_route"]["route_hash"])
    except (OSError, ValueError, KeyError, TypeError):
        return None


FRAME_CORRECTION_INPUT_BYTES = 65536
FRAME_CORRECTION_DELIVERY_BYTES = 8192


def frame_correction_view(route):
    """Retained history and bounded newest-first delivery share one admission contract.

    The writer retains full accepted inputs. Total file size is not a reason to
    silently discard them; only delivery is shortened, with explicit coverage.
    """
    ref = frame_reference(route)
    empty = {"requests": [], "total": 0, "omitted": 0, "truncated": False, "reference": ""}
    if ref is None:
        return empty
    root, rid, rhash = ref
    path = root / ".runtime/framed-decision" / (rid + ".corrections.json")
    try:
        if path.is_symlink():
            return empty
        with path.open(encoding="utf-8") as handle:
            value = json.load(handle)
        if (value.get("schema"), value.get("route_id"), value.get("route_hash")) != (
                "frame_route_input_v1", rid, rhash):
            return empty
        retained = [item for item in value["requests"] if isinstance(item, dict)
                    and isinstance(item.get("id"), str) and isinstance(item.get("text"), str)]
    except (OSError, ValueError, KeyError, TypeError):
        return empty
    items, remaining, shortened = [], FRAME_CORRECTION_DELIVERY_BYTES, False
    for item in reversed(retained):
        overhead = len(item["id"].encode("utf-8")) + 32
        if remaining <= overhead:
            break
        raw = item["text"].encode("utf-8")
        text = raw[:remaining-overhead].decode("utf-8", errors="ignore")
        shortened |= len(text.encode("utf-8")) < len(raw)
        items.append({**item, "text": text})
        remaining -= overhead + len(text.encode("utf-8"))
        if shortened:
            break
    omitted = len(retained) - len(items)
    return {"requests": items, "total": len(retained), "omitted": omitted,
            "truncated": shortened or omitted > 0, "reference": str(path)}


def frame_corrections(route):
    return frame_correction_view(route)["requests"]


def frame_correction_coverage(view):
    return {"total": view["total"], "included": len(view["requests"]), "omitted": view["omitted"],
            "truncated": view["truncated"], "reference": view["reference"]}


def frame_corrections_text(route):
    view = frame_correction_view(route)
    if not view["requests"]:
        return ""
    coverage = (f"Coverage: truncated; recent conditions first, {len(view['requests'])}/{view['total']} "
                f"entries shown ({view['omitted']} omitted; displayed text may be shortened). "
                f"Full retained history: {view['reference']}\n\n") if view["truncated"] else ""
    return ("\n## Conditions added during framing\n\n" + coverage + "\n".join(
        f"- [{item['id']}] {item['text']}" for item in view["requests"]) + "\n")


def task_quotation(text) -> str:
    """Only attributed quotations already present in the assignment.

    No semantic guessing from the latest conversation and no required format:
    unfamiliar attribution simply has no optional quote.
    """
    if not isinstance(text, str):
        return ""
    attribution = re.compile(
        r'^\s*(?:#{1,6}\s+)?(?:[-*]\s+)?(?:사용자(?:\s*원문)?|원문|user(?:\s+(?:said|quote))?|original)'
        r'(?:\s*[（(][^\n)）]{0,40}[)）])?\s*[:：]\s*(.*)$', re.I)
    quoted = re.compile(r'"([^"\n]+)"|“([^”\n]+)”|「([^」\n]+)」')
    for raw in text.splitlines():
        match = attribution.match(raw.replace('**', ''))
        if not match:
            continue
        values = [next(value for value in item if value) for item in quoted.findall(match[1])]
        if values:
            return _line(redact_secrets(" · ".join(values)), MAX_ORIGINAL_CHARS)
    return ""


def _task_quotation(route) -> str:
    if not isinstance(route, dict):
        return ""
    if route.get("route_plan"):
        reference = frame_reference(route)
        if reference is None:
            return ""
        root, rid, digest = reference
        try:
            frame = json.loads((root / ".runtime/routes" / (rid + ".json")).read_text())
            from route_identity import route_hash
            if frame.get("route_id") != rid or frame.get("route_hash") != digest or route_hash(frame) != digest:
                return ""
            route = frame
        except (OSError, ValueError, TypeError):
            return ""
    request = route.get("work_request")
    return task_quotation(request.get("text")) if isinstance(request, dict) else ""


def seal_original(route, cwd=None, environ=None) -> str:
    """Write the excerpt once for a route the person started; a leg or a repeat keeps the first."""
    if not isinstance(route, dict) or not isinstance(route.get("work_request"), dict) or route.get("route_plan"):
        return ""
    path = record_path(route)
    if path is None or path.exists():
        return ""
    original = _task_quotation(route)
    if not original:
        return ""
    body = json.dumps({"schema": RECORD_SCHEMA, "route_id": route["route_id"], "original": original,
                       "at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")},
                      ensure_ascii=False, sort_keys=True) + "\n"
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        return ""
    except OSError:
        return ""
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(body)
    return original


def read_original(route) -> str:
    path = record_path(route)
    try:
        value = json.loads(path.read_text(encoding="utf-8")) if path is not None else None
    except (OSError, ValueError):
        return ""
    text = value.get("original") if isinstance(value, dict) and value.get("schema") == RECORD_SCHEMA else ""
    # Keep old records untouched, but do not display their unbound session quote.
    return text if isinstance(text, str) and text == _task_quotation(route) else ""


def _read_intent_record(route) -> dict:
    path = record_path(route)
    if path is None:
        raise ValueError("unknown route intent record")
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        if not Path(route["artifact_root"]).is_dir():
            raise
        return {}
    if record.get("schema") != RECORD_SCHEMA or record.get("route_id") != route["route_id"]:
        raise ValueError("unbound route intent record")
    return record


def read_start_notice(route) -> dict:
    if route.get("route_plan") or route.get("capability") in {"unit", "route-frame"}:
        return {}
    try:
        notice = _read_intent_record(route).get("start_notice")
        return notice if isinstance(notice, dict) and isinstance(notice.get("intent"), str) else {}
    except (AttributeError, OSError, ValueError):
        return {}


def _prior_start_notice(who, route_id, turn_at):
    """Return the previous turn's notice cutoff and the routes composed in this turn."""
    from fleet import route_chain

    first_compose = {}
    for row in route_chain.read_tail(who.harness, who.session_id, max_bytes=None):
        if row.get("event") == "compose" and -math.inf < row.get("ts", math.nan) < math.inf:
            first_compose.setdefault(row["route_id"], row)
    if route_id not in first_compose:
        raise ValueError("compose history missing this route")
    same_turn = {rid for rid, row in first_compose.items() if row["ts"] >= turn_at}
    same_turn.add(route_id)
    for row in sorted(first_compose.values(), key=lambda item: item["ts"], reverse=True):
        if row["route_id"] in same_turn or row.get("capability") in {"unit", "route-frame"} or row.get("shape") == "direct":
            continue
        try:
            notice = _read_intent_record(row).get("start_notice")
            when = datetime.fromisoformat(notice["at"]).timestamp() if notice else 0
        except (OSError, ValueError, TypeError, KeyError, AttributeError, OverflowError):
            continue  # A past record can outlive its work folder.
        if 0 < when < turn_at:
            return when, same_turn
    return 0, same_turn


def _bare_start_approval(text):
    return _APPROVAL.fullmatch(text) or _NOTICE_CONTINUATION.fullmatch(text)


def unconfirmed_start_notice(route, started, jobs, *, writes_source, t=None):
    """Observe a fresh launch after it finishes; return one replacement line and its stop guidance."""
    import session_tidy
    from route_plan import frame_legs
    from session_identity import identity

    if (session_tidy.is_worker() or os.environ.get("AGENT_DISPATCH_ATTEMPT_ID")
            or route["capability"] in {"unit", "route-frame"} or route.get("route_plan") or frame_legs(route)
            or started.get("route_id") != route["route_id"] or started.get("owner_started") is not True):
        return "", {}
    launch = next((leg for leg in started["launches"] if leg.get("attempt_id") == started.get("owner_attempt_id")
                   and leg.get("exit_code") == 0 and "child_spawned=1" in leg["receipt"].splitlines()), None)
    who = identity()
    key = session_tidy._native_session_key(who.harness, who.session_id) if who.known else ""
    if not launch or not key:
        return "", {}

    from fleet import titles
    from human_wait_state import message_questions
    turn = session_tidy.read_json(session_tidy.state_root() / "prompt-seq" / f"{key}.json")
    if (not turn or (turn.get("harness"), turn.get("sid"), turn.get("source")) != (who.harness, who.session_id, "real")
            or not turn.get("request_excerpt") or _bare_start_approval(turn["request_excerpt"])
            or not 0 < turn["at"] <= launch["started_at"]):
        return "", {}
    prompts = [row for row in titles.read_timeline(who.session_id, harness=who.harness) if row["kind"] == "prompt"]
    if not prompts or not (prompts[-1].get("seq") == turn["seq"] and prompts[-1]["at"] == turn["at"]
                           and prompts[-1].get("said") is True and prompts[-1].get("answer") is False):
        return "", {}
    questions, state = message_questions(who.harness, who.session_id)
    if state != "ok":
        return "", {}
    proceed = {"진행", "진행(권장)", "진행 (권장)", "proceed", "proceed (recommended)"}
    approved_at = 0
    for question in questions.values():
        completion = question.get("completion") or {}
        if question.get("lifecycle") != "answered" or completion.get("answer", "").casefold() not in proceed:
            continue
        choices = {choice.casefold() for choice in question["detail"]["questions"][0]["choices"]}
        if {"수정", "중단"} <= choices or {"edit", "stop"} <= choices:
            approved_at = max(approved_at, completion["at"])
    request = (route.get("work_request") or {}).get("text")
    if turn["at"] <= approved_at or not request:
        return "", {}
    try:
        prior_notice, same_turn = _prior_start_notice(who, route["route_id"], turn["at"])
        record = _read_intent_record(route)
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return "", {}
    if "start_notice" in record:
        return "", {}
    cutoff = max(approved_at, prior_notice)

    def normalized(text):
        return re.sub(r'''[\s"“”「」'*`.,!?~…]+''', "", text)

    task = normalized(request)
    quoted = False
    for row in reversed(prompts):
        if row["at"] <= cutoff:
            break
        if row.get("said") is not True or row.get("answer") is not False:
            continue
        text = turn["request_excerpt"] if row["seq"] == turn["seq"] else row["text"]
        if _bare_start_approval(text):
            continue
        words = normalized(text)
        size = 12 if len(words) >= 17 else max(5, (7 * len(words) + 9) // 10)
        quoted = any(words[i:i + size] in task for i in range(len(words) - size + 1))
        if quoted:
            break
    if not quoted:
        from dispatch_supervision import open_route_count, registry_view
        if open_route_count(registry_view(jobs), who.session_id, excluding=same_turn) != 0:
            return "", {}

    intent = _line(redact_secrets(draft(request).get("intent", "")), 300).rstrip(".。")
    if not intent:
        return "", {}
    from capability_route_base import atomic_write
    from work_start import _close_command
    t = t or ui_translator()
    folder = started.get("worktree") or {}
    suffix = ""
    other_write_roots = any(line.startswith("execution_access_roots=") and line != "execution_access_roots=0"
                            for line in launch["receipt"].splitlines())
    if (writes_source and not other_write_roots and folder.get("cwd") == route["cwd"]
            and folder.get("state") in {"created", "reused"}):
        suffix = " " + t("route.unconfirmed.separate")
    elif writes_source and not folder:
        from owner_write_advisory import git_topology
        if git_topology(route["cwd"]) == "primary":
            suffix = " " + t("route.unconfirmed.in_place")
    line = t("route.unconfirmed.start", intent=intent, suffix=suffix)
    guidance = {"close_command": started.get("close_command") or _close_command(
                    started["route_file"], jobs, "--summary", "Stopped by the user after the start notice."),
                "stop_instruction": t("route.unconfirmed.stop")}
    if not record:
        record = {"schema": RECORD_SCHEMA, "route_id": route["route_id"], "original": _task_quotation(route),
                  "at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}
    record["start_notice"] = {"at": datetime.now(timezone.utc).isoformat(), "intent": intent}
    atomic_write(record_path(route), record)
    return line, guidance


# ---------------------------------------------------------------------------
# Readers: the compose card and the owner/worker prompt
# ---------------------------------------------------------------------------

def route_intent(route, *, original=None) -> dict:
    """What the route says the person wants: the prompt file's lines and the person's words."""
    request = route.get("work_request") if isinstance(route, dict) else None
    value = draft(request.get("text") or "") if isinstance(request, dict) else {}
    # `original` remains a compatible call parameter, never independent proof.
    words = _task_quotation(route)
    return {"original": words, **value} if words else value


# The card labels when no translator is given; the same text as in tools/i18n/messages.json.
_KO_LABELS = {
    "route.intent.line": "[의도] {intent}",
    "route.intent.drafted": " (요청 첫 문장)",
    "route.intent.why": "왜 {why}",
    "route.intent.scope": "범위 {scope}",
    "route.intent.not_doing": "안 할 것 {items}",
    "route.intent.done": "완료 {done}",
    "route.intent.original": "원문 \"{original}\"",
    "route.card.split_more": "; 외 {count}개(route·owner 지시문에 전부)",
    "route.intent.more": "; 외 {count}개(route·owner 지시문에 전부)",
    "goal.line": "목표: {end} (목표 글 {date} 고침 · {path})",
    "goal.line_premise": "목표: {end} · 전제: {premise} (목표 글 {date} 고침 · {path})",
}


def goal_line_of(route, t) -> str:
    """The one line of the goal document this route's request points at (the first one written), or ""."""
    try:
        import goal_line
        request = route.get("work_request")
        root = route.get("artifact_root")
        goals = goal_line.task_goals(original_work_request(request["text"]), root)
        return goal_line.line(goals[0], root, t) if goals else ""
    except Exception:  # noqa: BLE001 -- the line is an aid; without it the text is as before
        return ""


def card_lines(route, *, original=None, t=None) -> list[str]:
    """Up to four lines under compose's `[경로]` notice; `t` is the route card's UI-text
    translator (Korean labels without one). The person's words and the intent stay as written."""
    value = route_intent(route, original=original)
    if not any(value.get(key) for key in ("intent", "why", "original")):
        return []
    label = t or (lambda key, **fields: _KO_LABELS[key].format(**fields))
    lines = []
    if value.get("intent"):
        drafted = label("route.intent.drafted") if value.get("basis") == "first-sentence" else ""
        lines.append("  " + label("route.intent.line", intent=_line(value["intent"], 160)) + drafted)
    if value.get("why"):                                          # alone, it takes the `[의도]` line
        why = label("route.intent.why", why=_line(value["why"], 160))
        lines.append("    " + why if lines else "  " + label("route.intent.line", intent=why))
    goal = goal_line_of(route, label)
    if goal:
        lines.insert(1 if lines else 0, "    " + goal)            # right under the `[의도]` line
    extra = []
    if value.get("scope"):
        extra.append(label("route.intent.scope", scope=_line(value["scope"], 80)))
    if value.get("not_doing"):                                    # three; the rest are counted
        items, more = value["not_doing"][:3], len(value["not_doing"]) - 3
        extra.append(label("route.intent.not_doing", items="; ".join(_line(item, 80) for item in items)
                           + (label("route.intent.more", count=more) if more > 0 else "")))
    if value.get("done"):
        extra.append(label("route.intent.done", done=_line(value["done"], 100)))
    if extra:
        lines.append("    " + " · ".join(extra))
    if value.get("original"):
        lines.append("    " + label("route.intent.original", original=_line(value["original"], 120)))
    return lines


def prompt_block(route) -> str:
    """The route's intent as an owner/worker prompt section; empty when there is none."""
    value = route_intent(route)
    if not any(value.get(key) for key in ("intent", "why", "original")):
        return ""
    lines = ["Intent at the start of this work (scope reference, not a new task):"]
    if value.get("original"):
        lines.append("- Person's words (excerpt): " + json.dumps(value["original"], ensure_ascii=False))
    if value.get("intent"):
        drafted = " (drafted from the request's first sentence)" if value.get("basis") == "first-sentence" else ""
        lines.append(f"- Intent: {value['intent']}{drafted}")
    if value.get("why"):
        lines.append(f"- Why: {value['why']}")
    if value.get("scope"):
        lines.append(f"- Scope: {value['scope']}")
    for item in value.get("not_doing") or []:
        lines.append(f"- Not doing: {item}")
    if value.get("done"):
        lines.append(f"- Done when: {value['done']}")
    lines.append("Stay within this intent; the assignment below says which part is yours.")
    return "\n".join(lines) + "\n\n" + frame_corrections_text(route)


# The request block's own first words and closing line; a reader of a kept input finds the request by them.
REQUEST_PREFIX = "Work request as written, for reference: the whole task, including steps that belong to other stages "
REQUEST_END = "(End of the work request.)"


def request_block(route, node=None) -> str:
    """The sealed request exactly as written, as the owner's assignment carries it, for another worker."""
    request = route.get("work_request") if isinstance(route, dict) else None
    text = request.get("text") if isinstance(request, dict) else None
    if not isinstance(text, str) or not text.strip():
        return ""
    part = f"node `{node}`'s part" if node else "this node's part"
    return (REQUEST_PREFIX + f"or to the owner (publishing, merging, the final report). Do only {part}, as its "
            f"assignment and declared scope below give it:\n{text}" + ("" if text.endswith("\n") else "\n")
            + REQUEST_END + "\n\n" + frame_corrections_text(route))


# ---------------------------------------------------------------------------
# The owner that actually ran, named where people read when it is not the one asked for
# ---------------------------------------------------------------------------

_LIMIT_STATE = re.compile(r"^(?:usage-)?limited\((?P<detail>.*)\)$")


def requested_owner(route) -> str | None:
    """The owner harness the work asked for (`--owner` / `--pin owner=`), or None for automatic."""
    if not isinstance(route, dict):
        return None
    try:
        from route_authority import sealed_pin_harness
        pinned = sealed_pin_harness(route, worker_type="owner")
    except Exception:  # noqa: BLE001 -- an unreadable pin change falls back to the sealed request
        pinned = None
    request = route.get("work_request") if isinstance(route.get("work_request"), dict) else {}
    return pinned or request.get("owner_harness") or None


def launched_owner(launches) -> dict:
    """What the last owner launch receipt says ran; `{}` when no owner harness was selected.

    Reads the receipt lines the selector and the wrapper already print: `adapter`/`owner_harness`,
    `model`, `model_profile`, `explicit_adapter`, each `rejected.<n>=<harness>:<state>`, and the
    selector's `allocation_reason`/`allocation_reason_against` with the usage it saw
    (`capacity_raw_headroom.<h>`, else `capacity_headroom.<h>`)."""
    for launch in reversed(list(launches or [])):
        receipt = str((launch or {}).get("receipt") or "") if isinstance(launch, dict) else ""
        lines = receipt.splitlines()
        if "worker_type=owner" not in lines:
            continue
        first, last, rejected = {}, {}, {}
        for line in lines:
            key, sep, value = line.partition("=")
            if not sep:
                continue
            if key.startswith("rejected."):
                harness, _, state = value.partition(":")
                rejected.setdefault(harness, state)
            first.setdefault(key, value)
            last[key] = value
        harness = last.get("owner_harness") or last.get("adapter")
        if not harness or harness == "-":
            return {}
        found = {"harness": harness, "rejected": rejected}
        for key, name in (("model", "model"), ("model_profile", "profile"), ("selection_source", "source")):
            if last.get(key) not in (None, "", "-"):
                found[name] = last[key]
        if first.get("explicit_adapter") not in (None, "", "none"):
            found["requested"] = first["explicit_adapter"]
        if "allocation_reason" in first:
            found["reason"] = first["allocation_reason"]
            if first.get("allocation_reason_against"):
                found["against"] = [name for name in first["allocation_reason_against"].split(",") if name]
            if first.get("allocation_reason_reset_hours"):
                from dispatch_allocation import parse_reset_hours
                found["reset_hours"] = parse_reset_hours(first["allocation_reason_reset_hours"])
            usage = {}
            for name in _HARNESSES:
                value = first.get(f"capacity_raw_headroom.{name}", first.get(f"capacity_headroom.{name}"))
                try:
                    usage[name] = None if value in (None, "", "unknown") else float(value)
                except ValueError:
                    usage[name] = None
            found["usage"] = usage
        return found
    return {}


def _local_reset(detail, tz=None) -> str | None:
    try:
        stamp = datetime.fromisoformat(str(detail).replace("Z", "+00:00"))
    except ValueError:
        return None
    if stamp.tzinfo is None:
        return None
    return stamp.astimezone(tz).strftime("%m-%d %H:%M")


def _owner_words(harness, model, profile, sealed_profile, t) -> str:
    words = " ".join(part for part in (harness, model) if part)
    if profile and sealed_profile and profile != sealed_profile:
        return words + "(" + t("owner.tier_changed", sealed=sealed_profile, actual=profile) + ")"
    return words + (f"({profile})" if profile else "")


def owner_change_line(route, launches, *, t=None, tz=None) -> str | None:
    """`[경로]`'s one line when the owner that started is not the harness the work asked for.

    None when nothing was asked for, nothing started, or the asked-for harness started."""
    actual = launched_owner(launches)
    requested = actual.get("requested") or requested_owner(route)
    if not actual or not requested or actual["harness"] == requested:
        return None
    t = t or ui_translator()
    state = (actual.get("rejected") or {}).get(requested)
    match = _LIMIT_STATE.match(state or "")
    if match:
        detail = match.group("detail")
        when = _local_reset(detail, tz)
        reason = (t("owner.reason.limited_reset", harness=requested, when=when) if when
                  else t("owner.reason.model_unavailable", harness=requested)
                  if detail.startswith("provider-model-unavailable") else t("owner.reason.limited", harness=requested))
    elif state:
        reason = t("owner.reason.state", harness=requested, state=state)
    else:
        reason = t("owner.reason.selected", source=actual.get("source") or "-")
    words = _owner_words(actual["harness"], actual.get("model"), actual.get("profile"),
                         route.get("owner_model_profile") if isinstance(route, dict) else None, t)
    return t("owner.changed", requested=requested, actual=words, reason=reason)


def owner_summary_line(route, owner, *, t=None) -> str | None:
    """The completion summary's one line naming the owner that ran when it differs from the request.

    `owner` is the owner attempt's registry metadata (`harness`, `resolved_model`/`model`,
    `model_profile`); None or the requested harness adds no line."""
    if not isinstance(owner, dict):
        return None
    harness = owner.get("harness") or owner.get("owner_harness")
    requested = requested_owner(route)
    if not harness or not requested or harness == requested:
        return None
    t = t or ui_translator()
    words = _owner_words(harness, owner.get("resolved_model") or owner.get("model"), owner.get("model_profile"),
                         route.get("owner_model_profile"), t)
    return t("completion.owner_changed", actual=words, requested=requested)


# ---------------------------------------------------------------------------
# `[경로]`: the harness setup, shown only where it is unclear (WORKFLOW §0.4)
# ---------------------------------------------------------------------------

_HARNESSES = ("claude", "codex", "opencode")
# Two gauges this close (in points of usage left) say nothing about which harness is better now:
# a named harness within it shows no line, so a tie broken by order never asks to drop a choice.
NEAR_EQUAL_USAGE_POINTS = 10


def harness_choice_lines(route, *, t=None, scores=None, launches=None, enabled=None, counts=None) -> list[str]:
    """`[경로]` lines for the two unclear harness setups, and nothing else:

    (a) a harness the person named (`--owner`, `--pin owner|frame|worker|review=`) that automatic
        allocation would not pick now, when that pick is outside the usage gate and has at least
        `NEAR_EQUAL_USAGE_POINTS` more usage left;
    (b) a single review leg whose usage-first harness would judge with its producer's model, so
        it would run one profile down there (`model_profile.review_model_choice`), when another
        harness outside the usage gate keeps the tier on another model.

    and (c) the owner automatic allocation places when none is named: which harness and why, as
        the selection itself said (`harness-capacity.choose`), "(planned)" until the start's
        owner receipt names the harness that ran (`_automatic_owner_line`).

    Only harnesses the user enabled are candidates. Gauges are read from what is already cached
    (`harness-capacity.cached_scores`); a gauge that is unknown leaves (a)'s line out. Never
    raises and never asks: the session folds a line into the §0.4 card, and its answer goes back
    through the existing flags."""
    try:
        return _harness_choice_lines(route, t or ui_translator(), scores, launches, enabled, counts)
    except Exception:  # noqa: BLE001 -- a notice line never stops or changes the route
        return []


def _capacity():
    from dispatch_capacity_evidence import _capacity_reader
    return _capacity_reader()


def _enabled_harnesses():
    import importlib.util
    spec = importlib.util.spec_from_file_location("work_intent_dispatch_defaults", HERE / "dispatch-defaults.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return tuple(module.current_enabled_harnesses())


def _automatic_order(route, policy, depth, scores, *, enabled, profile=None,
                     owner_like=False) -> list[tuple[str, str]]:
    """`(band, harness)` in the order automatic allocation would take now for a launch under
    ``policy`` at ``depth``, over the enabled harnesses only, from the given gauges and no recent
    attempts; [] when it cannot be told."""
    choice = automatic_choice(route, policy, depth, scores, enabled=enabled, profile=profile,
                               owner_like=owner_like)
    return choice[1] if choice else []


def automatic_choice(route, policy, depth, scores, *, enabled, profile=None, owner_like=False, counts=None):
    """`(choice, order)`: the shared selection (`harness-capacity.choose`, with its reason) and the
    `(band, harness)` order automatic allocation would take now, over the enabled harnesses, from
    the given gauges and `counts` recent attempts; None when it cannot be told. Without `counts`
    the order assumes none and the choice carries no reason: what decided cannot be told."""
    allocation = route.get("dispatch_allocation")
    if (not isinstance(allocation, dict) or allocation.get("strategy") not in ("capacity-aware", "balanced")
            or not isinstance(policy, dict)):
        return None
    from dispatch_allocation import allocation_for_profile, effective_harness_weights, light_reason
    capacity = _capacity()
    policy = {**policy, **{band: [name for name in policy.get(band) or () if name in enabled]
                           for band in ("primary", "relief", "last_resort")}}
    applied = allocation_for_profile(allocation, profile) if profile else allocation
    gate = applied.get("usage_gate_used_percent", 90)
    states = dict.fromkeys(_HARNESSES, "available")
    recent = counts if counts is not None else dict.fromkeys(_HARNESSES, 0)
    choice = capacity.choose(
        policy, states, recent, applied.get("harness_order") or list(_HARNESSES), scores,
        strategy=applied["strategy"], usage_gate_used_percent=gate,
        preferred=capacity.preferred_for_depth(applied, depth),
        affinity_weight=applied.get("depth_affinity_weight", 0.5),
        headroom_exponent=applied.get("usage_headroom_exponent", 1),
        harness_weights=effective_harness_weights(applied),
        preference_order=applied.get("owner_order") if owner_like else None,
        preferred_for="owner" if depth == 1 else "worker")
    band_order = ("relief", "primary", "last_resort") if choice.promote else ("primary", "relief", "last_resort")
    order = list(capacity.ordered_candidates(choice.ranks, band_order, scores, strategy=applied["strategy"],
                                             usage_gate_used_percent=gate))
    reason = None
    if counts is not None:
        # Light work leaves out the set shares: whether that decided is the same selection with them.
        reason = light_reason(choice.reason, allocation, profile, lambda full: capacity.select(
            policy, states, recent, full.get("harness_order") or list(_HARNESSES), scores,
            strategy=full["strategy"], usage_gate_used_percent=full.get("usage_gate_used_percent", 90),
            preferred=capacity.preferred_for_depth(full, depth),
            affinity_weight=full.get("depth_affinity_weight", 0.5),
            headroom_exponent=full.get("usage_headroom_exponent", 1),
            harness_weights=effective_harness_weights(full),
            preference_order=full.get("owner_order") if owner_like else None)[0])
    return (type(choice)(choice.name, choice.band, choice.ranks, choice.promote, reason), order)


def _recent_counts(route, profile):
    """The registry's recent attempts the owner selection reads (`dispatch_allocation.attempt_counts`),
    or None when the registry cannot be read. The rows this process already read
    (`dispatch_registry_cache.held_registry_view`) are used when there are any; otherwise this
    is the one read of the registry a card without a start makes."""
    try:
        from dispatch_allocation import allocation_for_profile, attempt_counts
        from dispatch_contract import resolve_agent_home, resolve_dispatch_state_root
        allocation = allocation_for_profile(route["dispatch_allocation"], profile)
        jobs = resolve_dispatch_state_root(resolve_agent_home(), None) / "jobs.log"
        lines = None
        try:
            import dispatch_registry_cache
            held = dispatch_registry_cache.held_registry_view(jobs)
            if held is not None and not held.completeness_reason:
                lines = held.lines()
        except Exception:  # noqa: BLE001 -- without the held rows the registry is read as before
            lines = None
        if lines is None and jobs.exists():
            try:
                lines = jobs.read_text(encoding="utf-8", errors="replace").splitlines()
            except OSError:
                return None  # a registry that is there but unread is not "no recent attempts"
        return attempt_counts(jobs, window=int(allocation["window"]), allocation=allocation, profile=profile,
                              lines=lines)
    except Exception:  # noqa: BLE001 -- a notice line never stops the route
        return None


def _automatic_owner_line(route, t, scores, launches, enabled, counts) -> str | None:
    """`하네스: owner <harness> · <why> — 남은 사용량 …` for an owner automatic allocation places.

    After the start, the owner receipt's own reason (the harness that ran, and why the selector
    chose it, after any limit recheck); before it, the selection on today's gauges and recent
    attempts, marked as planned. None for a named owner (its own line above), a route with no
    launched owner, or when nothing can be told."""
    if requested_owner(route) or route.get("capability") == "unit" or route.get("owner_dispatch_depth") == 0:
        return None
    from dispatch_allocation import automatic_line, parse_reason_value
    launched = launched_owner(launches)
    if launched.get("harness"):
        if launched.get("source") in ("explicit", "route-pin") or "reason" not in launched:
            return None
        harness, against = launched["harness"], list(launched.get("against") or ())
        reason = parse_reason_value(launched["reason"]) or {"codes": []}
        reason["facts"] = {"against": against, "reset_hours": launched.get("reset_hours") or {},
                           "usage": {name: (launched.get("usage") or {}).get(name) for name in [harness, *against]}}
        return automatic_line("owner", harness, reason, t)
    profile = route.get("owner_model_profile")
    if counts is None:
        counts = _recent_counts(route, profile)
    choice = automatic_choice(route, route.get("owner_harness_policy"), 1, scores, enabled=enabled,
                               profile=profile, owner_like=True, counts=counts)
    if not choice or not choice[0].name:
        return None
    reason = choice[0].reason
    if reason is None:  # what decided cannot be told: the harness and its usage, no reason
        reason = {"codes": [], "facts": {"usage": {choice[0].name: _capacity().raw_headroom(scores, choice[0].name)}}}
    return automatic_line("owner", choice[0].name, reason, t, planned=True)


def _target_policy(route, target):
    """The sealed harness policy automatic allocation reads for a pin target, or None."""
    if target == "owner":
        return route.get("owner_harness_policy")
    for node in route.get("nodes") or ():
        if not isinstance(node, dict) or not isinstance(node.get("harness_policy"), dict):
            continue
        review = node.get("kind") == "review-worker" or node.get("worker_type") == "review"
        frame = node.get("worker_type") == "frame" or node.get("kind") == "frame"
        if ((target == "review" and review) or (target == "frame" and frame)
                or (target == "worker" and node.get("dispatch_depth") == 2 and not review and not frame)):
            return node["harness_policy"]
    return None


def _usage_words(names, scores) -> str:
    capacity = _capacity()
    return " · ".join(f"{name} {round(float(capacity.raw_headroom(scores, name)))}%"
                      for name in dict.fromkeys(names))


def _harness_choice_lines(route, t, scores, launches, enabled, counts=None) -> list[str]:
    if not isinstance(route, dict) or not isinstance(route.get("dispatch_allocation"), dict):
        return []
    from route_authority import selection_pin_rows
    capacity = _capacity()
    scores = capacity.cached_scores() if scores is None else scores
    enabled = tuple(_enabled_harnesses() if enabled is None else enabled)
    gate = route["dispatch_allocation"].get("usage_gate_used_percent", 90)
    left = lambda name: capacity.raw_headroom(scores, name)
    open_ = lambda name: (name in enabled and left(name) is not None
                          and not capacity.is_gated(scores, name, usage_gate_used_percent=gate))
    pins = selection_pin_rows(route)
    named = {"owner": requested_owner(route),
             **{target: (pins.get(target) or {}).get("harness") for target in ("frame", "worker", "review")}}
    lines = []
    try:
        automatic = _automatic_owner_line(route, t, scores, launches, enabled, counts)
    except Exception:  # noqa: BLE001 -- the reason line never takes the other lines with it
        automatic = None
    if automatic:
        lines.append(automatic)
    for target, harness in named.items():
        if not harness or left(harness) is None:
            continue
        order = _automatic_order(route, _target_policy(route, target), 1 if target in ("owner", "frame") else 2,
                                 scores, enabled=enabled, owner_like=target in ("owner", "frame"))
        automatic = order[0][1] if order else None
        if (automatic and automatic != harness and open_(automatic)
                and float(left(automatic)) - float(left(harness)) >= NEAR_EQUAL_USAGE_POINTS):
            lines.append(t("route.card.harness_choice", target=target, named=harness, automatic=automatic,
                           usage=_usage_words([harness, automatic], scores)))
    if not (pins.get("review") or pins.get("worker")):  # a person-placed review is not an automatic one
        lines += _review_model_lines(route, t, scores, named.get("owner"), launched_owner(launches),
                                     enabled=enabled, open_=open_)
    return lines


def _review_model_lines(route, t, scores, owner_named, owner_launched, *, enabled, open_) -> list[str]:
    """(b): a single review leg that would run one profile down because its usage-first harness
    would judge with its producer's model, shown only when another open harness keeps the tier on
    another model (the choice `--pin review=` makes, for every review node of the route). A pair's
    legs are placed together by the batch and are left out here."""
    from model_config import resolve_config
    from model_profile import resolve_profile_values, review_model_choice, review_producer_nodes, same_model
    capacity = _capacity()
    gate = route["dispatch_allocation"].get("usage_gate_used_percent", 90)
    gated = lambda name: capacity.is_gated(scores, name, usage_gate_used_percent=gate)
    configs: dict = {}

    def config_for(harness):
        if harness not in configs:
            configs[harness] = resolve_config(harness)[0]
        return configs[harness]

    def model_of(harness, profile):
        try:
            return resolve_profile_values(harness, config_for(harness), str(profile))["model"]
        except (ValueError, OSError):
            return None

    nodes = {node.get("id"): node for node in route.get("nodes") or () if isinstance(node, dict)}
    owner_order = None
    lines = []
    for node in nodes.values():
        if (node.get("kind") != "review-worker" or node.get("dispatch_depth") != 2
                or node.get("parallel_group") or node.get("replica_group")):
            continue
        producers = []
        for producer_id in review_producer_nodes(route, node):
            producer = nodes.get(producer_id) or {}
            if producer.get("worker_type") == "owner":
                if owner_launched.get("model"):
                    producers.append((producer_id, owner_launched["model"]))
                    continue
                if owner_order is None:
                    owner_order = _automatic_order(route, route.get("owner_harness_policy"), 1, scores,
                                                   enabled=enabled, owner_like=True)
                harness = owner_launched.get("harness") or owner_named or (owner_order[0][1] if owner_order else None)
                profile = route.get("owner_model_profile")
            else:
                order = _automatic_order(route, producer.get("harness_policy"), 2, scores, enabled=enabled,
                                         profile=producer.get("model_profile"))
                harness, profile = (order[0][1] if order else None), producer.get("model_profile")
            model = model_of(harness, profile) if harness and profile else None
            if model:
                producers.append((producer_id, model))
        if not producers:
            continue
        order = _automatic_order(route, node.get("harness_policy"), 2, scores, enabled=enabled,
                                 profile=node.get("model_profile"))
        if not order or capacity.raw_headroom(scores, order[0][1]) is None:
            continue
        head_band, head = order[0]
        models = [model for _producer, model in producers]
        choice = review_model_choice(
            [name for _band, name in order], node.get("model_profile"), models, config_for=config_for,
            movable=lambda name: gated(name) <= gated(head) and (head_band, name) in order)
        if not choice or choice["status"] != "rotated" or choice["harness"] != head:
            continue
        keep = next((name for _band, name in order[1:] if open_(name)
                     and model_of(name, node.get("model_profile")) is not None
                     and not same_model(model_of(name, node.get("model_profile")), models)), None)
        if not keep:
            continue  # no harness keeps the tier: nothing to choose, so no line
        lines.append(t(
            "route.card.review_model", node=node.get("id"), harness=head,
            producer=",".join(dict.fromkeys(producer for producer, _model in producers)),
            model=model_of(head, node.get("model_profile")) or "-", rotated=choice["model"],
            profile=choice["profile"],
            keep=t("route.card.review_model_keep", harness=keep, model=model_of(keep, node.get("model_profile"))),
            usage=_usage_words([head, keep], scores)))
    return lines


# ---------------------------------------------------------------------------
# The end: one mechanical completion summary, sealed with the owner envelope
# ---------------------------------------------------------------------------

SUMMARY_NAME = "completion-summary.md"
MAX_FIELD_CHARS = 320
# The checks and the remaining work as the route parent re-reads them on every later request:
# enough to decide the next step, the report holds the rest (its path is the last line).
MAX_CHECKS_CHARS = 160
MAX_REMAINING_CHARS = 140
MAX_SUMMARY_CHARS = 1600
_SECTION = re.compile(r"^#{1,6}\s+(?P<title>.+?)\s*$")
_BOLD_FIELD = re.compile(r"^\s*\*\*(?P<title>[^*]+?)\*\*[:：]?\s*(?P<value>.*)$")
_NUMBER = re.compile(r"^(?P<num>\d+(?:\.\d+)?)[.)]?\s")
# (field, sections of the code-report template by number, words of any other heading). The numbers
# hold only for a code report (`code-report` writes `## 1. Change Overview` … `## 6. Follow-Ups`);
# other documents number their own sections, so their headings are read by words only.
_SECTION_FIELDS = (
    # A review's blocking findings (`## 병합을 막는 것`, `## Blocking findings`) are what its reader must still deal with.
    ("remaining", ("5",), ("미검증", "실패", "건너뛴", "건너뜀", "남은", "해결하지", "필수", "unverified", "failed",
                           "skipped", "remaining", "unresolved", "막는 지적", "막는 것", "막는 문제", "병합을 막는", "blocking",
                           "blockers")),
    # Limits, residual risks and follow-ups are shown with the rest, but only a failed/skipped,
    # unverified or remaining-work heading (and the checks) can say that something failed.
    ("limits", (), ("한계", "limitation", "limits", "open risk")),
    # "하지 않은 것" lists what the work left to others on purpose (install, merge): follow-ups.
    ("follow_up", ("6",), ("후속", "하지", "follow-up", "follow up", "follow-ups", "not done")),
    # Only a heading that says checks were run ("실행한 것" too, in `_section_field`). "근거" / "evidence"
    # names what a conclusion rests on -- a file list, a path alias, a description -- so its lines are
    # neither the checks nor a place a failure word is read from.
    ("verified", ("4",), ("검증", "시험", "검사", "명령", "qa", "verification", "validation", "checks", "tests",
                          "testing")),
    ("changed", ("1",), ("변경 개요", "변경 사항", "변경 내용", "수정 사항", "수정 내용", "변경 파일", "바뀐 것", "고친 것", "고친 행동", "사용자용",
                         "change overview", "changes", "what changed")),
)
# A review's blocking-findings headings. Only these get the two readings below: a heading that
# itself says there is nothing opens no section, and a line in one that says "none" is none (the
# section's own words, so no other heading's lines change). When in doubt a finding stays open:
# calling an existing blocker absent is worse than listing one that is not.
_BLOCKING_WORDS = ("막는 지적", "막는 것", "막는 문제", "병합을 막는", "blocking", "blockers")
_NO_BLOCKING_HEADING = re.compile(r"(?:없음|없다|없습니다)\s*[.。]?\s*$|^(?:no|zero)\b"
                                  r"|[:：]\s*(?:none|없음)\s*[.。]?\s*$", re.I)
_NONE_MARKER = re.compile(r"(?:없음|해당 없음|없습니다|none|n/a|not applicable)", re.I)
_CONTRAST = re.compile(r"\b(?:but|however|yet|although|except)\b|다만|그러나|하지만|그렇지만|그런데", re.I)
# A heading that says "none" but turns ("## No blocking issues, but …") opens its section: what follows is a finding.
_HEAD_CONTRAST = re.compile(r"\b(?:but|however)\b|다만|그러나|하지만", re.I)
_PAREN_NOTE = re.compile(r"[(（][^.,，。;；()（）]*[)）]")


def _says_none(text: str) -> bool:
    """A blocking-section line that only says there is nothing: the none marker alone, or followed by a
    plain parenthetical note, or (Korean marker) by one closing sentence. A word, hyphen, colon, comma or
    dash right after the marker ("None of the callers…", "None-check is missing…", "N/A values crash…") is
    a finding, and so is anything that turns with "but"/"however"/"다만" after the marker."""
    text = text.strip()
    marker = _NONE_MARKER.match(text)
    if not marker:
        return False
    rest = text[marker.end():].strip()
    if _CONTRAST.search(rest):
        return False
    if not rest or _PAREN_NOTE.fullmatch(rest):
        return True
    if rest[0] in ".。":
        after = rest[1:].strip()
        korean = marker.group(0)[0] in "없해"
        return not after or (korean and not re.search(r"[.。]\s*\S", after))
    return False


def _blocking_heading(title: str) -> str | None:
    """The heading's words when it names the review's blocking findings (`막는 지적`, `Blocking findings`)."""
    number = _NUMBER.match(title)
    lowered = (title[number.end():] if number else title).lower()
    leading = re.sub(r"^(?:(?:주요|직접|실행한|수행한|관련|최종|추가|알려진|known|executed|performed|focused|relevant)\s+)+", "", lowered)
    if any(leading.startswith(word) and _has_word(leading, word) for word in _BLOCKING_WORDS):
        return lowered
    if (re.match(r"(?:no|zero)\b", lowered) and _HEAD_CONTRAST.search(lowered)
            and any(_has_word(lowered, word) for word in _BLOCKING_WORDS)):
        return lowered   # "No blocking issues, but …": a heading that says none and turns is a blocking section
    return None


_FAILURE_HEADINGS = ("미검증", "실패", "건너뛴", "건너뜀", "해결하지", "unverified", "failed", "skipped",
                     "unresolved")
# The report's own first line when it states the verdict (`최종 판정: …`, `Final verdict: …`).
_VERDICT_LINE = re.compile(r"^\s*(?:[-*]\s+)?\**\s*(?:최종\s*판정|판정|결론|(?:final\s+)?verdict)\s*\**\s*[:：]\s*\**\s*"
                           r"(?P<verdict>.+?)\s*$", re.I)
# A line naming the publication: a PR link or number with its head, CI or mergeability.
_PUBLICATION_LINE = re.compile(r"pull/(?P<url>\d+)|\bPR\s*#\s*(?P<number>\d+)", re.I)
# The PR a verdict line names: `PR #1637`, `PR 1637` or a `pull/1637` link; a bare `#1637`
# only when it is the line's one `#number` and the report names that PR elsewhere (a
# finding's `#1` is not a PR).
_VERDICT_PR = re.compile(r"pull/(\d+)|\bPR\s*#?\s*(\d+)", re.I)
_BARE_NUMBER = re.compile(r"(?<![\w&])#(\d+)\b")
_PUBLICATION_WORDS = re.compile(r"\bhead\b|\bCI\b|mergeable|\bsha\b", re.I)
_PUBLICATION_FIELDS = (
    re.compile(r"\bhead\W{0,3}(?P<value>[0-9a-f]{7,40})\b", re.I),
    re.compile(r"\bCI\W{0,3}(?P<value>\d+\s*/\s*\d+(?:\s*[가-힣A-Za-z]+)?|[A-Za-z가-힣]+)", re.I),
    re.compile(r"(?P<value>\b(?:MERGEABLE|CONFLICTING|UNKNOWN)\b|병합\s*가능)"),
)
_PR_URL = re.compile(r"https://github\.com/[\w.-]+/[\w.-]+/pull/\d+")
_CARRIER_MARKERS = ("HEARTING_RECEIPT_V1", "AGENT_HARNESS_COMPLETION_V1")
_UNRUN_WORDS = (r"not (?:re[- ]?)?run|not exercised|unverified|미실행|미확인|미검증|중단|돌리지 않|실행하지 않|재실행 안"
                r"|돌리지 못|실행하지 못|못 돌|실행 못|could not (?:be )?run|couldn['’]t (?:be )?run|unable to run")
_UNRUN_CHECK = re.compile(
    r"(?:\b(?:test|tests|suite|CI|live)\b|시험|검사|검증|실기).{0,160}(?:" + _UNRUN_WORDS + ")", re.I)
# The verification section's not-run wording is _UNRUN_CHECK's alone to move; a line it left
# in place ("통과해서 다시 실행하지 않았다") is not read again as a failure.
_UNRUN_WORD = re.compile(_UNRUN_WORDS, re.I)


def _ui_text():
    import importlib.util
    path = Path(__file__).resolve().parents[1] / "tools" / "i18n" / "ui_text.py"
    spec = importlib.util.spec_from_file_location("ui_text", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def ui_translator():
    """The shared UI-text translator (English by default, Korean when declared)."""
    return _ui_text().translator()


def summary_heads() -> tuple[str, ...]:
    """The summary's first words in every catalog language; the writer chose the language."""
    module = _ui_text()
    return tuple(module.text("completion.head", lang) for lang in module.LANGUAGES)


def _has_word(title: str, word: str) -> bool:
    return re.search(r"(?<![a-z0-9가-힣])" + re.escape(word)
                     + r"(?=$|[^a-z0-9가-힣]|[과와](?:\s|$))", title) is not None


# A heading that names what the work left ("재지 못한 것", "정리 · 남은 것", "Left unfixed / not verified"),
# wherever in the title the phrase stands. It must close a part of the title: a sentence that only holds the
# word ("등록부에서 하나도 못 지우던 문제") tells a story and names nothing left.
_LEFT_PHRASE = re.compile(
    r"(?<![가-힣])(?:"
    r"(?:못\s?\S+(?:\s\S+)?|\S+지\s*못한|(?:확인|검증|입증|실행|재현|해결|고치|돌리|재|하|지키|끝내|닫히)\S*\s*않(?:은|고\s*(?:둔|남긴))"
    r"|안\s?(?:한|돌린)|모르는|불확실한)\s*(?:것|일|점|곳|칸|길|화면|경우|범위|문장|판단|확인|검증|시험)"
    r"|(?:남은|남는|남긴)\s*(?:\S+\s)?(?:것|일|점|틈|구석|경우|위험|한계|확인|검증|시험|검토|범위|조각|길|둘|셋|불확실함|판단\S*|제한|문제|이견|질문|항목|알림|의무)|받는\s*위험"
    r"|(?:넘긴|넘기는|넘길|넘겨\s?(?:둔|준))\s*(?:\S+\s)?(?:것|일|확인|검증|검사|항목|목록)"
    r"|(?:검증|확인|감독|부모)\s*인계|인계\s*(?:항목|사항)"
    r"|미(?:확인|검증|실행|해결|완료|결|측정|관측)(?:\s*(?:것|항목|목록|범위|사항))?|(?:\S+지\s*|(?:확인|실행|증명|검증)\s*)못\s*함"
    r"|(?:\S+\s*)?한계|(?:알려진|발견한|새로\s*생긴)\s*(?:문제|결함|예외|경합)|경고|주의(?:\s*사항)?"
    r")(?=\s*(?:$|[·/,、;:()（）\[\]—–+&.]|-\s)|[과와]\s|\s+(?:및|and|or)\s)"
    r"|미해소|\b[1-9]\d*\s*fail(?:ed|ures?|s)?\b|^(?:남음|실패하거나)(?![가-힣])|^open(?=\s*(?:$|[/·,(]))"
    r"|\b(?:(?<!no )(?<!\d )issues|limits?|limitations?|handed[- ]?over|caveats?|warnings?|unfixed|unverified|unresolved"
    r"|not\s+(?:yet\s+)?(?:fixed|measured|verified|resolved|done|doing|run|tested|covered)"
    r"|open\s+(?:items?|questions?|points?|problems?|risks?))\b", re.I)
# A line of such a section that itself says something is left. A section often opens with what was checked or
# cleaned up ("확인한 검사와 한계", "정리 · 남은 것"), so these lines go first; none is dropped.
_LEFT_LINE = re.compile(
    r"못\s?[가-힣]|(?:확인|검증|실행|재현|측정|시험|해결|고치|돌리|재|보|하)\S*지(?:는|도)?\s*않|미(?:확인|검증|실행|해결|완료|측정|해소|관측)"
    r"|남(?:는다|습니다|았|아|겨|긴|는|은(?!\s*(?:\S+\s)?프로세스))|한계|모르|모릅|모름|알 수 없|불확실|열림|넘[기긴겨]|해야|필요[하합]"
    r"|실패|handed[- ]?over|\bnot\b|\bun(?:verified|resolved|known|tested|fixed)\b|\bfail|\bremain|\bpending\b|\blimit", re.I)
_QUOTED = re.compile(r"`[^`]*`|「[^」]*」")   # code and quotations in a title are what it talks about
_TITLE_LEAD = re.compile(r"^\W*(?:\d+(?:[.-]\d+)*[.)]?|\([0-9가-힣a-z]\))?\s*")


def _names_left_work(title: str) -> bool:
    """Whether a heading no field claims still names something left undone, unknown or handed over. Its lines are
    shown as the report wrote them and never judged, so the result line reads the same with or without them."""
    if re.match(r"\W*[🔴🟡🟢📋]|\W*`[^`]*[/:][^`]*`", title):
        return False   # a review's own list or one finding of it: its verdict speaks for these
    plain = _TITLE_LEAD.sub("", _QUOTED.sub(" x ", title[:400].replace("**", "")))   # a title, not a pasted blob
    return not _NO_BLOCKING_HEADING.search(plain.lower()) and bool(_LEFT_PHRASE.search(plain))


def _section_field(title: str, *, numbered: bool) -> str | None:
    return _judged_field(title) or ("undone" if _names_left_work(title) else None)


def _judged_field(title: str) -> str | None:
    number = _NUMBER.match(title)
    lowered = (title[number.end():] if number else title).lower()
    # A finding or historical narrative can mention checks without being the
    # report's checks section. Only a heading that names the field qualifies.
    if re.match(r"(?:실행한|돌린|수행한)\s*것(?:$|[\s(·:—-])", lowered):
        return "verified"
    leading = re.sub(r"^(?:(?:주요|직접|실행한|수행한|관련|최종|추가|알려진|known|executed|performed|focused|relevant)\s+)+", "", lowered)
    blocking = _blocking_heading(title)
    if not blocking and not any(leading.startswith(word) and _has_word(leading, word)
                                for _field, _numbers, words in _SECTION_FIELDS for word in words):
        return None
    if blocking and _NO_BLOCKING_HEADING.search(blocking) and not _HEAD_CONTRAST.search(blocking):
        return None
    matches = [field for field, _numbers, words in _SECTION_FIELDS
               if any(_has_word(lowered, word) for word in words)]
    if matches and set(matches) <= {"remaining", "limits", "follow_up"}:
        # "미검증·한계", "남은 위험", "남은 것·후속": a failure heading word wins, then a limit or risk.
        if any(_has_word(lowered, word) for word in _FAILURE_HEADINGS):
            return "remaining"
        if "limits" in matches or re.search(r"위험|\brisks?\b", lowered):
            return "limits"
        return "remaining" if "remaining" in matches else "follow_up"
    return matches[0] if len(matches) == 1 else None


def report_sections(text: str, *, numbered: bool = False) -> dict[str, list[str]]:
    """The report's own lines under its overview, verification and remaining-work headings.

    `numbered` is accepted for older callers, but ordinals never decide meaning.
    Mixed/unknown headings and code fences cannot populate a guessed field."""
    sections: dict[str, list[str]] = {}
    current = None
    blocking = False   # the open section is the review's blocking findings
    titled = False     # the report's own title came: a `# ` before any other heading
    fence = None
    for raw in (text or "").splitlines():
        if raw.lstrip().startswith(('```', '~~~')):
            marker = raw.lstrip()[:3]
            fence = None if fence == marker else marker if fence is None else fence
            continue
        if fence:
            continue
        match = _SECTION.match(raw)
        if match:
            current = _section_field(match["title"].strip(), numbered=numbered)
            if current == "undone" and not titled and raw.startswith("# "):
                current = None   # what the whole report is about, not a list of what it left
            titled = True
            blocking = current == "remaining" and bool(_blocking_heading(match["title"].strip()))
            continue
        bold = _BOLD_FIELD.match(raw)
        if bold:
            label = bold["title"].strip().rstrip(":：")
            field = _section_field(label, numbered=numbered)
        if bold and (field or current != "undone"):   # else: a bold lead is one more line of that section
            current = field
            blocking = current == "remaining" and bool(_blocking_heading(label))
            value = bold["value"].strip()
            if current and value and not (blocking and _says_none(value)):
                sections.setdefault(current, []).append(value)
            continue
        line = re.sub(r"^\s*(?:[-*+]|\d+[.)])\s+", "", raw).strip()
        if line.startswith("|"):
            cells = [cell.strip() for cell in line.strip("|").split("|")]
            normalized_cells = [re.sub(r"[*:]", "", cell).strip().casefold() for cell in cells]
            if len(normalized_cells) >= 2 and normalized_cells[:2] in (["검사", "결과"], ["check", "result"], ["item", "result"]):
                continue
            # Only a two-cell `| label | value |` row is a field; a wider table's first cell is a row
            # name, and its other cells are data (`| 시험·점검 | 12% | 6% |` is not the checks).
            label = re.sub(r"[*:]", "", cells[0]).strip() if len(cells) == 2 else ""
            field = _judged_field(label) if label else None
            if not field and current is None and _LEFT_PHRASE.fullmatch(label):
                field = "undone"   # the whole label says so; one that only holds the words is a table's data
            if field:
                value = " · ".join(cell for cell in cells[1:] if cell and not re.fullmatch(r"[-: ]+", cell))
                if value and not (field == "remaining" and _blocking_heading(label) and _says_none(value)):
                    sections.setdefault(field, []).append(value)
                current = None
                continue
        if (current and line and not re.fullmatch(r"[|:\-\s]+", line)
                and not any(marker in line for marker in _CARRIER_MARKERS)
                and not (blocking and _says_none(line.strip("|").strip()))):
            # A verification section can explicitly say a check was not run.
            # Preserve that declaration as unverified; never call it a pass.
            field = "remaining" if current == "verified" and _UNRUN_CHECK.search(line) else current
            sections.setdefault(field, []).append(line.strip("|").strip())
    return sections


def _unfenced_lines(text: str):
    """The report's lines outside fenced blocks (an example, a quoted notice or log)."""
    fence = False
    for raw in (text or "").splitlines():
        if raw.strip().startswith(("```", "~~~")):
            fence = not fence
            continue
        if not fence:
            yield raw


def _verdict_match(text: str):
    for raw in _unfenced_lines(text):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        return _VERDICT_LINE.match(line.replace("**", ""))
    return None


def report_verdict(text: str) -> str:
    """The report's first non-heading line when it states the verdict, else ""."""
    match = _verdict_match(text)
    return _line(match["verdict"].strip("* "), 100) if match else ""


def _verdict_pr(text: str) -> str | None:
    """The PR this report is about: the one its verdict line names (``_VERDICT_PR``), else
    the one its title (the first level-1 heading) names, else None."""
    match = _verdict_match(text)
    if match is not None:
        found = _VERDICT_PR.search(match["verdict"])
        if found:
            return next(value for value in found.groups() if value)
        bare = set(_BARE_NUMBER.findall(match["verdict"]))
        named = {next(value for value in found.groups() if value)
                 for raw in _unfenced_lines(text) for found in _PUBLICATION_LINE.finditer(raw)}
        if len(bare) == 1 and bare <= named:
            return bare.pop()
    for raw in _unfenced_lines(text):
        if raw.startswith("# "):
            found = _VERDICT_PR.search(raw)
            return next(value for value in found.groups() if value) if found else None
    return None


def _request_pr(request) -> str | None:
    """The one PR the request's first line (its title) names, else None (none, or more than one).
    The body names PRs as references, not as this work's."""
    title = next((line for line in str(request or "").splitlines() if line.strip()), "")
    named = {next(value for value in found.groups() if value) for found in _VERDICT_PR.finditer(title)}
    return next(iter(named)) if len(named) == 1 else None


def _report_pr(text: str, request=None) -> str | None:
    """The one PR the summary may carry: what the verdict line or title names, else the one PR
    the request names. Never a PR guessed from the report's other lines; the caller carries it
    only if the report has a line or link for that number."""
    return _verdict_pr(text) or _request_pr(request)


def _pr_number(line: str) -> str | None:
    found = _PUBLICATION_LINE.search(line)
    return (found["url"] or found["number"]) if found else None


def _publication_lines(text: str, request=None):
    """Lines naming this work's PR with its head, CI or mergeability, outside fenced blocks."""
    own = _report_pr(text, request)
    if own is None:
        return
    for raw in _unfenced_lines(text):
        line = re.sub(r"^\s*(?:[-*+]|\d+[.)])\s+", "", raw).strip()
        if (line and not line.startswith(("#", "|")) and not _VERDICT_LINE.match(line.replace("**", ""))
                and _PUBLICATION_LINE.search(line) and _PUBLICATION_WORDS.search(line)
                and own == _pr_number(line.replace("`", ""))):
            yield line


def report_pr_urls(text: str, limit: int = 3, request=None) -> list[str]:
    """This work's PR links outside fenced blocks (``_report_pr``); none when no PR is known."""
    own = _report_pr(text, request)
    if own is None:
        return []
    urls = [url for raw in _unfenced_lines(text) for url in _PR_URL.findall(raw)
            if url.rsplit("/", 1)[-1] == own]
    return list(dict.fromkeys(urls))[:limit]


def is_publication_line(line: str) -> bool:
    return bool(_PUBLICATION_LINE.search(line or "") and _PUBLICATION_WORDS.search(line or ""))


def report_publication(text: str, request=None) -> str:
    """``#<n> · head <sha12> · CI <state> · <mergeability>`` from the report's PR line, else ""."""
    for line in _publication_lines(text, request):
        plain = line.replace("`", "")
        found = _PUBLICATION_LINE.search(plain)
        parts = ["#" + (found["url"] or found["number"])]
        for pattern in _PUBLICATION_FIELDS:
            value = pattern.search(plain)
            if value:
                word = value["value"].strip()
                parts.append(("head " + word[:12]) if pattern is _PUBLICATION_FIELDS[0]
                             else ("CI " + word) if pattern is _PUBLICATION_FIELDS[1] else word)
        return _line(" · ".join(parts), 120)
    return ""


def _joined(lines, cap=MAX_FIELD_CHARS) -> str:
    return _line(" · ".join(dict.fromkeys(item for item in lines if item)), cap)


_COMMAND_LINE = re.compile(
    r"^(?:[$>]\s*|`|(?:python3?|pytest|uv|git|make|npm|npx|cargo|go)(?=\s|$)|\.?/?tools/"
    r"|[\w./-]+\.(?:test\.py|test\.sh|py|sh)\b)", re.I)
_COMMAND_RESULT = re.compile(r"\b(?:pass(?:ed)?|fail(?:ed)?(?![-_][a-z])|통과|실패)\b", re.I)
# A failure signal that is not a pass/fail word: it must never read as "0 failures".
_ERROR_WORD = re.compile(r"error|exception|traceback|오류|에러|예외", re.I)
# "no error", "오류 없음", "실패한 단계 없음", "FAIL=0", "errors: 0", "0 failed" say nothing went
# wrong; strip them before looking for failure words.
_NEGATED_FAILURE = re.compile(
    r"\b(?:no|without|zero|0|nothing|none)\s+(?:new\s+|test\s+|unit\s+)?"
    r"(?:errors?|failures?|failed|failing|fails?|exceptions?)\b"
    r"|\b(?:errors?|failures?|failed|fails?|exceptions?)\s*[=:：]?\s*0(?![\w가-힣]|[.,]\d)"
    r"|(?:오류|에러|실패|예외)\s*[=:：]?\s*0\s*(?:건|개)?(?![\w가-힣]|[.,]\d)"
    r"|(?:오류|에러|실패|예외)(?:한|된|난|가|이|은|는|도)?\s*(?:[가-힣]{1,8}\s+)?없[가-힣]*"
    r"|(?:오류|에러|실패)(?:가|는|이|도)?\s*아니[가-힣]*|\bnot an? (?:failure|error)\b"
    r"|\berror-?free\b|깨지지\s*않[가-힣]*",
    re.I)


def _unnegated(text: str) -> str:
    return _NEGATED_FAILURE.sub(" ", text)


# A row that says what a check did before the fix ("고치기 전 코드로 돌리면 FAIL"): the evidence that the
# check can fail, not a failure now. Its pass/fail words cannot be told from the checks that ran
# on the finished work, so such a row is never counted and a group holding one gives no numbers.
# "전/이전" counts only when the word ends there (space, mark, line end or a particle): "변경 전체",
# "구현 전반", "수정 전략" are other words. "수정하지 않은" counts only before the thing it ran on.
_BEFORE_END = r"(?=$|[\s,.;:·()\[\]（）…—–/-]|(?:에는|에서|에도|에|엔|의|은|는|이|가|도|부터)(?![가-힣]))"
_BEFORE_FIX = re.compile(
    r"(?:(?:고치|수정하|패치하|변경하|적용하|구현하)기|(?:수정|패치|변경|적용|구현))\s*(?:전|이전)" + _BEFORE_END
    + r"|(?:고치|수정하|패치하)지\s*않은\s*(?:코드|트리|사본|상태|hook|base|HEAD)|되돌린\s*(?:코드|트리)"
    r"|\b(?:before|prior to|without)\s+(?:the\s+|this\s+|my\s+|our\s+)?(?:fix|patch|changes?)\b"
    r"|\bpre-?fix\b|\bunfixed\b|\bbefore fixing\b", re.I)
# What the before-fix phrase says runs up to the words that turn to the finished work; a failure
# word anywhere else on that row (ahead of the phrase, or after "고친 뒤"/"after"/"지금") is a failure now.
_AFTER_FIX = (r"(?:고친|수정한|패치한|적용한|구현한|변경한|수정|패치|적용|구현|변경)\s*(?:뒤|후)|이후|이제|지금|현재"
              r"|\b(?:after|now|then)\b")
_BEFORE_CLAUSE = re.compile("(?:" + _BEFORE_FIX.pattern + r").*?(?=" + _AFTER_FIX + r"|$)", re.I)


# A row that opens with a code span a particle follows ("`name`은 이 사본에서 …") is prose about it,
# not a command, whatever its backtick suggests.
_NOUN_SPAN = re.compile(r"`[^`\n]*`[가-힣]")
# A result statement inside the before-the-fix phrase: a pass/fail word with a count other than 0. A
# bracket right after it ("FAIL (PASS 21·FAIL 1)", "FAIL(2건)") belongs to it; so do the error names
# that follow ("FAIL — … PermissionError"), which are not result words.
_RESULT_STATEMENT = re.compile(r"\b(?:pass(?:ed)?|fail(?:ed)?(?![-_][a-z])|통과|실패)\b", re.I)
_ZERO_RESULT = re.compile(r"\b0\s*(?:pass(?:ed)?|통과)\b|\b(?:pass(?:ed)?|통과)\s*[=:：]?\s*0(?![\w가-힣]|[.,]\d)", re.I)
_RESULT_DETAIL = re.compile(
    r"(?<=[A-Za-z가-힣])\s*(?:\d+\s*(?:건|개)?\s*)?[(（][^()（）]*[)）]")


def _result_statements(clause: str) -> int:
    text = _ZERO_RESULT.sub(" ", _unnegated(clause))
    text = _RESULT_DETAIL.sub(" ", text)
    return len(_RESULT_STATEMENT.findall(text))


def _command_failures(line) -> int:
    """Fail words on one command row; an error word alone counts once, never as zero."""
    rest = _unnegated(line)
    words = [match.group(0).lower() for match in _COMMAND_RESULT.finditer(rest)]
    failed = sum(value in {"fail", "failed", "실패"} for value in words)
    return failed or (1 if _ERROR_WORD.search(rest) else 0)


def _verified_summary(lines, t):
    """Keep commands intact in the record; summarize bare command rows for people.

    Only lines that start like a command are folded; every other line stays as written.
    A folded group with no pass/fail word says so instead of reading as zero failures.
    """
    commands = [line for line in lines if _COMMAND_LINE.search(line.strip())]
    prose = [line for line in lines if line not in commands]
    if not commands:
        return _joined(lines, MAX_CHECKS_CHARS)
    if any(_BEFORE_FIX.search(line) for line in commands):
        return _joined([t("completion.command_checks_in_report", count=len(commands)), *prose], MAX_CHECKS_CHARS)
    passed = failures = 0
    for line in commands:
        words = [match.group(0).lower() for match in _COMMAND_RESULT.finditer(_unnegated(line))]
        failures += _command_failures(line)
        passed += sum(value in {"pass", "passed", "통과"} for value in words)
    if not passed and not failures:
        summary = t("completion.command_checks_unmarked", count=len(commands))
    else:
        summary = t("completion.command_checks", count=len(commands), passed=passed, failed=failures)
    # The counts first: a long prose line is cut at the cap, never the failure count.
    return _joined([summary, *prose], MAX_CHECKS_CHARS)


def _review_degraded(route_file) -> list[str]:
    if not route_file:
        return []
    path = Path(route_file)
    try:
        outcome = json.loads(path.with_name(path.stem + ".outcome.json").read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return []
    nodes = outcome.get("review_independence_degraded") if isinstance(outcome, dict) else None
    return [str(node) for node in nodes] if isinstance(nodes, list) else []


_NONE_ITEMS = {"없음", "해당 없음", "없습니다", "none", "n/a", "not applicable"}
_NONE_WORD_LEAD = re.compile(r"(?:none|n/a|not applicable)[ -]\S", re.I)
_NONE_LEAD = re.compile(r"^(?:없음|해당 없음|없습니다|none|n/a|not applicable)(?=$|[\s.:：,;()（）—–-])", re.I)
# What a failed/skipped, unverified or remaining-work line says went wrong or was not done.
_FAILURE_TEXT = re.compile(
    r"실패|오류|에러|깨[짐지진]|쓰면 안|사용할 수 없|못\s?했|하지 못|지 못|미실행|미확인|미검증|미관측|중단"
    r"|돌리지 않|실행하지 않|건너뛰|건너뛴|건너뜀"
    r"|\bfail(?:s|ed|ing|ures?)?\b(?![-_][a-z])|\berrors?\b|\bnot (?:re-?)?run\b|\bunrun\b|\bskipped\b"
    r"|\bunverified\b|\bunavailable\b|\bblocked\b|not usable", re.I)
# A failure word in a fixed-past, conditional, possible or pre-existing context: the line alone
# cannot say it failed now, so the result points at the report instead of asserting either way.
_UNSURE_FAILURE = re.compile(
    r"고쳤|고침|수정했|수정함|해결했|해결함|해결됨|해결 완료|교정|닫았|닫음|닫혔|닫힘|복구했"
    r"|재시도\s*후|재실행\s*후|재실행에서|재시도에서|재시험에서|단독으로 돌리면|단독 재실행|후\s*통과"
    r"|(?:하|되|않으|못하|다르|나)면(?=[\s,.]|$)|(?:실패|오류|에러)\s*(?:시|때)(?![가-힣])|때는|할 때|될 때|경우"
    r"|수\s*있|가능성|baseline|기준선|기준에서도|기준 트리|base에서도|기존에도|기존부터|기존 실패|이전부터|원래부터|원래 있던"
    r"|무관|관계\s*없|상관\s*없|main에서도|main에도|새 실패 아|회귀가 아|회귀 아님|간헐|flaky|flake|재현되지 않|재현 불가|일회성"
    r"|필요\s*없|불필요|범위 밖|비범위|의도적으로"
    r"|\b(?:fixed|resolved|addressed|corrected|closed|recovered|if|when|may|might|could|possibly"
    r"|pre-?existing|unrelated|known[- ]fail\w*|not a regression|not needed|unnecessary|out of scope|by design)\b",
    re.I)
# Stated as still broken: a context word above does not soften it.
_STILL_FAILING = re.compile(r"못\s?했|미해결|여전히|\b(?:still (?:fail\w*|broken)|unresolved|not (?:yet )?fixed)\b", re.I)
_DECISION_WORDS = ("사용자가 정해야", "사용자 결정", "결정 후", "답을 기다", "must decide", "decision needed")


def _is_none_item(item) -> bool:
    text = str(item or "").strip()
    return not text or re.sub(r"[.!。 ]+$", "", text).casefold() in _NONE_ITEMS


def _failure_kind(line, *, verified=False) -> str | None:
    """``failure``, ``check`` (cannot tell, or something left without a failure word) or None.

    A verification line counts only as ``check``: a command row its folded count calls failed, or
    a prose line the remaining-work reading calls a failure. Whether it is this task's, an earlier
    round's or a baseline's is the report's to say."""
    text = str(line or "").strip()
    if _is_none_item(text):
        return None
    rest = _unnegated(text)
    if verified:
        if _BEFORE_FIX.search(text):
            # What the check did before the fix is not a failure now; a failure word outside that
            # clause, or a row that says it still fails, is: it points at the report.
            # The text outside it reads as the same row without the phrase would. More than one
            # result inside the phrase ("FAIL 3 → FAIL 1") cannot be told apart from a failure now.
            clauses = [match.group(0) for match in _BEFORE_CLAUSE.finditer(text)]
            outside = _unnegated(_BEFORE_CLAUSE.sub(" ", text))
            if _STILL_FAILING.search(text) or any(_result_statements(c) > 1 for c in clauses):
                return "check"
            if _COMMAND_LINE.search(text) and not _NOUN_SPAN.match(text):
                return "check" if _command_failures(outside) else None
            return "check" if _failure_kind(_UNRUN_WORD.sub(" ", outside)) == "failure" else None
        if _COMMAND_LINE.search(text):
            return "check" if _command_failures(text) else None
        return "check" if _failure_kind(_UNRUN_WORD.sub(" ", text)) == "failure" else None
    if not _FAILURE_TEXT.search(rest):
        if rest != text and not re.search(r"[\w가-힣]", rest):
            return None  # "실패한 단계 없음 (errors: 0)": only a statement that nothing failed
        if _NONE_LEAD.match(text) and not _NONE_WORD_LEAD.match(text) and not _CONTRAST.search(text):
            return None  # "없음 — 모든 단계 수행"; "None of the callers…" is a statement, not a none marker
        return "check"
    if _UNSURE_FAILURE.search(rest) and not _STILL_FAILING.search(rest):
        return "check"
    return "failure"


_POINTS_BELOW = re.compile(r"\s*\((?:아래|below)\)")   # how a result line refers to the lines under it


def _plan_position(route):
    """`(index, legs, later)` of the approved plan this route is a leg of; `(None, None, [])` when it
    is no leg or the decision cannot be read. `later`: requested results the plan leaves out."""
    plan = route.get("route_plan")
    if not isinstance(plan, dict):
        return None, None, []
    try:
        record = json.loads((Path(route["artifact_root"]) / plan["decision"]).read_text(encoding="utf-8"))
        proposal = record["decision"]["proposal"]
        legs, index = len(proposal["legs"]), int(plan["index"])
        later = [item for item in proposal.get("later") or [] if isinstance(item, str)]
    except (OSError, ValueError, KeyError, TypeError):
        return None, None, []
    return index, legs, later


def _result_line(route, t, remaining=(), *, limits=(), follow_up=(), verified=(), items=None) -> str:
    """Name a failure only from the failed/skipped, unverified and remaining-work lines.

    Follow-ups never make a finished task read as failed. A line that cannot be told apart (a
    fixed past failure, a possible one), a limit or risk, and a failed check row or verification
    line point at the report instead of asserting a failure or a clean close. `items` (the leg's
    `done_when` states, `route_plan.leg_item_states`) turns an unmet item into a failure and an
    unconfirmed one into "not confirmed"; neither reads as done. The plan's `later` results make
    the last leg read as "done, with results left outside the plan"."""
    kinds = ({_failure_kind(item) for item in remaining}
             | {"check" for item in limits if _failure_kind(item)}
             | {_failure_kind(line, verified=True) for line in verified})
    if items and items.get("unmet"):
        kinds.add("failure")
    unconfirmed = bool(items and items.get("unconfirmed"))
    has_failure = "failure" in kinds
    has_decision = any(word in str(item).casefold() for item in (*remaining, *limits, *follow_up)
                       if not _is_none_item(item) for word in _DECISION_WORDS)
    note = (t("completion.result_check") if "check" in kinds
            else t("completion.result_follow_up") if any(not _is_none_item(item) for item in follow_up)
            else "")
    index, legs, later = _plan_position(route)
    if legs is not None and index + 1 < legs:
        result = t("completion.result_leg", index=index + 1, legs=legs)
        if has_failure:
            return result + " · " + t("completion.result_with_remaining")
        if has_decision:
            return result + " · " + t("completion.result_decision")
        if unconfirmed:
            return result + " · " + t("completion.result_unconfirmed")
        return result + " · " + note if note else result
    if has_failure:
        return t("completion.result_with_remaining")
    if has_decision:
        return t("completion.result_decision")
    if unconfirmed:
        return t("completion.result_unconfirmed")
    if legs is not None and later:
        outside = t("completion.result_outside_plan", count=len(later))
        return outside + " — " + note if note else outside
    if "check" in kinds:
        return t("completion.result_done") + " — " + note
    return t("completion.result_done") + " · " + note if note else t("completion.result_done")


def _elapsed_text(seconds) -> str | None:
    if not isinstance(seconds, (int, float)) or isinstance(seconds, bool) or seconds < 0:
        return None
    minutes, sec = divmod(int(seconds), 60)
    hours, minutes = divmod(minutes, 60)
    if hours:
        return f"{hours}h {minutes:02d}m"
    return f"{minutes}m {sec:02d}s" if minutes else f"{sec}s"


def cost_line(cost, t) -> str:
    """Elapsed time and session tokens, each `unknown` when not observed; never a share of a plan.

    `cost` holds `elapsed_seconds`, `tokens` (the sum over the sessions that reported one),
    `sessions` (attempts counted), `unknown` (how many reported none) and `partial` (how many
    reported only some of their turns, which makes the sum a lower bound)."""
    cost = cost if isinstance(cost, dict) else {}
    count = lambda key, default=0: cost.get(key) if isinstance(cost.get(key), int) else default
    elapsed = _elapsed_text(cost.get("elapsed_seconds")) or t("completion.cost_unknown")
    sessions = count("sessions")
    unknown, partial = count("unknown", sessions), count("partial")
    tokens = cost.get("tokens")
    # The token sum already covers every turn of this work; past the first turn the cost line
    # only says so ("· N차례 합") instead of repeating the same sum on its own line.
    turns = count("turns")
    suffix = t("completion.cost_turns_suffix", turns=turns) if turns > 1 else ""
    if not isinstance(tokens, int) or isinstance(tokens, bool) or sessions <= unknown:
        return t("completion.cost", elapsed=elapsed, tokens=t("completion.cost_tokens_unknown")) + suffix
    detail = [t("completion.cost_detail_all", sessions=sessions) if not unknown
              else t("completion.cost_detail_some", known=sessions - unknown, sessions=sessions)]
    if unknown:
        detail.append(t("completion.cost_detail_unknown", count=unknown))
    if partial:
        detail.append(t("completion.cost_detail_partial", count=partial))
    words = t("completion.cost_tokens_at_least" if partial else "completion.cost_tokens",
              tokens=f"{tokens:,}", detail=", ".join(detail))
    return t("completion.cost", elapsed=elapsed, tokens=words) + suffix


def _entrance_line(route, primary, t):
    """The one-time "the results list is here" line for the first user-facing cycle.

    Read-only: `artifact_entrance` writes `.runtime/artifact-entrance.json` once
    when a root first holds a user-facing document.  A missing file, an
    unreadable one, or a report outside that first cycle's folder adds no line.
    """
    try:
        root = route.get("artifact_root") if isinstance(route, dict) else None
        if not isinstance(root, str) or not root or not primary:
            return None
        record = json.loads((Path(root) / ".runtime" / "artifact-entrance.json")
                            .read_text(encoding="utf-8"))
        first_path = record.get("first_cycle_path") if isinstance(record, dict) else None
        if not isinstance(first_path, str) or not first_path:
            return None
        if not Path(primary).resolve().is_relative_to((Path(root) / first_path).resolve()):
            return None
    except (OSError, ValueError, TypeError, UnicodeError):
        return None
    return t("completion.entrance", path=str(Path(root) / "README.md"))


def completion_summary(route, primary, *, route_file=None, t=None, cost=None, corrections=None, assessment=None,
                       spec="", owner=None, tier_notes=None, same_model=None, leg_items=None,
                       seen="", review=None, correction=None, continued_failure=False) -> str:
    """The runtime's close text for one completed owner: intent, result, cost, changes, checks, the rest.

    Every value comes from the sealed route, the route outcome, the registered
    attempts (`cost`, when the caller observed them) and the primary report
    itself; a report whose headings cannot be matched is named, not summarised,
    so nothing is invented and nothing unverified reads as verified. The labels
    come from the shared UI-text catalog (`t`; English unless Korean is declared).
    `spec` (`spec_line`) says what the work did to the project's shared spec, on one line right after the result
    and on top of the summary's cap: every other line is as it would be without it.
    `tier_notes` (`model_profile.top_stage_tier_notes`, `lowered_review_notes`) name each stage that ran
    below its selected tier, on one line beside the review-independence one. That line takes only the room
    the summary leaves, so it never pushes the artifact path out; without it the summary is unchanged.
    `same_model` (`[(node, model, status)]`) names each review leg that judged with its producer's
    model and says only what was done: no other usable model was found, the person's tier was kept,
    or (without that search) it simply ran on the same model.
    `leg_items` (`route_plan.route_leg_items`) is what the leg's items files say about its `done_when`;
    an unmet or unconfirmed item and a result the plan left to `later` lead the remaining-work line, and
    the request's own `done` sentence is shown under the intent when the summary has room for it.
    `seen` (`review_seen.summary_line`) is a review or test unit's line for the commit it looked at, shown
    right after its verdict.
    `review` (`dispatch_terminal_commit._review_need`) says whether an independent review is still called
    for and `correction` is the command that gives this same work a fix. Both take only the room the
    summary leaves, so neither pushes the artifact path out; what is not known adds no line.
    A field the report does not state adds no line either; a report that yields neither checks nor a
    remaining-work section, or whose result points at lines there are none of, is named as one to read.
    The line of the goal document the request points at goes right under the intent, on top of the
    summary's cap: every other line is as it would be without it.
    """
    t = t or ui_translator()
    request = route.get("work_request") if isinstance(route.get("work_request"), dict) else {}
    intent = route_intent(route) or {}
    head = f"{t('completion.head')} {route.get('capability') or '-'} · route {route.get('route_id') or '-'}"
    lines = [head]
    goal = intent.get("intent") or ""
    if not goal and request.get("text"):
        goal = draft(request["text"]).get("intent") or ""
    if goal:
        # The route parent wrote this intent; a short reminder is enough to match the result.
        original = (t("completion.intent_original", original=_line(intent["original"], 60))
                    if intent.get("original") else "")
        lines.append(t("completion.intent", intent=_line(goal, 100), original=original))
    owner_line = owner_summary_line(route, owner, t=t)
    if owner_line:
        lines.append(owner_line)
    try:
        text = Path(primary).read_text(encoding="utf-8") if primary else ""
    except (OSError, UnicodeError):
        text = ""
    code_report = route.get("capability") == "autopilot-code" or Path(str(primary or "")).name == "final_report.md"
    sections = report_sections(text, numbered=code_report)
    result = _result_line(route, t, sections.get("remaining") or [], limits=sections.get("limits") or [],
                          follow_up=sections.get("follow_up") or [], verified=sections.get("verified") or [],
                          items=leg_items)
    if assessment == "FAIL":
        findings = t("completion.result_audit_findings")
        result = findings if result == t("completion.result_done") else result + " · " + findings
    lines.append(t("completion.result", result=result))
    verdict = report_verdict(text)
    if verdict:
        lines.append(t("completion.verdict", verdict=verdict))
    if continued_failure:
        lines.append(t("completion.unchanged_failure_continued"))
    if seen:
        lines.append(seen)
    spec_at = len(lines)
    for state in ("undelivered", "unknown"):
        if (corrections or {}).get(state):
            lines.append(t("completion.corrections_" + state, count=corrections[state]))
    if cost is not None:
        lines.append(cost_line(cost, t))
    degraded = _review_degraded(route_file)
    runtime_rest = _runtime_remaining(route, t, leg_items)
    if sections.get("changed"):
        lines.append(t("completion.changed", items=_joined(sections["changed"])))
    checks = _verified_summary(sections.get("verified") or [], t)
    if checks:
        lines.append(t("completion.checks", items=checks))
    judged, undone = ([line for field in fields for line in sections.get(field) or [] if not is_publication_line(line)]
                      for fields in (("remaining", "limits", "follow_up"), ("undone",)))
    undone.sort(key=lambda line: not _LEFT_LINE.search(line))
    rest = _joined(runtime_rest + [line for line in judged + undone if not (runtime_rest and _is_none_item(line))],
                   MAX_REMAINING_CHARS)
    if not checks and not judged or not rest and _POINTS_BELOW.search(result):
        lines.append(t("completion.unreadable"))
    if rest:
        lines.append(t("completion.remaining", items=rest))
    next_at = len(lines)
    if degraded:
        lines.append(t("completion.degraded", nodes=", ".join(degraded)))
    if same_model:
        lines.append(t("completion.review_same_model", items=", ".join(
            t({"same-model-selected": "completion.review_same_model_selected",
               "same-model": "completion.review_same_model_none"}.get(
                  status, "completion.review_same_model_unchecked"), node=node, model=model)
            for node, model, status in same_model)))
    tier_at = len(lines)
    asked = request.get("text")
    published = report_publication(text, asked)
    if published:
        lines.append(t("completion.publication", line=published))
    prs = [] if published else report_pr_urls(text, request=asked)
    entrance = _entrance_line(route, primary, t)
    if entrance:
        lines.append(entrance)
    artifact = t("completion.artifact", path=primary) if primary else t("completion.no_artifact")
    lines.append(artifact + (" · PR " + " ".join(prs) if prs else ""))
    rendered = "\n".join(line for line in lines if line.strip())
    for line in (_review_line(review, t), t("completion.correct", command=correction) if correction else ""):
        if line and len(line) <= MAX_SUMMARY_CHARS - len(rendered) - 1:
            lines.insert(next_at, line)
            next_at, tier_at = next_at + 1, tier_at + 1
            rendered = "\n".join(line for line in lines if line.strip())
    tier_line = _tier_note_line(tier_notes, t, MAX_SUMMARY_CHARS - len(rendered) - 1) if tier_notes else ""
    if tier_line:
        lines.insert(tier_at, tier_line)
        rendered = "\n".join(line for line in lines if line.strip())
    asked_done = t("completion.intent_done", done=_line(intent["done"], 100)) if intent.get("done") else ""
    if asked_done and len(asked_done) <= MAX_SUMMARY_CHARS - len(rendered) - 1:
        lines.insert(1 + bool(goal), asked_done)       # right under the head and the intent
        spec_at += 1
    if spec:
        lines.insert(spec_at, spec)
    rendered = "\n".join(line for line in lines if line.strip())
    rendered = rendered[:MAX_SUMMARY_CHARS + (len(spec) + 1 if spec else 0)].rstrip()
    under = goal_line_of(route, t)
    if under:
        shown = rendered.split("\n")
        rendered = "\n".join(shown[:1 + bool(goal)] + [under] + shown[1 + bool(goal):])
    return rendered + "\n" + _results_tables(text)


# ---------------------------------------------------------------------------
# What finished code work did to the project's shared spec (stage-dispatch PRD)
# ---------------------------------------------------------------------------

# The judgment `spec-significance` (or the same words in Korean), and "the PRD was not changed".
_SPEC_MARK = re.compile(r"spec[-_ ]?significan\w*|(?:명세|스펙|PRD|\bspec)\s*(?:판단|판정|영향|impact)", re.I)
_SPEC_KEPT = re.compile(r"(?:명세|스펙|PRD|\bspec\b(?!-))[^.|]{0,40}?(?:(?:고치|바꾸|갱신하|수정하|변경하|개정하|건드리)지\s?않"
                        r"|(?:변경|갱신|개정|수정)\S{0,2}\s*(?:하지 않|없|필요하지))|(?:no|without) (?:spec|prd) change", re.I)
_SPEC_WHY = re.compile(r"[가-힣](?:라|서|어|아|여|므로),?\s|필요하지")          # "... 이라 PRD는 고치지 않았다"
_SPEC_INSIDE = re.compile(r"within|existing|unchanged|안의|안에서|안입|안이[다라]|(?:범위|명세|spec|계약) ?안\b|그대로|이미|기존|지키게"
                          r"|(?:결함|버그|회귀|오류|고장) ?(?:수정|고침|수리)|(?:다루|다룬|정한|적은|적힌|담은)[^.]{0,30}(?:없|못)", re.I)
_SPEC_NO = re.compile(r"[\W_]*(?:[은는가]\s)?[\W_]*(?:없음|없다|없습|해당\s*(?:PRD\S?\s*)?(?:없|하지)|아니|none\b|no\b)", re.I)
_SPEC_YES = re.compile(r"[\W_]*(?:있음|있습|있다|해당(?:합|한|함|[:.])|yes\b)|.{0,40}(?:명세에 해당합|[이가] 바[뀜뀐])", re.I)
_SPEC_TOLD = re.compile(r"(?<!route )(?:지시|과제|요청|의뢰)\S?(?:\s지시)?(?:대로|에 따라)|미[뤘룬룸뤄]|보류|deferred|excluded by", re.I)
# Not a look at the shared PRD: no `spec/` in the work folder, no right to write it, or a decision list taken for it.
_SPEC_UNSEEN = re.compile(r"(?:저장소|작업\s?(?:폴더|트리|가지)|work\s?tree|checkout|SPEC_ROOT|root)[^.]{0,40}(?:spec\b|PRD|비어)\S{0,12}\s?"
                          r"(?:없|absent|있어)|spec/\S{0,10}\s?(?:없|absent)|읽기 전용|쓰기 범위|(?:DECISIONS|대장|결정 본문).{0,40}?(?:안의|그대로|이미)", re.I)
_SPEC_SEEN = re.compile(r"기존|수정이|고침이|(?:다루|정한|적은)[^.]{0,30}없|PRD \S*\d")


def _spec_judgments(text) -> dict:
    """`{kind: reason}` of the lines that judge the work against the spec: `untouched` (inside the spec as it is),
    `missing` (it is affected), `held` (told not to write it now). A line that is not clear is left out, and a
    `spec-significance` line stands before any other sentence about the PRD."""
    found = {True: {}, False: {}}
    for line in text.splitlines():
        mark, kept = next(reversed([*_SPEC_MARK.finditer(line)]), None), _SPEC_KEPT.search(line)
        if not mark and not kept:
            continue
        start = mark.end() if mark else line.rfind(". ", 0, kept.start()) + 1
        said = line[start:]
        inside, no = _SPEC_INSIDE.search(said), mark and _SPEC_NO.match(said)
        if _SPEC_TOLD.search(said) and not inside:
            kind = "held"
        elif mark and not no and (_SPEC_YES.match(said) or mark[0].lower().endswith("significant")):
            kind = "missing" if not inside else None
        elif _SPEC_UNSEEN.search(line) and not _SPEC_SEEN.search(line):
            kind = None
        else:
            kind = "untouched" if inside or no or kept and (mark or _SPEC_WHY.search(line[start:kept.end()])) else None
        words = re.sub(r"^[은는가]\s", "", re.sub(r"[`*|]+", "", said).strip(" \t:：=—–-·.,>("))
        words = re.sub(r"^(?:within[- ]spec|해당 없음|없음|none)\b[^\w「]*", "", words, flags=re.I)
        first = re.match(r"(?!within).{20,}?(?=\.\s)", words)              # one sentence is enough of a reason
        words = first[0] if first else words
        if words.count(")") > words.count("("):
            words = words.replace(")", "", 1)
        if kind:
            found[bool(mark)].setdefault(kind, _line(words, 80))
    return found[True] or found[False]


def _published_prds(root, publication) -> str:
    """`memory-system v79 · session-tidy`: each PRD the confirmed shared revision changed, with the version it newly states."""
    from artifact_spec_storage import read_file, read_inventory
    from spec_merge import _NUMBERED
    reference, revision = publication["shared_reference_id"], publication["shared_reference_revision_id"]
    order = json.loads((root / "shared/spec" / reference / "reference.json").read_text(encoding="utf-8"))["revisions"]
    prior = order[order.index(revision) - 1] if order.index(revision) else None
    digests = lambda at: {row["path"]: row["sha256"] for row in read_inventory(root, reference, at)["files"]
                          if Path(row["path"]).name == "prd.md" and "_internal" not in row["path"]} if at else {}
    versions = lambda at, name: {int(found[2]) for line in read_file(root, reference, at, name).data.decode("utf-8").splitlines()
                                 for found in [_NUMBERED.match(line)] if found and found[1] == "v"}
    names, (now, before) = [], (digests(revision), digests(prior))
    for name in (name for name in now if now[name] != before.get(name)):
        stated = versions(revision, name) - (versions(prior, name) if name in before else set())
        names.append((name.removesuffix("prd.md").strip("/") or "PRD") + (f" v{max(stated)}" if stated else ""))
    return " · ".join(names)


def spec_line(route, head, publication, files, t) -> str:
    """The one line on finished work and its project's shared spec, or "" (no shared spec, no code change, the
    spec's own work, or nothing readable). It only repeats what is recorded: the publication the runtime observed,
    else the judgment the worker wrote in `files`; one that is missing, unclear or contradicted is `unknown`."""
    try:
        publication = publication if isinstance(publication, dict) else {}
        root, status = Path(route["artifact_root"]), publication.get("status")
        if status == "pending":
            return t("completion.spec_pending", reason=_line(publication.get("detail") or publication.get("reason") or "-", 160))
        changed = route.get("capability") == "autopilot-code" and head and head != route.get("source_commit")
        if status == "admitted":
            proof = {} if publication.get("coverage") else (publication.get("admission") or {}).get("spec_merge") or {}
            moves = " · ".join(f"{row['path']} {row['from']} → {row['to']}"
                               for row in (proof.get("evidence") or {}).get("renumbered") or ())
            if not changed and not moves:
                return ""
            try:
                names = t("completion.spec_covered") if publication.get("coverage") else _published_prds(root, publication)
            except Exception:  # noqa: BLE001 -- the revision is confirmed; only its name is missing
                names = ""
            return (t("completion.spec_published") + (" — " + _line(names, 120) if names else "")
                    + (" · " + t("completion.spec_moved", moves=_line(moves, 220)) if moves else ""))
        if not changed or not any((root / "shared/spec").glob("*/reference.json")):
            return ""
        texts = (Path(path).read_text(encoding="utf-8") for path in files if path and Path(path).is_file())
        said = next(filter(None, map(_spec_judgments, texts)), {})
        if len(said) != 1:                  # nothing written, or two judgments that differ
            return t("completion.spec_unknown")
        (kind, reason), = said.items()
        return t("completion.spec_" + kind, reason=reason or t("completion.spec_no_reason"))
    except Exception:  # noqa: BLE001 -- the summary is the same without the line
        return ""


# Up to this many product lines made at one of these tiers, the tool itself says no independent review is
# called for (the person's choice, 2026-12-24); a session says so only when it wants another.
REVIEW_FREE_LINES = 50
REVIEW_FREE_PROFILES = ("deep", "top")


def review_free(review) -> bool:
    """Whether a change this small, made at one of these tiers, goes without an independent review."""
    return review["lines"] <= REVIEW_FREE_LINES and review.get("profile") in REVIEW_FREE_PROFILES


def _review_line(review, t) -> str:
    """The one line about an independent review: it passed inside this work, it is not run for a change
    this small, or there is none yet. Where one already passed on this branch the count is what changed
    after it (`since_pass`). "" when `review` is None (not known, or nothing to review)."""
    if not isinstance(review, dict):
        return ""
    if review.get("passed"):
        return t("completion.review_passed")
    lines, profile = review.get("lines"), review.get("profile")
    if not isinstance(lines, int) or isinstance(lines, bool):
        return ""
    since = "_since_pass" if review.get("since_pass") else ""
    if review_free(review):
        return t("completion.review_not_run" + since, count=lines, profile=profile)
    return t("completion.review_none_yet" + since, count=lines)


def _runtime_remaining(route, t, leg_items) -> list:
    """What the runtime itself knows is not done, ahead of the report's own lines: each unmet or
    unconfirmed `done_when` item of the leg (`id` and its sentence), then the plan's `later` results."""
    rows = []
    items = leg_items if isinstance(leg_items, dict) else {}
    texts = items.get("texts") or {}
    for key, field in (("unmet", "completion.item_unmet"), ("unconfirmed", "completion.item_unconfirmed")):
        rows += [t(field, id=item, text=_line(texts.get(item) or "", 60)) for item in items.get(key) or []]
    rows += [t("completion.outside_plan_item", item=_line(item, 60)) for item in _plan_position(route)[2]]
    return rows


def _tier_note_line(tier_notes, t, room) -> str:
    """`Ran below the selected tier: <node> (selected <tier>, ran <what ran> ×2 / <what ran>); ...` in at
    most ``room`` characters: one item per stage, later stages folded into `+N more` when they do not
    fit; "" when there is nothing to say or no room for one whole item."""
    from model_profile import ANOTHER_MODEL, TIER_NOTE_KEY, tier_note_parts
    stages: dict[tuple, dict[str, int]] = {}
    for item in tier_notes or ():
        selected, ran = tier_note_parts(item.get(TIER_NOTE_KEY)) if isinstance(item, dict) else ("", "")
        if ran:
            runs = stages.setdefault((str(item.get("node") or "-"), selected, item.get("reason")), {})
            runs[ran] = runs.get(ran, 0) + 1
    items = [t("completion.tier_note_item_model" if reason == ANOTHER_MODEL else "completion.tier_note_item",
               node=node, selected=selected,
               ran=" / ".join(ran + (f" ×{count}" if count > 1 else "") for ran, count in runs.items()))
             for (node, selected, reason), runs in stages.items()]
    for shown in range(len(items), 0, -1):
        rest = len(items) - shown
        line = t("completion.tier_note", items="; ".join(
            items[:shown] + ([t("completion.tier_note_more", count=rest)] if rest else [])))
        if len(line) <= room:
            return line
    return ""


def completion_line(summary: str, t=None) -> str | None:
    """The one line the person's window shows for a sealed completion summary.

    ``↳ 작업 끝: <work> — <result> (<elapsed>)`` in the current UI language. Every word is read
    back from the summary's own lines (the intent, the ``결과:`` result judgment and the cost's
    elapsed time, in whichever catalog language the writer chose), so the line can never say
    something the summary does not. ``None`` when the summary cannot be read that way."""
    if not isinstance(summary, str):
        return None
    module = _ui_text()
    t = t or ui_translator()
    probe, other = "\x00", "\x01"

    def prefix(lang, key, **fields):
        return module.text(key, lang, **fields).split(probe, 1)[0]

    for lang in module.LANGUAGES:
        head = module.text("completion.head", lang)
        if not summary.startswith(head):
            continue
        lines = summary.splitlines()
        intent_prefix = prefix(lang, "completion.intent", intent=probe, original="")
        original_prefix = prefix(lang, "completion.intent_original", original=probe)
        result_prefix = prefix(lang, "completion.result", result=probe)
        cost_template = module.text("completion.cost", lang, elapsed=probe, tokens=other)
        cost_prefix = cost_template.split(probe, 1)[0]
        cost_between = cost_template.split(probe, 1)[1].split(other, 1)[0]
        intent = next((ln[len(intent_prefix):] for ln in lines if ln.startswith(intent_prefix)), "")
        result = next((ln[len(result_prefix):] for ln in lines if ln.startswith(result_prefix)), "")
        cost = next((ln[len(cost_prefix):] for ln in lines if ln.startswith(cost_prefix)), "")
        name = intent.split(original_prefix, 1)[0].strip()
        if not name:
            words = lines[0][len(head):].split(" · ")[0].strip()
            name = words if words and words != "-" else ""
        result = _POINTS_BELOW.sub("", result).strip()
        if not name or not result:
            return None
        elapsed = cost.split(cost_between, 1)[0].strip()
        if not elapsed or elapsed == module.text("completion.cost_unknown", lang):
            elapsed = ""
        elif t.lang == "ko":
            elapsed = re.sub(r"^(\d+)h (\d+)m$", r"\1시간 \2분", elapsed)
            elapsed = re.sub(r"^(\d+)m (\d+)s$", r"\1분 \2초", elapsed)
            elapsed = re.sub(r"^(\d+)s$", r"\1초", elapsed)
        name = name if len(name) <= 40 else name[:39].rstrip() + "…"
        result = result if len(result) <= 70 else result[:69].rstrip() + "…"
        fields = dict(name=name, result=result, elapsed=elapsed)
        return t("delivery_line.work_done" if elapsed else "delivery_line.work_done_no_time", **fields)
    return None


def split_completion_summaries(text: str) -> list[str]:
    """The summaries inside a delivered completion text, each from its head line to the next."""
    heads = summary_heads()
    spans = sorted(match.start() for head in heads for match in re.finditer(re.escape(head), text or ""))
    return [text[start:end] for start, end in zip(spans, spans[1:] + [len(text or "")])]


def _results_tables(text: str) -> str:
    """The report's experiment results tables as the catalog printed them, after the summary lines, so the
    route parent pastes the worker's table instead of drawing another one; "" when the report has none."""
    if "|" not in (text or ""):
        return ""
    try:
        import experiment_catalog
        tables = experiment_catalog.report_tables(text)
        return tables + "\n" if tables else ""
    except Exception:  # noqa: BLE001 -- the summary is the same without it
        return ""


def sealed_summary(metadata, attempt_id: str) -> str:
    """The summary the runtime sealed for this owner attempt; empty when there is none."""
    try:
        route_file = metadata.get("owner_route_file") or metadata.get("route_file")
        route = json.loads(Path(route_file).read_text(encoding="utf-8"))
        from dispatch_terminal_commit import terminal_slot
        path = terminal_slot(Path(route["artifact_root"]), route["route_id"], attempt_id) / SUMMARY_NAME
        text = path.read_text(encoding="utf-8").strip()
    except Exception:  # noqa: BLE001 -- a missing summary leaves the existing delivery text as it was
        return ""
    if not text.startswith(summary_heads()) or "\n\n" in text or any(m in text for m in _CARRIER_MARKERS):
        return ""
    return text


# ---------------------------------------------------------------------------
# A direction that crosses the intent's "not doing" is the person's to choose
# ---------------------------------------------------------------------------

_PARTICLES = ("으로", "에서", "에게", "까지", "부터", "하고", "이나", "을", "를", "은", "는", "이", "가", "의",
              "에", "로", "도", "만", "와", "과")
_STOPWORDS = frozenset(("하지", "않기", "않음", "않는다", "말기", "금지", "없이", "추가", "새로", "새로운",
                        "the", "and", "any", "not", "new", "add", "adding", "without", "don't", "never"))
# A proposal names parts in English; a "not doing" line is often Korean. Whole words only.
_SYNONYMS = {"deploy": "배포", "push": "푸시", "merge": "병합", "delete": "삭제", "release": "릴리스",
             "publish": "출판", "migration": "마이그레이션", "install": "설치"}
# A clause that says the work keeps away from something, or leaves it to someone else, names it
# without doing it ("새 게이트를 추가하지 않는다", "병합·설치는 79에게 인계").
_KEEPS_AWAY = re.compile(r"않|없|아닌|아니|금지|유지|보존|인계|넘기|넘김|넘긴|넘길|넘겨|맡기|맡김|맡긴|맡겨|그대로"
                         r"|부모|메인 세션"
                         r"|\b(?:without|no|not|never|keep|keeps|kept|unchanged|leave|leaves|hand(?:s|ed)?\s*(?:off|over)"
                         r"|handoff|handover|parent|main session)\b|n't\b", re.I)
# Clauses end at `;`, a sentence end or a parenthesis; `·`, `,`, `/` and "and" join one clause's list.
_CLAUSE = re.compile(r";|\.(?:\s|$)|(?<=[다요])\s|[()（）]")
_ITEM_PARTS = re.compile(r"\s*[·,/、，]\s*")


def _content_words(text: str) -> list[str]:
    words = []
    for raw in re.findall(r"[0-9A-Za-z가-힣_-]+", (text or "").lower()):
        word = raw.strip("_-")
        if not word.isascii():
            for particle in _PARTICLES:
                if len(word) > len(particle) + 1 and word.endswith(particle):
                    word = word[:-len(particle)]
                    break
        if word in _STOPWORDS:
            continue
        if len(word) >= 2:
            words.append(word)
    return words


def _direction_words(proposal) -> set[str]:
    """The words a proposal uses to say what it will do: its summary and each leg's parts.

    `why`, `done_when`, `verify`, `parallel`, `cwd` and the JSON keys are left out -- that is
    where a frame restates the limits it keeps -- and so is any clause that keeps away from
    something or hands it to someone else."""
    texts = [str(proposal.get("summary") or "")]
    for leg in proposal.get("legs") or []:
        if not isinstance(leg, dict):
            continue
        texts += [str(leg.get(key) or "") for key in ("capability", "mode")]
        for key in ("graph", "extra_stages"):
            for part in leg.get(key) or []:
                texts.append(json.dumps(part, ensure_ascii=False) if isinstance(part, dict) else str(part))
    words: set[str] = set()
    for text in texts:
        for clause in _CLAUSE.split(text):
            if clause and not _KEEPS_AWAY.search(clause):
                words.update(_content_words(clause))
    words.update(korean for english, korean in _SYNONYMS.items() if english in words)
    return words


def crossed_not_doing(not_doing, proposal) -> list[str]:
    """The `안 할 것` items a proposal says it will do; [] when none or unreadable.

    An item is split on `·`, `,` and `/`; it is crossed when every word of one of its parts is a
    word of the proposal's direction (`_direction_words`). Mechanical: a different word for the
    same act passes, and the `[방향 통지]` summary is what lets the person correct that."""
    if not isinstance(proposal, dict):
        return []
    words = _direction_words(proposal)
    crossed = []
    for item in not_doing or []:
        for part in _ITEM_PARTS.split(item):
            needed = _content_words(part)
            if needed and all(word in words for word in needed):
                crossed.append(item)
                break
    return crossed


def supervisor_crossing(route, interview, answers) -> list[str]:
    """The `안 할 것` items a non-person answer would cross by choosing its route proposal.

    A supervisor answer (and the runtime's automatic agreement, which uses that authority) may not
    choose such a direction; the person answers that question. A person's own answer is never
    limited here."""
    import frame_interview
    if not isinstance(answers, dict) or answers.get("actor_kind") == "user":
        return []
    choice = frame_interview.route_choice(interview, answers)
    if not choice or choice.get("state") != "selected":
        return []
    request = route.get("work_request") if isinstance(route, dict) else None
    not_doing = draft(request.get("text") or "").get("not_doing") if isinstance(request, dict) else None
    return crossed_not_doing(not_doing, choice.get("proposal"))
