#!/usr/bin/env python3
"""Idle-hold scenarios for ``harness_behavior_scenarios.py`` (OpenCode, 2026-11-29).

A resting OpenCode window inside the session shell took a key after its last prompt, so
the shell keeps it ``unsettled`` (one click can open an OpenCode dialog). Installing a
release then restarts the OpenCode plugin, whose new instance has seen no event of that
resting session. Each scenario asks whether another session's peer message still reaches
it through the plugin with no typed input, and whether what the window shows is left alone.

``opencode-idle-hold-install``           one click on an empty spot, then release B
``opencode-idle-hold-install-dialog``    the click on the own message line opened "Message Actions"
``opencode-idle-hold-install-draft``     an unsent draft sits in the composer
``opencode-idle-hold-install-permission`` a native permission form is open: nothing is sent
                                          until it is answered, then the message arrives

OpenCode only (the plugin courier); another harness is ``not-produced``. Synthetic data
stays under the fixture root.
"""
from __future__ import annotations

import json
from pathlib import Path
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parent))
from harness_behavior_scenarios import Reply, wait_for  # noqa: E402
from harness_behavior_cases_b import send_peer, session_id  # noqa: E402
import harness_behavior_cases_session_upgrade as su  # noqa: E402

TOKEN = "SCENARIO-IDLEHOLD-PEER"
REACH_WAIT = 30         # seconds the message may take with no typed input
QUIET_WAIT = 20         # seconds a held window is watched for a send it must not get
DIALOG = "Message Actions"
DRAFT = "SCENARIO-DRAFT keep me"


def native_rows(run) -> list[str]:
    return [su.native_part(row) for row in su.screen_rows(run.tui.screen())]


def click(run, x: int, y: int) -> None:
    run.tui._tmux("send-keys", "-t", "scenario", "-l", "\x1b[<0;%d;%dM\x1b[<0;%d;%dm" % (x, y, x, y))


def arrived(run, start: int) -> bool:
    return any(TOKEN in row["text"] for row in run.main_requests()[start:])


class IdleHoldInstallScenario(su.SessionUpgradeScenario):
    name = "opencode-idle-hold-install"
    summary = ("A resting OpenCode window that took one click after its last prompt gets release B "
               "installed; a peer message reaches the model within 30 s with no typed input.")
    expect_held = False     # True: a form is open and nothing may be sent while it is

    def hold_window(self, run) -> bool:
        """Leave the window in the state under test; False when it could not be made."""
        click(run, 30, 10)
        return True

    def kept(self, run) -> bool:
        """Is what the window showed before the message still there?"""
        return True

    def drive(self, run):
        ev = run.evidence.setdefault("idle_hold", {})
        if run.harness != "opencode":
            run.note("OpenCode only: the plugin courier this checks")
            return su.NOT_PRODUCED
        if not self.first_turn(run) or not session_id(run):
            run.note("no first turn or session id")
            return "inconclusive"
        time.sleep(3)
        if not self.hold_window(run):
            return su.NOT_PRODUCED
        time.sleep(3)
        ev["install_b"] = {k: v for k, v in su.install_release_b(run).items() if k != "log"}
        if ev["install_b"].get("exit") != 0:
            run.note("release B activation failed")
            return "inconclusive"
        time.sleep(10)
        start = len(run.main_requests())
        sent_at = time.time()
        if not send_peer(run, f"[report] {TOKEN} install notice", obligation=False).get("ref"):
            run.note("no pending delivery reference was created")
            return "inconclusive"
        if self.expect_held:
            ev["sent_while_held"] = bool(wait_for(lambda: arrived(run, start), QUIET_WAIT))
            ev["held_view_kept"] = self.kept(run)
            if ev["sent_while_held"] or not ev["held_view_kept"]:
                run.note("the message went in while the form was open, or the form changed")
                return "fail"
            self.release_state(run)
        reached = wait_for(lambda: arrived(run, start), REACH_WAIT)
        ev["seconds_to_model"] = round(time.time() - sent_at, 1) if reached else None
        run.wait_idle(6, 40)
        ev["view_kept"] = self.expect_held or self.kept(run)
        # The plugin hands the text to OpenCode's own API; the draft is never submitted with it.
        ev["typed_into_window"] = any(DRAFT in row["text"] for row in run.main_requests()[start:])
        # Every later request carries the delivered text in its history, so the most any one
        # request holds is how many times it was delivered.
        ev["arrivals"] = max([row["text"].count(TOKEN) for row in run.main_requests()] or [0])
        if not reached:
            run.note(f"the peer message did not reach the model within {REACH_WAIT} s")
            return "fail"
        if ev["arrivals"] != 1 or not ev["view_kept"] or ev["typed_into_window"]:
            run.note("delivered more than once, or the window's dialog or draft was touched")
            return "fail"
        return "pass"


class IdleHoldDialogScenario(IdleHoldInstallScenario):
    name = "opencode-idle-hold-install-dialog"
    summary = ("As opencode-idle-hold-install, the click opened Message Actions on the own message "
               "line: the message arrives and the dialog stays as it was.")

    def hold_window(self, run):
        for y, row in enumerate(native_rows(run)):
            x = row.find("SCENARIO-UPGRADE idle")
            if x >= 0:
                click(run, x + 2, y + 1)
                return bool(wait_for(lambda: DIALOG in run.tui.screen(), 10))
        run.note("the own message line was not found on screen")
        return False

    def kept(self, run):
        return DIALOG in run.tui.screen()


class IdleHoldDraftScenario(IdleHoldInstallScenario):
    name = "opencode-idle-hold-install-draft"
    summary = ("As opencode-idle-hold-install with an unsent draft in the composer: the message "
               "arrives and the draft is still there, unsent.")

    def hold_window(self, run):
        run.tui._tmux("send-keys", "-t", "scenario", "-l", DRAFT)
        return bool(wait_for(lambda: DRAFT in run.tui.screen(), 10))

    def kept(self, run):
        return DRAFT in run.tui.screen()


class IdleHoldPermissionScenario(IdleHoldInstallScenario):
    name = "opencode-idle-hold-install-permission"
    summary = ("A native permission form is open when release B is installed: the peer message waits "
               "while the form is open and arrives once it is answered.")
    expect_held = True
    ASK = "SCENARIO-IDLEHOLD-ASK"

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
                return Reply(shell="echo SCENARIO-IDLEHOLD-ASKED")
            return answer(record, earlier)
        return ask

    def hold_window(self, run):
        start = len(run.main_requests())
        run.tui.type_text(f"{self.ASK} run it")
        if not run.wait_requests(start + 1, 60) or not wait_for(lambda: self.kept(run), 30):
            run.note(f"{su.NOT_PRODUCED}: the permission form never reached the screen")
            return False
        time.sleep(3)
        self.step_count = len(run.main_requests())
        return True

    def kept(self, run):
        screen = run.tui.screen().lower()
        return "allow once" in screen or "permission required" in screen

    def release_state(self, run):
        for keys in (["Enter"], ["Enter"], ["Tab", "Enter"]):
            run.tui.key(*keys)
            if wait_for(lambda: len(run.main_requests()) > self.step_count, 8):
                break
        run.wait_idle(5, 60)


SCENARIOS = (IdleHoldInstallScenario, IdleHoldDialogScenario, IdleHoldDraftScenario,
             IdleHoldPermissionScenario)
