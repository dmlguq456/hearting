#!/usr/bin/env python3
"""Idle-adopt scenarios for ``harness_behavior_scenarios.py`` (OpenCode, 2026-11-29).

A resting OpenCode window inside the session shell took one click after its last prompt, so
the shell keeps it ``unsettled``. Installing a release then starts the OpenCode plugin again,
and the new instance has seen no event of that resting session. The plugin now runs its tick
from its start and adds the resting root sessions of its directory that a peer message waits
for to its own list. Each scenario asks whether the message reaches the model through that
tick with no typed input, and whether what must wait or stay out does.

``opencode-idle-adopt-rest``        one click, release B: the message arrives, once
``opencode-idle-adopt-busy``        a turn is running after the install: the message waits for it
``opencode-idle-adopt-permission``  a native permission form is open: nothing is sent until answered
``opencode-idle-adopt-foreign``     the message is for another directory's session: this window
                                    does not receive it and the row stays pending

OpenCode only (the plugin courier); another harness is ``not-produced``. Synthetic data
stays under the fixture root.
"""
from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parent))
from harness_behavior_scenarios import Reply, wait_for  # noqa: E402
from harness_behavior_cases_b import send_peer, session_id  # noqa: E402
import harness_behavior_cases_session_upgrade as su  # noqa: E402

TOKEN = "SCENARIO-IDLEADOPT-PEER"
REACH_WAIT = 30         # seconds the message may take with no typed input
QUIET_WAIT = 20         # seconds a window that must wait is watched for a send it must not get


def click(run, x: int, y: int) -> None:
    run.tui._tmux("send-keys", "-t", "scenario", "-l", "\x1b[<0;%d;%dM\x1b[<0;%d;%dm" % (x, y, x, y))


def plugin_rows(run, sid: str) -> list[dict]:
    """The plugin's own diagnostic rows (JSON lines under the fixture state) that name ``sid``."""
    rows = []
    for key in ("XDG_STATE_HOME", "XDG_DATA_HOME"):
        for path in Path(run.home.env[key]).rglob("*.jsonl"):
            try:
                lines = path.read_text(encoding="utf-8", errors="replace").splitlines() if path.stat().st_size < 4_000_000 else []
            except OSError:
                continue
            for line in lines:
                try:
                    row = json.loads(line) if sid in line else None
                except ValueError:
                    continue
                if isinstance(row, dict) and isinstance(row.get("extra"), dict):
                    rows.append(row)
    return rows


def arrived(run, start: int) -> bool:
    return any(TOKEN in row["text"] for row in run.main_requests()[start:])


class IdleAdoptRestScenario(su.SessionUpgradeScenario):
    name = "opencode-idle-adopt-rest"
    summary = ("A resting OpenCode window that took one click after its last prompt gets release B "
               "installed; a peer message reaches the model within 30 s with no typed input, once.")
    hold_first = False      # True: a state is made before the message and must keep it waiting

    def hold_window(self, run) -> bool:
        """Leave the window in the state under test; False when it could not be made."""
        return True

    def release_state(self, run):
        return None

    def target(self, run) -> dict | None:
        """The message to send: the result of ``send_peer`` (None when it could not be)."""
        return send_peer(run, f"[report] {TOKEN} install notice", obligation=False)

    def drive(self, run):
        ev = run.evidence.setdefault("idle_adopt", {})
        if run.harness != "opencode":
            run.note("OpenCode only: the plugin courier this checks")
            return su.NOT_PRODUCED
        if not self.first_turn(run) or not session_id(run):
            run.note("no first turn or session id")
            return "inconclusive"
        time.sleep(3)
        click(run, 30, 10)      # an empty spot: the shell keeps the window unsettled from here on
        time.sleep(3)
        ev["install_b"] = {k: v for k, v in su.install_release_b(run).items() if k != "log"}
        if ev["install_b"].get("exit") != 0:
            run.note("release B activation failed")
            return "inconclusive"
        time.sleep(10)
        if not self.hold_window(run):
            return su.NOT_PRODUCED
        start = len(run.main_requests())
        sent_at = time.time()
        sent = self.target(run)
        if not sent or not sent.get("ref"):
            run.note("no pending delivery reference was created")
            return "inconclusive"
        return self.check(run, ev, start, sent_at, sent)

    def check(self, run, ev, start, sent_at, sent):
        if self.hold_first:
            ev["screen_has_message_while_held"] = bool(wait_for(lambda: TOKEN in run.tui.screen(), QUIET_WAIT))
            ev["sent_while_held"] = arrived(run, start)
            if ev["sent_while_held"] or ev["screen_has_message_while_held"]:
                run.note("the message went in while the turn or form was open")
                return "fail"
            self.release_state(run)
        reached = wait_for(lambda: arrived(run, start), REACH_WAIT)
        ev["seconds_to_model"] = round(time.time() - sent_at, 1) if reached else None
        run.wait_idle(6, 40)
        # Every later request carries the delivered text in its history, so the most any one
        # request holds is how many times it was delivered.
        ev["arrivals"] = max([row["text"].count(TOKEN) for row in run.main_requests()] or [0])
        if not reached:
            run.note(f"the peer message did not reach the model within {REACH_WAIT} s")
            return "fail"
        if ev["arrivals"] != 1:
            run.note("the peer message was delivered more than once")
            return "fail"
        return "pass"


class IdleAdoptBusyScenario(IdleAdoptRestScenario):
    name = "opencode-idle-adopt-busy"
    summary = ("A turn is running (the model's reply is held) after release B is installed: the peer "
               "message waits for it and arrives once the turn has ended.")
    hold_first = True

    def hold_window(self, run):
        before = len(run.main_requests())
        run.tui.type_text("SCENARIO-UPGRADE-LONG run")
        if not run.wait_requests(before + 1, 60):
            run.note(f"{su.NOT_PRODUCED}: the long turn never started")
            return False
        time.sleep(3)
        return True

    def release_state(self, run):
        self.gate.set()
        run.wait_idle(6, 90)


class IdleAdoptPermissionScenario(IdleAdoptRestScenario):
    name = "opencode-idle-adopt-permission"
    summary = ("A native permission form is open when the peer message waits: nothing is sent while "
               "the form is open, and the message arrives once it is answered.")
    hold_first = True
    ASK = "SCENARIO-IDLEADOPT-ASK"

    def prepare(self, run):
        super().prepare(run)
        # A native question is redirected by Hearting's own plugin; a shell call that asks
        # for permission keeps a native form open in the same turn instead.
        path = Path(run.home.env["XDG_CONFIG_HOME"]) / "opencode" / "opencode.json"
        config = json.loads(path.read_text(encoding="utf-8"))
        config["permission"] = dict(config.get("permission") or {}, bash="ask")
        path.write_text(json.dumps(config, indent=1), encoding="utf-8")

    def script(self, run):
        answer = super().script(run)

        def ask(record, earlier):
            if record["last_kind"] != "tool" and self.ASK in record["last_text"]:
                return Reply(shell="echo SCENARIO-IDLEADOPT-ASKED")
            return answer(record, earlier)
        return ask

    def form_open(self, run) -> bool:
        screen = run.tui.screen().lower()
        return "allow once" in screen or "permission required" in screen

    def hold_window(self, run):
        start = len(run.main_requests())
        run.tui.type_text(f"{self.ASK} run it")
        if not run.wait_requests(start + 1, 60) or not wait_for(lambda: self.form_open(run), 30):
            run.note(f"{su.NOT_PRODUCED}: the permission form never reached the screen")
            return False
        time.sleep(3)
        self.step_count = len(run.main_requests())
        return True

    def release_state(self, run):
        for keys in (["Enter"], ["Enter"], ["Tab", "Enter"]):
            run.tui.key(*keys)
            if wait_for(lambda: len(run.main_requests()) > self.step_count, 8):
                break
        run.wait_idle(5, 60)


class IdleAdoptForeignScenario(IdleAdoptRestScenario):
    name = "opencode-idle-adopt-foreign"
    summary = ("The peer message is for a session of another directory: this window does not "
               "receive it, and the row stays pending.")
    hold_first = True

    def other_session(self, run) -> str | None:
        """A session of another directory in the same data store, made by a headless run."""
        other = Path(run.home.root) / "other-directory"
        other.mkdir(exist_ok=True)
        try:
            done = subprocess.run([run.binary, "run", "--format", "json", "SCENARIO-IDLEADOPT-OTHER hello"],
                                  cwd=other, env=run.home.env, capture_output=True, text=True,
                                  stdin=subprocess.DEVNULL, timeout=60)
            out, err = done.stdout, done.stderr
        except subprocess.TimeoutExpired as error:
            out, err = (error.stdout or b"").decode(errors="replace"), (error.stderr or b"").decode(errors="replace")
            run.evidence.setdefault("idle_adopt", {})["other_run_timeout"] = (out + err)[-600:]
        for line in out.splitlines():
            try:
                sid = json.loads(line).get("sessionID")
            except ValueError:
                continue
            if sid:
                return sid
        run.note("the other directory's session was not made: " + (err or out)[-300:])
        return None

    def hold_window(self, run):
        self.foreign = self.other_session(run)
        return bool(self.foreign)

    def target(self, run):
        own = run.evidence["session_id"]
        run.evidence["session_id"] = self.foreign
        try:
            return send_peer(run, f"[report] {TOKEN} for another directory", obligation=False)
        finally:
            run.evidence["session_id"] = own

    def check(self, run, ev, start, sent_at, sent):
        # Another directory's session is none of this window's: its plugin instance reads the
        # session, sees another directory and sends nothing to it. (The fixture has no window
        # for that session, so another path of the fixture may still deliver the row; only what
        # this window's own process wrote about it is judged: it wrote nothing.)
        time.sleep(QUIET_WAIT)
        # This window's process is the one that wrote rows for the window's own session.
        window = {row.get("pid") for row in plugin_rows(run, run.evidence["session_id"])}
        ev["window_pids"] = sorted(pid for pid in window if pid)
        mine = [row for row in plugin_rows(run, self.foreign) if row.get("pid") in window]
        ev["window_trace"] = sorted({f'{row["extra"].get("stage")}:{row["extra"].get("reason")}' for row in mine})
        if not ev["window_pids"]:
            run.note("no plugin row of this window was found: nothing to judge")
            return "inconclusive"
        if mine:
            run.note("this window's plugin took up another directory's session")
            return "fail"
        return "pass"


SCENARIOS = (IdleAdoptRestScenario, IdleAdoptBusyScenario, IdleAdoptPermissionScenario,
             IdleAdoptForeignScenario)
