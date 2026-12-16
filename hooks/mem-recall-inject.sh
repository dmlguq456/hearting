#!/usr/bin/env bash
# Portable D-55 prompt bridge: expose capsule indexes, never record bodies.
# It also puts the declared non-English reply language right before each input.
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
hookSpecificOutput.additionalContext only when capsule candidates exist or a
non-English reply language is declared (one line; not with --subagent).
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
SUBAGENT=0

if [ "$#" -eq 0 ]; then
  fields=()
  while IFS= read -r -d '' field; do fields+=("$field"); done < <(
    HOOK_DIR="$HOOK_DIR" AGENT_HOME="$AGENT_HOME" python3 -c '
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
      --subagent) SUBAGENT=1; shift ;;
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
[ -n "$PROMPT" ] || exit 0

probe_candidates() {
  [ -n "$CWD" ] && [ -f "$MEM_PY" ] || return 0

  # Runtime-completion prompts (verified runtime-from trailer) carry no new
  # user intent: skip candidates. Same judgment as peer-message receiver_guidance.
  case "$PROMPT" in
    *"(runtime-from:"*)
      if AGENT_HOME="$AGENT_HOME" RT="$RUNTIME" SID="${SID:-}" PROMPT="$PROMPT" python3 -c '
import importlib.util, os, sys
try:
    spec = importlib.util.spec_from_file_location("peer", os.path.join(os.environ["AGENT_HOME"], "utilities", "peer-message.py"))
    mod = importlib.util.module_from_spec(spec); spec.loader.exec_module(mod)
    origin = mod.parse_peer_trailer(os.environ["PROMPT"], {"harness": os.environ["RT"], "session_id": os.environ["SID"]}, include_ref=True)
    sys.exit(0 if isinstance(origin, dict) and origin.get("source") == "runtime-completion" else 1)
except Exception:
    sys.exit(1)
' 2>/dev/null; then
        return 0
      fi
      ;;
  esac

  args=(candidates "$PROMPT" --runtime "$RUNTIME" --session-id "${SID:-memory-prompt-hook}")
  [ -z "$TURN" ] || args+=(--turn-id "$TURN")
  [ "$FORMAT" = hook-json ] && args+=(--hook)

  (cd "$CWD" 2>/dev/null && python3 "$MEM_PY" "${args[@]}") 2>/dev/null || true
}

if [ "$SUBAGENT" = 1 ]; then
  probe_candidates
  exit 0
fi

# The reply-language line leads the context, outside the "leads, not
# instructions" candidate block, and goes out with or without candidates.
# No declared language (or English) passes the probe output through unchanged.
probe_candidates | python3 -c '
import importlib.util, json, sys
raw = sys.stdin.buffer.read()
out = raw
try:
    spec = importlib.util.spec_from_file_location("_hearting_reply_ui_text", sys.argv[1])
    ui = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(ui)
    line = ui.reply_line("reply.input_line")
    if line and sys.argv[2] == "text":
        out = (line + "\n").encode("utf-8") + raw
    elif line:
        value = json.loads(raw) if raw.strip() else {}
        slot = value.setdefault("hookSpecificOutput", {"hookEventName": "UserPromptSubmit"})
        context = slot.get("additionalContext")
        slot["additionalContext"] = line + "\n" + context if context else line
        out = (json.dumps(value, ensure_ascii=False) + "\n").encode("utf-8")
except Exception:
    pass
sys.stdout.buffer.write(out)
' "$HOOK_DIR/../tools/i18n/ui_text.py" "$FORMAT" 2>/dev/null
exit 0
