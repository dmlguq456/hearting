#!/usr/bin/env python3
"""What a finished shell command left to say: the shared index-lock diagnosis (Claude, Codex) and, for Claude,
the notes of the Read and Edit hooks (utilities/shell_file_use.py; Codex asks for them in its own read bridge)."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "utilities"))
import git_index_lock


def file_use_notes(payload: dict) -> str:
    given = payload.get("tool_input")
    if payload.get("tool_name") != "Bash" or not isinstance(given, dict):
        return ""
    try:
        import shell_file_use
    except ImportError:  # a partial tree without it
        return ""
    return shell_file_use.observe(given.get("command"), payload.get("tool_response") or payload.get("error"), payload.get("cwd"),
                                  payload.get("session_id") or "", payload.get("agent_id") or "", payload.get("duration_ms"))


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--harness", choices=("codex", "claude"), required=True)
    args = parser.parse_args()
    try:
        payload = json.load(sys.stdin)
        if not isinstance(payload, dict):
            return 0
        event = payload.get("hook_event_name")
        if event not in {"PostToolUse", "PostToolUseFailure"}:
            return 0
        result = git_index_lock.diagnose_hook_payload(payload, args.harness)
    except (OSError, ValueError, TypeError, UnicodeError):
        return 0
    said = [result["message"]] if result and result.get("state") != "unbound" else []
    if args.harness == "claude":
        said.append(file_use_notes(payload))
    text = "\n".join(filter(None, said))
    if not text:
        return 0
    print(json.dumps({
        "hookSpecificOutput": {
            "hookEventName": event,
            "additionalContext": text,
        }
    }, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
