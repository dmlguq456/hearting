#!/usr/bin/env bash
# Portable D-55 prompt bridge: expose capsule indexes, never record bodies.
set -u

HOOK_DIR="$(CDPATH= cd -- "$(dirname -- "${BASH_SOURCE[0]:-$0}")" && pwd)"
AGENT_HOME="${AGENT_HOME:-$("$HOOK_DIR/../utilities/agent-home.sh" 2>/dev/null || true)}"
MEM_PY="${MEM_PY:-$AGENT_HOME/tools/memory/mem.py}"

usage() {
  cat <<'EOF'
usage: mem-recall-inject.sh [--prompt TEXT --cwd DIR]
                            [--session-id ID] [--turn-id ID]
                            [--runtime NAME] [--format text|hook-json]
                            [--subagent]

Without arguments, reads a UserPromptSubmit hook payload from stdin and emits
hookSpecificOutput.additionalContext only when capsule candidates exist.
EOF
}

is_worker() {
  [ "${AGENT_SESSION_ROLE:-}" = worker ] \
    || [ "${AGENT_DISPATCH_CHILD:-}" = 1 ] \
    || [ -n "${AGENT_DISPATCH_DEPTH:-}" ] \
    || [ -n "${OPENCODE_DISPATCH_SLUG:-}" ] \
    || [ "${FLEET_TITLE_REFRESH:-}" = 1 ]
}

if [ "${1:-}" = -h ] || [ "${1:-}" = --help ]; then
  usage
  exit 0
fi

if is_worker; then
  [ "$#" -gt 0 ] || cat >/dev/null 2>&1 || true
  exit 0
fi

EVENT=UserPromptSubmit
PROMPT=
CWD=
SID=
TURN=
RUNTIME=claude
FORMAT=hook-json

if [ "$#" -eq 0 ]; then
  fields=()
  while IFS= read -r -d '' field; do fields+=("$field"); done < <(
    HOOK_DIR="$HOOK_DIR" AGENT_HOME="$AGENT_HOME" "${HEARTING_PYTHON:-python3}" -c '
import json, os, sys
try:
    value = json.load(sys.stdin)
except Exception:
    value = {}
if not isinstance(value, dict):
    value = {}
def nested(obj, names):
    for name in names:
        item = obj.get(name)
        if isinstance(item, str) and item:
            return item
    for key in ("context", "workspace", "session", "payload", "event", "input", "data"):
        item = obj.get(key)
        if isinstance(item, dict):
            found = nested(item, names)
            if found:
                return found
    return ""
def transcript_turn(path):
    # One definition of "the current turn" (route-guard-recovery D1/D8):
    # this used to reimplement the guard`s transcript scan and skipped a
    # different set of rows (no isMeta/isCompactSummary skip), so a
    # candidate-probe receipt written here and checked by the guard disagreed
    # on the current turn for any prompt followed by an attachment row.
    if not path:
        return ""
    hook_dir = os.environ.get("HOOK_DIR", "")
    agent_home = os.environ.get("AGENT_HOME", "")
    for base in (hook_dir and os.path.join(hook_dir, "..", "utilities"),
                 agent_home and os.path.join(agent_home, "utilities")):
        if not base or base in sys.path:
            continue
        sys.path.insert(0, base)
        try:
            from transcript_turn import transcript_turn_id
        except ImportError:
            sys.path.remove(base)
            continue
        return transcript_turn_id(path)
    return ""
turn = nested(value, ("turn_id", "turnID", "message_id", "messageID"))
if not turn:
    turn = transcript_turn(nested(value, ("transcript_path", "transcriptPath")))
items = (
    nested(value, ("hook_event_name", "hookEventName")),
    nested(value, ("prompt",)),
    nested(value, ("cwd", "working_directory", "workingDirectory")),
    nested(value, ("session_id", "sessionID", "thread_id", "threadID")),
    turn,
)
sys.stdout.buffer.write(b"\0".join(item.encode("utf-8", "replace") for item in items) + b"\0")
' 2>/dev/null
  )
  [ "${#fields[@]}" -eq 5 ] || exit 0
  EVENT=${fields[0]}
  PROMPT=${fields[1]}
  CWD=${fields[2]}
  SID=${fields[3]}
  TURN=${fields[4]}
else
  FORMAT=text
  RUNTIME=unknown
  while [ "$#" -gt 0 ]; do
    case "$1" in
      --prompt) [ "$#" -ge 2 ] || exit 64; PROMPT=$2; shift 2 ;;
      --cwd) [ "$#" -ge 2 ] || exit 64; CWD=$2; shift 2 ;;
      --session-id) [ "$#" -ge 2 ] || exit 64; SID=$2; shift 2 ;;
      --turn-id) [ "$#" -ge 2 ] || exit 64; TURN=$2; shift 2 ;;
      --subagent) SUBAGENT=1; shift ;;  # OpenCode passes it for a child session: nobody typed its prompt
      --runtime) [ "$#" -ge 2 ] || exit 64; RUNTIME=$2; shift 2 ;;
      --format)
        [ "$#" -ge 2 ] || exit 64
        case "$2" in text|hook-json) FORMAT=$2 ;; *) exit 64 ;; esac
        shift 2
        ;;
      *) usage >&2; exit 64 ;;
    esac
  done
fi

[ "$EVENT" = UserPromptSubmit ] || exit 0
[ -n "$PROMPT" ] && [ -n "$CWD" ] && [ -f "$MEM_PY" ] || exit 0

# What to search (memory-system D-55, D-55a, utilities/prompt_recall_query.py): a prompt
# that answers this session's own registered question searches with that question
# and the answer, sealed by Hearting or typed by the person; a runtime notice that is
# no answer, and an answer to a secret question, search nothing; any other prompt is
# searched without its wrapping, and one that a seal proves another session sent is
# offered open work only (--sent). The helper only reads; when it fails or cannot tell,
# nothing is searched, since the prompt may be the answer to a secret question, and
# mem.py, given no query, notes one candidate-probe-error event. A first line ``typed``
# says the person typed this input, or wrote words of their own in the panel answer it
# carries; only then does mem.py add its line on recording a standing correction
# (--typed, D-109).
HELPER=$AGENT_HOME/utilities/prompt_recall_query.py
[ -f "$HELPER" ] || HELPER=$HOOK_DIR/../utilities/prompt_recall_query.py  # the one this hook came with
DECISION=$(printf '%s' "$PROMPT" | AGENT_HOME="$AGENT_HOME" "${HEARTING_PYTHON:-python3}" \
  "$HELPER" --harness "$RUNTIME" --session-id "${SID:-}" 2>/dev/null) \
  || DECISION=undecided
NL='
'
SENT=
TYPED=
case "$DECISION" in "typed$NL"*) TYPED=1; DECISION=${DECISION#"typed$NL"} ;; esac
case "$DECISION" in
  skip) exit 0 ;;
  "search$NL"*) QUERY=${DECISION#"search$NL"} ;;
  "sent$NL"*) QUERY=${DECISION#"sent$NL"}; SENT=1 ;;
  prompt) QUERY=$PROMPT ;;
  *) QUERY= ;;
esac

args=(candidates --runtime "$RUNTIME" --session-id "${SID:-memory-prompt-hook}")
[ -z "$TURN" ] || args+=(--turn-id "$TURN")
[ "$FORMAT" = hook-json ] && args+=(--hook)
[ -z "$SENT" ] || args+=(--sent)
[ -z "$TYPED" ] || [ -n "${SUBAGENT:-}" ] || args+=(--typed)  # a child session's prompt is its parent agent's text
[ -z "$QUERY" ] || args+=(-- "$QUERY")  # a prompt may start with a dash

(cd "$CWD" 2>/dev/null && "${HEARTING_PYTHON:-python3}" "$MEM_PY" "${args[@]}") 2>/dev/null || true
exit 0
