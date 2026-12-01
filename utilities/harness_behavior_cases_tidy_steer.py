#!/usr/bin/env python3
"""Behaviour scenario: does a person's mid-turn input reach the session-tidy input?

Loaded by ``harness_behavior_scenarios.py`` (``SCENARIOS`` below).  Runs the real TUI in the
base harness's throwaway HOME with the loopback model; nothing else is read or written.

``tidy-steer``
    The first prompt makes the fixture model run one slow shell call.  While the turn is still
    active a second line is typed into the composer and submitted once: Claude keeps it as a
    ``queued_command`` attachment, Codex takes it into the active turn, OpenCode 2 takes it while
    the session is busy.  On Claude and OpenCode the turn lasts the whole call; Codex's
    ``exec_command`` hands the call back after about 10 s (``Process running ...``) and that result
    is answered with text, so there the window closes about 10 s after the call starts.  A second
    probe repeats this through the call Hearting's peer delivery makes: on Codex a headless
    ``codex app-server`` thread in the same fixture HOME gets ``turn/steer``
    (``utilities/codex_queue_delivery.py``), on OpenCode a probe plugin calls
    ``ctx.session.prompt({delivery: "steer"})`` (``adapters/opencode/plugins/hearting-guards.js``).
    Both probes send plain text, so ``[peer] 0`` means only that a person's text is not marked
    ``[peer]``; whether a peer delivery's envelope is marked ``[peer]`` is not measured here.

The oracle reads the harness's own record with ``tidy_transcripts.read_chunk(..., peer=True)``
(the tidy input) inside the fixture environment and counts the ``[user]`` lines carrying each
mid-turn text.  Beside it the row keeps whether the text reached the model inside the same turn
(``mid_turn``), the screen right after the submit, and every native record row carrying the text
(all text here is the fixture's own).

A probe measures something only when the text reached the model inside the turn its first
prompt began, that first prompt reached the model as one input, and a typed text was seen in
the composer before its one Enter.  Otherwise the probe's ``unmeasured`` names why
(``not-reached``, ``turn-unidentified``, ``next-turn``, ``submit-unconfirmed``,
``first-prompt-repeated``): an ordinary input of the next turn is also one ``[user]`` line, so it
proves nothing about mid-turn input.

Verdict: ``error`` when any probe measured nothing; otherwise ``pass`` when every mid-turn text
is one ``[user]`` line, ``gap`` when one is missing from the tidy input, ``fail`` when one is read
more than once.
"""
from __future__ import annotations

import contextlib
import json
import os
from pathlib import Path
import queue
import signal
import sqlite3
import subprocess
import sys
import threading
import time
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parent))
import harness_behavior_scenarios as hb  # noqa: E402
from harness_behavior_scenarios import Reply, Scenario  # noqa: E402
import harness_behavior_cases_c as cc  # noqa: E402

FIRST = "STEERX-FIRST"
MID = "STEERX-MID typed while the shell runs"
SECOND = "STEERX-SECOND"
PLUGIN = "STEERX-PLUGIN steered by the plugin"
RPC = "STEERX-RPC steered over turn/steer"
SHELL_SECONDS = 20
SHELL_LEAD = 5          # seconds after the shell reply before the mid-turn text goes in
PLUGIN_DELAY_MS = 3000

# One read of the tidy input, in the fixture's own environment (HOME, CODEX_HOME, XDG_*).
READER = r'''
import json, sys
sys.path.insert(0, sys.argv[1])
import tidy_transcripts as tt
harness, sid = sys.argv[2], sys.argv[3]
source = tt.locate_transcript(harness, sid)
if source is None:
    print(json.dumps({"source": "", "error": "no source", "text": "", "rows": 0}))
else:
    chunk = tt.read_chunk(harness, source, 0, sid=sid, limit_bytes=8 * 1024 * 1024, peer=True)
    print(json.dumps({"source": str(source), "error": chunk.error, "text": chunk.text,
                      "rows": chunk.rows, "eof": chunk.eof}))
'''

OPENCODE_STEER_PROBE = r'''
import { appendFileSync } from "node:fs"
const file = __FILE__
const mark = __MARK__
const text = __TEXT__
export default {
  id: "hb-steer-probe",
  setup: async (ctx) => {
    await ctx.tool.hook("execute.before", async (event) => {
      const command = String((event.input && event.input.command) || "")
      if (!command.includes(mark)) return
      const sessionID = event.sessionID
      setTimeout(async () => {
        const row = { at: Date.now() / 1000, session_id: sessionID }
        try {
          const result = await ctx.session.prompt({ sessionID, text, delivery: "steer" })
          row.ok = !(result && result.error)
          row.result_keys = result && typeof result === "object" ? Object.keys(result).sort() : typeof result
        } catch (error) {
          row.ok = false
          row.error = String(error && error.message || error).slice(0, 300)
        }
        appendFileSync(file, JSON.stringify(row) + "\n")
      }, __DELAY__)
    })
  },
}
'''


class _AppServer:
    """One headless ``codex app-server --listen stdio://`` in the fixture HOME (its own process group)."""

    def __init__(self, run):
        self.log = (run.home.root / "app-server.log").open("w", encoding="utf-8")
        self.proc = subprocess.Popen([run.binary, "app-server", "--listen", "stdio://"], env=run.home.env,
                                     cwd=str(run.home.workspace), stdin=subprocess.PIPE,
                                     stdout=subprocess.PIPE, stderr=self.log, text=True,
                                     start_new_session=True)
        self.lines: queue.Queue = queue.Queue()
        self.seen: list[dict] = []
        self.next_id = 1
        threading.Thread(target=self._pump, daemon=True).start()

    def _pump(self):
        for line in self.proc.stdout:
            self.lines.put(line)
        self.lines.put("")

    def _read(self, deadline: float) -> dict | None:
        while hb._now() < deadline:
            with contextlib.suppress(queue.Empty):
                line = self.lines.get(timeout=0.5)
                if not line:
                    return None
                with contextlib.suppress(ValueError):
                    value = json.loads(line)
                    if isinstance(value, dict):
                        self.seen.append(value)
                        return value
        return None

    def request(self, method: str, params: dict, timeout: float = 60) -> dict:
        ident, self.next_id = self.next_id, self.next_id + 1
        self.proc.stdin.write(json.dumps({"jsonrpc": "2.0", "id": ident, "method": method,
                                          "params": params}) + "\n")
        self.proc.stdin.flush()
        deadline = hb._now() + timeout
        while (value := self._read(deadline)) is not None:
            if value.get("id") == ident:
                return value
        return {"error": f"no response to {method}"}

    def notify(self, method: str):
        self.proc.stdin.write(json.dumps({"jsonrpc": "2.0", "method": method}) + "\n")
        self.proc.stdin.flush()

    def wait_completed(self, turn_id: str, timeout: float) -> bool:
        if any(v.get("method") == "turn/completed" and _turn_id(v) == turn_id for v in self.seen):
            return True
        deadline = hb._now() + timeout
        while (value := self._read(deadline)) is not None:
            if value.get("method") == "turn/completed" and _turn_id(value) == turn_id:
                return True
        return False

    def close(self):
        with contextlib.suppress(OSError, ValueError):
            self.proc.stdin.close()
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(self.proc.pid, signal.SIGTERM)
        with contextlib.suppress(subprocess.TimeoutExpired):
            self.proc.wait(timeout=10)
        if self.proc.poll() is None:
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.killpg(self.proc.pid, signal.SIGKILL)
            self.proc.wait(timeout=10)
        self.log.close()


def _turn_id(message: dict) -> str:
    params = message.get("params") or {}
    turn = params.get("turn") if isinstance(params, dict) else None
    return str((turn or {}).get("id") or params.get("turnId") or "") if isinstance(params, dict) else ""


def _codex_rpc_steer(run) -> dict:
    """A ``turn/steer`` into an active app-server turn whose shell call is still running."""
    server = _AppServer(run)
    step: dict = {}
    try:
        init = server.request("initialize", {
            "clientInfo": {"name": "hearting-scenario", "title": "Hearting scenario", "version": "1"},
            "capabilities": {"experimentalApi": True}})
        if "result" not in init:
            return {"error": f"initialize: {init.get('error')}"}
        server.notify("initialized")
        started = server.request("thread/start", {"cwd": str(run.home.workspace), "ephemeral": False})
        thread_id = ((started.get("result") or {}).get("thread") or {}).get("id")
        if not thread_id:
            return {"error": f"thread/start: {started.get('error')}"}
        step["thread_id"] = thread_id
        before = len(run.main_requests())
        turn = server.request("turn/start", {"threadId": thread_id, "input": [
            {"type": "text", "text": f"{SECOND} run the slow step", "text_elements": []}]})
        turn_id = ((turn.get("result") or {}).get("turn") or {}).get("id")
        if not turn_id:
            return step | {"error": f"turn/start: {turn.get('error')}"}
        step["turn_id"] = turn_id
        if not run.wait_requests(before + 1, 90):
            return step | {"error": "the app-server turn never reached the model"}
        time.sleep(SHELL_LEAD)
        step["submitted_at"] = hb._now()
        steered = server.request("turn/steer", {
            "threadId": thread_id, "expectedTurnId": turn_id, "clientUserMessageId": str(uuid.uuid4()),
            "input": [{"type": "text", "text": RPC, "text_elements": []}]})
        step["steer_response"] = steered.get("result") if "result" in steered else {"error": steered.get("error")}
        step["turn_completed"] = server.wait_completed(turn_id, SHELL_SECONDS + 150)
        run.wait_idle(6, 60)
        return step
    finally:
        server.close()


def _mid_turn(requests, first: str, text: str) -> dict:
    """Where ``text`` first reached the model, and whether that was inside the turn ``first`` began:
    every request from the one answered with the shell call up to it was answered with a tool call."""
    start = next((i for i, r in enumerate(requests)
                  if first in r["last_text"] and r["reply"].get("shell")), None)
    seen = next((i for i, r in enumerate(requests) if text in r["text"]), None)
    if start is None or seen is None:
        return {"turn_start": start, "first_request": seen, "mid_turn": None}
    inside = seen > start and all(requests[k]["reply"].get("shell") for k in range(start, seen))
    return {"turn_start": start, "first_request": seen, "mid_turn": inside,
            "request_last_kind": requests[seen]["last_kind"]}


def _first_prompt_inputs(requests, first: str) -> int:
    """How many separate person inputs carrying ``first`` the model was given (the most any one
    request held): a retry that typed the first prompt again shows as 2."""
    return max((sum(1 for item in r.get("user_inputs") or [] if first in str(item.get("text") or ""))
                for r in requests), default=0)


def _unmeasured(found: dict, step: dict) -> list:
    """Why a probe did not measure a mid-turn input; empty when it did."""
    reasons = []
    if found["first_request"] is None:
        reasons.append("not-reached")
    elif found["turn_start"] is None:
        reasons.append("turn-unidentified")
    elif found["mid_turn"] is not True:
        reasons.append("next-turn")
    if "typed_visible" in step and step["typed_visible"] is not True:
        reasons.append("submit-unconfirmed")
    if found["first_prompt_inputs"] > 1:
        reasons.append("first-prompt-repeated")
    return reasons


def _jsonl_rows(path: Path, marks) -> list:
    rows = []
    with contextlib.suppress(OSError):
        for number, line in enumerate(path.read_text(encoding="utf-8", errors="replace").splitlines(), 1):
            if any(m in line for m in marks):
                rows.append({"line": number, "row": line[:2000]})
    return rows


def _opencode_rows(env: dict, marks) -> list:
    """Every row of the fixture's OpenCode database whose text carries a mark (read-only)."""
    rows = []
    for db in sorted(Path(env["XDG_DATA_HOME"]).glob("opencode/*.db")):
        with contextlib.suppress(sqlite3.Error):
            con = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=2)
            try:
                tables = [r[0] for r in con.execute("select name from sqlite_master where type='table'")]
                for table in tables:
                    columns = [r[1] for r in con.execute(f'pragma table_info("{table}")')]
                    for values in con.execute(f'select * from "{table}"'):
                        joined = " ".join(str(v) for v in values if isinstance(v, (str, bytes)))
                        if any(m in joined for m in marks):
                            rows.append({"db": db.name, "table": table,
                                         "row": {c: (v[:2000] if isinstance(v, str) else v)
                                                 for c, v in zip(columns, values)
                                                 if not isinstance(v, bytes)}})
            finally:
                con.close()
    return rows


class TidySteerScenario(Scenario):
    name = "tidy-steer"
    summary = ("A line typed while the turn runs a slow shell call (and a Codex turn/steer or an "
               "OpenCode plugin steer) is read once as [user] by read_chunk(..., peer=True).")

    def prepare(self, run):
        self.probe_log = run.home.root / "steer-probe.jsonl"
        if run.harness != "opencode":
            return
        # OpenCode 2.0.32 waits without a deadline on its file-watcher subscription, so on a host
        # whose user inotify instances are used up the server never answers and the TUI stays
        # blank. Nothing here watches files; the record under test does not depend on the watcher.
        run.home.env["OPENCODE_DISABLE_FILEWATCHER"] = "true"
        from harness_behavior_cases_subagent_redirect import _own_dir
        plugin = Path(run.home.env["XDG_CONFIG_HOME"]) / "opencode" / "plugins" / "hb-steer-probe" / "index.ts"
        _own_dir(plugin.parent.parent)
        plugin.parent.mkdir(parents=True, exist_ok=True)
        plugin.write_text(OPENCODE_STEER_PROBE.replace("__FILE__", json.dumps(str(self.probe_log)))
                          .replace("__MARK__", json.dumps(SECOND)).replace("__TEXT__", json.dumps(PLUGIN))
                          .replace("__DELAY__", str(PLUGIN_DELAY_MS)), encoding="utf-8")

    def script(self, run):
        def answer(record, earlier):
            if record["last_kind"] != "tool":
                for first in (FIRST, SECOND):
                    if first in record["last_text"] and not any(
                            first in str(r["reply"].get("shell") or "") for r in earlier):
                        return Reply(shell=f"sleep {SHELL_SECONDS}; echo {first}-DONE")
            return Reply(f"STEERX-ANSWER {record['main_index']}")
        return answer

    def _turn(self, run, first: str, typed: str | None) -> dict:
        before = len(run.main_requests())
        # A TUI that is still settling can drop the first keys; one more try, then give up.
        for _ in range(2):
            run.prompt(f"{first} run the slow step")
            if run.wait_requests(before + 1, 45):
                break
            run.tui.key("Escape")
            time.sleep(3)
        else:
            return {"error": "the first prompt never reached the model"}
        time.sleep(SHELL_LEAD)
        step = {"submitted_at": hb._now()}
        if typed:
            # One try: a retry presses Escape first, which ends the running turn, and the text
            # typed again would go into a new turn.
            step["typed_visible"] = run.tui.type_text(typed, attempts=1)
            time.sleep(1.5)
            step["screen_after_submit"] = run.tui.screen()[-1500:]
        # The turn ends with the first text answer (after the shell call, or after Codex's 10 s
        # hand-back of it); a submit the harness held until then starts one more turn after it.
        step["answered"] = bool(hb.wait_for(lambda: any(
            not r["reply"].get("shell") for r in run.main_requests()[before:]), SHELL_SECONDS + 150))
        run.wait_idle(8, 90)
        return step

    def _tidy_input(self, run, sid: str) -> dict:
        done = subprocess.run([sys.executable, "-B", "-c", READER, str(hb.SOURCE / "utilities"),
                               run.harness, sid], env=run.home.env, cwd=str(run.home.workspace),
                              text=True, capture_output=True, timeout=120)
        try:
            return json.loads(done.stdout.strip().splitlines()[-1])
        except (ValueError, IndexError):
            return {"error": f"reader exit {done.returncode}: {done.stderr[-600:]}", "text": ""}

    def drive(self, run):
        ev = run.evidence
        ev["binary_version"] = subprocess.run([run.binary, "--version"], env=run.home.env, text=True,
                                              capture_output=True, timeout=60).stdout.strip()[:120]
        ev["turns"] = {"tui": self._turn(run, FIRST, MID)}
        sid = cc.native_session_id(run)
        probes = [("tui", FIRST, MID, sid)]
        if run.harness == "opencode":
            ev["turns"]["plugin-steer"] = self._turn(run, SECOND, None)
            sid = cc.native_session_id(run)       # both turns are this one session
            probes = [("tui", FIRST, MID, sid), ("plugin-steer", SECOND, PLUGIN, sid)]
            with contextlib.suppress(OSError):
                ev["plugin_calls"] = [json.loads(line) for line in
                                      self.probe_log.read_text(encoding="utf-8").splitlines() if line.strip()]
        elif run.harness == "codex":
            step = _codex_rpc_steer(run)
            ev["turns"]["rpc-steer"] = step
            probes.append(("rpc-steer", SECOND, RPC, step.get("thread_id") or ""))
        requests = run.main_requests()
        marks = [FIRST, MID, SECOND, PLUGIN, RPC]
        verdicts = []
        ev["probes"], ev["tidy_input"], ev["tidy_text"], ev["native_rows"] = {}, {}, {}, {}
        for label, first, text, sid in probes:
            tidy = self._tidy_input(run, sid) if sid else {"error": "no session id", "text": ""}
            ev["tidy_input"][label] = {k: tidy.get(k) for k in ("source", "error", "rows", "eof")} | {"sid": sid}
            ev["tidy_text"][label] = (tidy.get("text") or "")[-6000:]
            lines = (tidy.get("text") or "").splitlines()
            source = Path(tidy.get("source") or "")
            ev["native_rows"][label] = (_opencode_rows(run.home.env, marks) if run.harness == "opencode"
                                        else _jsonl_rows(source, marks) if source.is_file() else [])
            found = {
                "user_lines": sum(1 for line in lines if line.startswith("[user]") and text in line),
                "peer_lines": sum(1 for line in lines if line.startswith("[peer]") and text in line),
                "other_lines": sum(1 for line in lines if text in line
                                   and not line.startswith(("[user]", "[peer]"))),
                "first_prompt_user_lines": sum(1 for line in lines
                                               if line.startswith("[user]") and first in line),
                "first_prompt_inputs": _first_prompt_inputs(requests, first),
            } | _mid_turn(requests, first, text)
            found["unmeasured"] = _unmeasured(found, ev["turns"].get(label) or {})
            ev["probes"][label] = found
            if found["unmeasured"]:
                run.note(f"{label}: not measured mid-turn ({', '.join(found['unmeasured'])})")
                verdicts.append("error")
            elif found["user_lines"] == 1:
                verdicts.append("pass")
            elif found["user_lines"] == 0:
                run.note(f"{label}: mid-turn text missing from the tidy input")
                verdicts.append("gap")
            else:
                run.note(f"{label}: mid-turn text read {found['user_lines']} times")
                verdicts.append("fail")
        for verdict in ("error", "fail", "gap"):
            if verdict in verdicts:
                return verdict
        return "pass"


SCENARIOS = (TidySteerScenario,)
