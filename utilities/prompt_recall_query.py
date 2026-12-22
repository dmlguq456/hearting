#!/usr/bin/env python3
"""What the prompt-time memory probe searches for one prompt (memory-system D-55a).

``hooks/mem-recall-inject.sh`` runs this once per eligible main prompt, before
``mem.py candidates``, with the prompt on standard input. It prints one of:

- ``prompt``: search the prompt as it is (the earlier behavior);
- ``skip``: search nothing (a sealed runtime notice that is not an answer, or an
  answer to a secret question);
- ``search`` then a newline and the text to search: the prompt answers this
  session's own registered question, and the text is that question and the answer.

The decision is ``human_wait_state.answer_recall_query``; this file only supplies
the sealed-transfer provenance (``peer-message.prompt_origin``) and stays cheap for
the common prompt: with no runtime trailer and no question file for the session it
imports nothing else. It reads only; it never acknowledges, completes or writes.
"""
from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import os
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
NOTICE_MARK = "(runtime-from:"
MAX_PROMPT_BYTES = 256 * 1024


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


def decide(harness: str, session_id: str, prompt: str):
    """``(action, text)`` as ``answer_recall_query`` defines it, ``action`` ``None`` for the prompt."""
    notice = NOTICE_MARK in prompt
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


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--harness", required=True)
    parser.add_argument("--session-id", default="")
    args = parser.parse_args(argv)
    raw = sys.stdin.buffer.read(MAX_PROMPT_BYTES + 1)
    if len(raw) > MAX_PROMPT_BYTES:
        print("prompt")
        return 0
    prompt = raw.decode("utf-8", "replace")
    try:
        action, text = decide(args.harness, args.session_id, prompt)
    except Exception:
        # Fail open exactly as before: a sealed notice is still not searched.
        action, text = ("skip", "") if NOTICE_MARK in prompt else (None, "")
    if action == "search" and text.strip():
        sys.stdout.write("search\n" + text + "\n")
    elif action == "skip":
        print("skip")
    else:
        print("prompt")
    return 0


if __name__ == "__main__":
    sys.exit(main())
