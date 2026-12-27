#!/usr/bin/env bash
# A direct run re-enters under tools/run-tests.py isolation (no real HOME, state, herdr or tmux).
[ -n "${HEARTING_TEST_ISOLATED:-}" ] || exec python3 "$(dirname -- "$0")/../tools/run-tests.py" --direct-run bash "$0" "$@"
set -euo pipefail

ROOT=$(git rev-parse --show-toplevel)
HOOK="$ROOT/hooks/mem-recall-inject.sh"
MEM="$ROOT/tools/memory/mem.py"
TMP=$(mktemp -d)
trap 'rm -rf "$TMP"' EXIT
export MEM_STORE="$TMP/store"
export MEM_RECALL_EVENTS="$TMP/events.jsonl"
export MEM_RECALL_RECEIPTS="$TMP/receipts"
export MEM_PY="$MEM"
mkdir -p "$MEM_STORE" "$TMP/project"
(cd "$TMP/project" && python3 "$MEM" add durable decision \
  'This durable record keeps private-body-marker out of prompt context' --headline 'Prompt candidate headline' \
  --alias 'prompt candidate' >/dev/null)

printf '{"hook_event_name":"UserPromptSubmit","prompt":"prompt candidate","cwd":"%s","session_id":"hook-session","turn_id":"turn-1"}\n' "$TMP/project" \
  | "$HOOK" > "$TMP/hook.out"
python3 - "$TMP/hook.out" <<'PY'
import json, sys
value=json.load(open(sys.argv[1], encoding="utf-8"))
context=value["hookSpecificOutput"]["additionalContext"]
assert "Prompt candidate headline" in context
assert "private-body-marker" not in context
PY

"$HOOK" --prompt 'prompt candidate' --cwd "$TMP/project" --session-id cli-session \
  --turn-id cli-turn --runtime test --format text > "$TMP/cli.out"
grep -q 'Prompt candidate headline' "$TMP/cli.out"
[ "$(grep -c 'private-body-marker' "$TMP/cli.out" || true)" = 0 ]   # `! grep` would not stop a `set -e` script

printf '%s\n' \
  '{"type":"user","uuid":"claude-user-turn","message":{"role":"user","content":"prompt candidate"}}' \
  '{"type":"assistant","uuid":"claude-assistant-turn","message":{"role":"assistant","content":"reply"}}' \
  > "$TMP/transcript.jsonl"
printf '{"hook_event_name":"UserPromptSubmit","prompt":"prompt candidate","cwd":"%s","session_id":"claude-session","transcript_path":"%s"}\n' \
  "$TMP/project" "$TMP/transcript.jsonl" | "$HOOK" > "$TMP/transcript-hook.out"
python3 - "$MEM_RECALL_RECEIPTS" <<'PY'
import hashlib, json, pathlib, sys
key=hashlib.sha256(b"memory-recall-opportunity-v1\0claude-session").hexdigest()
value=json.loads((pathlib.Path(sys.argv[1]) / f"{key}.json").read_text())
expected=hashlib.sha256(b"memory-recall-turn-v1\0transcript-user:claude-user-turn").hexdigest()
assert value["turn_digest"] == expected
PY

# D1/D8: a queued follow-up during work leaves `tool_result`/`isMeta`/
# `attachment` rows after the real prompt row; the hook and the route guard
# used to compute "the current turn" with two different scans and disagreed
# (34 of 55 `recall-opportunity-turn-mismatch` denials over 30 days traced to
# this). Both now import `utilities/transcript_turn.py`, so prove they land
# on the identical row for the identical file.
printf '%s\n' \
  '{"type":"user","uuid":"real-user-turn","message":{"role":"user","content":"prompt candidate"}}' \
  '{"type":"assistant","uuid":"assistant-reply","message":{"role":"assistant","content":"working on it"}}' \
  '{"type":"user","uuid":"tool-result-row","message":{"role":"user","content":[{"type":"tool_result","content":"ok"}]}}' \
  '{"type":"user","uuid":"meta-row","isMeta":true,"message":{"role":"user","content":"attachment context"}}' \
  '{"type":"attachment","uuid":"queued-row","message":{"role":"user","content":"queued follow-up"}}' \
  > "$TMP/mixed-transcript.jsonl"
printf '{"hook_event_name":"UserPromptSubmit","prompt":"prompt candidate","cwd":"%s","session_id":"mixed-session","transcript_path":"%s"}\n' \
  "$TMP/project" "$TMP/mixed-transcript.jsonl" | "$HOOK" > "$TMP/mixed-hook.out"
python3 - "$MEM_RECALL_RECEIPTS" "$ROOT" "$TMP/mixed-transcript.jsonl" <<'PY'
import hashlib, json, pathlib, sys
receipts, root, transcript = pathlib.Path(sys.argv[1]), pathlib.Path(sys.argv[2]), sys.argv[3]
key = hashlib.sha256(b"memory-recall-opportunity-v1\0mixed-session").hexdigest()
value = json.loads((receipts / f"{key}.json").read_text())
sys.path.insert(0, str(root / "utilities"))
from transcript_turn import transcript_turn_id
guard_turn = transcript_turn_id(transcript)
assert guard_turn == "transcript-user:real-user-turn", guard_turn
expected = hashlib.sha256(b"memory-recall-turn-v1\0" + guard_turn.encode()).hexdigest()
assert value["turn_digest"] == expected, (value["turn_digest"], expected)
PY

printf 'not json' | "$HOOK" > "$TMP/malformed.out" 2> "$TMP/malformed.err"
[ ! -s "$TMP/malformed.out" ] && [ ! -s "$TMP/malformed.err" ]

printf '{"hook_event_name":"UserPromptSubmit","prompt":"prompt candidate","cwd":"%s"}\n' "$TMP/project" \
  | AGENT_SESSION_ROLE=worker "$HOOK" > "$TMP/worker.out"
[ ! -s "$TMP/worker.out" ]

# A child session's prompt is its parent agent's text, not the person's: its candidates as before,
# and no line on recording a standing correction (D-109).
"$HOOK" --prompt 'prompt candidate' --cwd "$TMP/project" --session-id child-session \
  --turn-id child-turn --runtime test --format text --subagent > "$TMP/child.out"
grep -q 'Prompt candidate headline' "$TMP/child.out"
[ "$(grep -c 'record it before going on' "$TMP/child.out" || true)" = 0 ]   # `! grep` would not stop a `set -e` script
"$HOOK" --prompt 'prompt candidate' --cwd "$TMP/project" --session-id typed-session \
  --turn-id typed-turn --runtime test --format text > "$TMP/typed.out"
grep -q 'record it before going on' "$TMP/typed.out"

# A declared non-English language adds nothing: with no candidates, a typed input gets only the
# line on recording a standing correction (D-109), and an input nobody typed gets no output.
printf '{"hook_event_name":"UserPromptSubmit","prompt":"zzqx unrelated words","cwd":"%s","session_id":"ko-miss","turn_id":"turn-ko"}\n' \
  "$TMP/project" | AGENT_HOME="$ROOT" FLEET_NOW_LANG=ko "$HOOK" > "$TMP/ko-miss.out"
python3 - "$TMP/ko-miss.out" <<'PY'
import json, sys
context = json.load(open(sys.argv[1], encoding="utf-8"))["hookSpecificOutput"]["additionalContext"]
assert context.startswith("If this message sets or corrects how to work from now on"), context
assert "\n" not in context and 'mem add durable preference "<rule>"' in context, context
PY
printf '{"hook_event_name":"UserPromptSubmit","prompt":"/clear","cwd":"%s","session_id":"ko-cmd","turn_id":"turn-cmd"}\n' \
  "$TMP/project" | AGENT_HOME="$ROOT" "$HOOK" > "$TMP/cmd.out"
[ ! -s "$TMP/cmd.out" ]

"$HOOK" --help | grep -q 'capsule candidates'
echo 'memory recall prompt bridge: PASS'
