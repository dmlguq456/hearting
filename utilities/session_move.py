#!/usr/bin/env python3
"""``hearting session move <window ...|tab> --to <server>``: resting windows go on, conversation and all, elsewhere.

A harness opens a conversation by its file's name, so the name alone says which server has it, and at most
one server does:

    here                                     there
    <file>                                   <file>.moving-<here>-<number>   copied while the window is open
    <file>, <file>.closing-<there>-<number>  <file>.moving-<here>-<number>   this command is closing its window
    <file>.moved-<there>-<number>            <file>.moving-<here>-<number>   let go; the rest is sent
    <file>.moved-<there>-<number>            <file>                          handed over by one ``ln``: it
                                                                             replaces no file

Nothing else is written down. The number is the window it left and when (``w1.t2.p3.1798570392``). The same command
run again therefore finds a window that it closed itself, and goes on, or back, from the names. ``.closing-`` is a
link to the file, made right before the window is closed; once the window is open here again it says ``.back-``, and
only tells where a window at that address is now. A conversation the person ended has no such name and stays as it is.
A server that took a conversation and let it go to a third one later has a ``.moved-`` name of its own that is newer
than the one here.

Who supervises whom goes along between windows that are both there now, before they are opened there, and leaves here
once that server holds it; it takes this release there. Any other supervision stays here as it is, for the day both
are on one server again.

Registered work stays on this server: what runs ends here, what rests is started again here. The names say where its
window went (``left``), and the runner here brings the end notice to it there (``peer_servers.follow_window``).

Typed by the agent in one of the windows themselves, everything is looked at right away, and one process stays behind
that moves them once that window has ended its answer (``_leave_behind``). It writes nothing down either: until then
nothing has changed, and when it is lost the command is typed again.

Codex's shared service holds a conversation after its window is gone. ``codex archive`` makes it let go, so for Codex
``<file>`` is where that command puts it, and ``codex unarchive`` takes it from there when it is opened.

The other server runs only commands it already has, so its release may be older than this one.
"""
from __future__ import annotations

import concurrent.futures
import contextlib
import dataclasses
import fcntl
import glob
import hashlib
import importlib.util
import json
import os
import re
import shlex
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path

_HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(_HERE), str(_HERE.parent / "tools" / "i18n")]
import peer_address  # noqa: E402
import peer_servers  # noqa: E402
import process_row  # noqa: E402
import session_identity  # noqa: E402
import ui_text  # noqa: E402

LOOKS = 3            # at a window whose state could not be seen, this far apart
LOOK_AGAIN_SECONDS = 4
CLOSE_SECONDS = 30   # a window's normal exit, and its harness letting go of the file
OPEN_SECONDS = 60    # a started window until its session is there
TRUST_SECONDS = 600  # the same while a person has to say that the folder is trusted
LATE_SECONDS = 20    # the same once the command that opens a window has given it up
EXIT_SECONDS = 180   # a window whose exit keys were sent and that takes longer
SEND_SECONDS = 900   # reading a large conversation through on either server
ANSWER_SECONDS = 600  # the window that asked for the move, until it has ended its answer
CARRY_SECONDS = 60   # the other server, to take over what one session supervises
SPARE_KB = 1 << 20   # what stays free there beside the conversations

_STEWARD = [sys.executable, str(_HERE / "peer-steward.py")]
_BEHIND = [sys.executable, str(Path(__file__).resolve())]
_HELD = []  # the files that this process keeps locked: it is the one that moves these conversations (`_claim`)
_WHOSE = re.compile(r"_(SESSION|THREAD|PANE|TAB)_ID$|^TMUX_PANE$")  # what says of a process which window it belongs to
# Where each harness keeps a conversation, below the home folder. `%s` is its session id.
_KEPT = (
    ".claude/projects/*/%s.jsonl",
    ".codex/archived_sessions/rollout-*%s.jsonl",
    ".codex/sessions/*/*/*/rollout-*%s.jsonl",
)
_MARK = re.compile(
    r"(?P<sid>[0-9a-f]{8}-[0-9a-f-]{27})\.jsonl(?:\.zst)?"
    r"(?P<end>\.(?P<step>moved|closing|back)-(?P<server>.+)"
    r"-(?P<space>\w+)\.(?P<tab>\w+)\.(?P<pane>\w+)\.(?P<when>\d+))$")
_SAFE_PATH = re.compile(r"[\w./-]+")
# Of what a retire waits on, the reasons that say it could not see; the others say what the window still has to do.
_UNSEEN = re.compile(r"unknown|unavailable|unverified|unclassified|no-answer|protocol-error")
_TURN = re.compile(r"agent-(working|blocked|unknown)-")
_NOTHING = hashlib.sha256(b"").hexdigest()

# Who is logged in, as each harness says it itself. Only a hash of the name leaves a server.
_CODEX_ACCOUNT = (
    {"id": 1, "method": "initialize", "params": {"clientInfo": {"name": "hearting", "version": "1"}}},
    {"method": "initialized"},
    {"id": 2, "method": "account/read", "params": {"refreshToken": False}},
)
_LOGIN = {
    "claude": """claude auth status < /dev/null | grep -oE '"(email|orgId)": *"[^"]+"' | sort | sha256sum""",
    # It answers only while its input stays open. (Inside `$( )` bash runs a `coproc` only in this long form.)
    "codex": """coproc COPROC { exec codex app-server; }
printf '%%s\\n' %s >&${COPROC[1]}
said=$(timeout 20 grep -m1 '"id":2' <&${COPROC[0]})
kill $COPROC_PID
echo "$said" | grep -oE '"(type|email)":"[^"]+"' | sort | sha256sum"""
             % " ".join(shlex.quote(json.dumps(row)) for row in _CODEX_ACCOUNT),
}
_LOGIN_COMMAND = {"claude": "claude auth login", "codex": "codex login"}

# What tells a folder from another one of the same name: its place on a network disk, else its commit and changes.
_FOLDER = """cd %s && {
  disk=$(df -P . | awk 'END {print $1}')
  case $disk in
    *:*|//*) echo "$disk"; stat -c %%i . ;;
    *) git --no-optional-locks rev-parse HEAD && git --no-optional-locks status --porcelain -uno ;;
  esac
} | sha256sum"""


class _Stopped(Exception):
    """A step that did not come through; its text is for the person."""


@dataclasses.dataclass(eq=False)
class _Window:
    """One conversation and the window it is in, or was in before an earlier run closed it."""
    harness: str
    sid: str
    pane: str
    tab: str
    live: bool               # its window is open here
    asks: bool = False       # the command was typed by the agent in it, so its turn lasts until the command has ended
    elsewhere: bool = False  # it has no window here, and yet a process has its session
    label: str = ""          # of its tab
    space: str = ""          # the name of its workspace
    name: str = ""
    shown: str = ""
    cwd: str = ""
    file: str = ""           # the file here as it is named now, below the home folder
    base: str = ""           # its real name, the same on both servers
    gone: str = ""           # the end of the name it was let go under here, or ""
    held: str = ""           # the end of the name its copy has there
    asked: bool = False      # a hand-over may have reached the other server
    there: bool | None = False  # the other server took it; None: nobody could say
    onward: str = ""         # the server it went on to from there
    stays: list = dataclasses.field(default_factory=list)  # registered work that this server keeps
    under: set = dataclasses.field(default_factory=set)    # the sessions it supervises
    over: set = dataclasses.field(default_factory=set)     # the sessions that supervise it

    @property
    def side(self):
        """The folder Claude keeps beside the file, under the same name."""
        return self.base.split(".jsonl")[0]

    @property
    def movable(self):
        return self.harness != "opencode" and bool(self.file and self.cwd)

    @property
    def who(self):
        return self.harness, self.sid

    @property
    def address(self):
        return "%s:%s" % self.who

    @property
    def place(self):
        """``w1.t2.p3``: the window, as the names say it."""
        return "%s.%s" % (self.tab.replace(":", "."), self.pane.split(":")[-1])


# --- commands on either server ---------------------------------------------

def _run(host, command, text="", seconds=120):
    """One bounded shell command in the home folder of a server; ``host`` None is this one."""
    return peer_servers._hosts_module().remote(
        host or {"ssh_host": "local"}, 'cd; export PATH="$HOME/.local/bin:$PATH"; ' + command,
        timeout=seconds, input=text, options=peer_servers.SSH_OPTIONS)


def _must(done):
    if done.returncode:
        said = (done.stderr or done.stdout or "").strip().splitlines()
        raise _Stopped(said[-1] if said else "exit %d" % done.returncode)
    return done


def _list(sid="*", end="*"):
    """Shell: the files of a conversation by the end of their names; without a session id, of every one."""
    return "printf '%%s\\n' %s" % " ".join(at % sid + end for at in _KEPT)


def _rename(old, new):
    """Shell: rename a file or folder when it is there. ``mv -T`` never puts a folder inside another one."""
    return "{ [ ! -e %s ] || mv -T %s %s; }" % (old, old, new)


def _lift(window, end):
    """Shell: give a conversation its real name, once or not at all: ``ln`` replaces no file."""
    kept = window.base + end
    return "%s && ln %s %s && rm %s" % (_rename(window.side + end, window.side), kept, window.base, kept)


def _codex(verb, sid):
    """Shell: ``codex archive`` or ``unarchive``, by the shared service when one runs."""
    return "{ codex %s --remote unix:// %s || codex %s %s; }" % (verb, sid, verb, sid)


def _until(check, seconds):
    end = time.monotonic() + seconds
    while not (done := check()) and time.monotonic() < end:
        time.sleep(1)
    return done


# --- what the names say ----------------------------------------------------

def _real(names):
    """The names a harness opens a conversation by: they make a server its home."""
    return [name for name in names if name.endswith((".jsonl", ".zst"))]


def _marks(names, step):
    """The names that say ``step`` ("moved", "closing" or "back"), oldest first."""
    marks = [mark for mark in map(_MARK.search, names) if mark and mark["step"] == step]
    return sorted(marks, key=lambda mark: int(mark["when"]))


def _took(window, names):
    """Whether these names of the other server say that it took the conversation after it was let go here.

    It may have let the conversation go to a third server since; an older ``.moved-`` name is from an earlier stay."""
    let_go = int(window.gone.rsplit(".", 1)[1])
    later = [mark for mark in _marks(names, "moved") if int(mark["when"]) > let_go]
    if later and not _real(names):
        window.onward = later[-1]["server"]
    return bool(_real(names) or later)


def left(harness, sid):
    """Whether this conversation went on to another server, or its window is being closed for that right now.

    Then what is kept here for it is still its own: nobody ended it. One that came back has its real name again."""
    kept = {"claude": _KEPT[0], "codex": _KEPT[1]}.get(harness)
    names = [str(path) for path in Path.home().glob(kept % glob.escape(sid) + "*")] if kept and sid else []
    if harness == "codex" and names:  # its real name is in the other folder while it can be opened
        names += [str(path) for path in Path.home().glob(_KEPT[2] % glob.escape(sid) + "*")]
    moved, closing = _marks(names, "moved"), _marks(names, "closing")
    if moved and not _real(names):
        return True
    return bool(closing) and int(closing[-1]["when"]) > (int(moved[-1]["when"]) if moved else 0)


# --- which windows ---------------------------------------------------------

def _seat(pane, panes, endpoint, sessions):
    """``(harness, session id)`` in a window; the id is "" when nobody can say.

    One that was put into another tab has a new number there, and its process still says the old one. It is known by
    the conversation Herdr names for it, when that session lives here and no window has its old number now."""
    seat, _why = peer_address.window_seat(pane["pane_id"], endpoint, sessions)
    said = pane.get("agent_session") or {}
    named = (said.get("agent"), said.get("value"))
    old = {row["env"].get("HERDR_PANE_ID") for row in sessions if (row["harness"], row["sid"]) == named}
    if not seat and len(old) == 1 and not old & {None, *(one["pane_id"] for one in panes)}:
        seat, _why = peer_address.window_seat(*old, endpoint, sessions)
        seat = seat if seat and seat[:2] == named else None
    return seat[:2] if seat else (pane["agent"], "")


def _open_windows(steward):
    """``(windows, what is meant without an address)``: the agent windows of this server's Herdr, each with its own
    session, and the tab of the one whose session typed the command.

    A shell without a living session means its own tab. (A command of Codex's shared service inherits the window that
    once started the service: with a session, what the environment says of a window counts for nothing.)"""
    surface = steward._herdr_surface()
    rows, label = {}, {}
    for what in ("pane", "tab", "workspace"):
        rows[what] = surface._result(what, "list").get(what + "s") or []
        label.update((row[what + "_id"], row.get("label") or "") for row in rows[what])
    # (A command that a window is just starting is, for a moment, a second process of its harness without a session.)
    sessions, endpoint = [row for row in peer_address.native_sessions() if row["sid"]], peer_address.caller_endpoint()
    windows, me = [], steward._current_session_identity()[::-1]
    for pane in rows["pane"]:
        if not pane.get("agent"):
            continue
        harness, sid = _seat(pane, rows["pane"], endpoint, sessions)
        windows.append(_Window(
            harness, sid, pane["pane_id"], pane["tab_id"], True,
            asks=bool(sid) and (harness, sid) == me, label=label.get(pane["tab_id"], ""),
            space=label.get(pane.get("workspace_id"), ""), name=pane.get("name") or "",
            cwd=pane.get("foreground_cwd") or pane.get("cwd") or ""))
    tabs = [window.tab for window in windows if window.asks]
    if not tabs and all(peer_address.presence(harness, sid) == "absent"
                        for harness, (sid, _name) in session_identity.session_ids().items()):
        tabs = [pane["tab_id"] for pane in rows["pane"] if pane["pane_id"] == os.environ.get("HERDR_PANE_ID")]
    return windows, tabs[0] if tabs else ":".join(me) if me[1] else "-"


def _windows_of(marks):
    """The windows that these names say a conversation left."""
    return [
        _Window("claude" if mark.string.startswith(".claude") else "codex", mark["sid"],
                "%s:%s" % (mark["space"], mark["pane"]), "%s:%s" % (mark["space"], mark["tab"]), False)
        for mark in marks]


def _closed_windows(names, server):
    """``(let go, closing, back)``: windows this command closed before, by the names of the conversations here."""
    home = {name.split(".jsonl")[0][-36:] for name in _real(names)}
    moved = _marks(names, "moved")
    let_go = {mark["sid"]: int(mark["when"]) for mark in moved}
    return (
        # A conversation that came home again was let go in an earlier stay.
        _windows_of(mark for mark in moved if mark["server"] == server and mark["sid"] not in home),
        _windows_of(mark for mark in _marks(names, "closing")
                    if mark["sid"] in home and int(mark["when"]) > let_go.get(mark["sid"], 0)),
        _windows_of(_marks(names, "back")))


def _choose(open_now, targets, server):
    """``(windows, strangers)``: one for each conversation the addresses name, and the addresses that name none."""
    by_sid = {window.sid: window for window in open_now if window.sid}
    let_go, closing, back = _closed_windows(_run(None, _list()).stdout.split(), server)
    chosen, strangers = {}, []
    for target in targets:
        sid = (peer_address.resolve(target)[0] or {}).get("session_id")

        def named(windows):
            return [by_sid.get(window.sid, window) for window in windows
                    if target in (window.pane, window.tab) or sid and window.sid == sid]

        found = named(open_now)
        if found:
            # Windows are closed before any name is taken off: beside an open one there are only those being closed.
            found += named(closing)
        else:
            found = named(let_go + closing) + [window for window in named(back) if window.live]
        if not found:
            strangers.append(target)
        chosen.update((window.sid or window.pane, window) for window in found)
    return list(chosen.values()), strangers


def _locate(steward, window, server):
    """Fill in what the conversation's names here say. ``file`` stays empty when this move cannot be about it."""
    alias = steward.peer_message.peer_alias(window.harness, window.sid)
    window.shown = "%s %s" % (window.pane if alias == "[?]" else alias, window.harness.capitalize())
    window.elsewhere = not window.live and peer_address.presence(window.harness, window.sid) != "absent"
    names = _run(None, _list(window.sid)).stdout.split() if window.sid else []
    let_go = _marks(names, "moved")
    if _real(names):
        name = _real(names)[0]
    elif let_go:
        if let_go[-1]["server"] != server:
            return  # it is on another server
        name, window.gone = let_go[-1].string, let_go[-1]["end"]
    else:
        return
    if not _SAFE_PATH.fullmatch(name):
        return
    window.file, window.base = name, name[:len(name) - len(window.gone)]
    if window.base.startswith(".codex/sessions/"):
        window.base = ".codex/archived_sessions/" + os.path.basename(window.base)
    window.asked = bool(window.gone)
    said = re.search(r'^"cwd":".*"$', _run(None, "grep -m1 -oE '\"cwd\":\"[^\"]*\"' " + name).stdout, re.M)
    if said:  # (a compressed file does not say it: then the folder its window is in stands)
        window.cwd = json.loads("{%s}" % said[0])["cwd"]


# --- what keeps them here --------------------------------------------------

def _find(window):
    """What another server's ``peer-steward __arrive`` answers with the session, while it is open there."""
    return {"schema": 1, "op": "find", "address": window.address, "session": [window.harness, window.sid]}


def _look(host, windows, before=()):
    """What a server has for every check, in one call that writes nothing. ``before``: windows of an earlier move.

    ``{what: its answer}``, or the reason why there is no answer."""
    asks = {"free": "df -Pk . | awk 'END {print $4}'", "spaces": "herdr workspace list"}
    for window in before:
        asks["names " + window.sid] = _list(window.sid)
    for window in windows:
        asks["login " + window.harness] = _LOGIN[window.harness]
        asks["folder " + window.cwd] = _FOLDER % shlex.quote(window.cwd)
        asks["names " + window.sid] = _list(window.sid)
        asks["open " + window.sid] = "pgrep -u $(id -u) -a 'claude|codex|node' | grep -F -- 'resume %s'" % window.sid
        asks["size " + window.sid] = "du -skc %s %s | awk 'END {print $1}'" % (window.file, window.side + window.gone)
        if host:
            asks["hearting"] = ("hearting run peer-steward __arrive 2>&1 <<< "
                                + shlex.quote(json.dumps(_find(window))))
    script = ["printf '%%s\\t%%s\\n' %s \"$( (%s) 2> /dev/null | tr '\\n' ' ')\"" % (shlex.quote(what), ask)
              for what, ask in asks.items()]
    done = _run(host, "\n".join([*script, "printf 'end\\t'"]))
    answers = dict(line.split("\t", 1) for line in done.stdout.splitlines() if "\t" in line)
    return answers if "end" in answers else peer_servers._why(done)


def _waits_on(steward, window):
    """``(reason, work)``: what the window's exit would wait on. What could only not be seen is looked at again.

    Registered work that goes on without the window keeps nothing here: ``window.stays`` names it."""
    identity = {"harness": window.harness, "session_id": window.sid, "pane": window.pane,
                "server": steward._HERDR_SESSION}
    for look in range(1, LOOKS + 1):
        work, window.stays = [], []
        reason = steward.window_waits_on(identity, blockers=work, stays=window.stays)
        if window.asks and _TURN.match(reason):
            reason = _besides_its_turn(steward, window, work)
        if look == LOOKS or not _UNSEEN.search(reason):
            return reason, work
        time.sleep(LOOK_AGAIN_SECONDS)


def _besides_its_turn(steward, window, work):
    """What the window that asks would wait on but for the turn that runs this very command: ``window_waits_on``'s other
    checks, its screen among them."""
    _state, ident, *_ = steward._retire_target(window.pane)
    ready = steward._pane_readiness(
        window.pane, "idle", expected_harness=window.harness, expected_pane=window.pane, purpose="retire",
        expected_sid=window.sid, target_observation=("idle", ident), stays=window.stays)
    work.extend(ready.blockers)
    if ready.state != "ready":
        return ready.reason
    seen = steward._retire_foreground(window.pane, window.harness)
    return (steward._retire_screen_reason(window.pane, window.harness, steward._retire_seat(seen)) if seen
            else "foreground-unverified")


def _staying(window, server, t):
    """What becomes of the registered work this window leaves here, each a line; a route is named in one of them."""
    named = set()
    for key, which in (("session_move.stays", lambda work: work.process == "live"),
                       ("session_move.unread", lambda work: work.delivery),
                       ("session_move.unsure", lambda work: work.process != "quiescent"),
                       ("session_move.rests", lambda work: True)):
        names = sorted({work.route_id or work.attempt_id for work in window.stays if which(work)} - named)
        named.update(names)
        if names:
            yield t(key, server=server, work=", ".join(names[:5]) + (" … (%d)" % len(names) if names[5:] else ""))


def _beside(line, below):
    """What else runs in the shell of this very command (``line``: from the command up to that shell, which may have
    become the command by ``exec``), less what only reads what the command prints (``| tail``): that ends with it."""
    def pipe(pid, end):
        link = process_row._linux_link(pid, "fd/%d" % end) or ""
        return {link} if link.startswith("pipe:") else set()

    beside = [pid for above in line for pid in below.get(above, ()) if pid not in line
              and (process_row.row(pid) or {"state": "Z"})["state"] != "Z"]  # (the look's own `ps` has ended by now)
    printed = pipe(line[0], 1) | pipe(line[0], 2)
    while readers := [pid for pid in beside if pipe(pid, 0) & printed]:
        printed = printed.union(*(pipe(pid, 1) for pid in readers))
        beside = [pid for pid in beside if pid not in readers]
    return beside


def _programs(window):
    """What the conversation's own command tool started and what still runs below its harness, by name and minutes.

    Nobody registered it and it would end with the window. (Hearting's waiting hooks are not run by that tool.) This
    very command is not one of them."""
    peer_address._tools_path()
    from fleet.collectors import procscan
    tree = procscan.proc_tree()
    below, line = procscan.children_index(tree), [os.getpid()]
    while line[-1] in tree:
        line.append(tree[line[-1]][0])
    if window.harness == "claude":
        own = [pid for row in peer_address.native_sessions() if (row["harness"], row["sid"]) == ("claude", window.sid)
               for pid in below.get(row["pid"], ())
               if pid in line or any("/shell-snapshots/" in word for word in procscan._read_argv(pid) or ())]
    else:  # the shared service runs the commands of every window; each command knows its conversation
        own = [pid for pid, (parent, _age, comm) in tree.items()
               if parent in tree and tree[parent][2].startswith("codex") and not procscan._exec_is_helper(pid, comm)
               and procscan.read_environ(pid).get("CODEX_THREAD_ID") == window.sid]
    names = []
    for shell in set(own).intersection(line):
        own.remove(shell)
        own += _beside(line[:line.index(shell) + 1], below)
    for pid in own:
        age = tree[pid][1]
        while below.get(pid):
            pid = below[pid][0]
        words = procscan._read_argv(pid) or [tree[pid][2]]        # (of the rest only a script's name: it may hold a secret)
        words = words[:1] + [word for word in words[1:3] if word.endswith((".py", ".sh", ".js"))][:1]
        names.append("%s (%d min)" % (" ".join(map(os.path.basename, words)), age // 60))
    return ", ".join(names)


def _open_duties(store):
    """The duties that are open, by their index where it is current, else by reading every one.

    (``ObligationStore.list`` mends the index on the way, and a dry run changes nothing.)"""
    root = store._obligations_fd()
    if root is None:
        return
    with contextlib.ExitStack() as opened:
        opened.callback(os.close, root)
        index = store._active_directory_fd(root)
        names = [".rebuild"]
        if index is not None:
            opened.callback(os.close, index)
            names = os.listdir(index)
        if (".rebuild" in names or any(name.startswith(".pending-") for name in names)
                or store._read_active_generation(index) != store._root_generation(root)):
            yield from store._read_active_without_index(root).values()
            return
        for name in names:
            with contextlib.suppress(OSError, ValueError):
                if not name.startswith(".") and (duty := store.get(name)):
                    yield duty


def _letters(steward, window):
    """How many messages somebody here still has to bring to this session: an open duty names each. Nobody brings the
    others. This only reads: a list of the session's messages would write its index."""
    from peer_read_context import PeerReadContext
    message, store = steward.peer_message, steward.peer_obligations.ObligationStore()
    me, look, count = {"harness": window.harness, "session_id": window.sid}, PeerReadContext(one_lineage_look=True), 0
    named = {said.get(key) for duty in _open_duties(store) if duty["state"] not in ("complete", "cancelled")
             for said in (duty["intent"], duty.get("observation") or {}) for key in ("ref", "transfer_ref")}
    for ref in named - {None}:
        with contextlib.suppress(OSError, ValueError):  # one that cannot be read is on no list either
            row = message._read_pending(ref, roots=[store.state_root], state_root=store.state_root)
            count += bool(row and row["state"] != "received" and message._same_transfer_session(
                message.pending_delivery_recipient(row, read_context=look, asker=me), me)
                and not message._delivery_over(row))
    return count


def _in_words(steward, reason):
    """What a window waits on, in the words its retire has for that, without what those say to do about a retire. A
    reason that has no words stays as it is."""
    words = re.split("[.;] ", steward._retire_wait_detail(reason))[0]
    return reason if words.endswith(reason) else words


def _busy(steward, window, t):
    """What an open window still has to do here, each a line."""
    programs = _programs(window)
    if programs:
        yield t("session_move.no.programs", programs=programs)
    waits, work = _waits_on(steward, window)
    if work:
        yield t("session_move.no.work", work=", ".join(sorted({route or attempt for attempt, route, _why in work})))
    elif waits:
        yield t("session_move.no.busy", reason=_in_words(steward, waits))
    letters = _letters(steward, window)
    if letters:
        yield t("session_move.no.letters", count=letters)


def _why_not(steward, windows, here, there, own, server, t):
    """Everything that keeps these windows here, as lines for the person."""
    silent = [(name, answer) for name, answer in ((server, there), (own, here)) if isinstance(answer, str)]
    if silent:
        return ["%s - %s" % (name, peer_servers.words(answer)) for name, answer in silent]
    if not windows:
        return []
    lines = []
    if peer_servers._ANSWER not in there["hearting"]:
        reason = "hearting-too-old" if "invalid choice" in there["hearting"] else "no-hearting-there"
        lines.append("%s - %s" % (server, peer_servers.words(reason)))
    if not there["spaces"].startswith("{"):
        lines.append(t("session_move.no.herdr", server=server))
    free = int(there["free"])
    if free < SPARE_KB + sum(int(here["size " + window.sid]) for window in windows):
        lines.append(t("session_move.no.disk", server=server, free="%.1f" % (free / (1 << 20))))
    for harness in sorted({window.harness for window in windows}):
        mine, theirs = here["login " + harness], there["login " + harness]
        if _NOTHING in theirs or mine != theirs:
            lines.append(t("session_move.no.login" if _NOTHING in theirs else "session_move.no.account",
                           server=server, harness=harness.capitalize(), command=_LOGIN_COMMAND[harness]))
    for window in windows:
        why = []
        mine, theirs = here["folder " + window.cwd], there["folder " + window.cwd]
        if not theirs or _NOTHING in theirs or mine != theirs:
            why.append(t("session_move.no.folder", server=server, folder=window.cwd))
        if _real(there["names " + window.sid].split()) and not window.gone:
            why.append(t("session_move.no.twice", server=server))
        if window.elsewhere:
            why.append(t("session_move.no.elsewhere"))
        if window.live:
            why += _busy(steward, window, t)
        lines += ["%s - %s" % (window.shown, line) for line in why]
    return lines


# --- who supervises whom ---------------------------------------------------

def _relate(steward, windows, server):
    """Fill in who supervises these windows and whom they supervise, told apart as the screen and a release do. The
    windows at the other end of it that an earlier move brought to that server."""
    import dispatch_seat_handover as handover
    before = {window.who: window for window in _closed_windows(_run(None, _list()).stdout.split(), server)[0]}
    known = {**before, **{window.who: window for window in windows}}
    named, graph, sessions = steward._named_among(list(known)), handover.lineage_graph(), peer_address.native_sessions()
    for role in handover.resolved_steward_relations():
        holder = role["holder"]["harness"], role["holder"]["sid"]
        if holder not in known and peer_address.presence(*holder, sessions=sessions) == "absent":
            continue  # one that ended supervises nobody
        for entry in role["targets"]:
            target = named(entry) or (entry.get("harness"), entry.get("session_id"))
            if target[1] and target not in known and peer_address.presence(*target, sessions=sessions) == "absent":
                target = target[0], handover._chain_end(graph, *target)[0]
            if holder in known:
                known[holder].under.add(target)
            if target in known:
                known[target].over.add(holder)
    moving = {window.who for window in windows}
    before = [window for who, window in before.items() if who not in moving and moving & (window.under | window.over)]
    for window in before:
        _locate(steward, window, server)
    return [window for window in before if window.gone and not window.elsewhere]


def _apart(steward, windows, there):
    """The living sessions here at the other end of these windows' supervision, by name; not the ones ``there``."""
    others, sessions = set().union(*(window.under | window.over for window in windows)) - there, peer_address.native_sessions()
    return sorted(steward.peer_message.peer_alias(*other) for other in others
                  if other[1] and peer_address.presence(*other, sessions=sessions) != "absent")


def _name_started(steward):
    """A session that had no ID yet when its steward started it is on that list by its process alone, which ends with
    its window: what the steward check fills in at its next pass is filled in now."""
    import dispatch_seat_handover as handover
    check = steward._steward_check_module()
    rows = check._role_rows(check._collector())
    for role in handover.resolved_steward_relations():
        if any(check._started_anchor_sid(entry, rows) for entry in role["targets"]):
            check._complete_started_targets(role["holder"]["harness"], role["holder"]["sid"], rows)


def _stewards_first(windows):
    """In the order they are closed: the end of a window wakes the one that watches it, unless that is closed by then."""
    waiting = list(windows)
    while waiting:
        window = next((one for one in waiting if not any(one.who in other.under for other in waiting)), waiting[0])
        waiting.remove(window)
        yield window


def _hand_role(host, role):
    """The other server takes over what one session supervises, and says so."""
    answer = peer_servers.ask(host, {"schema": 1, "op": "supervise", "address": ":".join(role["steward"]), **role}, CARRY_SECONDS)
    if not answer.get("supervised"):
        raise _Stopped(peer_servers.words(answer.get("unanswered") or answer.get("reason") or "server-answer-unreadable"))


def _carry_roles(steward, host, there):
    """Bring along what these sessions, all on that server now, supervise of each other. Why that did not come all
    the way, or ``""``: the rest of it is still here then, and the same command finishes it."""
    why = ""
    for who in sorted(there):
        try:
            role = steward.supervision_of(who, there - {who})
            if role:
                _hand_role(host, role)
                steward.supervision_left(role)
        except Exception as stop:  # noqa: BLE001 - whatever it was, the conversations are there and get opened
            why = str(stop) or type(stop).__name__
    return why


def _announce(host, windows, own, server, t):
    """The next thing each of them is told there says, once, that it came: the last its conversation knows is that it
    was to go. It opens no turn, and nobody waits for it: an older release there leaves it out."""
    came = []
    for window in windows:
        when = window.gone.rsplit(".", 1)[1]
        came.append([*window.who, when, t("session_move.came", own=own, server=server,
                                          time=time.strftime("%m-%d %H:%M", time.localtime(int(when))))])
    peer_servers.ask(host, {"schema": 1, "op": "came", "address": own, "came": came}, CARRY_SECONDS)


# --- the steps -------------------------------------------------------------

def _hold(host, windows, own, now):
    """Give each copy there the name of this run. What an earlier run left there goes on under it."""
    script = []
    for window in windows:
        window.held = ".moving-%s-%s.%d" % (own, window.place, now)
        script.append("mkdir -p " + os.path.dirname(window.base))
        for name in (window.side, window.base):
            script.append("for old in %s.moving-%s-*; do %s; done" % (name, own, _rename("$old", name + window.held)))
        # The folder of a hand-over that stopped before its file came.
        script.append("[ -e %s ] || %s" % (window.base, _rename(window.side, window.side + window.held)))
    if script:
        _must(_run(host, "; ".join(script)))


def _send(host, window):
    """Bring the copy there up to date: only what is missing is sent."""
    *ssh, to = peer_servers._hosts_module().ssh_prefix(host, peer_servers.SSH_OPTIONS)
    pairs = [(window.file, window.base + window.held)]
    if (Path.home() / (window.side + window.gone)).is_dir():
        pairs.append((window.side + window.gone + "/", window.side + window.held + "/"))
    for source, goal in pairs:
        _must(subprocess.run(
            ["rsync", "-a", "--partial", "--timeout=60", "-e", shlex.join(ssh), source, "%s:%s" % (to, goal)],
            cwd=Path.home(), capture_output=True, text=True))


def _is_free(window):
    """No process has the session."""
    return peer_address.presence(window.harness, window.sid) == "absent"


def _notes(window):
    """The names here that say this command is closing the window, or that it is back: links to the file."""
    marks = [(path, _MARK.search(str(path))) for path in (Path.home() / window.base).parent.glob("*%s*" % window.sid)]
    return [path for path, mark in marks if mark and mark["step"] in ("closing", "back")]


def _note_closing(window, server, now):
    _drop_notes(window)
    path = Path.home() / window.base
    path.parent.mkdir(parents=True, exist_ok=True)
    os.symlink(path.name, "%s.closing-%s-%s.%d" % (path, server, window.place, now))


def _note_back(window):
    for path in _notes(window):
        path.rename(str(path).replace(".closing-", ".back-"))


def _drop_notes(window):
    for path in _notes(window):
        path.unlink()


def _close(steward, window, server, now):
    """The window's normal exit, until no process has the session. A signal waits, so that its end is known."""
    t = ui_text.translator()
    programs = _programs(window)
    if programs:  # started since the look
        raise _Stopped("%s - %s" % (window.shown, t("session_move.no.programs", programs=programs)))
    _note_closing(window, server, now)
    came = []
    _on_signal(lambda *_: came.append(True))
    said = subprocess.run([*_STEWARD, "retire", window.pane], capture_output=True, text=True,
                          start_new_session=True).stdout  # nor does a Ctrl-C in this terminal reach it
    exiting = "retired=true" in said or "pending=true" in said
    gone = _until(lambda: _is_free(window), CLOSE_SECONDS if exiting else 0)
    booked = re.search(r"request_id=(\S+)", said)
    if booked and not gone:  # a window that stays must not close by itself later
        duty = steward.peer_obligations.ObligationStore().update(
            booked[1], state="cancelled", cleanup="complete", expected_phases={"waiting"},
            observation={"phase": "cancelled", "reason": "session-move-stopped"})
        if duty["state"] != "cancelled":  # its exit keys are sent already: it does close
            gone = _until(lambda: _is_free(window), EXIT_SECONDS)
            if not gone:  # nobody answers a late question of its harness by ending what runs in it
                duty = steward.peer_obligations.ObligationStore().update(
                    booked[1], state="cancelled", cleanup="complete", expected_phases={"waiting", "exit-requested"},
                    observation={"phase": "cancelled", "reason": "session-move-stopped"})
        said += " " + str((duty.get("observation") or {}).get("reason") or "")
    _on_signal(signal.default_int_handler)
    if not gone:
        _, declined, tasks = said.partition("retire-declined-background-work stopped-background=")
        if declined:  # its harness asked about what still runs in it, and it was left open
            lines = json.JSONDecoder().raw_decode(tasks)[0]
            named = [line for line in lines if " · " in line] or lines
            raise _Stopped("%s - %s" % (window.shown, t("session_move.no.programs", programs=", ".join(named))))
        raise _Stopped("%s: %s" % (window.shown, " ".join(said.split())))
    window.live = False
    if came:
        raise KeyboardInterrupt


def _let_go(window, server, number):
    """Take the real name off, once no process has the session or holds the file."""
    if window.file != window.base:
        _must(_run(None, _codex("archive", window.sid)))
        window.file = window.base
    path = os.path.realpath(Path.home() / window.base)
    holders = "ls -l $(ls -d /proc/[0-9]*/fd | grep -vx /proc/%d/fd) 2> /dev/null | grep -F -- %s" % (
        os.getpid(), shlex.quote("-> " + path))  # (this process keeps it open for its lock)
    if not _until(lambda: _is_free(window) and path not in _run(None, holders).stdout, CLOSE_SECONDS):
        raise _Stopped("%s: %s" % (window.shown, path))
    window.gone = ".moved-%s-%s" % (server, number)
    window.file = window.base + window.gone
    _must(_run(None, "mv -n -T %s %s && %s" % (
        window.base, window.file, _rename(window.side, window.side + window.gone))))
    _drop_notes(window)


def _ask(host, window, command, text=""):
    """Run a command there, then ask whether that server took the conversation. None: no answer came."""
    said = _run(host, "{ %s; } > /dev/null 2>&1; %s; echo asked" % (command, _list(window.sid)), text, SEND_SECONDS)
    lines = said.stdout.splitlines()
    return _took(window, [line for line in lines if window.sid in line]) if lines[-1:] == ["asked"] else None


def _hand_over(host, window):
    """The other server checks its copy, byte for byte, and gives it the real name."""
    files = [window.file]
    if (Path.home() / (window.side + window.gone)).is_dir():
        files.append(window.side + window.gone)
    sums = _must(_run(None, "find %s -type f -exec sha256sum {} +" % " ".join(files), seconds=SEND_SECONDS)).stdout
    window.asked = True
    window.there = _ask(host, window, "sha256sum --quiet -c - && " + _lift(window, window.held),
                        sums.replace(window.gone, window.held))


def _settle(host, window, own, server):
    """After a stop: the other server took the conversation, or it gets its name back here, or nobody can say (None)."""
    if window.asked and not window.there:
        # A hand-over still on its way, this run's or an earlier one's, finds no copy under its name any more.
        withdrawn = window.base + ".moving-%s-%s.0" % (own, window.place)
        window.there = _ask(host, window, "for old in %s.moving-%s-*; do %s; done" % (
            window.base, own, _rename("$old", withdrawn)))
    if window.gone and window.there is False:
        _note_closing(window, server, time.time())  # until its window is open here again
        _run(None, _lift(window, window.gone))
    if window.live or window.elsewhere:
        _drop_notes(window)


# --- opening them ----------------------------------------------------------

def _is_open(host, window):
    if host is None:
        return peer_address.presence(window.harness, window.sid) == "present"
    return "found" in peer_servers.ask(host, _find(window), peer_servers.FIND_SECONDS)


def _herdr(host, *words):
    """What that server's Herdr answers; ``{}`` when it does not."""
    try:
        return json.loads(_run(host, shlex.join(["herdr", *words])).stdout.strip().splitlines()[-1])["result"]
    except (IndexError, KeyError, ValueError):
        return {}


def _new_tab(host, window):
    """The one empty window of a new tab with this window's tab name, in the workspace of the same name; or ``""``."""
    folder = os.path.basename(window.cwd)
    space, tab = window.space or folder, window.label or folder
    rows = _herdr(host, "workspace", "list").get("workspaces") or []
    known = [row["workspace_id"] for row in rows if row.get("label") == space]
    if known:
        made = _herdr(host, "tab", "create", "--workspace", known[0], "--label", tab, "--cwd", window.cwd, "--no-focus")
    else:
        made = _herdr(host, "workspace", "create", "--label", space, "--cwd", window.cwd, "--no-focus")
        if made:
            _herdr(host, "tab", "rename", made["tab"]["tab_id"], tab)
    return made["root_pane"]["pane_id"] if made else ""


def _start(host, window, place):
    """Open one conversation by that server's own ``peer-steward start``; what it printed."""
    # The session that types this command starts no window of its own by it, so it does not supervise this one.
    steps = ["unset $(env | grep -oE '^[A-Z_]*_(SESSION|THREAD)_ID')"]
    if window.harness == "codex":
        steps.append(_codex("unarchive", window.sid))
    steps.append(shlex.join([
        "hearting", "run", "peer-steward", "start", window.name or "%s-%s" % (window.harness, window.sid[-8:]),
        "--kind", window.harness, *place, "--cwd", window.cwd, "--",
        "--resume" if window.harness == "claude" else "resume", window.sid]))
    return _run(host, "; ".join(steps)).stdout


def _open(host, windows, started, say, t):
    """Open conversations: on the other server beside each other in one new tab, here again in the tab they were in.
    The ones that did not come up.

    The first window of each harness and folder goes first, and the next one waits until it is there: what a person
    has to press in it (the folder's trust) is then asked once. ``started``: those another run opened already."""
    def is_up(window):
        up = _is_open(host, window)
        if up and host is None:
            _note_back(window)
        return up

    firsts, others, kinds = [], [], set()
    for window in windows:
        if window.sid not in started and not is_up(window):
            kind = (window.harness, window.cwd)
            (others if kind in kinds else firsts).append(window)
            kinds.add(kind)
    beside = {}  # a window to open the next one beside, by the tab it was in here; there they share one
    if firsts and host is None:
        beside = {row["tab_id"]: row["pane_id"] for row in _herdr(None, "pane", "list").get("panes") or []}
    for window in firsts + others:
        tab = window.tab if host is None else ""
        place = ["--beside", beside.get(tab)]
        if tab not in beside:
            beside[tab] = _new_tab(host, window)
            place = ["--pane", beside[tab]]
        if not beside[tab]:
            break
        said = _start(host, window, place)
        trust = "native-trust-wait" in said
        if trust:
            say(t("session_move.trust", window=window.shown, folder=window.cwd))
        if "started=true" in said:
            up = _until(lambda: is_up(window), TRUST_SECONDS if trust else OPEN_SECONDS)
            if trust and not up:
                break  # each further window would only ask the same
    left = list(windows)

    def all_up():
        left[:] = [window for window in left if not is_up(window)]
        return not left

    _until(all_up, LATE_SECONDS)  # a window its own command gave up after half a minute may come up all the same
    return left


# --- the command -----------------------------------------------------------

def _shown(windows):
    return ", ".join(window.shown for window in windows)


def _say(line):
    with contextlib.suppress(OSError, ValueError):  # the terminal may be gone; the conversations still get settled
        print(line, flush=True)


def _on_signal(handler):
    for number in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        signal.signal(number, handler)


def _load_steward():
    spec = importlib.util.spec_from_file_location("_move_steward", _HERE / "peer-steward.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _go(steward, host, todo, own, server, now):
    """The steps in their order, each for every window. Seconds the first copy took."""
    began = time.monotonic()
    _hold(host, todo, own, now)
    for window in todo:
        _send(host, window)
    copied = time.monotonic() - began
    for window in _stewards_first(todo):
        if window.live:
            _close(steward, window, server, now)
    for window in todo:
        if not window.gone:
            _let_go(window, server, "%s.%d" % (window.place, now))
    for window in todo:
        _send(host, window)
    for window in todo:
        _hand_over(host, window)
    silent = any(window.there is None for window in todo)
    if silent or not all(window.there for window in todo):
        why = peer_servers.words("connection-lost") if silent else "sha256"
        raise _Stopped("%s: %s" % (why, _shown(window for window in todo if not window.there)))
    return copied


def _survey(steward, targets, server, host, dry_run, t):
    """``(windows, before, why, here, there)``: the conversations the addresses name, the ones of an earlier move that
    supervise them or are supervised by them, why any of the first is out of the question, and what each server has
    for the rest. Unless it is a dry run, nobody else moves them from this look on."""
    open_now, this_tab = _open_windows(steward)
    windows, strangers = _choose(open_now, targets or [this_tab], server)
    for window in windows:
        _locate(steward, window, server)
    movable = [window for window in windows if window.movable]
    if not dry_run and not _HELD:  # (the process left behind has them already)
        _claim(movable)
    before = []
    with contextlib.suppress(Exception):  # what cannot be read keeps no window here; `_carry_roles` says so
        before = _relate(steward, movable, server)
    with concurrent.futures.ThreadPoolExecutor() as pool:
        here, there = pool.map(lambda side: _look(side, movable, before), (None, host))
    why = [t("session_move.no.window", window=target) for target in strangers]
    why += [t("session_move.no.opencode" if window.harness == "opencode" else "session_move.no.window",
              window=window.shown) for window in windows if not window.movable]
    return movable, before, why, here, there


def _tell_and_open(steward, host, windows, todo, there, started, uncarried, copied, why, own, server, say, t):
    """Say where each conversation is now, and open it there. The exit code of the command. ``there``: the sessions
    that server has, ``uncarried``: why their supervision did not go with them."""
    back = [window for window in todo if window.there is False]
    lost = [window for window in todo if window.there is None]
    arrived = [window for window in windows if window.there and not window.onward]
    onward = [window for window in windows if window.onward]
    unopened = []
    if back:
        say(t("session_move.back", server=server, why="; ".join(why)))
        shut = [window for window in back if not window.live and not window.elsewhere]
        unopened = _open(None, shut, (), say, t)
        if unopened:
            say(t("session_move.unopened", server=own, windows=_shown(unopened)))
    for window in onward:
        say(t("session_move.onward", window=window.shown, server=server, onward=window.onward))
    if lost:
        say(t("session_move.unknown", server=server, windows=_shown(lost)))
    if arrived:
        still_shut = _open(host, arrived, started, say, t)
        unopened += still_shut
        # That server watches the runs these windows are told about from now on.
        if len(still_shut) < len(arrived) and _run(host, "hearting run resource-observers").returncode:
            say(t("session_move.watching", server=server))
        if still_shut:
            say(t("session_move.unopened", server=server, windows=_shown(still_shut)))
        else:
            say(t("session_move.done", server=server, count=len(arrived), seconds="%.0f" % copied,
                  time=time.strftime("%H:%M:%S")))
        if uncarried:
            say(t("session_move.uncarried", server=server, why=uncarried))
        left = _apart(steward, arrived, there)
        if left:
            say(t("session_move.supervision", others=", ".join(left)))
    if lost or unopened or onward or uncarried:
        return 3
    return 1 if back else 0


def move(targets, server, dry_run=False):
    """Move them and tell the person.

    0: all are open there, or they go once the window that asked has ended its answer. 1: they are here.
    3: not all are open or supervised there yet, or nobody can say where one is."""
    try:
        return _move(targets, server, dry_run, _say, ui_text.translator())
    except KeyboardInterrupt:  # nothing was changed yet, or windows were being opened: the same command goes on
        return 130
    finally:
        _free()


def _claim(windows):
    """Keep a lock on the file of each conversation until this process has settled where it is, or has ended: only one
    moves it. ``BlockingIOError``: another one does. The lock goes with the file through every name it gets."""
    for window in windows:
        path = Path.home() / window.file
        _HELD.append(os.open(path, os.O_RDWR))
        fcntl.flock(_HELD[-1], fcntl.LOCK_EX | fcntl.LOCK_NB)
        os.stat(path)  # it still has the name it was found by


def _free():
    while _HELD:
        os.close(_HELD.pop())


def _leave_behind(windows, server, say, t):
    """Leave one process that moves these conversations once the window that asked has ended its answer.

    It is no part of that window: neither its parent nor its environment says so. It takes the locks over."""
    peer_servers.end_with_test(subprocess.Popen(
        [*_BEHIND, server, ",".join(map(str, _HELD)),
         *(window.address for window in sorted(windows, key=lambda window: not window.asks))],
        env={name: value for name, value in os.environ.items() if not _WHOSE.search(name)}, cwd=Path.home(),
        pass_fds=_HELD, start_new_session=True,
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL))
    say(t("session_move.later", server=server, minutes=ANSWER_SECONDS // 60))
    return 0


def _kept(steward, addresses, server, t):
    """The first thing that still keeps one of these conversations here, as a line for the person; or ``""``.

    A look that saw nothing of a window whose session lives, or that failed, says so: there is another one."""
    try:
        windows = {window.address: window for window in _open_windows(steward)[0]}
        for address in addresses:
            window = windows.get(address)
            if not window and peer_address.presence(*address.split(":", 1)) != "absent":
                return t("session_move.no.window", window=address)
            for line in _busy(steward, window, t) if window else ():
                _locate(steward, window, server)
                return "%s - %s" % (window.shown, line)
    except Exception as unseen:  # noqa: BLE001 - whatever it was, minutes of looking do not end by one of them
        return str(unseen) or type(unseen).__name__
    return ""


def _behind(server, held, *addresses):
    """The process ``_leave_behind`` left: wait, move them, and tell the window that asked (the first) if it did not."""
    _HELD[:] = map(int, filter(None, held.split(",")))
    t, said, code, why = ui_text.translator(), [], 1, ""
    try:
        steward, end = _load_steward(), time.monotonic() + ANSWER_SECONDS
        while (kept := _kept(steward, addresses, server, t)) and time.monotonic() < end:
            why = kept
            time.sleep(1)
        if time.monotonic() < end:
            code = _move(addresses, server, False, said.append, t)
        else:  # also when they came to rest during a look that ended too late
            said.append("\n  ".join([t("session_move.refused"), kept or why]))
    except Exception as stop:  # noqa: BLE001 - nobody reads this process: the window that asked is told
        said.append(str(stop) or type(stop).__name__)
    _free()
    if code:
        subprocess.run([*_STEWARD, "prompt", addresses[0], "--body-stdin"], text=True, capture_output=True,
                       input=t("session_move.letter", server=server, said="\n".join(said)))
    return code


def _move(targets, server, dry_run, say, t):
    def refused(*reasons):
        say("\n  ".join([t("session_move.refused"), *reasons]))
        return 1

    own, others = peer_servers.servers()
    own, host = own or socket.gethostname(), others.get(server)
    if host is None:
        say("%s - %s" % (server, peer_servers.words("server-not-registered")))
        return 1
    say(t("session_move.looking", server=server))
    steward = _load_steward()

    try:
        windows, before, why, here, there = _survey(steward, targets, server, host, dry_run, t)
    except BlockingIOError:
        say(t("session_move.waiting"))
        return 1
    except OSError as stop:
        return refused(str(stop))
    answered = not isinstance(there, str)
    for window in windows + before:
        window.there = answered and bool(window.gone) and _took(window, there["names " + window.sid].split())
    beside = {window.who for window in before if window.there and not window.onward}
    todo = [window for window in windows if not window.there]
    # Everything that keeps one here is said before anything is changed.
    why += _why_not(steward, todo, here, there, own, server, t)

    resting = all(window.live or window.elsewhere for window in todo)  # else an earlier run closed one
    if why and (dry_run or resting):
        return refused(*why)
    if todo and not why:
        size = sum(int(here["size " + window.sid]) for window in todo) / 1024
        say(t("session_move.plan", server=server, tab=todo[0].label or "-", count=len(todo), size="%.1f" % size))
        for window in todo:
            say("  %s  %s" % (window.shown, window.cwd))
            for line in _staying(window, server, t):
                say("    " + line)
        left = _apart(steward, windows, beside | {window.who for window in windows})
        if left and (dry_run or any(window.asks for window in todo)):  # else it is said once they are there
            say(t("session_move.supervision", others=", ".join(left)))
    asked_within = not why and any(window.asks for window in todo)
    if dry_run:
        for window in windows:
            if window.onward:
                say(t("session_move.onward", window=window.shown, server=server, onward=window.onward))
        if asked_within:
            say(t("session_move.answering"))
        return 0
    if asked_within:
        try:
            return _leave_behind(windows, server, say, t)
        except OSError as stop:
            return refused(str(stop))

    _on_signal(signal.default_int_handler)
    copied = 0
    try:
        if not why:
            with contextlib.suppress(Exception):  # that check does without what cannot be read, too
                _name_started(steward)
            copied = _go(steward, host, todo, own, server, time.time())
    except (KeyboardInterrupt, Exception) as stop:  # noqa: BLE001 - whatever stopped it, nothing stays half moved
        why = [t("session_move.stopped") if isinstance(stop, KeyboardInterrupt) else str(stop) or type(stop).__name__]
    _on_signal(signal.SIG_IGN)  # where each conversation is gets settled first
    for window in todo:
        _settle(host, window, own, server)
    _on_signal(signal.default_int_handler)
    started = [window.sid for window in windows if answered and there["open " + window.sid]]
    arrived = {window.who for window in windows if window.there and not window.onward}
    uncarried = _carry_roles(steward, host, arrived | beside) if arrived else ""
    if arrived:
        _announce(host, [window for window in windows if window.who in arrived], own, server, t)
    return _tell_and_open(steward, host, windows, todo, arrived | beside, started, uncarried, copied, why, own, server, say, t)


if __name__ == "__main__":
    sys.exit(_behind(*sys.argv[1:]))
