"""Peer steward: the caller's own seat, and small file, clock and process helpers.

Split out of `peer-steward.py`, which re-exports every name defined here.
"""
import json
import os
import tempfile
import time
from pathlib import Path

from peer_steward_base import _HERDR_GET_TIMEOUT_SECONDS, _proc_start_ticks


def _utc_now():
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _boot_id():
    try:
        value = Path("/proc/sys/kernel/random/boot_id").read_text(encoding="ascii").strip()
        return value or None
    except OSError:
        return None


def _steward_seat(harness, sid, caller=None):
    """The caller's own pane/native seat, proved without asking Herdr about other panes.
    ``caller``: the native TUI of a session-shell attachment already confirmed for ``sid`` (the
    panel backend, no descendant of it, saves for its window); the pane proof runs as that TUI.

    Herdr is asked about one pane only: the caller's own, when the caller runs in a
    Herdr window (`HERDR_PANE_ID`). A tmux pane (`TMUX_PANE`) is read through tmux, and a
    caller with neither window is not searched for: its seat stays unknown. A Codex tool command runs in a shared service, so its
    TUI is found from the native process table and its own tmux or Herdr pane (also
    through a session shell), never by walking every Codex pane on the host.
    """
    if not harness or harness == "unknown" or not sid:
        return None
    try:
        import pane_ownership
        import session_tidy
        env = os.environ
        window = bool((env.get("HERDR_PANE_ID") or "").strip()) or bool(
            session_tidy.terminal_tmux_pane(env))
        if harness == "codex":
            # A Codex TUI behind the session shell is proven by its own attachment,
            # whichever environment the tool command or the TUI inherited.
            try:
                attached = _codex_shell_seat(sid)
            except Exception:  # noqa: BLE001 - an unproven attachment leaves the other proofs
                attached = None
            if attached is not None:
                return attached
            _caller, service = pane_ownership._caller_runtime(os.getpid(), "codex")
            if service:
                return _codex_service_seat(sid)
            if not window:
                return None
        import dispatch_seat_handover
        seat = dispatch_seat_handover.pane_seat(harness=harness, sid=sid, pid=caller)
        return seat.as_dict() if seat is not None and seat.kind in {"pane", "native"} else None
    except Exception:
        return None


def _codex_shell_seat(sid):
    """Seat of the Codex TUI behind the session shell whose attachment names thread `sid`.

    The attachment record is birth-bound proof of the TUI (`session_shell.exact_binding`
    re-reads births, parentage and descent). The pane is the tmux pane named by the
    environment of the attachment's own processes (broker, host or TUI: any one of them
    carries it), accepted only when `session_shell.pane_seat` joins that pane's
    foreground to this very attachment. The caller must be this thread (its thread id,
    or a descendant of the attachment's TUI). No Herdr call is made and no other pane is
    read; anything unproven returns None so the other proofs still run.
    """
    import pane_ownership
    import session_shell
    import session_tidy
    import terminal_surface
    from fleet.collectors import codex as codex_collector, procscan
    caller = os.getpid()
    if pane_ownership._registered_worker(caller):
        return None
    binding, _why = session_shell.exact_binding("codex", sid)
    if binding is None:
        return None
    native, birth = binding["native_pid"], binding["native_start"]
    if not pane_ownership._native_user_tui(native, "codex"):
        return None
    if (os.environ.get("CODEX_THREAD_ID") or "") != sid and not session_shell._descends(caller, native):
        return None
    current = codex_collector.session_id_of_process(native, fresh=True)
    if current and current != sid:
        return None  # the TUI proves a different thread now
    hint = ""
    for pid in (binding.get("broker_pid"), binding.get("host_pid"), native):
        if type(pid) is not int:
            continue
        hint, _socket = terminal_surface.caller_tmux_pane(procscan.read_environ(pid) or {})
        if hint:
            break
    if not hint:
        return None
    info = pane_ownership._pane_process_info(hint, executable="tmux")
    joined = session_shell.pane_seat(info, "codex")
    if not joined or any(joined.get(key) != binding.get(key) for key in (
            "host_pid", "host_start", "native_pid", "native_start", "sid")):
        return None
    if session_shell.process(native) is None or session_shell.process(native)["start"] != birth:
        return None
    seat = session_tidy.session_seat(session_tidy.pane_seat_from_binding(
        {"pane": hint, "socket_path": "", "pid": native, "pid_start": birth,
         "session_id": sid}), "codex", sid)
    return seat.as_dict() if seat.kind in {"pane", "native"} else None


def _codex_service_seat(sid):
    """Seat of the one native Codex TUI whose thread is `sid`, from that TUI's own window.

    The TUI's pane address comes from the TUI process's own environment (the caller's
    inherited values belong to the shared service): its tmux pane, else the Herdr pane
    it runs in (`HERDR_PANE_ID`). The same live proof as every other pane seat decides
    it, including the session-shell attachment join. A Herdr-hosted TUI costs at most
    one `pane process-info` for its own pane; no other pane is ever asked.
    """
    import pane_ownership
    import session_tidy
    import terminal_surface
    from fleet.collectors import procscan
    if (os.environ.get("CODEX_THREAD_ID") or "") != sid or pane_ownership._registered_worker(os.getpid()):
        return None
    processes = pane_ownership.codex_tui_processes_for_session(sid)
    if len(processes) != 1:
        return None
    tui = processes[0]
    tui_env = procscan.read_environ(tui["pid"])
    hint, _socket = terminal_surface.caller_tmux_pane(tui_env)
    socket_path = ""
    if hint:
        proven = pane_ownership.verified_pane(
            hint, "codex", sid, executable="tmux", socket_path="")
    else:
        hint = str(tui_env.get("HERDR_PANE_ID") or "").strip()
        socket_path = str(tui_env.get("HERDR_SOCKET_PATH") or "")
        if not hint or (tui_env.get("AGENT_HERDR_SESSION") and not socket_path):
            return None  # no window, or a named server whose socket cannot be carried
        proven = pane_ownership.verified_pane(
            hint, "codex", sid, socket_path=socket_path)
    if not hint or proven != hint:
        return None
    seat = session_tidy.session_seat(session_tidy.pane_seat_from_binding(
        {"pane": hint, "socket_path": socket_path, "pid": tui["pid"],
         "pid_start": tui["pid_start"], "session_id": sid}), "codex", sid)
    return seat.as_dict() if seat.kind in {"pane", "native"} else None


def _write_json_atomic(path, obj):
    """tmp in the same directory -> fsync file -> rename -> fsync directory."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".tmp-", suffix=".json")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(obj, fh, ensure_ascii=False)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
        tmp = None
    finally:
        if tmp is not None:
            try:
                os.unlink(tmp)
            except OSError:
                pass
    dirfd = os.open(str(path.parent), os.O_RDONLY)
    try:
        os.fsync(dirfd)
    finally:
        os.close(dirfd)


def _read_json(path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _pid_identity_ok(pid, pid_start):
    """§5.12 PID identity: the pid exists *and* its start ticks still match.

    Birth and exit come from one `/proc/<pid>/stat` read. A zombie (Z) or a
    process its parent is reaping (X) still shows the same start ticks, but it
    has exited and holds no lock. A second read could find the row already
    gone and call that exited process alive.
    """
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return False
    if pid <= 0:
        return False
    observed = _proc_start_ticks(pid)
    return observed is not None and observed == str(pid_start)


def _herdr_get_timeout():
    try:
        value = float(os.environ.get("AGENT_PEER_STEWARD_HERDR_GET_TIMEOUT", _HERDR_GET_TIMEOUT_SECONDS))
    except ValueError:
        value = float(_HERDR_GET_TIMEOUT_SECONDS)
    return min(600.0, max(0.5, value))


def _steward_check_module():
    """The periodic steward-check schedule (lazy: a missing module only disables it)."""
    import importlib
    return importlib.import_module("steward_check")
