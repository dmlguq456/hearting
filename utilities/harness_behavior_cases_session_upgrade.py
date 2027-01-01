#!/usr/bin/env python3
"""Live session-upgrade scenarios for ``harness_behavior_scenarios.py``.

A session that is already open should move to a newly installed Hearting without
the window being closed (the session shell's host hands over to a new host while
the native process keeps its PID), and a session reopened with the same id should
take its open routes back by itself.  These scenarios measure that on the real
Claude, Codex and OpenCode TUIs in the base harness's throwaway HOME, loopback
model and private tmux server.  Nothing here touches the operator's HOME.

``session-upgrade``            idle session; install release B; same native PID, new host
``session-upgrade-scrollback`` the same with 3 screens of output; L1/L3 digests before/after
``session-upgrade-draft``      a draft is in the composer: the switch waits, then happens
``session-upgrade-old-draft``  a draft no key has touched for long: the switch happens, the draft goes on
``session-upgrade-compacted``  the person's /compact ended and nothing was said since: the switch happens
``session-upgrade-turn``       a turn is running: the switch waits, then happens
``session-upgrade-question``   the question the session asked is open in its answer popup (``not-produced`` if it never opens)
``session-upgrade-page``       a popup the panel opens to be read (SAID) is open (``not-produced`` if it never opens)
``session-upgrade-delivery``   a peer delivery is in flight (``not-produced`` without a reference)
``session-upgrade-fail``       the successor throws: the old host stays, nothing is lost
``session-upgrade-fail-old``   the old host fails after its seed: it relays alone, the successor is dropped
``route-resume``               reopen the same sid: of three solo routes (never started / owner running /
                               owner ended) only the running one starts; a waiting notice arrives

The real TUIs run only under ``autopilot-lab:host-run``; ``harness_behavior_cases_session_upgrade.test.py``
checks the registration, argv, digest and table pieces offline.

    python3 utilities/harness_behavior_scenarios.py --scenario session-upgrade,route-resume \
        --harness claude,codex,opencode --output-dir DIR
    python3 utilities/harness_behavior_cases_session_upgrade.py --table DIR/results.json

Synthetic data stays under the fixture root.  ``not-produced`` cells are covered by the
synthetic tests only and are never counted as a live pass.
"""
from __future__ import annotations

import argparse
import collections
import contextlib
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys
import threading
import time
import unicodedata

sys.path.insert(0, str(Path(__file__).resolve().parent))
from harness_behavior_scenarios import (ANSI_RE, Reply, Scenario,  # noqa: E402
                                        enable_session_shell, wait_for)
from harness_behavior_cases_b import (OPTION_A, fixture_python,  # noqa: E402
                                      native_question, send_peer, session_id)
from harness_behavior_cases_context_rearm import _is_compaction, summary_reply  # noqa: E402
from harness_behavior_cases_d import NOTICE_CODE  # noqa: E402

KEY_TEXT = "SCENARIO-UPGRADE-KEY"
SWITCH_WAIT = 30          # seconds the new host may take to appear
DEFER_WAIT = 12           # seconds a held state is watched for a (wrong) switch
MARKER_FILE = "upgrade-fixture-release.txt"
FAIL_ENV = "HEARTING_UPGRADE_FIXTURE_FAIL"
FAIL_LINE = ("if(process.env.%s==='1'&&Number(process.env.HEARTING_SHELL_GENERATION||0)>0)"
             "throw new Error('fixture: successor refuses');\n" % FAIL_ENV)
# The old host (generation 0) loses its display just after its seed went out (review F1).
FAIL_OLD_ENV = "HEARTING_UPGRADE_FIXTURE_FAIL_OLD"
FAIL_OLD_LINE = ("if(process.env.%s==='1'&&Number(process.env.HEARTING_SHELL_GENERATION||0)===0){"
                 "const f=require('node:fs'),r=f.renameSync;f.renameSync=function(a,b){const v=r.call(this,a,b);"
                 "if(/succession-\\d+\\.json$/.test(String(b)))setImmediate(()=>{throw new Error('fixture: old host "
                 "fails after its seed');});return v;};}\n" % FAIL_OLD_ENV)
NOT_PRODUCED = "not-produced"
# What a successor that throws at load writes with node's own error printer.
LOAD_ERROR_MARKS = ("Module._load", "Node.js v", "successor refuses")

# Lines that change with time, not with the session: spinners, clocks, elapsed counters.
VOLATILE = (
    re.compile(r"[⠀-⣿✻✶✳✢✽·●◐◓◑◒]\s*\S.*(?:\d+s\b|esc to interrupt|interrupt)", re.I),
    re.compile(r"\b\d{1,2}:\d{2}(?::\d{2})?\b"),
    re.compile(r"\(\s*\d+(?:\.\d+)?\s*[smh]\b"),
    re.compile(r"\b\d+(?:\.\d+)?s\s*[·•|]"),
    re.compile(r"\b\d+m \d+s\b|\(\d+s\)|·\s*\d+s\s*$"),
    re.compile(r"ctrl\+b to run in background"),
)
# Animation glyphs: a braille spinner frame, and the moving block of OpenCode's progress bar
# (``■⬝⬝``). Each frame is the same cell to the comparison; the row's text still compares.
ANIMATION = (re.compile(r"[⠀-⣿]"), re.compile(r"[■⬝]"))
ANIMATION_CELL = ("⠿", "⬝")
# The one-line note the host paints while a new release waits for a safe moment (with why it waits), and the
# one it paints after a switch without scrollback.  A held state is expected to show it, so
# the "nothing else changed" comparison drops it (and counts that it was there).
WAIT_NOTE = (re.compile(r"New release waiting(?:: [\w ?]+)?|새 판 대기(?:: [\w ?]+)?|새 판 기다"),)
# The host's own words at the right end of the window's last line, where the note takes their place.
HOST_WORDS = (*WAIT_NOTE, re.compile(r"(?<= )hearting(?: v\d\S*)?$"))
VOLATILE_RULE = ("drop rows with a spinner glyph plus an elapsed/interrupt hint, a clock "
                 "(h:mm[:ss]), '(12s' or '(1m 5s)' elapsed, '12s ·', or a background-run hint; trailing "
                 "blanks and ANSI are removed; a held turn also drops Claude's spinner-verb and tip rows and blank rows; braille spinner frames and ■/⬝ progress cells count as one cell each")


# --------------------------------------------------------------------------
# Pure helpers (offline-testable)
# --------------------------------------------------------------------------

def _cells(char: str) -> int:
    return 0 if unicodedata.combining(char) else 2 if unicodedata.east_asian_width(char) in "WF" else 1


def _border(row: str) -> int | None:
    """The cell of the last left border (``│┌└``) of a row that ends in the panel's right one, else None."""
    end = row.rstrip()
    if not end or end[-1] not in "│┐┘":
        return None
    cut = max(end[:-1].rfind(char) for char in "│┌└")
    return None if cut < 0 else sum(map(_cells, end[:cut]))


def panel_column(rows) -> int | None:
    """The cell the host's right-hand panel starts at: the left border most of its rows share.

    One row alone may hold more of them (the tab row's ``Work │ Talk │ Records``)."""
    found = collections.Counter(at for at in map(_border, rows) if at is not None)
    return found.most_common(1)[0][0] if found else None


def _split(row: str, column: int | None = None) -> tuple[str, str]:
    """(native part, panel part) of a row; the panel starts at ``column`` (the row's own last left border when None)."""
    own = _border(row)
    if own is None:
        return row.rstrip(), ""
    column, at = own if column is None or column > own else column, 0
    for index, char in enumerate(row):
        if at >= column:
            return row[:index].rstrip(), row[index:].rstrip()
        at += _cells(char)
    return row.rstrip(), ""


def native_part(row: str, column: int | None = None) -> str:
    """The row without the host's right-hand panel."""
    return _split(row, column)[0]


# The panel's gauges, and its section of the machine's own (its title and its cards), which stands only once the
# machine was read, some seconds after the window: neither says anything of the session or of who draws the panel.
GAUGE = re.compile(r"\d+%")
MACHINE = re.compile(r"\bRESOURCES\b|\d+(?:\.\d+)?/\d+(?:\.\d+)?[MGT]\b")


def panel_rows(text: str) -> list[str]:
    """What the host's own panel says, row by row: its words, without its clock rows, the machine's section, and the
    empty rows and rules that make room for it."""
    lines = [ANSI_RE.sub("", line) for line in (text or "").splitlines()]
    column = panel_column(lines)
    rows = []
    for row in (_split(line, column)[1] for line in lines):
        for rule, cell in zip(ANIMATION, ANIMATION_CELL):
            row = rule.sub(cell, row)
        rows.append(re.sub(r" {2,}", " ", GAUGE.sub("#", row)).rstrip())
    return [row for row in kept_rows(rows) if re.search(r"\w", row) and not MACHINE.search(row)]


def panel_digest(text: str) -> dict:
    """The panel's words and where it starts.  A new host draws them anew, so they are compared beside the native part."""
    kept = panel_rows(text)
    return {"sha": hashlib.sha256("\n".join(kept).encode("utf-8")).hexdigest()[:16], "rows": len(kept),
            "column": panel_column([ANSI_RE.sub("", line) for line in (text or "").splitlines()])}


def screen_rows(text: str, blank=(), native=False) -> list[str]:
    """Screen rows without ANSI; ``blank`` patterns are cut out of a row and the gap closed.

    ``native`` keeps only what the native program paints, left of the host's own panel.
    """
    rows = []
    lines = [ANSI_RE.sub("", line) for line in (text or "").splitlines()]
    column = panel_column(lines) if native else None
    for row in lines:
        for rule, cell in zip(ANIMATION, ANIMATION_CELL):
            row = rule.sub(cell, row)
        if native:
            row = native_part(row, column)
        if blank:
            for rule in blank:
                row = rule.sub("", row)
            row = re.sub(r" {2,}", " ", row)
        rows.append(row.rstrip())
    return rows


def kept_rows(rows: list[str], volatile=VOLATILE) -> list[str]:
    return [row for row in rows if not any(rule.search(row) for rule in volatile)]


# A running turn paints rows that come and go with time alone: Claude's spinner verb row and its
# tip row (which also shifts the rows below by one). Held-state comparisons drop them and the
# blank rows, so only what the turn did not paint has to be the same.
RUNNING_ROWS = (
    re.compile(r"^\s*[✶✻✳✢✽·*●]\s+\S+…"),
    re.compile(r"\bTip:"),
)


def screen_digest(text: str, volatile=VOLATILE, blank=(), native=False, running=False) -> dict:
    """A digest of the screen text without the rows that change with time alone.

    ``blank`` patterns (the "new release waiting" note) are cut out of their row instead of
    dropping it, so a row that also carries panel text still compares.
    """
    rows = screen_rows(text, blank, native)
    while rows and not rows[-1]:
        rows.pop()
    kept = kept_rows(rows, volatile)
    if running:
        kept = [row for row in kept_rows(kept, RUNNING_ROWS) if row.strip()]
    body = "\n".join(kept)
    return {"sha": hashlib.sha256(body.encode("utf-8")).hexdigest()[:16], "rows": len(kept),
            "dropped": len(rows) - len(kept)}


def row_diff(before: list[str], after: list[str], limit: int = 8) -> list[str]:
    """The first rows that differ between two screens, for a failure row."""
    found = []
    for index in range(max(len(before), len(after))):
        one = before[index] if index < len(before) else ""
        two = after[index] if index < len(after) else ""
        if one != two:
            found.append(f"{index}: {one.strip()[:90]!r} -> {two.strip()[:90]!r}")
            if len(found) >= limit:
                break
    return found


def runtime_home(harness: str, env: dict) -> Path:
    """Where the install puts the ``hearting`` link for ``harness`` (fixture env)."""
    if harness == "claude":
        return Path(env["CLAUDE_CONFIG_DIR"])
    if harness == "codex":
        return Path(env["CODEX_HOME"])
    return Path(env["XDG_CONFIG_HOME"]) / "opencode"


def link_entry(harness: str, env: dict) -> Path:
    """The session shell entry reached through the install link, so the host path is the link."""
    return runtime_home(harness, env) / "hearting" / "utilities" / "session-shell" / "entry.py"


def upgrade_argv(harness: str, native: list[str], entry: Path) -> list[str]:
    return [sys.executable, str(entry), harness, *native]


def resume_native(harness: str, binary: str, sid: str, model: str) -> list[str]:
    """The harness's own command to reopen session ``sid`` (same flags as the first start)."""
    if harness == "claude":
        return [binary, "--model", model, "--resume", sid]
    if harness == "codex":
        return [binary, "--no-alt-screen", "resume", sid]
    return [binary, "--standalone", "-s", sid]


def inject_failure(host_text: str, line: str = FAIL_LINE, marker: str = FAIL_ENV) -> str:
    """``host.cjs`` text whose successor (generation > 0) throws when the fixture asks
    (with ``FAIL_OLD_LINE``: whose first host fails just after writing its seed)."""
    if marker in host_text:
        return host_text
    if host_text.startswith("#!"):
        head, _, rest = host_text.partition("\n")
        return head + "\n" + line + rest
    return line + host_text


def release_copy(source: Path, dest: Path, *, label: str = "B", fail: bool = False,
                 fail_old: bool = False) -> Path:
    """A copy of the tree being measured with a harmless marker file (a different release).

    The working tree is copied (tracked and untracked, not ignored, no ``.git``) so release B
    has the same content as release A; only the marker file tells them apart, which is what
    gives each its own bundle hash.
    """
    git = subprocess.run(["git", "-C", str(source), "rev-parse", "--show-toplevel"],
                         capture_output=True, text=True)
    if git.returncode != 0 or Path(git.stdout.strip()).resolve() != source.resolve():
        shutil.copytree(source, dest, symlinks=True, dirs_exist_ok=True)
        names = b""
    else:
        names = subprocess.run(["git", "-C", str(source), "ls-files", "-z", "--cached", "--others",
                                "--exclude-standard"], capture_output=True, check=True).stdout
    dest.mkdir(parents=True, exist_ok=True)
    for raw in names.split(b"\0"):
        if not raw:
            continue
        origin = source / os.fsdecode(raw)
        if not origin.exists():
            continue
        target = dest / os.fsdecode(raw)
        target.parent.mkdir(parents=True, exist_ok=True)
        if origin.is_symlink():
            if not target.is_symlink():
                target.symlink_to(os.readlink(origin))
        else:
            shutil.copy2(origin, target)
    shell = dest / "utilities" / "session-shell"
    (shell / MARKER_FILE).write_text(f"fixture release {label} marker\n", encoding="utf-8")
    if fail:
        host = shell / "host.cjs"
        host.write_text(inject_failure(host.read_text(encoding="utf-8")), encoding="utf-8")
    if fail_old:
        host = shell / "host.cjs"
        host.write_text(inject_failure(host.read_text(encoding="utf-8"), FAIL_OLD_LINE, FAIL_OLD_ENV),
                        encoding="utf-8")
    return dest


def owner_hosts(host_pid: int) -> list[int]:
    """The session-shell host processes the PTY owner of `host_pid` runs now (its children)."""
    try:
        owner = int(Path(f"/proc/{host_pid}/stat").read_text().rsplit(")", 1)[1].split()[1])
        tasks = list(Path(f"/proc/{owner}/task").iterdir())
    except (OSError, ValueError, IndexError):
        return []
    found = []
    for task in tasks:
        with contextlib.suppress(OSError, ValueError):
            for pid in (task / "children").read_text().split():
                with contextlib.suppress(OSError):
                    if b"session-shell/host.cjs" in Path(f"/proc/{pid}/cmdline").read_bytes():
                        found.append(int(pid))
    return sorted(set(found))


def host_processes(env: dict) -> list[int]:
    """Live session-shell host processes of this fixture (by its own state root)."""
    mine = ("XDG_STATE_HOME=" + env["XDG_STATE_HOME"]).encode()
    found = []
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        with contextlib.suppress(OSError, IndexError):
            if (b"session-shell/host.cjs" in (entry / "cmdline").read_bytes()
                    and mine in (entry / "environ").read_bytes().split(b"\0")
                    and (entry / "stat").read_text().rsplit(")", 1)[1].split()[0] not in ("Z", "X")):
                found.append(int(entry.name))
    return sorted(found)


def pid_alive(pid) -> bool:
    return isinstance(pid, int) and pid > 1 and Path(f"/proc/{pid}").exists()


def bindings(env: dict, harness: str) -> list[dict]:
    """Live session-shell bindings of this fixture, newest first."""
    root = Path(env["XDG_STATE_HOME"]) / "agent-fleet" / "sessions" / harness
    found = []
    for path in sorted(root.glob("session-shell-*.json"), key=lambda p: p.stat().st_mtime,
                       reverse=True) if root.is_dir() else []:
        with contextlib.suppress(OSError, ValueError):
            value = json.loads(path.read_text(encoding="utf-8"))
            if pid_alive(value.get("host_pid")) and pid_alive(value.get("native_pid")):
                found.append(value)
    return found


def tmux_numbers(text: str) -> tuple[int | None, int | None]:
    match = re.fullmatch(r"\s*(\d+),(\d+)\s*", text or "")
    return (int(match.group(1)), int(match.group(2))) if match else (None, None)


COLUMNS = ("native_before", "native_after", "host_before", "host_after", "deferred",
           "waiting_note", "held_screen_same", "switched", "switched_after_release", "switched_after_next_prompt",
           "screen_same", "cursor_same", "key_reached",
           "l1_before", "l1_after", "l3_before", "l3_after", "scrollback_line", "fail_injection",
           "routes", "route_shape", "running_start", "notice", "delivery_arrivals")


def render_table(rows: list[dict]) -> str:
    """The per-harness switch table (``results.md`` columns) from result rows."""
    lines = ["| harness | scenario | verdict | " + " | ".join(COLUMNS) + " |",
             "|---|---|---|" + "---|" * len(COLUMNS)]
    for row in rows:
        ev = (row.get("evidence") or {}).get("upgrade") or {}
        cells = []
        for column in COLUMNS:
            value = ev.get(column, "-")
            if isinstance(value, (dict, list)):
                value = json.dumps(value, ensure_ascii=False, sort_keys=True)
            cells.append(str(value).replace("|", "/").replace("\n", " ")[:90])
        lines.append(f"| {row.get('harness')} | {row.get('scenario')} | {row.get('verdict')} | "
                     + " | ".join(cells) + " |")
    return "\n".join(lines) + "\n"


# --------------------------------------------------------------------------
# Live plumbing
# --------------------------------------------------------------------------

def _base(run):
    return sys.modules[type(run).__module__]


def _tmux(tui, *args):
    return tui._tmux(*args)


def snapshot(run, quiet: float = 3, timeout: float = 20) -> dict:
    """PIDs, screen digest, cursor and outer history of the tmux pane right now.

    A held state (a running step) keeps repainting a timer, so it waits only briefly to settle.
    """
    tui = run.tui
    tui.settle(quiet, timeout)
    screen = _tmux(tui, "capture-pane", "-p", "-t", "scenario").stdout or ""
    cursor = tmux_numbers(_tmux(tui, "display", "-p", "-t", "scenario",
                                "#{cursor_x},#{cursor_y}").stdout)
    history = _tmux(tui, "capture-pane", "-p", "-t", "scenario", "-S", "-", "-E", "-").stdout or ""
    size = (_tmux(tui, "display", "-p", "-t", "scenario", "#{history_size}").stdout or "").strip()
    found = bindings(run.home.env, run.harness)
    bound = found[0] if found else {}
    return {"native_pid": bound.get("native_pid"), "host_pid": bound.get("host_pid"),
            "digest": screen_digest(screen, native=True), "panel": panel_digest(screen), "cursor": cursor, "screen": screen,
            "history": [screen_digest(history, native=True), panel_digest(history)], "history_size": size}


def pane_key(run, *keys):
    run.tui.key(*keys)


def activation_argv(source_root: Path, harness: str, release: Path) -> list[str]:
    """The packaged activation of ``release`` (the real code that flips the ``hearting`` link)."""
    return ["sh", str(source_root / "tools/install/harness.sh"), "runtime", "activate",
            "--runtime", harness, "--mode", "packaged", "--source", str(release), "--json"]


def activate_release(run, release: Path, name: str) -> dict:
    """Packaged-activate ``release`` into the fixture's runtime home.

    A fixture ``harness.sh install`` is a source (linked) install: it links each item into
    the checkout and makes no ``<runtime_home>/hearting`` link, so only a packaged activation
    gives the link the session shell host watches.  Activation also writes the hooks and
    settings the oracles need.  The scheduler step stays off so no user-level unit is touched.
    """
    base = _base(run)
    env = dict(run.home.env, HARNESS_SCHEDULER_NO_ACTIVATE="1")
    log = Path(run.home.root) / f"activate-{name}.log"
    started = time.time()
    done = subprocess.run(activation_argv(Path(base.SOURCE), run.harness, release),
                          cwd=str(release), env=env, capture_output=True, text=True, timeout=900)
    log.write_text(done.stdout + "\n" + done.stderr, encoding="utf-8")
    link = runtime_home(run.harness, run.home.env) / "hearting"
    target = os.path.realpath(link) if link.exists() else None
    result = {"exit": done.returncode, "seconds": round(time.time() - started, 1),
              "log": str(log), "link_target": target}
    if done.returncode != 0:   # the fixture is removed afterwards; keep what failed
        result["log_tail"] = (done.stdout + done.stderr)[-900:]
    return result


def to_packaged(run, *, fail_old: bool = False) -> dict:
    """Replace the base harness's linked install with a packaged activation of release A."""
    base = _base(run)
    home = runtime_home(run.harness, run.home.env)
    # The fixture's own runtime home; the linked install is not a base for a packaged one.
    shutil.rmtree(home, ignore_errors=True)
    release_a = release_copy(Path(base.SOURCE), Path(run.home.root) / "release-a", label="A",
                             fail_old=fail_old)
    result = activate_release(run, release_a, "a")
    if result["exit"] == 0:
        run.home.configure_model()
        if run.harness == "codex":
            run.evidence["hook_trust"] = run.home.trust_codex_hooks(run.binary)
    return result


def install_release_b(run, *, fail=False) -> dict:
    """"Install" the marked copy: packaged-activate release B into the same fixture HOME."""
    base = _base(run)
    copy = release_copy(Path(base.SOURCE), Path(run.home.root) / "release-b", label="B", fail=fail)
    return activate_release(run, copy, "b")


def _ask_shell(run, ask):
    """``ask(session_shell, binding)`` for this fixture's newest live window, in the fixture's own state root."""
    base = _base(run)
    found = bindings(run.home.env, run.harness)
    if not found:
        return None, {"ok": False, "reason": "no live binding"}
    sys.path.insert(0, str(Path(base.SOURCE) / "utilities"))
    import session_shell  # noqa: E402
    old = {key: os.environ.get(key) for key in run.home.env if key in ("XDG_STATE_HOME", "HOME")}
    os.environ.update({key: run.home.env[key] for key in ("XDG_STATE_HOME", "HOME")})
    try:
        return found[0], ask(session_shell, found[0])
    except Exception as exc:  # a diagnosis must not fail the run
        return None, {"ok": False, "reason": f"{type(exc).__name__}: {exc}"}
    finally:
        for key, value in old.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def wait_reason(run) -> str | None:
    """Why the window says it has not moved to the new release yet (its own record, which Fleet shows)."""
    found, answer = _ask_shell(run, lambda shell, binding: shell.upgrade_wait_reason(binding))
    return answer if found else None


def host_status(run) -> dict:
    """The host's own readiness answer (state, empty, focus, held bytes): the control request the product's tools
    make. A diagnosis row reads it, and a popup scene whether its popup stands (``popup_open``)."""
    found, answer = _ask_shell(run, lambda shell, binding: shell.control(binding, "status"))
    if not found:
        return answer
    keep = ("ok", "reason", "state", "empty", "alive", "focused", "held_bytes", "projection_state")
    # The session the host has bound (`-` is the seat published with no selected session).
    return {"bound_sid": found.get("sid"), **{key: answer.get(key) for key in keep if key in answer}}


def probe(run, label: str) -> None:
    """Record what the host knows at a measurement point (diagnosis only, never a verdict input)."""
    run.evidence.setdefault("upgrade", {}).setdefault("host_probes", {})[label] = host_status(run)


def wait_host_change(run, old_host: int, timeout: float = SWITCH_WAIT):
    def moved():
        found = bindings(run.home.env, run.harness)
        return found[0] if found and found[0].get("host_pid") != old_host else None
    return wait_for(moved, timeout)


def key_reaches_native(run) -> bool:
    before = len(run.main_requests())
    typed = run.tui.type_text(KEY_TEXT)
    if not typed:
        return False
    return bool(wait_for(lambda: any(KEY_TEXT in r["text"] for r in run.main_requests()[before:]), 30))


def history_ops(run) -> dict:
    """The L1 operation (PageUp once, PageDown once) with the digest it shows, then closed."""
    tui = run.tui
    tui.settle(3, 20)
    tui.key("PageUp")
    tui.settle(2, 10)
    shown = screen_digest(_tmux(tui, "capture-pane", "-p", "-t", "scenario").stdout or "", native=True)
    tui.key("PageDown")
    tui.settle(2, 10)
    return shown


class NotProduced(Exception):
    """The state a variant needs could not be made on this harness."""


# --------------------------------------------------------------------------
# session-upgrade family
# --------------------------------------------------------------------------

class SessionUpgradeScenario(Scenario):
    name = "session-upgrade"
    summary = ("Idle session: install release B; the host hands over, the native PID stays, "
               "the screen and cursor are the same, and the next key reaches the native.")
    hold = False            # a held state must defer the switch until it is released
    note_hidden: dict = {}  # {harness: the window's own wait reasons that count where the note has no row}
    fail = False
    fail_old = False
    scrollback = False
    DRAFT = ""
    next_turn_ok = False
    panel_kept = True       # the panel reads the same before and after the switch

    # -- model script ------------------------------------------------------
    def script(self, run):
        rows = int(os.environ.get("HEARTING_UPGRADE_ROWS", "50"))
        self.gate = threading.Event()

        def answer(record, earlier):
            text, kind = record["last_text"], record["last_kind"]
            if _is_compaction(record):
                return summary_reply(record, "upgrade")
            if kind == "tool":
                return Reply("held step done")
            if KEY_TEXT in text:
                return Reply("key noted")
            if "SCENARIO-UPGRADE-LONG" in text:
                # The turn is held by the model's own slow reply (the gate), not by a tool step the
                # harness may move to the background and so end the turn (Codex does).
                return Reply("long turn answered", gate=self.gate)
            if "SCENARIO-UPGRADE-SCROLL" in text:
                return Reply("\n".join(f"scroll row {i:03d} SCENARIO-UPGRADE" for i in range(rows * 3)))
            if "SCENARIO-UPGRADE-ASK" in text:
                return Reply(text="I need one choice.", shell=native_question())
            return Reply(f"upgrade idle {record['main_index']}")
        return answer

    def cleanup(self, run):
        self.gate.set()     # no reply waits on the gate once the run is over

    # -- terminal ----------------------------------------------------------
    def prepare(self, run):
        enable_session_shell(run.home)
        run.evidence["activate_a"] = to_packaged(run, fail_old=self.fail_old)
        if run.evidence["activate_a"]["exit"] != 0:
            raise RuntimeError("release A activation failed: " + run.evidence["activate_a"]["log"])
        if self.fail:
            run.home.env[FAIL_ENV] = "1"
        if self.fail_old:
            run.home.env[FAIL_OLD_ENV] = "1"

    def make_tui(self, run, root, argv):
        base = _base(run)
        native = base._native_argv(run.harness, run.binary)
        entry = link_entry(run.harness, run.home.env)
        run.evidence["link_entry"] = str(entry)
        return base.PrivateTui(root, run.home.env, upgrade_argv(run.harness, native, entry),
                               run.home.workspace)

    # -- the held state ----------------------------------------------------
    def hold_state(self, run):
        """Create the state that must defer the switch; return a note. May raise NotProduced."""
        return "-"

    def release_state(self, run):
        return None

    def before_install(self, run):
        """The last thing done in the window. A probe asks the host, which reads its screen for the
        answer, so a state only that reading settles has to be made after the probes."""

    def first_turn(self, run) -> bool:
        text = "SCENARIO-UPGRADE-SCROLL fill" if self.scrollback else "SCENARIO-UPGRADE idle"
        run.prompt(text)
        if not run.wait_requests(1, 90):
            run.note("no first model request")
            return False
        run.wait_idle(6, 90)
        if self.scrollback:
            # The history view is native input: the host cannot prove an empty composer after
            # keys that were not submitted, so measure the view once, then submit a second
            # (identical) screenful so the input frontier is exact again before the install.
            run.evidence.setdefault("upgrade", {})["l1_before"] = history_ops(run)
            run.prompt(text)
            if not run.wait_requests(2, 90):
                run.note("no second scrollback request")
                return False
            run.wait_idle(6, 90)
        return True

    # -- the measurement ---------------------------------------------------
    def drive(self, run):
        ev = run.evidence.setdefault("upgrade", {})
        if not self.first_turn(run):
            return "inconclusive"
        sid = session_id(run)
        if not sid:
            run.note("session id not found")
            return "inconclusive"
        probe(run, "after-first-turn")
        try:
            held_note = self.hold_state(run) if self.hold else "-"
        except NotProduced as reason:
            ev.update(deferred=f"{NOT_PRODUCED}: {reason}")
            run.note(f"{NOT_PRODUCED}: {reason}")
            return NOT_PRODUCED
        probe(run, "after-hold")
        self.before_install(run)
        quick = (1, 3) if self.hold else (3, 20)
        before = snapshot(run, *quick)
        before_text = run.tui.screen()
        before_quiet = screen_digest(before_text, blank=HOST_WORDS, native=True, running=self.hold)
        ev.update(native_before=before["native_pid"], host_before=before["host_pid"])
        if not before["host_pid"] or not before["native_pid"]:
            run.note("no live session-shell binding before the install")
            return "inconclusive"
        if self.scrollback:
            ev["l3_before"] = {"digest": before["history"], "history_size": before["history_size"]}
        ev["install_b"] = install_release_b(run, fail=self.fail)
        if ev["install_b"]["exit"] != 0:
            run.note("release B activation failed")
            return "inconclusive"
        verdict = "pass"
        if self.hold:
            time.sleep(DEFER_WAIT)
            probe(run, "held")
            held = snapshot(run, *quick)
            shown = run.tui.screen()
            quiet = screen_digest(shown, blank=HOST_WORDS, native=True, running=True)
            ev["waiting_note"] = "yes" if any(rule.search(row) for rule in WAIT_NOTE
                                              for row in screen_rows(shown)) else "no"
            # Deferred = the switch did not happen while held: the host and the native process
            # are the same and the waiting line is shown.  The native's own repaint during the
            # hold (Codex re-lays out its form) is the native's business, not a switch: its
            # row diff is evidence in `held_screen_same`, not part of the verdict.
            hidden = self.note_hidden.get(run.harness, ())
            if ev["waiting_note"] == "no" and hidden:
                ev["wait_reason"] = wait_reason(run)
            same = (held["host_pid"] == before["host_pid"]
                    and held["native_pid"] == before["native_pid"]
                    and (ev["waiting_note"] == "yes" or ev.get("wait_reason") in hidden))
            ev["held_screen_same"] = "yes" if quiet["sha"] == before_quiet["sha"] else "no"
            ev["deferred"] = "yes" if same else "NO"
            if self.DRAFT:
                ev["draft_kept"] = self.DRAFT[:20] in shown
                if not ev["draft_kept"]:
                    verdict = "fail"
                    run.note("a draft byte was lost while the switch was held")
            if not same or ev["held_screen_same"] == "no":
                ev["held_before"], ev["held_after"] = ({k: v for k, v in shot.items() if k != "screen"}
                                                       for shot in (before, held))
                ev["held_row_diff"] = row_diff(kept_rows(screen_rows(before_text, HOST_WORDS, True)),
                                               kept_rows(screen_rows(shown, HOST_WORDS, True)))
                if not same:
                    verdict = "fail"
                    run.note("the switch was not deferred while the state was held")
            self.release_state(run)
        moved = wait_host_change(run, before["host_pid"])
        released = bool(moved)
        if not moved:
            ev["host_status_after_wait"] = host_status(run)
            ev["screen_tail_after_wait"] = "\n".join(run.tui.screen().rstrip().splitlines()[-6:])
            ev["screen_after_wait"] = "\n".join(screen_rows(run.tui.screen(), native=True))
            if self.hold:
                # Information only: does one more submitted prompt let the held switch happen?
                count = len(run.main_requests())
                run.prompt("SCENARIO-UPGRADE follow-up")
                run.wait_requests(count + 1, 60)
                run.wait_idle(6, 90)
                moved_next = wait_host_change(run, before["host_pid"], 20)
                ev["switched_after_next_prompt"] = bool(moved_next)
                if self.next_turn_ok and moved_next:
                    moved = moved_next
        elif self.hold:
            ev["switched_after_next_prompt"] = "-"
        after = snapshot(run)
        ev.update(native_after=after["native_pid"], host_after=after["host_pid"])
        if self.fail:
            kept = (after["host_pid"] == before["host_pid"]
                    and after["native_pid"] == before["native_pid"] and not moved)
            ev["fail_injection"] = "old host kept" if kept else "FAILED: host changed"
            # What the person sees of the native is the same apart from the one waiting line the
            # old host paints (the host's own panel keeps counting time and is left out).
            final_text = run.tui.screen()
            ev["screen_same"] = (screen_digest(final_text, blank=HOST_WORDS, native=True, running=self.hold)["sha"]
                                 == before_quiet["sha"])
            ev["cursor_same"] = after["cursor"] == before["cursor"]
            ev["stderr_on_screen"] = any(mark in final_text for mark in LOAD_ERROR_MARKS)
            if ev["stderr_on_screen"]:
                ev["screen_same"] = False
            if not ev["screen_same"] or not ev["cursor_same"]:
                ev["cursor"] = {"before": before["cursor"], "after": after["cursor"]}
                ev["screen_row_diff"] = row_diff(kept_rows(screen_rows(before_text, HOST_WORDS, True)),
                                                 kept_rows(screen_rows(final_text, HOST_WORDS, True)))
            ev["key_reached"] = key_reaches_native(run)
            return "pass" if kept and ev["screen_same"] and ev["key_reached"] and verdict == "pass" \
                else "fail"
        if self.hold:
            # "Switch only when the composer is provably empty": after an erased draft, an answered
            # form, history-scroll keys or a turn stopped without a stop callback that proof is the
            # next submitted turn; the report says which of the two moments it was.
            ev["switched_after_release"] = released
        else:
            ev["switched"] = bool(moved)
        if not moved:
            run.note("the host did not change after release B was installed"
                     + ("" if not self.next_turn_ok else " nor after the next submitted turn"))
            return "fail"
        ev["native_same"] = after["native_pid"] == before["native_pid"]
        if not self.hold:
            ev["screen_same"] = (after["digest"] == before["digest"]
                                 and (after["panel"] == before["panel"] or not self.panel_kept))
            ev["panels"] = [before["panel"], after["panel"]]
            if after["panel"] != before["panel"]:
                ev["panel_row_diff"] = row_diff(panel_rows(before["screen"]), panel_rows(after["screen"]))
            ev["cursor_same"] = after["cursor"] == before["cursor"]
        if self.scrollback:
            ev["l1_after"] = history_ops(run)
            ev["l3_after"] = {"digest": after["history"], "history_size": after["history_size"]}
            ev["l1_same"] = ev["l1_before"] == ev["l1_after"]
            ev["l3_same"] = ev["l3_before"] == ev["l3_after"]
            ev["scrollback_line"] = "yes" if re.search(r"스크롤백 없이|without scrollback",
                                                      run.tui.screen()) else "no"
            ev["history_rule"] = VOLATILE_RULE
            ev["l1_operation"] = "PageUp once / PageDown once"
            ev["l2"] = "read by the synthetic seed round trip, not on the live TUI"
        ev["key_reached"] = key_reaches_native(run)
        ev["held_note"] = held_note
        ok = (ev["native_same"] and ev["key_reached"] and verdict == "pass"
              and (self.hold or (ev["screen_same"] and ev["cursor_same"]))
              and (not self.scrollback or (ev["l1_same"] and ev["l3_same"])))
        return "pass" if ok else "fail"


class ScrollbackScenario(SessionUpgradeScenario):
    name = "session-upgrade-scrollback"
    summary = "Three screens of output: outer history and the native's own history view survive."
    scrollback = True


class DraftScenario(SessionUpgradeScenario):
    name = "session-upgrade-draft"
    summary = "A draft is in the composer: the switch waits, the draft stays, then the switch happens."
    hold = True
    next_turn_ok = True     # an erased draft leaves the composer unproven: the next submitted turn settles it
    DRAFT = "SCENARIO-UPGRADE-DRAFT unsent"

    def hold_state(self, run):
        _tmux(run.tui, "send-keys", "-t", "scenario", "-l", self.DRAFT)
        if not wait_for(lambda: self.DRAFT[:20] in run.tui.screen(), 10):
            raise NotProduced("the draft never showed in the composer")
        return "draft typed"

    def release_state(self, run):
        run.tui.key("C-u")
        if not wait_for(lambda: self.DRAFT[:20] not in run.tui.screen(), 6):
            for _ in range(len(self.DRAFT)):
                run.tui.key("BSpace")


class OldDraftScenario(SessionUpgradeScenario):
    name = "session-upgrade-old-draft"
    summary = "A draft no key has touched for long: the switch happens with it standing, and the next keys go on after it."
    LEFT = "SCENARIO-UPGRADE-LEFT "

    def prepare(self, run):
        run.home.env["HEARTING_SHELL_DRAFT_REST_MS"] = "8000"     # ten minutes in the product
        super().prepare(run)

    def first_turn(self, run) -> bool:
        if not super().first_turn(run):
            return False
        _tmux(run.tui, "send-keys", "-t", "scenario", "-l", self.LEFT)
        return bool(wait_for(lambda: self.LEFT.strip() in run.tui.screen(), 10))

    def drive(self, run):
        verdict = super().drive(run)
        kept = any(self.LEFT + KEY_TEXT in r["text"] for r in run.main_requests())
        run.evidence["upgrade"]["draft_kept"] = kept
        if verdict == "pass" and not kept:
            run.note("the draft did not go on after the switch")
            return "fail"
        return verdict


class CompactedScenario(SessionUpgradeScenario):
    """Claude starts the same session again when its compaction ends, and no turn follows: no stop
    tells the host that the window rests (2027-01-02: one stayed behind through four installs)."""
    name = "session-upgrade-compacted"
    summary = "The person's /compact ended and nothing was said since: the switch happens all the same."
    # OpenCode says no context use until the next reply: the old host still shows the use from before the
    # compaction and the new one none (the same without this fix); the native's own screen is compared.
    panel_kept = False

    def side_script(self, run):
        return lambda record: summary_reply(record, "upgrade-side") if _is_compaction(record) else None

    def before_install(self, run):
        count = len(run.fixture.requests)
        run.tui.type_text("/compact")
        seen = wait_for(lambda: any(_is_compaction(r) for r in run.fixture.requests[count:]), 60, 0.5)
        run.evidence["upgrade"]["compacted"] = bool(seen)
        run.tui.settle(5, 60)


class TurnScenario(SessionUpgradeScenario):
    name = "session-upgrade-turn"
    summary = ("A turn is running (the model's reply is held): the switch waits, the turn keeps "
               "running, then the switch happens.")
    hold = True

    def hold_state(self, run):
        before = len(run.main_requests())
        run.tui.type_text("SCENARIO-UPGRADE-LONG run")
        if not run.wait_requests(before + 1, 60):
            raise NotProduced("the long turn never started")
        time.sleep(3)
        return "turn running: the model's reply is held"

    def release_state(self, run):
        # The model answers now; the turn ends by itself (a turn the person stops with Escape
        # fires no Stop hook on every harness, which is a different state).
        self.gate.set()
        run.wait_idle(6, 90)


def popup_open(run) -> bool:
    """Whether a popup of the host has the keys now, from the host's own status answer (no screen words)."""
    return host_status(run).get("focused") is True


class QuestionScenario(SessionUpgradeScenario):
    """The harness's own question is taken over by Hearting (its hook registers it and the turn ends); the person
    answers it in the panel's answer popup, and that open popup is the state a switch must not break."""
    name = "session-upgrade-question"
    summary = "The answer popup of a question the session asked is open: the switch waits until it is answered."
    hold = True
    next_turn_ok = True     # a popup answered with Enter leaves the composer unproven too
    # Codex has no footer line of the shell's, and its panel gives the note's row to the waiting question.
    note_hidden = {"codex": ("popup-open",)}

    def hold_state(self, run):
        before = len(run.main_requests())
        run.tui.type_text("SCENARIO-UPGRADE-ASK please ask")
        if not run.wait_requests(before + 1, 60):
            raise NotProduced("no model request for the question")
        if not wait_for(lambda: any("Registered as Hearting question" in r["last_text"]
                                    for r in run.main_requests()[before:]), 30):
            raise NotProduced("Hearting did not take the question")
        run.wait_idle(4, 40)
        wait_for(lambda: "QUESTIONS" in run.tui.screen(), 30)       # the panel's row for it
        run.tui.key("C-]")
        if not wait_for(lambda: popup_open(run) and OPTION_A in run.tui.screen(), 20):
            raise NotProduced("the question's answer popup never opened")
        self.step_count = len(run.main_requests())
        return "answer popup open"

    def release_state(self, run):
        # Pick the first option; the answer reaches the session as its next input.
        run.evidence["upgrade"]["popup_kept"] = popup_open(run)
        run.tui.key("Enter")
        wait_for(lambda: self.answered(run), 30)
        run.wait_idle(5, 60)

    def answered(self, run) -> bool:
        """The chosen answer is one of the inputs the model received (its own question names the choice too)."""
        return any(OPTION_A in given["text"] for r in run.main_requests()[self.step_count:] for given in r["user_inputs"])

    def drive(self, run):
        verdict = super().drive(run)
        ev = run.evidence["upgrade"]
        if ev.get("popup_kept") is False:
            run.note("the answer popup the person had open was closed when the new release came")
            return "fail"
        # Codex takes a waiting input with its next submitted prompt (the key check's).
        ev["answer_reached_model"] = "popup_kept" in ev and bool(wait_for(lambda: self.answered(run), 40))
        if verdict == "pass" and not ev["answer_reached_model"]:
            run.note("the answer given in the popup never reached the model")
            return "fail"
        return verdict


class PageScenario(SessionUpgradeScenario):
    name = "session-upgrade-page"
    summary = "A popup the person opened from the panel to read (what they said) is open: the switch waits until it is closed."
    hold = True
    HEADING = re.compile(r"(?:SAID|내 말)\s")

    def heading(self, screen: str):
        """(row, 1-based column) of the panel's SAID row, which opens the list of what the person said here."""
        lines = [ANSI_RE.sub("", line) for line in screen.splitlines()]
        column = panel_column(lines)
        for index, line in enumerate(lines):
            for found in self.HEADING.finditer(line):
                at = sum(map(_cells, line[:found.start()]))
                if column is not None and at > column:
                    return index, at + 1
        return None

    def hold_state(self, run):
        # The row stands from the second input on (the first is the conversation's own beginning).
        count = len(run.main_requests())
        run.prompt("SCENARIO-UPGRADE-PAGE words to read again")
        run.wait_requests(count + 1, 60)
        run.wait_idle(5, 60)
        found = wait_for(lambda: self.heading(run.tui.screen()), 20)
        if not found:
            raise NotProduced("the panel shows no SAID row to open")
        row, column = found
        # An SGR mouse click (press, release) on the row, as a terminal sends it.
        _tmux(run.tui, "send-keys", "-t", "scenario", "-l", f"\x1b[<0;{column};{row + 1}M\x1b[<0;{column};{row + 1}m")
        if not wait_for(lambda: popup_open(run), 10):
            raise NotProduced(f"the click at row {row} col {column} opened no popup")
        return f"popup opened from panel row {row}"

    def release_state(self, run):
        run.tui.key("Escape")


class DeliveryScenario(SessionUpgradeScenario):
    name = "session-upgrade-delivery"
    summary = "A peer delivery is in flight during a turn: the switch waits, the delivery arrives once."
    hold = True
    TOKEN = "SCENARIO-UPGRADE-PEER"

    def hold_state(self, run):
        TurnScenario.hold_state(self, run)
        sent = send_peer(run, f"[report] {self.TOKEN} worker finished", obligation=False)
        run.evidence["upgrade"]["delivery_ref"] = bool(sent.get("ref"))
        if not sent.get("ref"):
            raise NotProduced("no pending delivery reference was created")
        return "peer delivery pending"

    def release_state(self, run):
        TurnScenario.release_state(self, run)
        # The pending delivery follows the turn; it must reach the model, once.
        wait_for(lambda: any(self.TOKEN in r["text"] for r in run.main_requests()), 25)
        run.wait_idle(6, 40)

    def drive(self, run):
        verdict = super().drive(run)
        ev = run.evidence.setdefault("upgrade", {})
        # Codex hands a pending peer message to the model with the next submitted prompt (the key
        # check's), so give it until that turn is over before counting arrivals.
        wait_for(lambda: any(self.TOKEN in r["text"] for r in run.main_requests()), 40)
        run.wait_idle(6, 40)
        # Every later request carries the delivered text in its history, so the most any one
        # request holds is how many times it was delivered.
        arrivals = max([r["text"].count(self.TOKEN) for r in run.main_requests()] or [0])
        ev["delivery_arrivals"] = arrivals
        if verdict == "pass" and arrivals != 1:
            run.note(f"the peer delivery reached the model {arrivals} times, not once")
            return "fail"
        return verdict


class FailScenario(SessionUpgradeScenario):
    name = "session-upgrade-fail"
    summary = "The successor throws: the old host and native stay, the screen is the same, keys reach."
    fail = True


class FailOldScenario(SessionUpgradeScenario):
    """Review F1: the frozen old host falls to the plain relay just after its seed went out.

    It must tell the owner, so the successor is dropped before it reads: afterwards the one host
    process of this window is the old one (unbound, relaying), the native is the same and keys
    reach it. Before the fix the owner went on, the successor ran and the old host was ended
    two seconds later, so the two read the same PTY and keys in between."""
    name = "session-upgrade-fail-old"
    summary = "The old host fails after its seed: it relays alone, the successor is dropped, keys reach."
    fail_old = True

    def drive(self, run):
        ev = run.evidence.setdefault("upgrade", {})
        if not self.first_turn(run):
            return "inconclusive"
        before = snapshot(run, 3, 20)
        ev.update(native_before=before["native_pid"], host_before=before["host_pid"])
        if not before["host_pid"] or not before["native_pid"]:
            run.note("no live session-shell binding before the install")
            return "inconclusive"
        # The switch can start and end while the activation is still running: sample host
        # processes from before the install until the end.
        old, seen, sampling = before["host_pid"], {}, threading.Event()

        def sample():
            while not sampling.is_set():
                at = time.monotonic()
                for pid in owner_hosts(old):
                    seen.setdefault(pid, [at, at])[1] = at
                sampling.wait(0.02)

        def settled():
            # Until the old host froze (its binding is withdrawn) and its owner runs it alone again.
            end = time.monotonic() + SWITCH_WAIT
            while time.monotonic() < end and not (not bindings(run.home.env, run.harness)
                                                  and owner_hosts(old) == [old]):
                time.sleep(0.1)
            return not bindings(run.home.env, run.harness)
        sampler = threading.Thread(target=sample, daemon=True)
        sampler.start()
        try:
            ev["install_b"] = install_release_b(run)
            if ev["install_b"]["exit"] != 0:
                run.note("release B activation failed")
                return "inconclusive"
            if not settled() and bindings(run.home.env, run.harness):
                # No attempt got as far as the freeze (one found the moment unsafe, or none came):
                # the next idle transition asks again, as after any turn.
                ev["nudged"] = True
                count = len(run.main_requests())
                run.prompt("SCENARIO-UPGRADE follow-up")
                run.wait_requests(count + 1, 60)
                run.wait_idle(6, 90)
                settled()
            time.sleep(4)           # past the 2 s the owner gives a retired host
        finally:
            sampling.set()
            sampler.join(2)
        hosts = host_processes(run.home.env)
        unbound = not bindings(run.home.env, run.harness)
        ev["host_after"] = hosts[0] if len(hosts) == 1 else hosts
        ev["native_after"] = before["native_pid"] if pid_alive(before["native_pid"]) else None
        ev["native_same"] = ev["native_after"] == before["native_pid"]
        # Each successor's sampled life; it never outlives the drop by the 2 s a retired host gets.
        dropped = {pid: round(last - first, 2) for pid, (first, last) in seen.items() if pid != old}
        ev["successors"] = dropped
        kept = hosts == [old] and unbound and bool(dropped)
        ev["fail_injection"] = (("old host relays alone; successor %s dropped" % sorted(dropped)) if kept
                                else "FAILED: hosts %s, bound %s, successors %s" % (hosts, not unbound, dropped))
        ev["key_reached"] = key_reaches_native(run)
        return "pass" if kept and ev["native_same"] and ev["key_reached"] else "fail"


# --------------------------------------------------------------------------
# route-resume
# --------------------------------------------------------------------------

RECEIPT_CODE = r"""
import start_receipt as sr
from pathlib import Path
path = sr._directory(os.environ["AGENT_DISPATCH_JOBS"]) / (sr._key(args["harness"], args["sid"]) + ".json")
data = {}
try:
    data = json.loads(path.read_text())
except (OSError, ValueError):
    pass
receipt = data.get("receipt") if isinstance(data.get("receipt"), dict) else data
print(json.dumps({"route_id": receipt.get("route_id"), "saved_at": data.get("saved_at"), "mtime": path.stat().st_mtime if path.exists() else None}))
"""


def owner_row(route: dict, route_file: str, sid: str, harness: str, status: str, child=None) -> str:
    """One six-field registry row for a synthetic owner attempt of `route` that this session launched.

    The shape of ``harness_behavior_cases_a``'s registered child: an attempt row, with a real
    ``sleep`` child's pid when the owner is to read as running. No owner model is ever started."""
    node = next((n.get("id") for n in route.get("nodes") or () if n.get("worker_type") == "owner"), "one-shot")
    meta = ["attempt_schema_version=2", f"attempt_id=att-fx{hashlib.sha256(route['route_id'].encode()).hexdigest()[:24]}",
            f"capability={route.get('capability') or 'autopilot-code'}", "dispatch_depth=1", "worker_type=owner",
            "transport=headless", "execution_surface=registered-headless", "registered_worker=1",
            f"harness={harness}", f"parent_sid={sid}", f"route_file={route_file}", f"route_id={route['route_id']}",
            f"route_hash={route.get('route_hash') or ''}", f"route_node={node}", "launch_claimed=1", "launch_started=1"]
    if child:
        meta += [f"pid={child['pid']}", f"pgid={child['pid']}", f"pid_start={child['start']}",
                 f"pid_ns={child['ns']}", f"pid_observer_ns={child['ns']}"]
    stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    return "\t".join([stamp, status, "/fx", "/fx", "fx-resume-owner", ",".join(meta)])


class RouteResumeScenario(Scenario):
    name = "route-resume"
    summary = ("Reopen a session by its id: of three solo routes it composed, only the one whose owner "
               "still runs starts again (never-started and ended ones stay), and a notice left while it "
               "was closed arrives without a prompt.")
    # label, the status of this session's owner attempt in the registry (None: composed, never started)
    ROUTES = (("never-started", None), ("running", "open"), ("ended", "done"))

    def prepare(self, run):
        from harness_behavior_cases_c import hide_herdr
        hide_herdr(run)
        enable_session_shell(run.home)
        run.evidence["activate_a"] = to_packaged(run)
        if run.evidence["activate_a"]["exit"] != 0:
            raise RuntimeError("release A activation failed: " + run.evidence["activate_a"]["log"])
        env, root = run.home.env, run.home.root
        tmp = root / "tmp"
        tmp.mkdir(exist_ok=True)
        env["TMPDIR"] = env["TMP"] = env["TEMP"] = str(tmp)
        git = ["git", "-c", "user.name=fx", "-c", "user.email=fx@example.invalid"]
        self.repos = []
        for index, (label, _status) in enumerate(self.ROUTES, 1):
            repo = root / f"other{index}"
            subprocess.run(["git", "init", "-q", str(repo)], check=True, env=env)
            (repo / "lib.txt").write_text("one\n", encoding="utf-8")
            subprocess.run(git + ["-C", str(repo), "add", "lib.txt"], check=True, env=env)
            subprocess.run(git + ["-C", str(repo), "commit", "-qm", "base"], check=True, env=env)
            self.repos.append(repo)
        self.root, self.state, self.children = root, {"current": 0, "routes": {}}, []

    def make_tui(self, run, root, argv):
        base = _base(run)
        native = argv_native(base, run)
        entry = link_entry(run.harness, run.home.env)
        return base.PrivateTui(root, run.home.env, upgrade_argv(run.harness, native, entry),
                               run.home.workspace)

    def script(self, run):
        def compose(k, shape="solo"):
            cr = shlex.quote(str(Path(_base(run).SOURCE) / "utilities/capability-route.py")) \
                if run is not None else "capability-route.py"
            repo = shlex.quote(str(self.repos[k - 1]))
            self.state.setdefault("shapes", {})[k] = shape
            return (f"python3 {cr} compose --shape {shape} --capability autopilot-code "
                    f"--campaign-key other{k} --slug resume{k} "
                    f"--cwd {repo} 2>&1; echo FX-COMPOSE-{k}-RC=$?")

        def answer(record, earlier):
            text, kind = record["last_text"], record["last_kind"]
            if kind != "tool":
                found = re.search(r"SCENARIO-RR (\d)", text)
                if found:
                    self.state["current"] = int(found.group(1))
                    return Reply(shell=compose(self.state["current"]))
                return Reply(f"route resume idle {record['main_index']}")
            k = self.state["current"]
            if not k:
                return Reply("nothing to do")
            if f"FX-COMPOSE-{k}-RC=" in text and "quick-headless-unavailable" in text \
                    and self.state.get("shapes", {}).get(k) == "solo":
                # A fixture with no ready headless owner for this harness (only the measured harness
                # is enabled) cannot compose a solo route: the same three owner rows go on a direct one.
                return Reply(shell=compose(k, "direct"))
            if f"FX-COMPOSE-{k}-RC=" in text:
                found = re.findall(r'"route_id": "(rt-[A-Za-z0-9_-]+)"', text) or \
                    re.findall(r"\b(rt-[0-9a-f]{8,})\b", text)
                if found:
                    self.state["routes"][k] = found[0]
                return Reply(f"route {k} composed")
            return Reply(f"route {k} done")
        return answer

    def cleanup(self, run):
        for child in getattr(self, "children", ()):
            with contextlib.suppress(OSError):
                child.kill()
            with contextlib.suppress(Exception):
                child.wait(5)
        # The reopened pane's tmux server is not the one the base run holds.
        with contextlib.suppress(Exception):
            run.tui.stop()

    def _diagnostic(self, run, sid) -> dict:
        digest = hashlib.sha256(sid.encode("utf-8")).hexdigest()[:16]
        root = Path(run.home.env["HARNESS_STATE_ROOT"])
        for path in sorted(root.rglob(f"route-resume/{run.harness}-{digest}.json")):
            with contextlib.suppress(OSError, ValueError):
                return json.loads(path.read_text(encoding="utf-8"))
        return {}

    def _route_file(self, run, route_id):
        for path in sorted(self.root.rglob(f"routes/{route_id}.json")):
            return path
        return None

    def _owner(self, run, sid, route_id, status) -> dict:
        """This session's owner attempt for `route_id` in the fixture registry; a live child when open."""
        path = self._route_file(run, route_id)
        if path is None:
            return {"error": "route file not found"}
        route = json.loads(path.read_text(encoding="utf-8"))
        child = None
        if status == "open":
            proc = subprocess.Popen(["sleep", "900"], start_new_session=True, stdin=subprocess.DEVNULL,
                                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            self.children.append(proc)
            stat = Path(f"/proc/{proc.pid}/stat").read_text()
            child = {"pid": proc.pid, "start": stat.rsplit(")", 1)[1].split()[19],
                     "ns": os.readlink(f"/proc/{proc.pid}/ns/pid")}
        jobs = Path(run.home.env["AGENT_DISPATCH_JOBS"])
        with jobs.open("a", encoding="utf-8") as handle:
            handle.write(owner_row(route, str(path), sid, run.harness, status, child) + "\n")
        return {"status": status, "pid": child and child["pid"]}

    def drive(self, run):
        base = _base(run)
        ev = run.evidence.setdefault("upgrade", {})
        for k in range(1, len(self.ROUTES) + 1):
            # A turn the harness lost (OpenCode's "server restarted" before the tool ran) is asked once more.
            for _attempt in range(2):
                before = len(run.main_requests())
                run.tui.type_text(f"SCENARIO-RR {k} compose a solo route for project {k}")
                if not run.wait_requests(before + 1, 60):
                    run.note(f"no model request for project {k}")
                    return "inconclusive"
                run.wait_idle(8, 200)
                if self.state["routes"].get(k):
                    break
        sid = session_id(run)
        if not sid:
            run.note("session id not found")
            return "inconclusive"
        routes = self.state["routes"]
        ev["created_routes"] = {label: routes.get(k) for k, (label, _s) in enumerate(self.ROUTES, 1)}
        ev["route_shape"] = sorted(set((self.state.get("shapes") or {}).values()))
        if len(routes) < len(self.ROUTES):
            run.note("not every project got a route; the live conditions were not built")
            return "inconclusive"
        ev["owners"] = {label: self._owner(run, sid, routes[k], status)
                        for k, (label, status) in enumerate(self.ROUTES, 1) if status}
        receipt_before = fixture_python(run, RECEIPT_CODE, {"harness": run.harness, "sid": sid})
        # Close the window: the native ends with the tmux server.
        run.tui.stop()
        time.sleep(3)
        ev["notice"] = fixture_python(run, NOTICE_CODE, {
            "harness": run.harness, "sid": sid, "key": "closed-" + sid[:8],
            "text": "SCENARIO-RR-NOTICE worker finished while the window was closed"})
        # Reopen the same session id through the install link, no hand command.
        native = resume_native(run.harness, run.binary, sid, base.FIXTURE_MODEL)
        entry = link_entry(run.harness, run.home.env)
        run.tui = base.PrivateTui(run.home.root, run.home.env,
                                  upgrade_argv(run.harness, native, entry), run.home.workspace)
        run.tui.start()
        wait_for(lambda: run.tui.alive() and run._ready(run.tui.screen()), 90)
        run._dismiss_startup(run.tui)
        diag = wait_for(lambda: self._diagnostic(run, sid) or None, 150) or self._diagnostic(run, sid)
        results = diag.get("routes") or []
        ids = [r.get("route_id") for r in results]
        by_label = {label: routes[k] for k, (label, _s) in enumerate(self.ROUTES, 1)}
        ev["routes"] = {label: ("started" if rid in ids else "left") for label, rid in by_label.items()}
        running = next((r for r in results if r.get("route_id") == by_label["running"]), {})
        ev["running_start"] = {"returncode": running.get("returncode"), "state": running.get("state"),
                               "reason": (running.get("reason") or "")[-200:]}
        receipt_after = fixture_python(run, RECEIPT_CODE, {"harness": run.harness, "sid": sid})
        ev["receipt"] = {"before": receipt_before.get("route_id"), "after": receipt_after.get("route_id")}
        arrived = wait_for(lambda: any("SCENARIO-RR-NOTICE" in r["text"]
                                       for r in run.main_requests()), 60)
        ev["notice"] = "arrived without a prompt" if arrived else "not-delivered"
        ok = ids == [by_label["running"]] and bool(arrived)
        if not ok:
            # The base run reads the screen of the first window; this is the reopened one.
            with contextlib.suppress(Exception):
                ev["reopened_screen_tail"] = "\n".join(run.tui.screen().rstrip().splitlines()[-12:])
        return "pass" if ok else "fail"


def argv_native(base, run) -> list[str]:
    return base._native_argv(run.harness, run.binary)


SCENARIOS = (SessionUpgradeScenario, ScrollbackScenario, DraftScenario, OldDraftScenario, CompactedScenario,
             TurnScenario, QuestionScenario, PageScenario, DeliveryScenario, FailScenario, FailOldScenario,
             RouteResumeScenario)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--table", metavar="RESULTS_JSON",
                        help="print the per-harness switch table from a results.json")
    args = parser.parse_args(argv)
    if not args.table:
        parser.error("--table is required; run the scenarios with harness_behavior_scenarios.py")
    sys.stdout.write(render_table(json.loads(Path(args.table).read_text(encoding="utf-8"))))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
