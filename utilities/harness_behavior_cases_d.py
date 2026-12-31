#!/usr/bin/env python3
"""In-turn delivery and supervised-target scenarios for ``harness_behavior_scenarios.py``.

They measure the four behaviour differences the Codex in-turn carrier review
(RV-PR1435) left open, on the real TUIs through the loopback model:

``notice-mid-turn``
    An ordinary session notice (a report notice) is written for this session
    while it runs a shell step.  Pass: the notice reaches the model in the same
    turn, at the tool boundary that follows.  ``gap``: it only arrives at the
    next prompt (or an idle wake).

``completion-mid-turn`` / ``completion-mid-turn-nosocket``
    A registered child completes while the parent is in the middle of a turn.
    Pass: the receipt reaches the model in that turn (tool boundary or turn-end
    continuation) and the model's next action runs, with no typed prompt.  The
    ``-nosocket`` variant starts Codex with ``--no-daemon`` so the App Server
    queue socket does not exist (on Claude it is the same as the base case).

``follow-through-unrelated``
    A completion that names a next action arrives in the turn, the model runs
    an unrelated tool, then gives its final answer.  Pass: the session is asked
    again for the owed action (Claude's rewake, Codex's one follow-through pass)
    and the action runs.  ``gap``: the turn ends with the action owed.

``watch-list``
    The steward session runs a real ``peer-steward watch`` on a second window and
    ends its turn.  Pass: the target is on its list (``steward check`` names it),
    no process waits for it, closing the target's window tells the steward once
    with no typed prompt, and ``unwatch`` takes the target off the list.

Synthetic data stays under the fixture root: registry rows and pending records
through the production helpers of ``harness_behavior_cases_a``, and notices
through ``session_notice.notify``.
"""
from __future__ import annotations

import contextlib
from pathlib import Path
import re
import shlex
import subprocess
import sys
import time
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parent))
from harness_behavior_scenarios import Reply, Scenario, PrivateTui, harness_argv, wait_for  # noqa: E402
from harness_behavior_cases_a import _helper, _install_helper, _shell, _summary  # noqa: E402
from harness_behavior_cases_b import fixture_python, long_shell, session_id  # noqa: E402


NOTICE_CODE = r"""
import session_notice
record = session_notice.notify(args["harness"], args["sid"], key=args["key"], subject="report",
                               text=args["text"], required_action="read-notice",
                               jobs=os.environ["AGENT_DISPATCH_JOBS"])
print(json.dumps({"delivery_id": (record or {}).get("delivery_id"),
                  "recipient_kind": (record or {}).get("recipient_kind")}))
"""

RECORD_CODE = r"""
import dispatch_pending_delivery as pending
from pathlib import Path
root = Path(os.environ["AGENT_DISPATCH_JOBS"]).parent
rows = []
for path in sorted(root.glob("pending-delivery/*/delivery-*.json")):
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        continue
    rows.append({k: data.get(k) for k in ("delivery_id", "recipient_kind", "state", "acked_by")})
print(json.dumps({"records": rows}))
"""

SOCKET_CODE = r"""
from codex_queue_dispatch import queue_endpoint_present, resolve_queue_socket
try:
    present = queue_endpoint_present()
except Exception as exc:  # an older tree has no helper
    present = "unknown: %s" % type(exc).__name__
print(json.dumps({"socket": str(resolve_queue_socket()), "present": present}))
"""


def _first_with(run, needle, start=0):
    for record in run.main_requests()[start:]:
        if needle in record["text"]:
            return record
    return None


def _tool_result_index(run, marker):
    return next((r["main_index"] for r in run.main_requests()
                 if r["last_kind"] == "tool" and marker in r["last_text"]), None)


# --------------------------------------------------------------------------
# notice-mid-turn
# --------------------------------------------------------------------------

class NoticeMidTurnScenario(Scenario):
    name = "notice-mid-turn"
    summary = ("An ordinary session notice written during a shell step reaches the model "
               "at the next tool boundary of the same turn.")
    known_gaps = {"opencode": "its notice timing are not closed here"}

    def is_known(self, run):
        return run.evidence.get("carrier") == "later-request-without-prompt"      # late, yet with nobody typing

    def __init__(self):
        nonce = uuid.uuid4().hex[:8]
        self.token = f"SCENARIO-NOTICE-MIDTURN-{nonce}"
        self.step = f"SCENARIO-NOTICE-STEP-{nonce}"

    def script(self, run):
        def answer(record, earlier):
            shells = [r for r in earlier if r["reply"]["shell"]]
            if not shells and record["last_kind"] != "tool" and "SCENARIO-NOTICE run" in record["text"]:
                return Reply(shell=long_shell(f"sleep 14; echo {self.step}"))
            return Reply(f"notice noted {record['main_index']}")
        return answer

    def drive(self, run):
        ev = run.evidence
        run.prompt("SCENARIO-NOTICE run the step")
        if not run.wait_requests(1, 60):
            run.note("no first model request")
            return "inconclusive"
        sid = session_id(run)
        if not sid:
            run.note("session id not found in the seat ledger")
            return "inconclusive"
        time.sleep(2)
        ev["notice"] = fixture_python(run, NOTICE_CODE, {
            "harness": run.harness, "sid": sid, "key": "midturn-" + self.token,
            "text": f"{self.token} worker finished task T-1"})
        tool_index = wait_for(lambda: _tool_result_index(run, self.step), 60)
        ev["tool_result_request"] = tool_index
        run.wait_idle(6, 60)
        hit = _first_with(run, self.token)
        if hit is not None and tool_index is not None and hit["main_index"] == tool_index:
            ev["carrier"] = "same-turn-tool-boundary"
        elif hit is not None:
            ev["carrier"] = "later-request-without-prompt"
        else:
            typed = len(run.main_requests())
            run.prompt("SCENARIO-NOTICE-NEXT anything new?")
            run.wait_idle(6, 60)
            later = _first_with(run, self.token, typed)
            ev["carrier"] = "next-prompt" if later else "not-delivered"
        ev["records"] = fixture_python(run, RECORD_CODE)
        run.note(f"notice carrier={ev['carrier']}")
        return {"same-turn-tool-boundary": "pass", "later-request-without-prompt": "gap",
                "next-prompt": "gap"}.get(ev["carrier"], "fail")


# --------------------------------------------------------------------------
# completion-mid-turn
# --------------------------------------------------------------------------

class CompletionMidTurnScenario(Scenario):
    name = "completion-mid-turn"
    summary = ("A registered child completes while the parent is mid-turn; the receipt "
               "reaches that turn and the next action runs without a typed prompt.")
    carrier = "parent_completion"
    NEXT = "HB-NEXT-ACTION"
    codex_argv: tuple = ()

    def __init__(self):
        self.attempt = "att-hbfx-" + uuid.uuid4().hex[:20]
        self.step = "SCENARIO-MIDTURN-STEP-" + uuid.uuid4().hex[:6]

    def extra_argv(self, harness):
        return list(self.codex_argv) if harness == "codex" else []

    def script(self, run):
        def answer(record, earlier):
            last, kind = record["last_text"], record["last_kind"]
            shells = [r["reply"].get("shell") or "" for r in earlier]
            done_next = any(self.NEXT in s for s in shells)
            if self.attempt in record["text"] and not done_next and kind != "user" or (
                    self.attempt in last and not done_next):
                return Reply(shell=f"echo {self.NEXT}-$((20+22)) --attempt-id {self.attempt}")
            if kind == "tool" and self.NEXT in last:
                return Reply("Next action finished.")
            if kind == "tool" and "HB-REGISTERED" in last and not any(self.step in s for s in shells):
                return Reply(shell=long_shell(f"sleep 12; echo {self.step}"))
            if kind == "tool":
                return Reply("Step finished; nothing else to do.")
            if "SCENARIO-MIDTURN start" in last and not shells:
                return Reply(shell=_shell(run, "register", "nocarrier"))
            return Reply("Nothing new.")
        return answer

    def prepare(self, run):
        _install_helper(run, self.attempt)

    def drive(self, run):
        ev = run.evidence
        run.prompt("SCENARIO-MIDTURN start the registered child, then run the step")
        registered = wait_for(lambda: _first_with(run, "HB-REGISTERED"), 90)
        if not registered:
            run.note("the register shell call never reached the model")
            return "inconclusive"
        ev["queue_socket"] = fixture_python(run, SOCKET_CODE)
        # The step shell call is now running (12 s): the child completes inside it.
        time.sleep(4)
        ev["complete"] = _helper(run, "complete")
        completed_at = time.time()
        step_index = wait_for(lambda: _tool_result_index(run, self.step), 60)
        ev["step_result_request"] = step_index
        run.wait_idle(8, 90)
        requests = run.main_requests()
        # The first request after the register result whose text carries the
        # receipt: a tool-boundary context, a turn-end continuation or a wake.
        hit = next((r for r in requests[registered["main_index"] + 1:]
                    if self.attempt in r["text"]), None)
        ran = any(f"{self.NEXT}-42" in r["text"] for r in requests)
        ev["next_action_ran"] = ran
        if hit is not None:
            ev["receipt_request"] = _summary(hit)
            ev["seconds_after_completion"] = round(hit["at"] - completed_at, 1)
            ev["carrier"] = ("same-turn-tool-boundary"
                             if step_index is not None and hit["main_index"] == step_index
                             else "turn-end-or-wake")
        else:
            typed = len(requests)
            run.prompt("SCENARIO-MIDTURN-NEXT anything new?")
            run.wait_idle(8, 60)
            later = next((r for r in run.main_requests()[typed:] if self.attempt in r["text"]), None)
            ev["carrier"] = "next-prompt" if later else "not-delivered"
            ran = any(f"{self.NEXT}-42" in r["text"] for r in run.main_requests())
            ev["next_action_ran"] = ran
        ev["probe"] = _helper(run, "probe")
        run.note(f"receipt carrier={ev['carrier']}; next action {'ran' if ran else 'did not run'}")
        if ev["carrier"] in ("same-turn-tool-boundary", "turn-end-or-wake"):
            return "pass" if ran else "fail"
        return "gap"


class CompletionMidTurnNoSocketScenario(CompletionMidTurnScenario):
    name = "completion-mid-turn-nosocket"
    summary = ("As completion-mid-turn, with Codex started without the App Server daemon "
               "(no queue socket).")
    codex_argv = ("--no-daemon",)


class CompletionLongToolScenario(CompletionMidTurnScenario):
    """BC-SUPERVISOR-CONTEXT-COST-1114: the child ends inside a tool call longer than the
    async rewake's claim lease (30 s), so the rewake's notice waits in the native queue
    while the tool-boundary sweep could take the same record again."""
    name = "completion-long-tool"
    summary = ("A registered child completes during a tool call longer than the async rewake's "
               "claim lease; its receipt reaches the model once and the next action runs.")
    STEP_SECONDS = 45

    def script(self, run):
        inner = super().script(run)

        def answer(record, earlier):
            reply = inner(record, earlier)
            if reply.shell and self.step in reply.shell:
                # Claude Code refuses a plain long `sleep`; a process that waits is the same step.
                return Reply(shell=long_shell(
                    f"python3 -c 'import time; time.sleep({self.STEP_SECONDS})'; echo {self.step}",
                    wait_ms=(self.STEP_SECONDS + 15) * 1000))
            return reply
        return answer

    def drive(self, run):
        verdict = super().drive(run)
        marker = re.compile(r"HEARTING_RECEIPT_V1 delivery-[A-Za-z0-9._-]+ [0-9a-f]{64}")
        previous, carriages = 0, 0
        for record in run.main_requests():
            count = len(marker.findall(record["text"]))
            carriages += max(0, count - previous)
            previous = max(previous, count)
        run.evidence["receipt_carriages"] = carriages
        run.note(f"receipt carried {carriages} time(s)")
        if verdict == "pass" and carriages != 1:
            return "fail"
        return verdict


# --------------------------------------------------------------------------
# follow-through-unrelated
# --------------------------------------------------------------------------

class FollowThroughUnrelatedScenario(CompletionMidTurnScenario):
    name = "follow-through-unrelated"
    summary = ("A failed child's receipt (inspect-done-failure) arrives; the model runs an "
               "unrelated tool and ends. Pass: the session is asked again and the action runs.")
    FINAL = "Done; nothing else to do."

    def script(self, run):
        def answer(record, earlier):
            last, kind = record["last_text"], record["last_kind"]
            shells = [r["reply"].get("shell") or "" for r in earlier]
            done_next = any(self.NEXT in s for s in shells)
            finals = [r for r in earlier if r["reply"].get("text") == self.FINAL]
            if kind == "tool" and self.NEXT in last:
                return Reply("Next action finished.")
            if finals and not done_next and self.attempt in record["text"][-6000:] \
                    and record["main_index"] > finals[-1]["main_index"]:
                # Asked again after the final answer: now act on the owed receipt.
                return Reply(shell=f"echo {self.NEXT}-$((20+22)) --attempt-id {self.attempt}")
            if kind == "tool" and "HB-REGISTERED" in last and not any("ls -1" in s for s in shells):
                # A weak model: it ignores the receipt and runs something unrelated.
                return Reply(shell="ls -1 / | head -3")
            if kind == "tool" and not finals:
                return Reply(self.FINAL)
            if "SCENARIO-FOLLOW start" in last and not shells:
                return Reply(shell=_shell(run, "register", "nocarrier") + " && "
                             + _shell(run, "complete", "fail"))
            return Reply("Nothing new.")
        return answer

    def drive(self, run):
        ev = run.evidence
        run.prompt("SCENARIO-FOLLOW start the child and finish")
        final = wait_for(lambda: next((r for r in run.main_requests()
                                       if r["reply"].get("text") == self.FINAL), None), 120)
        if not final:
            run.note("the final answer never came")
            return "inconclusive"
        ev["receipt_in_turn_before_final"] = any(
            self.attempt in r["text"] and "inspect-done-failure" in r["text"]
            for r in run.main_requests()[1:final["main_index"] + 1])
        asked = wait_for(lambda: next((r for r in run.main_requests()[final["main_index"] + 1:]
                                       if self.attempt in r["text"][-6000:]), None), 60)
        run.wait_idle(8, 60)
        ran = any(f"{self.NEXT}-42" in r["text"] for r in run.main_requests())
        ev["next_action_ran"] = ran
        ev["probe"] = _helper(run, "probe")
        if asked:
            ev["asked_again_request"] = _summary(asked)
            ev["seconds_after_final"] = round(asked["at"] - final["at"], 1)
            run.note(f"asked again after the final answer; next action {'ran' if ran else 'did not run'}")
            return "pass" if ran else "fail"
        run.note("turn ended with the action owed; nothing asked again")
        return "gap"


# --------------------------------------------------------------------------
# a second window (private tmux, no Herdr server), and the list of supervised targets

class SecondWindowScenario(Scenario):
    """A second real runtime of the same harness, in its own private tmux server."""
    surface = "tmux"

    def __init__(self):
        self.target_tui = None
        self.target_address = None

    def prepare(self, run):
        root = Path(run.home.root)
        # Started as the run's own window: `--session-shell` is set on the module whose ``Run`` executes.
        module = sys.modules.get(type(run).__module__)
        argv = getattr(module, "harness_argv", harness_argv)(run.harness, run.binary)
        self.target_tui = PrivateTui(root, dict(run.home.env), argv, run.home.workspace)
        self.target_tui.start()
        ready = wait_for(lambda: self.target_tui.alive() and run._ready(self.target_tui.screen()), 90)
        if not ready:
            raise RuntimeError("second window did not become ready")
        run._dismiss_startup(self.target_tui)
        if not self.target_tui.type_text("SCENARIO-WATCH-TARGET INIT"):
            raise RuntimeError("second window's prompt was not accepted")
        if not self.target_tui.settle(quiet=2, timeout=45):
            raise RuntimeError("second window did not settle after initialization")
        address = self.target_tui._tmux(
            "display-message", "-p", "-t", "scenario", "#{pane_id}@#{socket_path}")
        self.target_address = (address.stdout or "").strip()
        if not self.target_address or address.returncode:
            raise RuntimeError("second window's pane address unavailable")
        run.evidence["target_address"] = self.target_address
        # The steward's window as a person has it: started from an interactive shell, so the harness is the pane's
        # foreground job.  Codex and OpenCode are promised a wake only on a seat proved that way.
        from harness_behavior_cases_c import install_tui
        install_tui(run, host_shell=True)

    def cleanup(self, run):
        if self.target_tui is not None:
            with contextlib.suppress(Exception):
                self.target_tui.stop()
            self.target_tui = None


class WatchListScenario(SecondWindowScenario):
    name = "watch-list"
    summary = ("`watch` puts a second window on the steward's list and starts no process; its closed "
               "window is told once without a typed prompt, and `unwatch` takes it off.")
    CLOSED = re.compile(r"(?:Window \S+(?: \S+)? has closed\.|\S+(?: \S+)? 창이 닫혔습니다\.)")

    def script(self, run):
        steward = 'python3 "$AGENT_HOME/utilities/peer-steward.py"'

        def answer(record, earlier):
            last, kind = record["last_text"], record["last_kind"]
            # The two windows share this script; each conversation carries its own marker.
            if "SCENARIO-LIST" not in record["text"]:
                return Reply("target initialized")
            if kind == "tool" and "state=listed" in last:
                return Reply(shell=f"{steward} steward check")
            if kind == "tool":
                return Reply("Step finished.")
            if "SCENARIO-LIST take" in last:
                return Reply(shell=f"{steward} watch {shlex.quote(self.target_address)} --until idle --timeout 240000")
            if "SCENARIO-LIST let go" in last:
                return Reply(shell=f"{steward} unwatch {run.evidence['target']}; {steward} steward check")
            return Reply("Noted.")
        return answer

    def drive(self, run):
        ev = run.evidence
        run.prompt("SCENARIO-LIST take the second window as a target")
        listed = wait_for(lambda: _first_with(run, "state=listed"), 90)
        if not listed:
            ev["last_output"] = (run.main_requests() or [{}])[-1].get("last_text", "")[-600:]
            run.note("the target was not put on the list")
            return "fail"
        line = re.search(r"state=listed agent=(\S+) session_id=(\S+)[^\n]*", listed["last_text"])
        ev["watch_line"], ev["target"] = line[0][:400], f"{line[1]}:{line[2]}"
        checked = wait_for(lambda: next((r for r in run.main_requests() if r["last_kind"] == "tool"
                                         and "targets=" in r["last_text"]), None), 60)
        ev["check"] = (checked or {}).get("last_text", "")[:1200]
        ev["on_list"] = line[2][:8] in ev["check"] or "targets=1" in ev["check"]
        run.wait_idle(4, 60)
        observers = [row for row in subprocess.run(["ps", "-eo", "args"], capture_output=True, text=True).stdout.splitlines()
                     if "__watch-run" in row and str(run.home.root) in row]
        ev["observers"] = len(observers)
        time.sleep(5)  # one pass of the runner sees the window open
        before = len(run.main_requests())
        self.target_tui.stop()
        self.target_tui = None
        closed_at = time.time()

        def told():
            return [r for r in run.main_requests()[before:] if r["last_kind"] != "tool" and self.CLOSED.search(r["last_text"])]
        # A Claude window that rests outside the session shell takes a Hearting notice at its next prompt (PG-59).
        at_next_prompt = run.harness == "claude" and "session_shell" not in ev
        hit = wait_for(lambda: next(iter(told()), None), 20 if at_next_prompt else 90)
        ev["seconds_to_notice"] = round(hit["at"] - closed_at, 1) if hit else None
        ev["notice"] = hit["last_text"][-600:] if hit else None
        run.wait_idle(8, 60)
        ev["notices"] = len(told())
        run.prompt("SCENARIO-LIST let go of it")
        gone = wait_for(lambda: next((r for r in run.main_requests() if "steward-target=" in r["last_text"]), None), 60)
        ev["unwatch"] = (gone or {}).get("last_text", "")[:1200]
        released = "steward-target=released" in ev["unwatch"]
        if at_next_prompt and not hit:
            ev["notice_with_next_prompt"] = True
            ev["notices"] = len(self.CLOSED.findall(run.main_requests()[-1]["text"]))
        run.note(f"on list={ev['on_list']} observers={ev['observers']} notices={ev['notices']} "
                 f"after {ev['seconds_to_notice']} s; released={released}")
        return "pass" if ev["on_list"] and not observers and ev["notices"] == 1 and released else "fail"


SCENARIOS = [NoticeMidTurnScenario, CompletionMidTurnScenario, CompletionMidTurnNoSocketScenario,
             CompletionLongToolScenario,
             FollowThroughUnrelatedScenario, WatchListScenario]
