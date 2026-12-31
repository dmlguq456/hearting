#!/usr/bin/env python3
"""Behaviour scenarios: a manually invoked session tidy compacts the same session.

Loaded by ``harness_behavior_scenarios.py`` (``SCENARIOS`` below).  Each runs on
the real TUI in the base harness's throwaway HOME with the loopback model.

The person types the harness's own tidy invocation once (Claude and OpenCode
``/session-tidy``, Codex ``$session-tidy``).  The model answers with one shell
call that registers a synthetic route-bound depth-1 child (the
``harness_behavior_cases_a`` helper, as a frame row) and runs
``session_tidy.py tidy`` with a marked card, then ends its turn.  From then on
nobody types.  The oracle is what reaches the model and the native history:

* ``booked``: the tidy answered ``clear=scheduled`` (a same-session ``/compact``);
* ``compacted``: the booking's ``/compact`` claim was confirmed by the session's
  own compaction boundary (``status=cleared`` with ``clear_claim.command=compact``);
* ``same_session``: the booking continues its own SID and the last session on
  the window's physical seat ledger is still that SID;
* ``resumed_untyped`` / ``card_on_resume``: the first untyped turn after the
  compaction reaches the model and carries the card;
* ``one_resumption``: exactly one new ``이어서해`` input reached the model, or none
  did and the booking skipped it because another automatic turn took the card;
* ``completion_woke`` / ``next_action_ran``: the child's completion reaches the
  same session without typing and the model's next shell call runs.

``read_flow`` reads the recorded requests and keeps four things apart: the new
inputs that reached the model (the booked ``이어서해``, automatic notices, the
person's prompts), how many ``이어서해`` inputs arrived, the booking's own
continue receipt (``pending``/``native-queue-accepted`` is an unsettled receipt,
not a missing input; a later extra input then stays ``unobserved``), and the
harness's own compaction requests.  An input is read from every user item of a
request, not from its newest item, so a continue followed by a developer notice
in the same request still counts.

``tidy_turn_requests`` counts the main-session requests of the tidy turn (the
prompt up to the reply after the tool result); ``compaction_requests`` counts
the harness's own compaction requests after it, whether or not they offer tools
(Codex sends its ``/compact`` summary request without tools; ``side_script``
answers it as a summary, not as a title).  Memory-worker requests (a separate
headless session) are counted apart.  Only when the oracle misses does it type
one probe prompt.  ``python3 harness_behavior_cases_tidy_compact.py --replay
<results.json>...`` re-judges stored runs with the same reader.

Surfaces: ``tidy-compact`` uses the private tmux socket with an interactive host
shell (herdr hidden).  ``-herdr`` starts a private Herdr server (default
session) inside the fixture HOME and runs the TUI in its root pane;
``HEARTING_SCENARIO_HERDR_BIN`` or the caller's ``PATH`` names the executable,
and no other Herdr server is read or written.  The driver's ``--session-shell``
runs each TUI through Hearting's session shell.

``-between``: the child completes right after the tidy turn, before the booked
``/compact`` runs (a completion that arrives while the tidy is pending).

``-queued-start`` (PG-9): a queued notice turn starts after the booking's last look
and before its ``/compact`` keys in every run (``TidyCompactQueuedStart``); the
session still compacts once, ``/compact`` never reaches the model as a message,
and ``race`` keeps what the keys met and became.
"""
from __future__ import annotations

import contextlib
import json
import os
import re
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import time
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parent))
from harness_behavior_scenarios import Reply, Scenario, wait_for  # noqa: E402
import harness_behavior_cases_a as ca  # noqa: E402
import harness_behavior_cases_c as cc  # noqa: E402

CARD_MARK = "TIDYK-CARD-MARK"
CARD_BODY = (f"원래 목표: {CARD_MARK} 같은 세션 압축 뒤 이어가기 검증\n"
             "진행 중: 픽스처 세션 정리\n기다리는 결정: 없음\n다음 할 일: 같은 세션에서 이어가기\n"
             "관련 세션: 없음")
CONTINUE_TEXT = "이어서해"
NEXT = "TIDYK-NEXT-ACTION"
START = "SCENARIO-TIDYK-START"
# The person's own tidy invocation in each harness.
INVOKE = {"claude": "/session-tidy", "codex": "$session-tidy", "opencode": "/session-tidy"}
# Resolved from the driver's own PATH before the fixture hides herdr.
HERDR_BIN = os.environ.get("HEARTING_SCENARIO_HERDR_BIN") or shutil.which("herdr") or ""

# The cases_a register helper writes a review row; a route-bound frame row is the
# shape whose recipient follows the seat handover after a clear. Its route file is on
# disk: a row naming a route nothing can read never reads as a confirmed running worker.
ROUTED_PATCH = (
    '    meta += ["launch_claimed=1",',
    '    if "routed" in flags:\n'
    '        import hashlib\n'
    '        digest = hashlib.sha256(attempt.encode()).hexdigest()\n'
    '        meta = [m if m != "worker_type=review" else "worker_type=frame" for m in meta]\n'
    '        meta += ["route_id=rt-" + digest[:16], "route_hash=sha256:" + digest, '
    '"route_node=one-shot"]\n'
    '        routed = HERE / "hb_fx_routed.json"\n'
    '        routed.write_text(json.dumps({"route_id": "rt-" + digest[:16], '
    '"route_hash": "sha256:" + digest, "nodes": []}))\n'
    '        meta += [f"route_file={routed}"]\n'
    '    meta += ["launch_claimed=1",')


def install_helper(run, attempt: str) -> None:
    ca._install_helper(run, attempt)
    helper = run.home.root / "hb_fx.py"
    text = helper.read_text(encoding="utf-8")
    if ROUTED_PATCH[0] not in text:
        raise RuntimeError("cases_a register helper changed; update ROUTED_PATCH")
    helper.write_text(text.replace(ROUTED_PATCH[0], ROUTED_PATCH[1], 1), encoding="utf-8")


class HerdrTui:
    """A private Herdr server (default session) in the fixture HOME; one root pane."""

    def __init__(self, root, env, argv, cwd):
        self.root, self.env, self.argv, self.cwd = Path(root), env, argv, cwd
        self.started, self.proc, self.pane, self.log = False, None, "", None

    def h(self, *args, timeout=30):
        return subprocess.run([HERDR_BIN, *args], env=self.env, text=True,
                              capture_output=True, timeout=timeout)

    def start(self):
        endpoint = Path(self.env["HERDR_SOCKET_PATH"])
        self.log = (self.root / "herdr.log").open("w")
        self.proc = subprocess.Popen([HERDR_BIN, "server"], env=self.env, stdin=subprocess.DEVNULL,
                                     stdout=self.log, stderr=self.log)
        wait_for(lambda: endpoint.is_socket() or self.proc.poll() is not None, 10, 0.1)
        if not endpoint.is_socket():
            raise RuntimeError("private herdr unavailable")
        created = self.h("workspace", "create", "--cwd", str(self.cwd), "--label", "tidyc")
        value = json.loads(created.stdout or "{}").get("result", {}).get("root_pane")
        self.pane = value.get("pane_id") if isinstance(value, dict) else value
        if not self.pane:
            raise RuntimeError("no private pane: " + created.stdout + created.stderr)
        exports = " ".join(f"{k}={shlex.quote(v)}" for k, v in sorted(self.env.items()))
        launch = self.root / "launch.sh"
        launch.write_text(f"cd {shlex.quote(str(self.cwd))} && exec env -i {exports} "
                          'HERDR_ENV="$HERDR_ENV" HERDR_PANE_ID="$HERDR_PANE_ID" '
                          'HERDR_SOCKET_PATH="$HERDR_SOCKET_PATH" HERDR_BIN_PATH="$HERDR_BIN_PATH" '
                          + " ".join(shlex.quote(a) for a in self.argv) + "\n", encoding="utf-8")
        time.sleep(1.5)
        self.h("pane", "send-text", self.pane, f"sh {launch}")
        self.h("pane", "send-keys", self.pane, "enter")
        self.started = True

    def screen(self):
        r = self.h("pane", "read", self.pane, "--source", "recent-unwrapped", "--lines", "120",
                   "--format", "text")
        try:
            data = json.loads(r.stdout).get("result", {})
            return data.get("text") or data.get("content") or ""
        except ValueError:
            return r.stdout or ""

    def alive(self):
        return bool(self.proc and self.proc.poll() is None)

    def type_text(self, text, attempts=4):
        probe = text[:24]
        for _ in range(attempts):
            self.h("pane", "send-text", self.pane, text)
            if wait_for(lambda: probe in self.screen(), 6):
                time.sleep(0.6)
                self.h("pane", "send-keys", self.pane, "enter")
                return True
            self.h("pane", "send-keys", self.pane, "esc")
            time.sleep(1.5)
        return False

    def settle(self, quiet=3, timeout=45):
        deadline = time.time() + timeout
        last, since = None, time.time()
        while time.time() < deadline:
            current = self.screen()
            if current != last:
                last, since = current, time.time()
            elif time.time() - since >= quiet:
                return True
            time.sleep(0.5)
        return False

    def key(self, *keys):
        for key in keys:
            self.h("pane", "send-keys", self.pane, {"Enter": "enter", "Escape": "esc"}.get(key, key))

    def stop(self):
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(timeout=5)
        if self.log:
            self.log.close()
        self.started = False


def install_herdr_tui(run) -> None:
    if not HERDR_BIN:
        raise RuntimeError("herdr executable not found")
    env = run.home.env
    bindir = run.home.root / "herdr-bin"
    bindir.mkdir(exist_ok=True)
    (bindir / "herdr").symlink_to(HERDR_BIN)
    env["PATH"] = str(bindir) + os.pathsep + env["PATH"]
    env.pop("AGENT_HERDR_SESSION", None)   # the default server, as on a person's machine
    env["HERDR_SOCKET_PATH"] = str(Path(env["XDG_CONFIG_HOME"]) / "herdr" / "herdr.sock")
    module = cc._base_module(run)
    original = module.PrivateTui

    def factory(*args, **kwargs):
        module.PrivateTui = original     # one TUI per run
        return HerdrTui(run.home.root, *args[1:], **kwargs)
    module.PrivateTui = factory



def _is_memory_worker(record) -> bool:
    """The detached memory worker is a separate headless session; leave it out."""
    return "session-tidy-memory" in record["text"] or "Portable Worker Kernel" in record["text"]


SUMMARY_TAG = "<analysis>fixture</analysis>"


# The compaction prompt each harness sends for its own /compact (measured on Claude 2.1.322,
# Codex 0.163.0 and OpenCode 2.0.32).
COMPACTION_MARKS = ("<summary> block", "seamlessly continue the work",
                    "Return only the structured summary")


def _is_compaction(record) -> bool:
    return any(mark in record["last_text"] for mark in COMPACTION_MARKS)


PERSON_MARK = "SCENARIO-TIDYK-"   # every prompt the driver types as the person carries it
ATTEMPT_RE = re.compile(r"att-tidyk-[0-9a-f]{20}")
# Records stored before ``user_inputs`` existed: the flattened request text keeps each
# Responses user message as ``message / <id> / user / input_text / <text>``.  For the
# other protocols the continue is one text part of its own (a line by itself).
_RESPONSES_INPUT = re.compile(r"(?:^|\n)message\n([^\n]+)\nuser\ninput_text\n(.*?)"
                              r"(?=\n(?:message|function_call|function_call_output|reasoning|"
                              r"custom_tool_call|custom_tool_call_output|local_shell_call|"
                              r"local_shell_call_output|compaction)\n|\Z)", re.S)


def _inputs(record) -> list[tuple[str, str]]:
    """(key, text) for every user input in the request, oldest first.

    The key is the message id when the wire carries one, otherwise the input's
    ordinal among equal texts, so the same input repeated in later history keeps
    its key and a second equal input gets a new one.
    """
    if "user_inputs" in record:
        items = [(i.get("id"), i.get("text") or "") for i in record["user_inputs"]]
    elif record.get("protocol") == "responses":
        items = [(mid, body) for mid, body in _RESPONSES_INPUT.findall(record["text"])]
    else:
        items = [(None, CONTINUE_TEXT)] * sum(
            1 for line in record["text"].split("\n") if line.strip() == CONTINUE_TEXT)
    seen: dict[str, int] = {}
    out = []
    for mid, text in items:
        if mid:
            out.append((mid, text))
            continue
        n = seen[text.strip()] = seen.get(text.strip(), 0) + 1
        out.append((f"#{n}:{text.strip()[:80]}", text))
    return out


def _fresh_continue(record, earlier) -> bool:
    """The request carries a continue input no earlier main request carried."""
    before = {k for r in earlier for k, t in _inputs(r) if t.strip() == CONTINUE_TEXT}
    return any(t.strip() == CONTINUE_TEXT and k not in before for k, t in _inputs(record))


def _goes_on(record) -> bool:
    """OpenCode going on with the turn a /compact typed meanwhile cut: its newest input is the checkpoint of that
    turn's own history.  Nobody resumed the session with it."""
    given = _inputs(record)
    return bool(given) and given[-1][1].lstrip().startswith("<conversation-checkpoint>")


def _input_kind(text: str) -> str:
    if text.strip() == CONTINUE_TEXT:
        return "continue"
    return "person" if PERSON_MARK in text else "automatic"


def read_flow(requests, booking=None) -> dict:
    """Judge one recorded run from its model requests and its booking.

    Reads the stored request list (main and tool-less requests in arrival order)
    up to the first prompt the driver typed after the tidy turn.  Returns the
    observations the verdict uses; the booking's continue receipt is reported
    beside them and decides only whether a later extra input stays unobserved.
    """
    flow: dict = {}
    tidy = next((i for i, r in enumerate(requests) if r["main"] and r["last_kind"] == "tool"
                 and "FX-TIDY-RC" in r["last_text"]), None)
    if tidy is None:
        return flow
    start = next((i for i, r in enumerate(requests) if r["main"] and START in r["text"]), 0)
    flow["tidy_turn_requests"] = sum(1 for r in requests[start:tidy + 1]
                                     if r["main"] and not _is_memory_worker(r))
    known = {k for r in requests[:tidy + 1] if r["main"] for k, _t in _inputs(r)}
    window = []
    for r in requests[tidy + 1:]:
        if _is_memory_worker(r):
            continue
        fresh = [(k, t) for k, t in _inputs(r) if k not in known] if r["main"] else []
        if any(_input_kind(t) == "person" for _k, t in fresh):
            break                                   # the driver typed: the untyped window ends
        window.append((r, fresh))
        known.update(k for k, _t in fresh)
    compactions = [r for r, _f in window if _is_compaction(r)]
    flow["compaction_requests"] = len(compactions)
    flow["compaction_main"] = [bool(r["main"]) for r in compactions]
    after = compactions[0]["at"] if compactions else 0
    turns = [(r, f) for r, f in window if r["main"] and not _is_compaction(r) and r["at"] >= after and not _goes_on(r)]
    flow["new_inputs"] = [{"main_index": r["main_index"], "kind": _input_kind(t)}
                          for r, fresh in turns for _k, t in fresh]
    continues = [(r, k) for r, fresh in turns for k, t in fresh if _input_kind(t) == "continue"]
    flow["continue_inputs"] = [{"main_index": r["main_index"], "has_card": CARD_MARK in r["text"]}
                               for r, _k in continues]
    first = turns[0][0] if turns else None
    flow["first_untyped_after_compaction"] = None if first is None else {
        "main_index": first["main_index"], "last_kind": first["last_kind"],
        "has_card": CARD_MARK in first["text"],
        "has_continue": any(r is first for r, _k in continues),
        "has_attempt": bool(ATTEMPT_RE.search(first["text"]))}
    flow["resumed_untyped"] = first is not None
    flow["card_on_resume"] = bool(first and CARD_MARK in first["text"])
    flow["continue_sent"] = bool(continues)
    receipt = ((booking or {}).get("continued") or {})
    flow["continue_receipt"] = {k: receipt.get(k) for k in ("state", "reason")}
    count = len(continues)
    flow["one_resumption"] = count == 1 or (
        count == 0 and flow["resumed_untyped"]
        and receipt.get("reason") in ("card-taken", "not-idle-working"))
    # An unsettled receipt (queued but not reported sent) may still deliver later.
    flow["late_extra_continue"] = ("unobserved" if receipt.get("state") in ("pending", "sending")
                                   else "none" if receipt else "-")
    return flow


LATE_WINDOW_SEC = 240
# OpenCode 2.x rejects a summary that does not follow its own compaction template
# ("Compaction summary did not match the required template").
TEMPLATE_HEADINGS = ("## Objective", "## Requirements", "## Decisions", "## Work State",
                     "### Completed", "### Active", "### Blocked", "## Next Move",
                     "## Relevant Files", "## Important Context")


def summary_reply(record, label) -> Reply:
    """The compaction summary a model would give: the harness's template when it asks for one."""
    if "<template>" in record["text"] and "## Objective" in record["text"]:
        body = {"## Objective": f"- TIDYK-SUMMARY {label}: 같은 세션 압축 뒤 이어가기 검증",
                "## Next Move": "1. 같은 세션에서 이어가기"}
        return Reply("\n\n".join(f"{h}\n{body.get(h, '- (none)')}" for h in TEMPLATE_HEADINGS
                                  if h != "## Work State") .replace(
            "### Completed", "## Work State\n### Completed", 1))
    return Reply(f"{SUMMARY_TAG}\n<summary>TIDYK-SUMMARY {label}</summary>")


def _tags(run) -> dict:
    """Fleet session numbers (session id -> tag) in the fixture's state."""
    path = cc.state_home(run) / "agent-fleet" / "tag-assignments.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    rows = data.get("assignments", data) if isinstance(data, dict) else data
    if isinstance(rows, dict):
        rows = list(rows.values())
    return {row.get("session_id"): row.get("tag") for row in rows or []
            if isinstance(row, dict) and row.get("session_id")}


def _tui_surface(run) -> dict:
    """Where the TUI actually runs: the private Herdr server's socket, or private tmux."""
    tui = run.tui
    socket = getattr(tui, "env", {}).get("HERDR_SOCKET_PATH") if hasattr(tui, "env") else None
    kind = "herdr" if socket else "tmux"
    return {"kind": kind, "class": type(tui).__name__, "pane": getattr(tui, "pane", None),
            "herdr_socket": socket,
            "private": bool(socket and socket.startswith(str(run.home.root)))
            if socket else bool(getattr(tui, "socket_dir", None))}


class TidyCompact(Scenario):
    name = "tidy-compact"
    summary = ("A manually invoked tidy compacts the same session; with no typing it "
               "continues with the card and handles a later completion (private tmux).")
    surface = "tmux"
    between = False

    def __init__(self):
        self.attempt = "att-tidyk-" + uuid.uuid4().hex[:20]

    def prepare(self, run):
        if self.surface == "herdr":
            install_herdr_tui(run)
        else:
            cc.hide_herdr(run)
            cc.install_tui(run, host_shell=True)
        install_helper(run, self.attempt)

    def script(self, run):
        def tidy():
            return ("python3 " + shlex.quote(str(run.home.root / "hb_fx.py")) + " register routed && "
                    'python3 "$AGENT_HOME/utilities/session_tidy.py" tidy --text '
                    + shlex.quote(CARD_BODY) + " 2>&1; echo FX-TIDY-RC=$?")

        def answer(record, earlier):
            last, kind = record["last_text"], record["last_kind"]
            done_next = any(NEXT in (r["reply"].get("shell") or "") for r in earlier)
            tidied = any("FX-TIDY-RC" in (r["reply"].get("shell") or "") for r in earlier)
            fresh = _fresh_continue(record, earlier)
            if tidied and not fresh and _is_compaction(record) \
                    and not _is_memory_worker(record):
                # The harness's own compaction request: answer it the way a model would.
                return summary_reply(record, record["main_index"])
            if kind == "tool":
                return Reply("Next action finished." if NEXT in last else "정리 요청 완료")
            if tidied and not done_next and not fresh and ca.CompletionReceipt(self.attempt).findall(record):
                return Reply(shell=f"echo {NEXT}-$((20+22))")
            if START in record["text"] and not tidied:
                return Reply(shell=tidy())
            if fresh:
                if self.attempt in record["text"] and not done_next and self.between:
                    return Reply(shell=f"echo {NEXT}-$((20+22))")
                return Reply("이어서 진행합니다 TIDYK-CONTINUED")
            # Anything else after the tidy (the harness's own compaction request) gets a summary.
            return Reply(f"TIDYK-SUMMARY {record['main_index']}")
        return answer

    def side_script(self, run):
        def side(record):
            # Codex sends its own /compact summary request without tools.
            if _is_compaction(record) and not _is_memory_worker(record):
                return summary_reply(record, "side")
            return None
        return side

    def _booking(self, run):
        paths = sorted((cc.state_home(run) / "hearting" / "session-tidy" / "clear").glob("*.json"))
        for path in reversed(paths):
            try:
                value = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if value.get("origin") in (None, "", "manual"):
                return value
        return None

    @staticmethod
    def _brief(value):
        if not value:
            return None
        return {"status": value.get("status"), "sid": value.get("sid"),
                "new_session": value.get("new_session"), "reason": value.get("reason"),
                "seat_kind": (value.get("seat") or {}).get("kind"),
                "seat_key": (value.get("seat") or {}).get("key"),
                "clear_command": value.get("clear_command"),
                "snapshot_state": value.get("snapshot_state"),
                "clear_claim": {k: (value.get("clear_claim") or {}).get(k)
                                for k in ("command", "state", "outcome")},
                "continued": {k: (value.get("continued") or {}).get(k)
                              for k in ("state", "reason", "kind")}}

    def drive(self, run):
        ev = run.evidence
        before = len(run.main_requests())
        run.prompt(f"{INVOKE[run.harness]} {START} 등록하고 세션을 정리해 주세요")
        run.wait_idle(8, 120)
        mains = run.main_requests()
        split = next((i + 1 for i, r in enumerate(mains)
                      if r["last_kind"] == "tool" and "FX-TIDY-RC" in r["last_text"]), None)
        tool = next((t for t in cc.tool_texts(run) if "FX-TIDY-RC" in t), "")
        ev["tidy_output"] = tool[-1500:]
        if split is None:
            run.note("tidy shell call never reached the model")
            return "inconclusive"
        turn = [r for r in mains[before:split] if not _is_memory_worker(r)]
        ev["tidy_turn_requests"] = len(turn)
        ev["tidy_turn_kinds"] = [r["last_kind"] for r in turn]
        ev["invocation_seen"] = any(START in r["text"] for r in turn[:1])
        sid = cc.native_session_id(run)
        ev["sid_at_tidy"] = sid
        ev["tag_at_tidy"] = _tags(run).get(sid)
        ev["tui"] = _tui_surface(run)
        ev["booked"] = "clear=scheduled" in tool
        if not ev["booked"]:
            ev["booking"] = self._brief(self._booking(run))
            word = next((w for w in tool.split() if w.startswith("clear=")), "-")
            if "clear=manual" not in tool:
                run.note("tidy did not book the same-session compaction: " + word)
                return "fail"
            return self._manual(run, ev, split, sid, word)
        completed_at = self.between_completion(run, ev)

        def conversation():
            return [r for r in run.main_requests()[split:] if not _is_memory_worker(r)]

        def settled():
            value = self._booking(run)
            cont = (value or {}).get("continued") or {}
            if value and value.get("status") not in ("reserved",) and (
                    value.get("status") != "cleared" or cont.get("state") not in (None, "pending", "sending")):
                return value
            return None
        final = wait_for(settled, 300, 1)
        ev["booking"] = self._brief(final or self._booking(run))
        booking = ev["booking"] or {}
        ev["compacted"] = (booking.get("status") == "cleared"
                           and (booking.get("clear_claim") or {}).get("command") == "compact")
        ev["same_session_booking"] = booking.get("new_session") == booking.get("sid") == sid
        run.wait_idle(8, 60)
        if not self.between:
            time.sleep(4)
            completed_at = time.time()
            ev["complete"] = ca._helper(run, "complete")
        receipt = ca.CompletionReceipt(self.attempt)
        got = wait_for(lambda: [r for r in conversation() if receipt.findall(r)
                                and r.get("at", 0) >= (completed_at or 0) - 1] or None, 150, 1)
        run.wait_idle(8, 60)
        ev["completion_woke"] = bool(got)
        if got and completed_at:
            ev["completion_seconds"] = round(got[0]["at"] - completed_at, 1)
        ev["next_action_ran"] = any(f"{NEXT}-42" in r["text"] for r in conversation())
        ev["memory_worker_requests"] = sum(1 for r in run.fixture.requests if _is_memory_worker(r))
        ev["side_requests"] = sum(1 for r in run.fixture.requests
                                  if not r["main"] and not _is_memory_worker(r))
        ev["probe_after_wait"] = ca._helper(run, "probe")
        # The whole untyped window, read from what reached the model; the receipt is the
        # booking's state at the end of the observation.
        booking = self._brief(self._booking(run)) or booking
        ev["booking_at_end"] = booking
        if ((booking.get("continued") or {}).get("state")) in ("pending", "sending"):
            # An unsettled continue receipt: keep watching, untyped, until it settles.
            def receipt_settled():
                value = self._brief(self._booking(run)) or {}
                state = (value.get("continued") or {}).get("state")
                return value if state not in ("pending", "sending") else None
            began = time.time()
            late = wait_for(receipt_settled, LATE_WINDOW_SEC, 2)
            run.wait_idle(8, 60)
            booking = late or self._brief(self._booking(run)) or booking
            ev["late_window"] = {"seconds": round(time.time() - began, 1), "settled": bool(late),
                                 "receipt": booking.get("continued")}
            ev["booking_at_end"] = booking
        seat_key = booking.get("seat_key")
        ev["sid_at_end"] = cc.native_session_id(run, seat_key=seat_key) if seat_key else ""
        ev["same_session"] = bool(sid) and ev["sid_at_end"] == sid and ev["same_session_booking"]
        ev["tag_at_end"] = _tags(run).get(sid)
        ev["tag_kept"] = not ev["tag_at_tidy"] or ev["tag_at_end"] == ev["tag_at_tidy"]
        with run.fixture.lock:
            recorded = list(run.fixture.requests)
        flow = read_flow(recorded, booking)
        for key in ("first_untyped_after_compaction", "resumed_untyped", "card_on_resume",
                    "continue_sent", "continue_inputs", "new_inputs", "continue_receipt",
                    "one_resumption", "late_extra_continue", "compaction_requests",
                    "compaction_main"):
            ev[key] = flow.get(key)
        ok = (ev["compacted"] and ev["same_session"] and ev["resumed_untyped"]
              and ev["card_on_resume"] and ev["one_resumption"]
              and ev["completion_woke"] and ev["next_action_ran"] and ev["tag_kept"])
        if not ok:
            count = len(run.main_requests())
            run.prompt("SCENARIO-TIDYK-PROBE 왜 이어서 안 하지?")
            run.wait_idle(8, 60)
            later = [r for r in run.main_requests()[count:] if not _is_memory_worker(r)]
            ev["typed_probe"] = {"requests": len(later),
                                 "card": any(CARD_MARK in r["text"] for r in later),
                                 "attempt": any(self.attempt in r["text"] for r in later)}
        yes = {True: "yes", False: "no"}
        run.note(f"compacted={yes[bool(ev['compacted'])]} same_sid={yes[bool(ev['same_session'])]} "
                 f"resumed={yes[bool(ev['resumed_untyped'])]} card={yes[bool(ev['card_on_resume'])]} "
                 f"continue={yes[bool(ev['continue_sent'])]} one={yes[bool(ev['one_resumption'])]} "
                 f"completion={yes[ev['completion_woke']]} next={yes[ev['next_action_ran']]} "
                 f"tidy_turn={ev['tidy_turn_requests']} compaction={ev['compaction_requests']} "
                 f"tag={ev['tag_at_tidy']}->{ev['tag_at_end']} surface={ev['tui']['kind']} "
                 f"receipt={(booking.get('continued') or {}).get('state')}/"
                 f"{(booking.get('continued') or {}).get('reason')}")
        return "pass" if ok else "fail"

    def between_completion(self, run, ev):
        """``-between``: the child completes right after the tidy turn; its time, else None."""
        if not self.between:
            return None
        completed_at = time.time()
        ev["complete"] = ca._helper(run, "complete")
        return completed_at

    def _manual(self, run, ev, split, sid, word):
        """No provable pane seat: the person types the printed /compact, then one prompt."""
        run.note(f"tidy answered {word}; typed /compact as the person would")
        run.tui.key("Escape")
        time.sleep(0.5)
        count = len(run.fixture.requests)
        run.tui.type_text("/compact")
        wait_for(lambda: any(_is_compaction(r) for r in run.fixture.requests[count:]), 90, 1)
        run.wait_idle(8, 90)
        ev["compaction_requests"] = sum(1 for r in run.fixture.requests[count:]
                                        if _is_compaction(r) and not _is_memory_worker(r))
        mark = len(run.main_requests())
        run.prompt("SCENARIO-TIDYK-AFTER 이어서 해 주세요")
        run.wait_idle(8, 90)
        later = [r for r in run.main_requests()[mark:] if not _is_memory_worker(r)]
        ev["card_after_manual_compact"] = any(CARD_MARK in r["text"] for r in later)
        ev["sid_at_end"] = cc.native_session_id(run)
        ev["same_session"] = bool(sid) and ev["sid_at_end"] == sid
        ev["tag_at_end"] = _tags(run).get(sid)
        run.note(f"surface={ev['tui']['kind']} tag={ev['tag_at_tidy']}->{ev['tag_at_end']}")
        run.note(f"manual /compact: compactions={ev['compaction_requests']} "
                 f"card_next_turn={'yes' if ev['card_after_manual_compact'] else 'no'} "
                 f"same_sid={'yes' if ev['same_session'] else 'no'} tidy_turn={ev['tidy_turn_requests']}")
        return "gap"


class TidyCompactBetween(TidyCompact):
    name = "tidy-compact-between"
    summary = "tidy-compact with the child's completion arriving before the booked /compact."
    between = True


# The steward the booking's helper runs in ``tidy-compact-queued-start``: the stock
# peer-steward, changed only where the booked /compact is typed.  The first time it is
# about to type it, it asks the driver for a queued notice turn and holds the keys until
# that turn has reached the model, so the turn starts after the last look and before the
# keys in every run; it then records the screen and the App Server's latest turn and queue.
QUEUED_START_STEWARD = r'''#!{python} -B
import importlib.util, json, subprocess, sys, time
from pathlib import Path
UTIL, MARKS = {util!r}, Path({marks!r})
sys.path[:0] = [UTIL, str(Path(UTIL).parent / "tools")]
spec = importlib.util.spec_from_file_location("peer_steward_queued_start", UTIL + "/peer-steward.py")
steward = importlib.util.module_from_spec(spec)
spec.loader.exec_module(steward)
typed = steward._herdr_prompt


def screen(target):
    pane, _, socket = target.partition("@")
    done = subprocess.run(["tmux", "-S", socket, "capture-pane", "-p", "-t", pane],
                          capture_output=True, text=True, timeout=10)
    return [line.rstrip() for line in done.stdout.splitlines() if line.strip()][-14:]


def server():
    try:
        sid = json.loads(Path(sys.argv[sys.argv.index("--request") + 1]).read_text())["sid"]
        import codex_queue_delivery as queue
        from codex_queue_dispatch import resolve_queue_socket
        endpoint = resolve_queue_socket()
        turn = queue._latest_turn(endpoint, sid, timeout=2.0) or {{}}
        return {{"turn": {{"id": turn.get("id"), "status": turn.get("status"),
                         "items": [json.dumps(item, ensure_ascii=False)[:160]
                                   for item in turn.get("items") or []]}},
                "queue": [json.dumps(item, ensure_ascii=False)[:300]
                          for item in queue.list_queue(endpoint, sid, timeout=2.0)]}}
    except Exception as exc:
        return {{"error": type(exc).__name__ + ": " + str(exc)[:200]}}


def look(target):
    return {{"at": time.time(), "screen": screen(target), "server": server()}}


def queued_start(target, text, **kwargs):
    if text != "/compact" or (MARKS / "armed").exists():
        return typed(target, text, **kwargs)
    (MARKS / "armed").write_text(str(time.time()))
    deadline = time.time() + 150
    while not (MARKS / "running").exists() and time.time() < deadline:
        time.sleep(0.05)
    time.sleep(1.0)            # the TUI has painted the running turn
    record = {{"forced": (MARKS / "running").exists(), "before": look(target)}}
    result = typed(target, text, **kwargs)
    record["typed_at"], record["result"] = time.time(), list(result)
    record["after"] = []
    for pause in (0.3, 1.5):
        time.sleep(pause)
        record["after"].append(look(target))
    (MARKS / "typed.json").write_text(json.dumps(record, ensure_ascii=False, default=str))
    return result


steward._herdr_prompt = queued_start
sys.exit(steward.main())
'''


class TidyCompactQueuedStart(TidyCompactBetween):
    """A queued notice turn starts after the booking's last look and before its keys.

    The helper's steward (``QUEUED_START_STEWARD``, a test-root injection) holds the
    first ``/compact`` until the driver has completed the child and the notice's turn has
    reached the model; that reply is held until the keys were typed, so the order is the
    same in every run.  The oracle is ``tidy-compact``'s: the booking still compacts the
    same session once and continues.  ``race`` keeps what the keys met and became.
    """
    name = "tidy-compact-queued-start"
    summary = ("tidy-compact with a queued notice turn forced to start between the booking's "
               "last look and its /compact keys (private tmux).")

    def __init__(self):
        super().__init__()
        import threading
        self.release = threading.Event()
        self.held = False

    @staticmethod
    def marks(run) -> Path:
        return cc.state_home(run) / "hb-queued-start"

    def prepare(self, run):
        super().prepare(run)
        marks = self.marks(run)
        marks.mkdir(parents=True, exist_ok=True)
        wrapper = cc.state_home(run) / "hb-queued-start-steward.py"
        wrapper.write_text(QUEUED_START_STEWARD.format(
            python=sys.executable, util=str(cc._source(run) / "utilities"), marks=str(marks)),
            encoding="utf-8")
        wrapper.chmod(0o755)
        run.home.env["HEARTING_TIDY_TEST_ROOT"] = str(cc.state_home(run))
        run.home.env["HEARTING_TIDY_PEER_STEWARD"] = str(wrapper)

    def script(self, run):
        first = super().script(run)

        def answer(record, earlier):
            reply = first(record, earlier)
            if (not self.held and (self.marks(run) / "armed").exists()
                    and record["last_kind"] != "tool" and not _is_compaction(record)):
                # The first turn after the keys were held: it stays running until they are typed.
                self.held = True
                reply.gate = self.release
                (self.marks(run) / "running").write_text(str(time.time()))
            return reply
        return answer

    def between_completion(self, run, ev):
        marks = self.marks(run)
        try:
            if not wait_for(lambda: (marks / "armed").exists(), 240, 0.2):
                run.note("the booked /compact was never about to be typed")
                return None
            completed_at = time.time()
            ev["complete"] = ca._helper(run, "complete")
            wait_for(lambda: (marks / "typed.json").exists(), 180, 0.2)
            time.sleep(1.5)
        finally:
            self.release.set()
        with contextlib.suppress(OSError, ValueError):
            ev["race"] = json.loads((marks / "typed.json").read_text(encoding="utf-8"))
        forced = bool((ev.get("race") or {}).get("forced"))
        run.note(f"queued_start={'forced' if forced else 'not-forced'}")
        return completed_at

    def drive(self, run):
        verdict = super().drive(run)
        ev = run.evidence
        if run.harness == "codex":
            ev["rollout_after_tidy"] = _codex_rollout_after(run, "FX-TIDY-RC")
        with run.fixture.lock:
            recorded = list(run.fixture.requests)
        # The keys are never a message to the model, and the session compacts once.
        ev["slash_reached_model"] = any(
            (item.get("text") or "").strip() == "/compact"
            for r in recorded for item in r.get("user_inputs") or ())
        if verdict == "pass" and (ev["slash_reached_model"] or ev.get("compaction_requests") != 1):
            run.note(f"slash_to_model={ev['slash_reached_model']} "
                     f"compactions={ev.get('compaction_requests')}")
            verdict = "fail"
        if verdict in ("pass", "fail") and not (ev.get("race") or {}).get("forced"):
            return "inconclusive"
        return verdict


def _codex_rollout_after(run, mark: str, limit: int = 120) -> list:
    """The newest Codex rollout's rows after the first one carrying ``mark``, abridged."""
    files = sorted(Path(run.home.env["CODEX_HOME"]).glob("sessions/**/rollout-*.jsonl"),
                   key=lambda p: p.stat().st_mtime)
    if not files:
        return []
    rows, seen = [], False
    for raw in files[-1].read_text(encoding="utf-8", errors="replace").splitlines():
        seen = seen or mark in raw
        if not seen:
            continue
        try:
            row = json.loads(raw)
        except ValueError:
            continue
        payload = row.get("payload") if isinstance(row.get("payload"), dict) else {}
        text = json.dumps(payload.get("content") or payload.get("message") or "",
                          ensure_ascii=False)
        rows.append({"ts": row.get("timestamp"), "type": row.get("type"),
                     "kind": payload.get("type"), "role": payload.get("role"),
                     "turn": payload.get("turn_id"), "text": text[:120]})
    return rows[-limit:]


class TidyCompactHerdr(TidyCompact):
    name = "tidy-compact-herdr"
    summary = "tidy-compact in a private Herdr server (completion after the continue)."
    surface = "herdr"


class TidyCompactHerdrBetween(TidyCompactHerdr):
    name = "tidy-compact-herdr-between"
    summary = "tidy-compact-herdr with the completion arriving before the booked /compact."
    between = True


class TidyCompactGuard(TidyCompactHerdr):
    """The booked /compact is not typed while the session works, over a person's
    unsent text, or under an open answer popup (private Herdr)."""
    name = "tidy-compact-guard-draft"
    summary = ("tidy-compact-herdr: no /compact while the tidy turn still works, nor over "
               "text the person typed and has not sent.")
    guard = "draft"
    DRAFT = "TIDYK-DRAFT 쓰던 글"
    WORK_SEC = 15
    HOLD_SEC = 40

    def script(self, run):
        def answer(record, earlier):
            tidied = any("FX-TIDY-RC" in (r["reply"].get("shell") or "") for r in earlier)
            asked = any(r["reply"].get("shell") == "native-question" for r in earlier)
            if record["last_kind"] == "tool" and "FX-TIDY-RC" in record["last_text"]:
                return Reply("정리 요청 완료")
            if START in record["text"] and self.guard == "form" and not asked:
                # Hearting takes the question over and the turn goes on; the person opens its answer popup meanwhile.
                import harness_behavior_cases_b as cb
                return Reply(text="I need one choice.", shell=cb.native_question())
            if START in record["text"] and not tidied:
                return Reply(shell=("python3 " + shlex.quote(str(run.home.root / "hb_fx.py"))
                                    + " register routed && "
                                    'python3 "$AGENT_HOME/utilities/session_tidy.py" tidy --text '
                                    + shlex.quote(CARD_BODY) + f" 2>&1; echo FX-TIDY-RC=$?; sleep {self.WORK_SEC}"))
            if _is_compaction(record):
                return summary_reply(record, "guard")
            return Reply(f"guard reply {record['main_index']}")
        return answer

    @staticmethod
    def _herdr_status(run):
        """What Herdr says the window does now: the booking waits on this word (``session_tidy_clear.run_helper``)."""
        try:
            done = run.tui.h("agent", "get", run.tui.pane)
            return json.loads(done.stdout)["result"]["agent"].get("agent_status")
        except Exception as exc:  # noqa: BLE001 - evidence only
            return f"unread: {type(exc).__name__}"

    def _send_text(self, run, text, shown=True):
        tui = run.tui
        if hasattr(tui, "h") and getattr(tui, "pane", None):
            tui.h("pane", "send-text", tui.pane, text)
        else:
            tui._tmux("send-keys", "-t", "scenario", "-l", text)
        return not shown or wait_for(lambda: text[:12] in tui.screen(), 8)

    def drive(self, run):
        ev = run.evidence
        ev["tui"] = _tui_surface(run)
        start = len(run.fixture.requests)
        run.prompt(f"{INVOKE[run.harness]} {START} 등록하고 세션을 정리해 주세요")

        def compactions():
            return sum(1 for r in run.fixture.requests[start:]
                       if _is_compaction(r) and not _is_memory_worker(r))
        booked = wait_for(lambda: self._booking(run), 120, 1)
        ev["booking_when_booked"] = self._brief(booked)
        if not booked:
            tool = next((t for t in cc.tool_texts(run) if "FX-TIDY-RC" in t), "")
            ev["tidy_output"] = tool[-1500:]
            run.note("no booking: " + next((w for w in tool.split() if w.startswith("clear=")), "-"))
            return "gap" if "clear=manual" in tool else "inconclusive"
        if self.guard == "draft":
            # The tidy turn still runs its tool for WORK_SEC: no /compact may land now.
            time.sleep(3)
            ev["draft_typed"] = bool(self._send_text(run, self.DRAFT))
            ev["while_working"] = {"compactions": compactions(),
                                   "booking": self._brief(self._booking(run)),
                                   "herdr_status": self._herdr_status(run)}
        else:
            wait_for(lambda: "QUESTIONS" in run.tui.screen(), 10)       # the panel's row for it
            self._send_text(run, "\x1d", shown=False)                    # Ctrl+] opens the answer popup
            ev["form_shown"] = bool(wait_for(lambda: "Alpha-route" in run.tui.screen(), 10))
        run.wait_idle(8, 120)
        time.sleep(self.HOLD_SEC)
        ev["compactions_during_hold"] = compactions()
        ev["booking_after_hold"] = self._brief(self._booking(run))
        screen = run.tui.screen()
        ev["screen_tail"] = screen[-1200:]
        held = (self.DRAFT[:12] if self.guard == "draft" else "Alpha-route") in screen
        ev["guard_still_visible"] = bool(held)
        status = (ev["booking_after_hold"] or {}).get("status")
        ok = (ev["compactions_during_hold"] == 0 and status != "cleared"
              and held and (self.guard != "draft" or (ev["draft_typed"]
                                                      and ev["while_working"]["compactions"] == 0)))
        claim = (ev["booking_after_hold"] or {}).get("clear_claim") or {}
        run.note(f"guard={self.guard} surface={ev['tui']['kind']} compactions={ev['compactions_during_hold']} "
                 f"booking={status}/{(ev['booking_after_hold'] or {}).get('reason')} "
                 f"claim={claim.get('state')}/{claim.get('outcome')} still_visible={held}")
        if not (ev.get("draft_typed", True) and ev.get("form_shown", True)):
            return "inconclusive"
        return "pass" if ok else "fail"


class TidyCompactGuardForm(TidyCompactGuard):
    name = "tidy-compact-guard-form"
    summary = "tidy-compact-herdr: no /compact while the answer popup of a question the session asked is open."
    guard = "form"


SCENARIOS = [TidyCompact, TidyCompactBetween, TidyCompactQueuedStart, TidyCompactHerdr,
             TidyCompactHerdrBetween, TidyCompactGuard, TidyCompactGuardForm]


def replay(results_path) -> list[dict]:
    """Re-judge stored rows of a ``results.json`` from their ``requests.json``.

    Observations that need the live run (compaction confirmed, SID, completion,
    next action) keep the stored evidence; the inputs, resumptions and compaction
    requests are read again with ``read_flow``.  A manual (``gap``) row stays gap.
    """
    results_path = Path(results_path)
    out = []
    for row in json.loads(results_path.read_text(encoding="utf-8")):
        if not str(row.get("scenario", "")).startswith("tidy-compact"):
            continue
        requests_path = results_path.parent / f"{row['harness']}-{row['scenario']}" / "requests.json"
        if not requests_path.exists():
            continue
        ev = row.get("evidence") or {}
        booking = ev.get("booking") or {}
        flow = read_flow(json.loads(requests_path.read_text(encoding="utf-8")), booking)
        judged = {"harness": row["harness"], "scenario": row["scenario"],
                  "stored_verdict": row.get("verdict")}
        for key in ("compacted", "same_session", "completion_woke", "next_action_ran"):
            judged[key] = ev.get(key)
        judged.update({k: flow.get(k) for k in (
            "tidy_turn_requests", "compaction_requests", "compaction_main", "resumed_untyped",
            "card_on_resume", "continue_inputs", "new_inputs", "continue_receipt",
            "one_resumption", "late_extra_continue")})
        judged["stored"] = {k: ev.get(k) for k in ("continue_sent", "one_resumption",
                                                   "compaction_requests")}
        if row.get("verdict") in ("gap", "error", "inconclusive", "harness-missing") \
                or "compacted" not in ev:
            judged["verdict"] = row.get("verdict")
        else:
            ok = all(judged.get(k) for k in ("compacted", "same_session", "resumed_untyped",
                                             "card_on_resume", "one_resumption",
                                             "completion_woke", "next_action_ran"))
            judged["verdict"] = "pass" if ok else "fail"
        out.append(judged)
    return out


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--replay", nargs="+", required=True, metavar="RESULTS_JSON")
    args = parser.parse_args()
    rows = [dict(r, source=str(p)) for p in args.replay for r in replay(p)]
    print(json.dumps(rows, ensure_ascii=False, indent=1))
