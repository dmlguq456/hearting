#!/usr/bin/env python3
"""What the prompt-time memory probe searches for one prompt (memory-system D-55, D-55a).

``hooks/mem-recall-inject.sh`` runs this once per eligible main prompt, before
``mem.py candidates``, with the prompt on standard input. It prints one of:

- ``skip``: search nothing (a runtime notice that is not an answer, or an answer
  to a secret question);
- ``search`` then a newline and the text to search: for an answer to this session's
  own registered question, that question and the answer; for any other prompt whose
  wrapping says nothing about its subject, the prompt without it (``search_text``);
- ``prompt``: search the prompt as it is (nothing to take off, or nothing else in it).

Which prompts answer a question is ``human_wait_state.answer_recall_query``; this file
supplies the sealed-transfer provenance (``peer-message.prompt_origin``) and stays cheap
for the common prompt: with no runtime text and no question file for the session it
imports nothing else. It reads only; it never acknowledges, completes or writes.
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
# Blocks a harness writes for its own background work (``session_tidy.runtime_turn_source``).
NOTICE_BLOCK = re.compile(r"<(?:task-notification|subagent_notification|subagent|shell|system-reminder)\b")
MAX_PROMPT_BYTES = 256 * 1024
MAX_SEARCH_CHARS = 16000            # what ``mem.py candidates`` reads of a query

# What wraps a message without saying what it is about. The words inside a paste or a peer
# message stay. Only forms Hearting or a harness writes are taken for framing.
_FRAMING = tuple(map(re.compile, (
    r"</?(?:pasted_content|cross-session-message|agent-message)\b[^>\n]*>",
    r"\A\s*\[지연 전달 [^\]\n]*\] \(ref [0-9a-f]{8}\)\n",
    r"\((?:peer|runtime)-from:[^)\n]*\)",
    r"HEARTING_RECEIPT_V1 \S+ [0-9a-f]+",
    r"(?<![\w)\]])(?<!— )\[(?:[0-9a-f]{2}|\?)(?:\s*[→·]\s*(?:[0-9a-f]{2}|\?))*\]",
    r"\[요청(?: 답)? rq-[0-9a-f]+\]",
    r"(?:본문|열기): hearting run peer-steward show \S+(?: --report \d+)?",
    r"https?://[^\s)>\]\u0080-\uffff]+",
)))
_SIGN = re.compile(r"\s*— \[(?:[0-9a-f]{2}|\?)\]")      # a peer message's last line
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


def search_text(prompt: str) -> str:
    """``prompt`` without its wrapping, or ``prompt`` itself when nothing but wrapping is in it.

    A path keeps its last name, the part people and records call it by. A prompt that is only an
    address or an id is searched as it was typed."""
    text = prompt = prompt[:MAX_SEARCH_CHARS]
    for pattern in _FRAMING:
        text = pattern.sub(" ", text)
    lines = text.splitlines()
    while lines and (not lines[-1].strip() or _SIGN.match(lines[-1])):
        lines.pop()
    text = "\n".join(lines)
    for pattern in _PATHS:
        text = pattern.sub(lambda path: f" {path.group().rstrip('/').rsplit('/', 1)[-1]} ", text)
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


def decide(harness: str, session_id: str, prompt: str):
    """``(action, text)`` as ``answer_recall_query`` defines it, ``action`` ``None`` for the prompt."""
    if _runtime_blocks_only(prompt):
        return "skip", ""
    notice = NOTICE_MARK in prompt or bool(NOTICE_LINE.match(prompt))
    if not notice and not questions_file(harness, session_id).exists():
        return None, ""
    if str(HERE) not in sys.path:
        sys.path.insert(0, str(HERE))
    import human_wait_state as waits
    origin = None
    if notice:
        peer = _peer()
        origin = peer.prompt_origin(prompt, harness, session_id)
        if origin is None:
            parsed = peer.parse_peer_trailer(prompt, {"harness": harness, "session_id": session_id},
                                             include_ref=True)
            if isinstance(parsed, dict) and parsed.get("source") == "runtime-completion":
                return "skip", ""
            # A trailer that does not verify is not the person's direct answer either.
            return None, ""
    return waits.answer_recall_query(harness, session_id, prompt, origin=origin)


def query(harness: str, session_id: str, prompt: str):
    """What the hook is told: ``("skip", "")``, ``("search", text)`` or ``("prompt", "")``."""
    try:
        action, text = decide(harness, session_id, prompt)
    except Exception:
        # Fail open exactly as before: a sealed notice is still not searched.
        action, text = ("skip", "") if NOTICE_MARK in prompt else (None, "")
    if action == "skip" or (action == "search" and text.strip()):
        return action, text
    text = search_text(prompt)
    return ("search", text) if text != prompt else ("prompt", "")


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--harness", required=True)
    parser.add_argument("--session-id", default="")
    args = parser.parse_args(argv)
    raw = sys.stdin.buffer.read(MAX_PROMPT_BYTES + 1)
    if len(raw) > MAX_PROMPT_BYTES:
        print("prompt")
        return 0
    action, text = query(args.harness, args.session_id, raw.decode("utf-8", "replace"))
    sys.stdout.write(action + "\n" + (text + "\n" if action == "search" else ""))
    return 0


if __name__ == "__main__":
    sys.exit(main())
