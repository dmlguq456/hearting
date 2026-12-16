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
! grep -q 'private-body-marker' "$TMP/cli.out"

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

# The declared non-English reply language leads every main-session input, once,
# with or without candidates. No declaration or English adds nothing.
run_hook() { # <language> <prompt> <name> [NAME=VALUE]
  printf '{"hook_event_name":"UserPromptSubmit","prompt":"%s","cwd":"%s","session_id":"lang-%s","turn_id":"turn-%s"}\n' \
    "$2" "$TMP/project" "$3" "$3" \
    | env AGENT_HOME="$ROOT" FLEET_NOW_LANG="$1" "${4:-LANG_CASE=1}" "$HOOK" > "$TMP/$3.out"
}
run_hook ko 'prompt candidate' ko-hit
run_hook korean 'zzqx unrelated words' ko-miss
run_hook ko 'peer finished (runtime-from: unverified)' ko-runtime
run_hook japanese 'zzqx unrelated words' ja
run_hook '' 'prompt candidate' none-hit
run_hook '' 'zzqx unrelated words' none-miss
run_hook en 'prompt candidate' en-hit
run_hook en-US 'zzqx unrelated words' en-miss
run_hook ko 'prompt candidate' ko-worker AGENT_SESSION_ROLE=worker
run_hook ko 'prompt candidate' ko-child AGENT_DISPATCH_DEPTH=1
python3 - "$TMP" <<'PY'
import json, pathlib, sys
tmp = pathlib.Path(sys.argv[1])
def context(name):
    return json.loads((tmp / f"{name}.out").read_text(encoding="utf-8"))["hookSpecificOutput"]["additionalContext"]
line = "사람에게 보이는 글은 한국어로 씁니다"
hit = context("ko-hit")
assert hit.startswith(line) and hit.count(line) == 1 and "Prompt candidate headline" in hit, hit
for name in ("ko-miss", "ko-runtime"):
    only = context(name)
    assert only.startswith(line) and only.count(line) == 1 and "\n" not in only, (name, only)
assert context("ja").startswith("Write everything the person sees in japanese"), context("ja")
for name in ("none-hit", "en-hit"):
    plain = context(name)
    assert plain.startswith("# Memory candidates") and "Write everything" not in plain, (name, plain)
for name in ("none-miss", "en-miss", "ko-worker", "ko-child"):
    assert (tmp / f"{name}.out").read_bytes() == b"", name
PY
FLEET_NOW_LANG=ko AGENT_HOME="$ROOT" "$HOOK" --prompt 'prompt candidate' --cwd "$TMP/project" \
  --session-id cli-ko --runtime test --format text > "$TMP/cli-ko.out"
[ "$(grep -c '사람에게 보이는 글은 한국어로' "$TMP/cli-ko.out")" = 1 ]
grep -q 'Prompt candidate headline' "$TMP/cli-ko.out"
FLEET_NOW_LANG=ko AGENT_HOME="$ROOT" "$HOOK" --prompt 'prompt candidate' --cwd "$TMP/project" \
  --session-id cli-sub --runtime opencode --format text --subagent > "$TMP/cli-sub.out"
grep -q 'Prompt candidate headline' "$TMP/cli-sub.out"
! grep -q '사람에게 보이는 글' "$TMP/cli-sub.out"

"$HOOK" --help | grep -q 'capsule candidates'
echo 'memory recall prompt bridge: PASS'
