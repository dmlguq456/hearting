"""Portable Herdr recovery: snapshot, check, list and isolated restore.

Two stores with distinct roles:

* the **portable record** (`hearting.herdr-recovery-record/v1`) rides the private
  Hearting memory exchange between servers. It is built only from an allowlist
  (workspace/tab/split layout, per-pane cwd, per-pane native resume ID mapping, source
  facts) and is enough to rebuild the layout and the mapping without reaching the
  source host or the restricted store;
* the **generation bundle** lives in a restricted backup root. It keeps Herdr's saved
  `session.json` as captured and the original native conversations (in pieces), so a full
  conversation resume is possible.

Restore never writes into a live Herdr state. It stages a fresh, previously absent
root that holds an isolated Herdr config directory (default session), the staged
payloads and an `attach.sh`. Native auto-resume stays off unless the operator
asserts the source is fenced. A generation also holds the dispatch state (the attempt
registry and the records a route is continued from); restore unpacks it below the new root,
never over a live state root. Nothing here replays a command or copies credentials.

Backup paths (`backup_path`: restricted store, record source) and runtime paths
(`runtime_path`: Herdr state, native homes, cwd) are always reported separately.
"""

from __future__ import annotations

import argparse
import contextlib
import datetime as dt
import fcntl
import gzip
import hashlib
import importlib
import io
import json
import os
from pathlib import Path
import re
import secrets
import shlex
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile

BUNDLE_SCHEMA = "hearting.herdr-recovery-bundle/v3"
BUNDLE_SCHEMA_V2 = "hearting.herdr-recovery-bundle/v2"      # read only: a conversation is one file
BUNDLE_SCHEMA_V1 = "hearting.herdr-recovery-bundle/v1"      # read only: ... and no dispatch state in it
RECORD_SCHEMA = "hearting.herdr-recovery-record/v1"
RECORD_TYPE = "herdr-recovery-record"
STATE_VERSIONS = (3,)           # Herdr 0.6.6 `session.json` schema, proven by a real capture
RUNTIMES = ("claude", "codex", "opencode")
# Smaller of 64 KiB and the memory body limit (protocol_v2.MAX_STRING_BYTES, 512 KiB).
RECORD_MAX_BYTES = 64 * 1024
STATE_MAX_BYTES = 4 * 1024 * 1024
MAX_WORKSPACES, MAX_TABS, MAX_PANES, MAX_DEPTH = 128, 64, 256, 64
DEFAULT_MAX_AGE_MINUTES = 60
# Save cadence: knobs of the one shared policy (env or flags), never per-host entries.
DEFAULT_COALESCE_SECONDS = 30            # a changed layout settles this long before one record is written
DEFAULT_MAX_DEFER_SECONDS = 300          # ... but a burst never delays the write beyond this bound
DEFAULT_TRANSCRIPT_INTERVAL_MINUTES = 30  # full restricted generation (native conversation files)
FETCH_TIMEOUT_SECONDS = 90
CADENCE_FILE = "cadence.json"
SOCKET_PATH_LIMIT = 100
STATE_PACK_LIMIT = 32                     # more packs than this are merged into one (the largest stays)
# A growing conversation costs half a piece per save on average, and every piece costs a link in every generation: on a
# store 0.4 ms away 4 and 8 MiB take about as long, and 8 MiB leaves half as many files.
PIECE_BYTES = 8 * 1024 * 1024

ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:@-]{0,127}$")
NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
AGENT_RE = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")
GEN_RE = re.compile(r"^gen-[0-9]{8}T[0-9]{12}Z-[0-9a-f]{4}$")
POINTER_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}/[A-Za-z0-9][A-Za-z0-9._-]{0,63}/gen-[0-9]{8}T[0-9]{12}Z-[0-9a-f]{4}$")
SHA_RE = re.compile(r"^[0-9a-f]{64}$")
SECRET_RE = re.compile(
    r"(sk-[A-Za-z0-9]{20,}|ghp_[A-Za-z0-9]{20,}|AKIA[0-9A-Z]{16}|"
    r"(api[_-]?key|secret|token|password|passwd|bearer)[\"']?\s*[:=])", re.I)
FORBIDDEN_KEYS = frozenset({
    "argv", "env", "environ", "command", "cmd", "args", "transcript", "text", "messages", "history",
    "screen", "output", "token", "password", "secret", "credentials", "credential", "auth", "api_key",
    "apikey", "cookie", "launch", "startup", "hooks", "raw"})
BUNDLE_ROOT_PARTS = (".git", ".agent_reports", ".claude_reports", ".agent_runtime")


class RecoveryError(Exception):
    """A typed, user-facing failure. ``code`` is stable; ``detail`` never carries content."""

    def __init__(self, code: str, detail: str = "", *, exit_code: int = 1):
        super().__init__(f"{code}: {detail}" if detail else code)
        self.code, self.detail, self.exit_code = code, detail, exit_code


UNAVAILABLE = 3


def _unavailable(code: str, detail: str = "") -> RecoveryError:
    return RecoveryError(code, detail, exit_code=UNAVAILABLE)


# ---------------------------------------------------------------- small helpers

def _now(now: dt.datetime | None = None) -> dt.datetime:
    return (now or dt.datetime.now(dt.timezone.utc)).astimezone(dt.timezone.utc)


def _iso(when: dt.datetime) -> str:
    return when.strftime("%Y-%m-%dT%H:%M:%S.") + f"{when.microsecond:06d}Z"


def _parse_iso(text) -> dt.datetime:
    if not isinstance(text, str) or not re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(\.\d+)?Z", text):
        raise RecoveryError("record-malformed", "timestamp")
    return dt.datetime.fromisoformat(text[:-1] + "+00:00")


def canonical(value) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _clean_text(value, limit: int) -> bool:
    return isinstance(value, str) and 0 < len(value) <= limit and not any(ord(c) < 32 or ord(c) == 127 for c in value)


def snapshot_identity(env=None) -> str:
    """Short hostname plus a machine-id digest; derived at runtime, never configured."""
    env = os.environ if env is None else env
    forced = env.get("HEARTING_RECOVERY_IDENTITY")
    if forced:
        if not NAME_RE.fullmatch(forced):
            raise RecoveryError("identity-invalid", "HEARTING_RECOVERY_IDENTITY")
        return forced
    host = re.sub(r"[^A-Za-z0-9_.-]", "-", os.uname().nodename.split(".")[0]).strip("-.")[:32] or "host"
    machine = ""
    for candidate in ("/etc/machine-id", "/var/lib/dbus/machine-id"):
        with contextlib.suppress(OSError):
            machine = Path(candidate).read_text().strip()
            if machine:
                break
    digest = _sha((machine or host).encode())[:8]
    return f"{host}-{digest}"


def _check_endpoint(name: str) -> str:
    if not NAME_RE.fullmatch(name or ""):
        raise RecoveryError("session-name-invalid", "use letters, digits, '.', '_' or '-'")
    return name


def _tool_version(binary: str, env, timeout=5) -> str | None:
    path = shutil.which(binary, path=env.get("PATH"))
    if not path:
        return None
    try:
        done = subprocess.run([path, "--version"], capture_output=True, text=True, timeout=timeout,
                              env=dict(env), stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError):
        return None
    match = re.search(r"\d+\.\d+(\.\d+)?[\w.+-]*", done.stdout + done.stderr)
    return match.group(0)[:32] if done.returncode == 0 and match else None


# ---------------------------------------------------------------- safe file access

def _open_regular(path: Path):
    """Open a regular file without following a final symlink; return (fd, stat)."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except OSError as exc:
        raise RecoveryError("file-unreadable", f"{path.name}: {exc.strerror}") from exc
    st = os.fstat(fd)
    if not stat.S_ISREG(st.st_mode):
        os.close(fd)
        raise RecoveryError("file-unsafe", f"{path.name}: not a regular file")
    return fd, st


def read_stable(path: Path, max_bytes: int, retries: int = 3) -> tuple[bytes, os.stat_result]:
    """Read a small regular file whose size and mtime did not move while reading."""
    for _ in range(retries):
        fd, before = _open_regular(path)
        try:
            if before.st_size > max_bytes:
                raise RecoveryError("file-oversize", f"{path.name}: {before.st_size} bytes")
            with os.fdopen(os.dup(fd), "rb") as handle:
                data = handle.read(max_bytes + 1)
            after = os.fstat(fd)
        finally:
            os.close(fd)
        if (len(data) == before.st_size == after.st_size and before.st_mtime_ns == after.st_mtime_ns):
            return data, after
    raise RecoveryError("source-unstable", f"{path.name}: changed while reading")


def _safe_unlink_tree(path: Path) -> None:
    # Only crashed-run leftovers (`.stage-*`, `.trash-*`, `.cadence-*`) inside a locked namespace may be removed here.
    if not path.name.startswith((".stage-", ".trash-", ".cadence-")):
        raise RecoveryError("unsafe-cleanup", f"{path.name}: not a staging leftover")
    with contextlib.suppress(FileNotFoundError):
        if path.is_symlink() or not path.is_dir():
            # destructive-ok: reason=drop a crashed run's leftover file or link, never its target; boundary=one `.stage-<hex>`/`.trash-<name>`/`.cadence-<hex>` entry of the backup namespace whose lock the caller holds
            path.unlink()
        else:
            # destructive-ok: reason=drop a crashed run's leftover staging tree; boundary=one `.stage-<hex>`/`.trash-<name>` directory of the backup namespace whose lock the caller holds
            shutil.rmtree(path)


def _fsync_dir(path: Path) -> None:
    with contextlib.suppress(OSError):
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def _write_private(path: Path, data: bytes) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    try:
        view = memoryview(data)
        while view:
            view = view[os.write(fd, view):]
        os.fsync(fd)
    finally:
        os.close(fd)


# ---------------------------------------------------------------- source resolution

def _herdr_session_list(env) -> list[dict] | None:
    binary = shutil.which("herdr", path=env.get("PATH"))
    if not binary:
        return None
    try:
        done = subprocess.run([binary, "session", "list", "--json"], capture_output=True, text=True,
                              timeout=10, env=dict(env), stdin=subprocess.DEVNULL)
        data = json.loads(done.stdout)
    except (OSError, subprocess.SubprocessError, ValueError):
        return None
    sessions = data.get("sessions") if isinstance(data, dict) else None
    if done.returncode != 0 or not isinstance(sessions, list):
        return None
    return [s for s in sessions if isinstance(s, dict) and isinstance(s.get("name"), str)
            and isinstance(s.get("session_dir"), str)]


def _xdg_herdr_root(env) -> Path:
    base = env.get("XDG_CONFIG_HOME") or str(Path(env.get("HOME") or Path.home()) / ".config")
    return Path(base) / "herdr"


def resolve_source(session=None, source_root=None, session_json=None, env=None) -> dict:
    """Locate a Herdr saved state read-only. Never starts, moves, locks or writes anything.

    Order: ``--session-json`` > ``--source-root`` (or HEARTING_RECOVERY_SOURCE_ROOT) >
    ``herdr session list --json`` > documented XDG default. ``HERDR_CONFIG_PATH`` alone does not
    relocate state in Herdr 0.6.6, so it is not consulted."""
    env = os.environ if env is None else env
    name = _check_endpoint(session or "default")
    if session_json:
        path = Path(session_json)
        if not path.is_absolute():
            raise RecoveryError("source-invalid", "--session-json must be absolute")
        return {"name": name, "session_dir": str(path.parent), "session_json": str(path),
                "method": "explicit-session-json", "running": None, "socket_path": None}
    root_text = source_root or env.get("HEARTING_RECOVERY_SOURCE_ROOT")
    if root_text:
        root = Path(root_text)
        if not root.is_absolute():
            raise RecoveryError("source-invalid", "--source-root must be absolute")
        base = root if name == "default" else root / "sessions" / name
        return {"name": name, "session_dir": str(base), "session_json": str(base / "session.json"),
                "method": "explicit-source-root", "running": None, "socket_path": None}
    listing = _herdr_session_list(env)
    for entry in listing or ():
        if entry["name"] == name:
            base = Path(entry["session_dir"])
            return {"name": name, "session_dir": str(base), "session_json": str(base / "session.json"),
                    "method": "herdr-session-list", "running": entry.get("running"),
                    "socket_path": entry.get("socket_path")}
    root = _xdg_herdr_root(env)
    base = root if name == "default" else root / "sessions" / name
    return {"name": name, "session_dir": str(base), "session_json": str(base / "session.json"),
            "method": "xdg-default", "running": None, "socket_path": None}


def live_state_roots(env) -> list[Path]:
    """Every Herdr state directory a restore target must never equal, sit inside or contain."""
    roots = {_xdg_herdr_root(env)}
    explicit = env.get("HEARTING_RECOVERY_SOURCE_ROOT")
    if explicit:
        roots.add(Path(explicit))
    for entry in _herdr_session_list(env) or ():
        roots.add(Path(entry["session_dir"]))
    return sorted(roots)


# ---------------------------------------------------------------- portable state

def _scrub_name(value, dropped: list, path: str):
    if value is None:
        return None
    if _clean_text(value, 128) and not SECRET_RE.search(value):
        return value
    dropped.append(path)
    return None


def _node(value, path, depth, panes_seen: list, dropped: list, strict: bool):
    if depth > MAX_DEPTH or not isinstance(value, dict) or len(value) != 1:
        raise RecoveryError("inconsistent-state", f"{path}: layout node")
    (kind, body), = value.items()
    if kind == "Pane":
        if isinstance(body, bool) or not isinstance(body, int) or body < 0:
            raise RecoveryError("inconsistent-state", f"{path}: pane number")
        panes_seen.append(body)
        return {"Pane": body}
    if kind != "Split" or not isinstance(body, dict):
        raise RecoveryError("unsupported-schema", f"{path}: layout kind")
    extra = set(body) - {"direction", "ratio", "first", "second"}
    if extra:
        _unknown(path, extra, dropped, strict)
    direction, ratio = body.get("direction"), body.get("ratio")
    if direction not in ("Horizontal", "Vertical"):
        raise RecoveryError("unsupported-schema", f"{path}: split direction")
    if isinstance(ratio, bool) or not isinstance(ratio, (int, float)) or not 0 < ratio < 1:
        raise RecoveryError("inconsistent-state", f"{path}: split ratio")
    return {"Split": {"direction": direction, "ratio": float(ratio),
                      "first": _node(body.get("first"), path + ".first", depth + 1, panes_seen, dropped, strict),
                      "second": _node(body.get("second"), path + ".second", depth + 1, panes_seen, dropped, strict)}}


def _unknown(path, extra, dropped, strict):
    if strict:
        raise RecoveryError("record-unknown-field", f"{path}: {sorted(extra)[0]}")
    dropped.extend(f"{path}.{key}" for key in sorted(extra)[:3])


def _int(value, path, low=0, high=10**6):
    if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
        raise RecoveryError("inconsistent-state", path)
    return value


def _cwd(value, path):
    if not _clean_text(value, 4096):
        raise RecoveryError("inconsistent-state", f"{path}: cwd")
    return value


def _ref_entry(wid, tab_index, pane_key, session, dropped, strict, path):
    """Mapping entry for one pane's ``agent_session``; the native ID is kept exactly."""
    extra = set(session) - {"agent", "kind", "source", "value"}
    if extra:
        _unknown(path, extra, dropped, strict)
    agent, kind, source, value = (session.get(k) for k in ("agent", "kind", "source", "value"))
    entry = {"workspace": wid, "tab": tab_index, "pane": pane_key,
             "runtime": agent if isinstance(agent, str) and AGENT_RE.fullmatch(agent) else "unknown",
             "native_id": None, "ref_source": source if _clean_text(source, 64) else "unknown",
             "status": "mapping-only", "reason": "payload-not-captured"}
    if kind != "id":
        entry.update(status="mapping-invalid", reason="ref-unsupported-kind")
    elif not isinstance(value, str) or not ID_RE.fullmatch(value):
        entry.update(status="mapping-invalid", reason="bad-native-id")
    elif entry["runtime"] == "unknown":
        entry.update(status="mapping-invalid", reason="bad-runtime")
    else:
        entry["native_id"] = value
        if entry["runtime"] not in RUNTIMES:
            entry["reason"] = "runtime-unsupported"
    return entry


def _public_pane_id(workspace_id, number) -> str:
    """The pane id Herdr shows for a pane number of its saved state (``encode_public_number``)."""
    digits, text = "123456789ABCDEFGHJKMNPQRSTVWXYZ0", ""
    while isinstance(number, int) and number > 0:
        number, digit = divmod(number - 1, len(digits))
        text = digits[digit] + text
    return f"{workspace_id}:p{text}" if text else ""


def normalize_state(raw, *, strict=False, left=None):
    """Allowlist ``session.json`` into ``(state, mapping, dropped)``.

    ``state`` holds the layout only; native references live in ``mapping``. A lenient pass (raw
    Herdr file) drops unknown fields and lists their paths; a strict pass (a record or manifest we
    wrote ourselves) refuses them. Pane references that appear twice lose their ID in the mapping,
    so a later reader never sees one ID claimed by two panes. ``left`` names the panes that moved on
    from the ID they still hold (`_left_codex_panes`); theirs is taken back before that count."""
    dropped: list[str] = []
    if not isinstance(raw, dict):
        raise RecoveryError("inconsistent-state", "state is not an object")
    if raw.get("version") not in STATE_VERSIONS:
        raise RecoveryError("unsupported-schema", f"state version {str(raw.get('version'))[:16]}")
    extra = set(raw) - {"version", "workspaces", "active", "selected", "agent_panel_scope", "sidebar_width",
                        "sidebar_section_split", "collapsed_space_keys"}
    if extra:
        _unknown("state", extra, dropped, strict)
    workspaces = raw.get("workspaces")
    if not isinstance(workspaces, list) or not 0 < len(workspaces) <= MAX_WORKSPACES:
        raise RecoveryError("inconsistent-state", "workspaces")
    state: dict = {"version": raw["version"], "workspaces": []}
    mapping: list[dict] = []
    ws_ids: set[str] = set()
    for wi, ws in enumerate(workspaces):
        wp = f"workspaces[{wi}]"
        if not isinstance(ws, dict):
            raise RecoveryError("inconsistent-state", wp)
        extra = set(ws) - {"id", "custom_name", "identity_cwd", "worktree_space", "tabs", "active_tab"}
        if extra:
            _unknown(wp, extra, dropped, strict)
        wid = ws.get("id")
        if not isinstance(wid, str) or not ID_RE.fullmatch(wid) or wid in ws_ids:
            raise RecoveryError("inconsistent-state", f"{wp}: id")
        ws_ids.add(wid)
        tabs = ws.get("tabs")
        if not isinstance(tabs, list) or not 0 < len(tabs) <= MAX_TABS:
            raise RecoveryError("inconsistent-state", f"{wp}: tabs")
        out_ws = {"id": wid, "custom_name": _scrub_name(ws.get("custom_name"), dropped, wp + ".custom_name"),
                  "identity_cwd": _cwd(ws.get("identity_cwd"), wp), "tabs": [],
                  "active_tab": _int(ws.get("active_tab"), wp + ".active_tab", 0, len(tabs) - 1)}
        space = ws.get("worktree_space")
        if space is not None:
            if not isinstance(space, dict):
                raise RecoveryError("inconsistent-state", wp + ".worktree_space")
            extra = set(space) - {"key", "label", "repo_root", "checkout_path", "is_linked_worktree"}
            if extra:
                _unknown(wp + ".worktree_space", extra, dropped, strict)
            if not isinstance(space.get("is_linked_worktree"), bool):
                raise RecoveryError("inconsistent-state", wp + ".worktree_space")
            out_ws["worktree_space"] = {
                "key": _cwd(space.get("key"), wp + ".worktree_space.key"),
                "label": _scrub_name(space.get("label"), dropped, wp + ".worktree_space.label") or "",
                "repo_root": _cwd(space.get("repo_root"), wp + ".worktree_space.repo_root"),
                "checkout_path": _cwd(space.get("checkout_path"), wp + ".worktree_space.checkout_path"),
                "is_linked_worktree": space["is_linked_worktree"]}
        numbers = ws.get("public_pane_numbers") if left else None
        numbers = numbers if isinstance(numbers, dict) else {}
        for ti, tab in enumerate(tabs):
            tp = f"{wp}.tabs[{ti}]"
            if not isinstance(tab, dict):
                raise RecoveryError("inconsistent-state", tp)
            extra = set(tab) - {"custom_name", "layout", "panes", "zoomed", "focused", "root_pane"}
            if extra:
                _unknown(tp, extra, dropped, strict)
            seen: list[int] = []
            layout = _node(tab.get("layout"), tp + ".layout", 0, seen, dropped, strict)
            panes = tab.get("panes")
            if (not isinstance(panes, dict) or not 0 < len(panes) <= MAX_PANES
                    or len(seen) != len(set(seen)) or {str(n) for n in seen} != set(panes)):
                raise RecoveryError("inconsistent-state", tp + ": panes differ from layout")
            focused, root = _int(tab.get("focused"), tp + ".focused"), _int(tab.get("root_pane"), tp + ".root_pane")
            if str(focused) not in panes or str(root) not in panes or not isinstance(tab.get("zoomed"), bool):
                raise RecoveryError("inconsistent-state", tp + ": focus")
            out_panes = {}
            for key in sorted(panes, key=int):
                pane = panes[key]
                if not isinstance(pane, dict) or not re.fullmatch(r"\d{1,9}", key):
                    raise RecoveryError("inconsistent-state", f"{tp}.panes.{key}")
                extra = set(pane) - {"cwd", "agent_session"}
                if extra:
                    _unknown(f"{tp}.panes.{key}", extra, dropped, strict)
                out_panes[key] = {"cwd": _cwd(pane.get("cwd"), f"{tp}.panes.{key}")}
                session = pane.get("agent_session")
                if session is not None:
                    if not isinstance(session, dict):
                        raise RecoveryError("inconsistent-state", f"{tp}.panes.{key}.agent_session")
                    mapping.append(_ref_entry(wid, ti, key, session, dropped, strict, f"{tp}.panes.{key}.agent_session"))
                    held = mapping[-1]["native_id"]
                    if left and held is not None and left.get(_public_pane_id(wid, numbers.get(key))) == held:
                        mapping[-1].update(native_id=None, status="mapping-invalid", reason="conversation-changed")
            out_ws["tabs"].append({"custom_name": _scrub_name(tab.get("custom_name"), dropped, tp + ".custom_name"),
                                   "layout": layout, "panes": out_panes, "zoomed": tab["zoomed"],
                                   "focused": focused, "root_pane": root})
        state["workspaces"].append(out_ws)
    for key, high in (("active", len(workspaces) - 1), ("selected", len(workspaces) - 1)):
        if key in raw:
            state[key] = _int(raw[key], key, 0, high)
    if "agent_panel_scope" in raw:
        scope = raw["agent_panel_scope"]
        if not isinstance(scope, str) or not re.fullmatch(r"[A-Za-z]{1,32}", scope):
            raise RecoveryError("inconsistent-state", "agent_panel_scope")
        state["agent_panel_scope"] = scope
    # Recent Herdr versions serialize unset sidebar preferences as null.
    if "sidebar_width" in raw and (strict or raw["sidebar_width"] is not None):
        state["sidebar_width"] = _int(raw["sidebar_width"], "sidebar_width", 0, 1000)
    if "sidebar_section_split" in raw and (strict or raw["sidebar_section_split"] is not None):
        split = raw["sidebar_section_split"]
        if isinstance(split, bool) or not isinstance(split, (int, float)) or not 0 <= split <= 1:
            raise RecoveryError("inconsistent-state", "sidebar_section_split")
        state["sidebar_section_split"] = float(split)
    if "collapsed_space_keys" in raw:
        keys = raw["collapsed_space_keys"]
        if not isinstance(keys, list) or len(keys) > 64 or not all(_clean_text(k, 256) for k in keys):
            raise RecoveryError("inconsistent-state", "collapsed_space_keys")
        state["collapsed_space_keys"] = list(keys)
    _mark_duplicates(mapping)
    return state, mapping, dropped


def _left_codex_panes(source: dict, session, env) -> dict[str, str]:
    """Panes of this Herdr whose reopened Codex window moved on before its first turn: ``{pane: ID it left}``.

    Herdr is told that ID when the window opens and hears of a /new, /fork or /resume at the next turn at
    the earliest. The window itself is asked, and only its own pane loses the ID: another window may hold it."""
    try:
        _utilities_path()
        import session_shell
        left = session_shell.codex_windows_left()
    except Exception:  # noqa: BLE001 - without the shell's reader no window was registered early
        return {}
    live = _live_source(source, session, env) if left else None
    if live is None:
        return {}
    socket_path = os.path.realpath(live["socket_path"] or Path(live["session_dir"]) / "herdr.sock")
    return {row["pane"]: row["sid"] for row in left
            if row["pane"] and row["socket_path"] and os.path.realpath(row["socket_path"]) == socket_path}


def _utilities_path() -> None:
    utilities = str(Path(__file__).resolve().parents[2] / "utilities")
    if utilities not in sys.path:
        sys.path.insert(0, utilities)


def _live_source(source: dict, session, env) -> dict | None:
    """This host's live Herdr when ``source`` is its saved state, else None."""
    if not source["method"].startswith("explicit"):
        return source
    live = resolve_source(session, env={k: v for k, v in env.items() if k != "HEARTING_RECOVERY_SOURCE_ROOT"})
    same = os.path.realpath(source["session_dir"]) == os.path.realpath(live["session_dir"])
    return live if same else None


def _mark_duplicates(mapping: list[dict]) -> None:
    count: dict = {}
    for entry in mapping:
        if entry["native_id"] is not None:
            count[(entry["runtime"], entry["native_id"])] = count.get((entry["runtime"], entry["native_id"]), 0) + 1
    for entry in mapping:
        if entry["native_id"] is not None and count[(entry["runtime"], entry["native_id"])] > 1:
            entry.update(native_id=None, status="mapping-invalid", reason="duplicate-native-id")


def _relpath_ok(runtime, native_id, rel: str) -> bool:
    """Where a payload may land under a native home: exactly the layout that runtime itself writes for
    this one ID, so a tampered manifest can never create hooks, settings or any other file."""
    if not isinstance(native_id, str):
        return False
    pattern = {"claude": r"projects/[^/\x00]{1,255}/" + re.escape(native_id) + r"\.jsonl",
               "codex": r"sessions/\d{4}/\d{2}/\d{2}/rollout-[^/\x00]{1,200}-" + re.escape(native_id) + r"\.jsonl",
               "opencode": re.escape(native_id) + r"\.json"}.get(runtime)
    return bool(pattern and re.fullmatch(pattern, rel)) and ".." not in rel.split("/")


def validate_mapping(state: dict, mapping, *, bundle=False) -> None:
    """Refuse a mapping that does not agree with its layout (tampered or truncated input)."""
    if not isinstance(mapping, list) or len(mapping) > MAX_WORKSPACES * MAX_PANES:
        raise RecoveryError("mapping-invalid", "mapping list")
    panes = {(ws["id"], ti, key) for ws in state["workspaces"] for ti, tab in enumerate(ws["tabs"]) for key in tab["panes"]}
    seen_panes, seen_ids = set(), set()
    allowed = {"workspace", "tab", "pane", "runtime", "native_id", "ref_source", "status", "reason", "payload"}
    for entry in mapping:
        if not isinstance(entry, dict) or set(entry) - allowed:
            raise RecoveryError("record-unknown-field", "mapping entry")
        where = (entry.get("workspace"), entry.get("tab"), entry.get("pane"))
        if where not in panes:
            raise RecoveryError("mapping-invalid", "mapping names a pane the layout lacks")
        if where in seen_panes:
            raise RecoveryError("mapping-invalid", "two native references on one pane")
        seen_panes.add(where)
        runtime, native = entry.get("runtime"), entry.get("native_id")
        if not isinstance(runtime, str) or not (AGENT_RE.fullmatch(runtime) or runtime == "unknown"):
            raise RecoveryError("mapping-invalid", "runtime")
        if entry.get("status") not in ("mapping-only", "mapping-invalid", "resume-eligible"):
            raise RecoveryError("mapping-invalid", "status")
        if native is None:
            if entry["status"] != "mapping-invalid":
                raise RecoveryError("mapping-invalid", "missing native ID")
        else:
            if not isinstance(native, str) or not ID_RE.fullmatch(native):
                raise RecoveryError("mapping-invalid", "native ID")
            if (runtime, native) in seen_ids:
                raise RecoveryError("mapping-invalid", "native ID claimed by two panes")
            seen_ids.add((runtime, native))
        if bundle and (entry["status"] == "resume-eligible") != bool(entry.get("payload")):
            raise RecoveryError("mapping-invalid", "payload and resume-eligible status disagree")
        if entry.get("payload") is not None:
            payload = entry["payload"]
            rel = payload.get("relpath") if isinstance(payload, dict) else None
            if (not isinstance(payload, dict) or set(payload) != {"member", "relpath", "size", "sha256"}
                    or not isinstance(rel, str) or not _clean_text(rel, 512) or not SHA_RE.fullmatch(str(payload["sha256"]))
                    or not _relpath_ok(runtime, native, rel)):
                raise RecoveryError("mapping-invalid", "payload entry")


def render_session(state: dict, mapping: list[dict], *, with_refs) -> dict:
    """Rebuild Herdr's ``session.json`` from understood fields. ``with_refs(entry)`` picks the
    references written back (a ref for a pane with no usable payload is left out)."""
    refs = {(e["workspace"], e["tab"], e["pane"]): e for e in mapping
            if e["native_id"] is not None and e["runtime"] in RUNTIMES and with_refs(e)}
    out = {k: v for k, v in state.items() if k != "workspaces"}
    out["workspaces"] = []
    for ws in state["workspaces"]:
        new_ws = {k: v for k, v in ws.items() if k != "tabs"}
        new_ws["tabs"] = []
        for ti, tab in enumerate(ws["tabs"]):
            new_tab = {k: v for k, v in tab.items() if k != "panes"}
            new_tab["panes"] = {}
            for key, pane in tab["panes"].items():
                item = dict(pane)
                ref = refs.get((ws["id"], ti, key))
                if ref:
                    item["agent_session"] = {"agent": ref["runtime"], "kind": "id", "source": ref["ref_source"],
                                             "value": ref["native_id"]}
                new_tab["panes"][key] = item
            new_ws["tabs"].append(new_tab)
        out["workspaces"].append(new_ws)
    return out


def _forbid(value, path="record") -> None:
    if isinstance(value, dict):
        for key, item in value.items():
            if str(key).lower() in FORBIDDEN_KEYS:
                raise RecoveryError("record-forbidden-field", f"{path}.{key}")
            _forbid(item, f"{path}.{key}")
    elif isinstance(value, list):
        for item in value:
            _forbid(item, path)
    elif isinstance(value, str) and SECRET_RE.search(value):
        raise RecoveryError("record-forbidden-field", f"{path}: secret-like value")


# ---------------------------------------------------------------- native payloads

def native_roots(env) -> dict[str, Path]:
    home = Path(env.get("HOME") or Path.home())
    return {"claude": Path(env.get("CLAUDE_CONFIG_DIR") or home / ".claude"),
            "codex": Path(env.get("CODEX_HOME") or home / ".codex")}


class _Jsonl:
    """Streaming check of a conversation's complete lines: it holds conversation lines and names the pane's ID.

    A line that is not JSON is kept as it is and does not refuse the conversation. A host that stops mid-write
    leaves such a line (often NUL bytes) in the middle of the file for good, and the runtime that wrote the file
    still reopens it."""

    def __init__(self, native_id: str, runtime: str):
        self.id, self.runtime, self.matched, self.lines, self.first_ok = native_id, runtime, 0, 0, None

    def line(self, line: bytes) -> None:
        try:
            doc = json.loads(line)
        except ValueError:
            return
        if not isinstance(doc, dict):
            return
        self.lines += 1
        if self.runtime == "claude" and doc.get("sessionId") == self.id:
            self.matched += 1
        if self.runtime == "codex" and self.first_ok is None:
            meta = doc.get("payload") if doc.get("type") == "session_meta" else None
            self.first_ok = bool(isinstance(meta, dict) and meta.get("id") == self.id)

    def finish(self) -> None:
        if not self.lines:
            raise RecoveryError("payload-incomplete", "no complete conversation line")
        if self.runtime == "claude" and not self.matched:
            raise RecoveryError("payload-id-mismatch", "no line carries the pane's native ID")
        if self.runtime == "codex" and not self.first_ok:
            raise RecoveryError("payload-id-mismatch", "rollout metadata names another ID")


def _is_json(line: bytes) -> bool:
    try:
        return isinstance(json.loads(line), dict)
    except ValueError:
        return False


def _find_files(runtime: str, root: Path, native_id: str) -> list[Path]:
    """Candidate files for one exact ID. Directories are scanned without following symlinks."""
    found: list[Path] = []
    if not root.is_dir():
        return found
    if runtime == "claude":
        base = root / "projects"
        with contextlib.suppress(OSError):
            for entry in os.scandir(base):
                if entry.is_dir(follow_symlinks=False):
                    cand = Path(entry.path) / f"{native_id}.jsonl"
                    if cand.is_symlink() or cand.exists():
                        found.append(cand)
    else:
        base = root / "sessions"
        for dirpath, dirnames, filenames in os.walk(base, followlinks=False):
            for name in filenames:
                if name.startswith("rollout-") and name.endswith(f"-{native_id}.jsonl"):
                    found.append(Path(dirpath) / name)
    return found


class _Pieces:
    """A conversation written as files of ``PIECE_BYTES``: ``<member>.000000``, ``<member>.000001``, ...

    It only grows at its end, so a full piece stays as it is. A piece whose bytes the previous generation holds at the
    same place (``held``) is hard-linked; the last one and new ones are written."""

    def __init__(self, stage: Path, member: str, held):
        self.stage, self.member, self.held = stage, member, held
        self.files, self.size, self.digest, self.last = [], 0, hashlib.sha256(), bytearray()

    def write(self, data: bytes) -> None:
        self.size += len(data)
        self.digest.update(data)
        rest = memoryview(data)
        while rest:
            room = PIECE_BYTES - len(self.last)
            self.last += rest[:room]
            rest = rest[room:]
            if len(self.last) == PIECE_BYTES:
                self.close()

    def close(self) -> None:
        """Store the piece in hand, if any."""
        if not self.last:
            return
        number, digest = len(self.files), _sha(self.last)
        item = {"path": f"{self.member}.{number:06d}", "size": len(self.last), "sha256": digest}
        self.files.append(item)
        known = self.held["files"][number] if self.held and number < len(self.held["files"]) else None
        if not (known and (known["size"], known["sha256"]) == (item["size"], digest)
                and _link(self.held["folder"] / known["path"], self.stage / item["path"])):
            _write_private(self.stage / item["path"], self.last)
        self.last = bytearray()


def _copy_validated(src: Path, stage: Path, member: str, runtime: str, native_id: str, held=None,
                    retries=3) -> tuple[dict, list[dict]]:
    """Save the conversation up to its last complete line, one chunk at a time; returns its size and digest and its files.

    A conversation is append-only and usually being written: what was there when the copy began is copied, a
    line still being written is left for the next generation, and growth during the copy is not a failure."""
    for _ in range(retries):
        fd, before = _open_regular(src)
        validator, pieces, carry, left = _Jsonl(native_id, runtime), _Pieces(stage, member, held), b"", before.st_size
        try:
            try:
                with os.fdopen(os.dup(fd), "rb") as handle:
                    while left and (chunk := handle.read(min(1 << 20, left))):
                        left -= len(chunk)
                        whole, newline, carry = (carry + chunk).rpartition(b"\n")
                        if newline:
                            for line in whole.split(b"\n"):
                                validator.line(line)
                            pieces.write(whole + newline)
                if carry and _is_json(carry):    # a finished file may lack its last newline
                    validator.line(carry)
                    pieces.write(carry)
                pieces.close()
                after = os.fstat(fd)
            finally:
                os.close(fd)
            if not left and after.st_size >= before.st_size:
                validator.finish()
                return {"size": pieces.size, "sha256": pieces.digest.hexdigest()}, pieces.files
        except BaseException:
            _drop_files(stage, pieces.files)
            raise
        _drop_files(stage, pieces.files)         # it shrank: once more from the start
    raise RecoveryError("payload-unstable", "the conversation shrank while copying")


def _drop_files(stage: Path, files: list[dict]) -> None:
    for item in files:
        with contextlib.suppress(OSError):
            # destructive-ok: reason=remove this capture's own files of a conversation it did not finish; boundary=files this call created or linked under the caller's `.stage-<hex>` directory, never the previous generation's name of a linked one
            (stage / item["path"]).unlink()


def _opencode_command(binary: str, env, verb: str, *options) -> list[str]:
    """``export`` or ``import``. OpenCode v2 has them below ``session``, answered by its shared service; when that
    service is not running a private server answers, so a scheduled capture never starts the person's service."""
    version = _tool_version("opencode", env)
    if not version or int(version.split(".")[0]) < 2:
        return [binary, verb]
    try:
        status = subprocess.run([binary, "service", "status"], capture_output=True, text=True, timeout=20, env=dict(env),
                                stdin=subprocess.DEVNULL, cwd=tempfile.gettempdir()).stdout
    except (OSError, subprocess.SubprocessError):
        status = ""
    return [binary, "session", verb, *([] if status.startswith("http") else ["--standalone"]), *options]


def _export_opencode(binary: str, native_id: str, env) -> bytes:
    with tempfile.TemporaryFile() as out:           # a file: OpenCode cuts its output short on a pipe
        try:
            done = subprocess.run([*_opencode_command(binary, env, "export"), native_id], stdout=out,
                                  stderr=subprocess.DEVNULL, timeout=120, env=dict(env), stdin=subprocess.DEVNULL,
                                  cwd=tempfile.gettempdir())
        except (OSError, subprocess.SubprocessError) as exc:
            raise RecoveryError("payload-unreadable", "opencode export did not run") from exc
        out.seek(0)
        data = out.read()
    if done.returncode != 0 or not data:
        raise RecoveryError("payload-not-found", "opencode export returned nothing")
    try:
        doc = json.loads(data)
    except ValueError as exc:
        raise RecoveryError("payload-incomplete", "export is not JSON") from exc
    info = doc.get("info") if isinstance(doc, dict) else None
    if not isinstance(info, dict) or info.get("id") != native_id:
        raise RecoveryError("payload-id-mismatch", "export names another ID")
    return data


def _link(held: Path, dest: Path) -> bool:
    try:
        os.link(held, dest)
    except OSError:                       # a store without hard links gets a new copy
        return False
    return True


def _link_held(held, size: int, sha256, stage: Path, member: str) -> list[dict] | None:
    """Hard-link every file of the previous generation's copy when it is these very bytes; ``sha256()`` hashes the local
    ones. Returns the files under their new names, or None.

    The digests in the previous manifest were counted while those files were written and stand for them: reading the
    store back is what a slow store cannot afford on every save."""
    if not held or held["payload"]["size"] != size or held["payload"]["sha256"] != sha256():
        return None
    files = [{**item, "path": member + item["path"][len(held["payload"]["member"]):]} for item in held["files"]]
    for old, new in zip(held["files"], files):
        if not _link(held["folder"] / old["path"], stage / new["path"]):
            _drop_files(stage, files)
            return None
    return files


def _held_conversations(previous, ns: Path) -> dict:
    """``{(runtime, native ID): {folder, payload, files}}`` of the previous generation, for the next one to build on.

    An older generation holds a Claude or Codex conversation in one file; it is written once more, in pieces."""
    if not previous:
        return {}
    name, doc = previous
    members = {m["path"]: {key: m[key] for key in ("path", "size", "sha256")} for m in doc["members"]}
    return {(e["runtime"], e["native_id"]): {"folder": ns / name, "payload": e["payload"],
                                             "files": _payload_files(members, e["payload"])}
            for e in doc["mapping"] if e.get("payload") and (doc["schema"] == BUNDLE_SCHEMA or e["runtime"] == "opencode")}


def _payload_files(members: dict, payload: dict) -> list[dict]:
    """The files that hold one conversation, in order: its pieces, or the one file of an OpenCode export and of an older
    generation. ``members`` is the manifest's inventory by path."""
    name, files = payload["member"], []
    if name in members:
        return [members[name]]
    while item := members.get(f"{name}.{len(files):06d}"):
        files.append(item)
    return files


def capture_payload(entry: dict, index: int, stage: Path, env, held=None) -> tuple[dict, list[dict]]:
    """Capture one conversation into ``stage``; returns ``(payload, its files)`` or raises RecoveryError(code).

    ``held`` is the same conversation in the previous generation (`_held_conversations`): what did not change is
    linked, neither written again nor read from the store."""
    runtime, native = entry["runtime"], entry["native_id"]
    if runtime == "opencode":
        binary = shutil.which("opencode", path=env.get("PATH"))
        if not binary:
            raise RecoveryError("payload-unsupported", "opencode is not installed here")
        member = f"conversations/{index:03d}-opencode.json"
        data = _export_opencode(binary, native, env)
        info = {"size": len(data), "sha256": _sha(data)}
        files = _link_held(held, info["size"], lambda: info["sha256"], stage, member)
        if files is None:
            _write_private(stage / member, data)
            files = [{"path": member, **info}]
        return {"member": member, "relpath": f"{native}.json", **info}, files
    root = native_roots(env)[runtime]
    candidates = _find_files(runtime, root, native)
    if not candidates:
        raise RecoveryError("payload-not-found", f"no {runtime} file for the ID under the effective root")
    if len(candidates) > 1:
        raise RecoveryError("payload-ambiguous", f"{len(candidates)} files carry the ID")
    member, source = f"conversations/{index:03d}-{runtime}.jsonl", candidates[0]
    fd, st = _open_regular(source)
    os.close(fd)
    files = _link_held(held, st.st_size, lambda: _file_sha(source), stage, member)
    if files is None:
        info, files = _copy_validated(source, stage, member, runtime, native, held)
    else:
        info = {key: held["payload"][key] for key in ("size", "sha256")}
    return {"member": member, "relpath": source.relative_to(root).as_posix(), **info}, files


# ---------------------------------------------------------------- dispatch state

# What a route is continued from, below the per-user Hearting state root.
STATE_TREES = ("dispatch", "human-waits")
STATE_JOBS = "dispatch/jobs.log"
# Never taken: worker homes and runtimes (they hold logins, and an owner that ended with its host is replaced by a
# new conversation), and worker logs (a missing log reads as "no result", which is what a stopped host leaves).
STATE_SKIP = frozenset(f"dispatch/{name}" for name in (
    "homes", "logs", "opencode-runtime", "project-runtimes", "reusable-runtimes", "recovered-from.json"))
# Login files by name, with any backup or temporary ending (`auth.json.bak`, `.credentials.json.tmp-1`, `.env.local`).
LOGIN_RE = re.compile(r"^\.?(auth|credentials?|tokens?|secrets?)([.~_-].*)?$|^\.(env|netrc)([.~_-].*)?$|"
                      r"\.(pem|key)([.~_-].*)?$", re.I)
STATE_MEMBER_RE = r"state/(jobs\.log\.gz|index\.json\.gz|pack-\d{6}\.tar\.gz)"


def _utility(name: str):
    """A shared module of this same release (`utilities/`), imported on use."""
    folder = str(Path(__file__).resolve().parents[2] / "utilities")
    if folder not in sys.path:
        sys.path.insert(0, folder)
    return importlib.import_module(name)


def state_root(env) -> Path:
    """The per-user Hearting state root of ``env``, by the dispatch contract's own rule."""
    try:
        return _utility("dispatch_contract_roots").state_root(env)
    except ValueError as exc:
        raise RecoveryError("state-root-unresolved", str(exc)[:120]) from exc


def _registry_marker(env) -> list:
    """Size and mtime of the attempt registry: every launch, result and claim moves it."""
    try:
        st = os.stat(state_root(env) / STATE_JOBS)
        return [st.st_size, st.st_mtime_ns]
    except Exception:  # noqa: BLE001 -- no registry on this host is an ordinary answer
        return []


def _state_files(root: Path):
    """``(relative path, stat)`` of every state file taken. Links, sockets, locks and logins are not."""
    stack = [tree for tree in STATE_TREES if (root / tree).is_dir()]
    while stack:
        folder = stack.pop()
        try:
            entries = list(os.scandir(root / folder))
        except FileNotFoundError:
            continue                      # removed while walking
        for entry in entries:
            rel = f"{folder}/{entry.name}"
            if rel in STATE_SKIP or rel == STATE_JOBS or entry.name.endswith(".lock") or LOGIN_RE.search(entry.name):
                continue
            with contextlib.suppress(FileNotFoundError):
                if entry.is_dir(follow_symlinks=False):
                    stack.append(rel)
                elif entry.is_file(follow_symlinks=False):
                    yield rel, entry.stat(follow_symlinks=False)


def _state_index(folder: Path) -> dict:
    with gzip.open(folder / "state" / "index.json.gz", "rt", encoding="utf-8") as handle:
        return json.load(handle)


def _held_packs(previous, ns: Path, stage: Path) -> tuple[dict, dict]:
    """``(index, packs)`` of the previous generation that this one builds on, hard-linked into ``stage``; empty when
    it holds none. Only the index is read from the store.

    A pack is dropped, and what is still current in it packed again, once less than half of it is current."""
    if not previous or _workflow(previous[1])["status"] != "captured":
        return {}, {}
    folder = ns / previous[0]
    try:
        index = _state_index(folder)
        known = {m["path"]: m for m in previous[1]["members"]}
        live: dict[str, int] = {}
        for size, _mtime, _mode, pack in index["files"].values():
            live[pack] = live.get(pack, 0) + size
        packs = {name: known[f"state/{name}"] for name, raw in index["packs"].items() if live.get(name, 0) * 2 >= raw}
        if len(packs) > STATE_PACK_LIMIT:
            largest = max(packs, key=lambda name: index["packs"][name])
            packs = {largest: packs[largest]}
    except (OSError, EOFError, ValueError, KeyError, TypeError, AttributeError, RecoveryError):
        return {}, {}                     # unreadable there: this generation packs everything itself
    for name, item in list(packs.items()):
        try:
            os.link(folder / item["path"], stage / item["path"])
        except OSError:                   # a store without hard links: its files are packed again from this host
            del packs[name]
    return index, packs


def _capture_state(stage: Path, ns: Path, previous, env) -> tuple[dict, list[dict]]:
    """Save the dispatch state into ``stage/state``; returns ``(workflow_state, members)``.

    Files that did not change since the previous generation stay in its packs, which are hard-linked; only new and
    changed files are read and written into one new pack. The registry is opened first: a row is written after the
    records it names, so every row saved here finds its records."""
    root = state_root(env)
    try:
        jobs_fd, jobs_st = _open_regular(root / STATE_JOBS)
    except RecoveryError:
        return {"status": "not-captured", "reason": "no-registry"}, []
    folder = stage / "state"
    os.mkdir(folder, 0o700)
    members, artifact_roots, rows, carry, left = [], set(), 0, b"", jobs_st.st_size
    with os.fdopen(jobs_fd, "rb") as source, _private_gzip(folder / "jobs.log.gz", members) as out:
        while left and (chunk := source.read(min(1 << 20, left))):
            left -= len(chunk)
            whole, newline, carry = (carry + chunk).rpartition(b"\n")      # a row still being appended is left out
            out.write(whole + newline)
            rows += len(whole + newline)
            artifact_roots.update(re.findall(rb"[\t,]artifact_root=([^,\t\n]+)", whole))
    index, packs = _held_packs(previous, ns, stage)
    held = index.get("files", {})
    number = max((int(name[5:11]) for name in index.get("packs", {})), default=0) + 1
    fresh, files, raw = f"pack-{number:06d}.tar.gz", {}, 0
    with _private_gzip(folder / fresh, members) as stream, tarfile.open(fileobj=stream, mode="w|", format=tarfile.GNU_FORMAT) as tar:
        for rel, st in _state_files(root):
            known = held.get(rel)
            if known and known[3] in packs and known[:2] == [st.st_size, st.st_mtime_ns]:
                files[rel] = known
                continue
            try:
                fd, st = _open_regular(root / rel)
            except RecoveryError as exc:
                if isinstance(exc.__cause__, FileNotFoundError):
                    continue              # removed meanwhile
                raise
            with os.fdopen(fd, "rb") as handle:
                data = handle.read()
            info = tarfile.TarInfo(rel)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
            files[rel] = [len(data), st.st_mtime_ns, stat.S_IMODE(st.st_mode), fresh]
            raw += len(data)
    sizes = {**{name: index["packs"][name] for name in packs}, fresh: raw}
    boot, boots = _source_boots(artifact_roots)
    with _private_gzip(folder / "index.json.gz", members) as out:
        out.write(canonical({"jobs": str(root / STATE_JOBS), "boot_host": boot.get("boot_host"), "boots": sorted(boots),
                             "earlier": _utility("dispatch_contract_roots").recovered_sources(root / "dispatch"),
                             "packs": sizes, "files": files}))
    members += [{**item, "role": "dispatch-state"} for item in packs.values()]
    _fsync_dir(folder)
    return {"status": "captured", "files": len(files) + 1, "bytes": sum(f[0] for f in files.values()) + rows,
            "written_bytes": raw + rows, "jobs": str(root / STATE_JOBS)}, members


def _source_boots(artifact_roots: set[bytes]) -> tuple[dict, set]:
    """``(this host's boot identity, its boots so far)``: the journal's, plus those the saved attempts were claimed
    under in their artifact roots. A host that stops hard can lose a whole boot from its journal."""
    runs = _utility("resource_run_registry")
    boot = runs.boot_identity()
    if not boot:
        return {}, set()
    boots = {boot["boot_id"], *runs.local_boot_history(boot["boot_id"])}
    for root in artifact_roots:
        with contextlib.suppress(OSError, ValueError, AttributeError, TypeError):
            state = json.loads((Path(os.fsdecode(root)) / ".runtime" / "model-worker-governor" / "state.json").read_text())
            for claim in state["claims"].values() if isinstance(state.get("claims"), dict) else ():
                identity = claim.get("claimant_identity") or {}
                if identity.get("boot_host") == boot["boot_host"] and isinstance(identity.get("boot_id"), str):
                    boots.add(identity["boot_id"])
    return boot, boots


class _Counted:
    """Count the size and digest of what is written to ``raw``, so a new file need not be read back."""

    def __init__(self, raw):
        self.raw, self.size, self.digest = raw, 0, hashlib.sha256()

    def write(self, data) -> int:
        self.size += len(data)
        self.digest.update(data)
        return self.raw.write(data)

    def flush(self) -> None:
        self.raw.flush()


@contextlib.contextmanager
def _private_gzip(path: Path, members: list[dict]):
    """A new compressed dispatch state member; its manifest entry is added to ``members`` once it is written."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    with os.fdopen(fd, "wb") as raw:
        counted = _Counted(raw)
        with gzip.GzipFile(filename="", mode="wb", fileobj=counted, compresslevel=1, mtime=0) as out:
            yield out
        raw.flush()
        os.fsync(raw.fileno())
    members.append({"path": f"state/{path.name}", "size": counted.size, "sha256": counted.digest.hexdigest(),
                    "role": "dispatch-state"})


def _unpack_state(bundle: Path, target: Path) -> dict:
    """Unpack a generation's dispatch state below ``target`` (a new Hearting state root); returns its index."""
    index = _state_index(bundle)
    files, done, made = index["files"], 0, set()

    def place(rel: str, source, mode: int, mtime: int | None) -> None:
        parts = rel.split("/")
        if parts[0] not in STATE_TREES or len(parts) < 2 or any(part in ("", ".", "..") for part in parts):
            raise RecoveryError("bundle-unsafe", "dispatch state path")
        dest = target.joinpath(*parts)
        if dest.parent not in made:
            dest.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            made.add(dest.parent)
        fd = os.open(dest, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
        with os.fdopen(fd, "wb") as out:
            shutil.copyfileobj(source, out, 1 << 20)
        os.chmod(dest, mode & 0o700)
        if mtime is not None:
            os.utime(dest, ns=(mtime, mtime))

    with gzip.open(bundle / "state" / "jobs.log.gz", "rb") as source:
        place(STATE_JOBS, source, 0o600, None)
    for name in sorted(index["packs"]):
        with tarfile.open(bundle / "state" / name, mode="r|gz") as tar:
            for member in tar:
                known = files.get(member.name)
                if known and known[3] == name and member.isreg():      # an older copy of a changed file is passed over
                    place(member.name, tar.extractfile(member), known[2], known[1])
                    done += 1
    if done != len(files):
        raise RecoveryError("restore-self-check-failed", "dispatch state files are missing from the packs")
    return index


# ---------------------------------------------------------------- backup root and namespaces

def resolve_backup_root(flag, env) -> Path:
    raw = flag or env.get("HEARTING_RECOVERY_BACKUP_ROOT")
    if not raw:
        raise _unavailable("backup-root-unresolved", "pass --backup-root or set HEARTING_RECOVERY_BACKUP_ROOT")
    path = Path(os.path.expandvars(os.path.expanduser(raw)))
    if not path.is_absolute():
        raise _unavailable("backup-root-unresolved", "the backup root must be an absolute path")
    real = Path(os.path.realpath(path))
    try:
        st = os.stat(real)
    except OSError as exc:
        raise _unavailable("backup-root-unavailable", f"{path}: {exc.strerror} (is the mount present?)") from exc
    if not stat.S_ISDIR(st.st_mode):
        raise _unavailable("backup-root-unavailable", f"{path}: not a directory")
    _assert_trusted_location(real)
    if st.st_uid != os.getuid() or st.st_mode & 0o022:
        raise RecoveryError("backup-root-insecure", f"{real}: must be owned by you and not group/other writable")
    return real


def _own_repo(path: Path) -> bool:
    """A real git work tree (`.git` file or a directory with HEAD) that you own."""
    try:
        st = os.lstat(path / ".git")
        if st.st_uid != os.getuid():
            return False
        return stat.S_ISREG(st.st_mode) or (path / ".git" / "HEAD").exists()
    except OSError:
        return False


def _assert_trusted_location(path: Path) -> None:
    real = Path(os.path.realpath(path))
    if set(real.parts) & set(BUNDLE_ROOT_PARTS) or any(_own_repo(p) for p in (real, *real.parents)):
        raise RecoveryError("backup-root-insecure", f"{real}: inside a repository or report tree")


def _private_dir(parent: Path, name: str) -> Path:
    path = parent / name
    with contextlib.suppress(FileExistsError):
        os.mkdir(path, 0o700)
    st = os.lstat(path)
    if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid():
        raise RecoveryError("backup-root-insecure", f"{path}: not a directory you own")
    if st.st_mode & 0o077:
        with contextlib.suppress(OSError):
            os.chmod(path, 0o700)
        if os.lstat(path).st_mode & 0o077:
            raise RecoveryError("backup-root-insecure", f"{path}: cannot be made private")
    return path


@contextlib.contextmanager
def _namespace_lock(ns: Path):
    fd = os.open(ns / ".lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise RecoveryError("namespace-busy", "another snapshot of this endpoint is running") from exc
        yield
    finally:
        os.close(fd)


def _new_generation_name(now: dt.datetime) -> str:
    return f"gen-{now.strftime('%Y%m%dT%H%M%S')}{now.microsecond:06d}Z-{secrets.token_hex(2)}"


# ---------------------------------------------------------------- bundles

def _list_members(root: Path) -> dict[str, tuple[int, str]]:
    found = {}
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        for name in [*dirnames, *filenames]:
            full = os.path.join(dirpath, name)
            st, rel = os.lstat(full), full[len(str(root)) + 1:]
            if stat.S_ISREG(st.st_mode):
                found[rel] = (st.st_size, "")
            elif not stat.S_ISDIR(st.st_mode):
                raise RecoveryError("bundle-unsafe", f"{rel}: link or special file")
    return found


def _file_sha(path: Path) -> str:
    fd, _ = _open_regular(path)
    digest = hashlib.sha256()
    with os.fdopen(fd, "rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _validate_manifest(doc) -> None:
    if not isinstance(doc, dict) or doc.get("schema") not in (BUNDLE_SCHEMA, BUNDLE_SCHEMA_V2, BUNDLE_SCHEMA_V1):
        raise RecoveryError("unsupported-schema", "bundle manifest schema (update Hearting on this host)")
    required = {"schema", "generation", "captured_at", "saved_at", "producer", "source", "state", "mapping",
                "members", "complete", "workflow_state", "omissions", "dropped_fields"}
    if set(doc) != required:
        raise RecoveryError("manifest-invalid", "unexpected or missing manifest fields")
    if not GEN_RE.fullmatch(str(doc["generation"])):
        raise RecoveryError("manifest-invalid", "generation")
    _parse_iso(doc["captured_at"])
    normalize_state(doc["state"], strict=True)
    validate_mapping(doc["state"], doc["mapping"], bundle=True)
    members = doc["members"]
    if not isinstance(members, list) or not members:
        raise RecoveryError("manifest-invalid", "members")
    names, allowed = set(), r"herdr/session\.json|conversations/\d{3}-"
    allowed += (r"((claude|codex)\.jsonl\.\d{6}|opencode\.json)" if doc["schema"] == BUNDLE_SCHEMA else
                r"(claude|codex|opencode)\.jsonl?")
    if doc["schema"] != BUNDLE_SCHEMA_V1:
        allowed += "|" + STATE_MEMBER_RE
    for item in members:
        if (not isinstance(item, dict) or set(item) != {"path", "size", "sha256", "role"}
                or not isinstance(item["path"], str) or not SHA_RE.fullmatch(str(item["sha256"]))
                or not isinstance(item["size"], int) or item["size"] < 0):
            raise RecoveryError("manifest-invalid", "member entry")
        rel = item["path"]
        if (rel in names or rel.startswith("/") or ".." in rel.split("/")
                or not re.fullmatch(allowed, rel)):
            raise RecoveryError("manifest-invalid", f"member path {rel[:40]}")
        names.add(rel)
    if "herdr/session.json" not in names:
        raise RecoveryError("manifest-invalid", "session.json member missing")
    workflow = _workflow(doc)
    if workflow.get("status") not in ("captured", "not-captured") or (workflow["status"] == "captured") != (
            {"state/index.json.gz", "state/jobs.log.gz"} <= names):
        raise RecoveryError("manifest-invalid", "dispatch state and its members disagree")
    if workflow["status"] == "captured" and not (_clean_text(workflow.get("jobs"), 4096) and all(
            isinstance(workflow.get(key), int) for key in ("files", "bytes", "written_bytes"))):
        raise RecoveryError("manifest-invalid", "dispatch state facts")
    by_path = {m["path"]: m for m in members}
    payloads = [e["payload"] for e in doc["mapping"] if e.get("payload")]
    held = [_payload_files(by_path, p) for p in payloads if isinstance(p["member"], str)]
    referenced = [item["path"] for files in held for item in files]
    if len(referenced) != len(set(referenced)) or set(referenced) != {n for n in names if n.startswith("conversations/")}:
        raise RecoveryError("manifest-invalid", "conversation members and mapping payloads differ")
    if len(held) != len(payloads) or any(
            not files or sum(item["size"] for item in files) != p["size"]
            or len(files) == 1 and files[0]["sha256"] != p["sha256"] for p, files in zip(payloads, held)):
        raise RecoveryError("manifest-invalid", "payload differs from its inventory entry")


def _workflow(doc: dict) -> dict:
    """The manifest's word on the dispatch state; a v1 generation never held any."""
    value = doc.get("workflow_state")
    if doc.get("schema") == BUNDLE_SCHEMA_V1:
        return {"status": "not-captured", "reason": "older-generation"}
    if not isinstance(value, dict):
        raise RecoveryError("manifest-invalid", "workflow_state")
    return value


def verify_bundle(path: Path, *, full=True, damaged: dict | None = None) -> tuple[dict, str]:
    """Verify one generation directory. Returns ``(manifest, manifest sha256)`` or raises.

    ``full`` reads every file back and compares its digest: for a person's `check --bundle` and for a restore.
    Scheduled work passes ``full=False`` (manifest, inventory and sizes), because reading the store can be slow.
    With ``damaged`` a conversation whose files are missing or changed does not refuse the generation: what is wrong is
    put there as ``{payload member: RecoveryError}``, and the other conversations stay usable."""
    try:
        st = os.lstat(path)
    except OSError as exc:
        raise _unavailable("bundle-unavailable", f"{path.name}: {exc.strerror}") from exc
    if not stat.S_ISDIR(st.st_mode):
        raise RecoveryError("bundle-unsafe", f"{path.name}: not a directory")
    if st.st_uid != os.getuid() or st.st_mode & 0o022:
        raise RecoveryError("bundle-unsafe", f"{path.name}: not owned by you or group/other writable")
    raw, _ = read_stable(path / "manifest.json", STATE_MAX_BYTES)
    try:
        doc = json.loads(raw)
    except ValueError as exc:
        raise RecoveryError("manifest-invalid", "manifest is not JSON") from exc
    _validate_manifest(doc)
    on_disk = _list_members(path)
    on_disk.pop("manifest.json", None)
    wanted = {m["path"]: m for m in doc["members"]}
    if set(on_disk) - set(wanted):
        raise RecoveryError("bundle-inconsistent", "files differ from the manifest inventory")
    payload_of = {item["path"]: e["payload"]["member"] for e in doc["mapping"] if e.get("payload")
                  for item in _payload_files(wanted, e["payload"])}
    for rel, item in wanted.items():
        if damaged and payload_of.get(rel) in damaged:
            continue                      # one reason for each conversation is enough
        try:
            if rel not in on_disk:
                raise RecoveryError("bundle-inconsistent", f"{rel}: missing")
            if on_disk[rel][0] != item["size"]:
                raise RecoveryError("bundle-corrupt", f"{rel}: size differs")
            if full and _file_sha(path / rel) != item["sha256"]:
                raise RecoveryError("bundle-corrupt", f"{rel}: digest differs")
        except (OSError, RecoveryError) as exc:
            if damaged is None or rel not in payload_of:
                raise
            damaged[payload_of[rel]] = exc if isinstance(exc, RecoveryError) else RecoveryError(
                "file-unreadable", f"{rel}: {exc.strerror}")
    return doc, _sha(raw)


def _said_damaged(mapping: list[dict], damaged: dict) -> list[str]:
    """One line for each damaged conversation: its pane, runtime and ID, and what is wrong with which file."""
    return [f"{e['workspace']}/{e['tab']}/{e['pane']} {e['runtime']} {e['native_id']}: {damaged[e['payload']['member']].detail}"
            for e in mapping if e.get("payload") and e["payload"]["member"] in damaged]


def list_generations(ns: Path):
    """Final-named generation directories with a parsable manifest, newest first (a name begins with its capture time).

    Each is verified (quick) when it is asked for: a tick needs only the newest one, every minute."""
    names = []
    with contextlib.suppress(OSError):
        names = [e.name for e in os.scandir(ns) if GEN_RE.fullmatch(e.name) and e.is_dir(follow_symlinks=False)]
    for name in sorted(names, reverse=True):
        with contextlib.suppress(OSError, RecoveryError):
            yield name, verify_bundle(ns / name, full=False)[0]


def _prune(ns: Path, keep_recent, keep_daily) -> list[str]:
    gens = [] if keep_recent is None and keep_daily is None else list(list_generations(ns))
    if not gens:
        return []
    keep = {gens[0][0]}
    keep.update(name for name, _ in gens[:max(keep_recent or 0, 0)])
    days: dict[str, str] = {}
    for name, doc in gens:
        days.setdefault(doc["captured_at"][:10], name)
    for day in sorted(days, reverse=True)[:max(keep_daily or 0, 0)]:
        keep.add(days[day])
    removed = []
    for name, _ in gens:
        if name not in keep:
            trash = ns / f".trash-{name}"
            with contextlib.suppress(OSError):
                # destructive-ok: reason=retire one generation outside the keep policy; boundary=one complete generation directory `ns/<name>` renamed to `ns/.trash-<name>` inside the namespace lock
                os.rename(ns / name, trash)
                # destructive-ok: reason=delete the generation just renamed to trash; boundary=the single `ns/.trash-<name>` directory this call created inside the namespace lock
                shutil.rmtree(trash, ignore_errors=True)
                removed.append(name)
    return removed


def _host_facts(env) -> dict:
    return {"identity": snapshot_identity(env), "hostname": os.uname().nodename.split(".")[0][:64],
            "herdr_version": _tool_version("herdr", env),
            "runtime_versions": {r: _tool_version(r, env) for r in RUNTIMES}}


# ---------------------------------------------------------------- snapshot

def cadence_policy(env, *, coalesce_seconds=None, max_defer_seconds=None, transcript_interval_minutes=None,
                   keep_recent=None, keep_daily=None) -> dict:
    """Effective knobs: flag > shared-policy environment > default. Invalid values are refused, not guessed."""
    def pick(flag, name, default, low):
        raw = flag if flag is not None else env.get(name)
        if raw in (None, ""):
            return default
        try:
            value = int(raw)
        except (TypeError, ValueError):
            raise RecoveryError("policy-invalid", f"{name} must be an integer", exit_code=64) from None
        if value < low:
            raise RecoveryError("policy-invalid", f"{name} must be at least {low}", exit_code=64)
        return value
    return {"coalesce_seconds": pick(coalesce_seconds, "HEARTING_RECOVERY_COALESCE_SECONDS", DEFAULT_COALESCE_SECONDS, 0),
            "max_defer_seconds": pick(max_defer_seconds, "HEARTING_RECOVERY_MAX_DEFER_SECONDS", DEFAULT_MAX_DEFER_SECONDS, 0),
            "transcript_interval_minutes": pick(transcript_interval_minutes, "HEARTING_RECOVERY_TRANSCRIPT_INTERVAL_MINUTES",
                                                DEFAULT_TRANSCRIPT_INTERVAL_MINUTES, 0),
            "keep_recent": pick(keep_recent, "HEARTING_RECOVERY_KEEP_RECENT", None, 1),
            "keep_daily": pick(keep_daily, "HEARTING_RECOVERY_KEEP_DAILY", None, 0)}


def portable_digest(state: dict, mapping: list[dict]) -> str:
    """Digest of exactly what the portable record carries as state: layout plus each pane's native reference.
    Capture status, payloads and every timestamp are left out, so it is the same before and after a capture."""
    refs = []
    for e in mapping:
        item = [e["workspace"], e["tab"], e["pane"], e["runtime"], e["native_id"], e["ref_source"]]
        if e["status"] == "mapping-invalid":
            item.append(e.get("reason"))
        refs.append(item)
    return _sha(canonical({"state": state, "refs": sorted(refs, key=lambda r: [str(x) for x in r])}))


def _store_time(text) -> dt.datetime | None:
    """A memory-store timestamp (ISO with or without zone, or SQLite `YYYY-MM-DD HH:MM:SS` in UTC)."""
    if not isinstance(text, str):
        return None
    try:
        when = dt.datetime.fromisoformat(text.strip().replace("Z", "+00:00").replace(" ", "T"))
    except ValueError:
        return None
    return when if when.tzinfo else when.replace(tzinfo=dt.timezone.utc)


def _age_minutes(when: dt.datetime | None, now: dt.datetime) -> float | None:
    return None if when is None else round(max((now - when).total_seconds(), 0) / 60, 1)


def _cadence_load(ns: Path) -> dict:
    """Host-local cadence memory (digests and times only). Missing or unreadable means a fresh start."""
    try:
        raw, _ = read_stable(ns / CADENCE_FILE, 64 * 1024)
        data = json.loads(raw)
    except (RecoveryError, ValueError):
        return {}
    return data if isinstance(data, dict) and data.get("schema") == 1 else {}


def _cadence_save(ns: Path, data: dict) -> None:
    tmp = ns / f".cadence-{secrets.token_hex(4)}"
    _write_private(tmp, canonical({**data, "schema": 1}) + b"\n")
    # destructive-ok: reason=atomically publish the cadence state file; boundary=`ns/CADENCE_FILE` replaced by this call's own `.cadence-<hex>` temp file in the same namespace
    os.replace(tmp, ns / CADENCE_FILE)


def transcript_fingerprint(mapping: list[dict], env) -> str | None:
    """Cheap change marker for the conversation files the mapping points at and for the attempt registry (size and
    mtime, content unread).
    ``None`` means it cannot be told cheaply (OpenCode is exported through its CLI, not read from a file), so a
    due full generation then always captures."""
    wanted = {(e["runtime"], e["native_id"]) for e in mapping if e["native_id"] and e["runtime"] in RUNTIMES}
    if any(runtime == "opencode" for runtime, _ in wanted):
        return None
    roots, items = native_roots(env), [["dispatch", *_registry_marker(env)]]
    for runtime, native_id in sorted(wanted):
        for path in _find_files(runtime, roots[runtime], native_id):
            with contextlib.suppress(OSError):
                st = os.lstat(path)
                items.append([runtime, native_id, st.st_size, st.st_mtime_ns])
    return _sha(canonical(items))


def _remote_view(row: dict | None, now: dt.datetime) -> dict:
    """Remote confirmation (phase b) of one record, from what the memory store exposes; never guessed."""
    ex = (row or {}).get("exchange")
    if not isinstance(ex, dict):
        return {"status": "remote-confirmation-unsupported", "reason": "store-does-not-expose-exchange-state",
                "remote_confirmed_age_minutes": None}
    if ex.get("origin") == "remote":
        return {"status": "remote-confirmation-unsupported", "reason": "record-from-another-host",
                "remote_confirmed_age_minutes": None, "fetched_age_minutes": _age_minutes(_store_time(ex.get("applied_at")), now)}
    if row.get("remote_enabled") is False:
        return {"status": "remote-not-configured", "remote_confirmed_age_minutes": None, "outbox_state": ex.get("outbox_state")}
    if ex.get("outbox_state") == "confirmed" and _store_time(ex.get("confirmed_at")):
        return {"status": "confirmed", "remote_confirmed_age_minutes": _age_minutes(_store_time(ex["confirmed_at"]), now),
                "outbox_state": "confirmed"}
    return {"status": "pending", "remote_confirmed_age_minutes": None, "outbox_state": ex.get("outbox_state"),
            "queued_age_minutes": _age_minutes(_store_time(ex.get("queued_at")), now)}


def fetch_remote(env, mem_cli=None, timeout=FETCH_TIMEOUT_SECONDS) -> dict:
    """Phase (c): fetch and fold recent remote memory state now, through the existing sync command, instead of
    waiting for lazy read sync. A failure is reported and discovery falls back to the local store."""
    fallback = {"fallback": "local-state"}
    try:
        done = _mem(["sync", "--json"], env, mem_cli, timeout=timeout)
    except subprocess.TimeoutExpired:
        return {"status": "fetch-failed", "reason": "timeout", **fallback}
    except (OSError, subprocess.SubprocessError):
        return {"status": "fetch-failed", "reason": "memory-command-unavailable", **fallback}
    data = None
    for line in reversed((done.stdout or "").splitlines()):
        if line.startswith("{"):
            with contextlib.suppress(ValueError):
                data = json.loads(line)
                break
    if not isinstance(data, dict):
        return {"status": "fetch-failed", "reason": f"sync-output-unreadable (exit {done.returncode})", **fallback}
    status, code, reason = data.get("status"), data.get("exit_code"), data.get("reason")
    place = data["phases"].get("remote-recovery") if isinstance(data.get("phases"), dict) else None
    if place:
        # The recovery files travel on their own, so they answer for themselves; what happened to the memory
        # operations is a warning beside it.
        result = {"status": "fetched", "sync_status": status} if place == "ok" else \
            {"status": "fetch-failed", "reason": "recovery-exchange-failed", **fallback}
        if status not in ("remote-confirmed", "folded"):
            result["warning"] = str(reason or status)[:120]
        return result
    if status in ("remote-confirmed", "folded") and code == 0:
        return {"status": "fetched", "sync_status": status}
    if status == "fetched":
        return {"status": "fetched", "sync_status": status, "warning": reason}
    if status in ("local-only", "not-configured"):
        return {"status": "fetch-not-configured", "reason": "no memory exchange remote is configured", **fallback}
    return {"status": "fetch-failed", "reason": str(reason or status)[:120], **fallback}


# ---------------------------------------------------------------- snapshot

def snapshot(*, session=None, source_root=None, session_json=None, backup_root=None, keep_recent=None,
             keep_daily=None, publish_record=False, layout_only=False, cadence=False, force=False,
             coalesce_seconds=None, max_defer_seconds=None, transcript_interval_minutes=None,
             env=None, now=None, mem_cli=None) -> dict:
    """Save the layout record and/or a full generation.

    Without ``cadence`` this is the explicit snapshot: one full generation, then the record. With ``cadence`` it is
    the change-driven tick a scheduler runs: unchanged state writes nothing, a burst is coalesced into one write,
    and the full generation (native conversation files) follows its own, slower interval."""
    env = dict(os.environ if env is None else env)
    when = _now(now)
    policy = cadence_policy(env, coalesce_seconds=coalesce_seconds, max_defer_seconds=max_defer_seconds,
                            transcript_interval_minutes=transcript_interval_minutes, keep_recent=keep_recent,
                            keep_daily=keep_daily)
    endpoint = _check_endpoint(session or "default")
    root = resolve_backup_root(backup_root, env)
    identity = snapshot_identity(env)
    source = resolve_source(endpoint, source_root, session_json, env)
    src_json = Path(source["session_json"])
    if not os.path.lexists(src_json):
        raise _unavailable("source-state-missing", f"no saved Herdr state at {src_json} (method {source['method']})")
    ns = _private_dir(_private_dir(root, identity), endpoint)
    with _namespace_lock(ns):
        for leftover in (*ns.glob(".stage-*"), *ns.glob(".trash-*"), *ns.glob(".cadence-*")):
            _safe_unlink_tree(leftover)           # we hold the lock: any earlier stage is a crashed run
        previous = next(list_generations(ns), None)
        cs = _cadence_load(ns)
        raw, st = read_stable(src_json, STATE_MAX_BYTES)
        try:
            left = _left_codex_panes(source, session, env)
            state, mapping_now, _ = normalize_state(json.loads(raw), left=left)
        except ValueError as exc:
            raise RecoveryError("inconsistent-state", "saved state is not JSON") from exc
        digest = portable_digest(state, mapping_now)
        fingerprint = transcript_fingerprint(mapping_now, env)
        saved_at = dt.datetime.fromtimestamp(st.st_mtime, dt.timezone.utc)
        plan = _plan_cadence(cs, previous, digest, fingerprint, saved_at, when, policy, publish_record, force) if cadence \
            else {"mode": "full"}
        base = {"cadence": cadence, "policy": {k: policy[k] for k in ("coalesce_seconds", "max_defer_seconds",
                                                                         "transcript_interval_minutes")},
                "portable_digest": digest, "runtime_path": source["session_dir"], "source_method": source["method"],
                "backup_path": str(ns), "saved_at": _iso(saved_at)}
        if plan["mode"] in ("unchanged", "deferred-burst"):
            cs = {**cs, "checked_at": _iso(when), **plan.get("cs", {})}
            _cadence_save(ns, cs)
            if publish_record:
                with contextlib.suppress(RecoveryError):
                    read_records(env, mem_cli)     # an earlier record still waiting for the remote is sent now
            return {**base, "status": plan["mode"], "exit": 0, "mode": plan["mode"], "detail": plan["detail"],
                    "ages": _ages(cs, previous, when), "record": None}
        if plan["mode"] == "record":
            return _light_record(ns, cs, previous, state, mapping_now, digest, saved_at, source, identity, endpoint,
                                 env, when, mem_cli, base)
        stage = ns / f".stage-{secrets.token_hex(6)}"
        os.mkdir(stage, 0o700)
        try:
            doc, _ = _build_generation(stage, ns, src_json, source, identity, endpoint, env, when,
                                       layout_only, previous, left)
            gen = doc["generation"]
            # Digests were counted while writing; what is left to check is that every file has its whole size.
            verified, manifest_digest = verify_bundle(stage, full=False)
            # destructive-ok: reason=publish the verified staging directory as a new generation; boundary=this call's own `ns/.stage-<hex>` directory renamed to a fresh generation name inside the namespace lock
            os.rename(stage, ns / gen)
        except BaseException:
            # destructive-ok: reason=discard this call's failed staging directory; boundary=the single `ns/.stage-<hex>` directory this call created inside the namespace lock
            shutil.rmtree(stage, ignore_errors=True)
            raise
        _fsync_dir(ns)
        pruned = _prune(ns, policy["keep_recent"], policy["keep_daily"])
        last_check = cs.get("checked_at")
        cs = {**cs, "full_generation": gen, "full_digest": portable_digest(verified["state"], verified["mapping"]),
              "full_fingerprint": fingerprint, "full_at": verified["captured_at"], "checked_at": _iso(when)}
        _cadence_save(ns, cs)
        result = {**base, "status": "complete" if verified["complete"] else "partial", "exit": 0, "mode": "full",
                  "generation": gen, "backup_path": str(ns / gen), "saved_at": verified["saved_at"],
                  "captured_at": verified["captured_at"], "manifest_sha256": manifest_digest, "pruned": pruned,
                  "summary": summarize(verified), "omissions": verified["omissions"],
                  "workflow_state": verified["workflow_state"], "record": None}
        if publish_record:
            try:
                result["record"] = publish_record_for(verified, manifest_digest, f"{identity}/{endpoint}/{gen}", env, mem_cli,
                                                      now=when)
                cs = {**cs, "published_digest": cs["full_digest"], "published_generation": gen,
                      "published_to": "slot", "published_at": _iso(when), "pending_since": None}
                _cadence_save(ns, cs)
            except RecoveryError as exc:
                result.update(_unpublished(exc, cadence))
                if result["status"] == "record-deferred":     # a record that keeps waiting must go stale, not look checked
                    cs = {**cs, "checked_at": last_check}
                    _cadence_save(ns, cs)
        result["ages"] = _ages(cs, (gen, verified), when)
        return result


def _ages(cs: dict, latest, now: dt.datetime) -> dict:
    """Phase (a) ages from host-local facts: when the record's state was saved, when the full generation
    (native conversation files) was saved, and when a tick last confirmed the state is still covered."""
    transcript = _parse_iso(latest[1]["captured_at"]) if latest else None
    published = _store_time(cs.get("published_at"))
    return {"saved_age_minutes": _age_minutes(published, now), "transcript_saved_age_minutes": _age_minutes(transcript, now),
            "last_tick_age_minutes": _age_minutes(_store_time(cs.get("checked_at")), now)}


def _plan_cadence(cs, latest, digest, fingerprint, saved_at, when, policy, publish_record, force) -> dict:
    """Decide one tick: ``unchanged`` | ``deferred-burst`` | ``record`` (layout/mapping only) | ``full``."""
    layout_changed = publish_record and digest != cs.get("published_digest")
    # A record whose pointer trails the newest generation (its publication failed once) is republished at once.
    # ... and so is one last written as a memory record by an earlier release, so that a reboot finds it kept.
    pointer_behind = publish_record and latest is not None and (cs.get("published_generation") != latest[0]
                                                                or cs.get("published_to") != "slot")
    interval = dt.timedelta(minutes=policy["transcript_interval_minutes"])
    first = latest is None
    stale_cs = cs.get("full_generation") != (latest[0] if latest else None)
    interval_elapsed = first or when - _parse_iso(latest[1]["captured_at"]) >= interval
    full_due = force or first or (interval_elapsed and (stale_cs or digest != cs.get("full_digest")
                                                       or fingerprint is None or fingerprint != cs.get("full_fingerprint")))
    if not layout_changed and not pointer_behind and not full_due:
        return {"mode": "unchanged", "detail": "no portable change and no conversation change since the last save",
                "cs": {"pending_since": None}}
    if layout_changed and not force:
        quiet = (when - saved_at).total_seconds()
        pending = _store_time(cs.get("pending_since")) or when
        waited = (when - pending).total_seconds()
        if quiet < policy["coalesce_seconds"] and waited < policy["max_defer_seconds"]:
            return {"mode": "deferred-burst", "cs": {"pending_since": _iso(pending)},
                    "detail": f"state changed {max(quiet, 0):.0f}s ago (coalesce {policy['coalesce_seconds']}s); "
                              f"deferred {waited:.0f}s of at most {policy['max_defer_seconds']}s"}
    return {"mode": "full" if full_due else "record"}


def _unpublished(exc: RecoveryError, tick: bool) -> dict:
    """The outcome of a record that was not written. A tick that met another writer of the memory store did not fail:
    the next one writes the record, and ``check --latest`` reports a save that stays behind."""
    deferred = tick and exc.code == "memory-busy"
    return {"record": {"status": exc.code, "detail": exc.detail}, "exit": 0 if deferred else 1,
            "status": "record-deferred" if deferred else "record-publish-failed"}


def _light_record(ns, cs, latest, state, mapping_now, digest, saved_at, source, identity, endpoint, env, when,
                  mem_cli, base) -> dict:
    """Publish the layout and native-ID mapping alone; conversations come from the newest full generation."""
    name, manifest = latest
    _, manifest_digest = verify_bundle(ns / name, full=False)
    payload_of = {(e["runtime"], e["native_id"]): e for e in manifest["mapping"] if e["status"] == "resume-eligible"}
    mapping = []
    for entry in mapping_now:
        known = payload_of.get((entry["runtime"], entry["native_id"]))
        mapping.append({**entry, "status": "resume-eligible"} if known else dict(entry))
        if known:
            mapping[-1].pop("reason", None)
    doc = {"producer": {**_host_facts(env), "hearting": "herdr-recovery/1"}, "source": {"endpoint": endpoint},
           "generation": name, "captured_at": _iso(when), "saved_at": _iso(saved_at), "state": state, "mapping": mapping,
           "complete": all(e["status"] == "resume-eligible" for e in mapping), "transcript_saved_at": manifest["captured_at"]}
    result = {**base, "mode": "record", "generation": name, "captured_at": doc["captured_at"], "saved_at": doc["saved_at"],
              "manifest_sha256": manifest_digest, "summary": summarize(doc), "record": None}
    try:
        result["record"] = publish_record_for(doc, manifest_digest, f"{identity}/{endpoint}/{name}", env, mem_cli, now=when)
    except RecoveryError as exc:
        result.update(_unpublished(exc, True), ages=_ages(cs, latest, when))
        return result                              # nothing advanced: the last record stays, the next tick retries
    cs = {**cs, "published_digest": digest, "published_generation": name, "published_to": "slot",
          "published_at": _iso(when), "pending_since": None, "checked_at": _iso(when)}
    _cadence_save(ns, cs)
    result.update(status="record-published", exit=0, ages=_ages(cs, latest, when))
    return result


def _build_generation(stage, ns, src_json, source, identity, endpoint, env, when, layout_only, previous, left):
    raw = None
    held = _held_conversations(previous, ns)
    for _ in range(3):
        raw, st = read_stable(src_json, STATE_MAX_BYTES)
        try:
            parsed = json.loads(raw)
        except ValueError as exc:
            raise RecoveryError("inconsistent-state", "saved state is not JSON") from exc
        state, mapping, dropped = normalize_state(parsed, left=left)
        os.mkdir(stage / "herdr", 0o700)
        os.mkdir(stage / "conversations", 0o700)
        _write_private(stage / "herdr" / "session.json", raw)
        members = [{"path": "herdr/session.json", "size": len(raw), "sha256": _sha(raw), "role": "herdr-state"}]
        omissions = []
        for index, entry in enumerate(mapping):
            if entry["native_id"] is None:
                omissions.append({"pane": entry["pane"], "reason": entry["reason"]})
                continue
            if layout_only or entry["runtime"] not in RUNTIMES:
                entry["reason"] = "payload-skipped" if layout_only else "runtime-unsupported"
                omissions.append({"pane": entry["pane"], "reason": entry["reason"]})
                continue
            try:
                payload, files = capture_payload(entry, index, stage, env, held.get((entry["runtime"], entry["native_id"])))
            except RecoveryError as exc:
                entry["reason"] = exc.code if exc.code.startswith("payload-") else "payload-unreadable"
                omissions.append({"pane": entry["pane"], "reason": entry["reason"]})
                continue
            entry.update(status="resume-eligible", payload=payload)
            entry.pop("reason", None)
            members += [{**item, "role": f"conversation-{entry['runtime']}"} for item in files]
        again, _ = read_stable(src_json, STATE_MAX_BYTES)
        if again == raw:
            break
        # destructive-ok: reason=reset this call's own staging subtrees before re-capturing an unstable source; boundary=`herdr/` and `conversations/` below this call's own `.stage-<hex>` directory only
        shutil.rmtree(stage / "herdr"), shutil.rmtree(stage / "conversations")
    else:
        raise RecoveryError("source-unstable", "the saved Herdr state kept changing during the snapshot")
    for entry in mapping:
        if entry["status"] == "mapping-only" and "payload" in entry:
            entry.pop("payload")
    if layout_only:
        workflow = {"status": "not-captured", "reason": "skipped"}
    else:
        try:
            workflow, state_members = _capture_state(stage, ns, previous, env)
            members += state_members
        except (OSError, RecoveryError) as exc:      # the conversations are still worth a generation
            workflow = {"status": "not-captured", "reason": "state-unreadable", "detail": str(exc)[:160]}
            # destructive-ok: reason=drop this call's own unfinished dispatch state copy; boundary=`state/` below this call's own `.stage-<hex>` directory only
            shutil.rmtree(stage / "state", ignore_errors=True)
    doc = {"schema": BUNDLE_SCHEMA, "generation": _new_generation_name(when), "captured_at": _iso(when),
           "saved_at": _iso(dt.datetime.fromtimestamp(st.st_mtime, dt.timezone.utc)),
           "producer": {**_host_facts(env), "hearting": "herdr-recovery/1"},
           "source": {"endpoint": endpoint, "method": source["method"], "state_version": state["version"],
                      "running": source.get("running") if isinstance(source.get("running"), bool) else None},
           "state": state, "mapping": mapping, "members": members, "omissions": omissions,
           "dropped_fields": dropped[:32], "workflow_state": workflow,
           "complete": not omissions and workflow.get("reason") != "state-unreadable"}
    data = canonical(doc) + b"\n"
    _write_private(stage / "manifest.json", data)
    _fsync_dir(stage)
    return doc, data


def summarize(doc: dict) -> dict:
    mapping = doc["mapping"]
    return {"workspaces": len(doc["state"]["workspaces"]),
            "tabs": sum(len(w["tabs"]) for w in doc["state"]["workspaces"]),
            "panes": sum(len(t["panes"]) for w in doc["state"]["workspaces"] for t in w["tabs"]),
            "agent_panes": len(mapping),
            "resume_eligible": sum(1 for e in mapping if e["status"] == "resume-eligible"),
            "mapping_only": sum(1 for e in mapping if e["status"] == "mapping-only"),
            "mapping_invalid": sum(1 for e in mapping if e["status"] == "mapping-invalid")}


# ---------------------------------------------------------------- portable record

def build_record(doc: dict, digest: str, pointer: str) -> bytes:
    mapping = []
    for e in doc["mapping"]:
        item = {k: e[k] for k in ("workspace", "tab", "pane", "runtime", "native_id", "ref_source", "status")}
        if e["status"] != "resume-eligible":
            item["reason"] = e.get("reason", "payload-not-captured")
        mapping.append(item)
    record = {"schema": RECORD_SCHEMA, "source": f"{doc['producer']['identity']}/{doc['source']['endpoint']}",
              "generation": doc["generation"], "captured_at": doc["captured_at"], "saved_at": doc["saved_at"],
              "transcript_saved_at": doc.get("transcript_saved_at") or doc["captured_at"],
              "portable_digest": portable_digest(doc["state"], doc["mapping"]),
              "machine": {"identity": doc["producer"]["identity"], "hostname": doc["producer"]["hostname"],
                          "herdr_version": doc["producer"]["herdr_version"],
                          "runtime_versions": doc["producer"]["runtime_versions"]},
              "state": doc["state"], "mapping": mapping, "complete": doc["complete"],
              "pointer": {"store": pointer, "manifest_sha256": digest},
              "workflow_state": "workflow-state-not-transferred"}       # the record alone never carries it
    _forbid(record)
    data = canonical(record)
    if len(data) > RECORD_MAX_BYTES:
        raise RecoveryError("record-oversize", f"{len(data)} bytes exceeds {RECORD_MAX_BYTES}; nothing published")
    return data


def validate_record(body) -> dict:
    """Parse and strictly validate one record body; raises RecoveryError(record-*|mapping-*)."""
    if isinstance(body, str):
        body = body.encode("utf-8")
    if not isinstance(body, bytes) or len(body) > RECORD_MAX_BYTES:
        raise RecoveryError("record-oversize" if isinstance(body, bytes) else "record-malformed", "size")
    try:
        doc = json.loads(body)
    except ValueError as exc:
        raise RecoveryError("record-malformed", "not JSON") from exc
    if not isinstance(doc, dict) or doc.get("schema") != RECORD_SCHEMA:
        raise RecoveryError("record-unsupported", "record schema")
    _forbid(doc)
    if set(doc) != {"schema", "source", "generation", "captured_at", "saved_at", "transcript_saved_at", "portable_digest",
                    "machine", "state", "mapping", "complete", "pointer", "workflow_state"}:
        raise RecoveryError("record-unknown-field", "top level")
    _forbid(doc)
    _parse_iso(doc["captured_at"]), _parse_iso(doc["saved_at"]), _parse_iso(doc["transcript_saved_at"])
    if not GEN_RE.fullmatch(str(doc["generation"])) or not re.fullmatch(r"[\w.-]{1,128}/[\w.-]{1,64}", str(doc["source"])):
        raise RecoveryError("record-malformed", "generation or source")
    machine = doc["machine"]
    versions = machine.get("runtime_versions") if isinstance(machine, dict) else None
    if (not isinstance(machine, dict) or set(machine) != {"identity", "hostname", "herdr_version", "runtime_versions"}
            or machine["identity"] != doc["source"].split("/")[0] or not _clean_text(machine["hostname"], 64)
            or not (machine["herdr_version"] is None or _clean_text(machine["herdr_version"], 32))
            or not isinstance(versions, dict) or set(versions) - set(RUNTIMES)
            or not all(v is None or _clean_text(v, 32) for v in versions.values())):
        raise RecoveryError("record-malformed", "machine facts")
    state, _, _ = normalize_state(doc["state"], strict=True)
    validate_mapping(doc["state"], doc["mapping"])
    if doc["portable_digest"] != portable_digest(doc["state"], doc["mapping"]):
        raise RecoveryError("record-malformed", "portable digest differs from the layout and mapping")
    pointer = doc["pointer"]
    if (not isinstance(pointer, dict) or set(pointer) != {"store", "manifest_sha256"}
            or not POINTER_RE.fullmatch(str(pointer["store"])) or not SHA_RE.fullmatch(str(pointer["manifest_sha256"]))
            or not str(pointer["store"]).startswith(doc["source"] + "/")):
        raise RecoveryError("record-malformed", "pointer")
    return doc


def _mem_cli(mem_cli) -> list[str]:
    if mem_cli:
        return list(mem_cli)
    home = Path(os.environ.get("AGENT_HOME") or Path(__file__).resolve().parents[2])
    return [sys.executable, str(home / "tools" / "memory" / "mem.py")]


def _mem(args, env, mem_cli, timeout=120):
    # An empty private working directory: the memory command treats its cwd as a project root, and a shared temp
    # directory could contain the exchange checkout (which it refuses to sit inside a project tree).
    with tempfile.TemporaryDirectory(prefix="hrec-cwd-") as cwd:
        # MEM_EXCHANGE_SCOPE: a scheduler unit takes its processes down when this command ends, so the exchange
        # that uploads the record starts outside the unit. It takes minutes on a large store; nothing waits for it.
        return subprocess.run([*_mem_cli(mem_cli), *args], capture_output=True, text=True, timeout=timeout,
                              env={**env, "MEM_EXCHANGE_SCOPE": "1"}, cwd=cwd, stdin=subprocess.DEVNULL)


def _boot_marker() -> str:
    """This kernel boot's id, kept beside the record so that the last record of an earlier boot is not overwritten."""
    return _utility("resource_run_registry").boot_identity().get("boot_id", "")


def publish_record_for(doc, digest, pointer, env, mem_cli=None, now=None) -> dict:
    """Write the source's record to its overwritten place in the memory store, from where the exchange carries it
    to the other servers. Called only after the generation verified."""
    body = build_record(doc, digest, pointer).decode("utf-8")
    key = f"herdr-recovery:{doc['producer']['identity']}:{doc['source']['endpoint']}"
    try:
        done = _mem(["recovery-records", "--put", body, "--boot", _boot_marker()], env, mem_cli)
    except (OSError, subprocess.SubprocessError) as exc:
        raise RecoveryError("record-publish-failed", "memory command did not run") from exc
    if done.returncode != 0:
        if done.returncode == 2 and ("unrecognized arguments" in (done.stderr or "") or "invalid choice" in (done.stderr or "")):
            raise RecoveryError("memory-tool-outdated", "the memory tool in use predates this recovery place; update Hearting there")
        if "database is locked" in (done.stderr or ""):
            raise RecoveryError("memory-busy", "another command is writing the memory store")
        raise RecoveryError("record-publish-failed", (done.stderr or done.stdout).strip().splitlines()[-1][:120]
                            if (done.stderr or done.stdout).strip() else f"exit {done.returncode}")
    found = [r for r in read_records(env, mem_cli)[0] if r.get("source_key") == key and r["body"] == body]
    if not found:
        raise RecoveryError("record-publish-failed", "stored body differs from what was published (masked or stale)")
    return {"status": "published", "source": doc["source"]["endpoint"], "key": key, "bytes": len(body.encode()),
            "remote": _remote_view(found[0], _now(now))}


def read_records(env, mem_cli=None) -> tuple[list[dict], str | None]:
    try:
        done = _mem(["recovery-records"], env, mem_cli, timeout=60)
        if done.returncode == 2 and "invalid choice" in (done.stderr or ""):
            raise _unavailable("memory-tool-outdated", "the memory tool in use predates recovery records; update Hearting there")
        data = json.loads(done.stdout)
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        raise _unavailable("memory-unavailable", "the memory store could not be read") from exc
    if done.returncode != 0:
        raise _unavailable("memory-unavailable", (done.stderr.strip().splitlines() or ["exit"])[-1][:120])
    rows = []
    for row in data.get("records", []):
        source = row.get("source") or ""
        row["source_key"] = source
        row["remote_enabled"] = data.get("remote_enabled")
        rows.append(row)
    return rows, data.get("last_sync_applied_at")


def _source_records(rows: list[dict]) -> tuple[dict, dict, list]:
    """The rows of `recovery-records` per source: ``({source: [(record, row)]}, newest first;
    {source: [records of earlier boots]}, newest first; problems)``."""
    by_source: dict[str, list] = {}
    earlier: dict[str, dict] = {}
    problems = []
    for row in rows:
        try:
            doc = validate_record(row["body"])
            if row["source_key"] != f"herdr-recovery:{doc['source'].replace('/', ':')}":
                raise RecoveryError("record-malformed", "source key differs from the record")
            by_source.setdefault(doc["source"], []).append((doc, row))
        except RecoveryError as exc:
            problems.append({"id": row.get("id"), "status": exc.code, "detail": exc.detail})
            continue
        for body in row.get("earlier") or ():
            try:
                old = validate_record(body)
                if old["source"] != doc["source"]:
                    raise RecoveryError("record-malformed", "earlier record of another source")
                earlier.setdefault(doc["source"], {})[body] = old
            except RecoveryError as exc:
                problems.append({"id": row.get("id"), "status": exc.code, "detail": exc.detail})
    order = lambda doc: (doc["captured_at"], doc["generation"])  # noqa: E731
    for items in by_source.values():
        items.sort(key=lambda p: order(p[0]), reverse=True)
    return by_source, {name: sorted(docs.values(), key=order, reverse=True) for name, docs in earlier.items()}, problems


def _conversations(doc: dict) -> int:
    return sum(1 for e in doc["mapping"] if e["status"] == "resume-eligible")


def _pointer_state(root: Path | None, root_note, pointer: dict) -> dict:
    if root is None:
        return {"status": "bundle-unavailable", "reason": root_note}
    try:
        digest = _sha(read_stable(root / pointer["store"] / "manifest.json", STATE_MAX_BYTES)[0])
    except RecoveryError:
        return {"status": "bundle-unavailable", "reason": "generation-not-found"}
    return {"status": "bundle-reachable" if digest == pointer["manifest_sha256"] else "bundle-mismatch"}


def discover(env, mem_cli=None, *, max_age_minutes=DEFAULT_MAX_AGE_MINUTES, backup_root=None, now=None, fetch=False) -> dict:
    """Group the local store's recovery records per source; newest valid wins, conflicts are reported.

    ``fetch`` first runs the explicit remote fetch (phase c); its outcome is reported and a failure falls
    back to what this store already holds."""
    when = _now(now)
    fetched = fetch_remote(env, mem_cli) if fetch else {"status": "fetch-skipped"}
    rows, applied = read_records(env, mem_cli)
    by_source, earlier, problems = _source_records(rows)
    try:
        root = resolve_backup_root(backup_root, env)
        root_note = None
    except RecoveryError as exc:
        root, root_note = None, exc.code
    sources = []
    for name, items in sorted(by_source.items()):
        doc, row = items[0]
        age = (when - _parse_iso(doc["captured_at"])).total_seconds() / 60
        sources.append({"source": name, "generation": doc["generation"], "captured_at": doc["captured_at"],
                        "age_minutes": round(age, 1), "saved_age_minutes": round(age, 1),
                        "transcript_saved_at": doc["transcript_saved_at"],
                        "transcript_saved_age_minutes": _age_minutes(_parse_iso(doc["transcript_saved_at"]), when),
                        "remote": _remote_view(row, when),
                        "remote_confirmed_age_minutes": _remote_view(row, when)["remote_confirmed_age_minutes"],
                        "stale": age > max_age_minutes, "complete": doc["complete"],
                        "store_updated": row.get("store_updated"), "pointer": _pointer_state(root, root_note, doc["pointer"]),
                        "conflict": len(items) > 1, "record_id": row.get("id"),
                        "summary": {"agent_panes": len(doc["mapping"]), "resume_eligible": _conversations(doc)},
                        "earlier": [{"generation": old["generation"], "captured_at": old["captured_at"],
                                     "panes": summarize(old)["panes"], "agent_panes": len(old["mapping"]),
                                     "resume_eligible": _conversations(old),
                                     "pointer": _pointer_state(root, root_note, old["pointer"])}
                                    for old in earlier.get(name, [])]})
    return {"sources": sources, "problems": problems, "last_sync_applied_at": applied, "fetch": fetched,
            "backup_path": str(root) if root else None, "backup_root_status": root_note or "ok"}


# ---------------------------------------------------------------- check

def check_bundle(path, env, *, require_complete=False) -> dict:
    damaged: dict = {}
    doc, digest = verify_bundle(Path(path), full=True, damaged=damaged)
    if damaged:
        raise RecoveryError(next(iter(damaged.values())).code, "; ".join(_said_damaged(doc["mapping"], damaged)))
    return {"status": _classify(doc), "exit": 1 if require_complete and not doc["complete"] else 0,
            "generation": doc["generation"], "backup_path": str(path), "manifest_sha256": digest,
            "summary": summarize(doc), "findings": _compat(doc["state"], doc["mapping"], env, _workflow(doc)),
            "workflow_state": _workflow(doc),
            "producer": doc["producer"], "captured_at": doc["captured_at"], "omissions": doc["omissions"],
            "checked": "every file read back", "ages": {"transcript_saved_age_minutes": _age_minutes(_parse_iso(doc["captured_at"]), _now())}}


def _classify(doc) -> str:
    s = summarize(doc)
    if not s["agent_panes"]:
        return "ok"
    if s["resume_eligible"] == s["agent_panes"]:
        return "resume-eligible"
    return "partial" if s["resume_eligible"] else "layout-only"


def _compat(state: dict, mapping: list[dict], env, workflow: dict) -> list[dict]:
    """Per-host findings: what the destination lacks. Content is never read."""
    findings = []
    if not shutil.which("herdr", path=env.get("PATH")):
        findings.append({"code": "herdr-missing", "detail": "no herdr binary on PATH"})
    for runtime in sorted({e["runtime"] for e in mapping if e["runtime"] in RUNTIMES}):
        if not shutil.which(runtime, path=env.get("PATH")):
            findings.append({"code": "runtime-missing", "detail": runtime})
    for ws in state["workspaces"]:
        space = ws.get("worktree_space")
        if space and not os.path.isdir(space["checkout_path"]):
            findings.append({"code": "worktree-missing", "detail": f"workspace {ws['id']}: {space['checkout_path']}"})
        for ti, tab in enumerate(ws["tabs"]):
            for key, pane in tab["panes"].items():
                if not os.path.isdir(pane["cwd"]):
                    findings.append({"code": "cwd-missing", "detail": f"{ws['id']}/{ti}/{key}: {pane['cwd']}"})
    if workflow["status"] != "captured":
        findings.append({"code": "workflow-state-not-transferred",
                         "detail": f"this recovery holds no attempt registry or route records ({workflow.get('reason')})"})
    return findings


def check_latest(*, session=None, backup_root=None, max_age_minutes=DEFAULT_MAX_AGE_MINUTES, require_complete=False,
                 env=None, now=None, mem_cli=None) -> dict:
    """Newest generation of this host with every file at its recorded size, plus the three distinct ages. A schedule
    runs this, so no file is read back; ``check_bundle`` does that.

    Freshness is judged by the last tick that confirmed the saved state still covers the source, not by the age of
    the newest generation: an idle host takes no new generation and must not read as stale. A host with no tick
    record (a generation taken before cadence existed) falls back to the generation's age."""
    env = dict(os.environ if env is None else env)
    endpoint = _check_endpoint(session or "default")
    root = resolve_backup_root(backup_root, env)
    identity = snapshot_identity(env)
    ns = root / identity / endpoint
    if not ns.is_dir():
        return {"status": "no-verified-generation", "exit": 1, "backup_path": str(ns),
                "detail": "no snapshot has been taken for this host and endpoint"}
    newest = next(list_generations(ns), None)
    if newest is None:
        return {"status": "no-verified-generation", "exit": 1, "backup_path": str(ns),
                "detail": "no generation verifies"}
    name, doc = newest
    digest = verify_bundle(ns / name, full=False)[1]
    when = _now(now)
    cs = _cadence_load(ns)
    age = (when - _parse_iso(doc["captured_at"])).total_seconds() / 60
    ages = _ages(cs, (name, doc), when)
    basis, fresh_age = ("last-tick", ages["last_tick_age_minutes"]) if ages["last_tick_age_minutes"] is not None \
        else ("generation", age)
    status, code = _classify(doc), 0
    if fresh_age > max_age_minutes:
        status, code = "stale", 1
    elif require_complete and not doc["complete"]:
        status, code = "incomplete", 1
    return {"status": status, "exit": code, "generation": name, "backup_path": str(ns / name),
            "captured_at": doc["captured_at"], "age_minutes": round(age, 1), "max_age_minutes": max_age_minutes,
            "stale_basis": basis, "ages": ages, "remote": _own_remote(identity, endpoint, env, mem_cli, when),
            "complete": doc["complete"], "manifest_sha256": digest, "summary": summarize(doc),
            "omissions": doc["omissions"], "workflow_state": _workflow(doc),
            "checked": "manifest and file sizes (`check --bundle PATH` reads every file back)"}


def _own_remote(identity, endpoint, env, mem_cli, when) -> dict:
    """Remote confirmation (phase b) of this host's own record, from the memory store; typed when it cannot be told."""
    try:
        rows, _ = read_records(env, mem_cli)
    except RecoveryError as exc:
        return {"status": "remote-confirmation-unsupported", "reason": exc.code, "remote_confirmed_age_minutes": None}
    key = f"herdr-recovery:{identity}:{endpoint}"
    mine = [r for r in rows if r.get("source_key") == key]
    if not mine:
        return {"status": "no-record-published", "remote_confirmed_age_minutes": None}
    return _remote_view(mine[0], when)


# ---------------------------------------------------------------- restore

def _inside(child: Path, parent: Path) -> bool:
    try:
        child.relative_to(parent)
        return True
    except ValueError:
        return False


def _guard_target(into: Path, env, extra_roots=()) -> None:
    if not into.is_absolute():
        raise RecoveryError("target-invalid", "--into must be an absolute path")
    real_parent = Path(os.path.realpath(into.parent))
    target = real_parent / into.name
    if os.path.lexists(into):
        raise RecoveryError("target-exists", f"{into}: restore only builds a root that does not exist yet")
    if not real_parent.is_dir():
        raise RecoveryError("target-invalid", f"{into.parent}: parent directory missing")
    for root in [*live_state_roots(env), *extra_roots]:
        real = Path(os.path.realpath(root))
        if target == real or _inside(target, real) or _inside(real, target):
            raise RecoveryError("target-live-state", f"{into}: overlaps a live state root {real}")
    if len(str(target / "xdg-config" / "herdr" / "herdr.sock")) > SOCKET_PATH_LIMIT:
        raise RecoveryError("target-invalid", "path too long for a Herdr socket; choose a shorter --into")


def _live_ids(env) -> set[tuple[str, str]]:
    """Native IDs referenced by other saved Herdr sessions on this host (read only)."""
    out = set()
    for root in live_state_roots(env):
        files = [root / "session.json", *(root.glob("sessions/*/session.json") if root.name == "herdr" else ())]
        for file in files:
            with contextlib.suppress(Exception):
                raw, _ = read_stable(file, STATE_MAX_BYTES)
                for ws in json.loads(raw).get("workspaces", []):
                    for tab in ws.get("tabs", []):
                        for pane in tab.get("panes", {}).values():
                            ref = pane.get("agent_session") or {}
                            if ref.get("value"):
                                out.add((ref.get("agent"), ref["value"]))
    return out


def _load_view(bundle, record, backup_root, env, mem_cli, now, fetch=False, generation=None):
    """Unified restore source: ``{state, mapping, origin, bundle_dir, unavailable_reason, ...}``."""
    if bundle:
        _assert_trusted_location(Path(bundle))
        damaged: dict = {}
        doc, digest = verify_bundle(Path(bundle), full=True, damaged=damaged)
        return {"origin": "bundle", "doc": doc, "state": doc["state"], **_usable(doc["mapping"], doc, damaged),
                "bundle_dir": Path(bundle), "reason": None, "generation": doc["generation"],
                "backup_path": str(bundle), "source": f"{doc['producer']['identity']}/{doc['source']['endpoint']}",
                "workflow": _workflow(doc)}
    found = discover(env, mem_cli, backup_root=backup_root, now=now, fetch=fetch)
    wanted = [s for s in found["sources"] if record in (s["source"], s["source"].replace("/", ":"))]
    if not wanted:
        if found["problems"]:
            raise RecoveryError("record-malformed", f"{len(found['problems'])} record(s) failed validation")
        raise _unavailable("record-missing", f"no recovery record for {record!r} in this memory store (has it synced?)")
    by_source, earlier, _ = _source_records(read_records(env, mem_cli)[0])
    doc = by_source[wanted[0]["source"]][0][0]
    kept = earlier.get(wanted[0]["source"], [])
    findings = []
    if generation:
        # An earlier boot's record is what the name is for; several can point at one generation (a save that wrote
        # the layout alone), and then the one with the most conversations is meant.
        named = [old for old in kept if old["generation"] == generation]
        if named:
            doc = max(named, key=_conversations)
        elif doc["generation"] != generation:
            raise _unavailable("record-generation-missing", f"no record of {wanted[0]['source']!r} names {generation!r} "
                               "(`recovery list` shows the ones kept)")
    elif kept and _conversations(best := max(kept, key=_conversations)) > _conversations(doc):
        findings.append({"code": "earlier-boot-has-more-conversations", "detail":
                         f"{best['generation']} holds {_conversations(best)} resumable conversations, the newest record "
                         f"{_conversations(doc)}: `hearting session recovery restore --record {wanted[0]['source']} "
                         f"--generation {best['generation']} --into NEW_ROOT`"})
    bundle_dir, reason, workflow = None, None, {"status": "not-captured", "reason": "bundle-unavailable"}
    held = {"mapping": doc["mapping"], "members": {}, "damaged": []}
    try:
        root, root_note = resolve_backup_root(backup_root, env), None
    except RecoveryError as exc:
        root, root_note = None, exc.code
    state = _pointer_state(root, root_note, doc["pointer"])
    if state["status"] == "bundle-reachable":
        try:
            damaged = {}
            manifest, digest = verify_bundle(root / doc["pointer"]["store"], full=True, damaged=damaged)
            if digest == doc["pointer"]["manifest_sha256"]:
                bundle_dir, workflow = root / doc["pointer"]["store"], _workflow(manifest)
                held = _usable(_join_payloads(doc["mapping"], manifest["mapping"]), manifest, damaged)
            else:
                reason = "bundle-mismatch"
        except RecoveryError as exc:
            reason = exc.code
    else:
        reason = state.get("reason") or state["status"]
    return {"origin": "record", "doc": doc, "state": doc["state"], **held,
            "bundle_dir": bundle_dir, "reason": reason, "generation": doc["generation"],
            "backup_path": str(bundle_dir) if bundle_dir else None, "source": doc["source"], "workflow": workflow,
            "fetch": found.get("fetch"), "findings": findings}


def _usable(mapping: list[dict], manifest: dict, damaged: dict) -> dict:
    """The mapping without the payloads whose files are damaged, the words for those, and the generation's inventory."""
    kept = []
    for entry in mapping:
        if entry.get("payload") and entry["payload"]["member"] in damaged:
            entry = {**entry, "status": "mapping-only", "reason": "payload-damaged"}
            entry.pop("payload")
        kept.append(entry)
    return {"mapping": kept, "damaged": _said_damaged(mapping, damaged), "members": {m["path"]: m for m in manifest["members"]}}


def _join_payloads(record_mapping: list[dict], bundle_mapping: list[dict]) -> list[dict]:
    """The record's layout and mapping are the truth for panes; a conversation is attached only where the (newer or
    older) full generation holds a verified payload for the very same runtime and native ID. A pane the
    generation lacks keeps its mapping and simply has no conversation: it never invalidates the layout."""
    held = {(e["runtime"], e["native_id"]): e for e in bundle_mapping if e["status"] == "resume-eligible" and e.get("payload")}
    out = []
    for entry in record_mapping:
        known = held.get((entry["runtime"], entry["native_id"]))
        if known:
            out.append({**entry, "status": "resume-eligible", "payload": known["payload"]})
            out[-1].pop("reason", None)
        else:
            out.append({**entry, "status": entry["status"] if entry["status"] != "resume-eligible" else "mapping-only",
                        "reason": entry.get("reason") or "payload-not-captured"})
            out[-1].pop("payload", None)
    return out


def restore(*, into, bundle=None, record=None, apply=False, enable_native_resume=False, source_fenced=False,
            backup_root=None, env=None, now=None, mem_cli=None, fetch=False, generation=None) -> dict:
    env = dict(os.environ if env is None else env)
    if bool(bundle) == bool(record):
        raise RecoveryError("usage", "pass exactly one of --bundle or --record", exit_code=64)
    if generation and not record:
        raise RecoveryError("usage", "--generation picks a record of --record", exit_code=64)
    if enable_native_resume != source_fenced:
        raise RecoveryError("usage", "--enable-native-resume and --source-fenced go together: the first turns on "
                            "Herdr's native resume, the second says the source host is stopped, so all that ran there "
                            "counts as ended",
                            exit_code=64)
    if enable_native_resume and not apply:
        raise RecoveryError("usage", "--enable-native-resume only applies with --apply", exit_code=64)
    view = _load_view(bundle, record, backup_root, env, mem_cli, now, fetch=fetch, generation=generation)
    into = Path(into)
    extra = ([Path(view["backup_path"])] if view["backup_path"] else []) + [*native_roots(env).values(), state_root(env)]
    _guard_target(into, env, extra)
    plan = _plan(view, env, enable_native_resume)
    plan["findings"] += view.get("findings", [])
    result = {"status": "dry-run" if not apply else "staged", "exit": 0, "origin": view["origin"],
              "source": view["source"], "generation": view["generation"], "backup_path": view["backup_path"],
              "runtime_path": str(into), "native_resume": bool(enable_native_resume), "panes": plan["panes"],
              "findings": plan["findings"], "layout": summarize({"state": view["state"], "mapping": view["mapping"]}),
              "attach": str(into / "attach.sh"), "conversation_reason": view["reason"], "workflow_state": view["workflow"],
              "fetch": view.get("fetch") or {"status": "fetch-skipped"}}
    if not apply:
        return result
    _stage(into, view, plan, env, enable_native_resume, result)
    return result


def _plan(view, env, enable) -> dict:
    live = _live_ids(env)
    roots = native_roots(env)
    panes, findings = [], _compat(view["state"], view["mapping"], env, view["workflow"])
    for e in view["mapping"]:
        item = {"pane": f"{e['workspace']}/{e['tab']}/{e['pane']}", "runtime": e["runtime"], "native_id": e["native_id"],
                "status": e["status"], "payload": "none", "reopen": None}
        if e["native_id"] is None:
            item["payload"] = f"mapping-invalid:{e.get('reason')}"
        elif e["status"] == "resume-eligible" and view["bundle_dir"] is not None:
            item["payload"] = "ready"
            rel = e["payload"]["relpath"]
            dest = (roots[e["runtime"]] / rel) if e["runtime"] in roots else None
            if dest is not None and os.path.lexists(dest):
                same = (not os.path.islink(dest) and dest.is_file()
                        and _file_sha(dest) == e["payload"]["sha256"])
                item["payload"] = "present" if same else "conflict"
                if not same:
                    findings.append({"code": "conversation-conflict", "detail": item["pane"]})
        else:
            item["payload"] = "conversation-unavailable"
            item["detail"] = view["reason"] if e["status"] == "resume-eligible" else e.get("reason")
        if (e["runtime"], e["native_id"]) in live:
            item["payload"] = "native-id-in-live-session" if item["payload"] in ("ready", "present") else item["payload"]
            findings.append({"code": "native-id-in-live-session", "detail": item["pane"]})
        if e["native_id"]:
            item["reopen"] = {"claude": f"claude --resume {e['native_id']}", "codex": f"codex resume {e['native_id']}",
                              "opencode": f"opencode -s {e['native_id']}"}.get(e["runtime"])
        panes.append(item)
    findings += [{"code": "conversation-damaged", "detail": said} for said in view["damaged"]]
    if view["origin"] == "record" and view["bundle_dir"] is None:
        findings.append({"code": "conversation-unavailable", "detail": view["reason"] or "bundle not reachable"})
    return {"panes": panes, "findings": findings}


def _stage(into: Path, view, plan, env, enable, result) -> None:
    ok_panes = {p["pane"] for p in plan["panes"] if p["payload"] in ("ready", "present")}
    work = into.with_name(f".{into.name}.partial-{secrets.token_hex(4)}")
    os.mkdir(work, 0o700)
    try:
        cfg = work / "xdg-config"
        os.mkdir(cfg, 0o700)
        _link_siblings(cfg, env)
        herd = cfg / "herdr"
        os.mkdir(herd, 0o700)
        _write_private(herd / "config.toml", (
            "# Generated by `hearting session recovery restore`; the source config is never copied.\n"
            "[session]\n"
            f"resume_agents_on_restore = {'true' if enable else 'false'}\n").encode())
        mapping = [dict(e) for e in view["mapping"]]

        def with_ref(entry):
            where = f"{entry['workspace']}/{entry['tab']}/{entry['pane']}"
            return where in ok_panes if enable else True

        rendered = render_session(view["state"], mapping, with_refs=with_ref)
        _write_private(herd / "session.json", json.dumps(rendered, indent=2).encode() + b"\n")
        staged = []
        if view["bundle_dir"] is not None:
            for e in mapping:
                p = e.get("payload")
                if e["status"] != "resume-eligible" or not p:
                    continue
                dest = work / "native" / e["runtime"] / p["relpath"]
                dest.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                with open(dest, "xb") as out:
                    os.chmod(dest, 0o600)
                    for item in _payload_files(view["members"], p):
                        with open(view["bundle_dir"] / item["path"], "rb") as part:
                            shutil.copyfileobj(part, out, 1 << 20)
                if _file_sha(dest) != p["sha256"]:
                    raise RecoveryError("restore-self-check-failed", "staged payload digest differs")
                staged.append({"entry": e, "path": dest})
        installed = _install(staged, view["state"], env) if enable else []
        # Self-check: the staged file reads back as the same layout and mapping.
        back = json.loads((herd / "session.json").read_text())
        state2, map2, _ = normalize_state(back)
        if state2 != view["state"] or {(m["workspace"], m["tab"], m["pane"], m["runtime"], m["native_id"]) for m in map2} \
                != {(m["workspace"], m["tab"], m["pane"], m["runtime"], m["native_id"]) for m in mapping
                    if m["native_id"] is not None and m["runtime"] in RUNTIMES and with_ref(m)}:
            raise RecoveryError("restore-self-check-failed", "staged layout does not match the source")
        final = into
        carried = view["workflow"]["status"] == "captured"
        if carried:
            _stage_state(view["bundle_dir"], work, env, fenced=enable)
        script = ("#!/bin/sh\n# Generated by `hearting session recovery restore`. Starts an isolated Herdr for the recovered\n"
                  "# layout; live sessions and their state files are never touched.\n"
                  "for v in $(env | sed -n 's/^\\(HERDR_[A-Za-z0-9_]*\\)=.*/\\1/p'); do unset \"$v\"; done\n"
                  f"XDG_CONFIG_HOME={shlex.quote(str(final / 'xdg-config'))}\nexport XDG_CONFIG_HOME\n"
                  + (f"unset HARNESS_STATE_ROOT AGENT_DISPATCH_JOBS\nXDG_STATE_HOME={shlex.quote(str(final / 'xdg-state'))}\n"
                     "export XDG_STATE_HOME\n" if carried else "") + "exec herdr \"$@\"\n")
        _write_private(work / "attach.sh", script.encode())
        os.chmod(work / "attach.sh", 0o700)
        summary = {"schema": "hearting.herdr-recovery-restore/v1", "source": view["source"],
                   "generation": view["generation"], "origin": view["origin"], "native_resume": bool(enable),
                   "panes": plan["panes"], "findings": plan["findings"], "installed": installed,
                   "workflow_state": view["workflow"]}
        _write_private(work / "RESTORE.json", json.dumps(summary, indent=2).encode() + b"\n")
        # destructive-ok: reason=publish the finished isolated restore directory; boundary=this call's own private `work` directory renamed to the new `into` path, which was checked not to exist beforehand
        os.rename(work, final)
        result["installed"] = installed
    except BaseException:
        # destructive-ok: reason=discard this call's incomplete isolated restore directory; boundary=the single private `work` directory this call created beside `into`
        shutil.rmtree(work, ignore_errors=True)
        raise


def _stage_state(bundle: Path, work: Path, env, *, fenced: bool) -> None:
    """The dispatch state below the new root: `attach.sh` points Hearting there, the live state root is not touched.
    Every other state entry of this host stays visible through links, as with the config directory.

    `recovered-from.json` names the source registry and host. With `--source-fenced` it also says that host is
    stopped, which is what lets `start` replace an owner that was running there."""
    live, home = state_root(env), work / "xdg-state"
    root = home / "hearting"
    root.mkdir(parents=True, mode=0o700)
    _link_entries(Path(env.get("XDG_STATE_HOME") or Path(env.get("HOME") or Path.home()) / ".local" / "state"), home, {"hearting"})
    _link_entries(live, root, set(STATE_TREES))
    index = _unpack_state(bundle, root)
    source = {"jobs": index["jobs"], "boot_host": index["boot_host"], "boots": index["boots"], "fenced": bool(fenced)}
    _write_private(root / "dispatch" / _utility("dispatch_contract_roots").RECOVERED_FILENAME,
                   canonical({"sources": [*index["earlier"], source]}) + b"\n")


def _link_siblings(cfg: Path, env) -> None:
    """Keep every other XDG config entry visible through symlinks so panes see their normal config."""
    _link_entries(Path(env.get("XDG_CONFIG_HOME") or Path(env.get("HOME") or Path.home()) / ".config"), cfg, {"herdr"})


def _link_entries(real: Path, into: Path, skip: set) -> None:
    with contextlib.suppress(OSError):
        for entry in os.scandir(real):
            if entry.name not in skip:
                os.symlink(entry.path, into / entry.name)


def _install(staged, state, env) -> list[dict]:
    """Exclusive-create staged payloads in the normal native homes; never overwrite."""
    roots, out = native_roots(env), []
    cwds = {(ws["id"], ti, key): pane["cwd"] for ws in state["workspaces"] for ti, tab in enumerate(ws["tabs"])
            for key, pane in tab["panes"].items()}
    for item in staged:
        e, path = item["entry"], item["path"]
        where = f"{e['workspace']}/{e['tab']}/{e['pane']}"
        if e["runtime"] == "opencode":
            binary = shutil.which("opencode", path=env.get("PATH"))
            if not binary:
                out.append({"pane": where, "status": "runtime-missing"})
                continue
            cwd = cwds[(e["workspace"], e["tab"], e["pane"])]      # v2 binds the imported session to a directory
            command = _opencode_command(binary, env, "import", *(["--directory", cwd] if os.path.isdir(cwd) else []))
            done = subprocess.run([*command, str(path)], capture_output=True, timeout=120, env=dict(env),
                                  stdin=subprocess.DEVNULL, cwd=tempfile.gettempdir())
            out.append({"pane": where, "status": "imported" if done.returncode == 0 else "import-failed"})
            continue
        dest = roots[e["runtime"]] / e["payload"]["relpath"]
        if os.path.lexists(dest):
            same = (not os.path.islink(dest) and dest.is_file() and _file_sha(dest) == e["payload"]["sha256"])
            out.append({"pane": where, "status": "present" if same else "conflict"})
            continue
        dest.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd = os.open(dest, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "wb") as handle, open(path, "rb") as src:
            shutil.copyfileobj(src, handle)
        out.append({"pane": where, "status": "installed"})
    return out


# ---------------------------------------------------------------- CLI

def add_parsers(session_sub, parser_class) -> None:
    rec = session_sub.add_parser("recovery", help="Snapshot, check, list and restore Herdr workspaces and conversations")
    sub = rec.add_subparsers(dest="recovery_command", required=True, parser_class=parser_class)
    p = sub.add_parser("snapshot", help="Save the Herdr layout and native conversations (restricted store)")
    p.add_argument("--session", help="Herdr session name (default: the default session)")
    group = p.add_mutually_exclusive_group()
    group.add_argument("--source-root", help="Herdr config directory holding session.json (named sessions under sessions/NAME)")
    group.add_argument("--session-json", help="Explicit path of the saved session.json to read")
    p.add_argument("--backup-root", help="Restricted backup root (default: HEARTING_RECOVERY_BACKUP_ROOT)")
    p.add_argument("--keep-recent", type=int, help="Keep the newest N verified generations")
    p.add_argument("--keep-daily", type=int, help="Also keep the newest verified generation of the last D days")
    p.add_argument("--publish-record", action="store_true", help="Publish the portable record through the memory exchange")
    p.add_argument("--layout-only", action="store_true", help="Skip conversation payloads")
    p.add_argument("--cadence", action="store_true",
                   help="Scheduler tick: write nothing when unchanged, coalesce bursts, take a full generation on its own interval")
    p.add_argument("--force", action="store_true", help="With --cadence: write now, ignoring unchanged/coalescing")
    p.add_argument("--coalesce-seconds", type=int, help=f"Settle time for a changed layout (HEARTING_RECOVERY_COALESCE_SECONDS, default {DEFAULT_COALESCE_SECONDS})")
    p.add_argument("--max-defer-seconds", type=int, help=f"Longest a burst may delay a write (HEARTING_RECOVERY_MAX_DEFER_SECONDS, default {DEFAULT_MAX_DEFER_SECONDS})")
    p.add_argument("--transcript-interval-minutes", type=int,
                   help=f"Full generation interval (HEARTING_RECOVERY_TRANSCRIPT_INTERVAL_MINUTES, default {DEFAULT_TRANSCRIPT_INTERVAL_MINUTES})")
    p.add_argument("--json", action="store_true")
    p = sub.add_parser("check", help="Verify a generation (or the newest one) and the compatibility of this host")
    group = p.add_mutually_exclusive_group(required=True)
    group.add_argument("--bundle", help="Generation directory in the restricted store; every file is read back")
    group.add_argument("--latest", action="store_true",
                       help="Newest generation of this host and endpoint; manifest and file sizes only, for a schedule")
    p.add_argument("--session", help="Herdr session name for --latest")
    p.add_argument("--backup-root")
    p.add_argument("--max-age-minutes", type=int, default=DEFAULT_MAX_AGE_MINUTES)
    p.add_argument("--require-complete", action="store_true", help="Also fail when a conversation was not captured")
    p.add_argument("--json", action="store_true")
    p = sub.add_parser("list", help="List recovery records that reached this store through the memory exchange")
    p.add_argument("--max-age-minutes", type=int, default=DEFAULT_MAX_AGE_MINUTES)
    p.add_argument("--backup-root")
    p.add_argument("--fetch", action=argparse.BooleanOptionalAction, default=True,
                   help="Fetch recent remote memory state through `mem sync` first (default on; --no-fetch uses the local store as is)")
    p.add_argument("--json", action="store_true")
    p = sub.add_parser("restore", help="Dry-run (default) or stage a recovered layout in a new isolated root")
    group = p.add_mutually_exclusive_group(required=True)
    group.add_argument("--bundle", help="Generation directory in the restricted store")
    group.add_argument("--record", help="Source from `recovery list` (identity/endpoint)")
    p.add_argument("--generation", help="With --record: restore an earlier boot's record, by the generation name "
                                        "`recovery list` shows (default: the newest record)")
    p.add_argument("--into", required=True, help="New root to build; it must not exist")
    p.add_argument("--backup-root")
    p.add_argument("--fetch", action=argparse.BooleanOptionalAction, default=True,
                   help="With --record: fetch recent remote memory state through `mem sync` first (default on)")
    p.add_argument("--apply", action="store_true", help="Build the isolated root (default is a dry run)")
    p.add_argument("--enable-native-resume", action="store_true",
                   help="Turn on Herdr native resume in the isolated config and install payloads (needs --source-fenced)")
    p.add_argument("--source-fenced", action="store_true",
                   help="Say that the source host is stopped, not only its Herdr: everything that was running there on "
                        "its boots up to this generation counts as ended, and `start` replaces those owners")
    p.add_argument("--json", action="store_true")


def _layout_only_agents(args, env, *, name=False) -> dict | None:
    """Running agent panes that Herdr holds no conversation id for: a save keeps only their place.

    A save (``name``) first names the Claude windows among them whose own record proves the conversation.

    The server that owns the saved state answers for itself. None when it did not answer, when every
    agent pane has its id, or when the source is not this host's live Herdr."""
    live = _live_source(resolve_source(args.session, getattr(args, "source_root", None),
                                       getattr(args, "session_json", None), env), args.session, env)
    if live is None:
        return None
    _utilities_path()
    import herdr_observation
    sock = live["socket_path"] or str(Path(live["session_dir"]) / "herdr.sock")
    server = herdr_observation.server_version(sock, timeout=2)
    panes = [p for p in (server and herdr_observation.server_panes(sock, timeout=2)) or () if p.get("agent")]
    unnamed = [p for p in panes if not p.get("agent_session")]
    if name and any(p["agent"] == "claude" for p in unnamed):
        sys.path.append(str(Path(__file__).resolve().parents[1]))
        from fleet.herdr_projection import report_unnamed_claude
        unnamed = [p for p in unnamed if p["agent"] != "claude" or not report_unnamed_claude(p["pane_id"], sock)]
    without = [f"{p['pane_id']} {p['agent']}" for p in unnamed]
    if not without:
        return None
    return {"panes": without, "agent_panes": len(panes), "herdr_version": server.version, "herdr_protocol": server.protocol,
            "registration_supported": server.protocol >= herdr_observation.PANE_PROCESS_PROTOCOL}


def run(args) -> dict:
    cmd = args.recovery_command
    operation = f"session recovery {cmd}"
    env = dict(os.environ)
    noticed = cmd == "snapshot" or cmd == "check" and args.latest
    layout_only = None
    if noticed:       # before a save, so that what it names can be saved; only a notice, so it fails no command
        with contextlib.suppress(Exception):
            layout_only = _layout_only_agents(args, env, name=cmd == "snapshot")
    try:
        if cmd == "snapshot":
            result = snapshot(session=args.session, source_root=args.source_root, session_json=args.session_json,
                              backup_root=args.backup_root, keep_recent=args.keep_recent, keep_daily=args.keep_daily,
                              publish_record=args.publish_record, layout_only=args.layout_only, env=env,
                              cadence=args.cadence, force=args.force, coalesce_seconds=args.coalesce_seconds,
                              max_defer_seconds=args.max_defer_seconds,
                              transcript_interval_minutes=args.transcript_interval_minutes)
        elif cmd == "check":
            result = (check_bundle(args.bundle, env, require_complete=args.require_complete) if args.bundle else
                      check_latest(session=args.session, backup_root=args.backup_root,
                                   max_age_minutes=args.max_age_minutes, require_complete=args.require_complete, env=env))
        elif cmd == "list":
            result = discover(env, backup_root=args.backup_root, max_age_minutes=args.max_age_minutes, fetch=args.fetch)
            result.update(status="ok", exit=0 if result["sources"] else UNAVAILABLE if not result["problems"] else 1)
            if not result["sources"]:
                result["status"] = "no-records"
        else:
            result = restore(into=args.into, bundle=args.bundle, record=args.record, apply=args.apply,
                             enable_native_resume=args.enable_native_resume, source_fenced=args.source_fenced,
                             backup_root=args.backup_root, env=env, fetch=bool(args.record) and args.fetch,
                             generation=args.generation)
        if noticed:
            result["layout_only_agents"] = layout_only
    except RecoveryError as exc:
        result = {"status": exc.code, "exit": exc.exit_code, "detail": exc.detail}
    result["operation"] = operation
    result["checks"] = [{"id": f"recovery-{cmd}", "ok": result["exit"] == 0, "detail": result["status"]}]
    result["drift"] = []
    result["lines"] = render_lines(cmd, result)
    return result


def render_lines(cmd: str, r: dict) -> list[str]:
    lines = [f"recovery {cmd}: {r['status']}" + (f" — {r['detail']}" if r.get("detail") else "")]
    if r.get("backup_path"):
        lines.append(f"  backup_path:  {r['backup_path']}")
    if r.get("runtime_path"):
        lines.append(f"  runtime_path: {r['runtime_path']}")
    if cmd == "list":
        lines.append(f"  fetch: {_fetch_line(r.get('fetch'))}")
        for s in r.get("sources", []):
            lines.append(f"  {s['source']}  captured {s['captured_at']} (saved_age {s['saved_age_minutes']} min"
                         f"{', STALE' if s['stale'] else ''}); panes with conversations "
                         f"{s['summary']['resume_eligible']}/{s['summary']['agent_panes']}; "
                         f"store {s['pointer']['status']}{' (conflicting records)' if s['conflict'] else ''}")
            lines.append(f"    transcript_saved_age {s['transcript_saved_age_minutes']} min; {_remote_line(s['remote'])}")
            for old in s.get("earlier", []):
                lines.append(f"    earlier boot: {old['generation']}  captured {old['captured_at']}; panes {old['panes']}, "
                             f"with conversations {old['resume_eligible']}/{old['agent_panes']}; "
                             f"store {old['pointer']['status']}")
        for p in r.get("problems", []):
            lines.append(f"  record {p['id']}: {p['status']} {p['detail']}")
        if r.get("last_sync_applied_at"):
            lines.append(f"  this store last folded an exchange operation at {r['last_sync_applied_at']}")
        return lines
    if r.get("summary"):
        s = r["summary"]
        lines.append(f"  workspaces {s['workspaces']} tabs {s['tabs']} panes {s['panes']}; agent panes {s['agent_panes']}: "
                     f"resume-eligible {s['resume_eligible']}, mapping-only {s['mapping_only']}, invalid {s['mapping_invalid']}")
    if r.get("layout_only_agents"):
        with contextlib.suppress(Exception):       # a missing message catalog never turns a finished save into an error
            lines.append(f"  {_layout_only_line(r['layout_only_agents'])}")
    if r.get("layout") and not r.get("summary"):
        s = r["layout"]
        lines.append(f"  workspaces {s['workspaces']} tabs {s['tabs']} panes {s['panes']}; agent panes {s['agent_panes']}")
    for o in r.get("omissions", []):
        lines.append(f"  omitted pane {o['pane']}: {o['reason']}")
    for p in r.get("panes", []):
        if p["native_id"] or p["status"] != "mapping-only":
            lines.append(f"  pane {p['pane']} {p['runtime']} {p['native_id'] or '-'}: {p['payload']}"
                         + (f"  reopen: {p['reopen']}" if p.get("reopen") else ""))
    for f in r.get("findings", []):
        lines.append(f"  {f['code']}: {f['detail']}")
    if (r.get("workflow_state") or {}).get("status") == "captured":
        w = r["workflow_state"]
        lines.append(f"  dispatch state: {w['files']} files, {w['bytes'] / 1e6:.0f} MB (registry {w['jobs']})"
                     + (f"; {w['written_bytes'] / 1e6:.0f} MB new or changed" if cmd == "snapshot" else ""))
    if cmd == "restore" and r["status"] in ("dry-run", "staged"):
        if r["status"] == "dry-run":
            lines.append("  dry run: nothing was written; add --apply to build the isolated root")
        else:
            lines.append(f"  attach: {r['attach']}   (rollback: stop that Herdr, then remove {r['runtime_path']})")
            if r["workflow_state"]["status"] == "captured":
                lines.append("  routes: sessions opened there use the restored registry; `start` continues each route"
                             if r["native_resume"] else
                             "  routes: the restored registry is there to read; `start` replaces an owner that was running on "
                             "the source only after a restore with --enable-native-resume --source-fenced")
    if r.get("ages"):
        a = r["ages"]
        lines.append(f"  saved_age {a.get('saved_age_minutes')} min; transcript_saved_age {a.get('transcript_saved_age_minutes')} min"
                     f"; last_tick_age {a.get('last_tick_age_minutes')} min")
    if r.get("remote"):
        lines.append(f"  {_remote_line(r['remote'])}")
    if cmd == "restore" and r.get("fetch"):
        lines.append(f"  fetch: {_fetch_line(r['fetch'])}")
    if r.get("record"):
        lines.append(f"  record: {r['record']['status']} {r['record'].get('detail', '')}".rstrip())
        if r["record"].get("remote"):
            lines.append(f"  {_remote_line(r['record']['remote'])}")
    if r.get("checked"):
        lines.append(f"  checked: {r['checked']}")
    if r.get("pruned"):
        lines.append(f"  pruned {len(r['pruned'])} older generation(s)")
    return lines


def _layout_only_line(found: dict) -> str:
    catalog = str(Path(__file__).resolve().parents[1] / "i18n")
    if catalog not in sys.path:
        sys.path.insert(0, catalog)
    import ui_text
    t, panes = ui_text.translator(), found["panes"]
    more = t("recovery.layout_only.more", count=len(panes) - 6) if len(panes) > 6 else ""
    why = t("recovery.layout_only.registers_later" if found["registration_supported"] else "recovery.layout_only.unsupported")
    return t("recovery.layout_only", count=len(panes), total=found["agent_panes"], panes=", ".join(panes[:6]) + more,
             version=found["herdr_version"], why=why)


def _remote_line(remote: dict) -> str:
    age = remote.get("remote_confirmed_age_minutes")
    detail = f" ({remote['reason']})" if remote.get("reason") else ""
    return f"remote: {remote['status']}{detail}" + (f", remote_confirmed_age {age} min" if age is not None else "")


def _fetch_line(fetch: dict | None) -> str:
    fetch = fetch or {"status": "fetch-skipped"}
    extra = f" ({fetch['reason']}; using local state)" if fetch.get("fallback") else ""
    if fetch.get("warning"):
        extra += f" (memory sync: {fetch['warning']})"
    return fetch["status"] + extra
