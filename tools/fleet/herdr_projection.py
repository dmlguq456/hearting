#!/usr/bin/env python3
"""One pane-title projection shared by Claude, Codex, and OpenCode.

A pane header is the only identity surface all three harnesses share. Each runtime draws
its own status line differently and none of them can be made to agree, so the identity —
which session this is, and whether it is a steward — goes on the outside, in the herdr
pane header, where the shape is ours to fix (user 2026-09-09: "그 바깥에 장치를 두는게
맞겠다"). The header reads

    [3a] claude   통신 표시 일관성 수정
    [b0] ⚑ claude 하팅 감독 — 네 세션 관리

Both halves go into `title`, because that is the only field herdr paints above the pane:
`display_agent` is reported too and herdr stores it, but a pane whose `display_agent` said
``[6b] claude`` for hours still showed no identity until `title` was filled (measured
2026-09-10 — the user watched that A/B and said "제목은 뜨는데 id는 여전히 안뜨는데. 그게
중요한건데"). Nothing here generates a summary; it only projects one.

Display-only and fail-soft throughout: no herdr, no pane, no title, or a slow formatter
all mean "report less", never an error. Registered workers project nothing at all — the
pane belongs to the interactive session that owns it.

Every herdr report from a hook — this projection and `hooks/herdr-agent-state.sh` — asks
`may_report()` first. A process may report a session only when it IS that session's
runtime, proven from the process itself, never from the payload or the environment
(OpenCode proves the harness only — see `may_report`). For Codex, process_identity
proves the thread through the daemon loader's exact foreground PID. A visible footer
confirms the thread and refuses a disagreement; an absent footer does not erase the
process proof. Shared services use the caller's CODEX_THREAD_ID to locate that TUI.
Ambiguous process ownership proves nothing. Test suites run the real
hooks with fake session ids while inheriting the interactive pane's `HERDR_PANE_ID` and
often strip the worker markers, so the worker check alone let `directpromptsid` repaint a
live pane as `[0d] codex` and take over its `agent_session_id` (2026-09-24). When the
identity cannot be established the report is skipped: the header keeps its previous text
until the real session's next hook (user decision, 2026-09-24 stale-title).
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from pathlib import Path

_TOOLS = str(Path(__file__).resolve().parents[1])
if _TOOLS not in sys.path:
    sys.path.insert(0, _TOOLS)

from fleet.session_handle import (_cell_width, clip_cells,  # noqa: E402
                                  current_session_subject, resolve_display_inputs, resolve_tag,
                                  sanitize_title)

HARNESSES = ("claude", "codex", "opencode")
_AGENT_W = 24            # herdr's display_agent budget
_TITLE_W = 48            # herdr's title budget
_STEWARD_MARK = "⚑"
_FORMATTER_TIMEOUT = 0.2
_HERDR_TIMEOUT = 0.5
_WORKER_ENV = ("AGENT_DISPATCH_CHILD", "AGENT_DISPATCH_DEPTH", "OPENCODE_DISPATCH_SLUG",
               "FLEET_TITLE_REFRESH", "MEM_DISTILL")


def is_worker() -> bool:
    """A registered/background worker never owns the interactive pane header (D-42)."""
    if os.environ.get("AGENT_SESSION_ROLE") == "worker":
        return True
    return any(os.environ.get(name) for name in _WORKER_ENV)


_MAX_ANCESTORS = 32


def _parent(pid: int):
    try:
        with open("/proc/%d/stat" % pid, "rb") as handle:
            return int(handle.read().rsplit(b")", 1)[1].split()[1])
    except (OSError, ValueError, IndexError):
        return None


def _comm(pid: int) -> str:
    try:
        with open("/proc/%d/comm" % pid, encoding="utf-8", errors="replace") as handle:
            return handle.read().strip()
    except OSError:
        return ""


def runtime_identity():
    """``(harness, session_id | None)`` of the nearest runtime process above this one.

    Walks this process and its ancestors and asks Fleet's own collectors which session
    each one is — never a second copy of their resolution:

    - Claude: `collectors.claude.session_id_of_process` (its `sessions/<pid>.json`, else
      the statusline tap matched by pid + start time, for the hours a live process's
      registry file goes missing — F-25 tier 2);
    - Codex: a process named ``codex``/``codex-*`` is the runtime only once
      `collectors.codex.session_id_of_process` proves its thread through a held rollout
      or the daemon loader's unique TUI PID. A process without either proof is passed
      over for the ancestor that is, and no proof anywhere means ``("codex", None)``;
    - OpenCode: a process named ``opencode`` — its session id is the one its own TUI
      selection record proves, else ``("opencode", None)`` (a start-time ``--session``
      is not proof: the TUI may have switched since).

    Every harness is read through `fleet.process_identity`, the one record shape.

    ``(None, None)`` when no runtime is found — CI, a detached helper, a test with a fake
    config dir.
    """
    from fleet.process_identity import PROVEN, process_identity
    pid, codex_seen = os.getpid(), False

    for _ in range(_MAX_ANCESTORS):
        if not pid or pid <= 1:
            break
        found = process_identity(pid, "claude")
        if found.confidence == PROVEN:
            return "claude", found.session_id
        comm = _comm(pid)
        if comm == "codex" or comm.startswith("codex-"):
            codex_seen = True
            found = process_identity(pid, "codex")
            if found.confidence == PROVEN:
                return "codex", found.session_id
        elif comm == "opencode":
            found = process_identity(pid, "opencode")
            return "opencode", found.session_id if found.confidence == PROVEN else None
        pid = _parent(pid)
    return ("codex", None) if codex_seen else (None, None)


def _end_with_test(child):
    """End a detached ``child`` with the test that started it (utilities/detached_lifetime.py)."""
    utilities = str(Path(__file__).resolve().parents[2] / "utilities")
    if utilities not in sys.path:
        sys.path.append(utilities)
    try:
        from detached_lifetime import bind
    except ImportError:
        return child
    return bind(child)


def verified_pane(pane, harness, session_id=None, **kwargs):
    utilities = str(Path(__file__).resolve().parents[2] / "utilities")
    if utilities not in sys.path:
        sys.path.insert(0, utilities)
    from pane_ownership import verified_pane as verify
    return verify(pane, harness, session_id, **kwargs)


def _nearest_codex_pid():
    """Return the nearest Codex process in this hook's ancestry, if any."""
    pid = os.getpid()
    for _ in range(_MAX_ANCESTORS):
        if not pid or pid <= 1:
            break
        comm = _comm(pid)
        if comm == "codex" or comm.startswith("codex-"):
            return pid
        pid = _parent(pid)
    return None


def may_report(harness: str, session_id: str, *, worker=None, pane_id=None) -> bool:
    """The ONE decision whether this process may report ``session_id`` to herdr.

    - never for a registered/background worker (D-42);
    - Claude: the nearest runtime above this process must be proven to be on
      ``session_id`` (see `runtime_identity`); the payload and environment are never proof;
    - Codex: process_identity must prove ``session_id`` for the foreground TUI in its
      pane; a visible footer confirms it and rejects a different selection;
    - OpenCode: the nearest runtime must be OpenCode, and when that process proves its
      session (its TUI selection record) the id must match it. A process
      that proves none — an older TUI without the selection record — keeps the
      harness-only check, so its id is reported as before.
    Unknown identity is a refusal, never a guess: the header keeps its previous text.
    """
    harness = str(harness or "").lower()
    if harness not in HARNESSES or not isinstance(session_id, str) or not session_id:
        return False
    if worker if worker is not None else is_worker():
        return False
    runtime, own = runtime_identity()
    if runtime != harness:
        return False
    pane = pane_id or os.environ.get("HERDR_PANE_ID")
    if harness == "codex":
        # The callback's exact thread id is checked against the TUI process identity;
        # if a footer is visible, pane_ownership also rejects a conflicting selection.
        pid = _nearest_codex_pid()
        return bool(pid and verified_pane(pane, harness, session_id, pid=pid))
    if not (runtime == "opencode" and own is None) and own != session_id:
        return False
    if not verified_pane(pane, harness, session_id):
        return False
    return True


def session_title(harness: str, session_id: str) -> str:
    """Share Fleet's explicit-user-name / last-successful-title / blank ladder."""
    runtime_name = None
    try:
        runtime_name = resolve_display_inputs(harness, session_id).get("runtime_name")
    except Exception:
        pass
    title = None
    try:
        from fleet.titles import last_title
        title = last_title(session_id, harness=harness)
    except Exception:
        pass
    return current_session_subject(runtime_name, title)


def _published_steward_relations():
    """The runner-published role relations, or ``None`` when unavailable."""
    try:
        utilities = str(Path(__file__).resolve().parents[2] / "utilities")
        if utilities not in sys.path:
            sys.path.insert(0, utilities)
        import dispatch_recipient_inbox as inbox
        return inbox.read_steward_relations(inbox.dispatch_inbox_root())
    except Exception:
        return None


def is_steward(harness: str, session_id: str, *, published_only: bool = False) -> bool:
    """True when this session's marker holds steward ROLE evidence.

    Uses Fleet's role lookup and its confirmed native-clear aliases, so a new
    conversation keeps the same role on both displays without copying a marker.
    The Stop hook asks this for one pane header, so a session whose own evidence
    names neither itself nor an alias returns before Fleet enumerates every live
    agent; only a possible steward pays for the full role resolution.

    ``published_only`` is the Stop header's display path: it reuses the
    runner-published relation observation and falls back to one live read only
    when that file is missing or unreadable. Authority paths and Fleet keep the
    live read (the default).
    """
    if not session_id:
        return False
    try:
        from fleet.collectors.herdr import _clear_gpu_session_aliases
        from fleet.collectors import steward as steward_collector
        markers = steward_collector.read_markers()
        if not markers:
            return False
        cwd = os.getcwd()
        harness_key = str(harness or "").lower()
        pane = os.environ.get("HERDR_PANE_ID")
        # The shell may already have read this pane's display ancestry. Its
        # observation rechecks the ledger and repository inputs on each draw.
        drawn = steward_collector._drawn_pane_ids(harness, session_id, pane, cwd) if published_only else None
        aliases = drawn[1] if drawn is not None else _clear_gpu_session_aliases(harness, session_id, pane, cwd)
        relations = _published_steward_relations() if published_only else None
        if relations is None:
            relations = steward_collector.read_relations()
        if not steward_collector.self_role_candidate(
                harness, session_id, aliases=aliases, markers=markers,
                relations=relations):
            return False
        sessions = steward_collector._projection_sessions()
        live = {(str(getattr(row, "harness", "") or "").lower(),
                 getattr(row, "session_id", None)) for row in sessions}
        aliases = [sid for sid in aliases if (harness_key, sid) not in live]
        targets = steward_collector.role_targets(
            harness, session_id, aliases=aliases, markers=markers, cwd=cwd,
            sessions=sessions, include_native=True, _relations=relations)
        # The normal hook owns its cwd even before herdr has published a SID.
        return steward_collector.role_flag(harness, session_id, aliases=aliases,
                                           markers=markers, cwd=cwd, sessions=sessions,
                                           _targets=targets, _relations=relations)
    except Exception:
        pass
    return False


def _tag_metadata_identity(agent):
    harness = agent.get("agent")
    identity = agent.get("agent_session") or {}
    pane = agent.get("pane_id")
    if (harness not in HARNESSES or not pane
            or not isinstance(identity, dict) or identity.get("kind") != "id"
            or identity.get("agent", harness) != harness):
        return None
    sid = identity.get("value")
    return (pane, harness, sid) if isinstance(sid, str) and sid else None


# A pass starts header redraws for this long after its first; the panes left wait for the next
# full collection, which finds them still mismatched. One redraw is bounded by its own timeouts.
_REDRAW_BUDGET_S = 0.5


def refresh_observed_tag_metadata(agents) -> None:
    """Redraw the headers of ``agents`` (a full collection's panes) that show another number.

    Each write updates only the same currently observed pane: right before it is sent, Herdr is
    read again (not this pass's census view) and the pane's identity and number are checked. It
    never changes session identity/lifecycle, never prompts or wakes the pane's session, and
    sends nothing when every header is right.
    """
    from fleet.collectors.herdr import list_agents
    herdr = shutil.which("herdr")
    if not herdr:
        return
    targets = _tag_metadata_targets(agents)
    deadline = time.monotonic() + _REDRAW_BUDGET_S
    for number, (observed, held) in enumerate(targets):
        if number and time.monotonic() >= deadline:
            break
        pane, harness, sid = observed
        metadata = _metadata_command(herdr, harness, sid, pane, held=held)
        # Titles and personal formatters may be slow. Confirm the target after
        # all preparation, immediately before sending, on a new Herdr read.
        current = list_agents(fresh=True)
        peers = [row for row in current or [] if row.get("pane_id") == observed[0]]
        if len(peers) == 1 and _tag_metadata_identity(peers[0]) == observed:
            prepared = re.match(r"^\[([0-9a-f]{2})\]",
                                metadata[metadata.index("--display-agent") + 1])
            if prepared and prepared.group(1) == resolve_tag(harness, held or sid):
                _send_projection(metadata, None)
                _remember_header(observed, held, metadata)


# The header this process last sent to (or found already on) each pane it refreshes:
# ``{(pane, harness, sid): (held, display_agent, title)}``. Process-local, never stored, and
# narrowed on every pass to the panes that pass looks at, so it does not grow.
_HEADERS = {}
_HEADERS_LOCK = threading.Lock()
# The header a pane showing a held session (or just leaving one) should have, with what it was
# computed from: ``{(pane, harness, sid): (inputs, (held, display_agent, title))}``. The same
# number, sessions, title and answer wait give the same header, so a pass where none of them
# changed runs no formatter or steward judgment for the pane (a steward mark alone that changes
# shows with the next change of these). Narrowed like ``_HEADERS``.
_WANTED = {}


def _header_of(held, command):
    display = command[command.index("--display-agent") + 1] if "--display-agent" in command else ""
    title = command[command.index("--title") + 1] if "--title" in command else ""
    return held, display, title


def _remember_header(identity, held, command):
    if command:
        with _HEADERS_LOCK:
            _HEADERS[identity] = _header_of(held, command)


def _tag_metadata_targets(agents):
    """``((pane, harness, sid), held)`` for each pane whose header is not the current one.

    ``held`` is the session a window pane shows when its conversation was sent to the
    background: the pass's decision, carried by the pane as ``held_session``
    (``session_tags.assign``), never judged again here. Such a pane keeps its number when the
    held session continues it, so its header is also refreshed when its title is not the one
    the held session's header has now (same text: no write). A pane whose herdr record carries
    no title is judged by its number only, so an unknown title never repeats a write.

    The title is also judged once when a link has just ended (this process last wrote the pane's
    header for a held session): the header goes back to the window's own. A header this process
    already sent to, or found on, the same pane is not sent again, even when herdr reports
    another title (another source, a person's edit, a reshaped string)."""
    agents = list(agents or ())
    with _HEADERS_LOCK:
        known, computed = dict(_HEADERS), dict(_WANTED)
    found, present, settled, waits = [], set(), {}, []
    for agent in agents:
        identity = _tag_metadata_identity(agent)
        if identity is None:
            continue
        present.add(identity)
        pane, harness, sid = identity
        held = agent.get("held_session") if harness == "claude" else None
        held = held if isinstance(held, str) and held and held != sid else None
        tag = resolve_tag(harness, held or sid)
        shown = re.match(r"^\[([0-9a-f]{2})\]", str(agent.get("display_agent") or ""))
        if not tag:
            continue
        stale = not shown or shown.group(1) != tag
        last = known.get(identity)
        if not stale and (held or (last and last[0])) and isinstance(agent.get("title"), str):
            if not waits:
                waits.append(_wait_view())
            inputs = (held, tag, session_title(harness, held or sid),
                      _waiting(harness, sid, held, waits[0]))
            if computed.get(identity, (None,))[0] == inputs:
                wanted = computed[identity][1]
            else:
                wanted = _header_of(held, _metadata_command("herdr", harness, sid, pane, held=held))
                computed[identity] = (inputs, wanted)
            if wanted[2] == agent["title"]:
                settled[identity] = wanted
            else:
                stale = last != wanted
        if stale:
            found.append((identity, held))
    with _HEADERS_LOCK:
        for memory in (_HEADERS, _WANTED):
            for identity in list(memory):
                if identity not in present:
                    del memory[identity]
        _HEADERS.update(settled)
        _WANTED.update((identity, value) for identity, value in computed.items() if identity in present)
    return found


def compose(harness: str, session_id: str, *, tag=None, steward=None, title=None,
            label=None, display_relations: bool = False) -> tuple:
    """→ ``(display_agent, title)`` in the fixed order number → ⚑ → harness → summary.

    ``label`` lets a user formatter rename the middle harness word; the badge and the
    steward mark stay ours, so a personal formatter cannot quietly delete the two things
    that identify the session.
    """
    harness = str(harness or "").lower()
    if tag is None:
        tag = resolve_tag(harness, session_id)
    if steward is None:
        steward = is_steward(harness, session_id, published_only=display_relations)
    if title is None:
        title = session_title(harness, session_id)
    middle = sanitize_title(label) or harness or "agent"
    if steward:
        middle = _STEWARD_MARK + " " + middle
    agent = ("[%s] %s" % (tag, middle)) if tag else middle
    return clip_cells(agent, _AGENT_W), clip_cells(sanitize_title(title), _TITLE_W)


_HEADER_W = 72           # herdr paints one string above the pane; give the summary room


def header_title(agent: str, title: str) -> str:
    """`[6b] ⚑ claude 요약` — the ONE string herdr actually paints above the pane.

    `display_agent` is reported as well, but herdr does not paint it on the pane header.
    Measured 2026-09-10: four panes carried `[6b] claude` in `display_agent` for hours
    while their headers showed no identity at all, and a header only started saying
    something once `title` was filled — the user watched exactly that A/B happen and
    reported "제목은 뜨는데 id는 여전히 안뜨는데. 그게 중요한건데".

    So the requested format — number, steward mark, harness, then the summary
    (user 2026-09-09: "세션 번호를 herdr의 pane 상단 제목에 뜨게끔 하자 요약과 더불어서",
    "맨 앞에 harness 이름은 뜨게끔") — is joined here, into the field that reaches the
    header. The badge comes first and is never the part that gets clipped: a summary
    truncated by a few characters still reads, an identity truncated does not.
    """
    agent = sanitize_title(agent)
    title = sanitize_title(title)
    if not agent:
        return clip_cells(title, _HEADER_W)
    if not title:
        return clip_cells(agent, _HEADER_W)
    room = _HEADER_W - _cell_width(agent) - 1
    if room <= 0:
        return clip_cells(agent, _HEADER_W)
    return agent + " " + clip_cells(title, room)


def _formatter_path() -> Path:
    override = os.environ.get("HERDR_SESSION_METADATA_FORMATTER")
    if override:
        return Path(override).expanduser()
    config = Path(os.environ.get("XDG_CONFIG_HOME") or (Path.home() / ".config"))
    return config / "hearting" / "herdr-session-metadata"


def _formatter_overrides(harness: str, session_id: str, title: str) -> tuple:
    """F-95's optional personal formatter → ``(label, title)`` overrides, else ``(None, None)``."""
    formatter = _formatter_path()
    try:
        if not formatter.is_file() or not os.access(formatter, os.X_OK):
            return None, None
        result = subprocess.run(
            [str(formatter), "--harness", harness, "--session-id", session_id,
             "--summary", title],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
            timeout=_FORMATTER_TIMEOUT, check=False)
        if result.returncode or len(result.stdout.encode("utf-8")) > 4096:
            return None, None
        value = json.loads(result.stdout)
        if not isinstance(value, dict):
            return None, None
        return value.get("display_agent"), value.get("title")
    except Exception:
        return None, None


_PROOF_WAIT_S = 90
# session_tidy.record_event writes every recorded start seq in epoch microseconds;
# Herdr compares a source's seq in that harness's native publisher unit.
_LEDGER_SEQ_TO_HERDR = {"claude": 1000, "codex": 1000, "opencode": 1}
_THREAD_ID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")


def _codex_status_line_feasibility() -> str:
    """Read only the current direct Codex frontend's known effective config."""
    try:
        from fleet.collectors import procscan
        pid = _nearest_codex_pid()
        if not pid or procscan.is_shared_codex_daemon(pid):
            return "unknown"
        argv = procscan._read_argv(pid)
        if procscan.invocation_mode("codex", argv) != "session":
            return "unknown"
        env = procscan.read_environ(pid)
        home = env.get("CODEX_HOME")
        if not home and env.get("HOME"):
            home = os.path.join(env["HOME"], ".codex")
        if not home:
            return "unknown"
        utilities = str(Path(__file__).resolve().parents[2] / "utilities")
        if utilities not in sys.path:
            sys.path.insert(0, utilities)
        from codex_tui_config import status_line_capability_for_home
        return status_line_capability_for_home(home, argv=argv)
    except Exception:
        return "unknown"


def _in_shared_codex_service() -> bool:
    """True when this hook runs inside the shared background Codex service.

    That service inherits the environment of whichever pane or shell first started
    it, so its HERDR_PANE_ID names that pane, not the session whose hook is running.
    """
    pid = os.getpid()
    for _ in range(_MAX_ANCESTORS):
        if not pid or pid <= 1:
            return False
        if _comm(pid) == "codex":
            try:
                with open("/proc/%d/cmdline" % pid, "rb") as handle:
                    args = handle.read().split(b"\0")
            except OSError:
                return False
            return b"app-server" in args and not any(b"managed-sessions" in arg for arg in args)
        pid = _parent(pid)
    return False


def _defer_until_proven(session_id: str, report_session: bool, *,
                        session_seq=None, session_start_source=None, reopened=False) -> None:
    """Report a Codex session its own hook could not prove, once its TUI is proven.

    A Codex TUI started without the managed app-server attaches to the user's shared
    background Codex service, which runs the hooks in that service's environment: no
    HERDR_PANE_ID, and the hook's ancestor is the service rather than the pane's TUI. The
    TUI also has no provable thread until its first turn starts. Either way the pane
    stayed anonymous, so a detached helper waits for the board's resolver to prove a live
    TUI on this session and reports to the pane herdr gave that TUI.

    ``reopened``: the session shell just reopened this session (`codex resume <id>`). Its
    start hook waits for the first turn, so `_await_reopened` reports it once meanwhile.
    """
    if not _THREAD_ID.fullmatch(session_id or ""):
        return
    if _codex_status_line_feasibility() == "incapable":
        return
    command = [sys.executable, str(Path(__file__).resolve()), "--harness", "codex",
               "--session-id", session_id, "--reopened" if reopened else "--await-codex-tui"]
    if not report_session:
        command.append("--no-report-session")
    if session_seq is not None:
        command += ["--seq", str(session_seq)]
    if session_start_source is not None:
        command += ["--session-start-source", session_start_source]
    try:
        _end_with_test(subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, start_new_session=True))
    except Exception:
        pass


@contextmanager
def _herdr_endpoint(socket_path):
    """Use the proven frontend endpoint in this dedicated deferred reporter."""
    inherited = os.environ.get("HERDR_SOCKET_PATH")
    if socket_path:
        os.environ["HERDR_SOCKET_PATH"] = socket_path
    else:
        os.environ.pop("HERDR_SOCKET_PATH", None)
    try:
        yield
    finally:
        if inherited is None:
            os.environ.pop("HERDR_SOCKET_PATH", None)
        else:
            os.environ["HERDR_SOCKET_PATH"] = inherited


def _codex_tui_endpoint(session_id: str, **only):
    """The unique pane/socket pair whose live foreground Codex TUI proves ``session_id``."""
    try:
        # The deferred reporter runs this module as a script, without the
        # hook's utilities path.
        utilities = str(Path(__file__).resolve().parents[2] / "utilities")
        if utilities not in sys.path:
            sys.path.insert(0, utilities)
        from pane_ownership import codex_tui_pane_endpoint
        return codex_tui_pane_endpoint(session_id, **only)
    except Exception:
        return None


def _reopened_seats(session_id: str) -> list:
    """The unspoken session-shell windows reopened with ``session_id``.

    None once the start hook has reported, and for a window outside the shell: nothing there
    could tell later that it moved on to another conversation before its first turn.
    """
    try:
        utilities = str(Path(__file__).resolve().parents[2] / "utilities")
        if utilities not in sys.path:
            sys.path.insert(0, utilities)
        import session_shell
        return [row for row in session_shell.bindings(harness="codex", sid="-")
                if session_shell.codex_reopened_thread(row) == session_id]
    except Exception:
        return []


def _claude_window(pane, socket_path) -> tuple:
    """``(session id, pid)`` of the Claude in this pane by its own record of itself, else ``()``."""
    import pane_ownership
    import session_shell
    info = pane_ownership._pane_process_info(pane, executable=shutil.which("herdr"), socket_path=socket_path) or {}
    seat = session_shell.pane_seat(info, "claude")
    for pid in ([seat["native_pid"]] if seat else
                [row.get("pid") for row in info.get("foreground_processes") or ()]):
        session_id = pane_ownership._native_session(pid, "claude")
        if session_id and verified_pane(pane, "claude", session_id, pid=pid, socket_path=socket_path):
            return session_id, pid
    return ()


def report_unnamed_claude(pane, socket_path) -> bool:
    """Name a Claude window that Herdr holds no session for and that has not spoken since it opened.

    Its start hook ran too early, and a restart before its next prompt would open it without its
    conversation. A session the process does not prove is left unnamed."""
    try:
        window = _claude_window(pane, socket_path)
        if not window:
            return False
        from fleet.collectors import procscan
        from fleet.process_identity import native_resume_wire_argv
        session_id, pid = window
        observation = {}
        with _herdr_endpoint(socket_path):
            _report("claude", session_id, pane, True, observation, reopened=True, display_relations=True,
                    resume_argv=native_resume_wire_argv(procscan._read_argv(pid), "claude", session_id),
                    _proof=lambda: _claude_window(pane, socket_path) == window)
        return observation.get("session_report") == "exit0"
    except Exception:
        return False


def _await_reopened(session_id: str) -> None:
    """Report a reopened window once, when Codex confirms it still shows ``session_id``.

    Many windows reopen together after a reboot, each with its own reporter, so this one reads
    the shell's records first and then only its own window.
    """
    deadline, seen = time.monotonic() + _PROOF_WAIT_S, False
    while time.monotonic() < deadline:
        seats = _reopened_seats(session_id)
        if seen and not seats:
            return  # its first turn ran, or it closed
        seen = bool(seats)
        only = {"pids": [row["native_pid"] for row in seats]}
        endpoint = _codex_tui_endpoint(session_id, **only) if seats else None
        if endpoint:
            from fleet.collectors import procscan
            from fleet.process_identity import native_resume_wire_argv
            pane, socket_path = endpoint
            argv = next((procscan._read_argv(pid) for pid in only["pids"]
                         if procscan.read_environ(pid).get("HERDR_PANE_ID") == pane), None)
            with _herdr_endpoint(socket_path):
                _report("codex", session_id, pane, True, reopened=True, display_relations=True,
                        resume_argv=native_resume_wire_argv(argv, "codex", session_id),
                        _proof=lambda: (_reopened_seats(session_id) == seats
                                        and _codex_tui_endpoint(session_id, **only) == endpoint))
            return
        time.sleep(2)


def _await_tui_and_project(session_id: str, report_session: bool, *,
                           session_seq=None, session_start_source=None) -> None:
    import fcntl
    import tempfile
    deadline = time.monotonic() + _PROOF_WAIT_S
    # One waiter per session: every later prompt's helper exits while one is waiting. A waiter
    # that carries a native start origin waits for the lock instead, so it is never lost to
    # a sibling that started without one.
    lock = open(os.path.join(tempfile.gettempdir(),
                             "hearting-herdr-await-%s.lock" % session_id), "w")
    while True:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            break
        except OSError:
            if session_start_source is None or time.monotonic() >= deadline:
                lock.close()
                return
            time.sleep(0.5)
    try:
        while time.monotonic() < deadline:
            endpoint = _codex_tui_endpoint(session_id)
            if endpoint:
                pane, socket_path = endpoint
                resume_argv = None
                if report_session and session_seq is None and session_start_source is None:
                    # The prompt callback has no lifecycle: reuse the start this exact proven
                    # pane seat recorded for this session, never a new one.
                    try:
                        recorded = _recorded_start_lifecycle(
                            "codex", session_id, pane, socket_path=socket_path or "")
                    except Exception:
                        recorded = {}
                    if recorded.get("session_seq") is not None and recorded.get("session_start_source"):
                        session_seq = recorded["session_seq"]
                        session_start_source = recorded["session_start_source"]
                        resume_argv = recorded.get("resume_argv")
                with _herdr_endpoint(socket_path):
                    _report("codex", session_id, pane, report_session,
                            session_seq=session_seq, session_start_source=session_start_source,
                            resume_argv=resume_argv,
                            _proof=lambda: _codex_tui_endpoint(session_id) == endpoint,
                            display_relations=True)
                return
            time.sleep(2)
    finally:
        lock.close()


def _recorded_start_lifecycle(harness, session_id, pane, *, socket_path=None) -> dict:
    """This exact pane seat's recorded native start, in the unit Herdr compares.

    ``socket_path`` (a proven frontend's socket, "" for the default endpoint) keys the seat
    exactly as the shared-daemon writer did; ``None`` keeps this process's own endpoint.
    The recorded seq is converted once; no new seq is ever made here.
    """
    # The deferred reporter runs this module as a script, without the hook's utilities path.
    utilities = str(Path(__file__).resolve().parents[2] / "utilities")
    if utilities not in sys.path:
        sys.path.insert(0, utilities)
    import session_tidy
    endpoint = (None if socket_path is None
                else session_tidy._endpoint_scope({"HERDR_SOCKET_PATH": socket_path}))
    context = session_tidy.session_start_context(harness, session_id, pane, endpoint=endpoint)
    result = {}
    if context.get("session_start_source"):
        result["session_start_source"] = context["session_start_source"]
    seq = context.get("session_seq")
    if type(seq) is int and seq > 0 and harness in _LEDGER_SEQ_TO_HERDR:
        result["session_seq"] = seq * _LEDGER_SEQ_TO_HERDR[harness]
    if context.get("resume_argv"):
        result["resume_argv"] = context["resume_argv"]
    return result


def _session_lifecycle(harness, session_seq, session_start_source, resume_argv=None, *, session_id=None):
    """Optional native bootstrap fields; never infer a source or widen a guard."""
    from fleet.process_identity import native_resume_wire_argv

    if session_seq is None and session_start_source is None and resume_argv is None:
        return {}
    max_seq = 9007199254740991 if harness == "opencode" else 18446744073709551615
    if (harness not in HARNESSES or type(session_seq) is not int
            or not 0 < session_seq <= max_seq
            or session_start_source not in (None, "startup", "resume", "select", "clear", "compact", "fork")):
        return None
    result = dict(session_seq=session_seq, session_start_source=session_start_source)
    if resume_argv is not None:
        wire_argv = native_resume_wire_argv(resume_argv, harness, session_id)
        if wire_argv is None:
            result.pop("resume_argv", None)
        else:
            result["resume_argv"] = wire_argv
    return result


def _native_opencode_lifecycle(session_id):
    """Read lifecycle metadata only from this proven TUI's PID/birth selection record."""
    try:
        from fleet.process_identity import current_launch_context, native_resume_wire_argv
        from fleet.collectors import opencode
        launch = current_launch_context("opencode", session_id)
        if not launch:
            return {}
        record = opencode._tui_selection_record(launch["pid"], launch["proc_start"])
        value = (record or {}).get("value") if isinstance(record, dict) else None
        if not isinstance(value, dict) or value.get("sessionID") != session_id:
            return {}
        result = {}
        sequence = value.get("sessionSeq")
        source = value.get("sessionStartSource")
        if type(sequence) is int and 0 < sequence <= 9007199254740991:
            result["session_seq"] = sequence
        if source in ("startup", "resume", "select", "clear", "compact", "fork"):
            result["session_start_source"] = source
        argv = launch.get("argv")
        wire_argv = native_resume_wire_argv(argv, "opencode", session_id)
        if wire_argv is not None:
            result["resume_argv"] = wire_argv
        return result
    except Exception:
        return {}


def project(harness: str, session_id: str, *, pane_id=None, worker=None,
            report_session=True, observation=None, session_seq=None,
            session_start_source=None, resume_argv=None, permission=None,
            display_relations=False) -> bool:
    """Report this session's pane metadata to herdr. Always returns True (fail-soft).

    ``permission`` is the boolean a hook already obtained from `may_report` for
    this exact attempt; passing it avoids a second identity walk. ``None`` keeps
    the normal internal check. ``display_relations`` reuses the runner-published
    role relation for this header instead of walking every ledger.
    """
    harness = str(harness or "").lower()
    pane = pane_id or os.environ.get("HERDR_PANE_ID", "")
    if observation is not None:
        observation.update(schema="hearting-pane-observation-v1", reason="not-attempted",
                           session_report="not-attempted", metadata_report="not-attempted")
    if not pane and not (harness == "codex" and _in_shared_codex_service()):
        # Without a Herdr pane, the tmux pane this runtime's hook runs in is the same
        # kind of hint for all three harnesses; may_report below proves it. A shared
        # Codex service inherited some other pane's environment, so it gets none.
        pane = caller_tmux_pane()
    if _is_tmux_pane(pane):
        return _project_tmux(harness, session_id, pane, worker=worker, observation=observation,
                             permission=permission, display_relations=display_relations)
    if not shutil.which("herdr"):
        if observation is not None:
            observation["reason"] = "herdr-unavailable"
        return True
    codex_main = harness == "codex" and not (
        worker if worker is not None else is_worker())
    if codex_main and not pane_id and _in_shared_codex_service():
        pane = ""
    if not pane:
        if observation is not None:
            observation["reason"] = "pane-unavailable"
        if codex_main:
            _defer_until_proven(session_id, report_session, session_seq=session_seq,
                                session_start_source=session_start_source)
        return True
    allowed = (may_report(harness, session_id, worker=worker, pane_id=pane)
               if permission is None else bool(permission))
    if not allowed:
        if observation is not None:
            observation["reason"] = "guard-refused"
        if codex_main and runtime_identity()[0] == "codex":
            pid = _nearest_codex_pid()
            if pid and verified_pane(pane, "codex", pid=pid):
                _defer_until_proven(session_id, report_session, session_seq=session_seq,
                                    session_start_source=session_start_source)
        return True
    if report_session and session_seq is None and session_start_source is None:
        # A start may precede native process identity. The next existing callback
        # reuses that recorded source once this exact runtime is identifiable.
        try:
            context = _recorded_start_lifecycle(harness, session_id, pane)
            session_seq = context.get("session_seq")
            session_start_source = context.get("session_start_source")
            resume_argv = context.get("resume_argv")
            if harness == "opencode":
                native = _native_opencode_lifecycle(session_id)
                session_seq = native.get("session_seq", session_seq)
                session_start_source = native.get("session_start_source", session_start_source)
                resume_argv = native.get("resume_argv", resume_argv)
            if session_start_source and session_seq is None:
                session_seq = time.time_ns() if harness != "opencode" else time.time_ns() // 1000
            if resume_argv is None:
                from fleet.process_identity import current_launch_context
                from fleet.process_identity import native_resume_wire_argv
                launch = current_launch_context(harness, session_id)
                argv = (launch or {}).get("argv")
                resume_argv = native_resume_wire_argv(argv, harness, session_id)
        except Exception:
            session_start_source = None
    if (report_session and resume_argv is None
            and session_start_source in {"startup", "resume", "select", "clear", "compact", "fork"}):
        try:
            from fleet.process_identity import current_launch_context, native_resume_wire_argv
            launch = current_launch_context(harness, session_id)
            resume_argv = native_resume_wire_argv((launch or {}).get("argv"), harness, session_id)
        except Exception:
            resume_argv = None
    lifecycle = _session_lifecycle(harness, session_seq, session_start_source, resume_argv,
                                   session_id=session_id)
    if lifecycle is None:
        report_session, lifecycle = False, {}
    if harness == "codex" and not may_report(harness, session_id, worker=worker, pane_id=pane):
        # The start-source lookup above takes real time. A /new, resume or fork that landed
        # meanwhile makes this callback historical: neither report may name the old session.
        if observation is not None:
            observation["reason"] = "guard-refused-before-report"
        return True
    if observation is not None:
        lifecycle["observation"] = observation
    if harness == "codex":
        lifecycle["_proof"] = lambda: may_report(
            harness, session_id, worker=worker, pane_id=pane)
    if not report_session:
        _assign_observed_tag(harness, session_id, pane)
    if display_relations:
        lifecycle["display_relations"] = True
    _report(harness, session_id, pane, report_session, **lifecycle)
    return True


def _is_tmux_pane(pane) -> bool:
    utilities = str(Path(__file__).resolve().parents[2] / "utilities")
    if utilities not in sys.path:
        sys.path.insert(0, utilities)
    from terminal_surface import is_tmux_pane
    return is_tmux_pane(pane)


def caller_tmux_pane() -> str:
    """``$TMUX_PANE`` when this process runs inside tmux; a hint for ``may_report``, never proof."""
    utilities = str(Path(__file__).resolve().parents[2] / "utilities")
    if utilities not in sys.path:
        sys.path.insert(0, utilities)
    from terminal_surface import caller_tmux_pane as hint
    return hint()[0]


def _project_tmux(harness, session_id, pane, *, worker=None, observation=None,
                  permission=None, display_relations=False) -> bool:
    """The same header on a tmux pane: its pane title and the ``@hearting_title`` option.

    tmux has no session record to report, so only the header goes out, after the same
    ``may_report`` proof for that pane. A program that sets its own terminal title can
    replace the pane title later; the option keeps Hearting's text for a border format.
    """
    allowed = (may_report(harness, session_id, worker=worker, pane_id=pane)
               if permission is None else bool(permission))
    if not allowed:
        if observation is not None:
            observation["reason"] = "guard-refused"
        return True
    command = _metadata_command("tmux", harness, session_id, pane, display_relations=display_relations)
    header = command[command.index("--title") + 1] if "--title" in command else ""
    ok = False
    try:
        from terminal_surface import pane_surface
        surface = pane_surface(pane)
        # One tmux pane id per server: name the pane as every other reader does.
        pane = (surface.address(pane) if surface is not None else None) or pane
        ok = bool(header and surface is not None and surface.annotate(pane, header, {"title": header}))
    except Exception:
        ok = False
    _assign_observed_tag(harness, session_id, pane)
    if observation is not None:
        observation["metadata_report"] = "exit0" if ok else "nonzero"
        observation["reason"] = "report-attempts-finished"
    return True


def _assign_observed_tag(harness, session_id, pane):
    try:
        # Absolute: this file also runs as a script (the pane-header CLI), where `.` has no package.
        from fleet.session_tags import assign_observed
        assign_observed(harness, session_id, pane_id=pane)
    except Exception:
        pass  # Optional numbering never rejects a successful native report.


def _send_projection(command, observation):
    field = "session_report" if command[2] == "report-agent-session" else "metadata_report"
    try:
        result = subprocess.run(command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL,
                                timeout=_HERDR_TIMEOUT, check=False)
        if observation is not None:
            observation[field] = "exit0" if result.returncode == 0 else "nonzero"
            observation[field + "_rc"] = result.returncode
    except subprocess.TimeoutExpired:
        if observation is not None:
            observation[field] = "timeout"
    except Exception:
        if observation is not None:
            observation[field] = "spawn-error"


def _human_waits():
    utilities = str(Path(__file__).resolve().parents[2] / "utilities")
    if utilities not in sys.path:
        sys.path.insert(0, utilities)
    import human_wait_state
    return human_wait_state


def _wait_view():
    """The answer-wait view a header's wait mark reads (empty when it cannot be read)."""
    try:
        return _human_waits().cached_view() or {"items": [], "by_session": {}}
    except Exception:
        return {"items": [], "by_session": {}}


def _waiting(harness, session_id, held, waits):
    """True when a current answer waits on this session, or on the held session its pane shows."""
    try:
        ids = set(waits.get("by_session", {}).get((harness, session_id), ()))
        if held and held != session_id:
            ids |= set(waits.get("by_session", {}).get((harness, held), ()))
        return any(item.get("id") in ids and not item.get("stale") for item in waits.get("items", ()))
    except (AttributeError, TypeError):
        return False


def _metadata_command(herdr, harness, session_id, pane, *, display_relations=False, held=None, waits=None):
    """``held``: the session a viewer pane shows (its conversation sent to the background); the
    header then names that session — its number and title — and keeps the window's steward mark."""
    shown_id = held or session_id
    title = session_title(harness, shown_id)
    label, custom_title = _formatter_overrides(harness, shown_id, title)
    steward = None
    if held and held != session_id:
        steward = (is_steward(harness, held, published_only=display_relations)
                   or is_steward(harness, session_id, published_only=display_relations))
    agent, shown_title = compose(harness, shown_id, title=custom_title or title, steward=steward,
                                 label=label, display_relations=display_relations)
    try:
        if _waiting(harness, session_id, held, _wait_view() if waits is None else waits):
            shown_title = _human_waits().ui_translator()("wait.title") + " " + shown_title
    except Exception:
        pass
    # Herdr replaces the whole metadata record, so send both fields together.
    metadata = [herdr, "pane", "report-metadata", pane, "--source", "herdr:%s" % harness,
                "--display-agent", agent]
    header = header_title(agent, shown_title)
    if header:
        metadata += ["--title", header]
    return metadata


def _panel_counts(harness, sid, values, questions):
    """Count the same current board, without reading another question source.

    A row whose answer was sent (``submitted``/``received``/``applied``) is the panel's receipt
    line, in no count (rule 5, 11-14)."""
    from fleet.session_block import _SENT_STATES
    if questions is None or values.get("answer_wait") is None:
        return None, None
    total = answerable = 0
    for row in questions:
        if not isinstance(row, dict):
            continue
        owner = row.get("owner") or {}
        if (row.get("state") != "current" or owner.get("harness") != harness
                or owner.get("session_id") != sid or row.get("request_state") in _SENT_STATES):
            continue
        count = max(1, len(row.get("questions") or ()))
        total += count
        if row.get("answerable") is True and row.get("request_state", "open") == "open":
            answerable += count
    return total, answerable


def panel_metadata_command(herdr, pane, harness, sid, values, questions):
    """Render already observed shell values; no collection, question text or input."""
    from fleet.session_line import _percent, _remaining
    from fleet.render_cells import _clean_model, _effort_text, _LIVE_GLYPH
    count, answerable = _panel_counts(harness, sid, values, questions)
    count = "?" if count is None else str(count)
    answerable = "?" if answerable is None else str(answerable)
    state = values.get("state")
    state = state if state in {"working", "idle", "blocked"} else "unknown"
    model = sanitize_title(_clean_model(values.get("model"))) or "?"
    effort = _effort_text(values.get("effort"))
    model = model + (" " + effort if effort else "")
    context = _percent(values.get("ctx_pct"))
    limits = []
    for label, used, reset in values.get("quota_windows") or [("7d", values.get("weekly_pct"), None)]:
        remaining = _remaining(reset)
        limits.append(sanitize_title(label) + " " + _percent(used)
                      + (" (↻ " + remaining + ")" if remaining else ""))
    for label, used in values.get("model_quotas") or ():
        limits.append(sanitize_title(label) + " " + _percent(used))
    limits = " · ".join(limits)
    summary = " · ".join(("Q" + count + "/" + _LIVE_GLYPH["blocked"] + "A" + answerable, state,
                          model, "context " + context, limits))
    tag = sanitize_title(values.get("tag")).strip("[]") or "?"
    agent, _ = compose(harness, sid, tag=tag, title="", display_relations=True)
    # A metadata title outranks even a manually named pane in Herdr 0.9.5.
    # The default Agent sidebar paints display_agent; keep its identity prefix.
    command = [herdr, "pane", "report-metadata", pane, "--source", "hearting:pane",
               "--agent", harness,
               "--display-agent", clip_cells(agent + " " + summary, 256),
               "--ttl-ms", "300000", "--seq", str(time.time_ns())]
    for semantic in ("working", "idle", "blocked"):
        command += ["--state-label", semantic + "=" + clip_cells(summary, 256)]
    tokens = {"questions": count, "answer_needed": answerable, "state": state,
              "model": model, "context": context, "limits": limits,
              "route": sanitize_title(values.get("route_label")), "summary": summary}
    for name, value in tokens.items():
        command += ["--token", "hearting_" + name + "=" + clip_cells(value, 256)]
    return command


_PANEL_LAST = None  # one process-local publication, never a durable state store
_TITLE_LAST = None  # likewise, of the title


def _peer_steward():
    """The peer tool, whose join of a pane and its session peer discovery and effects use."""
    import importlib.util
    name = "_hearting_panel_peer_steward"
    if name not in sys.modules:
        spec = importlib.util.spec_from_file_location(
            name, Path(__file__).resolve().parents[2] / "utilities" / "peer-steward.py")
        module = importlib.util.module_from_spec(spec)
        sys.modules[name] = module
        spec.loader.exec_module(module)
    return sys.modules[name]


def follow_wait(binding, waits, *, held=None, pane_id=None):
    """Send the window's title again when its answer-wait mark is to come or go.

    The hooks that write the title run only while the window talks, so a wait that ends elsewhere left its mark there.
    The shell calls this with each drawing: ``waits`` is the wait view it drew from, ``held`` the session it shows.
    """
    global _TITLE_LAST
    try:
        pane = pane_id or os.environ.get("HERDR_PANE_ID")
        harness, sid = binding.get("harness"), binding.get("sid")
        # (a view with no question fields says nothing about a wait)
        if (is_worker() or not pane or _is_tmux_pane(pane) or harness not in HARNESSES or not sid
                or "by_session" not in waits):
            return
        held = held if harness == "claude" and held != sid else None
        wanted = pane, sid, held, _waiting(harness, sid, held, waits)
        herdr = shutil.which("herdr")
        if wanted == _TITLE_LAST or not herdr:
            return
        current, reason = _peer_steward()._pane_shell_binding_result(pane, harness, sid, expected=binding)
        if current is None or reason:
            return
        observed = {}
        _send_projection(_metadata_command(herdr, harness, sid, pane, display_relations=True, held=held,
                                           waits=waits), observed)
        if observed.get("metadata_report") == "exit0":
            _TITLE_LAST = wanted
    except Exception:
        pass


def project_panel(binding, values, questions, *, pane_id=None):
    """Mirror one shell projection through the existing birth-bound pane join.

    Called by the shell's existing projection callback with its final board.
    It changes presentation only and is optional when Herdr is unavailable.
    """
    global _PANEL_LAST
    try:
        if is_worker() or not isinstance(binding, dict) or not isinstance(values, dict):
            return True
        pane = pane_id or os.environ.get("HERDR_PANE_ID")
        if not pane or _is_tmux_pane(pane):
            return True
        herdr = shutil.which("herdr")
        if not herdr:
            return True
        harness, sid = binding.get("harness"), binding.get("sid")
        if harness not in HARNESSES or not sid:
            return True
        command = panel_metadata_command(herdr, pane, harness, sid, values, questions)
        # Existing file/output events may request the same projection repeatedly.
        # Reuse its successful publication, refreshing only on another event;
        # no timer or helper is started to keep metadata alive.
        seq = command.index("--seq")
        endpoint = os.environ.get("HERDR_SOCKET_PATH")
        try:
            info = os.stat(endpoint) if endpoint else None
            endpoint_birth = (info.st_dev, info.st_ino, info.st_ctime_ns) if info else None
        except OSError:
            endpoint_birth = None
        key = (endpoint, endpoint_birth, pane,
               tuple(sorted(binding.items())), tuple(command[:seq] + command[seq+2:]))
        now = time.monotonic()
        if _PANEL_LAST and _PANEL_LAST[0] == key and now - _PANEL_LAST[1] < 240:
            return True
        # Reuse the same join as peer discovery and effects, including independent
        # inner-PID conflicts. Neither a displayed SID nor metadata is authority.
        current, reason = _peer_steward()._pane_shell_binding_result(
            pane, harness, sid, expected=binding,
            server=os.environ.get("HERDR_SOCKET_PATH") or None)
        if current is None or reason:
            return True
        observed = {}
        _send_projection(command, observed)
        if observed.get("metadata_report") == "exit0":
            _PANEL_LAST = key, now
    except Exception:
        pass
    return True


def codex_start_word(session_id, source):
    """The start word Herdr is told for a Codex report proven current; normally ``source`` itself.

    Herdr replaces the number a Codex pane holds only for startup, clear, resume and compact
    (0.9.5). A window reopened with another number may hold that one from before its first turn,
    and a report with no word or with ``fork`` would leave it there. A side conversation, which
    Codex keeps in no file, never takes the pane over.
    """
    if source not in (None, "fork"):
        return source
    try:
        utilities = str(Path(__file__).resolve().parents[2] / "utilities")
        if utilities not in sys.path:
            sys.path.insert(0, utilities)
        import session_shell
        from fleet.collectors.codex import rollout_exists_for_session_id
        opened = [session_shell.codex_launch_thread(row)
                  for row in session_shell.bindings(harness="codex", sid=session_id)]
        if any(opened) and session_id not in opened and rollout_exists_for_session_id(session_id):
            return "startup"
    except Exception:
        pass
    return source


def _report(harness: str, session_id: str, pane: str, report_session: bool,
            observation=None, session_seq=None, session_start_source=None, resume_argv=None,
            _proof=None, display_relations: bool = False, held=None, reopened: bool = False):
    """Report one pane; the metadata command it sent, else ``None``.

    ``reopened`` is a window's report ahead of its start hook. It carries no seq and no start
    word, so Herdr takes it only while it holds no other number, and every hook report wins
    over it, whichever of the two arrives last.
    """
    herdr = shutil.which("herdr")
    if not herdr:
        if observation is not None:
            observation["reason"] = "herdr-unavailable"
        return
    source = "herdr:%s" % harness
    lifecycle = ({"resume_argv": resume_argv} if reopened else
                 _session_lifecycle(harness, session_seq, session_start_source, resume_argv,
                                    session_id=session_id))
    if lifecycle is None:
        report_session = False
    def current():
        try:
            return _proof is None or bool(_proof())
        except Exception:
            return False
    if not current():
        if observation is not None:
            observation["reason"] = "guard-refused-before-report"
        return
    if report_session:
        if harness == "codex" and not reopened:
            session_start_source = codex_start_word(session_id, session_start_source)
        session_command = [herdr, "pane", "report-agent-session", pane, "--source", source,
                           "--agent", harness, "--agent-session-id", session_id]
        if session_seq is not None:
            session_command += ["--seq", str(session_seq)]
        if session_start_source is not None:
            session_command += ["--session-start-source", session_start_source]
        if lifecycle.get("resume_argv"):
            session_command += ["--", *lifecycle["resume_argv"]]
        # Publish the exact native identity before assigning its display number.
        _send_projection(session_command, observation)
        if not current():
            if observation is not None:
                observation["reason"] = "guard-refused-before-metadata"
            return
        _assign_observed_tag(harness, session_id, pane)
    metadata = _metadata_command(herdr, harness, session_id, pane,
                                 display_relations=display_relations, held=held)
    if not current():
        if observation is not None:
            observation["reason"] = "guard-refused-before-metadata"
        return
    if observation is not None and not report_session:
        observation["session_report"] = "skipped"
    _send_projection(metadata, observation)
    if observation is not None:
        observation["reason"] = "report-attempts-finished"
    return metadata


def main(argv=None) -> int:
    import argparse
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--harness", required=True, choices=list(HARNESSES))
    parser.add_argument("--session-id", required=True)
    parser.add_argument("--pane")
    parser.add_argument("--no-report-session", action="store_true",
                        help="skip report-agent-session (the runtime's own hook owns it)")
    parser.add_argument("--seq", type=int,
                        help="optional native publisher sequence (Herdr unit)")
    parser.add_argument("--session-start-source", choices=["startup", "resume", "clear", "compact", "fork"],
                        help="the actual native session-start source")
    parser.add_argument("--print", action="store_true",
                        help="print the composed metadata instead of reporting it")
    parser.add_argument("--await-codex-tui", action="store_true",
                        help="wait until a live Codex TUI is proven on --session-id, then report")
    parser.add_argument("--reopened", action="store_true",
                        help="the session shell reopened this Codex session: report it once ahead of its first turn")
    parser.add_argument("--may-report", action="store_true",
                        help="exit 0 when this process may report the session, else 1")
    args = parser.parse_args(argv)
    if args.reopened:
        _await_reopened(args.session_id)
        return 0
    if args.await_codex_tui:
        _await_tui_and_project(args.session_id, not args.no_report_session,
                               session_seq=args.seq,
                               session_start_source=args.session_start_source)
        return 0
    if args.may_report:
        return 0 if may_report(args.harness, args.session_id) else 1
    if args.print:
        agent, title = compose(args.harness, args.session_id)
        print(json.dumps({"display_agent": agent, "title": title}, ensure_ascii=False))
        return 0
    # Only the existing OpenCode callback consumes this bounded observation.
    # Keep project()'s fail-soft bool and the other harnesses' quiet CLI contract.
    observation = {} if args.harness == "opencode" else None
    lifecycle = {}
    if args.seq is not None or args.session_start_source is not None:
        lifecycle = dict(session_seq=args.seq, session_start_source=args.session_start_source)
    # This CLI only refreshes a pane header (the OpenCode publisher, the
    # deferred Codex report): display relations, as the hooks use.
    project(args.harness, args.session_id, pane_id=args.pane,
            report_session=not args.no_report_session, observation=observation,
            display_relations=True, **lifecycle)
    if observation is not None:
        print(json.dumps(observation, separators=(",", ":")))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
