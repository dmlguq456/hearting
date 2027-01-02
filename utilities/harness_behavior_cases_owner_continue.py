#!/usr/bin/env python3
"""A one-shot owner continued by a later owner of the same route, on the three harnesses
(`harness_behavior_scenarios.py`). The owner is a real registered `solo·quick` owner started through the harness's
dispatch wrapper and supervisor; the model is the loopback fixture.

``owner-continue``
    The owner ends PASS and the route closes. The session that opened it runs ``capability-route.py correct
    --route <id> --message-file <text>``: the route's next owner turn starts as a new attempt in a new cycle and
    wakes the first turn's session (its first model request carries what turn 1 said, and its newest message is
    the short turn text, not the whole assignment); it ends PASS and the route closes again. The same text sent
    again starts nothing (``already-asked``); the same text from another caller is refused and kept nowhere.
    Afterwards ``start --route`` reads the route as completed and the first turn reads as settled.

``owner-continue-missing``
    The same, with the first turn's session gone: the turn starts fresh (``session=fresh:session-missing``) and
    is told the whole assignment, the earlier result and why.

``owner-continue-reviewed``
    Follow the completion notice of a closed solo·standard route. Its correction gets a new route and cycle
    in the same worktree. The owner tries to end before review, is asked to run it, and closes on the new review.

``owner-continue-answer``
    The owner ends BLOCKED. The session's ``start`` continues it once (``observed``) in the same session with
    the runtime's observation only; it ends BLOCKED again. The session's answer (``correct --message-file``)
    continues it in the same session; it ends PASS and the route closes. A later request on that closed route
    (``correct --route``) is then admitted as turn 2 although turn 1 took three owners, wakes the same session,
    ends PASS and closes the route again.

``owner-correct-in-turn``
    ``capability-route.py correct`` sent while the owner's first turn is inside one long tool call. On Claude and
    OpenCode that call is a native subagent whose own command is running, and the subagent must never carry the
    text. On Claude the owner's next request carries it and the turn stays the only one; on OpenCode it stays
    queued and opens the next turn. On Codex (no tool socket here) the model's answer is held instead and the
    text is steered into the running turn. Everywhere the receipt must match what the model got: `accepted`
    only once a request carried the text, and exactly once in the last request.

``owner-correct-in-turn-big-result`` (Claude, OpenCode)
    The same, with a subagent result over the size at which the harness cuts a tool result.

``owner-correct-in-turn-code-mode`` (OpenCode)
    The same, with the correction waiting while a tool runs inside `execute`, whose inner results the model
    never sees.
"""
from __future__ import annotations

import hashlib
import json
import re
import shlex
import shutil
import subprocess
import sys
import threading
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from harness_behavior_scenarios import Reply, wait_for  # noqa: E402
from harness_behavior_cases_a import receipt_summary  # noqa: E402
from harness_behavior_cases_e import TERMINAL_STATES, _base  # noqa: E402
import harness_behavior_cases_unit_route as unit  # noqa: E402
from harness_behavior_cases_solo_review import SoloReviewScenario, WORK as REVIEWED_WORK  # noqa: E402
from harness_behavior_cases_unit_continue import UnitContinueScenario  # noqa: E402

WORK = "SCENARIO-OC-WORK"
SLUG = "hb-owner-cont"
START = "SCENARIO-OC start the solo route and end your turn"
CONT = "SCENARIO-OC continue the closed route and end your turn"
AGAIN = "SCENARIO-OC send the same continuation again and end your turn"
RESTART = "SCENARIO-OC start the route again and end your turn"
ANSWER = "SCENARIO-OC answer the blocked owner and end your turn"
T1_MARK = "HB-OC-T1-MARK"
T2_TEXT = "HB-OC-T2-TEXT also add a second line to hb_oc_work.txt and report again."
ANSWER_TEXT = "HB-OC-ANSWER use the name hb-oc-final for the second line."
NEED = "HB-OC-NEED-CHOICE which name the second line uses"
OTHER_TEXT = "HB-OC-OTHER a request from another caller."
KERNEL = "# Portable Worker Kernel"
OUTPUT = re.compile(r"artifact_output_dir: (\S+)")


def _phase(text: str) -> str:
    """Which owner turn a request belongs to: the newest of the markers its conversation carries."""
    marks = {"t2": text.rfind("HB-OC-T2-TEXT"), "answer": text.rfind("HB-OC-ANSWER"),
             "observed": text.rfind("not an answer or an approval")}
    best = max(marks, key=marks.get)
    return best if marks[best] >= 0 else "t1"


class OwnerContinueScenario(SoloReviewScenario):
    name = "owner-continue"
    summary = ("A solo·quick owner ends PASS and its route closes; `correct --route` from the opening session "
               "starts the next owner turn in a new cycle that wakes the first turn's session; the route closes again.")
    intensity = "quick"
    qa = "quick"
    legs = ()
    variant = "resume"         # "resume" | "missing" | "answer"
    WAIT = 420

    # -- the fixture model ------------------------------------------------------------------------
    def parent_command(self, run, marker):
        """The command the session that opened the route runs for one scenario step."""
        files = self.route_files(run)
        route_id = files[0].stem if files else "none"

        def capability_route(*argv):
            return " ".join(shlex.quote(x) for x in [sys.executable, str(_base().SOURCE / "utilities" / "capability-route.py"),
                                                    *argv])
        if marker == START:
            return capability_route(
                "compose", "--start", "--shape", "solo", "--intensity", "quick", "--capability",
                "autopilot-code", "--pin", f"owner={run.harness}", "--pin", f"worker={run.harness}",
                "--prompt-file", str(run.home.root / "brief.md"), "--cwd", str(run.home.workspace),
                "--artifact-root", run.home.env["AGENT_ARTIFACT_ROOT"], "--unassigned", "--slug", SLUG)
        if marker == RESTART:
            return capability_route("start", "--route", route_id)
        name = "answer.md" if marker == ANSWER else "cont.md"
        return capability_route("correct", "--route", route_id, "--message-file", str(run.home.root / name))

    def ask(self, run, marker):
        """One step of the opening session: typed into its TUI, or run as that session (`headless_parent`)."""
        if self.needs_tui:
            run.prompt(marker)
            return
        env = {key: value for key, value in {**run.home.env, **self.parent_identity}.items() if value}
        done = subprocess.run(["bash", "-c", self.parent_command(run, marker)], env=env, cwd=str(run.home.workspace),
                              text=True, capture_output=True, timeout=900)
        self.parent_outputs.append(done.stdout + done.stderr)

    def idle(self, run, *args):
        if self.needs_tui:
            run.wait_idle(*args)

    def script(self, run):
        self.worker_end = threading.Event()
        self.ran = set()
        self.parent_outputs = []
        cell = self

        def owner(record):
            text, last = record["text"], record["last_text"]
            phase = _phase(text)
            outputs = OUTPUT.findall(text)
            target = (outputs[-1] if outputs else "/nonexistent") + "/oc_report.md"
            line = {"t1": "first line " + T1_MARK, "t2": "second line HB-OC-T2-DONE",
                    "answer": "second line hb-oc-final", "observed": ""}[phase]
            if record["last_kind"] != "tool":
                if phase == "observed":       # the runtime's observation alone: still nothing a person answered
                    return Reply(f"artifact: -\nverdict: BLOCKED\nblocker: {NEED}")
                if run.harness == "codex":
                    # This host's nested Codex sandbox cannot start its tool socket in the temporary HOME: the
                    # fixture writes the report line in the attempt's own artifact folder, the owner ends as scripted.
                    report = Path(target)
                    if not report.resolve().is_relative_to(Path(run.home.env["AGENT_ARTIFACT_ROOT"]).resolve()):
                        raise ValueError("fixture report escaped its artifact root")
                    report.parent.mkdir(parents=True, exist_ok=True)
                    with report.open("a", encoding="utf-8") as stream:
                        stream.write(line + "\n")
                    verdict = "BLOCKED" if phase == "t1" and cell.variant == "answer" else "PASS"
                    blocker = NEED if verdict == "BLOCKED" else "none"
                    return Reply(f"artifact: {target}\nverdict: {verdict}\nblocker: {blocker}")
                return Reply(shell=(f"mkdir -p {shlex.quote(target.rsplit('/', 1)[0])} && "
                                    f"printf '%s\\n' {shlex.quote(line)} >> {shlex.quote(target)} && "
                                    f"printf '%s\\n' {shlex.quote(line)} >> hb_oc_work.txt && git add hb_oc_work.txt && "
                                    f"git commit -q -m {shlex.quote(phase)} && git rev-parse --short HEAD"))
            if phase == "t1" and cell.variant == "answer":
                return Reply(f"artifact: {target}\nverdict: BLOCKED\nblocker: {NEED}")
            return Reply(f"artifact: {target}\nverdict: PASS\nblocker: none")

        def answer(record, earlier):
            text, last = record["text"], record["last_text"]
            if unit.side_request(record):
                return Reply("TITLE: fixture owner continue\nNOW: fixture")
            if "Dispatch metadata:" in text and WORK in text:
                return owner(record)
            if record["last_kind"] == "tool":
                return Reply("The route runs; I will continue when its result arrives.")
            for marker in (START, CONT, AGAIN, RESTART, ANSWER):
                if marker in last and marker not in cell.ran:
                    cell.ran.add(marker)
                    return Reply(shell=cell.parent_command(run, marker))
            return Reply("Nothing new.")
        return answer

    def prepare(self, run):
        unit.UnitRouteScenario.prepare(self, run)
        root = run.home.root
        (root / "brief.md").write_text(f"{WORK}: add one line to hb_oc_work.txt in the repository, commit it and "
                                       "report.\n", encoding="utf-8")
        (root / "cont.md").write_text(T2_TEXT + "\n", encoding="utf-8")
        (root / "answer.md").write_text(ANSWER_TEXT + "\n", encoding="utf-8")
        (root / "other.md").write_text(OTHER_TEXT + "\n", encoding="utf-8")
        if run.harness == "codex":
            # The fixture provider uses no OpenAI account: answer the offline login probe locally (as
            # `unit-capacity-continue` does) and leave every model call to Codex.
            bin_dir = root / "fixture-bin"
            bin_dir.mkdir(exist_ok=True)
            command = bin_dir / "codex"
            command.write_text("#!/bin/sh\n"
                               'if [ "$1" = login ] && [ "$2" = status ]; then\n'
                               "  echo 'Logged in using the loopback fixture'\n  exit 0\nfi\n"
                               f'exec {shlex.quote(run.binary)} "$@"\n', encoding="utf-8")
            command.chmod(0o700)
            run.home.env["PATH"] = f"{bin_dir}:{run.home.env['PATH']}"

    # -- what the run reads -----------------------------------------------------------------------
    def unit_rows(self):
        from harness_behavior_cases_e import registry_rows
        return [row for row in registry_rows(self.jobs) if SLUG in row.get("slug", "")]

    def owner_rows(self):
        return [r for r in self.unit_rows() if r.get("worker_type") == "owner"]

    def row_view(self, row):
        keys = ("attempt_id", "status", "turn", "continues_attempt_id", "automatic_retry_of", "session", "harness",
                "permission_mode", "runtime_sandbox", "failure_class", "note", "workflow_completion")
        return {k: row.get(k) for k in keys}

    def reports(self, run):
        root = Path(run.home.env["AGENT_ARTIFACT_ROOT"])
        return sorted(root.glob("campaigns/*/*/artifacts/oc_report.md")) + sorted(root.glob("plans/*/oc_report.md"))

    def owner_requests(self, run):
        return [r for r in run.main_requests() if "Dispatch metadata:" in r["text"] and WORK in r["text"]]

    def first_request_of(self, run, phase):
        """The first model request of the owner turn `phase` (what it was woken or started with)."""
        found = [r for r in self.owner_requests(run) if _phase(r["text"]) == phase]
        return found[0] if found else None

    def request_view(self, request, first_attempt=""):
        """What an owner turn's first request carried. Turn 1's history is its marker (what turn 1 ran) or turn 1's
        own dispatch line `guard_session_id: <turn 1 attempt>`, which only turn 1's prompt holds."""
        if request is None:
            return {}
        last = request["last_text"]
        own = bool(first_attempt) and f"guard_session_id: {first_attempt}" in request["text"]
        return {"has_t1_history": T1_MARK in request["text"] or own, "newest_has_kernel": KERNEL in last,
                "newest_has_brief": WORK in last, "newest_chars": len(last), "newest_head": last[:600],
                "newest_has_recovery": "Verified recovery context" in last,
                "newest_says_fresh": "could not be woken" in last}

    def wait_owner(self, count):
        wait_for(lambda: len(self.owner_rows()) >= count, 180, 1)
        return wait_for(lambda: (lambda rows: len(rows) >= count and rows[-1]["status"] in TERMINAL_STATES)(
            self.owner_rows()), self.WAIT, 2)

    def closure(self, run):
        files = self.route_files(run)
        if not files:
            return None
        path = files[0].with_name(files[0].stem + ".outcome.json")
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None

    def tool_outputs(self, run, needle):
        if not self.needs_tui:
            return [text[-1200:] for text in self.parent_outputs if needle in text]
        return [r["last_text"][-1200:] for r in unit.resting_session_requests(run)
                if r["last_kind"] == "tool" and needle in r["last_text"]]

    def store_entries(self, run, route_id):
        sys.path.insert(0, str(_base().SOURCE / "utilities"))
        import unit_continue
        return [e["id"] for e in unit_continue.entries(self.jobs, route_id)]

    # -- the run ----------------------------------------------------------------------------------
    def drive(self, run):
        try:
            if self.variant == "answer":
                return self.run_answer(run, run.evidence)
            return self.run_follow_up(run, run.evidence)
        finally:
            self.worker_end.set()
            if not self.needs_tui:
                run.evidence["parent_outputs"] = [text[-1500:] for text in self.parent_outputs]

    def readiness_probe(self, run):
        """The readiness the compose reads for this harness, kept beside the run."""
        probe = ("import importlib.util,json,sys\n"
                 "spec=importlib.util.spec_from_file_location('ndе',sys.argv[1]); m=importlib.util.module_from_spec(spec)\n"
                 "spec.loader.exec_module(m); print(json.dumps([m.auth_check(sys.argv[2],sys.argv[3]),"
                 "m.command_check(sys.argv[2],sys.argv[3])]))\n")
        env = {key: value for key, value in {**run.home.env, **self.parent_identity}.items() if value}
        done = subprocess.run([sys.executable, "-c", probe, str(_base().SOURCE / "utilities/nested-dispatch-eligibility.py"),
                               run.harness, str(run.home.workspace)], env=env, cwd=str(run.home.workspace),
                              text=True, capture_output=True, timeout=300)
        return (done.stdout + done.stderr)[-1200:]

    def start_first(self, run, ev):
        if not self.needs_tui:
            ev["readiness_probe"] = self.readiness_probe(run)
        self.ask(run, START)
        done = self.wait_owner(1)
        wait_for(lambda: False, 5, 1)
        self.idle(run, 8, 90)
        ev["first_rows"] = [self.row_view(r) for r in self.owner_rows()]
        return done

    def run_follow_up(self, run, ev):
        if not self.start_first(run, ev):
            run.note("the first owner never ended")
            return "inconclusive"
        wait_for(lambda: self.closure(run) is not None, 90, 1)
        ev["first_closure"] = {k: (self.closure(run) or {}).get(k) for k in ("terminal_gate_proven", "terminal_owner_attempt_id")}
        before = {str(p): hashlib.sha256(p.read_bytes()).hexdigest() for p in self.reports(run)}
        ev["reports_before"] = list(before)
        first = self.owner_rows()
        route_file = next(iter(self.route_files(run)), None)
        route = json.loads(route_file.read_text(encoding="utf-8")) if route_file else {}
        if self.variant == "missing" and first:
            if run.harness == "opencode":
                sys.path.insert(0, str(_base().SOURCE / "utilities"))
                import unit_continue
                done = subprocess.run(["opencode", "session", "delete", unit_continue.session_id_of(first[-1])],
                                      env=dict(run.home.env), cwd=str(run.home.workspace), capture_output=True,
                                      text=True, timeout=60, stdin=subprocess.DEVNULL)
                ev["opencode_session_delete"] = {"rc": done.returncode, "out": (done.stdout + done.stderr)[-300:]}
            elif first[-1].get("runtime_home"):
                shutil.rmtree(first[-1]["runtime_home"], ignore_errors=True)
        # Another caller (this runner, not the session that opened the route) is refused and keeps nothing.
        other = subprocess.run([sys.executable, str(_base().SOURCE / "utilities" / "capability-route.py"), "correct",
                                "--route", route.get("route_id", "none"), "--message-file",
                                str(run.home.root / "other.md")], env=dict(run.home.env), cwd=str(run.home.workspace),
                               text=True, capture_output=True, timeout=120)
        ev["other_caller"] = (other.stdout + other.stderr)[-600:]
        ev["kept_after_other"] = self.store_entries(run, route.get("route_id", "none"))
        self.ask(run, CONT)
        done = self.wait_owner(2)
        wait_for(lambda: (self.closure(run) or {}).get("terminal_owner_attempt_id") == (self.owner_rows() or [{}])[-1].get("attempt_id"), 90, 1)
        self.idle(run, 8, 90)
        rows = self.owner_rows()
        ev["rows"] = [self.row_view(r) for r in rows]
        ev["superseded_closures"] = UnitContinueScenario.superseded(self, run)
        ev["closure"] = {k: (self.closure(run) or {}).get(k) for k in ("terminal_gate_proven", "terminal_owner_attempt_id")}
        after = self.reports(run)
        ev["reports_after"] = [str(p) for p in after]
        ev["first_report_kept"] = bool(before) and all(
            Path(p).exists() and hashlib.sha256(Path(p).read_bytes()).hexdigest() == h for p, h in before.items())
        ev["second_report_has_marker"] = any("HB-OC-T2-DONE" in p.read_text(encoding="utf-8") for p in after)
        ev["turn2_request"] = self.request_view(self.first_request_of(run, "t2"), (first or [{}])[0].get("attempt_id", ""))
        ev["turn2_model_requests"] = sum(_phase(r["text"]) == "t2" for r in self.owner_requests(run))
        ev["correct_receipt"] = (self.tool_outputs(run, '"request_id"') or [""])[0]
        if not done or len(rows) < 2:
            return "inconclusive"
        # The same text again, from the same session: nothing new starts.
        self.ask(run, AGAIN)
        wait_for(lambda: bool(self.tool_outputs(run, "already-asked")), 120, 1)
        self.idle(run, 8, 60)
        ev["again_receipt"] = (self.tool_outputs(run, "already-asked") or [""])[0][:600]
        ev["rows_after_again"] = len(self.owner_rows())
        ev["kept"] = self.store_entries(run, route.get("route_id", "none"))
        rows = self.owner_rows()
        # The last turn's own settlement (its envelope sealed after the route closed) finishes a moment later;
        # the reading below is of a settled route, the earlier turn's reading is what this scenario checks.
        wait_for(lambda: (UnitContinueScenario.terminal_inspect(self, run, rows[-1]["attempt_id"]) or {}).get("state")
                 == "completed", 90, 3)
        ev["start_route"] = self.start_route_again(run, route) if route else {}
        ev["earlier_delivery"] = UnitContinueScenario.earlier_delivery(self, run, rows, 2)
        ev["inspect"] = [UnitContinueScenario.terminal_inspect(self, run, r["attempt_id"]) for r in rows[:2]]
        ev["supervisor"] = self.supervisor_status(run, route) if route else {}
        second = rows[1]
        ev["same_authority"] = {k: (rows[0].get(k), second.get(k)) for k in ("permission_mode", "runtime_sandbox")}
        ok = (len(rows) == 2 and second.get("turn") == "2" and second.get("continues_attempt_id") == rows[0]["attempt_id"]
              and ev["first_report_kept"] and ev["second_report_has_marker"] and len(after) == 2
              and len(ev["superseded_closures"]) == 1 and (ev["closure"] or {}).get("terminal_gate_proven") is True
              and ev["closure"].get("terminal_owner_attempt_id") == second["attempt_id"]
              and all(a == b for a, b in ev["same_authority"].values())
              and '"not-admitted"' in ev["other_caller"] and "work-parent-recovery-required" in ev["other_caller"]
              and ev["kept_after_other"] == ev["kept"][:len(ev["kept_after_other"])]
              and len(ev["kept"]) == 1 and ev["rows_after_again"] == 2 and "already-asked" in ev["again_receipt"]
              and ev["start_route"].get("state") == "completed"
              and all(d.get("classification") == "success" for d in ev["earlier_delivery"])
              and (ev["inspect"][0] or {}).get("state") == "not-applicable")
        request = ev["turn2_request"]
        if self.variant == "missing":
            ok = ok and second.get("session") == "fresh:session-missing" and request.get("newest_has_brief") \
                and request.get("newest_says_fresh") and not request.get("has_t1_history")
        else:
            ok = ok and second.get("session") == "resumed" and request.get("has_t1_history") \
                and not request.get("newest_has_kernel")
        run.note(f"rows={len(rows)} session={second.get('session')} closures_set_aside={len(ev['superseded_closures'])} "
                 f"reports={len(after)} start={ev['start_route'].get('state')}")
        return "pass" if ok else "fail"

    def run_answer(self, run, ev):
        if not self.start_first(run, ev):
            run.note("the first owner never ended")
            return "inconclusive"
        self.ask(run, RESTART)                           # the runtime continues a first BLOCKED once (observed)
        observed = self.wait_owner(2)
        self.idle(run, 8, 90)
        ev["restart_receipt"] = (self.tool_outputs(run, '"route_id"') or [""])[-1][:900]
        self.ask(run, ANSWER)                            # the second stop goes to a person: the session answers it
        answered = self.wait_owner(3)
        wait_for(lambda: self.closure(run) is not None, 90, 1)
        self.idle(run, 8, 90)
        rows = self.owner_rows()
        ev["rows"] = [self.row_view(r) for r in rows]
        ev["answer_receipt"] = (self.tool_outputs(run, "correction") or [""])[-1][:900]
        first_attempt = rows[0]["attempt_id"] if rows else ""
        ev["observed_request"] = self.request_view(self.first_request_of(run, "observed"), first_attempt)
        ev["answer_request"] = self.request_view(self.first_request_of(run, "answer"), first_attempt)
        ev["closure"] = {k: (self.closure(run) or {}).get(k) for k in ("terminal_gate_proven", "terminal_owner_attempt_id")}
        if not observed or not answered or len(rows) < 3:
            return "inconclusive"
        ok = (len(rows) == 3 and rows[1].get("automatic_retry_of") == rows[0]["attempt_id"]
              and rows[2].get("automatic_retry_of") == rows[1]["attempt_id"]
              and all(r.get("session") == "resumed" for r in rows[1:])
              and ev["observed_request"].get("has_t1_history") and ev["observed_request"].get("newest_has_recovery")
              and not ev["observed_request"].get("newest_has_kernel")
              and ev["answer_request"].get("has_t1_history") and not ev["answer_request"].get("newest_has_kernel")
              and (ev["closure"] or {}).get("terminal_gate_proven") is True)
        # A later request on the route closed on the answer's PASS: turn 2 follows the third owner of turn 1.
        wait_for(lambda: (UnitContinueScenario.terminal_inspect(self, run, rows[-1]["attempt_id"]) or {}).get("state")
                 == "completed", 90, 3)
        self.ask(run, CONT)
        later = self.wait_owner(4)
        wait_for(lambda: (self.closure(run) or {}).get("terminal_owner_attempt_id")
                 == (self.owner_rows() or [{}])[-1].get("attempt_id"), 90, 1)
        self.idle(run, 8, 90)
        rows = self.owner_rows()
        ev["rows_after_follow_up"] = [self.row_view(r) for r in rows]
        ev["follow_up_receipt"] = (self.tool_outputs(run, '"request_id"') or [""])[-1][:900]
        ev["turn2_request"] = self.request_view(self.first_request_of(run, "t2"), first_attempt)
        ev["follow_up_closure"] = {k: (self.closure(run) or {}).get(k)
                                   for k in ("terminal_gate_proven", "terminal_owner_attempt_id")}
        ev["superseded_closures"] = UnitContinueScenario.superseded(self, run)
        ev["second_report_has_marker"] = any("HB-OC-T2-DONE" in p.read_text(encoding="utf-8") for p in self.reports(run))
        if not later or len(rows) < 4:
            run.note(f"rows={len(rows)} the later turn did not start")
            return "fail" if ok else "inconclusive"
        turn2 = rows[3]
        ok = (ok and len(rows) == 4 and turn2.get("turn") == "2" and turn2.get("continues_attempt_id") == rows[2]["attempt_id"]
              and turn2.get("session") == "resumed" and ev["turn2_request"].get("has_t1_history")
              and not ev["turn2_request"].get("newest_has_kernel") and ev["second_report_has_marker"]
              and len(ev["superseded_closures"]) == 1
              and (ev["follow_up_closure"] or {}).get("terminal_gate_proven") is True
              and ev["follow_up_closure"].get("terminal_owner_attempt_id") == turn2["attempt_id"])
        run.note(f"rows={len(rows)} sessions={[r.get('session') for r in rows]} turn2={turn2.get('turn')} "
                 f"closures_set_aside={len(ev['superseded_closures'])}")
        return "pass" if ok else "fail"


class OwnerContinueMissingScenario(OwnerContinueScenario):
    name = "owner-continue-missing"
    summary = "The same with the first turn's session gone: the next turn starts fresh and says why."
    variant = "missing"


class OwnerContinueAnswerScenario(OwnerContinueScenario):
    name = "owner-continue-answer"
    summary = ("A BLOCKED owner is continued once by the runtime's observation and then by the person's answer, "
               "both in the first owner's session; the route closes on the answer's PASS, and a later request on it "
               "runs as turn 2 in the same session.")
    variant = "answer"


class OwnerContinueReviewedScenario(SoloReviewScenario):
    name = "owner-continue-reviewed"
    summary = "The completion notice continues a reviewed solo into its own cycle and another independent review."

    def script(self, run):
        first = super().script(run)
        self.corrected = None
        self.command = ""

        def answer(record, earlier):
            if CONT in record["last_text"] and not any(r["reply"].get("shell") == self.command for r in earlier):
                return Reply(shell=self.command)
            if self.corrected and "Dispatch metadata:" in record["text"]:
                return self.corrected(record, earlier)
            return first(record, earlier)

        return answer

    def drive(self, run):
        first = super().drive(run)
        ev = run.evidence
        outcome = ev.get("outcome") or {}
        if outcome.get("terminal_gate_proven") is not True:
            return first
        original = outcome["route_id"]
        owner = next(row for row in self.unit_rows() if row["worker_type"] == "owner")
        attempt = owner["attempt_id"]
        route_file = next(path for path in self.route_files(run) if path.stem == original)
        route = json.loads(route_file.read_text())
        closure = route_file.with_suffix(".outcome.json")
        before = closure.read_bytes()
        summary = "\n".join(receipt_summary(record, attempt, original) for record in unit.resting_session_requests(run))
        ev["completion_command_surface"] = "delivered notice"
        if not summary:
            from work_intent import sealed_summary
            summary = sealed_summary(owner, attempt)
            ev["completion_command_surface"] = "sealed notice summary"
        command = re.search(r"(?m)^(?:To fix something|고칠 것이 나오면): (.+) --message-file <[^>\n]+>", summary)
        if not command:
            run.note("the completed reviewed solo did not advertise a correction")
            return "fail"
        message = run.home.root / "correction.md"
        message.write_text(f"{REVIEWED_WORK}: add a second line and have it reviewed.\n")
        self.command = shlex.join([*shlex.split(command.group(1)), "--message-file", str(message)])
        correction = SoloReviewScenario()
        correction.owner_skips_review = True
        self.corrected = correction.script(run)
        parent_before = len(unit.resting_session_requests(run))
        run.prompt(CONT)

        def corrected_or_refused():
            for path in self.route_files(run):
                if path.name.count(".") == 1 and path.stem != original:
                    candidate = json.loads(path.read_text())
                    if candidate.get("source_route_id") == original:
                        return path, candidate
            for record in unit.resting_session_requests(run)[parent_before:]:
                if record["last_kind"] == "tool" and '"not-admitted"' in record["last_text"]:
                    return None, record["last_text"]

        found = wait_for(corrected_or_refused, 120, 1)
        if not found or found[0] is None:
            ev["correction_refusal"] = found[1] if found else "no successor appeared"
            return "fail"
        target, successor = found
        outcome_path = target.with_suffix(".outcome.json")
        closed = wait_for(outcome_path.is_file, self.WAIT, 1)
        outcome = json.loads(outcome_path.read_text()) if closed else {}
        steps = [step for marks in correction.owner_steps.values() for step in marks]
        reviews = [row for row in self.unit_rows() if row.get("route_id") == successor["route_id"]
                   and row.get("worker_type") == "review" and row.get("status") == "done"]
        review = (outcome.get("review_independence") or {}).get(self.legs[0], {})
        ev["correction"] = {"route": successor["route_id"], "owner_steps": steps, "reviews": len(reviews),
                            "outcome": outcome, "command": self.command}
        return "pass" if (successor["cwd"] == route["cwd"] and successor.get("reused_nodes") == []
                          and successor.get("parent_cycle_id") and "skipped" in steps and "restart" in steps
                          and len(reviews) == 1 and review.get("review_independence") == "independent"
                          and outcome.get("terminal_gate_proven") is True
                          and closure.read_bytes() == before) else "fail"


class HeadlessParent:
    """The opening session as a shell that carries one native session id instead of a TUI: the owner, its
    adapter, supervisor and fixture model run as in the TUI cases. A Codex TUI's tool sandbox has no network,
    so its readiness probe refuses a quick owner (`quick-headless-unavailable`) before anything starts."""
    needs_tui = False
    parent_identity = {"CODEX_THREAD_ID": "019a0000-0000-7000-8000-0000000c0de1",
                       "CLAUDE_CODE_SESSION_ID": "", "OPENCODE_SESSION_ID": ""}


class OwnerContinueHeadlessScenario(HeadlessParent, OwnerContinueScenario):
    name = "owner-continue-headless-parent"
    summary = OwnerContinueScenario.summary + " (opening session: a shell with one native session id)"


class OwnerContinueMissingHeadlessScenario(HeadlessParent, OwnerContinueMissingScenario):
    name = "owner-continue-missing-headless-parent"
    summary = OwnerContinueMissingScenario.summary + " (opening session: a shell with one native session id)"


class OwnerContinueAnswerHeadlessScenario(HeadlessParent, OwnerContinueAnswerScenario):
    name = "owner-continue-answer-headless-parent"
    summary = OwnerContinueAnswerScenario.summary + " (opening session: a shell with one native session id)"


class OwnerCorrectInTurnScenario(HeadlessParent, OwnerContinueScenario):
    name = "owner-correct-in-turn"
    summary = ("A correction sent while the owner's turn is inside one tool call reaches the model exactly once: in "
               "that same turn when the call ends (Claude, Codex) or with the next turn (OpenCode). Its receipt says "
               "no more than that, and a native subagent's own call does not take it.")
    TEXT = "HB-OC-CORRECT stop waiting for the machine and write it down as not measured."
    MARK = "HB-OC-CORRECT"
    SUB = "SCENARIO-OC-SUB run the one command you are given and answer done"
    harnesses = ("claude", "codex", "opencode")
    sub_answer = "done"
    code_mode = False      # the call in which the correction waits is `execute` around another tool

    def gate(self, run, name):
        """A command that says it runs and ends when the driver lets it."""
        base = shlex.quote(str(run.home.root / name))
        return (f"touch {base}.running; i=0; while [ ! -e {base}.go ] && [ $i -lt 500 ]; do sleep 0.2; i=$((i+1)); "
                f"done; echo gate-{name}-ended")

    def script(self, run):
        # The opening session is one of the harness under test: its own native session id.
        self.parent_identity = {"claude": {"CLAUDE_CODE_SESSION_ID": "0c0de100-0000-4000-8000-0000000c0de1"},
                                "opencode": {"OPENCODE_SESSION_ID": "ses_hb0c0de1fixtureparent0001"},
                                "codex": HeadlessParent.parent_identity}[run.harness]
        self.worker_end, self.parent_outputs = threading.Event(), []
        self.seen, self.held = [], threading.Event()      # (who, last_kind, first carries it, times in all)
        cell = self

        def note(who, record):
            before, count = [row for row in cell.seen if row[0] == who], record["text"].count(cell.MARK)
            cell.seen.append((who, record["last_kind"], count > (before[-1][3] if before else 0), count))
            return len(before) + 1

        def answer(record, earlier):
            text = record["text"]
            if unit.side_request(record):
                return Reply("TITLE: fixture owner correction\nNOW: fixture")
            if "Dispatch metadata:" in text and WORK in text:
                step = note("owner", record)
                target = OUTPUT.findall(text)[-1] + "/oc_report.md"
                if run.harness == "codex":
                    if step == 1:
                        return Reply("Working on it.", gate=cell.held)
                    report = Path(target)
                    if not report.resolve().is_relative_to(Path(run.home.env["AGENT_ARTIFACT_ROOT"]).resolve()):
                        raise ValueError("fixture report escaped its artifact root")
                    report.parent.mkdir(parents=True, exist_ok=True)
                    report.write_text("corrected\n", encoding="utf-8")
                elif cell.code_mode and step == 1:
                    return Reply(shell="echo the session is bound")
                elif cell.code_mode and step == 2:
                    return Reply(tool=("execute", {"code": "await tools.opencode.list_mcp_resources({}); "
                                                           "return 'inner call ended'"}), gate=cell.held)
                elif step == 1:
                    from harness_behavior_cases_subagent_redirect import SEAM_AGENT, spawn_call
                    # A built-in agent Hearting's subagent hook leaves native (`native_subagent_redirect.NAMES`).
                    agent = "claude" if run.harness == "claude" else SEAM_AGENT[run.harness]
                    return Reply(shell=spawn_call(agent, cell.SUB))
                elif step == (3 if cell.code_mode else 2):
                    return Reply(shell=cell.gate(run, "second") + f"; mkdir -p {shlex.quote(str(Path(target).parent))} && "
                                 f"echo corrected > {shlex.quote(target)}")
                return Reply(f"artifact: {target}\nverdict: PASS\nblocker: none")
            if cell.SUB in text and run.harness != "codex":
                return Reply(shell=cell.gate(run, "first")) if note("subagent", record) == 1 else \
                    Reply(cell.sub_answer)
            return Reply("Nothing new.")
        return answer

    def prepare(self, run):
        super().prepare(run)
        (run.home.root / "correct.md").write_text(self.TEXT + "\n", encoding="utf-8")
        if run.harness == "claude":   # the Agent tool takes a model alias, not the fixture's own id
            shipped = (_base().SOURCE / "adapters/claude/config/models.conf").read_text(encoding="utf-8")
            run.home.env["CLAUDE_NATIVE_SUBAGENT_MODEL"] = re.search(r"(?m)^CFG_TIER_LIGHT_MODEL=(\S+)", shipped).group(1)

    def correct(self, run, attempt, *message):
        """The real `correct` command as another session sends it; without a message file it only reads."""
        env = {key: value for key, value in {**run.home.env, **self.parent_identity}.items() if value}
        done = subprocess.run([sys.executable, str(_base().SOURCE / "utilities" / "capability-route.py"), "correct",
                               "--attempt-id", attempt, "--jobs", str(self.jobs), *message], env=env,
                              cwd=str(run.home.workspace), text=True, capture_output=True, timeout=120)
        text = done.stdout + done.stderr
        try:
            value, _ = json.JSONDecoder().raw_decode(text[text.index("{"):])
        except ValueError:
            return {"output": text[-900:]}
        return {**{k: value.get(k) for k in ("state", "reason", "transport", "owner_phase", "delivery_timing",
                                             "delivery_notice")},
                "requests": [{"state": r.get("state"), "turn_id": r.get("turn_id"),
                              "events": [(e.get("state"), e.get("mode"), round(e.get("time", 0), 2))
                                         for e in r.get("events", [])]} for r in value.get("requests") or []]}

    def drive(self, run):
        ev, root = run.evidence, run.home.root
        if run.harness not in self.harnesses:
            run.note("this harness has no such call here")
            return "not-applicable"
        in_turn = run.harness != "opencode"     # OpenCode takes it with the next turn (core/ADAPTATION.md §7.1)
        held = run.harness == "codex" or self.code_mode
        try:
            self.ask(run, START)
            asked = lambda: sum(row[0] == "owner" for row in self.seen)   # noqa: E731
            reached = (lambda: asked() >= (2 if self.code_mode else 1)) if held else (root / "first.running").exists
            ended = lambda: any(r["status"] in TERMINAL_STATES for r in self.owner_rows())   # noqa: E731
            if self.owner_rows():
                wait_for(lambda: reached() or ended(), 90, 0.5)
            if not reached():
                ev["readiness_probe"] = self.readiness_probe(run)
                run.note("the owner's first turn never reached its tool call")
                return "inconclusive"
            attempt = self.owner_rows()[-1]["attempt_id"]
            ev["sent"] = self.correct(run, attempt, "--message-file", str(root / "correct.md"))
            state = lambda: (ev.setdefault("reads", []).append(self.correct(run, attempt))   # noqa: E731
                             or ((ev["reads"][-1].get("requests") or [{}])[0].get("state")))
            ev["state_before"] = None if run.harness == "codex" else state()
            if run.harness == "codex":
                ev["state_in_turn"] = wait_for(lambda: state() == "accepted" and "accepted", 30, 1)
                self.held.set()
            else:
                self.held.set()
                (root / "first.go").touch()
                second = wait_for(lambda: (root / "second.running").exists(), 120, 0.5)
                ev["state_in_turn"] = state() if second else "second-call-never-ran"
                (root / "second.go").touch()
            done = self.wait_owner(1)
            ev["state_at_the_end"], ev["seen"] = state(), self.seen
            logs = [p for p in self.jobs.parent.rglob("*.jsonl") if attempt in p.name or SLUG in p.name]
            ev["turns"] = sum(len(re.findall(r'"dispatch\.supervisor\.turn[.-]started"', p.read_text(
                encoding="utf-8", errors="replace"))) for p in logs)
            ev["rows"] = [self.row_view(r) for r in self.owner_rows()]
            owner = [row for row in self.seen if row[0] == "owner"]
            first = next((row for row in owner if row[2]), None)
            ok = (bool(done) and len(ev["rows"]) == 1 and ev["state_in_turn"] == ("accepted" if in_turn else "queued")
                  and ev["state_at_the_end"] == "turn-completed" and owner[-1][3] == 1
                  and sum(row[2] for row in owner) == 1 and ev["turns"] == (1 if in_turn else 2)
                  and first is not None and first[1] == ("tool" if run.harness == "claude" else "user")
                  and ev["state_before"] in (None, "queued")
                  and sum(row[0] == "subagent" for row in self.seen) == (0 if held else 2)
                  and not any(row[3] for row in self.seen if row[0] == "subagent"))
            run.note(f"in_turn={ev['state_in_turn']} end={ev['state_at_the_end']} turns={ev['turns']} "
                     f"seen={[tuple(row) for row in self.seen]}")
            return "pass" if ok else "fail"
        finally:
            self.held.set()
            for name in ("first.go", "second.go"):
                (root / name).touch()
            self.worker_end.set()
            ev["parent_outputs"] = [text[-6000:] for text in self.parent_outputs]


class OwnerCorrectBigResultScenario(OwnerCorrectInTurnScenario):
    name = "owner-correct-in-turn-big-result"
    summary = "The same, with a subagent result over the size at which the harness cuts a tool result."
    harnesses = ("claude", "opencode")
    sub_answer = "\n".join(f"report line {i:05d} " + "x" * 90 for i in range(700))


class OwnerCorrectCodeModeScenario(OwnerCorrectInTurnScenario):
    name = "owner-correct-in-turn-code-mode"
    summary = "The same, with the correction waiting while a tool runs inside OpenCode's `execute`."
    harnesses = ("opencode",)
    code_mode = True


SCENARIOS = [OwnerContinueScenario, OwnerContinueMissingScenario, OwnerContinueAnswerScenario, OwnerContinueReviewedScenario,
             OwnerContinueHeadlessScenario, OwnerContinueMissingHeadlessScenario, OwnerContinueAnswerHeadlessScenario,
             OwnerCorrectInTurnScenario, OwnerCorrectBigResultScenario, OwnerCorrectCodeModeScenario]
