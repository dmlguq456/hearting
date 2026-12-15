#!/usr/bin/env bash
# Custom statusline (의존성 없음, python3 로 stdin JSON 파싱).
# 표시: 디렉토리 │ git 브랜치 │ context │ 모델·effort + 5h/7d 사용량 (세로선 파티션).
# 입력: stdin JSON (Claude Code statusLine schema). 출력: 한 줄.
# 5h/7d 사용량 = stdin 의 rate_limits.{five_hour,seven_day}.used_percentage — /usage 와 동일한 공식 값.
# context     = stdin 의 context_window.used_percentage (공식 값), or the same callback's
# current_usage/context_window_size pair. Missing native window means an empty reading.
set -euo pipefail
_AGENT_HOME_EXPLICIT=0
[ -n "${AGENT_HOME:-}" ] && _AGENT_HOME_EXPLICIT=1
AGENT_HOME="${AGENT_HOME:-${CLAUDE_HOME:-$HOME/.claude}}"
# 상태 파일(.statusline-last*.json, .statusline/<sid>.json)은 Claude Code 설정 홈에 쓴다.
# AGENT_HOME이 관리형 릴리즈 트리(~/.local/share/hearting/releases/vX)를 가리키는 세션에서
# 여기에 쓰면 릴리즈 digest가 봉인값과 어긋나 세 런타임 projection이 cache-stale로 고정되고
# (2026-09-16 실측), 읽는 쪽(tools/fleet/collectors, utilities/harness-capacity.py)은
# CLAUDE_CONFIG_DIR/~/.claude만 보므로 tap도 유실된다. 도구 조회(session_handle.py,
# refresh_title.py)만 AGENT_HOME을 쓴다.
SL_STATE_HOME="${CLAUDE_CONFIG_DIR:-$HOME/.claude}"
# Bytecode beside an immutable release would break "byte-identical to the release
# it was built from"; keep the cache, put it in state (same rule as harness.sh).
if [ -z "${PYTHONPYCACHEPREFIX:-}" ] && [ -z "${PYTHONDONTWRITEBYTECODE:-}" ]; then
  _state_root=${HARNESS_STATE_ROOT:-${XDG_STATE_HOME:+$XDG_STATE_HOME/hearting}}
  if [ -z "$_state_root" ] && [ -n "${HOME:-}" ]; then
    _state_root=$HOME/.local/state/hearting
  fi
  if [ -n "$_state_root" ]; then
    export PYTHONPYCACHEPREFIX="$_state_root/pycache"
  fi
  unset _state_root
fi
input=$(cat)
if [ -n "${HEARTING_SHELL_SOCKET:-}" ] && [ -z "${HEARTING_SHELL_INITIAL_REFRESH:-}" ]; then
  export HEARTING_STATUS_OBSERVED_AT="${EPOCHREALTIME:-$(date +%s.%N)}"
fi
if [ -n "${HEARTING_SHELL_SOCKET:-}" ] && [ -z "${HEARTING_SHELL_INITIAL_REFRESH:-}" ]; then
  first_helper="$AGENT_HOME/tools/fleet/session_line.py"
  [ -f "$first_helper" ] || first_helper="$(dirname "${BASH_SOURCE[0]}")/../../tools/fleet/session_line.py"
  if [ -f "$first_helper" ] && printf '%s' "$input" | HEARTING_STATUS_CALLER_PID="$PPID" python3 -c '
import json,os,sys
from pathlib import Path
sys.path.insert(0,str(Path(sys.argv[1]).resolve().parents[1]))
from fleet.session_line import claude_first_statusline
line=claude_first_statusline(json.load(sys.stdin),os.environ,sys.argv[2])
if line is None:raise SystemExit(75)
print(line)
' "$first_helper" "${BASH_SOURCE[0]}"; then
    exit 0
  fi
fi
printf '%s' "$input" > "$SL_STATE_HOME/.statusline-last.json" 2>/dev/null || true  # 디버그·필드 탐사용 (최신 입력 1건)

eval "$(printf '%s' "$input" | python3 -c '
import sys, json, shlex, math
try: d = json.load(sys.stdin)
except Exception: d = {}
cwd = d.get("cwd") or (d.get("workspace") or {}).get("current_dir") or "."
m = d.get("model") or {}
model = m.get("display_name") or m.get("id") or "?"
mid = (m.get("id") or "").lower()
effort = ((d.get("effort") or {}).get("level") or "")  # reasoning effort: low|medium|high|xhigh|max
sid = d.get("session_id") or ""
tpath = d.get("transcript_path") or ""
rl = d.get("rate_limits") or {}
def rlpct(k):
    v = (rl.get(k) or {}).get("used_percentage")
    return str(int(v)) if isinstance(v, (int, float)) else ""
import time
def rlrem(k):
    rs = (rl.get(k) or {}).get("resets_at")
    if not isinstance(rs, (int, float)): return ""
    s = int(rs - time.time())
    if s <= 0: return ""
    # The spaced form the shell panel and Fleet write: 45m, 3h 20m, 3d 0h.
    dd, r = divmod(s, 86400); hh, r = divmod(r, 3600); mm = r // 60
    return f"{dd}d {hh}h" if dd else (f"{hh}h {mm}m" if hh else f"{mm}m")
# per-model 사용량 버킷 → "fable:57 opus:12" 꼴. 두 스키마 모두 수용 (2.1.198 번들 확인):
#  1. named 형제 키: seven_day_opus/sonnet · seven_day_overage_included("Fable 5 limit") · oauth_apps
#  2. model_scoped 배열: [{display_name:"Fable", utilization:0..1, resets_at:str}]
ms_parts = []
for k, lbl in (("seven_day_opus", "opus"), ("seven_day_sonnet", "sonnet"),
               ("seven_day_overage_included", "fable"), ("seven_day_oauth_apps", "apps")):
    v = (rl.get(k) or {}).get("used_percentage")
    if isinstance(v, (int, float)):
        ms_parts.append(f"{lbl}:{round(v)}")
for e in (rl.get("model_scoped") or []):
    if not isinstance(e, dict): continue
    u = e.get("utilization")
    if not isinstance(u, (int, float)): continue
    lbl = (e.get("display_name") or "model").split()[0].lower()
    if not any(p.startswith(lbl + ":") for p in ms_parts):
        ms_parts.append(f"{lbl}:{round(u * 100)}")
cwin = d.get("context_window") or {}
cw = cwin.get("current_usage") or {}
def token_count(value):
    return int(value) if isinstance(value, (int, float)) and not isinstance(value, bool) \
        and math.isfinite(value) and value >= 0 else None
parts = [token_count(cw.get(key)) for key in (
    "input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")]
# used_percentage/context_window_size are raw values from this callback. Model ids and
# catalogue defaults are not capacity evidence.
up = cwin.get("used_percentage")
win = cwin.get("context_window_size")
# Half-up and no ceiling: the shell panel and Fleet (session_line._percent) read the same
# callback value this way, so the bottom line and the panel of a window show one number.
if isinstance(up, (int, float)) and not isinstance(up, bool) and math.isfinite(up) and up >= 0:
    cpct = int(math.floor(up + 0.5))
elif (all(value is not None for value in parts)
      and isinstance(win, (int, float)) and not isinstance(win, bool)
      and math.isfinite(win) and win > 0):
    cpct = int(math.floor(100 * sum(parts) / win + 0.5))
else:
    cpct = -1
print("S_CWD=" + shlex.quote(cwd))
print("S_PROJECT_DIR=" + shlex.quote((d.get("workspace") or {}).get("project_dir") or cwd))
print("S_MS=" + shlex.quote(" ".join(ms_parts)))
print("S_MODEL=" + shlex.quote(model))
print("S_EFFORT=" + shlex.quote(effort))
print("S_SID=" + shlex.quote(sid))
print("S_TRANSCRIPT=" + shlex.quote(tpath))
print("S_5H=" + shlex.quote(rlpct("five_hour")))
print("S_7D=" + shlex.quote(rlpct("seven_day")))
print("S_5H_RST=" + shlex.quote(rlrem("five_hour")))
print("S_7D_RST=" + shlex.quote(rlrem("seven_day")))
print("S_CTX=" + shlex.quote(str(cpct)))
' 2>/dev/null)"
: "${S_PROJECT_DIR:=$PWD}" "${S_CWD:=$PWD}" "${S_MODEL:=?}" "${S_EFFORT:=}" "${S_SID:=}" "${S_5H:=}" "${S_7D:=}" "${S_5H_RST:=}" "${S_7D_RST:=}" "${S_CTX:=-1}" "${S_MS:=}" "${S_TRANSCRIPT:=}"

# Shared local observation: no Git, cwd resolution or legacy census in render.
git_repo=unknown; git_branch=unknown; git_operation=unknown
git_merged=unknown; git_branch_done=unknown; git_default_branch=unknown; git_extra_worktrees=unknown
git_project_auto_compact_disabled=unknown; git_observation=unknown; git_observed_label='?'; git_jobs=''
git_helper="$AGENT_HOME/tools/fleet/gitinfo.py"
[ -f "$git_helper" ] || git_helper="$(dirname "${BASH_SOURCE[0]}")/../../tools/fleet/gitinfo.py"
if [ -f "$git_helper" ]; then
  eval "$(python3 "$git_helper" --display shell --project-dir "$S_PROJECT_DIR" "$S_CWD" 2>/dev/null || true)"
fi
branch="$git_branch"; gflag=""
case "$git_operation" in
  merge|rebase|cherry-pick) gflag="⚠️$git_operation" ;;
  unknown) gflag='⚠️?' ;;
esac
if [ "$git_operation" = none ]; then
  if [ "$git_merged" = 1 ] || [ "$git_branch_done" = 1 ]; then
    # The word carries its meaning in one line, as the shared line writes it
    # (session_line._merged_flag): this folder's branch is already in the default branch.
    mbranch="$git_default_branch"; case "$mbranch" in ''|unknown) mbranch=main ;; esac
    gflag="💀merged · 이미 ${mbranch}에 들어감"
  fi
fi

# F-87/F-99 shared session handle projection; unavailable helpers are deliberately silent.
# Own pid + /proc starttime (F-26 tier-2 identity — see the tap write below, whose own
# comment has the full walk-up rationale) is resolved here FIRST because F-99's
# `resolve_display_inputs()` needs the same pid to read `sessions/<pid>.json`'s
# `nameSource` (Amendment 2 — statusline must apply the same derived-vs-user-set rule
# Fleet applies, not print its own stdin `session_name` unconditionally).
display_pid=""; tap_pid=""; tap_start=""; tap_policy="unobserved"
identity_helper="$AGENT_HOME/utilities/claude_process_identity.py"
[ -f "$identity_helper" ] || identity_helper="$(dirname "$AGENT_HOME")/utilities/claude_process_identity.py"
if [ ! -f "$identity_helper" ]; then
  script_path=$(readlink -f "${BASH_SOURCE[0]}" 2>/dev/null || true)
  identity_helper="$(dirname "$(dirname "$(dirname "$script_path")")")/utilities/claude_process_identity.py"
fi
if [ -n "$S_SID" ] && [ -f "$identity_helper" ]; then
  identity=$(python3 - "$identity_helper" "${HEARTING_STATUS_CALLER_PID:-$PPID}" "$S_SID" "$SL_STATE_HOME" <<'PY' 2>/dev/null || true
import importlib.util, sys
spec = importlib.util.spec_from_file_location("claude_process_identity", sys.argv[1])
mod = importlib.util.module_from_spec(spec); spec.loader.exec_module(mod)
current, tap, policy = mod.statusline_bindings(sys.argv[2], sys.argv[3], sys.argv[4])
import os
expected=os.environ.get("HEARTING_STATUS_CALLER_START")
if expected:
    try:actual=open('/proc/'+sys.argv[2]+'/stat').read().rsplit(') ',1)[1].split()[19]
    except OSError:actual=None
    if actual!=expected:current,tap,policy=None,None,'unobserved'
# A retained tap claim preserves conflict evidence, not current-SID proof.
print(current["pid"] if current else "-",
      tap["pid"] if tap else "-", tap["proc_start"] if tap else "-", policy)
PY
  )
  read -r display_pid tap_pid tap_start tap_policy <<< "$identity" || true
fi
S_SESSION_DISPLAY=""; S_SESSION_TAG=""; S_SESSION_PROJECT=""; S_WAIT_WORD=""
session_helper="$AGENT_HOME/tools/fleet/session_handle.py"
[ -f "$session_helper" ] || session_helper="$(dirname "$AGENT_HOME")/tools/fleet/session_handle.py"
if [ -n "$S_SID" ] && [ -f "$session_helper" ]; then
  # Lines: the session number Fleet already assigned (read only), the project, the
  # answer-wait words, the title.
  session_display=$(python3 - "$session_helper" "$S_SID" "$display_pid" "$S_CWD" <<'PY' 2>/dev/null || true
import importlib.util, sys
try:
    spec = importlib.util.spec_from_file_location("fleet_session_handle", sys.argv[1])
    mod = importlib.util.module_from_spec(spec); spec.loader.exec_module(mod)
    sid, pid_raw, cwd = sys.argv[2], sys.argv[3], sys.argv[4]
    pid = int(pid_raw) if pid_raw.isdigit() else None
    inputs = mod.resolve_display_inputs("claude", sid, pid=pid)
    # Import title storage from the same checkout/release tools directory as the
    # file-path-loaded helper. Native session_name may be an automatic title and
    # derived labels are not user names, so neither can replace an absent success.
    import os
    tools_dir = os.path.dirname(os.path.dirname(os.path.abspath(sys.argv[1])))
    if tools_dir not in sys.path:
        sys.path.insert(0, tools_dir)
    try:
        from fleet.session_tags import assigned_tag
        tag = str(assigned_tag("claude", sid) or "").strip("[]")
    except Exception:
        tag = ""
    print(tag if all(c.isalnum() or c in "-_" for c in tag) else "")
    # Second line: Fleet's project name for this folder (a worktree reads as its repo).
    try:
        from fleet.model import project_of
        project = mod.sanitize_title(project_of(cwd)) if cwd else ""
    except Exception:
        project = ""
    print(mod.clip_cells(project, 48) if project and project != "(unknown)" else "")
    # Third line: the answer-wait words in the screen language (Fleet's same strings).
    try:
        from fleet.config import ui_language
        wait_word = {"ko": "◑답 대기", "en": "◑ to answer"}.get(ui_language(), "◑ to answer")
    except Exception:
        wait_word = ""
    print(wait_word)
    from fleet.titles import last_title
    title = last_title(sid, harness="claude")
    name = mod.current_session_subject(inputs.get("runtime_name"), title)
    # 2026-09-09 maintainer decision: the statusline carries only the title. The
    # `[46]` identity badge belongs to the herdr pane title (`[46] ⚑ claude <summary>`)
    # -- one outer surface shared by all three runtimes instead of forcing identity
    # into each runtime's own internal status line.
    # If there is no title and the name falls back to the directory, it would repeat
    # the left `📁 <dir>` segment, so print nothing in that case.
    base = (cwd or "").rstrip("/").rsplit("/", 1)[-1]
    explicit_name = mod.sanitize_title(inputs.get("runtime_name"))
    if name and (explicit_name or name != base):
        print(mod.clip_cells(name, 48))
except Exception:
    pass
PY
  )
  S_SESSION_TAG="${session_display%%$'\n'*}"
  case "$session_display" in *$'\n'*)
    rest="${session_display#*$'\n'}"; S_SESSION_PROJECT="${rest%%$'\n'*}"
    case "$rest" in *$'\n'*)
      rest="${rest#*$'\n'}"; S_WAIT_WORD="${rest%%$'\n'*}"
      case "$rest" in *$'\n'*) S_SESSION_DISPLAY="${rest#*$'\n'}" ;; esac ;;
    esac ;;
  esac
fi

# §5 per-session statusline tap (agent-fleet-dashboard) — 멀티세션 대시보드(tools/fleet)가
# 세션별 telemetry 를 읽게 stdin JSON 을 세션별 파일로도 dump. 단일 .statusline-last.json 은
# last-writer-wins(모든 세션 덮어씀)이라 세션 구분 불가 → 세션별 파일이 필요. 우리 소유 파일 write
# 라 zero-injection 원칙 위배 아님(§0.5). 기존 렌더·단일파일 무영향(순수 추가).
if [ -n "$S_SID" ]; then
  sldir="$SL_STATE_HOME/.statusline"
  mkdir -p "$sldir" 2>/dev/null || true
  # 소유 claude pid + /proc starttime 을 tap 에 additive 주입 (F-25 tier-2 식별 증거) —
  # sessions/<pid>.json registry 가 살아있는 세션에서 소실되면(2026-07-20 실측) fleet 이
  # pid→sid 를 복구할 유일한 소스가 이 tap 이다. proc_start 는 PID 재사용 오귀속 방지 짝
  # (F-26). 위 bounded lookup의 current proof 또는 fresh prior claim만 기록한다.
  # prior claim 보존은 conflict를 지우지 않기 위한 것이며 display PID를 주지 않는다.
  # Observation failure is not claim invalidation. Keep an existing owner tap
  # unchanged rather than publish its old PID as fresh proof. Latest raw telemetry
  # still reaches .statusline-last.json and the statusline display.
  tap_json=""
  if command -v python3 >/dev/null 2>&1; then
    tap_with_policy=$(printf '%s' "$input" | python3 -c '
import json, os, stat, sys
raw = sys.stdin.read()
try:
    value = json.loads(raw)
except Exception:
    sys.stdout.write(raw)
    raise SystemExit(0)
if not isinstance(value, dict):
    sys.stdout.write(raw)
    raise SystemExit(0)
pid, start, policy, path = sys.argv[1:5]
value.pop("pid", None)
value.pop("proc_start", None)
if policy != "replace":
    try:
        info = os.lstat(path)
        if stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid():
            if info.st_size > 65536:
                raise SystemExit(0)
            try:
                with open(path, encoding="utf-8") as handle:
                    prior = json.load(handle)
            except (OSError, ValueError):
                raise SystemExit(0)  # unreadable is not disproven
            if isinstance(prior, dict) and "pid" in prior and "proc_start" in prior:
                raise SystemExit(0)
    except OSError:
        pass
if pid.isdigit() and start.isdigit():
    value["pid"], value["proc_start"] = int(pid), start

def config_disables_auto_compact():
    # `autoCompactEnabled: false` in a settings source this process reads. Presence only;
    # the effective window and trigger are computed by the collector from the request.
    cfg = os.environ.get("CLAUDE_CONFIG_DIR") or os.path.join(os.path.expanduser("~"), ".claude")
    paths = [os.path.join(cfg, "settings.json"), os.path.join(cfg, ".claude.json"),
             os.path.join(os.path.expanduser("~"), ".claude.json")]
    if sys.argv[5] == "1":
        return True  # project settings observed by the finite shared refresh
    for path in paths:
        try:
            with open(path, encoding="utf-8") as fh:
                if json.load(fh).get("autoCompactEnabled") is False:
                    return True
        except Exception:
            continue
    return False

# Inputs the native auto-compaction consumer reads from this exact process (2.1.299):
# the Hearting collector derives the applied trigger from them; nothing here is a guess.
value["hearting_context_request"] = {
    "window": os.environ.get("CLAUDE_CODE_AUTO_COMPACT_WINDOW"),
    "pct_override": os.environ.get("CLAUDE_AUTOCOMPACT_PCT_OVERRIDE"),
    "disable_auto_compact_env": os.environ.get("DISABLE_AUTO_COMPACT"),
    "disable_compact_env": os.environ.get("DISABLE_COMPACT"),
    "max_output_env": os.environ.get("CLAUDE_CODE_MAX_OUTPUT_TOKENS"),
    "auto_compact_enabled": False if config_disables_auto_compact() else None,
}
sys.stdout.write(json.dumps(value, ensure_ascii=False, separators=(",", ":")))
    ' "$tap_pid" "$tap_start" "$tap_policy" "$sldir/$S_SID.json" "$git_project_auto_compact_disabled" 2>/dev/null) || tap_with_policy=""
    [ -n "$tap_with_policy" ] && tap_json=$tap_with_policy
  fi
  # atomic write (temp + rename) so a concurrent reader (tools/fleet dashboard) never sees a
  # half-written file → JSON parse fail → telemetry ('$cost' etc.) flickers to '—' for a tick.
  if [ -n "$tap_json" ] && [ -n "${HEARTING_SHELL_SOCKET:-}" ]; then
    printf '%s' "$tap_json" | python3 -c '
import os,sys
from pathlib import Path
sys.path.insert(0,str(Path(sys.argv[1]).resolve().parents[1]))
from fleet.native_display import write_claude_tap
write_claude_tap(Path(sys.argv[2]),sys.stdin.read(),os.environ)
' "$git_helper" "$sldir/$S_SID.json" 2>/dev/null || true
  elif [ -n "$tap_json" ] && printf '%s' "$tap_json" > "$sldir/.$S_SID.json.tmp" 2>/dev/null; then
    mv -f "$sldir/.$S_SID.json.tmp" "$sldir/$S_SID.json" 2>/dev/null || true
  fi
  # stale 청소: mtime > 1일 세션 파일 제거(디렉토리 폭증 방지 — 종료된 세션 잔존물). find 없으면 skip.
  # Telemetry or a retained claim cannot resolve other identity evidence by age.
  if [ -n "$tap_json" ] && [[ "$display_pid" =~ ^[0-9]+$ ]]; then
    find "$sldir" -maxdepth 1 \( -name '*.json' -o -name '.*.json.tmp' \) -mtime +1 -delete 2>/dev/null || true
  fi
fi

# 용량 계기판 간헐 갱신(2026-09-16): codex/opencode 사용량은 공유 캐시
# (agent-fleet/usage/<h>.json)에 두고 dispatch·Fleet·이 틱이 같이 읽는다. 캐시 파일이
# 10분 넘게 안 움직였을 때만 refresher를 분리 기동한다(성공은 갱신, 실패도 attempted_at을
# 올려 mtime이 움직이므로 실패가 이어져도 10분에 한 번만 시도). Fleet이 열려 있으면
# Fleet의 60초 갱신이 먼저 mtime을 움직여 이 경로는 자연히 쉰다. 즉시 반환 필수.
cap_state="${FLEET_USAGE_STATE_DIR:-${XDG_STATE_HOME:-$HOME/.local/state}/agent-fleet/usage}"
cap_refresher="$AGENT_HOME/utilities/harness-capacity.py"
if [ "${HARNESS_CAPACITY_REFRESH_DISABLE:-}" != "1" ] && [ -f "$cap_refresher" ] \
   && command -v python3 >/dev/null 2>&1; then
  cap_now=$(date +%s); cap_stale=0
  for cap_h in codex opencode; do
    cap_m=$(stat -c %Y "$cap_state/$cap_h.json" 2>/dev/null || echo 0)
    case "$cap_m" in ''|*[!0-9]*) cap_m=0 ;; esac
    [ $((cap_now - cap_m)) -gt "${HARNESS_CAPACITY_REFRESH_AFTER:-600}" ] && cap_stale=1
  done
  if [ "$cap_stale" -eq 1 ]; then
    ( setsid python3 "$cap_refresher" --refresh >/dev/null 2>&1 </dev/null & ) >/dev/null 2>&1 || true
  fi
fi

# §4.7 F-17/F-21 공용 fleet 제목 refresher 트리거 — Claude statusline debounce surface.
# 조건: working main은 120s, NOW 실패는 30/60/120s backoff 뒤 재시도한다.
# 재귀가드: refresher 의 claude -p 는 statusline 미실행 + FLEET_TITLE_REFRESH env 이중.
# 전역 동시성/rolling-start budget은 refresh_title.py가 모든 진입점에 공통 적용한다.
# kill switch는 shell에서도 먼저 확인해 비활성 상태에 Python조차 spawn하지 않는다.
# 반드시 즉시 반환 — 판정은 stat 2회, 실행은 detached setsid.
title_root="${FLEET_TITLE_STATE_DIR:-${XDG_STATE_HOME:-$HOME/.local/state}/agent-fleet/titles}"
if [ -n "$S_SID" ] && [ -n "${S_TRANSCRIPT:-}" ] && [ "${FLEET_TITLE_REFRESH:-}" != "1" ] \
   && [ "${FLEET_TITLE_DISABLE:-}" != "1" ] && [ ! -e "$title_root/.refresh-disabled" ] \
   && command -v python3 >/dev/null 2>&1; then
  refresher="$AGENT_HOME/tools/fleet/refresh_title.py"
  [ -f "$refresher" ] || refresher="$(dirname "$AGENT_HOME")/tools/fleet/refresh_title.py"
  title_dir="$title_root/claude"
  sc="$title_dir/$S_SID.json"
  now=$(date +%s)
  scts=0; [ -f "$sc" ] && scts=$(stat -c %Y "$sc" 2>/dev/null || echo 0)
  sf=0
  if [ -f "$sc" ]; then
    sf=$(sed -n 's/.*"summary_failures": *\([0-9][0-9]*\).*/\1/p' "$sc" 2>/dev/null | head -n 1)
    case "$sf" in ''|*[!0-9]*) sf=0 ;; esac
  fi
  retry=300
  case "$sf" in 1) retry=30 ;; 2) retry=60 ;; 3|4|5|6|7|8|9) retry=120 ;; esac
  if [ "$scts" -eq 0 ] || [ $((now - scts)) -gt "$retry" ]; then
    # 실패 상태는 cursor가 보존됐으므로 transcript mtime과 무관하게 같은 delta를 재시도한다.
    lockdir="$title_dir/.lock-$S_SID"
    if [ -f "$refresher" ] && mkdir -p "$title_dir" 2>/dev/null \
       && mkdir "$lockdir" 2>/dev/null; then
      # 세션당 동시 1개. child 가 trap 으로 lock 해제. 즉시 반환(&).
      # 서브셸 자체도 stdout/stderr 를 /dev/null 로 돌려야 한다 — 안 그러면 서브셸이
      # statusline 의 stdout pipe fd 를 그대로 물고 있어(내부 setsid 커맨드만 리다이렉트해도
      # 서브셸 프로세스 자신은 fork 시점에 상속한 fd 를 계속 들고 있음), 호출자가 stdout 을
      # 파이프로 읽을 때(Claude Code 의 실제 statusLine 소비 방식) EOF 가 refresher 종료까지
      # 지연돼 "즉시 반환" 불변식이 깨진다.
      ( trap 'rmdir "$lockdir" 2>/dev/null || true' EXIT
        # NAS transcript metadata belongs to the existing finite title owner.
        [ -f "$S_TRANSCRIPT" ] || exit 0
        trm=$(stat -c %Y "$S_TRANSCRIPT" 2>/dev/null || echo 0)
        if [ "$scts" -gt 0 ] && [ "$sf" -eq 0 ] && [ "$trm" -le "$scts" ]; then exit 0; fi
        priority_arg=
        quota_arg=
        if [ "$scts" -eq 0 ] || [ "$sf" -gt 0 ]; then
          priority_arg=--priority
        fi
        if [ "$scts" -eq 0 ]; then
          quota_arg='--quota-class initial'
        fi
        FLEET_TITLE_REFRESH=1 setsid python3 "$refresher" \
          --harness claude --sid "$S_SID" --transcript "$S_TRANSCRIPT" $priority_arg $quota_arg >/dev/null 2>&1 </dev/null
      ) >/dev/null 2>&1 &
    fi
  fi
fi

dir=$(basename "$S_CWD")

# Every Claude row is painted by the same common formatter as the panel and Fleet, in the
# shell or not (a plain terminal, or a conversation sent to the background, which Claude runs
# in its own process outside the shell): one formula, so the row a window shows and the panel's
# values agree. In the shell the output is also recorded for its exact-match blanking (the
# shell blanks it only while its visible panel paints the fields) and the display facts kept.
line_helper="$AGENT_HOME/tools/fleet/session_line.py"
[ -f "$line_helper" ] || line_helper="$(dirname "${BASH_SOURCE[0]}")/../../tools/fleet/session_line.py"
export S_SESSION_DISPLAY git_repo git_branch git_operation git_merged git_branch_done git_default_branch
export git_extra_worktrees git_ahead git_behind git_dirty git_observation git_observed_label git_jobs
common_line=""
if [ -f "$line_helper" ] && [ -n "${HEARTING_SHELL_SOCKET:-}" ]; then
  if printf '%s' "$input" | HEARTING_STATUS_DISPLAY_PID="$display_pid" python3 -c '
import json, os, sys
from pathlib import Path
sys.path.insert(0, str(Path(sys.argv[1]).resolve().parents[1]))
from fleet.session_line import claude_native_statusline
from fleet.session_line import remember_claude_display
callback=json.load(sys.stdin)
remember_claude_display(callback,os.environ)
print(claude_native_statusline(callback, os.environ))
' "$line_helper"; then
    exit 0
  fi
elif [ -f "$line_helper" ] && [ -n "$S_SID" ]; then
  # Outside the shell the running jobs keep their own `>_ running:` row below the common line.
  # A callback without a session id reads no session badges (as before), so it keeps the fallback.
  # An unknown width is not narrowed (the row was never cut here before): only a width the
  # caller gives (`COLUMNS`) shortens it.
  common_line=$(printf '%s' "$input" | COLUMNS="${COLUMNS:-10000}" git_jobs= HEARTING_STATUS_DISPLAY_PID="$display_pid" python3 -c '
import json, os, sys
from pathlib import Path
sys.path.insert(0, str(Path(sys.argv[1]).resolve().parents[1]))
from fleet.session_line import claude_native_statusline
print(claude_native_statusline(json.load(sys.stdin), os.environ))
' "$line_helper" 2>/dev/null) || common_line=""
fi
# A missing/broken optional formatter keeps the existing native rendering below.

# ANSI 색 + 퍼센트 색 헬퍼 (녹 <50 / 황 <80 / 적 ≥80)
DIM=$'\033[2m'; CYAN=$'\033[36m'; YEL=$'\033[33m'; GRN=$'\033[32m'; RED=$'\033[31m'; MAG=$'\033[35m'; RST=$'\033[0m'
pcol(){ if [ "${1:-0}" -ge 80 ] 2>/dev/null; then printf '%s' "$RED"; elif [ "${1:-0}" -ge 50 ] 2>/dev/null; then printf '%s' "$YEL"; else printf '%s' "$GRN"; fi; }

# --- 세그먼트 배열 → 세로선(│) 파티션으로 join ---
segs_arr=()
# [세션 번호] 프로젝트 (git): the same order and words as the shell panel (spec 2026-11-11).
git_text=""
if [ "$git_repo" = 0 ]; then
  git_text="no-git"
else
  git_text="${branch}"; [ "$branch" = unknown ] && git_text=""
  [ -n "$git_text" ] && [ "$git_dirty" = 1 ] && git_text="${git_text}*"
  # Spec E9 rule 40 (b), (c), as the shared line: the branch keeps 20 cells (32 on a line of
  # 60 or more; an ASCII branch counts one cell per character), and `✓` when ahead and
  # behind are both known to be 0 (`unknown` draws nothing).
  blimit=32; case "${COLUMNS:-}" in ''|*[!0-9]*) ;; *) [ "$COLUMNS" -lt 60 ] && blimit=20 ;; esac
  [ "${#git_text}" -gt "$blimit" ] && git_text="${git_text:0:$((blimit-1))}…"
  [ -n "$gflag" ] && git_text="${git_text} ${gflag}"
  if [ "${git_ahead:-}" = 0 ] && [ "${git_behind:-}" = 0 ]; then git_text="${git_text} ✓"; fi
  [ "${git_ahead:-0}" -gt 0 ] 2>/dev/null && git_text="${git_text} ↑${git_ahead}"
  [ "${git_behind:-0}" -gt 0 ] 2>/dev/null && git_text="${git_text} ↓${git_behind}"
  wt="$git_extra_worktrees"
  if [ "$wt" = unknown ]; then git_text="${git_text} 🚧 ?"
  elif [ "$wt" -gt 0 ] 2>/dev/null; then git_text="${git_text} 🚧 ${wt}"; fi
fi
# The repository name ends in `/` (a folder), as the shared line writes it (spec E9 rule 29).
project_name="${S_SESSION_PROJECT:-$dir}"
# (The root folder `/` is its own name: no second `/`.)
hseg="${CYAN}${project_name:+${project_name%/}/}${RST}"
[ -n "$S_SESSION_TAG" ] && hseg="[${S_SESSION_TAG}] ${hseg}"
git_text="${git_text# }"
[ -n "$git_text" ] && hseg="${hseg} ${DIM}(${git_text})${RST}"
segs_arr+=("$hseg")
cseg=""; wseg=""; rseg=""; mseg=""
jobs_lbl="$git_jobs"

# context gauge — mid-line ━/─ (fleet design): filled in the level color, empty track dim
if [ "${S_CTX}" -ge 0 ] 2>/dev/null; then
  cc=$(pcol "$S_CTX")
  segs=10; filled=$(( (S_CTX * segs + 50) / 100 )); [ "$filled" -gt "$segs" ] && filled=$segs
  fbar=""; i=0
  while [ "$i" -lt "$filled" ]; do fbar="${fbar}━"; i=$((i+1)); done
  ebar=""; while [ "$i" -lt "$segs" ]; do ebar="${ebar}─"; i=$((i+1)); done
  cseg="${DIM}context${RST} ${cc}${fbar}${RST}${DIM}${ebar}${RST} ${cc}${S_CTX}%${RST}"
fi

# Fast, cached answer-wait and session route badges. The detached refresh owns all registry/route
# reads; each statusline tick reads only the private derived cache.
if [ -n "$S_SID" ] && command -v python3 >/dev/null 2>&1; then
  wait_helper=""
  if [ "$_AGENT_HOME_EXPLICIT" -eq 1 ]; then
    [ -f "$AGENT_HOME/utilities/human_wait_state.py" ] && wait_helper="$AGENT_HOME/utilities/human_wait_state.py"
  else
    wait_helper="$(dirname "$(readlink -f "$0" 2>/dev/null || printf '%s' "$0")")/../../utilities/human_wait_state.py"
  fi
  if [ -f "$wait_helper" ]; then
    # The common row above already carries these badges; only the fallback reads them here.
    if [ -z "$common_line" ]; then
      wait_display=$(python3 "$wait_helper" --statusline claude "$S_SID" 2>/dev/null || true)
      wait_counts="${wait_display%%$'\n'*}"
      route_label="${wait_display#*$'\n'}"
      [ "$route_label" = "$wait_display" ] && route_label=""
      set -- $wait_counts
      if [ "$#" -eq 2 ] && [ "${2:-0}" -gt 0 ] 2>/dev/null; then
        wait_total="$1"
        [ "$wait_total" = "-1" ] && wait_total="?"
        wseg="${RED}${S_WAIT_WORD:-◑답 대기} ${wait_total}${RST}"
      fi
      [ -z "$route_label" ] || rseg="${YEL}${route_label}${RST}"
    fi
    # A session-tidy result line (a continue that was not sent) otherwise waits for the
    # next hook, which in a cleared window is the person's next input. Display only.
    tidy_notice=$(python3 - "$(dirname "$wait_helper")" "$S_SID" <<'PY' 2>/dev/null || true
import sys
sys.path.insert(0, sys.argv[1])
import session_tidy
_seat = session_tidy.resolve_seat("claude", env={}, sid=sys.argv[2])
text, _paths = session_tidy.waiting_notice_display(_seat, "claude", sys.argv[2])
if not text:
    _rseat = None
    try:
        import os as _os
        from session_shell import reservation_pane_seat as _rps
        _rseat = _rps("claude", sys.argv[2], pid=_os.getpid())
    except Exception:
        _rseat = None
    text, _paths = session_tidy.stage_notice_display(_rseat or _seat, "claude", sys.argv[2])
print(" ".join(text.split())[:300])
PY
    )
  fi
fi

# 모델별 색 (fleet 동일 팔레트): opus=cyan · sonnet=blue · haiku=green · fable=magenta · gpt=yellow
BLU=$'\033[34m'
mcol(){ case "$(printf '%s' "$1" | tr 'A-Z' 'a-z')" in
  *opus*) printf '%s' "$CYAN" ;; *sonnet*) printf '%s' "$BLU" ;; *haiku*) printf '%s' "$GRN" ;;
  *fable*) printf '%s' "$MAG" ;; *gpt*) printf '%s' "$YEL" ;; *) printf '%s' "$RST" ;; esac; }

# 모델·effort │ 5h/7d 사용량+리셋 잔여시간 (stdin rate_limits = /usage 공식 값, 분모 추측 없음)
# effort = reasoning effort(low→max) — 모델 옆 강도별 색(dim→적)으로 시각 구분
eff_disp=""
if [ -n "$S_EFFORT" ]; then
  case "$S_EFFORT" in
    low)    ecol="$DIM"; etxt="low" ;;
    medium) ecol="$GRN"; etxt="med" ;;
    high)   ecol="$YEL"; etxt="high" ;;
    xhigh)  ecol="$MAG"; etxt="xhigh" ;;
    max)    ecol="$RED"; etxt="max" ;;
    *)      ecol="$DIM"; etxt="$S_EFFORT" ;;
  esac
  eff_disp=" ${ecol}${etxt}${RST}"
fi
# model in its model-family color (fleet 동일 — per-model 구분), dotless effort
mseg="$(mcol "$S_MODEL")${S_MODEL}${RST}${eff_disp}"
u=""
[ -n "$S_5H" ] && { u="${u} ${DIM}5h${RST} $(pcol "$S_5H")${S_5H}%${RST}"; [ -n "$S_5H_RST" ] && u="${u}${DIM}(↻ ${S_5H_RST})${RST}"; }
[ -n "$S_7D" ] && { u="${u} ${DIM}7d${RST} $(pcol "$S_7D")${S_7D}%${RST}"; [ -n "$S_7D_RST" ] && u="${u}${DIM}(↻ ${S_7D_RST})${RST}"; }
# per-model 버킷 (예: fable-only 주간 한도) — 라벨은 그 모델의 색, 값은 레벨색
for ms in $S_MS; do
  lbl="${ms%%:*}"; pv="${ms##*:}"
  [ -n "$lbl" ] && [ "$pv" -ge 0 ] 2>/dev/null && u="${u} $(mcol "$lbl")${lbl}${RST} $(pcol "$pv")${pv}%${RST}"
done
# [tag] project (git) │ model effort │ context │ ◑답 대기 │ route │ 5h 7d
for s in "$mseg" "$cseg" "$wseg" "$rseg" "${u# }"; do [ -n "$s" ] && segs_arr+=("$s"); done

# join with 세로선 파티션
out=""; sep=" ${DIM}│${RST} "
for s in "${segs_arr[@]}"; do [ -z "$out" ] && out="$s" || out="${out}${sep}${s}"; done
# The common row replaces this fallback rendering of the first row whenever it painted.
[ -n "$common_line" ] && out="$common_line"
[ -n "${jobs_lbl:-}" ] && out="${out}
${GRN}>_${RST}${DIM} running:${RST} ${jobs_lbl}"
[ -n "${tidy_notice:-}" ] && out="${out}
${YEL}⚠ ${tidy_notice}${RST}"
printf '%s' "$out" > "$SL_STATE_HOME/.statusline-last-out.txt" 2>/dev/null || true  # 디버그 — 실제 렌더 시점 출력 사본
printf '%s\n' "$out"
exit 0  # 마지막 && list 가 비어있는 jobs_lbl 로 exit 1 → statusline 미표시 (2026-06-11 점검에서 발견)
