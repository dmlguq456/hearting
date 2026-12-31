"""Live pane ownership; inherited pane labels are lookup hints, never proof.

No state is written. Codex daemon attachment is proven through the thread's
``codex_tui`` listener PID and the pane's foreground process. In particular,
Claude's parkedJobId names the job originally backgrounded, not necessarily the
conversation currently attached to that frontend.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import time

import process_row


# Every entry (hook, CLI script, import) resolves `fleet.collectors` here, not
# only after `_native_session` has run. Appended so `tools/` never shadows a
# caller's own modules.
_TOOLS_DIR = str(Path(__file__).resolve().parents[1] / "tools")
if _TOOLS_DIR not in sys.path:
    sys.path.append(_TOOLS_DIR)


_THREAD_ID_RE = re.compile(
    r"(?<![0-9A-Za-z-])[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}(?![0-9A-Za-z-])"
)
_ANSI_ESCAPE_RE = re.compile(
    r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07]*(?:\x07|\x1b\\)|[()][A-Za-z0-9])"
)
_CODEX_LOCATION_MENU = (
    "whereshouldthenewconversationrun", "whereshouldtheforkedconversationrun",
    "usecurrentgitworktree", "keepusingthecurrentworkingdirectory", "createnewgitworktree",
)
_CODEX_FOOTER_HINT = ("?forshortcuts",)
# A narrow pane drops "? for shortcuts" first and keeps "<key> for agents" at
# the start of the help row. The key label follows Codex's KeyBinding display
# (modifiers such as "alt+", then an arrow, a named key or one character), so
# transcript text such as "Waiting for agents" is not a help row.
_CODEX_KEY_LABEL = (r"(?:(?:ctrl|shift|alt)\+|[⌃⇧⌥⌘^])*"
                    r"(?:[←→↑↓]|f\d{1,2}|enter|space|tab|esc|pgup|pgdn|home|end|[a-z0-9])")
_CODEX_COMPACT_FOOTER_HINT_RE = re.compile(
    _CODEX_KEY_LABEL + r"(?: " + _CODEX_KEY_LABEL + r")? for agents(?![0-9A-Za-z])")
# The help-row-less status line: a whole thread-id first, a Context field later.
_CODEX_STATUS_ONLY_RE = re.compile(
    r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12} · (?:[^·]* · )*Context \d{1,3}% used(?: ·|$)")
# A thread-id the TUI clipped at the right edge of the status line.
_CLIPPED_THREAD_ID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f-]{0,27}…")
# The line Codex draws under the composer when the terminal names no background
# color. It starts at the screen's left edge; a draft's own rows are indented.
_CODEX_COMPOSER_LINE_RE = re.compile(r"─+")
# What stands in the help row's place while a draft does: the queue key of a running turn, the notices.
_CODEX_DRAFT_ROW_RE = re.compile(r"(?:" + _CODEX_KEY_LABEL + r" to queue message)?\s*"
                                 r"(?:⚠ \d+(?: warnings?)? · " + _CODEX_KEY_LABEL + r"(?: to view)?)?")
_CODEX_MENU_OPTION_RE = re.compile(r"›\s*\d+\.\s")
_WORKER_ENV = ("AGENT_DISPATCH_CHILD", "AGENT_DISPATCH_DEPTH", "OPENCODE_DISPATCH_SLUG",
               "FLEET_TITLE_REFRESH", "MEM_DISTILL")


def _codex_status_only(row):
    """Codex 0.163's help-row-less status line: whole thread-id first, then a
    Context field or the same thread-id clipped at the right edge."""
    fields = [field.strip() for field in row.split("·")]
    if len(fields) < 2 or not _THREAD_ID_RE.fullmatch(fields[0]):
        return False
    if _CODEX_STATUS_ONLY_RE.match(row):
        return True
    # Hearting's thread-first order repeats the id as the unnamed thread's title;
    # a warning or key hint may follow it on the same row.
    repeated = (fields[1].split() or [""])[0]
    return bool(repeated == fields[0] or repeated.endswith("…") and len(repeated) > 8
                and fields[0].startswith(repeated[:-1]))


def _joined(rows):
    """The one line these rows were wrapped from: a break after a hyphen dropped no blank."""
    return "".join(row if row.endswith("-") else row + " " for row in rows).rstrip()


def _codex_footer_rows(below, blank):
    """``(status line, help row or "")`` of the rows under the composer, else None.

    ``blank`` is how many empty rows end the screen. Codex 0.177 wraps a status line
    wider than its window, at a blank or after a hyphen (so inside a thread-id too),
    over up to three rows with one more for the help. While a draft stands, that last
    row holds the queue key or notices, or nothing, or a fourth row of the status line.
    Wrapped rows are joined only in that exact layout, one block right under the
    composer's end: a draft's own row or an unknown last row is no part of it.
    """
    line = max((i for i, row in enumerate(below)
                if _CODEX_COMPOSER_LINE_RE.fullmatch(row.rstrip())), default=-1)
    if any(row.strip() for row in below[:max(line, 0)]):
        return None
    under = [row.strip() for row in below[line + 1:]]
    tail = [row for row in under if row]
    if not tail:
        return None
    if len(tail) == 1:
        return tail[0], ""
    last = tail[-1]
    helped = (any(token in "".join(last.lower().split()) for token in _CODEX_FOOTER_HINT)
              or _CODEX_COMPACT_FOOTER_HINT_RE.match(last))
    if helped and len(tail) == 2:
        return tail[0], last
    first = under.index(tail[0])
    if under[first:first + len(tail)] != tail or (line < 0 and not first):
        return None
    if helped or _CODEX_DRAFT_ROW_RE.fullmatch(last):
        tail.pop()
    elif not blank and len(tail) == 4:
        # The fourth row can also be a hint this reader does not know, under a whole line.
        fields = _joined(tail[:3]).split("·")
        if tail[2].endswith("…") or (_THREAD_ID_RE.fullmatch(fields[-1].strip())
                                     and fields[-1].strip() != fields[0].strip()):
            return None
        return _joined(tail), ""
    elif blank != 1:
        return None
    return (_joined(tail), last if helped else "") if len(tail) <= 3 else None


def _codex_current_footer(lines):
    """Classify only a complete, visible native Codex current footer field.

    ``current`` names the thread the footer shows, ``invalid`` is a standing
    conversation-location menu, and ``none`` is a screen that names no thread: it
    refuses nothing, so an independent process-native proof decides there.
    """
    if not isinstance(lines, (list, tuple)):
        return "none", ""
    cleaned = [_ANSI_ESCAPE_RE.sub("", line).replace("\r", "").replace("\u00a0", " ")
               if isinstance(line, str) else "" for line in lines]
    while cleaned and not cleaned[-1].strip():
        cleaned.pop()
    prompt = next((i for i in range(len(cleaned) - 1, -1, -1)
                   if cleaned[i].lstrip().startswith("›")), None)
    if prompt is None:
        return "none", ""
    # The menu's own cursor is the same mark: on its last option only that row names the menu.
    option = _CODEX_MENU_OPTION_RE.match(cleaned[prompt].lstrip())
    flat = "".join("".join(cleaned[prompt if option else prompt + 1:]).split()).lower()
    if any(token in flat for token in _CODEX_LOCATION_MENU):
        return "invalid", ""
    status, hint = _codex_footer_rows(cleaned[prompt + 1:], len(lines) - len(cleaned)) or ("", "")
    # With no help row the composer may hold a draft: only a status line whose first
    # field is the whole thread-id and which carries Context (or that id again) counts.
    if not status or not hint and not _codex_status_only(status):
        return "none", ""
    fields = status.split("·")
    first_field, last_field = fields[0].strip(), fields[-1].strip()
    # Hearting puts thread-id first so a narrow pane loses telemetry, not the
    # UUID; installs not yet refreshed still show it last.
    first = _THREAD_ID_RE.fullmatch(first_field)
    last = _THREAD_ID_RE.fullmatch(last_field)
    if first and last:
        # Two different complete UUIDs: no layout says which one is the thread.
        session_id = first.group(0) if first.group(0) == last.group(0) else ""
    elif last:
        session_id = last.group(0)
    elif first and _CLIPPED_THREAD_ID_RE.fullmatch(last_field):
        # A clipped trailing UUID is the former layout's thread-id: the first
        # field is identity only when it is that same UUID (an unnamed thread
        # draws thread-title as its id), never a title or project in front of it.
        session_id = first.group(0) if first.group(0).startswith(last_field[:-1]) else ""
    else:
        session_id = first.group(0) if first else ""
    # Clipping or a status line without thread-id supplies no identity. It
    # cannot contradict an independently proved daemon/process-native ID.
    return ("current", session_id) if session_id else ("none", "")


class _CodexFooterThreads(set):
    """Set-compatible footer result that preserves a standing location menu."""

    def __init__(self, values=(), *, state="none"):
        super().__init__(values)
        self.state = state


def codex_footer_threads(lines, *, current_id_only=False):
    """Return thread UUIDs from the visible Codex footer.

    Current identity is the whole UUID in the first native footer field (the
    current Hearting order) or the last one (installs before that order), after a
    composer/status/help-row layout. A hidden footer, a clipped trailing UUID or
    a conversation-location menu is unknown. Broad discovery remains available
    to non-ownership readers.
    """
    if not isinstance(lines, (list, tuple)):
        return set()
    cleaned = [_ANSI_ESCAPE_RE.sub("", line).replace("\r", "").replace("\u00a0", " ")
               if isinstance(line, str) else "" for line in lines]
    while cleaned and not cleaned[-1].strip():
        cleaned.pop()
    prompt = next((i for i in range(len(cleaned) - 1, -1, -1)
                   if cleaned[i].lstrip().startswith("›")), None)
    if prompt is None:
        return set()
    if current_id_only:
        state, session_id = _codex_current_footer(lines)
        return {session_id} if state == "current" else set()
    return {match.group(0) for line in cleaned[prompt + 1:]
            for match in _THREAD_ID_RE.finditer(line)}


def _herdr_env(socket_path):
    """Bind a Herdr read to a supplied endpoint; ``""`` explicitly means default."""
    if socket_path is None:
        return None
    env = dict(os.environ)
    env.pop("HERDR_PANE_ID", None)
    if socket_path:
        env["HERDR_SOCKET_PATH"] = str(socket_path)
    else:
        env.pop("HERDR_SOCKET_PATH", None)
    return env


def _tmux_surface(pane, tmux=None):
    """The tmux server of a tmux pane address (its own, else ``tmux``, else ``$TMUX``), else None."""
    from terminal_surface import is_tmux_pane, pane_surface
    return pane_surface(pane, tmux=tmux) if is_tmux_pane(pane) else None


def _pane_reader(pane, executable):
    """Herdr's executable for a Herdr pane; a tmux pane is read through tmux."""
    from terminal_surface import is_tmux_pane
    if is_tmux_pane(pane):
        return "tmux" if shutil.which("tmux") else None
    return executable or shutil.which("herdr")


def _read_pane_visible_lines(pane, *, executable=None, socket_path=None, tmux=None):
    """One bounded read of the selected terminal surface, without input."""
    surface = _tmux_surface(pane, tmux)
    executable = "tmux" if surface else executable or shutil.which("herdr")
    if not executable:
        return None
    env = _herdr_env(socket_path)
    try:
        if surface is not None:
            stdout = surface.read_visible(str(pane), ansi=True)
        else:
            result = subprocess.run(
                [executable, "agent", "read", str(pane), "--source", "visible", "--format", "ansi"],
                capture_output=True, text=True, errors="replace", stdin=subprocess.DEVNULL,
                timeout=0.5, check=False, env=env,
            )
            stdout = None if result.returncode else result.stdout
        if stdout is None or len(stdout.encode("utf-8")) > 131072:
            return None
        visible = _ANSI_ESCAPE_RE.sub("", stdout).replace("\r", "")
        return visible.splitlines()
    except (OSError, subprocess.SubprocessError, UnicodeError):
        return None


def _read_codex_footer_threads(pane, *, executable=None, socket_path=None, tmux=None):
    """Read one pane's visible screen and parse only its native Codex footer."""
    lines = _read_pane_visible_lines(pane, executable=executable,
                                     socket_path=socket_path, tmux=tmux)
    if lines is None:
        return None
    state, session_id = _codex_current_footer(lines)
    return _CodexFooterThreads({session_id} if state == "current" else set(), state=state)


def _registered_worker(pid):
    """Whether this candidate frontend carries the existing registered-worker markers."""
    try:
        raw = process_row.environ(int(pid))
    except (ValueError, TypeError):
        return True
    if raw is None:
        return True
    env = {}
    for item in raw:
        key, sep, value = item.partition(b"=")
        if sep:
            env[key.decode("utf-8", "replace")] = value.decode("utf-8", "replace")
    return (env.get("AGENT_SESSION_ROLE") == "worker"
            or any(env.get(name) for name in _WORKER_ENV))


def _process(pid):
    """(pid, parent, pgid, tty, tpgid, start) of a live process of this user (Linux /proc, macOS libproc)."""
    try:
        row = process_row.row(int(pid))
    except (ValueError, TypeError):
        return None
    if row is None or row["state"] in {"Z", "X"} or row["uid"] != os.getuid():
        return None
    return (row["pid"], row["parent"], row["pgid"], row["tty"], row["tpgid"], row["start"])


def _native_claude_executable(command):
    return Path(command).name == "claude" or "/claude/versions/" in command


def verified_terminal_caller(process_info, *, pid=None):
    """Bind a foreground shell job to a pane without granting agent ownership.

    Stdio may be redirected: /proc's controlling tty, not isatty(0), is the
    evidence. All ancestry records are read twice, including their start times.
    No controlling terminal or inaccessible process namespace means no proof.
    A supplied backend tty must match; an absent/null tty leaves the same
    controlling-terminal, foreground-job and shell-ancestry proof required.
    """
    if not isinstance(process_info, dict):
        return False
    try:
        caller = _process(os.getpid() if pid is None else pid)
        shell = _process(process_info.get("shell_pid"))
        group = process_info.get("foreground_process_group_id")
        tty = process_info.get("tty")
        if (not caller or not shell or not caller[3] or caller[3] != shell[3]
                or type(group) is not int or group <= 0
                or caller[2] != group or caller[4] != group or shell[4] != group):
            return False
        if tty is not None and (not isinstance(tty, str) or not tty.startswith("/dev/")
                                or os.stat(tty).st_rdev != caller[3]):
            return False
        chain, current = [], caller
        for _ in range(32):
            if (not current or current[3] != caller[3]
                    or _registered_worker(current[0]) or _runtime(current[0])[1]):
                return False
            chain.append(current)
            if current[0] == shell[0]:
                break
            current = _process(current[1])
        else:
            return False
        foreground = [_process(item.get("pid")) for item in
                      process_info.get("foreground_processes") or [] if isinstance(item, dict)]
        if not any(p and p[2:5] == (group, caller[3], group) for p in foreground):
            return False
        return all(_process(p[0]) == p for p in chain)
    except (OSError, TypeError, ValueError):
        return False


def _native_user_tui(pid, harness):
    """Whether a seat's native process is ``harness``'s own TUI, not a service or worker.

    The seat join proves birth, descent and foreground; it does not prove this role.
    Tidy's caller seat and retire's effect target both need it before acting.
    """
    return _runtime(pid) == (harness, False) and not _registered_worker(pid)


def _runtime(pid):
    try:
        argv = process_row.argv(int(pid)) or []
        words = [part.decode("utf-8", "replace") for part in argv if part]
        name = Path(words[0]).name
        # Native daemon children rewrite argv[0] to a process title. They
        # remain service-side processes, never physical pane owners.
        if name in {"claude bg-spare", "claude bg-pty-host"}:
            return "claude", True
        if _native_claude_executable(words[0]):
            return "claude", any(w in {"daemon", "bg-pty-host", "bg-spare"} for w in words[1:3])
        if name == "codex" or name.startswith("codex-"):
            if name != "codex":
                return "codex", True
            # Codex accepts global options before the command. Skip each
            # option and its value so a config value containing "app-server"
            # cannot turn a TUI into a service, or hide the real command.
            value_options = {"-c", "--config", "--profile", "--ask-for-approval",
                             "-a", "--sandbox", "-s", "--cd", "-C", "--add-dir",
                             "--model", "-m"}
            index = 1
            command = ""
            while index < len(words):
                word = words[index]
                if word in value_options:
                    index += 2
                    continue
                if any(word.startswith(option + "=") for option in value_options):
                    index += 1
                    continue
                if word == "--oss":
                    index += 1
                    continue
                if word.startswith("-"):
                    index += 1
                    continue
                command = word
                break
            return "codex", command == "app-server"
        if name == "opencode":
            return "opencode", any(w in {"serve", "web"} for w in words[1:3])
    except (OSError, IndexError, ValueError, TypeError):
        pass
    return "", False


def codex_caller_binding(session_id, *, pid=None, environ=None, executable=None, from_hook=False):
    """Return the one proved TUI binding for an interactive Codex daemon caller.

    Inherited Herdr values are intentionally ignored. The runtime's own thread
    id selects the binding: a tool command carries its thread's
    ``CODEX_THREAD_ID``, which must name ``session_id``. A hook the daemon runs
    has none (measured 2026-09-25); only for a hook (``from_hook``) does the
    thread id the runtime handed it select the binding. Workers, service
    identities and ambiguous panes fail closed.
    """
    env = os.environ if environ is None else environ
    thread = env.get("CODEX_THREAD_ID") or ""
    if (not _THREAD_ID_RE.fullmatch(session_id or "")
            or (thread != session_id and (thread or not from_hook))):
        return None
    caller_pid = os.getpid() if pid is None else int(pid)
    if _registered_worker(caller_pid):
        return None
    caller, service = _caller_runtime(caller_pid, "codex")
    if caller is None or not service:
        return None
    bindings = codex_tui_process_bindings(session_id, pane_hint=None, executable=executable)
    if len(bindings) != 1:
        return None
    binding = bindings[0]
    if not isinstance(binding, dict) or not all(
            binding.get(key) for key in ("pid", "pid_start", "session_id", "pane")):
        return None
    if binding.get("session_id") != session_id or _registered_worker(binding["pid"]):
        return None
    record = _process(binding["pid"])
    if not record or str(record[5]) != str(binding["pid_start"]):
        return None
    return dict(binding)


def _caller_runtime(pid, harness):
    for _ in range(32):
        record = _process(pid)
        if not record or record[0] <= 1:
            break
        kind, service = _runtime(pid)
        if kind:
            return (record, service) if kind == harness else (None, False)
        pid = record[1]
    return None, False


def _native_session(pid, harness, *, codex_observation=None):
    """Exact native evidence only; no same-directory/start-time rollout guesses."""
    tools = str(Path(__file__).resolve().parents[1] / "tools")
    if tools not in sys.path:
        sys.path.insert(0, tools)
    try:
        if harness == "claude":
            from fleet.collectors import claude
            from fleet import session_registry
            record = claude.read_registry(pid) or {}
            live = _process(pid)
            if live and process_row.same_start(str(record.get("procStart") or ""), live[5]):
                # A parked frontend still names its original conversation.
                if session_registry.holds_parked_job(record):
                    return ""
                return record.get("sessionId") or ""
        elif harness == "codex":
            from fleet.process_identity import PROVEN, process_identity
            found = process_identity(pid, "codex", codex_observation=codex_observation)
            return found.session_id if found.confidence == PROVEN else ""
        elif harness == "opencode":
            from fleet.process_identity import process_identity, PROVEN
            found = process_identity(pid, harness)
            return found.session_id if found.confidence == PROVEN else ""
    except Exception:
        pass
    return ""


def _pane_process_info(pane, *, executable, server=None, socket_path=None, tmux=None,
                       moved=False):
    """``pane``'s process info. ``moved``: ``pane`` is the number a process started with, and
    Herdr answers for the pane that number names now, under its new ``pane_id``."""
    surface = _tmux_surface(pane, tmux)
    if surface is not None:
        return surface.process_info(str(pane))
    from terminal_surface import is_tmux_pane
    if is_tmux_pane(pane):
        return None
    env = _herdr_env(socket_path)
    command = [executable, *(["--session", server] if server else []),
               "pane", "process-info", "--pane", str(pane)]
    done = subprocess.run(command, capture_output=True, text=True, stdin=subprocess.DEVNULL,
                          timeout=0.5, check=False, env=env)
    if done.returncode:
        return None
    info = (json.loads(done.stdout).get("result") or {}).get("process_info") or {}
    return info if info.get("pane_id") == pane or moved and info.get("pane_id") else None


def _footer_proves_current_thread(pane, session_id, pid, process_record, group, *,
                                  executable, server=None, socket_path=None, tmux=None):
    """Use two fresh native footer reads to prove the pane's current selection."""
    if not _THREAD_ID_RE.fullmatch(session_id or "") or _registered_worker(pid):
        return False
    if _process(pid) != process_record:
        return False
    first = _read_codex_footer_threads(pane, executable=executable, socket_path=socket_path,
                                       tmux=tmux)
    if first != {session_id}:
        return False
    time.sleep(0.04)
    if _process(pid) != process_record:
        return False
    second = _read_codex_footer_threads(pane, executable=executable, socket_path=socket_path,
                                        tmux=tmux)
    if second != {session_id} or _process(pid) != process_record:
        return False
    try:
        latest = _pane_process_info(pane, executable=executable, server=server,
                                    socket_path=socket_path, tmux=tmux)
        latest_group = int((latest or {}).get("foreground_process_group_id") or 0)
        latest_pids = {int(item.get("pid")) for item in (latest or {}).get("foreground_processes") or []
                       if isinstance(item, dict) and str(item.get("pid", "")).isdigit()}
    except (OSError, subprocess.SubprocessError, ValueError, TypeError, AttributeError):
        return False
    current = _process(pid)
    return bool(latest and latest_group == group and pid in latest_pids
                and current == process_record and current[3] and current[2] == group
                and current[4] == group)


def _codex_identity_observation(codex_collector, observation=None):
    if observation is not None:
        return observation
    scoped = codex_collector._DAEMON_IDENTITY_SCOPE.get()
    return (scoped if isinstance(scoped, codex_collector.DaemonIdentityObservation)
            else codex_collector.DaemonIdentityObservation())


def _codex_info_has_foreground(info, pane, pid, group):
    if not isinstance(info, dict) or info.get("pane_id") != pane:
        return False
    try:
        info_group = int(info.get("foreground_process_group_id") or 0)
        foreground_pids = {int(item.get("pid"))
                           for item in info.get("foreground_processes") or []
                           if isinstance(item, dict) and str(item.get("pid", "")).isdigit()}
    except (TypeError, ValueError, AttributeError):
        return False
    return info_group == group and pid in foreground_pids


def _resolve_codex_pane_selection(pane, pid, process_record, group, process_sid, *,
                                  executable, server=None, socket_path=None,
                                  codex_observation=None, tmux=None):
    """Resolve selection from stable footer proof or exact process-native proof."""
    if (not pane or _registered_worker(pid)
            or (process_sid and not _THREAD_ID_RE.fullmatch(str(process_sid)))):
        return ""
    if (_process(pid) != process_record or not process_record[3]
            or process_record[2] != group or process_record[4] != group):
        return ""
    kind, service = _runtime(pid)
    if kind != "codex" or service:
        return ""

    footer = _read_codex_footer_threads(pane, executable=executable, socket_path=socket_path,
                                        tmux=tmux)
    if isinstance(footer, set) and footer:
        if len(footer) != 1:
            return ""
        selected = next(iter(footer))
        if not _THREAD_ID_RE.fullmatch(str(selected or "")):
            return ""
        if not _footer_proves_current_thread(
                pane, selected, pid, process_record, group,
                executable=executable, server=server, socket_path=socket_path, tmux=tmux):
            return ""
        current = _process(pid)
        kind, service = _runtime(pid)
        return selected if (current == process_record and current[3]
                            and current[2] == group and current[4] == group
                            and kind == "codex" and not service
                            and not _registered_worker(pid)) else ""
    if isinstance(footer, set) and getattr(footer, "state", "none") == "invalid":
        return ""
    if not process_sid:
        return ""

    # No meaningful current footer was available. Retain the process-native
    # fallback only after rechecking the exact pane and native process claim.
    from fleet.collectors import codex as codex_collector
    observation = _codex_identity_observation(codex_collector, codex_observation)
    if _native_session(pid, "codex", codex_observation=observation) != process_sid:
        return ""
    try:
        latest = _pane_process_info(pane, executable=executable, server=server,
                                    socket_path=socket_path, tmux=tmux)
    except (OSError, subprocess.SubprocessError, ValueError, TypeError, AttributeError):
        return ""
    if not _codex_info_has_foreground(latest, pane, pid, group):
        return ""
    current = _process(pid)
    kind, service = _runtime(pid)
    return process_sid if (current == process_record and current[3]
                           and current[2] == group and current[4] == group
                           and kind == "codex" and not service
                           and not _registered_worker(pid)) else ""


def _wrapped_codex_thread(pane, pid=None, session_id=None, *, executable,
                          server=None, socket_path=None, info=None, tmux=None):
    return _wrapped_native_session(pane, "codex", pid, session_id, executable=executable,
        server=server, socket_path=socket_path, info=info, tmux=tmux)


def _wrapped_native_session(pane, harness, pid=None, session_id=None, *, executable,
                            server=None, socket_path=None, info=None, tmux=None, expected=None):
    """Reuse the common attachment join and the inner runtime's native identity."""
    try:
        import importlib.util
        import session_shell
        from fleet.collectors import procscan
        from terminal_surface import caller_tmux_pane, same_tmux_pane

        # Shared with the Herdr projection; identity policy stays in the existing
        # peer join, including its independently PROVEN inner-SID conflict check.
        name = "_hearting_panel_peer_steward"
        if name not in sys.modules:
            spec = importlib.util.spec_from_file_location(
                name, Path(__file__).with_name("peer-steward.py"))
            module = importlib.util.module_from_spec(spec)
            sys.modules[name] = module
            spec.loader.exec_module(module)
        if not isinstance(info, dict) or info.get("pane_id") != pane:
            return ""
        join = sys.modules[name]._pane_shell_binding_result
        options = {"allow_unselected": True} if harness == "codex" else {}
        binding, reason = join(pane, harness, info=info, **options,
                               **({"expected": expected} if expected is not None else {}))
        if binding is None or reason:
            return ""
        # A reopened Codex has no start hook until its first turn: its seat names no thread
        # yet, so the one it was reopened with is asked for and Codex confirms it below.
        reopened = harness == "codex" and binding["sid"] == "-"
        sid = session_shell.codex_reopened_thread(binding) if reopened else binding["sid"]
        if not sid or session_id is not None and sid != session_id:
            return ""
        inner = binding["native_pid"]
        owner = binding.get("broker_pid", binding["host_pid"])
        if pid is not None and pid not in {inner, owner}:
            return ""
        record = _process(inner)
        kind, service = _runtime(inner)
        if (not record or str(record[5]) != binding["native_start"]
                or not record[3] or record[2] != record[4]
                or kind != harness or service or _registered_worker(inner)):
            return ""
        if harness == "claude" and _native_session(inner, harness) != binding["sid"]:
            return ""
        env = procscan.read_environ(inner)
        if tmux:
            native_pane, native_tmux = caller_tmux_pane(env)
            if not native_tmux or native_tmux != tmux or not same_tmux_pane(native_pane, pane):
                return ""
        elif (not env.get("HERDR_PANE_ID")     # the number it started with; the join above places it now
                or not _same_socket_endpoint(env.get("HERDR_SOCKET_PATH", ""), socket_path, server)):
            return ""
        latest = _pane_process_info(pane, executable=executable, server=server,
                                    socket_path=socket_path, tmux=tmux)
        if not latest or latest.get("pane_id") != pane:
            return ""
        current, reason = join(pane, harness, expected=binding, info=latest, **options)
        if current is None or reason:
            return ""
        # Attachment identity alone does not authorize input into a loaded-but-
        # unselected root. This is the same fresh check used by shell answers.
        selected = (session_shell.codex_reopened_shown(binding, sid) if reopened else
                    session_shell._codex_current_root(inner, binding["native_start"], sid)
                    if harness == "codex" else _native_session(inner, harness) == sid)
        if not selected:
            return ""
        if harness == "claude" and (_runtime(inner) != (harness, False)
                                     or _registered_worker(inner)):
            return ""
        return sid if _process(inner) == record else ""
    except (ImportError, OSError, subprocess.SubprocessError, ValueError, TypeError,
            AttributeError, KeyError):
        return ""


def current_codex_thread(pane, pid=None, *, executable=None, server=None, socket_path=None,
                         process_info=None, codex_observation=None, tmux=None):
    """Return the native thread proved current in this pane's foreground Codex TUI."""
    if not pane:
        return ""
    executable = _pane_reader(pane, executable)
    if not executable or pid is not None and _registered_worker(pid):
        return ""
    try:
        info = (process_info if isinstance(process_info, dict) else
                _pane_process_info(pane, executable=executable, server=server,
                                   socket_path=socket_path, tmux=tmux))
        group = int((info or {}).get("foreground_process_group_id") or 0)
        foreground_pids = {int(item.get("pid"))
                           for item in (info or {}).get("foreground_processes") or []
                           if isinstance(item, dict) and str(item.get("pid", "")).isdigit()}
    except (OSError, subprocess.SubprocessError, ValueError, TypeError, AttributeError):
        return ""
    if not info:
        return ""
    candidates = sorted(foreground_pids if pid is None else foreground_pids & {int(pid)})
    current_ids = set()
    direct_tui = False
    from fleet.collectors import codex as codex_collector
    codex_observation = _codex_identity_observation(codex_collector, codex_observation)
    for candidate in candidates:
        record = _process(candidate)
        kind, service = _runtime(candidate)
        if (kind != "codex" or service or not record or not record[3]
                or record[2] != group or record[4] != group or _registered_worker(candidate)):
            continue
        direct_tui = True
        native_sid = _native_session(candidate, "codex", codex_observation=codex_observation)
        selected = _resolve_codex_pane_selection(
            pane, candidate, record, group, native_sid, executable=executable,
            server=server, socket_path=socket_path, codex_observation=codex_observation,
            tmux=tmux)
        if selected:
            current_ids.add(selected)
    if direct_tui:
        return next(iter(current_ids)) if len(current_ids) == 1 else ""
    return _wrapped_codex_thread(pane, pid, executable=executable, server=server,
                                 socket_path=socket_path, info=info, tmux=tmux)


def current_codex_thread_for_caller(pane, *, executable=None, server=None, socket_path=None):
    """Return the caller's exact CODEX_THREAD_ID or its process_identity thread."""
    caller_pid = os.getpid()
    if _registered_worker(caller_pid):
        return None
    own, service = _caller_runtime(caller_pid, "codex")
    if own is None:
        return None
    caller_sid = os.environ.get("CODEX_THREAD_ID", "")
    if _THREAD_ID_RE.fullmatch(caller_sid):
        return caller_sid
    if service:
        return None
    return _native_session(own[0], "codex") or None


def _loader_verified_pane(pane, session_id, owner_pid, owner_start, *,
                          executable, server=None, socket_path=None, codex_observation=None,
                          tmux=None, info=None):
    """Confirm a caller-selected thread's exact loader PID in a Herdr or tmux pane."""
    if not _THREAD_ID_RE.fullmatch(session_id or "") or _registered_worker(owner_pid):
        return ""
    record = _process(owner_pid)
    kind, service = _runtime(owner_pid)
    if (not record or kind != "codex" or service or not record[3]
            or record[2] != record[4] or str(record[5]) != str(owner_start)):
        return ""
    try:
        if info is None:
            info = _pane_process_info(pane, executable=executable, server=server,
                                      socket_path=socket_path, tmux=tmux)
        group = int((info or {}).get("foreground_process_group_id") or 0)
        foreground_pids = {int(item.get("pid"))
                           for item in (info or {}).get("foreground_processes") or []
                           if isinstance(item, dict) and str(item.get("pid", "")).isdigit()}
    except (OSError, subprocess.SubprocessError, ValueError, TypeError, AttributeError):
        return ""
    if not info or info.get("pane_id") != pane:
        return ""
    if owner_pid not in foreground_pids or record[2] != group or record[4] != group:
        selected = _wrapped_codex_thread(
            pane, owner_pid, session_id, executable=executable, server=server,
            socket_path=socket_path, info=info, tmux=tmux)
        return pane if selected == session_id else ""
    process_sid = _native_session(owner_pid, "codex", codex_observation=codex_observation)
    selected = _resolve_codex_pane_selection(
        pane, owner_pid, record, group, process_sid, executable=executable,
        server=server, socket_path=socket_path, codex_observation=codex_observation, tmux=tmux)
    return pane if selected == session_id else ""


def codex_tui_process_bindings(session_id, *, pane_hint=None, executable=None,
                               codex_observation=None, pids=None):
    """Return exact live Codex TUI PID/start bindings for one native thread.

    ``pids`` limits the look to those processes; each other window costs its own pane read."""
    if not _THREAD_ID_RE.fullmatch(session_id or ""):
        return []
    from fleet.collectors import procscan
    from terminal_surface import caller_tmux_pane, is_tmux_pane, same_tmux_pane

    executable = executable or shutil.which("herdr")
    tmux_found = shutil.which("tmux")
    if not executable and not tmux_found:
        return []
    process_ids = process_row.pids() if pids is None else pids
    if process_ids is None:
        return []
    candidates = {}
    from fleet.collectors import codex as codex_collector
    from fleet.collectors.herdr import pid_in_panes
    codex_observation = _codex_identity_observation(codex_collector, codex_observation)
    looked = {}

    def herdr_info(address, socket_path):
        """The pane ``address`` names now, read once per look: several TUIs may ask for it."""
        if (address, socket_path) not in looked:
            looked[address, socket_path] = _pane_process_info(
                address, executable=executable, socket_path=socket_path, moved=True)
        return looked[address, socket_path]

    def holds(info, pid):
        """Whether ``pid`` is or descends from ``info``'s foreground (as deep as the seat join)."""
        return pid_in_panes(pid, set(), {row.get("pid") for row in info.get("foreground_processes") or ()
                                         if isinstance(row, dict)}, max_depth=32)

    windows = {}

    def holding_info(pid, socket_path):
        """The one Codex window of this endpoint that holds ``pid`` now, else None."""
        if socket_path not in windows:
            done = subprocess.run([executable, "pane", "list"], capture_output=True, text=True,
                                  stdin=subprocess.DEVNULL, timeout=0.5, check=False,
                                  env=_herdr_env(socket_path))
            rows = [] if done.returncode else (json.loads(done.stdout).get("result") or {}).get("panes")
            windows[socket_path] = [row["pane_id"] for row in rows or ()
                                    if isinstance(row, dict) and row.get("agent") == "codex"
                                    and row.get("pane_id")]
        found = [info for info in (herdr_info(address, socket_path) for address in windows[socket_path])
                 if info and holds(info, pid)]
        return found[0] if len(found) == 1 else None

    for owner_pid in process_ids:
        try:
            kind, service = _runtime(owner_pid)
            record = _process(owner_pid)
            if kind != "codex" or service or not record or _registered_worker(owner_pid):
                continue
            # The pane and endpoint checks read only the environment; the session
            # proof walks every process's fd table, so only the frontends they
            # leave reach it, inside _loader_verified_pane.
            owner_env = procscan.read_environ(owner_pid)
            pane = str(owner_env.get("HERDR_PANE_ID") or "").strip()
            tmux = None
            if not pane:
                # A TUI outside Herdr is bound through the tmux server it was started in.
                pane, tmux = caller_tmux_pane(owner_env)
                if not tmux_found:
                    continue
            elif not executable:
                continue
            if not pane or tmux and pane_hint and pane != pane_hint and not same_tmux_pane(
                    pane, pane_hint):
                continue
            # The endpoint travels with the pane. An empty value is an explicit
            # default-endpoint binding, never permission to inherit another socket.
            socket_path = "" if tmux else str(owner_env.get("HERDR_SOCKET_PATH") or "")
            if not tmux and owner_env.get("AGENT_HERDR_SESSION") and not socket_path:
                continue  # a named server without its socket path cannot be carried safely
            info = None
            if not tmux:
                # HERDR_PANE_ID stays what it was when the TUI started; a moved TUI sits
                # elsewhere. Another window's TUI is looked at only if the hinted pane holds it.
                other = bool(pane_hint) and pane != pane_hint
                if other and is_tmux_pane(pane_hint):
                    continue
                info = herdr_info(pane_hint if other else pane, socket_path)
                if not info or other and (info["pane_id"] != pane_hint or not holds(info, owner_pid)):
                    continue
                pane = info["pane_id"]

            def proved():
                return _loader_verified_pane(
                    pane, session_id, owner_pid, record[5], executable=executable or "tmux",
                    socket_path=socket_path, codex_observation=codex_observation, tmux=tmux,
                    info=info)

            found = proved()
            if not found and not pane_hint and info and not holds(info, owner_pid):
                # Two windows can carry one start number, and Herdr answers it with one of
                # them. Asked by session alone, look for the window that holds this TUI.
                info = holding_info(owner_pid, socket_path)
                if info:
                    pane = info["pane_id"]
                    found = proved()
            if found:
                binding = (owner_pid, str(record[5]), pane, socket_path)
                candidates[binding] = {
                    "pid": owner_pid, "pid_start": str(record[5]),
                    "session_id": session_id, "pane": pane,
                    "socket_path": socket_path,
                }
                if tmux:
                    candidates[binding]["tmux"] = tmux
        except Exception:
            continue
    return [candidates[key] for key in sorted(candidates)]


def codex_tui_pane_endpoint(session_id, *, pane_hint=None, executable=None,
                            codex_observation=None, pids=None):
    """Return the unique proven ``(pane, socket_path)`` for a current Codex thread."""
    bindings = codex_tui_process_bindings(
        session_id, pane_hint=pane_hint, executable=executable,
        codex_observation=codex_observation, pids=pids)
    endpoints = {(item["pane"], item["socket_path"]) for item in bindings}
    return next(iter(endpoints)) if len(endpoints) == 1 else None


def codex_tui_processes_for_session(session_id, *, codex_observation=None):
    """Return exact live native Codex TUI process identities for a thread."""
    if not _THREAD_ID_RE.fullmatch(session_id or ""):
        return []
    process_ids = process_row.pids()
    if process_ids is None:
        return []
    found = []
    from fleet.collectors import codex as codex_collector
    codex_observation = _codex_identity_observation(codex_collector, codex_observation)
    for pid in process_ids:
        try:
            kind, service = _runtime(pid)
            record = _process(pid)
            if kind != "codex" or service or not record or _registered_worker(pid):
                continue
            if (_native_session(pid, "codex", codex_observation=codex_observation) != session_id
                    or _process(pid) != record):
                continue
            found.append({"pid": pid, "pid_start": str(record[5]), "session_id": session_id})
        except Exception:
            continue
    return found


def _same_socket_endpoint(owner_socket, requested_socket, server):
    requested = (os.environ.get("HERDR_SOCKET_PATH", "")
                 if requested_socket is None else str(requested_socket or ""))
    if server and not requested:
        return False
    if bool(owner_socket) != bool(requested):
        return False
    if not owner_socket:
        return True
    return os.path.realpath(owner_socket) == os.path.realpath(requested)


def _shell_seat_pane(pane, harness, sid, pid, *, executable, server=None, socket_path=None,
                     tmux=None):
    """``pane`` when its session-shell seat is the caller's session, ``""`` when the
    seat belongs to someone else, None when the pane is not a shell seat.

    The seat join (``session_shell.pane_seat``) already proves the pane's foreground
    owns the attachment and the native TUI's birth. The caller is that seat when its
    nearest runtime is the attachment's native TUI or a service it started (OpenCode
    runs tools in its own child server), or a shared Codex daemon caller naming the
    attachment's thread. Nothing else is re-proved here.
    """
    if not pane or harness not in {"claude", "codex", "opencode"}:
        return None
    try:
        import session_shell
        if not session_shell.bindings(harness=harness):
            return None
        info = _pane_process_info(pane, executable=executable, server=server,
                                  socket_path=socket_path, tmux=tmux)
        binding = session_shell.pane_seat(info, harness)
        if binding is None:
            return None
        caller = os.getpid() if pid is None else int(pid)
        if _registered_worker(caller):
            return ""
        own, service = _caller_runtime(caller, harness)
        target = sid or (os.environ.get("CODEX_THREAD_ID", "") if harness == "codex" else "")
        if own is None or (target and binding["sid"] != target):
            return ""
        native = binding["native_pid"]
        if not _native_user_tui(native, harness):
            return ""  # a service or registered worker behind the shell is no user seat
        # Protection, not re-proof: a shared Codex daemon retains several roots, so
        # its caller's thread must be the one the TUI selects now. The TUI itself
        # (a new thread before its rollout exists) is refused only by a proven
        # different native thread.
        if harness == "codex" and service and not session_shell._codex_current_root(
                native, binding["native_start"], binding["sid"]):
            return ""
        if harness == "codex" and not service:
            from fleet.collectors import codex as codex_collector
            current = codex_collector.session_id_of_process(native, fresh=True)
            if current and current != binding["sid"]:
                return ""
        if harness == "claude" and _native_session(native, harness) != binding["sid"]:
            return ""  # Claude's own record: a parked or reselected TUI no longer owns it
        if own[0] == native and not service:
            return str(pane)
        if service and (harness == "opencode" and session_shell._descends(own[0], native)
                        or harness == "codex" and target == binding["sid"]):
            return str(pane)
        return ""
    except (ImportError, OSError, subprocess.SubprocessError, ValueError, TypeError,
            AttributeError, KeyError):
        return None


def verified_pane(pane, harness, sid=None, *, pid=None, executable=None, server=None,
                  socket_path=None, codex_observation=None, tmux=None):
    """Return the hinted pane only with a live physical or exact session binding.

    Tools and hooks may have pipes for stdio; their nearest runtime must be the
    foreground process on the pane's actual controlling tty. Shared services
    instead need the requested session proven by that foreground runtime.
    Codex selection comes from process_identity for the foreground TUI. A visible
    footer is a confirmation and rejects a conflicting thread; CODEX_THREAD_ID
    identifies shared-daemon callers, whose pane is resolved through the TUI PID.
    PID/start and foreground tty/group are re-read before accepting either path.
    A tmux pane id (``%N``) is read through that tmux server with the same proof.
    """
    if harness not in {"claude", "codex", "opencode"} or (not pane and harness != "codex"):
        return ""
    executable = _pane_reader(pane, executable)
    if not executable and not (harness == "codex" and not pane and shutil.which("tmux")):
        return ""
    seat = _shell_seat_pane(pane, harness, sid, pid, executable=executable, server=server,
                            socket_path=socket_path, tmux=tmux)
    if seat is not None:
        return seat
    if harness == "codex":
        try:
            caller_pid = os.getpid() if pid is None else int(pid)
            if _registered_worker(caller_pid):
                return ""
            own, service = _caller_runtime(caller_pid, "codex")
            if not own:
                return ""
            caller_sid = os.environ.get("CODEX_THREAD_ID", "")
            if sid is not None and (not isinstance(sid, str) or not _THREAD_ID_RE.fullmatch(sid)):
                return ""
            target_sid = sid if sid is not None else caller_sid
            if not target_sid and not service:
                target_sid = _native_session(own[0], "codex")
            if not target_sid or not _THREAD_ID_RE.fullmatch(target_sid):
                return ""
            pair = codex_tui_pane_endpoint(
                target_sid, pane_hint=str(pane or "").strip() or None,
                executable=executable, codex_observation=codex_observation)
            if not pair or not _same_socket_endpoint(pair[1], socket_path, server):
                return ""
            from terminal_surface import is_tmux_pane
            if pane and not is_tmux_pane(pane) and pair[0] != str(pane).strip():
                return ""  # a moved window's first number is not an address to answer with
            return pair[0]
        except Exception:
            return ""
    try:
        info = _pane_process_info(pane, executable=executable,
                                  server=server, socket_path=socket_path, tmux=tmux)
        if not info:
            return ""
        group = int(info.get("foreground_process_group_id") or 0)
        own, service = _caller_runtime(os.getpid() if pid is None else pid, harness)
        if not own:
            return ""
        for item in info.get("foreground_processes") or []:
            foreground = _process(item.get("pid")) if isinstance(item, dict) else None
            if not foreground or not foreground[3] or foreground[2] != group or foreground[4] != group:
                continue
            kind, foreground_service = _runtime(foreground[0])
            if kind != harness or foreground_service:
                continue
            if harness == "codex" and pid is not None and _registered_worker(foreground[0]):
                continue
            # A current footer proves selection only for the caller's physical
            # frontend (or the existing shared-service path). An inherited pane
            # hint cannot transfer ownership to another foreground Codex process.
            if (harness == "codex" and sid and not service
                    and own[0] != foreground[0]):
                continue
            native_sid = _native_session(foreground[0], harness) if sid else ""
            physical = (not service and own[0] == foreground[0]
                        and (pid is None or not sid or native_sid == sid))
            exact = bool(sid and native_sid == sid
                         and ((service and harness in {"codex", "opencode"})
                              or _native_session(own[0], harness) == sid))
            attached_bg = False
            if (harness == "claude" and sid and service
                    and (pid is None or int(pid) == os.getpid())):
                # A promoted bg-spare has no foreground tty. Its exact live
                # job declaration and this pane's attach argv form one proof.
                from session_tidy_native import caller_target, live
                target = caller_target("claude")
                record = live(target) if target else None
                if (target and record and target["pid"] == own[0]
                        and str(target["start"]) == str(own[5])
                        and record.get("sessionId") == sid
                        and record.get("jobId") == target["job"]):
                    words = [part for part in process_row.argv(foreground[0]) or () if part]
                    job = target["job"].encode()
                    attached_bg = (len(words) == 3 and _native_claude_executable(os.fsdecode(words[0]))
                                   and words[1:] == [b"attach", job])
                    if attached_bg:
                        latest = _pane_process_info(pane, executable=executable,
                                                    server=server, socket_path=socket_path,
                                                    tmux=tmux)
                        latest_pids = {int(item.get("pid")) for item in (latest or {}).get("foreground_processes") or []
                                       if isinstance(item, dict) and str(item.get("pid", "")).isdigit()}
                        attached_bg = bool(int((latest or {}).get("foreground_process_group_id") or 0) == group
                                           and foreground[0] in latest_pids
                                           and live(target) == record)
            codex_current = bool(harness == "codex" and sid
                                 and (pid is None or own[0] == int(pid)))
            footer_exact = bool(
                sid and codex_current
                and _footer_proves_current_thread(
                    pane, sid, foreground[0], foreground, group, executable=executable,
                    server=server, socket_path=socket_path, tmux=tmux))
            binding = (footer_exact if codex_current else physical or exact or attached_bg)
            if (binding
                    and _process(foreground[0]) == foreground and _process(own[0]) == own):
                return str(pane)
    except (OSError, subprocess.SubprocessError, ValueError, TypeError, AttributeError):
        pass
    return ""
