#!/usr/bin/env python3
"""A temporary member of a discussion (12-22, `discussion_guest`), opened, asked once more and stopped by a real session.

``discussion-guest``
    A session keeps a discussion's record (``hearting run discuss start``) and opens its first round with nobody but a temporary member
    (``discuss round temporary:<harness>``): a ``general/explore`` unit route on another model than the session's. The member answers and the
    session, resting, is woken by the route's own completion notice, which names the discussion; the answer is in the request record by then.
    The session asks once more (``peer-steward request <rq>``), the route takes its second turn (the same worker session, else a fresh one
    that is told the first: ``correct``'s own choice), and its answer is the round's conclusion in the record.
``discussion-guest-ends``
    Two members that never answer: one is stopped by ``--cancel``, one by the round's deadline alone (nobody asks anything), and no process
    of either is left.

    The model is the loopback fixture; the session's requests and the registry are the evidence.
"""
from __future__ import annotations

import json
import re
import shlex
import subprocess
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import harness_behavior_cases_unit_route as unit  # noqa: E402
from harness_behavior_cases_e import _base, fixture_model_id, fixture_models_conf, registry_rows  # noqa: E402

Reply, wait_for, TERMINAL_STATES = unit.Reply, unit.wait_for, unit.TERMINAL_STATES
GUEST = "hearting-fixture-guest"
ASK, AGAIN, HANG = "HB-GUEST-ASK where do results go?", "HB-GUEST-AGAIN the others prefer a folder", "HB-GUEST-HANG say nothing"
OPEN, CANCEL, LATE = "SCENARIO-GUEST-OPEN", "SCENARIO-GUEST-CANCEL", "SCENARIO-GUEST-LATE"
FIRST = "conclusion: HB-FIRST keep them in the folder\ndissent: the old ones\nbasis: README.md:1\n\nMore words."
LAST = "conclusion: HB-LAST keep them on the server\ndissent: -\nbasis: README.md:1\n"
SECONDS = 30            # how long the last round lasts


class DiscussionGuestScenario(unit.UnitRouteScenario):
    name = "discussion-guest"
    summary = ("A topic's round with a temporary member: a read-only unit on another model answers twice, and both answers are in the "
               "record by themselves.")

    def command(self, *argv, seconds=None):
        tools = str(_base().SOURCE / "utilities")
        if seconds:           # (the round's half hour, made short: the only thing changed of the product)
            code = ("import sys; sys.path.insert(0, %r); import peer_request; peer_request.DISCUSSION_SECONDS = %d; import discuss; "
                    "sys.exit(discuss.main(sys.argv[1:]))" % (tools, seconds))
            return " ".join(shlex.quote(part) for part in [sys.executable, "-c", code, *argv[1:]])
        return " ".join(shlex.quote(part) for part in [sys.executable, tools + "/" + argv[0], *argv[1:]])

    def script(self, run):
        self.worker_end = threading.Event()
        self.ran, member = set(), "temporary:" + run.harness

        def once(key, *commands):
            if key in self.ran:
                return Reply("Nothing new.")
            self.ran.add(key)
            return Reply(shell=" ; ".join(commands))

        def answer(record, earlier):
            text, last = record["text"], record["last_text"]
            if unit.side_request(record):
                return Reply("TITLE: fixture discussion\nNOW: fixture")
            if "Dispatch metadata:" in text:
                if HANG in text:
                    return Reply("artifact: -\nverdict: BLOCKED\nblocker: fixture", gate=self.worker_end)
                target = re.findall(r"artifact_output_dir: (\S+)", text)[-1] + "/units/unit/report.md"
                if record["last_kind"] != "tool":
                    time.sleep(5)          # (a model's answer takes longer than its record takes to stand)
                    body = LAST if AGAIN in text else FIRST
                    return Reply(shell="mkdir -p \"$(dirname '%s')\" && printf %%s %s > '%s'" % (target, shlex.quote(body), target))
                return Reply("artifact: %s\nverdict: PASS\nblocker: none" % target)
            # (the whole request is read, not its last piece: Codex may put a note of its own after a notice)
            named = re.findall(r"temporary member of discussion (rq-[0-9a-f]{6})", text)
            said = named or re.findall(r"the first answer of round 1 is in.*?peer-steward request (rq-[0-9a-f]{6})", text, re.S)
            if said and "again" not in self.ran:            # (what the command's last line says to do next)
                return once("again", self.command("peer-steward.py", "request", said[-1], AGAIN))
            if record["last_kind"] == "tool":
                return Reply("I will go on when its answer comes.")
            if "temporary member of the discussion this session just opened" in text and "look" not in self.ran:
                return once("look", self.command("discuss.py"))
            if OPEN in last:
                return once("open", self.command("discuss.py", "start", "where results go"), self.command("discuss.py", "round", member, ASK))
            if CANCEL in last:
                return once("cancel", self.command("discuss.py", "start", "where results go"), self.command("discuss.py", "round", member, HANG))
            if LATE in last:
                return once("late", self.command("discuss.py", "round", member, HANG, seconds=SECONDS))
            if "Turn 2 of this unit route" in text:
                return once("read", self.command("discuss.py"))
            return Reply("Nothing new.")
        return answer

    def prepare(self, run):
        super().prepare(run)
        import model_config
        user = model_config.user_path(run.harness, environ=run.home.env)
        model = fixture_model_id(run.harness).replace(_base().FIXTURE_MODEL, GUEST)
        user.write_text(fixture_models_conf(user.read_text(encoding="utf-8"), model), encoding="utf-8")
        if run.harness == "opencode":           # (its provider lists its models itself)
            path = Path(run.home.env["XDG_CONFIG_HOME"]) / "opencode/opencode.json"
            config = json.loads(path.read_text(encoding="utf-8"))
            models = config["provider"]["fixture"]["models"]
            models[GUEST] = {**models[_base().FIXTURE_MODEL], "name": GUEST}
            path.write_text(json.dumps(config, indent=1), encoding="utf-8")
        run.home.env["FLEET_NOW_LANG"] = "en"
        # The project has had a route before (its artifact root is in use): a root whose first file is a discussion's record starts no cycle.
        code = ("import sys, os; sys.path.insert(0, sys.argv[1]); import artifact_producer as producer, artifact_identity as identity; "
                "from pathlib import Path; ids = identity.IdAllocator(); producer.activate(Path(os.environ['AGENT_ARTIFACT_ROOT']), "
                "repository_id=ids.allocate('repository'), artifact_root_id=ids.allocate('artifact_root'), "
                "activation_kind='bootstrap-empty-root', adopt_existing_identity=True)")
        subprocess.run([sys.executable, "-c", code, str(_base().SOURCE / "utilities")], env=run.home.env, cwd=str(run.home.workspace), check=True,
                       capture_output=True, timeout=60)

    def unit_rows(self):
        return [row for row in registry_rows(self.jobs) if "discussion-guest" in row.get("slug", "")]

    def document(self, run):
        found = list(Path(run.home.env["AGENT_ARTIFACT_ROOT"]).glob("research/*/DISCUSSION.md"))
        return found[0].read_text(encoding="utf-8") if found else ""

    def alive(self, row):
        """The processes of one attempt that still run (its own process, and whatever carries its tag)."""
        found = []
        for entry in Path("/proc").iterdir():
            if entry.name.isdigit():
                try:
                    if ("AGENT_DISPATCH_ATTEMPT_ID=" + row["attempt_id"]).encode() in (entry / "environ").read_bytes().split(b"\0"):
                        found.append(entry.name)
                except OSError:
                    continue
        return found

    def drive(self, run):
        ev = run.evidence
        try:
            run.prompt(OPEN)
            if not wait_for(self.unit_rows, 60, 1):
                run.note("the temporary member never registered")
            ev["answered"] = bool(self.unit_rows()) and bool(wait_for(lambda: "HB-LAST" in self.document(run), 170, 1))
            run.wait_idle(6, 60)
            rows = self.unit_rows()
            if not ev["answered"]:             # (what the runtime still holds of the member's end: a late notice is told from a lost one)
                ev["end_held"] = [(str(path.relative_to(self.jobs.parent)), path.read_text(encoding="utf-8", errors="replace")[:1500])
                                  for path in sorted(self.jobs.parent.rglob("*.json")) if rows and path.stat().st_size < 65536
                                  and rows[-1]["attempt_id"] in path.read_text(encoding="utf-8", errors="replace")][:40]
            ev["turns"] = [{key: row.get(key) for key in ("status", "unit", "model", "harness", "turn", "session", "worker_type",
                                                             "launch_lifecycle", "parent_completion_delivery")} for row in rows]
            ev["document"] = self.document(run)
            requests = unit.resting_session_requests(run)
            ev["notices"] = sorted({line for record in requests for line in record["text"].splitlines() if "temporary member of" in line})
            ev["session_saw"] = [record["last_text"][-1200:] for record in requests if record["last_kind"] == "tool"]
            steps = ev["document"].count("HB-FIRST"), ev["document"].count("HB-LAST")
            ok = (ev["answered"] and len(rows) == 2 and rows[1].get("turn") == "2" and str(rows[1].get("session")).startswith(("resumed", "fresh:"))
                  and {row["model"].rsplit("/", 1)[-1] for row in rows} == {GUEST} and steps == (1, 2))
            return "pass" if ok else "fail"
        finally:
            self.worker_end.set()


class DiscussionGuestEndsScenario(DiscussionGuestScenario):
    name = "discussion-guest-ends"
    summary = "A temporary member that never answers: a cancel, or the round's deadline alone, leaves nothing of it running."

    def drive(self, run):
        ev, ok, seen = run.evidence, True, set()
        rounds = lambda: set(re.findall(r"rq-[0-9a-f]{6}", self.document(run))) - seen  # noqa: E731
        try:
            for key, word, limit in (("cancelled", CANCEL, 30), ("late", LATE, SECONDS + 40)):
                before, began = len(self.unit_rows()), time.time()
                run.prompt(word)
                opened = wait_for(lambda: len(self.unit_rows()) > before and self.alive(self.unit_rows()[-1]) and rounds(), 60, 1)
                if not opened:
                    ev["session_saw"] = [record["last_text"][-1200:] for record in unit.resting_session_requests(run) if record["last_kind"] == "tool"]
                    return "inconclusive"
                row = self.unit_rows()[-1]
                ev[key + "_alive_before"] = self.alive(row)
                rq, = rounds()
                seen.add(rq)
                if key == "cancelled":
                    identity = self.session_env(run)
                    done = subprocess.run([sys.executable, str(_base().SOURCE / "utilities/peer-steward.py"), "request", rq, "--cancel"],
                                          env={**run.home.env, **identity}, cwd=str(run.home.workspace), text=True, capture_output=True, timeout=120)
                    ev["cancel_said"] = (done.stdout + done.stderr)[-400:]
                gone = wait_for(lambda: self.unit_rows()[-1]["status"] in TERMINAL_STATES and not self.alive(row), limit, 1)
                ev[key] = {"gone": bool(gone), "after_s": round(time.time() - began, 1), "row": {name: self.unit_rows()[-1].get(name) for name in (
                    "status", "note", "failure_class", "reconcile_reason")}, "left": self.alive(row)}
                self.settled(run)
                ok = ok and bool(ev[key + "_alive_before"]) and bool(gone)
            return "pass" if ok else "fail"
        finally:
            self.worker_end.set()

    def settled(self, run):
        done = subprocess.run([sys.executable, str(_base().SOURCE / "utilities/discuss.py")], env={**run.home.env, **self.session_env(run)},
                              cwd=str(run.home.workspace), text=True, capture_output=True, timeout=60)
        run.evidence.setdefault("looked", []).append((done.stdout + done.stderr)[-1500:])

    def session_env(self, run):
        """The session's own identity variable, as its shell has it."""
        name = {"claude": "CLAUDE_CODE_SESSION_ID", "codex": "CODEX_THREAD_ID", "opencode": "OPENCODE_SESSION_ID"}[run.harness]
        return {name: self.unit_rows()[-1].get("parent_sid", "")}


SCENARIOS = [DiscussionGuestScenario, DiscussionGuestEndsScenario]
