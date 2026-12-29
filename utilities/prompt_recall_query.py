#!/usr/bin/env python3
"""What the prompt-time memory probe searches for one prompt (memory-system D-55, D-55a).

``hooks/mem-recall-inject.sh`` runs this once per eligible main prompt, before
``mem.py candidates``, with the prompt on standard input. It prints one of:

- ``skip``: search nothing (a runtime notice that is not an answer, or an answer
  to a secret question);
- ``undecided``: search nothing, because a read failed and the prompt may be one of
  those; the hook notes it, as it does when this helper cannot run;
- ``search`` then a newline and the text to search: for an answer to this session's
  own registered question, that question and the answer; for any other prompt whose
  wrapping says nothing about its subject, the prompt without it (``search_text``);
- ``sent`` then a newline and the text to search: the same, for a text another session sent
  (a seal proves it, ``peer-message.prompt_origin``); it is offered open work only (``reach.for_sent_text``);
- ``prompt``: search the prompt as it is (nothing to take off, or nothing else in it).

A ``search`` or ``prompt`` answer whose input the person typed (``typed_by_person``), or that carries
a sealed panel answer holding words the person wrote there rather than only choices
(``human_wait_state.answer_recall_query``'s ``own_words``), has a line ``typed`` before it: only such
an input gets the line on recording a standing correction (D-109).

Which prompts answer a question is ``human_wait_state.answer_recall_query``; this file
supplies the sealed-transfer provenance (``peer-message.prompt_origin``) and stays cheap
for the common prompt: with no mark of a sent text and no question file for the session the
search choice imports nothing else. For the search a text no seal proves is what the person typed;
``typed_by_person`` also reads its framing. It reads only; it never acknowledges, completes or writes.
"""
from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import os
import re
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
NOTICE_MARK = "(runtime-from:"
# The visible form of a sealed runtime notice (``peer-message``): one or more ``↳`` lines.
NOTICE_LINE = re.compile(r"\A\s*(?:<pasted_content[^>]*>\s*)?↳ ")
# A sealed text of another session has one of these, its trailer or its sign (``peer-message.display_tail``:
# a tag, or the harness of a sender without one); only the seal decides.
SENT_MARK = re.compile(r"\(peer-from:|^— (?:\[(?:[0-9a-f]{2}|\?)\]|claude|codex|opencode)", re.M)
# Blocks a harness writes for its own background work (``session_tidy.runtime_turn_source``).
NOTICE_BLOCK = re.compile(r"<(?:task-notification|subagent_notification|subagent|shell|system-reminder)\b")
# What ``mem.py candidates`` reads of a query, and the longest text read as a runtime notice: a
# real one is far shorter, and its readers slow down on a long text that only opens blocks.
MAX_SEARCH_CHARS = 16000

# What wraps a message without saying what it is about. The words inside a paste or a peer
# message stay. Only forms Hearting or a harness writes are taken for framing.
_FRAMING = tuple(map(re.compile, (
    r"</?(?:pasted_content|cross-session-message|agent-message)\b[^>\n]*>",
    r"\A\s*(?:\[(?:지연|감독에게) 전달 [^\]\n]*\] \(ref [0-9a-f]{8}\)\n)+",
    r"\((?:peer|runtime)-from:[^)\n]*\)",
    r"HEARTING_RECEIPT_V1 \S+ [0-9a-f]+",
    r"(?<![\w)\]])\[(?:[0-9a-f]{2}|\?)(?:\s*[→·]\s*(?:[0-9a-f]{2}|\?))*\]",
    r"\[요청(?: 답)? rq-[0-9a-f]+\]",
    r"(?:본문|열기): hearting run peer-steward show \S+(?: --report \d+)?",
)))
_ADDRESS = re.compile(r"https?://([^\s)>\]\u0080-\uffff]+)")
_NAME = r"[\w.@+~%=-]+"
_PATHS = tuple(map(re.compile, (
    rf"(?<![\w/])(?:~|\.{{1,2}})?/(?:{_NAME}/)+(?:{_NAME})?",
    rf"(?<![\w/.@+~%=-])(?:{_NAME}/)+{_NAME}\.[A-Za-z][A-Za-z0-9]{{0,7}}(?![\w/])",
)))
# Ids and loose numbers. A short prompt keeps them: there they are what it asks about.
SHORT_PROMPT_CHARS = 200
_IDS = tuple(map(re.compile, (
    r"(?i)(?<![0-9a-z])[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}(?![0-9a-z])",
    r"(?<![0-9A-Za-z])(?:rt|rq|att|cyc|camp|msg|toolu|delivery)[-_](?=[A-Za-z]*\d)[0-9A-Za-z]{6,}(?![0-9A-Za-z])",
    r"(?<![0-9A-Za-z])(?=[0-9]*[a-f])(?=[a-f]*[0-9])[0-9a-f]{7,64}(?![0-9A-Za-z])",
    r"(?<![\w#:.,/~-])\d+(?:[:.,/~-]\d+)*(?!\w|[:.,/~-]?\d)",
)))
_WORD = re.compile(r"[^\W\d_]")


def questions_file(harness: str, session_id: str) -> Path:
    """``human_wait_state._questions_path`` without importing it (the common prompt has none)."""
    state = os.environ.get("XDG_STATE_HOME") or str(Path.home() / ".local/state")
    raw = json.dumps([harness, session_id], ensure_ascii=False, separators=(",", ":"))
    name = hashlib.sha256(("S4-questions:" + raw).encode("utf-8")).hexdigest() + ".questions.json"
    return Path(state) / "hearting" / "human-waits" / name


def _peer():
    spec = importlib.util.spec_from_file_location("prompt_recall_peer", HERE / "peer-message.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _path_name(path) -> str:
    """A path's last name. What follows a closing slash without a Latin letter or digit may be the
    sentence going on (``runs/에서``), so the name before it stays too."""
    names = path.group().rstrip("/").split("/")
    return f" {' '.join(names[-1 if re.search('[0-9A-Za-z]', names[-1]) else -2:])} "


def _address_name(address) -> str:
    """An address's last name; for a numbered page (a pull request) its number and what holds it, and
    for a bare site its host, unless that is this machine."""
    host, _, path = address.group(1).partition("/")
    names = [name for name in re.split("[?#]", path)[0].rstrip(".,;:!'\"").split("/") if name]
    numbers = [at for at, name in enumerate(names) if name.isdigit()]
    if numbers:
        kept = names[max(0, numbers[-1] - 2):numbers[-1]][:1] + ["#" + names[numbers[-1]]]
    else:
        kept = names[-1:] or re.findall(r"\A(?!localhost\b)[^:?#]*[a-z][^:?#]*", host)
    return f" {' '.join(kept)} "


def search_text(prompt: str) -> str:
    """``prompt`` without its wrapping, or ``prompt`` itself when nothing but wrapping is in it.

    A path or an address keeps its last name, the part people and records call it by. A prompt that
    is only an address or an id is searched as it was typed."""
    text = prompt = prompt[:MAX_SEARCH_CHARS]
    for pattern in _FRAMING:
        text = pattern.sub(" ", text)
    text = _ADDRESS.sub(_address_name, text)
    for pattern in _PATHS:
        text = pattern.sub(_path_name, text)
    if len(text) > SHORT_PROMPT_CHARS:
        for pattern in _IDS:
            text = pattern.sub(" ", text)
    return text.strip() if _WORD.search(text) else prompt


def _runtime_blocks_only(prompt: str) -> bool:
    """The harness started this turn for its own background work; the person wrote nothing in it."""
    if not NOTICE_BLOCK.search(prompt):
        return False
    if str(HERE) not in sys.path:
        sys.path.insert(0, str(HERE))
    import session_tidy
    return session_tidy.runtime_turn_source(prompt) in ("notification", "runtime")


def _sealed_by_another_session(harness: str, session_id: str, prompt: str) -> bool:
    """Whether a seal proves that another session sent exactly this text to this one.

    ``prompt_origin`` also names the sender of Claude's own ``<cross-session-message>`` envelope, but
    that has no seal: no fingerprint of its body and no recipient, so anyone can type a whole one. It
    is read as any other prompt, and so is a text whose check breaks."""
    try:
        origin = _peer().prompt_origin(prompt, harness, session_id) or {}
    except Exception:
        return False
    return origin.get("kind") == "peer" and bool(origin.get("transfer_body_sha256"))


# What no seal proves and the person still did not type: a runtime's or another session's mark, a
# command, and the lines Hearting or a harness puts into a window by itself.
_SENT_BY_A_RUNTIME = re.compile(
    r"\A(?:<cross-session-message\b|Another Claude session sent\b[^:\n]*:"
    r"|Automatic continuation \d+/\d+: "                        # ``codex_capacity_resume.message``
    r"|Use the OpenCode adapter realization of portable capability `"   # an OpenCode command's body
    r"|/[A-Za-z][\w-]*(?::[\w-]+)*(?:\s|\Z))")
_CARD_REQUEST_ID = ("Request id:", "요청 식별자:")    # how ``tidy.request.idle``/``.compact`` end
_HEARTING_LINE_CHARS = 100                            # longer than either tidy follow-up


def _card_request(text: str) -> bool:
    """The card request Hearting types for an automatic tidy, by how its message opens."""
    if not any(mark in text for mark in _CARD_REQUEST_ID):
        return False
    messages = json.loads((HERE.parent / "tools/i18n/messages.json").read_text(encoding="utf-8"))["messages"]
    return any(text.startswith(line.partition("{")[0])
               for key in ("tidy.request.idle", "tidy.request.compact") for line in messages[key].values())


def typed_by_person(prompt: str) -> bool:
    """Whether the person typed this input, by its framing (a seal is ``decide``'s to check): not empty,
    not a command, and nothing another session or the runtime sent. Nothing is read from what it says.
    False when a check breaks, so the runtime never speaks to an input it cannot place."""
    try:
        if not prompt.strip():
            return False
        for folder in (str(HERE), str(HERE.parent / "tools")):   # tools: work_intent reads ``fleet``
            if folder not in sys.path:
                sys.path.insert(0, folder)
        text = prompt
        if "</" in text:
            import session_tidy
            if session_tidy.runtime_turn_source(text):
                return False
            text = session_tidy.runtime_prompt_text(text)
        text = text.strip()
        if "(runtime-from:" in text or "HEARTING_RECEIPT_V1" in text or _SENT_BY_A_RUNTIME.match(text):
            return False
        import work_intent
        if not work_intent._human_text(text):
            return False
        if len(text) <= _HEARTING_LINE_CHARS:
            import session_tidy_clear as clear      # it owns the words of its two follow-ups
            if text in (clear.CONTINUE_TEXT, clear.STATUS_ONLY_TEXT):
                return False
        return not _card_request(text)
    except Exception:
        return False


def decide(harness: str, session_id: str, prompt: str, own_words=None):
    """``(action, text)`` as ``answer_recall_query`` defines it, ``action`` ``None`` for the prompt and
    ``"sent"`` for one that a seal proves another session sent. ``own_words`` as it takes it."""
    readable = len(prompt) <= MAX_SEARCH_CHARS
    if readable and _runtime_blocks_only(prompt):
        return "skip", ""
    if readable and SENT_MARK.search(prompt) and _sealed_by_another_session(harness, session_id, prompt):
        return "sent", ""
    trailer = NOTICE_MARK in prompt
    notice = trailer or bool(NOTICE_LINE.match(prompt))
    if not notice and not questions_file(harness, session_id).exists():
        return None, ""
    if str(HERE) not in sys.path:
        sys.path.insert(0, str(HERE))
    import human_wait_state as waits
    origin = None
    if notice and readable:
        peer = _peer()
        origin = peer.prompt_origin(prompt, harness, session_id)
        if origin is None:
            parsed = peer.parse_peer_trailer(prompt, {"harness": harness, "session_id": session_id},
                                             include_ref=True)
            if isinstance(parsed, dict) and parsed.get("source") == "runtime-completion":
                return "skip", ""
    # A notice no seal proves is what the person typed: a secret question may take it.
    action, text = waits.answer_recall_query(harness, session_id, prompt, origin=origin, own_words=own_words)
    if trailer and origin is None and action == "search":
        return None, ""     # a trailer that does not verify gets no question context
    return action, text


def query(harness: str, session_id: str, prompt: str, own_words=None):
    """What the hook is told: ``skip``, ``undecided`` or ``prompt`` with ``""``, or ``search`` or ``sent``
    with the text to search. ``own_words`` as ``decide`` takes it."""
    try:
        action, text = decide(harness, session_id, prompt, own_words)
        if action in ("skip", "undecided"):
            return action, ""
        text = text if action == "search" and text.strip() else search_text(prompt)
    except Exception:
        # The prompt may be a sealed notice, or the answer to a secret question.
        return "undecided", ""
    if action == "sent":
        return "sent", text
    return ("search", text) if text != prompt else ("prompt", "")


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--harness", required=True)
    parser.add_argument("--session-id", default="")
    args = parser.parse_args(argv)
    prompt = sys.stdin.buffer.read().decode("utf-8", "replace")
    own_words = []
    action, text = query(args.harness, args.session_id, prompt, own_words)
    if action in ("search", "prompt") and (own_words or typed_by_person(prompt)):
        sys.stdout.write("typed\n")
    sys.stdout.write(action + "\n" + (text + "\n" if action in ("search", "sent") else ""))
    return 0


if __name__ == "__main__":
    sys.exit(main())
