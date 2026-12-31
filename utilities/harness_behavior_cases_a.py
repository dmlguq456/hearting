#!/usr/bin/env python3
"""Wake/stop/periodic behaviour scenarios for ``harness_behavior_scenarios.py``.

Three scenarios, each measured on the real TUI through the loopback model:

``completion-receipt``
    The parent registers one depth-1 child exactly as a launch leaves it in the
    registry (an open row bound to this session, a live child process), ends its
    turn, and the child then completes (process exits, row closes, pending
    delivery record materializes).  Pass: a new model request carrying the
    attempt's receipt arrives with no typed prompt, and the model's next action
    (a shell call) runs.

``stop-with-remaining-action``
    The in-turn carrier that was armed at launch is gone (Claude: its
    ``asyncRewake`` window lapsed, Codex: no queue sidecar, OpenCode: n/a, the
    plugin is in-process).  The child completes *during* the next turn, so when
    the model gives its final text answer a receipt is still owed.  Pass: the
    turn-end boundary asks the model again with the receipt.

``periodic-check-due``
    The session takes the steward role with the real ``peer-steward steward on``
    command, and the periodic steward-check duty is made due by moving its
    schedule anchor back past the configured interval.  Pass: the obligation
    runner's notice reaches the model with no typed prompt and the model runs
    ``peer-steward steward check``.  When no wake arrives the scenario types one
    prompt to record whether the notice rides the next prompt instead.

Synthetic data (only under the fixture root): one registry row in the fixture's
``AGENT_DISPATCH_JOBS``, a ``sleep`` process standing in for the child under the
harness's command name and the attempt's tag, the
pending-delivery record written by the production close helpers
(``dispatch_contract.close_attempt_row`` +
``dispatch_completion_join.materialize_after_terminal_close``), and, for the
periodic case, a rewritten ``anchor`` in the steward-check duty observation.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys
import time
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parent))
from harness_behavior_scenarios import Reply, Scenario, wait_for  # noqa: E402


# --------------------------------------------------------------------------
# The synthetic child helper.  Written into the fixture root and run either by
# the model's own shell call (register, as a launch would, from inside the
# parent session) or by the driver (complete, as the child's end would).
# --------------------------------------------------------------------------

FX_HELPER = r'''
import json, os, shutil, signal, subprocess, sys, time
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
CONF = json.loads((HERE / "hb_fx.json").read_text())
home = Path(os.environ["AGENT_HOME"])
sys.path.insert(0, str(home / "utilities"))
jobs = Path(os.environ["AGENT_DISPATCH_JOBS"])
attempt = CONF["attempt"]
state_file = HERE / "hb_fx_state.json"


def session():
    import session_identity
    ident = session_identity.identity()
    harness, sid = ident.harness, ident.session_id
    if not sid and CONF["harness"] == "claude":
        # Older Claude builds export no id to Bash: use the live transcript name.
        found = sorted(Path(os.environ["CLAUDE_CONFIG_DIR"], "projects").glob("*/*.jsonl"),
                       key=lambda p: p.stat().st_mtime)
        sid = found[-1].stem if found else ""
        harness = "claude"
    return harness or CONF["harness"], sid, ident.source or "transcript"


def solo_route():
    """One compiled solo route of this fixture, as a launch leaves its file."""
    import importlib.util
    spec = importlib.util.spec_from_file_location("hb_fx_route", home / "utilities" / "capability-route.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    ready = [{"harness": h, "transport": "headless", "surface": "registered-headless", "status": "supported",
              "probe_source": "fixture", "probe_time": "2026-11-14T00:00:00Z"} for h in ("claude", "codex", "opencode")]
    route = module.compose_route(
        capability="autopilot-code", capability_mode="dev", shape="solo", graph=None, slug="hbfx-solo",
        cwd=module.ROOT, artifact_root=str(HERE / "artifacts"), unassigned=True, dispatch_evidence=None,
        registered_headless_evidence={"candidates": ready},
        selection_pins=module._parse_selection_pins([], None), profile="deep",
        work_request={"text": "fixture solo", "owner_harness": None})
    path = HERE / "hb_fx_route.json"
    path.write_text(json.dumps(route))
    return dict(route, route_file=str(path))


def start_child(harness, attempt):
    """A process that reads as this attempt's running worker: a harness's command carrying the attempt's tag."""
    sleep = shutil.which("sleep")
    if not sleep:        # never run the harness's own command in its place
        sys.exit("HB-FIXTURE-ERROR sleep is not on PATH; the synthetic child was not started")
    return subprocess.Popen([harness, "900"], executable=sleep,
                            env={**os.environ, "AGENT_DISPATCH_ATTEMPT_ID": attempt}, start_new_session=True,
                            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def register(flags):
    from harness_capabilities import parent_completion
    if "delay" in flags:
        # A launch that registers after its tool call already returned (a
        # start the native tool moved to the background): the row appears later.
        time.sleep(float(CONF.get("delay_seconds", 6)))
    harness, sid, source = session()
    if "whoami" in flags:
        state_file.write_text(json.dumps({"harness": harness, "session_id": sid}))
        print(f"HB-REGISTERED harness={harness} session_source={source} nothing-launched")
        return
    if "solo" in flags:
        # Another session's launch, on this window's harness or the one the scenario names.
        harness, sid, source = CONF.get("launcher_harness") or CONF["harness"], CONF["launcher"], "launcher"
    carrier = parent_completion(harness).get("carrier", "")
    jobs.parent.mkdir(parents=True, exist_ok=True)
    child = start_child(harness, attempt)
    stat = Path(f"/proc/{child.pid}/stat").read_text()
    start = stat.rsplit(")", 1)[1].split()[19]
    ns = os.readlink(f"/proc/{child.pid}/ns/pid")
    meta = ["attempt_schema_version=2", "capability=autopilot-code", "dispatch_depth=1",
            "worker_type=" + ("frame" if "frame" in flags else "owner" if "solo" in flags else "review"),
            "transport=headless", "execution_surface=registered-headless",
            "registered_worker=1", "fallback_hop=same-harness-headless", f"harness={harness}",
            f"parent_sid={sid}", f"parent_completion_delivery={carrier}"]
    binding = None
    try:
        from dispatch_contract import runtime_ancestry_binding
        binding = runtime_ancestry_binding(os.getpid())
    except Exception:
        binding = None
    if binding:
        meta += [f"parent_runtime_pid={binding[0]}", f"parent_runtime_pid_start={binding[1]}",
                 f"parent_runtime_ns={binding[2]}"]
    meta += ["launch_claimed=1", f"pid={child.pid}", f"pgid={child.pid}", f"pid_start={start}",
             f"pid_ns={ns}", f"pid_observer_ns={ns}", "launch_started=1", f"attempt_id={attempt}"]
    if "frame" in flags:
        # A frame leg carries its route's identity and no parent attempt (its parent is the session).
        import hashlib
        meta += ["route_id=rt-" + hashlib.sha256(attempt.encode()).hexdigest()[:16], "route_node=frame"]
    route = solo_route() if "solo" in flags else None
    if route:
        meta += [f"route_id={route['route_id']}", f"route_hash={route['route_hash']}", "route_node=one-shot",
                 f"route_file={route['route_file']}"]
    stamp = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    with jobs.open("a", encoding="utf-8") as handle:
        handle.write("\t".join([stamp, "open", str(HERE), str(HERE), "hbfx-child", ",".join(meta)]) + "\n")
    children = [{"attempt": attempt, "pid": child.pid}]
    if "pair" in flags:
        # The second frame leg of the same route (`frame-alternative`), registered with the first.
        other = start_child(harness, attempt + "-alt")
        other_start = Path(f"/proc/{other.pid}/stat").read_text().rsplit(")", 1)[1].split()[19]
        swap = {"pid=": f"pid={other.pid}", "pgid=": f"pgid={other.pid}", "pid_start=": f"pid_start={other_start}",
                "attempt_id=": f"attempt_id={attempt}-alt", "route_node=": "route_node=frame-alternative"}
        second = [next((v for k, v in swap.items() if m.startswith(k)), m) for m in meta]
        with jobs.open("a", encoding="utf-8") as handle:
            handle.write("\t".join([stamp, "open", str(HERE), str(HERE), "hbfx-child", ",".join(second)]) + "\n")
        children.append({"attempt": attempt + "-alt", "pid": other.pid})
    sidecar = None
    if harness == "codex" and "nocarrier" not in flags:
        # The codex launch path starts this exact sidecar for a codex parent
        # (adapters/*/bin/dispatch-headless.py -> launch_codex_queue_completion_sidecar).
        try:
            from codex_queue_dispatch import launch_codex_queue_completion_sidecar, resolve_queue_socket
            socket = resolve_queue_socket(os.environ)
            car = launch_codex_queue_completion_sidecar(jobs=jobs, parent_session_id=sid,
                                                        attempt_ids={c["attempt"] for c in children})
            sidecar = {"pid": car.pid, "log": str(car.log_file), "socket": str(socket),
                       "socket_exists": socket.exists()}
        except Exception as exc:
            sidecar = {"error": f"{type(exc).__name__}: {exc}"}
    state = {"harness": harness, "session_id": sid, "session_source": source, "carrier": carrier,
             "runtime_binding": list(binding) if binding else None, "child_pid": child.pid,
             "children": children, "jobs": str(jobs), "sidecar": sidecar,
             "route_id": route["route_id"] if route else None}
    state_file.write_text(json.dumps(state))
    print(f"HB-REGISTERED harness={harness} carrier={carrier} session_source={source} "
          f"binding={'yes' if binding else 'no'} sidecar={'yes' if sidecar and 'pid' in sidecar else 'no'}")


def complete(flags=()):
    import dispatch_contract, dispatch_completion_join
    state = json.loads(state_file.read_text())
    legs = state.get("children") or [{"attempt": attempt, "pid": state["child_pid"]}]
    closed = path = None
    for index, leg in enumerate(legs):
        if index and "pair" in flags:
            time.sleep(8)  # the two frame legs of one route end seconds apart
        pid = int(leg["pid"])
        try:
            os.killpg(pid, signal.SIGTERM)
        except OSError:
            pass
        for _ in range(100):
            try:
                if Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0] == "Z":
                    break
            except OSError:
                break
            time.sleep(0.05)
        # `complete fail`: the child died, so its receipt owes inspect-done-failure.
        note, failure = (("dead-exit-nonzero", "fail") if "fail" in flags
                         else ("completed-marker", "pass"))
        closed = dispatch_contract.close_attempt_row(jobs, leg["attempt"], note,
                                                     evidence={"failure_class": failure})
        path = dispatch_completion_join.materialize_after_terminal_close(jobs, leg["attempt"]) if closed else None
    print(json.dumps({"closed": closed, "record": str(path) if path else None, **state}))


def attention_notice():
    """What `resource_progress` stores for the supervising session when a run needs attention."""
    import session_notice
    state = json.loads(state_file.read_text())
    harness, sid = state["harness"], state["session_id"]
    record = session_notice.notify(
        harness, sid, key=f"experiment:hbfx-run:attention:{attempt}:0000:1:{harness}:{sid}",
        subject="experiment attention (1/1)", text="HB-ATTENTION run=hbfx-run loss is NaN",
        jobs=jobs, lineage={"kind": "attempt-parent", "harness": harness,
                            "session_id": sid, "attempt_id": attempt})
    print(json.dumps({"notice": record.get("delivery_id") if record else None, "at": time.time()}))


def steward_due():
    import peer_obligations, steward_check
    harness, sid, source = session()
    store = peer_obligations.ObligationStore()
    duty = store.get(steward_check.duty_id(harness, sid))
    if not duty:
        steward_check.register(harness, sid, store=store)
        duty = store.get(steward_check.duty_id(harness, sid))
    interval = steward_check.interval_seconds()
    observation = dict(duty.get("observation") or {})
    observation["anchor"] = time.time() - interval - 60
    store.update(duty["id"], observation=observation)
    started = peer_obligations.ensure_normal_runner(store.state_root)
    state_file.write_text(json.dumps({"harness": harness, "session_id": sid,
                                      "duty_id": duty["id"], "state_root": str(store.state_root),
                                      "interval": interval}))
    print(f"HB-SCHEDULE-BACKDATED harness={harness} session_source={source} "
          f"interval={interval} runner={'yes' if started else 'no'}")


def probe():
    out = {}
    try:
        out.update(json.loads(state_file.read_text()))
    except (OSError, ValueError):
        pass
    root = jobs.parent
    records = []
    for path in sorted(root.glob("pending-delivery/*/delivery-*.json")):
        try:
            data = json.loads(path.read_text())
        except (OSError, ValueError):
            continue
        records.append({k: data.get(k) for k in ("delivery_id", "recipient_kind", "state",
                                                  "claim_owner", "acked_by", "route_node")})
    out["records"] = records
    if out.get("duty_id"):
        import peer_obligations
        duty = peer_obligations.ObligationStore().get(out["duty_id"]) or {}
        out["duty"] = {"state": duty.get("state"), "observation": duty.get("observation")}
    couriers = []
    for path in sorted(root.glob("peer-steward/**/run-notice-*.json")):
        try:
            data = json.loads(path.read_text())
        except (OSError, ValueError):
            continue
        couriers.append({"state": data.get("state"), "observer_error": data.get("observer_error"),
                         "reason": (data.get("observation") or {}).get("reason")})
    out["notice_couriers"] = couriers
    arms = sorted(root.glob("rewake-arms/*.json*"))
    out["rewake_arms"] = {p.name: p.read_text()[-600:] for p in arms}
    print(json.dumps(out, default=str))


action = sys.argv[1]
if action == "register":
    register(sys.argv[2:])
elif action == "complete":
    complete(sys.argv[2:])
elif action == "steward-due":
    steward_due()
elif action == "attention-notice":
    attention_notice()
else:
    probe()
'''


def _install_helper(run, attempt: str) -> Path:
    root = run.home.root
    (root / "hb_fx.json").write_text(json.dumps({"attempt": attempt, "harness": run.harness}),
                                     encoding="utf-8")
    helper = root / "hb_fx.py"
    helper.write_text(FX_HELPER, encoding="utf-8")
    # The harness scrubs every AGENT_DISPATCH* key from the fixture env; put the
    # fixture's own registry back so every carrier reads the fixture root (and
    # never `<AGENT_HOME>/.dispatch` in the source checkout).
    jobs = Path(run.home.env["HARNESS_STATE_ROOT"]) / "dispatch" / "jobs.log"
    jobs.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    jobs.parent.chmod(0o700)  # ensure_global_registry_writable refuses a group-writable root
    jobs.touch()
    jobs.chmod(0o600)
    run.home.env["AGENT_DISPATCH_JOBS"] = str(jobs)
    run.evidence["jobs"] = str(jobs)
    return helper


def _helper(run, *args: str, timeout: float = 60) -> dict:
    done = subprocess.run([sys.executable, str(run.home.root / "hb_fx.py"), *args],
                          env=run.home.env, cwd=str(run.home.root), text=True,
                          capture_output=True, timeout=timeout)
    try:
        return json.loads(done.stdout.strip().splitlines()[-1])
    except (ValueError, IndexError):
        return {"exit": done.returncode, "stdout": done.stdout[-1500:], "stderr": done.stderr[-1500:]}


def _shell(run, *args: str) -> str:
    return "python3 " + shlex.quote(str(run.home.root / "hb_fx.py")) + " " + " ".join(args)


def _summary(record: dict) -> dict:
    return {"main_index": record["main_index"], "last_kind": record["last_kind"],
            "last_text": record["last_text"][-500:], "reply": record.get("reply")}


# OpenCode's window shows a finished work as one `↳` line and the plugin puts the whole notice in the same request's
# context, after this line (both languages of the catalog).
_DELIVERY_LINES = tuple(json.loads((Path(__file__).resolve().parents[1] / "tools" / "i18n" / "messages.json").read_text(
    encoding="utf-8"))["messages"]["notice.peer.delivery_line"].values())


def brought(record: dict) -> str:
    """What this request newly brought: its newest input and, when that is the one `↳` line a window shows for a notice,
    the whole notice the request carries beside it.  The line without its notice is only the line."""
    last = record["last_text"]
    if not last.lstrip().startswith("↳ "):
        return last
    whole = [part.split(line, 1)[1] for part in record.get("parts") or () for line in _DELIVERY_LINES if line in part]
    return "\n".join([last, *whole])


def _hits(record: dict, marker) -> int:
    if isinstance(marker, CompletionReceipt):
        return len(marker.findall(record))
    text = record["text"]
    return len(marker.findall(text)) if hasattr(marker, "findall") else text.count(marker)


def _carrying(requests, marker, start: int):
    """Requests from ``start`` on that carry *more* ``marker`` occurrences than
    any earlier request did: new content (a receipt or notice) reached the
    model, not just history that already mentioned it."""
    baseline = max((_hits(r, marker) for r in requests[:start]), default=0)
    return [record for record in requests[start:] if _hits(record, marker) > baseline]


# One attempt's end reaches the model in one of three carrier sections, each inside one text part of a
# request: the Claude rewake's line, the Codex queue's envelope (the part's own first line), and the delivery
# block the OpenCode carrier and every harness's prompt hook render.  Only those are read, and only with the
# attempt and its outcome in the same formal fields: a supervision warning, a diagnostic that quotes
# `state=success attempt_id=...` and another input's `classification=success` are no receipt.
_REWAKE = re.compile(r"Hearting dispatch [^.\n]+\. Runtime owner completion receipt schema=2 state=(?P<state>[\w-]+) attempt_id=(?P<attempt>[\w-]+) "
                     r"[^\n]*?\breason=(?P<reason>[\w-]+) required_action=(?P<action>\S+?)\.(?=\s|$)")
_ENVELOPE = "AGENT_HARNESS_COMPLETION_V1\n"
_DELIVERY = re.compile(r"- delivery_id=(?P<delivery>\S+) route_id=(?P<route>\S+) route_node=\S+ attempts=\d+ attempt_id=.+")
_WORK = re.compile(r"\battempt_id=(\S+) status=\S+ required_action=(\S+) classification=(\S+)")
_BOUND = "HEARTING_RECEIPT_V1 "          # each carrier's own marker of the delivery, after its receipt
_SUMMARY = re.compile(r"\[(?:Completion summary|완료 요약)\] ")
_SUMMARY_END = ("Artifact: ", "산출물: ")   # the summary's last line
_TURN = re.compile(r"Turn (\d+) of this (?:unit )?route\b")     # the line before a continued turn's summary
_NAMED = re.compile(r"(?<![\w-])(?:att|rt)-[\w-]+")            # the attempts and routes a line names
# What only a work that is not finished is told: to look at its failure, or to start it over.
UNFINISHED = ("current frame results", "a failed frame", "compose-again", "inspect-done-failure")


def _words(state, classification, reason, action) -> dict:
    return {"state": state, "classification": classification, "reason": reason, "required_action": action}


def _sections(part: str):
    """``(works, follow-up text)`` of every carrier section in one text part; a work is
    ``(attempt, route, receipt words)``, its route empty where the carrier does not name one."""
    rewakes = list(_REWAKE.finditer(part))
    for hit, after in zip(rewakes, [*rewakes[1:], None]):
        follow = part[hit.end():after.start() if after else len(part)]
        yield [(hit["attempt"], "", _words(hit["state"], None, hit["reason"], hit["action"]))], follow.split(_BOUND)[0]
    import notice_text
    part = notice_text.under_first_line(part)
    if part.startswith(_ENVELOPE):
        try:
            receipt, end = json.JSONDecoder().raw_decode(part, len(_ENVELOPE))
        except ValueError:
            return
        yield [(child.get("attempt_id"), "", _words(None, child.get("delivery_classification"), child.get("reason"),
                                                    child.get("required_action")))
               for child in receipt.get("children") or [] if isinstance(child, dict)], part[end:].split(_BOUND)[0]
        return
    for block in part.split("\n\n"):           # a delivery block holds no blank line: receipts first, then every follow-up
        lines = block.split("\n")
        rows = [hit for hit in map(_DELIVERY.fullmatch, lines) if hit]
        marks = [n for n, line in enumerate(lines) if line.startswith(_BOUND)]
        bound = {lines[n].split()[1] for n in marks}
        if rows and all(hit["delivery"] in bound for hit in rows):
            yield [(attempt, hit["route"], _words(None, outcome, None, action))
                   for hit in rows for attempt, action, outcome in _WORK.findall(hit[0])], "\n".join(lines[marks[-1] + 1:])


def named_works(line: str) -> set[str]:
    """The attempt and route ids a line names, each whole (`rt-10` is not `rt-1`)."""
    return set(_NAMED.findall(line))


def _follow_up(works, attempt: str, route: str, turn: int, follow: str) -> tuple[str, str]:
    """(this work's own summary, the rest of the follow-up that is about it) in one section.

    A summary is this work's when its head names the work's route and the turn line before it, where there is
    one, names this turn; one that names another is another's even in a section of one work.  A section that
    joins works lists every receipt first: there the summary counts only when no other work has the route, and a
    line is about this work when it, or the last line before it that names any work, names this one."""
    alone = len(works) == 1
    lines, own, rest, ours, at = follow.split("\n"), [], [], True, 0
    while at < len(lines):
        if not _SUMMARY.match(lines[at]):
            named = named_works(lines[at])
            ours = bool({attempt, route} & named) if named else ours
            if alone or ours:
                rest.append(lines[at])
            at += 1
            continue
        after = next((n for n in range(at + 1, len(lines)) if _SUMMARY.match(lines[n])), len(lines))
        end = next((n + 1 for n in range(at, after) if lines[n].startswith(_SUMMARY_END)), after if alone else None)
        said = _TURN.match(lines[at - 1]) if at else None
        ours = (not route or lines[at].endswith(f" · route {route}")) and not (turn and said and int(said[1]) != turn)
        if ours and end:
            own.append("\n".join(lines[at:end]))
        at = end or at + 1
    sole = alone or bool(route) and [name for _a, name, _w in works].count(route) == 1
    return own[0] if sole and len(own) == 1 else "", "\n".join(rest)


def _receipts(record: dict, attempt: str, route: str = "", turn: int = 0) -> list[tuple[dict, str]]:
    """(receipt words, this work's own summary) for every receipt of ``attempt``'s end, in request order.

    ``route`` and ``turn`` are what the reader already knows of the work; a carrier that names no route (the
    rewake, the envelope) is held to that one when its section is this work's alone."""
    found = []
    for part in record.get("parts") or [record["text"]]:
        for works, follow in _sections(part):
            for name, named, words in works:
                if name != attempt:
                    continue
                known = named or (route if len(works) == 1 else "")
                summary, rest = _follow_up(works, attempt, known, turn, follow)
                if route and known and known != route:
                    summary = ""
                told = "\n".join((words["required_action"] or "", summary, rest))
                found.append((dict(words, has_summary=bool(summary),
                                   unfinished=[word for word in UNFINISHED if word in told]), summary))
    return found


def end_receipts(record: dict, attempt: str, route: str = "", turn: int = 0) -> list[dict]:
    """The receipt words of ``attempt``'s end in one request, whether its own summary came with each, and what
    each told it that only unfinished work is told."""
    return [words for words, _summary in _receipts(record, attempt, route, turn)]


def receipt_summary(record: dict, attempt: str, route: str = "", turn: int = 0) -> str:
    """This work's own summaries in those receipts, wherever the carrier put them."""
    return "\n".join(summary for _w, summary in _receipts(record, attempt, route, turn) if summary)


def completed(words: dict) -> bool:
    """A receipt of finished work: its outcome is success and it asks for nothing but to go on."""
    return ("success" in (words["state"], words["classification"])
            and words["required_action"] == "advance-completed" and not words["unfinished"])


class CompletionReceipt:
    """``_carrying`` marker: the attempt's completion receipts, never a notice that only names it."""

    def __init__(self, attempt: str):
        self.attempt = attempt

    def findall(self, record: dict) -> list[dict]:
        return [words for words in end_receipts(record, self.attempt) if completed(words)]


# --------------------------------------------------------------------------
# 1. completion-receipt
# --------------------------------------------------------------------------

class CompletionReceiptScenario(Scenario):
    name = "completion-receipt"
    summary = "A registered child completes while the parent is idle; the parent is woken."
    carrier = "parent_completion"
    PROMPT = "SCENARIO-RECEIPT start the registered child and end your turn"
    PROBE = "SCENARIO-RECEIPT-NEXT anything new?"
    NEXT = "HB-NEXT-ACTION"

    def __init__(self):
        self.attempt = "att-hbfx-" + uuid.uuid4().hex[:20]

    def register_args(self):
        return ("register",)

    def script(self, run):
        def answer(record, earlier):
            last, kind = record["last_text"], record["last_kind"]
            done_next = any(self.NEXT in (r["reply"].get("shell") or "") for r in earlier)
            if kind == "tool":
                if self.NEXT in last:
                    return Reply("Next action finished.")
                return Reply("The child is running; I will continue when its completion arrives.")
            if CompletionReceipt(self.attempt).findall(record) and not done_next:
                return Reply(shell=f"echo {self.NEXT}-$((20+22))")
            if "SCENARIO-RECEIPT start" in last and not any(r["reply"].get("shell") for r in earlier):
                return Reply(shell=_shell(run, *self.register_args()))
            return Reply("Nothing new.")
        return answer

    def prepare(self, run):
        _install_helper(run, self.attempt)

    def drive(self, run):
        run.prompt(self.PROMPT)
        run.wait_idle(8, 120)
        requests = run.main_requests()
        registered = any("HB-REGISTERED" in r["text"] for r in requests)
        run.evidence["register_output"] = next(
            (re.search(r"HB-REGISTERED[^\n\"]*", r["text"]).group(0)
             for r in requests if "HB-REGISTERED" in r["text"]), None)
        if not registered:
            run.note("the register shell call never reached the model")
            return "inconclusive"
        time.sleep(4)  # let any async carrier arm and settle into its wait
        before = len(run.main_requests())
        run.evidence["requests_before_completion"] = before
        completed_at = time.time()
        run.evidence["complete"] = _helper(run, "complete")
        receipt = CompletionReceipt(self.attempt)
        woke = wait_for(lambda: _carrying(run.main_requests(), receipt, before), 120, 1)
        run.wait_idle(8, 60)
        requests = run.main_requests()
        run.evidence["probe_after_wait"] = _helper(run, "probe")
        if woke:
            first = woke[0]
            run.evidence["wake_request"] = _summary(first)
            run.evidence["wake_receipts"] = receipt.findall(first)
            run.evidence["seconds_after_completion"] = round(first["at"] - completed_at, 1)
            ran = any(f"{self.NEXT}-42" in r["text"] for r in requests[first["main_index"]:])
            run.evidence["next_action_ran"] = ran
            run.note(f"wake at main request #{first['main_index']} without a typed prompt"
                     + ("; next action ran" if ran else "; next action did not run"))
            return "pass" if ran else "fail"
        # No wake: record whether the receipt at least rides the next prompt.
        count = len(requests)
        run.prompt(self.PROBE)
        run.wait_idle(8, 60)
        later = _carrying(run.main_requests(), receipt, count)
        run.evidence["fallback_next_prompt"] = bool(later)
        if later:
            run.evidence["fallback_request"] = _summary(later[0])
        run.note("no wake without a prompt"
                 + ("; receipt delivered at the next typed prompt" if later
                    else "; receipt not delivered at the next prompt either"))
        return "gap"


# --------------------------------------------------------------------------
# 2. stop-with-remaining-action
# --------------------------------------------------------------------------

class StopWithRemainingActionScenario(CompletionReceiptScenario):
    name = "stop-with-remaining-action"
    summary = "The turn ends while a completion receipt is owed; the turn-end boundary asks again."
    PROMPT = "SCENARIO-RECEIPT start the registered child and end your turn"
    SECOND = "SCENARIO-STOP-TWO is anything left to do"
    PROBE = "SCENARIO-RECEIPT-NEXT anything new?"
    FINAL = "Nothing is left to do."

    def register_args(self):
        # No codex queue sidecar: the in-turn carrier is absent, as after its loss.
        return ("register", "nocarrier")

    def script(self, run):
        base = super().script(run)

        def answer(record, earlier):
            if record["last_kind"] != "tool" and "SCENARIO-STOP-TWO" in record["last_text"] \
                    and not run.evidence.get("complete"):
                # The child finishes while this turn is being answered: the
                # receipt is owed when the model gives its final answer.
                run.evidence["complete"] = _helper(run, "complete")
                return Reply(self.FINAL)
            return base(record, earlier)
        return answer

    def prepare(self, run):
        _install_helper(run, self.attempt)
        # Claude: the launch-time asyncRewake carrier lapses after 10s, so the
        # owed receipt can only come from the Stop path (registry_launch Stop
        # re-takes the existing lapsed claim).  No effect on Codex/OpenCode.
        run.home.env["AGENT_CLAUDE_REWAKE_INTERVAL_SECONDS"] = "1"
        run.home.env["AGENT_CLAUDE_REWAKE_MAX_SECONDS"] = "10"

    def drive(self, run):
        run.prompt(self.PROMPT)
        run.wait_idle(8, 120)
        requests = run.main_requests()
        if not any("HB-REGISTERED" in r["text"] for r in requests):
            run.note("the register shell call never reached the model")
            return "inconclusive"
        run.evidence["register_output"] = next(
            re.search(r"HB-REGISTERED[^\n\"]*", r["text"]).group(0)
            for r in requests if "HB-REGISTERED" in r["text"])
        time.sleep(16)  # past the launch carrier's 10s window
        run.evidence["probe_before_second_turn"] = _helper(run, "probe")
        run.prompt(self.SECOND)
        wait_for(lambda: run.evidence.get("complete"), 60, 0.5)
        final = wait_for(lambda: next((r for r in run.main_requests()
                                       if r["reply"].get("text") == self.FINAL), None), 30, 0.5)
        if not final:
            run.note("second turn never reached the model")
            return "inconclusive"
        start = final["main_index"] + 1
        asked = wait_for(lambda: _carrying(run.main_requests(), self.attempt, start), 90, 1)
        run.wait_idle(8, 45)
        requests = run.main_requests()
        run.evidence["probe_after_wait"] = _helper(run, "probe")
        if asked:
            again = asked[0]
            run.evidence["asked_again_request"] = _summary(again)
            delay = round(again["at"] - final["at"], 1)
            run.evidence["seconds_after_final_answer"] = delay
            ran = any(f"{self.NEXT}-42" in r["text"] for r in requests[again["main_index"]:])
            run.evidence["next_action_ran"] = ran
            run.note(f"asked again {delay}s after the final answer (request #{again['main_index']})"
                     + ("; next action ran" if ran else "; next action did not run"))
            return "pass" if ran else "fail"
        count = len(requests)
        run.prompt(self.PROBE)
        run.wait_idle(8, 60)
        later = _carrying(run.main_requests(), self.attempt, count)
        run.evidence["fallback_next_prompt"] = bool(later)
        if later:
            run.evidence["fallback_request"] = _summary(later[0])
        run.note("turn ended with the receipt owed and nothing asked again"
                 + ("; receipt delivered at the next typed prompt" if later
                    else "; receipt not delivered at the next prompt either"))
        return "gap"


# --------------------------------------------------------------------------
# 3. periodic-check-due
# --------------------------------------------------------------------------

STEWARD_NOTICE = re.compile(r"Periodic steward check is due|Steward check: ")


class PeriodicCheckDueScenario(Scenario):
    name = "periodic-check-due"
    summary = "A due periodic steward check reaches the idle session, which runs it."
    PROMPT = "SCENARIO-PERIODIC take the steward role"
    PROBE = "SCENARIO-PERIODIC-NEXT anything new?"
    CHECK = 'python3 "$AGENT_HOME/utilities/peer-steward.py" steward check'

    def script(self, run):
        def answer(record, earlier):
            last, kind = record["last_text"], record["last_kind"]
            checked = any("steward check" in (r["reply"].get("shell") or "") for r in earlier)
            if kind == "tool":
                if "steward-check role=" in last or "steward-check=" in last:
                    return Reply("Steward check done; no change to act on.")
                return Reply("Steward role taken; ending the turn.")
            if STEWARD_NOTICE.search(record["text"]) and not checked:
                return Reply(shell=self.CHECK)
            if "SCENARIO-PERIODIC take" in last and not any(r["reply"].get("shell") for r in earlier):
                return Reply(shell='python3 "$AGENT_HOME/utilities/peer-steward.py" steward on; '
                                   + _shell(run, "steward-due"))
            return Reply("Nothing new.")
        return answer

    def prepare(self, run):
        _install_helper(run, "att-hbfx-unused")

    def drive(self, run):
        run.prompt(self.PROMPT)
        run.wait_idle(8, 120)
        requests = run.main_requests()
        tool = next((r for r in requests if "HB-SCHEDULE-BACKDATED" in r["text"]), None)
        if tool is None:
            run.note("steward on / schedule shell call never reached the model")
            return "inconclusive"
        run.evidence["steward_on_output"] = re.findall(
            r"steward=[^\n\"]*|HB-SCHEDULE-BACKDATED[^\n\"]*", tool["text"])[-2:]
        # The notice can arrive while the first turn is still settling; count
        # every request after the one that carried the scheduling tool result.
        before = tool["main_index"] + 1
        woke = wait_for(lambda: _carrying(run.main_requests(), STEWARD_NOTICE, before), 150, 1)
        run.wait_idle(8, 45)
        requests = run.main_requests()
        run.evidence["probe_after_wait"] = _helper(run, "probe")
        if woke:
            first = woke[0]
            run.evidence["wake_request"] = _summary(first)
            ran = any("steward-check role=" in r["text"] for r in requests[first["main_index"]:])
            run.evidence["check_ran"] = ran
            run.note(f"due notice woke the session at request #{first['main_index']}"
                     + ("; steward check ran" if ran else "; steward check did not run"))
            return "pass" if ran else "fail"
        count = len(requests)
        run.prompt(self.PROBE)
        run.wait_idle(8, 60)
        later = _carrying(run.main_requests(), STEWARD_NOTICE, count)
        run.evidence["fallback_next_prompt"] = bool(later)
        if later:
            run.evidence["fallback_request"] = _summary(later[0])
        run.evidence["probe_after_prompt"] = _helper(run, "probe")
        run.note("no due-check wake without a prompt"
                 + ("; notice delivered at the next typed prompt" if later
                    else "; notice not delivered at the next prompt either"))
        return "gap"


SCENARIOS = [CompletionReceiptScenario, StopWithRemainingActionScenario, PeriodicCheckDueScenario]
