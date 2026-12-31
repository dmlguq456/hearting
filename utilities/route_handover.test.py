#!/usr/bin/env python3
"""Route hand-off: `peer-steward request <session> --route <id>` hands a route -- one step, a team route or its
frame legs, running, resting, passed or failed -- to another live session of any harness, back to one that
held it before included.

Real seat ledgers, request records, route files, closure records and pending deliveries, with a
synthetic registry, under a private root. Only the carrier's far end is replaced (who is calling,
address resolution, the native queue, the liveness proof). Every case runs once per launching harness
(Claude, Codex, OpenCode).
"""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
import argparse
import contextlib
import importlib.util
import io
import itertools
import json
import re
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

_HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(_HERE))
import codex_queue_delivery as queue  # noqa: E402
import dispatch_pending_delivery as pending  # noqa: E402
import dispatch_recipient_inbox as inbox  # noqa: E402
import dispatch_seat_handover as handover  # noqa: E402
import dispatch_session_sweep as sweep_module  # noqa: E402
import peer_address  # noqa: E402
import peer_obligations  # noqa: E402
import peer_request as pr  # noqa: E402
import peer_steward_native  # noqa: E402
import route_authority  # noqa: E402
import session_tidy as st  # noqa: E402
import session_notice  # noqa: E402
import steward_check  # noqa: E402
from dispatch_completion_join import JoinContractError  # noqa: E402
from harness_capabilities import parent_completion  # noqa: E402
from session_identity import identity  # noqa: E402
from route_identity import route_hash, route_id_from_hash  # noqa: E402

_ROUTE_SPEC = importlib.util.spec_from_file_location("capability_route_for_handover_test", str(_HERE / "capability-route.py"))
capability_route = importlib.util.module_from_spec(_ROUTE_SPEC)
_ROUTE_SPEC.loader.exec_module(capability_route)
_TEMPLATE = {}


_NESTED = {"parent_harness": "codex", "parent_transport": "headless", "parent_sandbox": "workspace-write",
           "child_harness": "codex", "launch_authority": "conductor", "status": "supported", "probe_source": "fixture",
           "probe_time": "2026-11-14T00:00:00Z", "failure_class": "", "checked_worktree": str(capability_route.ROOT.resolve()),
           "failure_scope": "none", "codex_command": "ok", "retry_on_isolated_worktree": 0}


def _template(root, shape="solo"):
    """One compiled route per shape (`compose_route`, as `correct` reads them), made once per run: a solo
    route, or a team route with its frame legs."""
    if shape not in _TEMPLATE:
        candidates = [{"harness": h, "transport": "headless", "surface": "registered-headless", "status": "supported",
                       "probe_source": "fixture", "probe_time": "2026-11-14T00:00:00Z"} for h in ("claude", "codex", "opencode")]
        team = shape == "team"
        _TEMPLATE[shape] = capability_route.compose_route(
            capability="autopilot-code", capability_mode="dev", shape=shape, slug="route-handover",
            graph="frame,frame-alternative,plan,execute,report" if team else None,
            cwd=capability_route.ROOT, artifact_root=str(root), unassigned=True,
            dispatch_evidence={"tuples": [_NESTED]} if team else None,
            registered_headless_evidence={"candidates": candidates},
            selection_pins=capability_route._parse_selection_pins([], None), profile="deep",
            work_request={"text": "template", "owner_harness": None})
    return dict(_TEMPLATE[shape])

_SPEC = importlib.util.spec_from_file_location("peer_steward_route_handover_test", str(_HERE / "peer-steward.py"))
peer_steward = importlib.util.module_from_spec(_SPEC)
sys.modules[_SPEC.name] = peer_steward
_SPEC.loader.exec_module(peer_steward)
peer_message = peer_steward.peer_message


def _program(name, path):
    spec = importlib.util.spec_from_file_location(name, str(_HERE.parent / path))
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


codex_completion = _program("codex_completion_for_handover_test", "utilities/codex-managed-completion.py")
claude_prompt = _program("claude_prompt_for_handover_test", "hooks/dispatch-session-sweep.py")
supervisor = _program("workflow_supervisor_for_handover_test", "utilities/workflow-supervisor.py")
codex_prompt = _program("codex_prompt_for_handover_test", "adapters/codex/hooks/userprompt-lifecycle.py")

A, B, B2, C, D = "ses_aaaa1111", "ses_bbbb2222", "ses_bbbb3333", "ses_cccc4444", "ses_eeee6666"
X, Y = "ses_dddd5555", "ses_ffff7777"      # live sessions of the two other harnesses
OTHER_HARNESS = {"claude": "codex", "codex": "opencode", "opencode": "claude"}


class Cases:
    harness = "claude"

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        saved = dict(os.environ)
        self.addCleanup(lambda: (os.environ.clear(), os.environ.update(saved)))
        for key in tuple(os.environ):
            if key.startswith(("AGENT_", "HERDR_", "CLAUDE_", "CODEX_", "OPENCODE_", "XDG_", "HARNESS_", "FLEET_")):
                os.environ.pop(key, None)
        for key, value in {"AGENT_PEER_LEDGER_ROOT": "peer-state", "HOME": "home",
                           "XDG_STATE_HOME": "xdg-state", "XDG_CONFIG_HOME": "xdg-config",
                           "XDG_DATA_HOME": "xdg-data", "AGENT_RUNTIME_ROOT": "runtime"}.items():
            os.environ[key] = str(self.root / value)
        self.jobs = self.root / "dispatch" / "jobs.log"
        self.jobs.parent.mkdir()
        self.jobs.write_text("")
        os.environ["AGENT_DISPATCH_JOBS"] = str(self.jobs)
        h = self.harness
        self.sessions = {A: h, B: h, B2: h, C: h, D: h, X: OTHER_HARNESS[h], Y: OTHER_HARNESS[OTHER_HARNESS[h]]}
        self.caller = A
        self.liveness = {}
        self.alias_ready = True
        self.ids = {}
        self.notices = []
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        for obj, name, value in (
                (peer_steward, "_current_session_identity", lambda: (self.caller, self.sessions[self.caller])),
                (peer_steward, "_current_shell_binding", lambda h, s: (None, "")),
                (peer_steward, "_prompt_codex_native_owner", lambda sid: None),
                (peer_steward, "_prompt_codex_owner_conflict", lambda sid: False),
                (peer_steward, "_schedule_message_obligation", lambda *a, **k: None),
                (peer_steward, "_prompt_carrier_note", lambda *a, **k: None),
                (peer_steward, "_record", lambda **k: None),
                (peer_address, "resolve", self._resolve),
                (peer_message, "peer_alias", lambda h, s: "[%s]" % s[4:6] if s and self.alias_ready else "[?]"),
                (peer_message, "deliver_pending_codex", self._queue),
                (peer_obligations, "ensure_normal_runner", lambda *a, **k: True),
                (session_notice, "notify", lambda h, s, **k: self.notices.append((h, s, k))),
                (steward_check, "_session_liveness", self._liveness)):
            stack.enter_context(mock.patch.object(obj, name, value))

    def _liveness(self, harness, sid, *a, **k):
        value = self.liveness.get(sid, "live")
        return value() if callable(value) else value

    def _resolve(self, target, **_kw):
        target = target.rpartition(":")[2]                       # `<harness>:<session>`, as the runner addresses it
        harness = self.sessions.get(target)
        return ({"harness": harness, "session_id": target}, None) if harness else (None, "target-not-found")

    def _queue(self, ref, **_kw):
        with peer_message.pending_lock(ref):
            row = peer_message._read_pending(ref)
            if peer_message._request_withdrawn(row):
                return {"status": "not-required", "reason": "request-withdrawn"}
            peer_message._save_pending(dict(row, state="queued", receipt="native-queue-accepted"))
        return {"status": "queued", "reason": "native-queue-accepted"}

    # --- fixtures
    def route(self, name, *, closed=True, shape="solo", cycle=None, basis=None, **outcome):
        """A compiled route and, when ``closed``, its closure on a PASS.

        Tests name routes ``rt-<name>``; the real id is the hash form ``correct``'s route check needs, and
        ``hand``/``body_of`` translate between the two."""
        doc = dict(_template(self.root, shape), artifact_root=str(self.root / "artifacts"), work_request={
            "text": "의도: 로그인 오류 고치기\n\n- 사용자 원문: \"로그인이 안 돼요\"\n본문 " + name, "owner_harness": None})
        if cycle:
            doc["parent_cycle_id"] = cycle
        if basis == "absent":
            doc.pop("validation_basis", None)
        elif basis is not None:
            doc["validation_basis"] = dict(doc["validation_basis"], basis_version=basis)
        doc["route_hash"] = route_hash(doc)
        doc["route_id"] = route_id_from_hash(doc["route_hash"])
        self.ids["rt-" + name] = doc["route_id"]
        path = self.root / "routes" / ("rt-%s.json" % name)
        path.parent.mkdir(exist_ok=True)
        path.write_text(json.dumps(doc))
        if closed:
            path.with_name(path.stem + ".outcome.json").write_text(json.dumps(
                {"route_id": doc["route_id"], "route_hash": doc["route_hash"], "terminal_gate_proven": True, **outcome}))
        return doc, path

    def row(self, attempt, route, *, status="done", parent=A, depth="1", worker="owner", node="one-shot",
            doc=None, **extra):
        h = self.sessions[parent]
        rid = doc["route_id"] if doc else self.ids.get(route, route)
        meta = {"dispatch_depth": depth, "worker_type": worker, "attempt_id": attempt,
                "parent_sid": parent, "parent_harness": h, "harness": self.harness,
                "parent_completion_delivery": parent_completion(h)["carrier"],
                "route_id": rid, "route_hash": doc["route_hash"] if doc else "sha256:" + route, "route_node": node,
                "attempt_schema_version": "2", "failure_class": "pass", **extra}
        if doc is not None:
            meta["route_file"] = str(self.root / "routes" / (route + ".json"))
        with self.jobs.open("a") as handle:
            handle.write("now\t%s\t0\tjob\tlog\t%s\n" % (status, ",".join("%s=%s" % kv for kv in meta.items())))
        return meta

    def resting(self, name, **row):
        doc, _path = self.route(name)
        return self.row("att-" + name, "rt-" + name, doc=doc, **row)

    def named(self, text):
        for name, rid in self.ids.items():
            text = text.replace(rid, name)
        return text

    def hand(self, target, *routes, who=A, text="이 흐름을 맡아 주세요", cancel=False):
        self.caller = who
        args = argparse.Namespace(target=target, text=text, body_file=None, body_stdin=False, title=None, rev=None,
                                  cancel=cancel, reason=None, route=[self.ids.get(r, r) for r in routes] or None)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = peer_steward.cmd_request(args)
        return rc, self.named(out.getvalue().strip())

    def refused(self, word, route, hint=None):
        return "request=- delivery=refused reason=%s route=%s%s" % (word, route, (" " + hint) if hint else "")

    def receipt(self, attempt, success=False):
        child = dict(attempt_id=attempt, status="done", readiness="ready", harness=self.harness,
                     required_action="advance-completed" if success else "inspect-done-failure",
                     reason="completed" if success else "terminal-failure-or-unclosed")
        return dict(schema_version=2, state="ready" if success else "delivered", parent_attempt_id="att-parent",
                    job_registry=str(self.jobs), children=[child],
                    **({"delivery_classification": "success"} if success else {}))

    def intent(self, attempt, success=False):
        """The row columns of a completion the runtime intends to publish for ``attempt``."""
        return {"delivery_intent": "1", "delivery_id": "delivery-" + attempt, "delivery_row_revision": "original",
                "delivery_receipt_digest": pending._canonical_receipt_digest(self.receipt(attempt, success))}

    def holder(self, meta):
        return handover.effective_parent(meta, self.jobs)

    def ledger_rows(self, sid):
        seat = handover._assignment_seat(self.sessions[sid], sid)
        raw = st.read_bytes(st._ledger_path(seat)) or b""
        return [json.loads(line) for line in raw.splitlines() if line.strip()]

    def body_of(self, request_id):
        ref = pr.load(request_id)["revisions"][0]["transfer_ref"]
        return self.named(peer_message.read_peer_payload(ref)["body"])

    def nothing_written(self):
        sessions = st.state_root() / "sessions"
        self.assertEqual(sorted(sessions.glob("*.jsonl")) if sessions.exists() else [], [])
        self.assertEqual(pr.session_requests(self.harness, A)["out"], [])

    def completion(self, meta, success=False):
        """The completion record the runtime publishes for ``meta`` (its exact identity and receipt)."""
        import dispatch_completion_join as join
        receipt = self.receipt(meta["attempt_id"], success)
        route, node, parent = join.pending_record_identity(meta, self.jobs)
        return pending.create(root=self.jobs.parent, recipient_kind=meta["parent_completion_delivery"],
                              recipient_key=meta["parent_sid"], delivery_id="delivery-" + meta["attempt_id"],
                              session_generation="", session_generation_supported="0", attempt_ids=[meta["attempt_id"]],
                              parent_attempt_id=parent, route_id=route, route_node=node,
                              receipt=receipt, receipt_digest=pending._canonical_receipt_digest(receipt),
                              row_revisions={meta["attempt_id"]: "original"})

    def finish(self, attempt, status="done", failure=None):
        """The registry row's own terminal edge, in place (one row per attempt, as the delivery reader needs)."""
        lines = self.jobs.read_text().splitlines()
        self.jobs.write_text("".join((line.replace("\trunning\t", f"\t{status}\t", 1).replace(
            "failure_class=pass", "failure_class=" + (failure or "pass"))
                                      if ",attempt_id=%s," % attempt in line else line) + "\n" for line in lines))

    def team(self, name, *, stage="running", parent=A, cycle=None, **owner):
        """A team route as the runtime registers it: its depth-1 owner and the stage below it."""
        doc, path = self.route(name, closed=False, shape="team", cycle=cycle)
        attempt = "att-" + name
        meta = self.row(attempt, "rt-" + name, doc=doc, parent=parent, node="", registered_worker="1",
                        owner_route_id=doc["route_id"], owner_route_hash=doc["route_hash"], owner_route_file=str(path),
                        **{"status": "running", **self.intent(attempt, True), **owner})
        self.row(attempt + "-execute", "rt-" + name, doc=doc, parent=parent, depth="2", worker="stage", node="execute",
                 status=stage, parent_attempt_id=attempt, parent_completion_delivery="parent-runtime-supervised",
                 registered_worker="1", transport="headless", execution_surface="registered-headless",
                 fallback_hop="same-harness-headless", launch_started="1", launch_outcome="reaped-before-publish")
        return meta

    def ends(self, meta, failure=None):
        """The attempt ends and the runtime publishes its completion."""
        self.finish(meta["attempt_id"], failure=failure)
        self.completion(meta, success=failure is None)

    @contextlib.contextmanager
    def held_by_another(self, refused=True):
        """The body is refused as the work of another session's route (or, not ``refused``, simply runs)."""
        if not refused:
            yield
            return
        with self.assertRaises(ValueError) as caught:
            yield
        self.assertEqual(caught.exception.reason, "work-parent-recovery-required")

    @contextlib.contextmanager
    def acting(self, sid):
        """The environment a command of ``sid``'s own window has: its harness's session variable, nobody else's."""
        import session_route_resume
        with mock.patch.dict(os.environ, session_route_resume.child_env(self.sessions[sid], sid), clear=True):
            yield

    def command(self, sid, *argv):
        """`capability-route.py <argv>` as ``sid`` runs it: its exit code (or error) and its JSON line."""
        out = io.StringIO()
        with self.acting(sid), mock.patch.object(sys, "argv", ["capability-route.py", *map(str, argv)]), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            try:
                code = capability_route.main()
            except (Exception, SystemExit) as exc:  # noqa: BLE001 - the refusal is what a test reads
                code = exc
        lines = [line for line in out.getvalue().splitlines() if line.startswith("{")]
        return code, json.loads(lines[-1]) if lines else {}

    def started(self, sid, doc, path):
        """`start` of one route by ``sid``, launching nothing for real."""
        import subprocess
        import work_start
        with self.acting(sid), contextlib.redirect_stderr(io.StringIO()):
            return work_start.start_work(doc, path, self.jobs, sleep=lambda _s: None,
                                         run=lambda argv, **_k: subprocess.CompletedProcess(argv, 1, "", ""))

    def place(self, name):
        """The route's file and rows where the commands expect them: under its artifact root, in its worktree."""
        old = self.root / "routes" / ("rt-%s.json" % name)
        doc = json.loads(old.read_text())
        path = self.root / "artifacts" / ".runtime" / "routes" / (doc["route_id"] + ".json")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(old.read_text())
        self.jobs.write_text(self.jobs.read_text().replace(str(old), str(path)).replace("\tjob\t", "\t%s\t" % doc["cwd"]))
        return doc, path

    def only_holder_acts(self, meta, holder, *others):
        """`start`, `correct` and `close` as the commands run them: anyone but the holder is told who holds the
        route and changes nothing. The holder's own `close` has its own test; here it is only not refused."""
        import route_parent_close
        import work_start
        path = Path(meta.get("owner_route_file") or meta["route_file"])
        doc, before = json.loads(path.read_text()), self.jobs.read_bytes()
        message = self.root / "message.md"
        message.write_text("one more thing")
        for sid in others:
            answers = {"start": self.command(sid, "start", "--route", path, "--jobs", self.jobs),
                       "correct": self.command(sid, "correct", "--attempt-id", meta["attempt_id"], "--message-file", message,
                                               "--jobs", self.jobs),
                       "close": self.command(sid, "close", "--route", path)}
            for act, (code, answer) in answers.items():
                with self.subTest(by=sid, act=act):
                    self.assertEqual((code, answer.get("reason"), answer.get("holder")), (
                        0 if act == "start" else 69, "work-parent-recovery-required", self.sessions[holder] + ":" + holder),
                        answer)
        self.assertEqual(self.jobs.read_bytes(), before)
        for worker in (meta["attempt_id"], meta["attempt_id"] + "-execute"):
            if "attempt_id=%s," % worker in self.jobs.read_text():
                with self.acting(others[0]), mock.patch.dict(os.environ, {"AGENT_DISPATCH_ATTEMPT_ID": worker}):
                    self.assertIsNone(work_start.handed_route_refusal(doc["route_id"], self.jobs),
                                      "the route's own owner and stages keep the sender's id in their environment")
        with self.acting(holder):
            self.assertIsNone(work_start.handed_route_refusal(doc["route_id"], self.jobs))
            work_start.require_route_parent(meta, self.jobs, meta["attempt_id"])
            route_parent_close._require_stopper(route_parent_close._rows(self.jobs), meta["attempt_id"], self.jobs)

    def sweep(self, sid, *, later=0, observer=None):
        """One delivery pass of ``sid``, ``later`` seconds from now: what it is given."""
        with mock.patch("dispatch_notice_state.keep_claim", return_value=True):
            claimed, _count = sweep_module.sweep_deliver(
                self.jobs.parent, parent_completion(self.sessions[sid])["carrier"], sid, receipt_observer=observer,
                now_ns=time.monotonic_ns() + int(later * 1e9))
        return sorted(a for record in claimed for a in record["attempt_ids"])

    def opencode(self, sid, messages):
        """The plugin's own ``deliver`` command, with the session's native messages on stdin."""
        out = io.StringIO()
        with mock.patch("dispatch_notice_state.keep_claim", return_value=True), contextlib.redirect_stdout(out), \
                mock.patch.object(sys, "stdin", io.StringIO(json.dumps({"messages": messages}))):
            sweep_module.main(["deliver", "--recipient-kind", "opencode-turn", "--session", sid])
        return json.loads(out.getvalue())

    def transcript(self, sid):
        from claude_project_dir import encode_project_dir
        return Path(os.environ["HOME"]) / ".claude" / "projects" / encode_project_dir(str(self.root)) / (sid + ".jsonl")

    def wake(self, *metas, shown=True):
        """A's carrier takes these completions and sends them; their ACK is owed to A's native record, which holds
        them only when ``shown``. Nothing here acknowledges."""
        import dispatch_recipient_receipt as receipts
        self.native, root = [], self.jobs.parent
        ids = sorted("delivery-" + meta["attempt_id"] for meta in metas)
        if self.harness == "opencode":
            sent = self.opencode(A, [])
            self.assertEqual(sorted(record["delivery_id"] for record in sent["records"]), ids)
            if shown:
                self.native = [{"info": {"sessionID": A, "role": "user"}, "parts": [{"type": "text", "text": sent["text"]}]}]
            return
        taken = pending.claim_ready_batch(root, A, ids[0], claim_owner="carrier", lease_seconds=30.0, jobs=self.jobs)
        self.assertEqual(sorted(record["delivery_id"] for record in taken), ids)
        for record in taken:
            pending.mark_sent_ambiguous(root, A, record["delivery_id"], claim_owner="carrier")
        if not shown:
            return
        if self.harness == "claude":
            self.shown_to(A, *taken)
        else:
            self.native = [(record["delivery_id"], receipts.binding_digest(record, A)) for record in taken]

    def shown_to(self, sid, *records):
        """The Claude transcript event a wake leaves in ``sid``'s conversation (the records are stored under A)."""
        from dispatch_recipient_receipt import receipt_marker
        event = {"type": "user", "sessionId": sid, "promptSource": "system", "turnOrigin": "task_notification",
                 "origin": {"kind": "task-notification", "producer": "session-task"},
                 "message": {"content": "<task-notification><summary>Stop hook feedback</summary>%s</task-notification>"
                             % "\n".join(receipt_marker(record, A) for record in records)}}
        reply = {"type": "assistant", "sessionId": sid, "message": {"id": "msg-1", "content": [{"type": "text", "text": "ok"}]}}
        self.transcript(sid).parent.mkdir(parents=True, exist_ok=True)
        self.transcript(sid).write_text(json.dumps(event) + "\n" + json.dumps(reply) + "\n")

    def boundary(self, sid, *, later=0):
        """``sid``'s next hook or idle call, reading its own native record as that harness does."""
        if self.harness == "opencode" and sid == A:
            return sorted(record["delivery_id"].removeprefix("delivery-") for record in self.opencode(A, self.native)["records"])
        observer = None
        if self.harness == "claude":
            observer = sweep_module.claude_receipt_observer({"transcript_path": str(self.transcript(sid))}, sid)
        elif self.harness == "codex" and sid == A:
            observer = lambda *_a: {"harness": "codex", "session_id": A, "source": "codex-native-queue",  # noqa: E731
                                    "bindings": self.native}
        return self.sweep(sid, later=later, observer=observer)

    def state(self, meta):
        return pending.read(self.jobs.parent, A, "delivery-" + meta["attempt_id"])["state"]

    def carried(self, name, shape, **extra):
        """A finished solo or team route whose completion is published for A."""
        extra["parent_cwd"] = str(self.root / "worktree")     # not the folder the session started in
        if shape == "team":
            meta = self.team(name, **extra)
            self.ends(meta)
        else:
            attempt = "att-" + name
            meta = self.resting(name, registered_worker="1", **self.intent(attempt, True), **extra)
            self.completion(meta, success=True)
        return meta

    def running(self, name, **row):
        doc, _path = self.route(name, closed=False)
        return self.row("att-" + name, "rt-" + name, doc=doc, status="running", **row)

    def maintenance(self, *, history_due=False):
        store = peer_obligations.ObligationStore(self.jobs.parent)
        store.root.mkdir(parents=True, exist_ok=True)
        for duty in ("peer-history", "lineage-rows", "peer-index", "reconcile", "retire", "inbox-prefill", "retention"):
            last_pass = 0 if history_due and duty == "peer-history" else time.time_ns()
            peer_obligations.write_runner_duty_state(self.jobs.parent, duty, {"last_pass_ns": last_pass})
        with mock.patch.object(peer_steward, "_publish_lineage_rows_duty"):
            peer_steward._runner_maintenance_pass(store)

    def test_stage_leg_is_eligible_for_seat_handover(self):
        # A stage unit's leg is a depth-1 route-bound row like any other: when
        # the seat moves mid-route the successor must inherit its wake.
        meta = {"dispatch_depth": "1", "worker_type": "stage", "parent_sid": A,
                "attempt_id": "att-stage-leg", "route_id": "rt-stage-leg",
                "route_hash": "sha256:stage-leg", "route_node": "execute"}
        self.assertTrue(handover.eligible_row(meta), meta)
        self.assertIn("stage", handover.WORKER_TYPES)

    # --- the hand-off
    def test_a_route_moves_in_any_state_and_its_completion_goes_once_to_the_receiver(self):
        """Running, waiting for its closure, passed, failed or blocked: the same hand-off, and from then on the
        completion, `correct`'s next turn and `close` are the receiver's alone."""
        cases = {"running": dict(status="running"), "settling": dict(closed=False), "passed": {},
                 "failed": dict(failure_class="fail"), "blocked": dict(failure_class="blocked"),
                 "failed-open": dict(failure_class="fail", closed=False),
                 "blocked-open": dict(failure_class="blocked", closed=False)}
        for name, case in cases.items():
            with self.subTest(state=name):
                case = dict(case)
                doc, path = self.route(name, closed=case.pop("closed", name != "running"))
                meta = self.row("att-" + name, "rt-" + name, doc=doc, **case)
                if name != "running":
                    self.completion(meta)          # published for the sender, not taken yet
                rc, out = self.hand(B, "rt-" + name)
                self.assertEqual(rc, 0, out)
                self.assertNotIn("delivery=reserved", out)
                self.assertEqual(self.holder(meta), B)
                if name == "running":
                    self.finish(meta["attempt_id"])
                    self.completion(meta)
                self.assertEqual((self.sweep(A), self.sweep(B), self.sweep(B), self.sweep(A)),
                                 ([], [meta["attempt_id"]], [], []))
                self.only_holder_acts(meta, B, A)

    def test_a_team_route_moves_whole_at_any_point_and_its_work_goes_on(self):
        """A stage runs, the owner rests between stages, or the owner ended with its completion not yet taken:
        the hand-off is one binding of the owner. No row changes, the stage stays its owner's, and the
        completion or the BLOCKED notice reaches the receiver once."""
        import dispatch_completion_join as join
        import work_start
        for stage in ("running", "done"):
            for failure in (None, "blocked", "fail"):
                for ended_first in (False, True):
                    name = "%s-%s-%s" % (stage, failure, ended_first)
                    with self.subTest(case=name):
                        meta = self.team(name, stage=stage)
                        attempt = meta["attempt_id"]
                        if ended_first:
                            self.ends(meta, failure)
                        registry = self.jobs.read_bytes()
                        worker = join.exact_attempt_row(self.jobs, attempt + "-execute").metadata
                        rc, out = self.hand(B, "rt-" + name)
                        self.assertEqual(rc, 0, out)
                        self.assertEqual(self.jobs.read_bytes(), registry)
                        self.assertEqual([b["attempt"] for b in self.ledger_rows(B)[-1]["bindings"]], [attempt])
                        self.assertEqual((worker["parent_attempt_id"], self.holder(worker)), (attempt, A),
                                         "the stage's registered identity is what its owner joins it by")
                        self.assertEqual(self.holder(meta), B)
                        doc = json.loads((self.root / "routes" / ("rt-%s.json" % name)).read_text())
                        if not ended_first:
                            rows = work_start._rows(self.jobs)
                            with mock.patch.object(work_start, "_current_parent_session_id", return_value=A), \
                                    self.held_by_another():
                                work_start._slot(doc, "owner", rows, self.jobs)      # `start` of a running route
                            with mock.patch.object(work_start, "_current_parent_session_id", return_value=B):
                                self.assertEqual(work_start._slot(doc, "owner", rows, self.jobs), attempt)
                        self.only_holder_acts(meta, B, A)
                        if not ended_first:
                            self.ends(meta, failure)
                        self.assertEqual((self.sweep(A), self.sweep(B), self.sweep(B), self.sweep(A)),
                                         ([], [attempt], [], []))

    def test_a_replaced_owners_completion_goes_to_the_receiver_whoever_registered_it(self):
        """The owner dies and its replacement starts around the hand-off: registered by the sender just before,
        or by the receiver after, it is the same job and its completion is the receiver's."""
        for name, parent, before in (("early", A, True), ("late", B, False)):
            with self.subTest(replacement=name):
                meta = self.team(name)
                doc = json.loads((self.root / "routes" / ("rt-%s.json" % name)).read_text())

                def replace():
                    attempt = "att-%s-next" % name
                    return self.row(attempt, "rt-" + name, doc=doc, parent=parent, node="", status="running",
                                    registered_worker="1", launch_started="1",
                                    replacement_original_attempt_id=meta["attempt_id"],
                                    **self.intent(attempt, True))
                self.finish(meta["attempt_id"], failure="runtime")
                following = replace() if before else None
                self.assertEqual(self.hand(B, "rt-" + name)[0], 0)
                following = following or replace()
                self.assertEqual(self.holder(following), B)
                self.ends(following)
                self.assertEqual((self.sweep(A), self.sweep(B), self.sweep(B)), ([], [following["attempt_id"]], []))

    def test_routes_of_shared_cycles_split_over_sessions_each_reach_their_own_holder_once(self):
        """Six routes of two parent cycles in three sessions, as asked for on 12-22: a batch is what one session
        holds of a cycle now. It waits for its own members only and arrives once, together."""
        one, two = "cyc_" + "1" * 32, "cyc_" + "2" * 32
        routes = {name: self.team(name, cycle=cycle) for name, cycle in (
            ("a1", one), ("a2", one), ("b1", one), ("c1", two), ("c2", two), ("d1", two))}
        att = lambda *names: sorted("att-" + name for name in names)  # noqa: E731
        self.assertEqual(self.hand(B, "rt-b1")[0], 0)
        self.assertEqual(self.hand(C, "rt-c1", "rt-c2")[0], 0)
        self.assertEqual(self.hand(D, "rt-d1")[0], 0)
        everyone = lambda: tuple(self.sweep(sid) for sid in (A, B, C, D))  # noqa: E731
        for name in ("a1", "b1", "c1"):
            self.ends(routes[name])
        self.assertEqual(everyone(), ([], att("b1"), [], []), "a1 waits for a2, c1 for c2; b1 for nobody")
        self.ends(routes["c2"])
        self.assertEqual(everyone(), ([], [], att("c1", "c2"), []))
        self.ends(routes["a2"])                              # never handed: it arrives together, as before
        self.assertEqual(everyone(), (att("a1", "a2"), [], [], []))
        self.ends(routes["d1"], "blocked")
        self.assertEqual(everyone(), ([], [], [], att("d1")))
        self.assertEqual(everyone(), ([], [], [], []))

    def test_a_batch_waits_while_its_lineage_cannot_be_read(self):
        cycle = "cyc_" + "3" * 32
        first, second = self.team("u1", cycle=cycle), self.team("u2", cycle=cycle)
        self.ends(first), self.ends(second)
        import dispatch_notice_state as notices
        record = pending.read(self.jobs.parent, A, first["delivery_id"])
        look = lambda: notices.resolve_delivery_batch(self.jobs, record, recipient_key=A,  # noqa: E731
                                                      delivery_root=self.jobs.parent)
        self.assertEqual((look()["held"], len(look()["delivery_ids"])), (False, 2))
        with mock.patch.object(handover, "_pass_lineage_graph", side_effect=OSError("ledger")):
            self.assertTrue(look()["held"])

    def test_the_frame_pair_moves_together_and_arrives_at_once(self):
        doc, _ = self.route("pair", closed=False, shape="team")
        legs = [self.row("att-pair-" + node, "rt-pair", doc=doc, worker="frame", node=node, status="running",
                         registered_worker="1", **self.intent("att-pair-" + node, True))
                for node in ("frame", "frame-alternative")]
        self.ends(legs[0])
        self.assertEqual(self.hand(B, "rt-pair")[0], 0)
        self.assertEqual([b["node"] for b in self.ledger_rows(B)[0]["bindings"]], ["frame", "frame-alternative"])
        self.assertEqual((self.sweep(A), self.sweep(B)), ([], []), "the ended leg waits for its pair")
        self.ends(legs[1])
        self.assertEqual((self.sweep(A), self.sweep(B), self.sweep(B)),
                         ([], sorted(leg["attempt_id"] for leg in legs), []))

    def test_the_correct_command_takes_a_handed_routes_text_from_its_holder_only(self):
        import dispatch_owner_input
        import work_start
        meta = self.team("text")
        message = self.root / "message.md"
        message.write_text("one more thing")
        sent = []

        def correct(sid):
            out = io.StringIO()
            with mock.patch.object(work_start, "_current_parent_session_id", return_value=sid), \
                    mock.patch.object(dispatch_owner_input, "submit",
                                      side_effect=lambda *a, **k: sent.append(sid) or {"state": "queued"}), \
                    mock.patch.object(sys, "argv", ["capability-route.py", "correct", "--attempt-id", meta["attempt_id"],
                                                    "--message-file", str(message), "--jobs", str(self.jobs)]), \
                    contextlib.redirect_stdout(out):
                code = capability_route.main()
            return code, json.loads(out.getvalue().splitlines()[0])
        self.assertEqual((correct(A)[0], correct(C)[0]), (0, 0), "an unhanded route still takes a relayed text")
        self.assertEqual(self.hand(B, "rt-text")[0], 0)
        code, refusal = correct(A)
        self.assertEqual((code, refusal["state"], refusal["reason"], refusal["holder"]),
                         (69, "not-admitted", "work-parent-recovery-required", self.harness + ":" + B))
        self.assertEqual(correct(B)[0], 0)
        self.assertEqual(sent, [A, C, B])

    def test_a_letter_to_a_handed_routes_owner_is_taken_from_its_holder_only(self):
        """`prompt` to the running owner's session asks the same judgment `correct` does, and keeps nothing it refuses."""
        import dispatch_owner_input
        from dispatch_contract import hold_supervisor_lease, supervisor_lease_path
        lease = supervisor_lease_path(self.jobs, "att-letter")
        meta = self.team("letter", launch_claimed="1", launch_started="1", transport="headless",
                         execution_surface="registered-headless", fallback_hop="same-harness-headless",
                         completion_delivery="app-server-supervised" if self.harness == "codex" else
                                             "session-resume-supervised",
                         supervisor_lease="flock-v1", supervisor_lease_nonce="d" * 64, supervisor_lease_file=str(lease))
        owner = "ses_owner999"
        self.sessions[owner] = self.harness

        def prompt(sid):
            self.caller, out, err = sid, io.StringIO(), io.StringIO()
            with self.acting(sid), contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                code = peer_steward.main(["prompt", self.harness + ":" + owner, "one more thing from " + sid])
            return code, out.getvalue().strip(), err.getvalue().strip()

        def kept():
            value = dispatch_owner_input.correction_receipt(dispatch_owner_input._path(self.jobs, meta["attempt_id"]))
            return [item["text"].split("\n")[0] for item in value["requests"]]
        with hold_supervisor_lease(self.jobs, meta["attempt_id"], lease):
            dispatch_owner_input.OwnerInput(self.jobs, meta["attempt_id"], owner, self.harness + "-next-turn", lambda _e: None)
            self.assertEqual((prompt(A)[0], prompt(C)[0]), (0, 0), "an unhanded route takes a relayed text")
            self.assertEqual(self.hand(B, "rt-letter")[0], 0)
            waiting = sorted(peer_message._pending_dir().glob("*.json"))
            for sid in (A, C):
                code, line, said = prompt(sid)
                self.assertEqual(code, 5, line)
                self.assertRegex(line, "^prompted=false .*reason=work-parent-recovery-required holder=%s:%s$" % (
                    self.harness, B))
                self.assertIn("not sent, and nothing is kept", said)
                self.assertIn("Its work belongs to %s:%s" % (self.harness, B), said)
            self.assertEqual(prompt(B)[0], 0)
            self.assertEqual(kept(), ["one more thing from " + sid for sid in (A, C, B)])
            self.assertEqual(sorted(peer_message._pending_dir().glob("*.json")), waiting, "no letter lies there for good")

    def test_a_unit_routes_leg_moves_like_any_other_job(self):
        doc, _ = self.route("unit")
        meta = self.row("att-unit", "rt-unit", doc=doc, worker="support", node="unit", capability="unit")
        self.completion(meta)
        self.assertEqual(self.hand(B, "rt-unit")[0], 0)
        self.assertEqual((self.sweep(A), self.sweep(B), self.sweep(B)), ([], ["att-unit"], []))
        self.only_holder_acts(meta, B, A)

    def test_only_the_receiver_closes_a_handed_route(self):
        """The `close` command itself, whatever became of the owner: the sender is refused before anything is
        stopped or written, the receiver closes. A route nobody handed on is still anyone's to close once ended."""
        # A running owner's row as the launcher writes it: closing one checks that it is this route's.
        ended = dict(launch_started="1", launch_outcome="reaped-before-publish", unit="_kernel/owner", transport="headless",
                     execution_surface="registered-headless", fallback_hop="same-harness-headless", intensity="standard",
                     capability="autopilot-code", capability_mode="dev",
                     artifact_root=self.root / "artifacts", owner="autopilot-code", assigned_contract="autopilot-code")
        turn = itertools.count()
        for shape in ("solo", "team"):
            for owner in ("running", None, "fail", "blocked"):
                with self.subTest(shape=shape, owner=owner or "passed"):
                    name = "close-%s-%s" % (shape, owner)
                    if shape == "team":
                        meta = self.team(name, stage="done", **ended)
                    else:
                        meta = self.running(name, registered_worker="1", **self.intent("att-" + name, True), **ended)
                    if owner != "running":
                        self.ends(meta, owner)
                    doc, path = self.place(name)
                    outcome = path.with_name(path.stem + ".outcome.json")
                    # Each receiving harness at least twice over the eight; the last two come back to the sender.
                    to = (B, X, Y)[next(turn) % 3]
                    self.assertEqual(self.hand(to, "rt-" + name)[0], 0)
                    old, holder = A, to
                    if owner == "blocked":
                        self.assertEqual(self.hand(A, "rt-" + name, who=to)[0], 0)
                        old, holder = to, A
                    before = self.jobs.read_bytes()
                    code, answer = self.command(old, "close", "--route", path, "--summary", "old session")
                    self.assertEqual((code, answer.get("holder")), (69, self.sessions[holder] + ":" + holder), answer)
                    self.assertEqual((outcome.exists(), self.jobs.read_bytes()), (False, before))
                    code, answer = self.command(holder, "close", "--route", path, "--summary", "receiver")
                    self.assertIsNone(code, answer)
                    self.assertTrue(outcome.exists() or answer.get("state") in {"cancelled", "termination-pending"}, answer)
        meta = self.team("free", stage="done", **ended)
        self.ends(meta, "blocked")
        _doc, path = self.place("free")
        self.assertIsNone(self.command(C, "close", "--route", path, "--summary", "someone else")[0])
        self.assertTrue(path.with_name(path.stem + ".outcome.json").exists())

    def test_a_refused_close_leaves_the_handed_frame_legs_running(self):
        doc, _ = self.route("legs", closed=False, shape="team")
        for node in ("frame", "frame-alternative"):
            self.row("att-legs-" + node, "rt-legs", doc=doc, worker="frame", node=node, status="running",
                     registered_worker="1", launch_started="1", launch_outcome="reaped-before-publish")
        doc, path = self.place("legs")
        self.assertEqual(self.hand(B, "rt-legs")[0], 0)
        before = self.jobs.read_bytes()
        for flags in ((), ("--stop-resources",)):
            self.assertEqual(self.command(A, "close", "--route", path, *flags)[0], 69)
            self.assertEqual(self.command(A, "close", "--route", "att-legs-frame", *flags)[0], 69)
        self.assertEqual(self.jobs.read_bytes(), before)

    def test_the_sender_starts_nothing_from_a_finished_handed_leg(self):
        """An approved plan goes on to its next leg from the finished one: only for the session that holds it."""
        import work_start
        doc, path = self.route("leg", shape="team")
        self.row("att-leg", "rt-leg", doc=doc, node="")
        self.assertEqual(self.hand(B, "rt-leg")[0], 0)
        following = []
        with mock.patch.object(work_start, "_advance", side_effect=lambda _r, _p, _j, result, **_k: {
                **result, "state": "completed", "next_leg": {"index": 1}}), \
                mock.patch.object(work_start, "_advance_plan", side_effect=lambda _r, _j, result, **_k: following.append(1) or result):
            self.assertEqual(self.started(A, doc, path)["reason"], "work-parent-recovery-required")
            self.assertEqual(following, [])
            self.started(B, doc, path)
        self.assertEqual(following, [1])

    def test_a_usage_limit_resume_acts_for_whoever_holds_the_route_when_it_fires(self):
        """The timer was armed by the sender and carries its environment. After the hand-off it starts the route as
        the receiver and tells the receiver once, also when the receiver's own `start` met the armed timer."""
        import capacity_auto_resume as resume
        import subprocess
        from harness_capabilities import CARRIER_ENV
        from session_identity import identity, session_env
        from session_route_resume import child_env
        name, kind = session_env()[self.harness][0], parent_completion(self.harness)["carrier"]
        cases = {"moved": (B,), "abroad": (X,), "far": (Y,), "back": (X, A), "kept": (), "unread": (B,)}
        for case, route in cases.items():
            holder, readable = route[-1] if route and case != "unread" else A, case != "unread"
            with self.subTest(case=case):
                doc, path = self.route(case, closed=False, shape="team")
                for node in ("frame", "frame-alternative"):
                    self.row("att-%s-%s" % (case, node), "rt-" + case, doc=doc, worker="frame", node=node)
                at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + 1))
                pause = {"route_id": doc["route_id"], "state": "waiting-capacity", "reason": "owner-capacity-wait",
                         "required_action": "resume-after-capacity", "retry_at": at, "harness": self.harness}
                spawned, fired = [], []
                env = {**os.environ, name: A, CARRIER_ENV: "%s:%s" % (kind, A)}
                armed = resume.arm(pause, path, self.jobs, environ=env,
                                   spawn=lambda *_a, **kw: spawned.append(kw["env"]) or mock.Mock(pid=1))
                for who, to in zip((A, *route), route):
                    self.assertEqual(self.hand(to, "rt-" + case, who=who)[0], 0)
                    again = resume.arm(pause, path, self.jobs, environ=child_env(self.sessions[to], to, env), spawn=self.fail)
                    self.assertEqual(again["state"], "already-armed")

                def call(argv, *, env=None, **_kw):
                    fired.append(dict(os.environ) if env is None else env)
                    return subprocess.CompletedProcess(argv, 0, json.dumps({"state": "running", "owner_attempt_id": "att-next"}), "")
                self.notices.clear()
                broken = contextlib.nullcontext() if readable else mock.patch.object(
                    handover, "_pass_lineage_graph", side_effect=OSError("ledger"))
                with mock.patch.dict(os.environ, spawned[0], clear=True), broken:
                    resume.run(Path(armed["record"]), sleep=lambda _s: None, call=call, cleared=lambda _r: False,
                               follow=lambda _p: None, now=lambda: time.time() + 3600)
                caller = identity(fired[0])
                self.assertEqual((len(fired), caller.harness, caller.session_id), (1, self.sessions[holder], holder))
                self.assertEqual(fired[0][CARRIER_ENV], "%s:%s" % (
                    parent_completion(self.sessions[holder])["carrier"], holder), "its completion carrier names it too")
                self.assertEqual([notice[:2] for notice in self.notices], [(self.sessions[holder], holder)])

    def test_a_reopened_window_starts_again_the_routes_it_holds_once(self):
        """The takeover a reopened window runs (``session_route_resume.run``): the sender's leaves out what it handed
        on, the receiver's has it though it never started it, on any harness, and a later opening of either is the same."""
        import session_route_resume as reopened
        paths = {}
        for name in ("stays", "goes", "abroad", "far", "back", "ended"):
            meta = self.team(name)
            paths[name] = meta["owner_route_file"]
        for name, route in {"goes": (B,), "abroad": (X,), "far": (Y,), "back": (X, A), "ended": (B,)}.items():
            for who, to in zip((A, *route), route):
                self.assertEqual(self.hand(to, "rt-" + name, who=who)[0], 0)
        self.finish("att-ended")
        started = []
        with mock.patch.object(reopened, "_start_one", side_effect=lambda path, env: started.append((path, identity(env))) or {
                "route_file": path, "state": "started"}):
            for sid, names in ((A, ["stays", "back"]), (B, ["goes"]), (X, ["abroad"]), (Y, ["far"]), (C, [])):
                with self.subTest(window=self.sessions[sid]):
                    started.clear()
                    for _again in range(2):                             # the same opening runs it once
                        reopened.run(self.sessions[sid], sid, parent_pid=os.getpid())
                    self.assertEqual([path for path, _who in started], [paths[name] for name in names])
                    self.assertEqual({(who.harness, who.session_id) for _path, who in started} - {(self.sessions[sid], sid)}, set())
        with mock.patch.object(handover, "handed_route_holders", side_effect=OSError("ledger")):
            self.assertEqual(reopened.open_routes(self.sessions[B], B), [])

    def test_a_question_the_route_waits_on_is_asked_of_the_receiver(self):
        """A human gate a stage raised and a blocked owner: both name the session that holds the route now, so the
        person's answer continues it there."""
        import human_gate_observation as gates
        meta = self.team("asks")
        doc = json.loads((self.root / "routes" / "rt-asks.json").read_text())
        self.jobs.write_text(self.jobs.read_text().replace("now\t", "%d\t" % time.time()))
        journal = self.jobs.parent / "workflow" / doc["route_id"] / "journal.jsonl"
        journal.parent.mkdir(parents=True)
        journal.write_text(json.dumps({"at": "2026-12-22T01:02:03Z", "route_id": doc["route_id"],
                                       "route_hash": doc["route_hash"], "workflow_state": "BLOCKED_HUMAN_GATE",
                                       "evidence": {"gate": "scope-change"}}) + "\n")

        def asked(source):
            with mock.patch.object(gates, "_WAIT_MEMO", type(gates._WAIT_MEMO)()):
                found = gates.read_answer_waits(jobs_paths=[self.jobs], now=time.time() + 5)
            return [(item["owner"]["session_id"], item["owner"]["harness"]) for item in found["items"]
                    if (item["source"], item["route_id"]) == (source, doc["route_id"])]
        self.assertEqual(asked("S2"), [(A, self.harness)])
        self.assertEqual(self.hand(B, "rt-asks")[0], 0)
        self.assertEqual(asked("S2"), [(B, self.harness)])
        journal.unlink()
        self.finish(meta["attempt_id"], failure="blocked,note=dead-worker-blocked")
        self.assertEqual(asked("S3"), [(B, self.harness)])

    def test_another_sessions_ledger_written_during_the_hand_off_refuses_nothing(self):
        """12-22 14:17: a session that starts or folds its ledger while the lineage is read fails that one read.
        It is read again, and one observation judges every route asked for."""
        first, second = self.team("busy1"), self.team("busy2")
        sessions, real, reads = st.state_root() / "sessions", handover._build_lineage_graph_uncached, []
        sessions.mkdir(parents=True, exist_ok=True)

        def another_session_starts(*args, **kwargs):
            reads.append(1)
            if len(reads) in (1, 2, 4):
                (sessions / ("other%d.jsonl" % len(reads))).write_text("")
            return real(*args, **kwargs)
        with mock.patch.object(handover, "_build_lineage_graph_uncached", another_session_starts):
            rc, out = self.hand(B, "rt-busy1", "rt-busy2")
        self.assertEqual(rc, 0, out)
        self.assertGreaterEqual(len(reads), 5)
        self.assertEqual((self.holder(first), self.holder(second)), (B, B))
        with mock.patch.object(handover, "_pass_lineage_graph", side_effect=OSError("lineage-directory-changed")):
            rc, out = self.hand(C, "rt-busy1", who=B)
        self.assertEqual((rc, out), (1, "request=- delivery=refused reason=handover-unrecorded route=rt-busy1 "
                                        "detail=lineage-directory-changed"))

    def test_every_refused_route_says_why_and_nothing_moves(self):
        good = self.team("good")
        self.team("foreign", parent=C)
        self.team("stopped", stage="done", status="done", note="fleet-kill", failure_class="cancelled")
        rc, out = self.hand(B, "rt-foreign", "rt-good", "rt-stopped")
        self.assertEqual((rc, out.splitlines()), (1, [
            self.refused("route-not-held", "rt-foreign", "hint=only the session that holds the route now can hand it over"),
            self.refused("route-closed", "rt-stopped",
                         "hint=this route cannot take a later request; start new work from the receiver")]))
        self.assertEqual(self.holder(good), A)
        self.nothing_written()

    def test_the_stewards_running_route_count_follows_the_holder(self):
        import dispatch_supervision as supervision
        from dispatch_registry_cache import registry_view
        self.running("kept")
        meta = self.running("moved")
        ids = {self.ids["rt-kept"], self.ids["rt-moved"]}

        def seen(sid):
            with mock.patch.object(supervision, "update_attempt_stall_observation", return_value={"state": "active"}):
                running = supervision.running_route_ids(self.jobs, ids, sid)
            return supervision.open_route_count(registry_view(self.jobs), sid), {self.named(route) for route in running}
        self.assertEqual((seen(A), seen(B)), ((2, {"rt-kept", "rt-moved"}), (0, set())))
        self.assertEqual(self.hand(B, "rt-moved")[0], 0)
        self.assertEqual((seen(A), seen(B)), ((1, {"rt-kept"}), (1, {"rt-moved"})))
        self.finish(meta["attempt_id"])
        self.assertEqual((seen(A), seen(B)), ((1, {"rt-kept"}), (0, set())))
        self.team("crew")
        ids.add(self.ids["rt-crew"])
        self.assertEqual((seen(A), seen(B)), ((2, {"rt-kept", "rt-crew"}), (0, set())))
        self.assertEqual(self.hand(B, "rt-crew")[0], 0)
        self.assertEqual((seen(A), seen(B)), ((1, {"rt-kept"}), (1, {"rt-crew"})), "its running stage counts for the receiver")
        with mock.patch.object(handover, "_pass_lineage_graph", side_effect=OSError("ledger")):
            self.assertEqual(seen(B), (None, set()), "an unreadable lineage is not shown as none")

    def test_an_old_reservation_record_is_inert(self):
        """A request an earlier release left waiting (``delivery=reserved``): the runner's pass, the listing and
        the cancel read it as any request that was never sealed, and nothing moves by itself."""
        meta = self.running("old")
        record, _entry = pr.open_request({"harness": self.harness, "session_id": A},
                                         {"harness": self.harness, "session_id": B}, title="old")
        rq = record["id"]
        record["route"] = dict(id=meta["route_id"], route_hash=meta["route_hash"], node="one-shot", body="pass this on",
                               reserved_at=time.time(), others={})
        pr._store(record)
        path = inbox.edge_generation_path(self.jobs.parent)
        inbox._atomic_write_json(path, {"schema": inbox.EDGE_GENERATION_SCHEMA, "generation": 7, "reserved_requests": [rq]})
        self.finish(meta["attempt_id"])
        self.assertEqual(pr.maintain()["pruned"], 0)
        self.maintenance(history_due=True)
        self.assertEqual((self.holder(meta), self.ledger_rows(B), self.notices), (A, [], []))
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            peer_steward.cmd_show(argparse.Namespace(rq=None, all=False, rev=None, report=None))
        self.assertIn(rq + " unconfirmed", out.getvalue())
        self.assertEqual(self.hand(B, "rt-old")[0], 0, "the route moves by a new request")
        self.assertEqual(json.loads(path.read_text()), {"schema": inbox.EDGE_GENERATION_SCHEMA, "generation": 8})
        self.assertEqual(self.hand(rq, cancel=True), (0, f"request={rq} state=cancelled notice=not-needed"))

    def test_a_resting_route_moves_and_everything_else_stays(self):
        h = self.harness
        first, second, other = self.resting("r1"), self.resting("r2"), self.resting("other")
        before = self.jobs.read_bytes()
        rc, out = self.hand(B, "rt-r1", "rt-r2")
        self.assertEqual(rc, 0, out)
        self.assertRegex(out, r"^request=rq-[0-9a-f]{6} delivery=queued-not-delivered to=\[bb\] harness=%s "
                              r"via=\S+ reason=\S+ next=\S+ route=rt-r1 holder=\[bb\] route=rt-r2 holder=\[bb\]$" % h)
        request_id = out.split()[0].split("=")[1]
        self.assertEqual(self.jobs.read_bytes(), before, "registry rows are never rewritten")
        rows = self.ledger_rows(B)
        self.assertEqual([(r["event"], r["source"], r["from"], r["request"]) for r in rows],
                         [("handover", "assign", {"harness": h, "sid": A}, request_id)])
        self.assertEqual(sorted(b["attempt"] for b in rows[0]["bindings"]), ["att-r1", "att-r2"])
        for meta in (first, second):
            self.assertEqual(self.holder(meta), B)
            self.assertIs(route_authority.owns(meta, A, self.jobs), False)
            self.assertIs(route_authority.owns(meta, B, self.jobs), True)
            self.assertTrue(handover.route_assigned(meta, self.jobs))
        self.assertEqual(self.holder(other), A)
        self.assertFalse(handover.route_assigned(other, self.jobs))
        self.assertEqual(handover.session_successor(A, harness=h), ("", ""))
        self.assertEqual([r["id"] for r in pr.session_requests(h, A)["out"]], [request_id])
        self.assertIn("--- handed route (runtime) ---\nroute rt-r1 · autopilot-code · done · stage one-shot\n"
                      "[의도] 로그인 오류 고치기\n사용자 원문: \"로그인이 안 돼요\"\n마지막 완료 요약: 없음\n"
                      "이제 [bb]가 받음: 완료 · 주의 알림 · start/correct/close", self.body_of(request_id))

    def test_a_completion_the_sender_received_is_not_received_again(self):
        """The wake reached the sender and its next tool call is the hand-off, before anything acknowledged it. The
        sender's native record still settles it; without that proof the receiver gets it once after the lease."""
        for shape in ("solo", "team"):
            for shown in (True, False):
                with self.subTest(shape=shape, shown=shown):
                    name = "%s-%s" % (shape, shown)
                    meta = self.carried(name, shape)
                    self.wake(meta, shown=shown)
                    self.assertEqual((self.state(meta), self.hand(B, "rt-" + name)[0]), (
                        "claimed" if self.harness == "opencode" else "sent-ambiguous", 0))
                    self.assertEqual(self.boundary(A), [], "it settles what it received and takes nothing")
                    self.assertEqual(self.state(meta) == "acked", shown)
                    once = [] if shown else [meta["attempt_id"]]
                    self.assertEqual((self.boundary(B, later=3600), self.boundary(B), self.boundary(A)), (once, [], []))
                    pending.ack_received(self.jobs.parent, A, "delivery-" + meta["attempt_id"], acked_by="fixture",
                                         expected_identity=pending.received_ack_identity(pending.read(
                                             self.jobs.parent, A, "delivery-" + meta["attempt_id"]), A,
                                             "delivery-" + meta["attempt_id"]))

    def test_a_batch_the_sender_received_stays_received_when_one_of_it_moves(self):
        cycle = "cyc_" + "4" * 32
        kept, moved = (self.team(name, cycle=cycle, parent_cwd=str(self.root / "worktree")) for name in ("kept", "moved"))
        self.ends(kept), self.ends(moved)
        self.wake(kept, moved)
        self.assertEqual(self.hand(B, "rt-moved")[0], 0)
        self.assertEqual(self.boundary(A), [])
        self.assertEqual((self.state(kept), self.state(moved)), ("acked", "acked"))
        self.assertEqual((self.boundary(B, later=3600), self.sweep(A, later=3600)), ([], []))

    def test_a_route_correct_cannot_read_is_refused_and_a_legacy_one_moves(self):
        newer, _ = self.route("newer", basis=100)          # a basis_version newer than this reader
        self.row("att-newer", "rt-newer", doc=newer)
        self.assertEqual(self.hand(B, "rt-newer")[1], self.refused(
            "route-closed", "rt-newer", "hint=this route cannot take a later request; start new work from the receiver"))
        self.nothing_written()
        legacy, _ = self.route("legacy", basis="absent")    # an older record with no basis at all
        self.row("att-legacy", "rt-legacy", doc=legacy)
        self.assertEqual(self.hand(B, "rt-legacy")[0], 0)

    def test_a_turn_the_sender_starts_after_the_last_look_goes_once_to_the_receiver(self):
        """A known limit, pinned: started in the milliseconds after the last look, the turn's completion goes to
        the current holder once (sender 0, receiver 1, nothing twice)."""
        self.resting("r1")
        doc = json.loads((self.root / "routes" / "rt-r1.json").read_text())
        real, started = handover._append_transition_row, []

        def turn_starts_then_write(seat, row):
            started.append(self.row("att-r1-late", "rt-r1", doc=doc, status="running"))  # A's `correct` lands here
            real(seat, row)
        with mock.patch.object(handover, "_append_transition_row", turn_starts_then_write):
            self.assertEqual(self.hand(B, "rt-r1")[0], 0)
        self.finish("att-r1-late")
        self.completion(started[0])
        self.assertEqual((self.sweep(A), self.sweep(B), self.sweep(B)), ([], ["att-r1-late"], []))

    def test_the_receivers_next_turn_reports_only_to_the_receiver(self):
        import work_start
        h = self.harness
        meta = self.resting("r1")
        self.assertEqual(self.hand(B, "rt-r1")[0], 0)
        for sid, allowed in ((A, False), (B, True)):   # the authority step of `correct --route`
            with self.subTest(correct_by=sid), mock.patch.object(work_start, "_current_parent_session_id", return_value=sid):
                if allowed:
                    work_start.require_route_parent(meta, self.jobs, "att-r1")
                else:
                    with self.assertRaises(Exception):
                        work_start.require_route_parent(meta, self.jobs, "att-r1")
        doc = json.loads((self.root / "routes" / "rt-r1.json").read_text())
        nxt = self.row("att-r1-turn2", "rt-r1", doc=doc, parent=B, status="running")  # the turn B's `correct` starts
        self.assertEqual(self.holder(nxt), B)
        self.finish("att-r1-turn2")
        self.completion(nxt)
        self.assertEqual((self.sweep(A), self.sweep(B), self.sweep(B)), ([], ["att-r1-turn2"], []))
        question = handover.resolve_recipient("attempt-parent", metadata={
            "session_id": B, "harness": h, "attempt_id": "att-r1-turn2"}, jobs=self.jobs)
        self.assertEqual((question.session_id, question.harness), (B, h))

    def test_a_request_kept_for_a_later_turn_moves_with_its_route(self):
        import unit_continue as UC
        meta = self.resting("kept")
        UC.submit(self.jobs, self.ids["rt-kept"], "a later request that waits for a seat")   # its turn has not started
        self.assertEqual(self.hand(B, "rt-kept")[0], 0)
        self.assertEqual(self.holder(meta), B)

    def test_a_route_with_no_later_turn_is_refused(self):
        hint = "hint=this route cannot take a later request; start new work from the receiver"
        cases = {"auto": dict(outcome={"autoclose": True}), "gate": dict(outcome={"terminal_gate_proven": False}),
                 "stopped": dict(outcome={"closed": False}, row={"note": "fleet-kill", "failure_class": "cancelled"}),
                 "stopping": dict(outcome={"closed": False}, row={"status": "running", "parent_close_requested": "1"})}
        for name, case in cases.items():
            doc, _ = self.route(name, **case.get("outcome", {}))
            self.row("att-" + name, "rt-" + name, doc=doc, **case.get("row", {}))
        array, path = self.route("array")
        self.row("att-array", "rt-array", doc=array)
        path.write_text("[]")
        foreign, path = self.route("foreign")
        self.row("att-foreign", "rt-foreign", doc=foreign)
        path.write_text(json.dumps(dict(foreign, work_request={"text": "changed after sealing"})))
        for route in ("rt-auto", "rt-gate", "rt-stopped", "rt-stopping", "rt-array", "rt-foreign"):
            with self.subTest(route=route):
                self.assertEqual(self.hand(B, route), (1, self.refused("route-closed", route, hint)))
        self.nothing_written()

    def test_what_changes_during_the_hand_off_is_read_again_before_the_write(self):
        meta = self.resting("r1")
        doc = json.loads((self.root / "routes" / "rt-r1.json").read_text())
        # The sender starts the next turn between the last look and the write: it moves with its route.
        real, started = handover.binding_mutexes, []

        @contextlib.contextmanager
        def turn_starts(bindings, **kwargs):
            started.append(self.row("att-r1-next", "rt-r1", doc=doc, status="running"))
            with real(bindings, **kwargs):
                yield
        with mock.patch.object(handover, "binding_mutexes", turn_starts):
            self.assertEqual(self.hand(B, "rt-r1")[0], 0)
        self.assertEqual((self.holder(meta), self.holder(started[0])), (B, B))
        before = len(pr.session_requests(self.harness, A)["out"]), len(self.ledger_rows(B))
        # The receiver ends between the first look and the write: the look right before the write refuses.
        self.resting("r2")
        looks = iter(["live", "live"])
        self.liveness[B] = lambda: next(looks, "ended")
        self.assertEqual(self.hand(B, "rt-r2")[1], self.refused(
            "receiver-not-live", "rt-r2", "hint=hand it to a session that is running now"))
        self.assertEqual((len(pr.session_requests(self.harness, A)["out"]), len(self.ledger_rows(B))), before)
        # It ends while the last check is still reading the route's closure: liveness is looked at after that.
        import dispatch_notice_state
        self.resting("r3")
        self.liveness[B] = "live"
        reads, real_closed = [], dispatch_notice_state.closed_outcome

        def closure_read(path, route):
            reads.append(path)
            if len(reads) == 3:            # the check run right before the write
                self.liveness[B] = "ended"
            return real_closed(path, route)
        with mock.patch.object(dispatch_notice_state, "closed_outcome", closure_read):
            self.assertEqual(self.hand(B, "rt-r3")[1].split(" hint=")[0], self.refused("receiver-not-live", "rt-r3"))
        self.assertEqual(len(reads), 3)
        self.assertEqual((len(pr.session_requests(self.harness, A)["out"]), len(self.ledger_rows(B))), before)

    def test_refusals_send_and_record_nothing(self):
        held = self.resting("r1")
        self.resting("x", parent=C)
        other = OTHER_HARNESS[self.harness]
        self.resting("pair", parent_harness=other, harness=other,
                     parent_completion_delivery=parent_completion(other)["carrier"])  # same SID, other harness
        not_held = "hint=only the session that holds the route now can hand it over"
        cases = [((B, "rt-x"), self.refused("route-not-held", "rt-x", not_held)),
                 ((B, "rt-unknown"), self.refused("route-not-held", "rt-unknown", not_held)),
                 ((B, "rt-r1", "rt-x"), self.refused("route-not-held", "rt-x", not_held)),
                 ((B, "rt-pair"), self.refused("route-not-held", "rt-pair", not_held)),
                 ((A, "rt-r1"), "request=- delivery=refused reason=request-to-self")]
        for argv, line in cases:
            with self.subTest(argv=argv):
                self.assertEqual(self.hand(*argv)[1], line)
        for state in ("ended", "unknown"):
            with self.subTest(liveness=state):
                self.liveness[B] = state
                self.assertEqual(self.hand(B, "rt-r1"), (1, self.refused(
                    "receiver-not-live", "rt-r1", "hint=hand it to a session that is running now")))
        self.assertEqual(self.holder(held), A)
        self.nothing_written()

    def test_without_route_the_request_is_unchanged(self):
        self.resting("r1")
        real = peer_message.prepare_peer_message

        def tag_appears_while_sending(*a, **k):   # the receiver's tag exists only once the carrier runs
            self.alias_ready = True
            return real(*a, **k)
        self.alias_ready = False
        with mock.patch.object(peer_message, "prepare_peer_message", tag_appears_while_sending):
            rc, out = self.hand(B)
        self.assertEqual(rc, 0, out)
        self.assertRegex(out, r"^request=rq-[0-9a-f]{6} delivery=queued-not-delivered to=\[bb\] harness=%s "
                              r"via=\S+ reason=\S+ next=\S+$" % self.harness)
        self.assertEqual(self.body_of(out.split()[0].split("=")[1]), "이 흐름을 맡아 주세요")
        sessions = st.state_root() / "sessions"
        self.assertEqual(sorted(sessions.glob("*.jsonl")) if sessions.exists() else [], [])
        rc, out = self.hand(out.split()[0].split("=")[1], "rt-r1")
        self.assertEqual(rc, 1)
        self.assertTrue(out.endswith("reason=route-needs-new-request"), out)

    def test_a_send_that_fails_after_the_move_says_so_and_takes_nothing_back(self):
        h = self.harness
        meta = self.resting("r1")
        with mock.patch.object(handover, "_append_transition_row", side_effect=OSError("disk")):
            self.assertEqual(self.hand(B, "rt-r1"),
                             (1, "request=- delivery=refused reason=handover-unrecorded route=rt-r1 detail=disk"))
        self.assertEqual(self.holder(meta), A)
        self.nothing_written()
        with mock.patch.object(peer_message, "prepare_peer_message", side_effect=OSError("seal")):
            self.assertEqual(self.hand(B, "rt-r1"), (5, "request=- delivery=refused reason=peer-pending-unavailable "
                                                        "route=rt-r1 holder=[bb] note=undelivered"))
        self.assertEqual(self.holder(meta), B, "the route stays with the receiver")
        self.assertEqual(pr.session_requests(h, A)["out"], [])
        self.assertEqual(self.hand(B)[0], 0)  # the text goes again as a plain request
        meta2 = self.resting("r2")
        with mock.patch.object(pr, "confirm", side_effect=ValueError("record")):
            rc, out = self.hand(B, "rt-r2")
        self.assertEqual(rc, 5, out)
        ref = re.search(r" note=queued ref=(\S+)$", out)
        self.assertTrue(ref, out)  # sealed already: it still arrives on its own, nothing to send again
        self.assertTrue(out.split(" note=")[0].endswith(" route=rt-r2 holder=[bb]"), out)
        self.assertIsNotNone(peer_message._read_pending(ref.group(1)))
        self.assertEqual(self.holder(meta2), B)

    # --- back and forth, over /clear, retire and harnesses
    PATHS = {"back": "hand:B hand:A", "away-and-back": "hand:B hand:C hand:B", "twice": "hand:B hand:A hand:B hand:A",
             "clear-between": "hand:B clear:B2 hand:A hand:B2", "clear-after-return": "hand:B hand:A clear:D hand:B",
             "retire-back": "hand:B retire:A hand:C", "return-then-retire": "hand:B hand:A retire:C",
             "all-mixed": "hand:B clear:B2 retire:C hand:A clear:D hand:C hand:D"}

    def _walk(self, steps, metas):
        """Each step from whoever holds the routes then; the rows are the ones the runtime writes for it."""
        now = A
        for step in steps.split():
            act, to = step.split(":")
            to, h = globals()[to], self.sessions[now]
            if act == "hand":
                rc, out = self.hand(to, *[r for r, _meta in metas], who=now)
                self.assertEqual(rc, 0, out)
            elif act == "clear":
                handover._append_transition_row(st._pane_seat_of("w1:p" + now), {
                    "ts": time.time(), "harness": h, "sid": to, "event": "handover", "source": "clear", "from": now,
                    "bindings": [handover.binding_of(self.jobs, meta) for _route, meta in metas]})
            else:
                self.assertTrue(handover.record_retire_handover(now, h, to, self.sessions[to], jobs=self.jobs,
                                                                successor_seat=st._pane_seat_of("w1:p" + to)))
            now = to
            self.assertEqual({self.holder(meta) for _route, meta in metas}, {now}, step)
        return now

    def _walked_routes_report_once_to_their_last_holder(self, steps):
        """A solo and a team route, one of each ending PASS and one BLOCKED."""
        ends = {"solo": None, "solo-blocked": "blocked", "team": None, "team-blocked": "blocked"}
        metas = {name: (self.team if name.startswith("team") else self.running)(name) for name in ends}
        last = self._walk(steps, [("rt-" + name, meta) for name, meta in metas.items()])
        self.assertFalse(handover.lineage_graph().binding_conflicts)
        others = sorted({A, *(globals()[step.split(":")[1]] for step in steps.split())} - {last})
        for name, meta in metas.items():
            if name in ("solo", "team"):
                self.only_holder_acts(meta, last, *others)
            self.assertEqual(handover.record_recipient_binding({"attempt_ids": ["att-" + name]}, A, harness=self.harness,
                                                               jobs=self.jobs), (self.sessions[last], last))
            self.ends(meta, ends[name])
        self.assertEqual({sid: self.sweep(sid) for sid in others}, {sid: [] for sid in others})
        self.assertEqual((self.sweep(last), self.sweep(last)), (sorted("att-" + name for name in ends), []))
        self.assertEqual({sid: self.sweep(sid) for sid in others}, {sid: [] for sid in others})

    def test_a_clock_that_went_backwards_keeps_the_hand_offs_in_order(self):
        meta = self.resting("r1")
        with mock.patch.object(st, "now_epoch", side_effect=[3.0, 2.0, 1.0]):
            for who, to in ((A, B), (B, C), (C, B)):
                self.assertEqual(self.hand(to, "rt-r1", who=who)[0], 0)
        self.assertEqual(self.hand(C, "rt-r1")[1].split(" hint=")[0], self.refused("route-not-held", "rt-r1"))
        self.assertEqual(self.holder(meta), B)

    def test_receiver_clear_and_retire_follow_the_existing_lineage(self):
        h = self.harness
        meta = self.resting("r1")
        self.assertEqual(self.hand(B, "rt-r1")[0], 0)
        handover._append_transition_row(st._pane_seat_of("w1:pB"), {
            "ts": time.time() + 5, "harness": h, "sid": B2, "event": "handover", "source": "clear",
            "from": {"harness": h, "sid": B}, "bindings": []})
        self.assertEqual(self.holder(meta), B2)
        own = self.resting("own", parent=B2)  # a resting route B2 launched itself, for comparison
        handover.record_retire_handover(B2, h, C, h, jobs=self.jobs, successor_seat=st._pane_seat_of("w1:pC"))
        # retire carries unfinished work only: a resting route stays with B2 exactly as one it launched does.
        self.assertEqual((self.holder(meta), self.holder(own)), (B2, B2))
        self.assertFalse(handover.lineage_graph().binding_conflicts)
        # What B holds is B2's since the /clear: handing a route to B would leave it with B2.
        self.assertEqual(self.hand(B, "rt-r1", who=B2)[1].split(" hint=")[0],
                         self.refused("receiver-not-live", "rt-r1"))
        self.assertFalse(handover.route_assigned(own, self.jobs), "clear/retire alone is no hand-off")

    def test_a_route_handed_to_another_harness_is_that_sessions_in_every_way(self):
        """Both other harnesses, a solo and a team route: the completion or the BLOCKED notice arrives once there,
        `start`, `correct` and `close` are the receiver's, no worker's row changes, and the next turn reports there."""
        import work_start
        for to in (X, Y):
            for shape, make in (("solo", self.running), ("team", self.team)):
                for failure in (None, "blocked"):
                    name = "%s-%s-%s" % (self.sessions[to], shape, failure)
                    with self.subTest(case=name):
                        meta = make(name)
                        attempt, registry = meta["attempt_id"], self.jobs.read_bytes()
                        rc, out = self.hand(to, "rt-" + name)
                        self.assertEqual(rc, 0, out)
                        self.assertIn(" harness=%s " % self.sessions[to], out)
                        self.assertEqual(self.jobs.read_bytes(), registry, "the workers keep their harness and model")
                        self.assertEqual(handover._effective(meta, self.jobs), (to, self.sessions[to]))
                        self.only_holder_acts(meta, to, A, B)
                        doc = json.loads((self.root / "routes" / ("rt-%s.json" % name)).read_text())
                        rows = work_start._rows(self.jobs)
                        with mock.patch.object(work_start, "_current_parent_session_id", return_value=A), \
                                self.held_by_another():
                            work_start._slot(doc, "owner", rows, self.jobs)
                        with mock.patch.object(work_start, "_current_parent_session_id", return_value=to):
                            self.assertEqual(work_start._slot(doc, "owner", rows, self.jobs), attempt)
                        self.ends(meta, failure)
                        self.assertEqual((self.sweep(A), self.sweep(to), self.sweep(to), self.sweep(A)),
                                         ([], [attempt], [], []))
                        turn = self.row(attempt + "-turn2", "rt-" + name, doc=doc, parent=to, status="running",
                                        node=meta["route_node"])           # the turn the receiver's `correct` starts
                        self.ends(turn, failure)
                        self.assertEqual((self.sweep(A), self.sweep(to), self.sweep(to)),
                                         ([], [turn["attempt_id"]], []))

    def _runner_wakes(self, meta):
        """The sessions the obligation runner's pass prompts for ``meta``: its duties read back, the far end replaced."""
        import session_shell
        store, woken = peer_obligations.ObligationStore(self.jobs.parent), []
        with mock.patch.object(peer_address, "presence", lambda *a, **k: "present"), \
                mock.patch.object(peer_steward, "_current_shell_binding", lambda h, s: (object(), "")), \
                mock.patch.object(session_shell, "control", lambda *a, **k: {"ok": True, "state": "idle", "empty": True}), \
                mock.patch.object(peer_steward, "cmd_prompt",
                                  lambda args, *, expected_recipient, **k: woken.append(expected_recipient) or 0):
            for duty in store.list(kinds={"registered-batch"}):
                if duty["intent"]["identity"]["attempt_id"] == meta["attempt_id"]:
                    with contextlib.suppress(pending.PendingDeliveryError):  # as the runner's loop: a leased claim waits
                        peer_steward._resume_registered_obligation(duty, store)
        return woken

    def test_the_runner_wakes_the_receiver_with_no_carrier_of_the_launching_session(self):
        """Nothing else was armed for the route: the hand-off itself leaves the runner the duty, on any harness, so a
        resting receiver is woken by the end, once, and by a stall of the running route before it."""
        import dispatch_supervision as supervision
        for to in (B, X, Y):
            for failure in (None, "blocked"):
                name = "wake-%s-%s" % (self.sessions[to], failure)
                with self.subTest(case=name):
                    meta, receiver = self.running(name, **self.intent("att-" + name, failure is None)), (self.sessions[to], to)
                    self.assertEqual(self._runner_wakes(meta), [])
                    self.assertEqual(self.hand(to, "rt-" + name)[0], 0)
                    self.assertEqual(self._runner_wakes(meta), [], "nothing to say while it runs")
                    with mock.patch.object(peer_obligations, "retain_registered_notice"), \
                            mock.patch.object(supervision, "notice_is_current", return_value=True):
                        supervision.materialize(self.jobs, {meta["attempt_id"]}, reason="attempt-stalled")
                        self.assertEqual(self._runner_wakes(meta), [receiver])
                    self.ends(meta, failure)
                    self.assertEqual((self._runner_wakes(meta), self._runner_wakes(meta)), ([receiver], []))

    def test_folding_never_drops_an_assign_row(self):
        h = self.harness
        meta = self.resting("r1")
        self.assertEqual(self.hand(B, "rt-r1")[0], 0)
        seat = handover._assignment_seat(h, B)
        path = st._ledger_path(seat)
        filler = [{"ts": time.time() + i, "harness": h, "sid": "sid-x%04d" % i, "event": "handover",
                   "source": "retire", "from": {"harness": h, "sid": "sid-y%04d" % i}, "bindings": []}
                  for i in range(st.HANDOVER_KEEP_ROWS + 5)]
        filler += [{"ts": time.time(), "harness": h, "sid": B, "event": "prompt"}] * st.LEDGER_FOLD_LINES
        with path.open("a") as handle:
            handle.writelines(json.dumps(item) + "\n" for item in filler)
        with mock.patch("dispatch_registry_cache.registry_view", side_effect=AssertionError("registry read")):
            st._fold_ledger(seat)
        self.assertEqual([r["source"] for r in self.ledger_rows(B) if r.get("source") == "assign"], ["assign"])
        self.assertLess(len(self.ledger_rows(B)), len(filler))
        self.assertEqual(self.holder(meta), B)

    def test_a_missed_generation_bump_still_changes_the_inbox_digest(self):
        import dispatch_recipient_inbox as inbox
        self.resting("r1")
        before = handover.lineage_graph()
        self.assertEqual(handover.notice_edges(before), tuple(before.edges), "no hand-off: the same digest as main")
        with mock.patch.object(handover, "_bump_dispatch_edge_generation"):
            self.assertEqual(self.hand(B, "rt-r1")[0], 0)
        scopes = handover.storage_recipients(B, harness=self.harness)
        self.assertNotEqual(inbox.edge_digest(scopes.edges), inbox.edge_digest(before.edges))
        self.assertEqual(inbox.edge_digest(scopes.edges),
                         inbox.edge_digest(handover.notice_edges(handover.lineage_graph())))

    def test_the_route_chain_is_display_only_and_the_completion_follows_the_binding(self):
        import capability_route_base as base
        h = self.harness
        rc = base._route_chain_module()
        rc.append(h, A, {"v": rc.SCHEMA, "harness": h, "session_id": A, "route_id": "rt-r1",
                         "route_file": "/synthetic/rt-r1.json"})
        meta = self.resting("r1")
        self.assertEqual(self.hand(B, "rt-r1")[0], 0)
        os.environ.update(AGENT_DISPATCH_DEPTH="1", AGENT_DISPATCH_PARENT_SESSION_ID=A,
                          AGENT_DISPATCH_ATTEMPT_ID="att-r1")
        self.assertEqual(base._route_chain_identity("continuation", {"source_route_id": "rt-r1"}),
                         (h, A, 1, "att-r1"))
        self.completion(meta)  # a late notice of the handed turn, stored under the launcher
        self.assertEqual((self.sweep(A), self.sweep(B)), ([], ["att-r1"]))

    def test_fleet_marks_only_a_handed_route_with_its_holder(self):
        import types
        sys.path.insert(0, str(_HERE.parent))
        from tools.fleet import collectors
        h = self.harness
        handed, kept = self.resting("r1"), self.resting("r2")
        self.assertEqual(self.hand(B, "rt-r1")[0], 0)
        jobs = [types.SimpleNamespace(is_child=True, parent_sid=meta["parent_sid"], slug="s-" + meta["attempt_id"],
                                      harness=h, source=None, caller_sid=None,
                                      _registry_metadata=meta, _registry_path=str(self.jobs)) for meta in (handed, kept)]
        sessions = [types.SimpleNamespace(session_id=sid, harness=h, is_child=False, liveness="idle", session_aliases=(),
                                          app_server=False, cwd="/x") for sid in (A, B)]
        collectors.resolve_parent_edges(sessions, jobs)
        self.assertEqual(getattr(jobs[0], "_route_holder", None), (h, B))
        self.assertIsNone(getattr(jobs[1], "_route_holder", None))

    def test_the_note_carries_record_facts_within_two_kilobytes(self):
        import peer_request_cmd
        import work_intent
        from dispatch_terminal_commit import terminal_slot
        h = self.harness
        meta = self.resting("r1")
        slot = terminal_slot(self.root / "artifacts", self.ids["rt-r1"], "att-r1")
        slot.mkdir(parents=True)
        ui = work_intent._ui_text()
        catalog = mock.patch.object(work_intent, "_ui_text", return_value=ui)
        catalog.start()
        self.addCleanup(catalog.stop)
        ui._messages()["completion.artifact"]["ko"] = "열어 볼 결과 → {path}"
        report = self.root / "인계 자료.md"
        report.write_text("# Result\n")
        summary = work_intent.completion_summary(handover.route_document(meta), report, t=ui.translator("ko"))
        self.assertIn(f"열어 볼 결과 → {report}", summary)
        (slot / work_intent.SUMMARY_NAME).write_text(summary)
        self.assertTrue(work_intent.sealed_summary(meta, "att-r1"))
        card = st.card_json_path(handover._assignment_seat(h, A))
        card.parent.mkdir(parents=True, exist_ok=True)
        card.write_text(json.dumps({"authored_at_epoch": 0, "body": "사용자 요구 원문 발췌:\n- \"하나\"\n- \"둘\""}))
        rc, out = self.hand(B, "rt-r1")
        self.assertEqual(rc, 0, out)
        body = self.body_of(out.split()[0].split("=")[1])
        self.assertIn(f"마지막 완료 요약: {self.named(str(slot / work_intent.SUMMARY_NAME))} · 산출물: {report}\n"
                      "이제 [bb]가 받음: 완료 · 주의 알림 · start/correct/close\n", body)
        self.assertRegex(body, r"\n감독 카드: %s \(갱신 \d\d-\d\d \d\d:\d\d\) — 이 흐름에 맞는 것만 따르세요$"
                         % re.escape(str(card)))
        me = {"harness": h, "session_id": A}
        with mock.patch.object(peer_request_cmd, "_card_line", return_value="x" * 5000):
            note = self.named(peer_request_cmd._route_notes(me, "[bb]", [self.ids["rt-r1"]])).split("---\n", 1)[1]
        self.assertLessEqual(len(note.encode("utf-8")), peer_request_cmd._ROUTE_NOTE_BYTES)
        self.assertTrue(note.startswith("route rt-r1 · autopilot-code"))
        path = self.root / "routes" / "rt-r1.json"
        doc = json.loads(path.read_text())
        for changed in ({"route_id": "rt-elsewhere"}, {"work_request": {"text": "남의 글"}}, {"capability": "\ud800"}):
            with self.subTest(changed=sorted(changed)):
                path.write_text(json.dumps(dict(doc, **changed)))
                self.assertEqual(peer_request_cmd._route_notes(me, "[bb]", [self.ids["rt-r1"]]), "")


    # --- a handover file (session-tidy/handover/<seat>.json) that cannot be read
    UNREADABLE = {"empty": lambda path: path.write_bytes(b""),
                  "half": lambda path: path.write_bytes(path.read_bytes()[:path.stat().st_size // 2]),
                  "refused": lambda path: path.chmod(0)}

    def seat(self, name, *sids):
        """A pane where ``sids`` started one after another, a while ago."""
        seat = st.Seat("pane", name, "w1:" + name, harness=self.harness)
        for order, sid in enumerate(sids):
            self.starts(seat, sid, "startup", at=st.now_epoch() - 100 + order)
        return seat

    def starts(self, seat, sid, source="clear", at=None):
        """``sid`` starts there: the ledger row and the hand-over its start hook records, if any."""
        self.sessions.setdefault(sid, self.harness)
        at = at or st.now_epoch() + 1
        st._append_ledger_entry(seat, {"ts": at, "first_seen": at, "harness": self.harness, "sid": sid,
                                       "event": "start", "source": source})
        with st.seat_lock(seat.key):
            return handover.record_locked(seat, self.harness, sid, "start", source, at)

    def booked(self, seat, sid):
        """``sid`` books its hand-over there, as `session_tidy.py enqueue` does; the file it leaves."""
        with st.seat_lock(seat.key):
            handover.write_snapshot_locked(seat, self.harness, sid, jobs=self.jobs)
        return handover._snapshot_path(seat.key)

    def asks(self, sid, meta, *acts):
        """What each command answers ``sid`` about this route, without what differs between two calls."""
        message = self.root / "message.md"
        message.write_text("one more thing")
        path = next(path for path in (self.root / "artifacts" / ".runtime" / "routes").glob(meta["route_id"] + ".json"))
        argv = {"start": ("start", "--route", path, "--jobs", self.jobs), "close": ("close", "--route", path),
                "correct": ("correct", "--attempt-id", meta["attempt_id"], "--message-file", message, "--jobs", self.jobs)}
        answers = {}
        for act in acts:
            code, answer = self.command(sid, *argv[act])
            reason = answer.get("reason") or getattr(code, "reason", None)
            answers[act] = (reason, str(answer.get("detail") or (code if isinstance(code, Exception) else "")))
        return answers

    # A finished stage under a running owner, as the launcher writes the row: what `close` and `start` look at.
    LAUNCHED = dict(launch_started="1", launch_outcome="reaped-before-publish", unit="_kernel/owner", transport="headless",
                    execution_surface="registered-headless", fallback_hop="same-harness-headless", intensity="standard",
                    capability="autopilot-code", capability_mode="dev", owner="autopilot-code",
                    assigned_contract="autopilot-code")

    def launched(self, name, parent):
        self.sessions.setdefault(parent, self.harness)
        meta = self.team(name, stage="done", parent=parent, artifact_root=self.root / "artifacts", **self.LAUNCHED)
        self.place(name)
        return meta

    def test_an_unreadable_handover_file_holds_only_the_routes_of_its_own_seat(self):
        """12-22: a machine that stops while it writes can leave one such file. Whether A's work went to the session
        that started after it is then unknown, so neither gets it and both are told why. C's route goes on."""
        for kind, damage in self.UNREADABLE.items():
            with self.subTest(kind=kind):
                old, new, elsewhere = (sid + "-" + kind for sid in (A, B, C))
                own, other = self.launched("own-" + kind, old), self.launched("other-" + kind, elsewhere)
                seat = self.seat("seat-" + kind, old)
                path = self.booked(seat, old)
                whole, healthy = path.read_bytes(), self.asks(elsewhere, other, "start", "correct")
                damage(path)
                self.assertIsNone(self.starts(seat, new), "nothing says what it was to take over")
                self.assertEqual(self.asks(elsewhere, other, "start", "correct"), healthy)
                self.assertEqual(self.holder(other), elsewhere)
                before = self.jobs.read_bytes()
                for sid in (old, new):
                    for act, (reason, detail) in self.asks(sid, own, "start", "close").items():
                        with self.subTest(by=sid, act=act):
                            self.assertEqual(reason, "handover-unreadable")
                            self.assertIn("handover-file-unreadable:handover/seat-%s.json" % kind, detail)
                self.assertEqual(self.jobs.read_bytes(), before)
                self.ends(own), self.ends(other)
                self.assertEqual([self.sweep(sid) for sid in (old, new, elsewhere)], [[], [], [other["attempt_id"]]])
                self.assertEqual(self.asks(elsewhere, other, "close")["close"], (None, ""))
                path.chmod(0o600), path.write_bytes(whole)
                self.assertEqual((self.sweep(new), self.sweep(old)), ([], [own["attempt_id"]]), "kept until it can be told")

    def test_the_ledger_answers_for_an_unreadable_handover_file(self):
        """A hand-over the seat's ledger records is known without the file, and with nobody after A there is none."""
        for kind, damage in self.UNREADABLE.items():
            with self.subTest(kind=kind):
                old, new, single = (sid + "-" + kind for sid in (A, B, C))
                moved, alone = self.launched("moved-" + kind, old), self.launched("alone-" + kind, single)
                seats = self.seat("moved-" + kind, old), self.seat("alone-" + kind, single)
                files = self.booked(seats[0], old), self.booked(seats[1], single)
                self.assertIsNotNone(self.starts(seats[0], new))
                asked = ((old, moved), (new, moved), (single, alone))
                healthy = [self.asks(sid, meta, "start") for sid, meta in asked]
                for path in files:
                    damage(path)
                self.assertEqual((self.holder(moved), self.holder(alone)), (new, single))
                self.assertEqual([self.asks(sid, meta, "start") for sid, meta in asked], healthy)
                self.assertIn("parent-close-owner-not-owned", self.asks(old, moved, "close")["close"][1])
                self.ends(moved), self.ends(alone)
                self.assertEqual([self.sweep(sid) for sid in (old, new, single)],
                                 [[], [moved["attempt_id"]], [alone["attempt_id"]]])
                for path in files:
                    path.chmod(0o600)

    def test_a_handed_route_whose_receivers_seat_cannot_be_read_names_nobody(self):
        meta = self.launched("handed", A)
        seat = self.seat("receiver", B)
        self.assertEqual(self.hand(B, "rt-handed")[0], 0)
        self.booked(seat, B).write_bytes(b"")
        self.starts(seat, D)
        for sid in (A, B, D):
            for act, (reason, detail) in self.asks(sid, meta, "start", "correct", "close").items():
                with self.subTest(by=sid, act=act):
                    self.assertEqual(reason, "handover-unreadable")
                    self.assertIn("handover/receiver.json", detail)
        self.ends(meta)
        self.assertEqual([self.sweep(sid) for sid in (A, B, D)], [[], [], []])

    def test_a_reopened_session_resumes_its_routes_past_another_seats_unreadable_file(self):
        """After a reboot the window's own takeover runs the real `start` of each route it left running."""
        import session_route_resume as reopened
        own, other = self.launched("own", A), self.launched("other", C)
        seat = self.seat("seat-of-a", A)
        self.booked(seat, A).write_bytes(b"")
        self.starts(seat, B)
        got = {sid: reopened.run(self.harness, sid) for sid in (A, C)}
        self.assertEqual([(entry["route_id"], entry["reason"]) for entry in got[A]], [(own["route_id"], "handover-unreadable")])
        self.assertEqual([entry["route_id"] for entry in got[C]], [other["route_id"]])
        self.assertNotIn("handover-unreadable", json.dumps(got[C]))
        self.assertEqual([(who, sid) for who, sid, _notice in self.notices if sid == A], [(self.harness, A)])

    def test_a_reopened_receiver_whose_seat_cannot_be_read_starts_nothing_it_was_handed(self):
        """Someone else may hold its routes now. A receiver at another seat has its own again as always."""
        import session_route_resume as reopened
        unread, known = self.launched("unread", A), self.launched("known", A)
        seat = self.seat("receiver", B)
        self.assertEqual((self.hand(B, "rt-unread")[0], self.hand(C, "rt-known")[0]), (0, 0))
        files = [str(self.root / "artifacts" / ".runtime" / "routes" / (meta["route_id"] + ".json")) for meta in (unread, known)]
        self.finish(unread["attempt_id"])                   # B answered it once: the turn that runs now is B's own row
        self.row("att-unread-turn2", "rt-unread", doc=json.loads(Path(files[0]).read_text()), parent=B, status="running", node="",
                 owner_route_id=unread["route_id"], owner_route_hash=unread["route_hash"], owner_route_file=files[0])
        path = self.booked(seat, B)
        self.assertEqual([reopened.open_routes(self.harness, sid) for sid in (B, C)], [files[:1], files[1:]])
        path.write_bytes(b"")
        self.starts(seat, D)
        self.assertEqual([reopened.open_routes(self.harness, sid) for sid in (B, C)], [[], files[1:]])


class Native:
    """The three native records a receipt is proved from, as each harness keeps them, and its own next boundary:
    Claude's transcript and prompt hook, Codex's queue, history store, courier and prompt hook, OpenCode's store and
    plugin command. Only the App Server process, the lease clock and the runner's far end are replaced."""

    def native_setup(self):
        self.queue, self.turns, self.clock = {}, 0, 0
        real = time.monotonic_ns
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        for obj, name, value in ((queue, "_rpc", self._app_server), (queue, "DeliverySession", mock.MagicMock()),
                                 (time, "monotonic_ns", lambda: real() + self.clock)):
            stack.enter_context(mock.patch.object(obj, name, value))
        home = self.root / "home" / ".codex"
        for folder in (home, home / "sessions", home / "app-server-control"):
            folder.mkdir(parents=True, mode=0o700, exist_ok=True)
        self.socket, self.history = home / "app-server-control" / "app-server-control.sock", home / "thread_history_1.sqlite"
        with sqlite3.connect(home / "state_5.sqlite") as db:
            db.execute("CREATE TABLE threads (id TEXT PRIMARY KEY, rollout_path TEXT, history_mode TEXT)")
            for sid in self.sessions:
                (home / "sessions" / (sid + ".jsonl")).touch(mode=0o600)
                db.execute("INSERT INTO threads VALUES (?, ?, 'paginated')", (sid, str(home / "sessions" / (sid + ".jsonl"))))
        with sqlite3.connect(self.history) as db:
            db.executescript("""
                CREATE TABLE thread_turns (thread_id TEXT, turn_id TEXT, status TEXT, PRIMARY KEY(thread_id, turn_id));
                CREATE TABLE thread_items (thread_id TEXT, turn_id TEXT, item_id TEXT, item_json TEXT, item_type TEXT,
                                           rollout_ordinal INTEGER, PRIMARY KEY(thread_id, turn_id, item_id));
                CREATE TABLE thread_history_projection_state (thread_id TEXT PRIMARY KEY, next_rollout_byte_offset INTEGER,
                                                              next_rollout_ordinal INTEGER);""")
            db.executemany("INSERT INTO thread_history_projection_state VALUES (?, 0, 10000)", [(sid,) for sid in self.sessions])
        for path in (home / "state_5.sqlite", self.history):
            path.chmod(0o600)
        self.store = self.root / "xdg-data" / "opencode" / "opencode.db"
        self.store.parent.mkdir(parents=True)
        with sqlite3.connect(self.store) as db:
            db.execute("CREATE TABLE session_message (session_id TEXT, type TEXT, seq INTEGER, data TEXT)")

    def _app_server(self, _path, method, params, **_kwargs):
        waiting = self.queue.setdefault(params["threadId"], [])
        if method == "thread/read":
            return {"thread": {"id": params["threadId"], "cwd": "/repo"}}
        if method == "thread/queue/list":
            return {"data": list(waiting)}
        if method == "thread/queue/add":
            waiting.append(dict(params, id="item-%d" % len(waiting)))
            return {"queuedSubmission": waiting[-1]}
        if method == "thread/queue/delete":
            kept = [item for item in waiting if item["id"] != params["queuedSubmissionId"]]
            self.queue[params["threadId"]] = kept
            return {"deleted": len(kept) < len(waiting)}
        return {"data": []}

    def codex_reads(self, sid, *, hook=False, status="inProgress"):
        """The thread goes idle and takes what its queue holds, each into its history. ``hook``: the prompt hook runs
        for that turn, as it does in Codex; without it, nothing has acknowledged the item yet. ``status``: the turn's."""
        items = self.queue.pop(sid, [])
        for item in items:
            self.turns += 1
            message = {"type": "userMessage", "clientId": item["clientUserMessageId"],
                       "content": [{"type": "text", "text": item["input"][0]["text"], "text_elements": []}]}
            with sqlite3.connect(self.history) as db:
                db.execute("INSERT INTO thread_turns VALUES (?, ?, ?)", (sid, "turn-%d" % self.turns, status))
                db.execute("INSERT INTO thread_items VALUES (?, ?, ?, ?, 'userMessage', ?)",
                           (sid, "turn-%d" % self.turns, "item-%d" % self.turns, json.dumps(message), self.turns))
        if items and hook:
            self.next(sid)

    def courier(self, meta, seconds=0.3, every=0.05):
        """The Codex courier its launch left delivers for the registered parent's records: some passes, or exactly one
        when the next (``every``) comes later than it runs."""
        args = argparse.Namespace(queue_socket=self.socket, thread_id=meta["parent_sid"], jobs=self.jobs, timeout=seconds,
                                  delivery_retry_interval=every)
        success = pending.read(self.jobs.parent, meta["parent_sid"], meta["delivery_id"])["receipt"]["state"] == "ready"
        return codex_completion.deliver_to_native_queue(args, self.receipt(meta["attempt_id"], success), {meta["attempt_id"]})

    def messages(self, sid):
        # As the OpenCode 2 plugin hands them over: the user messages alone.
        with sqlite3.connect(self.store) as db:
            rows = db.execute("SELECT data FROM session_message WHERE session_id=? AND type='user' ORDER BY seq",
                              (sid,)).fetchall()
        return [{"info": {"sessionID": sid, "role": "user"}, "parts": [{"type": "text", "text": json.loads(raw)["text"]}]}
                for (raw,) in rows]

    def shown(self, sid, text, *, died=False):
        """What the carrier of ``sid``'s harness puts into its conversation, and the model's reply to it: the turn's
        first tool call. ``died``: the call met the usage limit, and the harness wrote its error instead."""
        self.turns += 1
        if self.sessions[sid] == "opencode":
            reply = ({"content": [], "error": {"type": "api", "message": "429"}} if died else
                     {"content": [{"type": "tool", "name": "bash", "state": {"status": "completed"}}]})
            with sqlite3.connect(self.store) as db:
                db.executemany("INSERT INTO session_message VALUES (?, ?, ?, ?)", [
                    (sid, "user", 2 * self.turns, json.dumps({"text": text})),
                    (sid, "assistant", 2 * self.turns + 1, json.dumps(reply))])
            return
        event = {"type": "user", "sessionId": sid, "promptSource": "system", "turnOrigin": "task_notification",
                 "origin": {"kind": "task-notification", "producer": "session-task"},
                 "message": {"content": "<task-notification><summary>Stop hook feedback</summary>%s</task-notification>" % text}}
        self.claude_says(sid, event, died=died)

    def claude_says(self, sid, event, *, died=False):
        """``event`` in ``sid``'s transcript, then the model's reply or the error in its place."""
        reply = {"type": "assistant", "sessionId": sid, "message": {
            "id": "msg-%d" % self.turns, "model": "<synthetic>" if died else "claude-fixture", "content": [
                {"type": "text", "text": "You've hit your limit"} if died else {"type": "tool_use", "id": "t1", "name": "Bash"}]},
            **({"isApiErrorMessage": True, "error": "rate_limit", "apiErrorStatus": 429} if died else {})}
        self.transcript(sid).parent.mkdir(parents=True, exist_ok=True)
        with self.transcript(sid).open("a") as handle:
            handle.write(json.dumps(event) + "\n" + json.dumps(reply) + "\n")

    def woken(self, sid, meta, *, read=True, died=False):
        """The carrier that wakes ``sid`` sends it this completion. ``read``: it is in the conversation; nothing has
        acknowledged it yet, because the turn's first tool call comes now. ``died``: that call never came."""
        storage, delivery = meta["parent_sid"], meta["delivery_id"]
        if self.sessions[sid] == "codex" and storage == sid:
            self.courier(meta)
            self.assertEqual(len(self.queue[sid]), 1)
            if read:
                self.codex_reads(sid)
        elif self.sessions[sid] == "opencode":
            text = self.plugin(sid)
            self.assertIn(delivery, text)
            if read:
                self.shown(sid, text, died=died)
            return text
        else:
            from dispatch_recipient_receipt import receipt_marker
            record = pending.claim(self.jobs.parent, storage, delivery, claim_owner="hook", lease_seconds=30.0, jobs=self.jobs)
            pending.mark_sent_ambiguous(self.jobs.parent, storage, delivery, claim_owner="hook")
            if read:
                self.shown(sid, receipt_marker(record, storage), died=died)
            return receipt_marker(record, storage)

    def plugin(self, sid):
        """The OpenCode plugin's idle look: its ``deliver`` command with the session's own messages."""
        out = io.StringIO()
        with contextlib.redirect_stdout(out), mock.patch.object(sys, "stdin", io.StringIO(json.dumps({"messages": self.messages(sid)}))):
            sweep_module.main(["deliver", "--recipient-kind", "opencode-turn", "--session", sid])
        return json.loads(out.getvalue())["text"]

    def next(self, sid):
        """What ``sid``'s own next prompt or idle look gives it (``""`` for nothing), through its harness's hook."""
        harness = self.sessions[sid]
        if harness == "opencode":
            text = self.plugin(sid)
            if text:
                self.shown(sid, text)
                self.plugin(sid)
            return text
        if harness == "codex":
            batches, parts = codex_prompt.native_queue_prompt_receipts(sid)
            for root, records in batches:
                sweep_module.ack_delivered(root, sid, records, acked_by="codex-native-prompt:" + sid)
            return "".join(parts)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            claude_prompt._process_session({"hook_event_name": "UserPromptSubmit", "session_id": sid, "prompt": "go on",
                                            "transcript_path": str(self.transcript(sid))}, sid)
        if out.getvalue():
            self.turns += 1
            self.claude_says(sid, {"type": "attachment", "sessionId": sid, "attachment": {
                "type": "hook_additional_context", "hookEvent": "UserPromptSubmit",
                "content": [json.loads(out.getvalue())["hookSpecificOutput"]["additionalContext"]]}})
        return out.getvalue()

    def kept(self, meta):
        return pending.read(self.jobs.parent, meta["parent_sid"], meta["delivery_id"])["state"]

    def lease_ends(self):
        self.clock += 3600 * 10**9

    def _queue(self, ref, **_kw):
        """A completion the runner sends also enters the Codex thread's queue, as the real add does."""
        fresh = peer_message._read_pending(ref)["state"] == "pending"
        result = super()._queue(ref)
        row = peer_message._read_pending(ref)
        if fresh and row.get("dispatch_notice"):
            self._app_server(None, "thread/queue/add", {
                "threadId": row["to"]["session_id"], "clientUserMessageId": "delivery-peer-" + ref,
                "input": [{"type": "text", "text": peer_message.pasted_text(row, strict=True)}]})
        return result

    def runner_sends(self, meta, **window):
        """One runner pass over this completion's duties with its own send real, down to the sealed message. The
        sessions the duties are of. ``window``: what a Claude window's shell says of it, at rest unless told."""
        store = peer_obligations.ObligationStore(self.jobs.parent)
        rest = {"ok": True, "state": "idle", "empty": True, **window}
        duties = [duty for duty in store.list(kinds={"registered-batch"})
                  if duty["intent"]["identity"]["attempt_id"] == meta["attempt_id"]]
        with mock.patch.object(peer_address, "presence", lambda *a, **k: "present"), \
                mock.patch.object(peer_steward, "_current_shell_binding", lambda h, s: (
                    (object(), "") if h == "claude" else (None, ""))), \
                mock.patch("session_shell.control", lambda *a, **k: rest), \
                mock.patch("session_shell.deliver_pending", lambda *a, **k: {"reason": "busy"}), \
                contextlib.redirect_stdout(io.StringIO()):
            for duty in duties:
                with contextlib.suppress(pending.PendingDeliveryError):
                    peer_steward._resume_registered_obligation(store.get(duty["id"]), store)
        return {duty["intent"]["identity"]["session_id"] for duty in duties}

    def asks_person(self, meta, round_=1):
        """The owner of this running route asks the person (`workflow-supervisor.py gate --block`); what that prints."""
        import frame_interview
        question = self.root / "artifacts" / "shards" / ("%s-%d.json" % (meta["attempt_id"], round_))
        question.parent.mkdir(parents=True, exist_ok=True)
        question.write_text(json.dumps({
            "schema": frame_interview.SCHEMA, "route_id": meta["route_id"], "round": round_, "summary": "frame-summary.json",
            "understanding": "You want the sign-in error fixed and to choose how much of the page changes with it.",
            "brief": {"problem": "Signing in fails with an error.", "outcome": "Signing in works again.",
                      "affected": "Everyone who signs in.", "constraints": "Nothing else changes.", "open": ""},
            "questions": [{"id": "q-scope", "topic": "How much to change", "kind": "choice", "recommended": 0,
                           "question": "Should the fix cover only the error, or the whole page?",
                           "options": [{"label": "The error only", "means": "The page stays as it is."},
                                       {"label": "The whole page", "means": "The page is written again."}],
                           "why": "Only you can say how much of the page may change."}]}))
        return self.supervise("gate", "--block", "--gate", "frame-review", "--route", meta["owner_route_file"],
                              "--artifact", question, "--jobs", self.jobs)

    def supervise(self, *argv):
        """`workflow-supervisor.py <argv>`: its JSON line."""
        out = io.StringIO()
        with mock.patch.object(sys, "argv", ["workflow-supervisor.py", *map(str, argv)]), contextlib.redirect_stdout(out):
            self.assertEqual(supervisor.main(), 0, out.getvalue())
        return json.loads(out.getvalue().splitlines()[-1])

    def runner(self, meta):
        """One runner pass over this completion's duties: the sessions it prompts, their transfer then read."""
        woken = self._runner_wakes(meta)
        for _harness, sid in woken:
            record = pending.read(self.jobs.parent, meta["parent_sid"], meta["delivery_id"])
            pending.ack_received(self.jobs.parent, meta["parent_sid"], meta["delivery_id"], acked_by="peer-received:fixture",
                                 expected_identity=pending.received_ack_identity(record, meta["parent_sid"], meta["delivery_id"]))
        return [sid for _harness, sid in woken]

    def finished(self, name, **row):
        extra = dict(self.intent("att-" + name, True), registered_worker="1", launch_claimed="1", launch_started="1",
                     execution_surface="registered-headless", launch_outcome="reaped-before-publish",
                     delivery_recipient_kind=parent_completion(self.harness)["carrier"],
                     parent_cwd=str(self.root / "worktree"))
        meta = self.resting(name, **{**extra, **row})
        self.completion(meta, success=True)
        return meta


class Received(Native):
    """A completion arrives by a wake and the turn's first tool call hands the route on, before anything
    acknowledged it. In every direction: whoever looks first, what the sender read goes to nobody again, and what it
    did not read reaches the receiver once."""

    def setUp(self):
        super().setUp()
        self.native_setup()

    def looks(self, meta, to, first):
        """Everything that may deliver it from now on, ``first`` before the rest; how often ``to`` is given it."""
        given = []
        order = {"sender": ("sender", "receiver", "runner"), "receiver": ("receiver", "runner", "sender"),
                 "runner": ("runner", "receiver", "sender")}[first]
        for _round in range(2):
            for who in order:
                if who == "runner":
                    given += self.runner(meta)
                elif text := self.next(A if who == "sender" else to):
                    self.assertIn(meta["delivery_id"], text)
                    given.append(A if who == "sender" else to)
                if self.harness == "codex":
                    self.courier(meta)
                    self.codex_reads(A)
                    given += [to for _item in self.queue.get(to, ())]
                    self.codex_reads(to, hook=True)
            self.lease_ends()
        return given

    def test_what_the_sender_was_woken_with_is_not_sent_again(self):
        for to in (B, X, Y):
            for first in ("sender", "receiver", "runner"):
                for leased in (True, False) if first == "receiver" else (False,):
                    name = "read-%s-%s-%s" % (self.sessions[to], first, leased)
                    with self.subTest(to=self.sessions[to], first=first, leased=leased):
                        meta = self.finished(name, **({"parent_cwd": ""} if first == "runner" else {}))   # some rows name none
                        self.woken(A, meta)
                        self.assertEqual(self.hand(to, "rt-" + name)[0], 0)
                        if not leased:
                            self.lease_ends()
                        self.assertEqual((self.looks(meta, to, first), self.kept(meta)), ([], "acked"))

    def test_what_the_sender_never_read_reaches_the_receiver_once(self):
        for to in (B, X, Y):
            for first in ("sender", "receiver", "runner"):
                name = "unread-%s-%s" % (self.sessions[to], first)
                with self.subTest(to=self.sessions[to], first=first):
                    meta = self.finished(name)
                    self.woken(A, meta, read=False)
                    self.assertEqual(self.hand(to, "rt-" + name)[0], 0)
                    self.lease_ends()
                    self.assertEqual((self.looks(meta, to, first), self.kept(meta)), ([to], "acked"))


    def test_what_a_dead_turn_left_unread_reaches_the_receiver_once(self):
        """12-23: the sender's wake was in its conversation, the model call met the usage limit, and the route went to
        a session of any harness. The sender's model read nothing, so the completion is the receiver's, once. (A Codex
        turn that failed keeps its own duty open; its receipt is not judged here.)"""
        if self.harness == "codex":
            return
        for to in (B, X, Y):
            for first in ("sender", "receiver", "runner"):
                name = "died-%s-%s" % (self.sessions[to], first)
                with self.subTest(to=self.sessions[to], first=first):
                    meta = self.finished(name)
                    self.woken(A, meta, died=True)
                    self.lease_ends()
                    self.assertEqual((self.next(A), self.runner(meta), self.kept(meta) == "acked"), ("", [], False))
                    self.assertEqual(self.hand(to, "rt-" + name)[0], 0)
                    self.assertEqual((self.looks(meta, to, first), self.kept(meta)), ([to], "acked"))

    def test_a_wake_a_busy_sender_reads_after_the_hand_off_is_not_sent_again(self):
        """It was on its way when the route moved and enters the sender's conversation later: the receiver's own look,
        or the runner's, finds it there. (An unread Codex item cannot: it leaves that queue with the hand-off.)"""
        for to in (B, X, Y):
            for first in ("receiver", "runner"):
                name = "late-%s-%s" % (self.sessions[to], first)
                with self.subTest(to=self.sessions[to], first=first):
                    meta = self.finished(name)
                    refused = mock.patch("codex_queue_delivery.list_queue", side_effect=OSError("not loaded"))
                    text = self.woken(A, meta, read=False)
                    with refused if self.harness == "codex" else contextlib.nullcontext():
                        self.assertEqual(self.hand(to, "rt-" + name)[0], 0)
                    self.codex_reads(A) if self.harness == "codex" else self.shown(A, text)
                    self.lease_ends()
                    self.assertEqual((self.looks(meta, to, first), self.kept(meta)), ([], "acked"))

    def test_a_record_that_cannot_be_looked_up_never_keeps_the_completion_back(self):
        """No proof is no receipt: a sender whose native record cannot be read leaves the receiver its one copy."""
        for number, (to, broken) in enumerate(((X, OSError("store")), (Y, RuntimeError("home")), (B, None))):
            with self.subTest(to=self.sessions[to], broken=broken):
                meta = self.finished("dark-%d" % number)
                self.woken(A, meta, read=False)
                self.queue.clear()
                lost = (mock.patch.object(peer_steward_native, "_has_completion", side_effect=broken) if broken else
                        mock.patch("dispatch_completion_join.current_attempt_row", side_effect=JoinContractError("schema")))
                with lost:
                    self.assertEqual(self.hand(to, "rt-dark-%d" % number)[0], 0)
                    self.lease_ends()
                    self.assertIn(meta["delivery_id"], self.next(to))
                self.assertEqual(self.next(to), "")

    def test_a_route_that_comes_back_brings_no_completion_twice(self):
        """A -> X -> A, and over a session of the same harness: what A received first stays received, and what the
        session in between received does not come to A again."""
        for between in (B, X, Y):
            with self.subTest(between=self.sessions[between]):
                name = "back-%s" % between
                first = self.finished(name)
                self.woken(A, first)
                self.assertEqual(self.hand(between, "rt-" + name)[0], 0)
                doc = json.loads((self.root / "routes" / ("rt-%s.json" % name)).read_text())
                attempt = "att-%s-turn2" % name
                second = self.row(attempt, "rt-" + name, doc=doc, parent=between, registered_worker="1", launch_claimed="1",
                                  launch_started="1", execution_surface="registered-headless",
                                  launch_outcome="reaped-before-publish", parent_cwd=str(self.root / "worktree"),
                                  delivery_recipient_kind=parent_completion(self.sessions[between])["carrier"],
                                  **self.intent(attempt, True))
                self.completion(second, success=True)
                self.woken(between, second)
                self.assertEqual(self.hand(A, "rt-" + name, who=between)[0], 0)
                self.lease_ends()
                for sid in (A, between, A):
                    self.assertEqual(self.next(sid), "", sid)
                for meta in (first, second):
                    self.assertEqual((self.runner(meta), self.kept(meta)), ([], "acked"))

    def test_the_runners_message_still_unread_leaves_a_codex_window_that_hands_on(self):
        """A -> X -> C, or over a session of A's own harness: the runner's message waits in a Codex window's queue while
        its turn hands the route on. The next session is given the completion once and that window none."""
        from dispatch_recipient_receipt import receipt_marker
        codex = next(sid for sid in (B, X, Y) if self.sessions[sid] == "codex")
        meta = self.finished("onward")
        self.assertEqual(self.hand(codex, "rt-onward")[0], 0)
        record = pending.claim(self.jobs.parent, A, meta["delivery_id"], claim_owner="retained-rewake:x", lease_seconds=30.0)
        pending.mark_sent_ambiguous(self.jobs.parent, A, meta["delivery_id"], claim_owner="retained-rewake:x")
        text = "%s\n%s\n\n(runtime-from: runtime [?] Hearting runtime ; ref=%s)" % (
            sweep_module.COMPLETION_DELIVERY_HEADER, receipt_marker(record, A), "a" * 32)
        self._app_server(None, "thread/queue/add", {"threadId": codex, "clientUserMessageId": "delivery-peer-" + "a" * 32,
                                                    "input": [{"type": "text", "text": text}]})
        self.assertEqual(self.hand(C, "rt-onward", who=codex)[0], 0)
        self.assertEqual((self.queue[codex], self.kept(meta)), ([], "sent-ambiguous"))
        self.lease_ends()
        self.assertIn(meta["delivery_id"], self.next(C))
        self.assertEqual((self.next(C), self.next(codex)), ("", ""))

    def test_a_message_taken_out_of_a_codex_window_goes_there_again_when_the_route_comes_back(self):
        """A -> X -> C -> X before C was given it: the runner's message left X's queue unread with the first move, so
        nothing is on its way to X any more and the runner wakes the resting window with it once."""
        codex = next(sid for sid in (B, X, Y) if self.sessions[sid] == "codex")
        meta = self.finished("returned")
        self.assertEqual(self.hand(codex, "rt-returned")[0], 0)
        self.runner_sends(meta)
        self.assertEqual(len(self.queue[codex]), 1)
        self.assertEqual(self.hand(C, "rt-returned", who=codex)[0], 0)
        self.assertEqual(self.queue[codex], [])
        self.assertEqual(self.hand(codex, "rt-returned", who=C)[0], 0)
        for _round in range(3):
            self.lease_ends()
            self.runner_sends(meta)
            self.assertEqual(len(self.queue[codex]), 1)
        self.codex_reads(codex, hook=True)
        self.lease_ends()
        self.assertEqual([self.next(sid) for sid in (codex, C, A)], ["", "", ""])
        self.runner_sends(meta)
        self.assertEqual((self.kept(meta), self.queue.get(codex, [])), ("acked", []))

    def test_two_duties_for_one_completion_send_it_once(self):
        """The launching window's hook left the runner a duty and the hand-off left another. A receiver in a long turn
        has not read the first one's message when its lease ends: the other duty does not send a second. The runner's
        own send is real here, down to the sealed message."""
        for to in (B, X, Y):
            with self.subTest(to=self.sessions[to]):
                name = "duties-" + self.sessions[to]
                meta = self.running(name, **self.intent("att-" + name, True))
                peer_obligations.retain_registered_completion(self.jobs, meta["attempt_id"], A)
                self.assertEqual(self.hand(to, "rt-" + name)[0], 0)
                self.ends(meta)
                for _round in range(3):
                    self.assertEqual(self.runner_sends(meta), {A, to})
                    self.lease_ends()
                sent = [row for path in (self.root / "peer-state").rglob("*.json") if path.parent.name == "pending"
                        for row in [json.loads(path.read_text())] if (row.get("dispatch_notice") or {}).get("delivery_id") == meta["delivery_id"]]
                self.assertEqual([row["dispatch_notice"]["recipient_sid"] for row in sent], [to])

    def test_a_batch_still_unread_in_the_senders_queue_leaves_it_when_all_of_it_moved(self):
        """Two completions Codex holds as one unread message: moved together it leaves that queue, and stays while the
        sender still holds one of them."""
        if self.harness != "codex":
            self.skipTest("only Codex holds an unread message of its own")
        from dispatch_recipient_receipt import receipt_marker
        for moved in (2, 1):
            with self.subTest(moved=moved):
                self.queue.clear()
                metas = [self.finished("both-%d-%d" % (moved, number)) for number in range(2)]
                records = [pending.claim(self.jobs.parent, A, meta["delivery_id"], claim_owner="codex-native-queue",
                                         lease_seconds=30.0) for meta in metas]
                text = "AGENT_HARNESS_COMPLETION_V1\n{}\n" + "\n".join(receipt_marker(record, A) for record in records)
                self._app_server(None, "thread/queue/add", {"threadId": A, "clientUserMessageId": "delivery-batch",
                                                            "input": [{"type": "text", "text": text}]})
                self.assertEqual(self.hand(X, *["rt-both-%d-%d" % (moved, number) for number in range(moved)])[0], 0)
                self.assertEqual(len(self.queue[A]), 2 - moved)
                self.lease_ends()
                self.assertEqual([meta["delivery_id"] in given for given in [self.next(X)] for meta in metas], [True, moved == 2])

    def test_a_codex_receivers_courier_and_the_runner_do_not_both_send(self):
        """The hand-off leaves the runner a duty, and a Codex launch has a courier that follows a Codex receiver
        itself. While that courier's own duty is open the runner leaves the completion to it."""
        import dispatch_batch_obligations as couriers
        if self.harness != "codex":
            self.skipTest("only Codex has a courier process of its own")
        meta = self.finished("busy")
        args = argparse.Namespace(jobs=self.jobs, attempt_id=[meta["attempt_id"]], sealed_batch_id="batch-fixture",
                                  parent_attempt_id=None, parent_session_id=A)
        duty, _record = couriers.create(args)
        self.assertEqual(self.hand(B, "rt-busy")[0], 0)
        self.courier(meta)
        self.assertEqual(len(self.queue[B]), 1, "queued; the receiver is in a turn and has not read it")
        self.lease_ends()
        self.assertEqual(self._runner_wakes(meta), [])
        self.codex_reads(B, hook=True)
        self.courier(meta)
        self.assertEqual((self.kept(meta), self.next(B)), ("acked", ""))
        couriers.update(self.jobs, duty, state="complete")
        lost = self.finished("lost")
        self.assertEqual(self.hand(B, "rt-lost")[0], 0)
        self.assertEqual(self._runner_wakes(lost), [("codex", B)], "with no courier the runner sends it")


def _path_case(steps, abroad):
    def test(self):
        if abroad:                       # B's window is of the second harness and C's of the third
            self.sessions.update({B: OTHER_HARNESS[self.harness], B2: OTHER_HARNESS[self.harness],
                                  C: OTHER_HARNESS[OTHER_HARNESS[self.harness]]})
        self._walked_routes_report_once_to_their_last_holder(steps)
    return test


for _name, _steps in Cases.PATHS.items():
    for _abroad in (False, True):
        setattr(Cases, "test_path_%s%s" % (_name.replace("-", "_"), "_over_harnesses" if _abroad else ""),
                _path_case(_steps, _abroad))


class ClaudePair(Received, Cases, unittest.TestCase):
    harness = "claude"

    def test_a_second_sender_settles_what_it_received(self):
        """A -> B -> C: the record stays stored under A, and what B received is B's to settle after it hands on."""
        meta = self.carried("chain", "team")
        self.assertEqual(self.hand(B, "rt-chain")[0], 0)
        record = pending.claim(self.jobs.parent, A, "delivery-att-chain", claim_owner="carrier", lease_seconds=30.0)
        pending.mark_sent_ambiguous(self.jobs.parent, A, record["delivery_id"], claim_owner="carrier")
        self.assertEqual(self.boundary(B), [])                       # B's inbox names where the record is stored
        self.shown_to(B, record)
        self.assertEqual(self.hand(C, "rt-chain", who=B)[0], 0)
        self.assertEqual((self.boundary(B), self.state(meta), self.boundary(C, later=3600)), ([], "acked", []))

    def test_a_copy_the_shell_put_in_whose_turn_died_goes_to_the_receiver_once(self):
        """The runner typed the completion into A's resting window. A's hook recorded that it arrived, and the turn
        died before the model replied: nothing is typed there again, and after a hand-off the receiver has it once."""
        for to in (B, X, Y):
            for first in ("sender", "receiver", "runner"):
                name = "typed-%s-%s" % (self.sessions[to], first)
                with self.subTest(to=self.sessions[to], first=first):
                    meta = self.finished(name)
                    peer_obligations.retain_registered_completion(
                        self.jobs, meta["attempt_id"], A, meta["parent_completion_delivery"])
                    self.transcript(A).parent.mkdir(parents=True, exist_ok=True)
                    self.transcript(A).touch()
                    self.runner_sends(meta)
                    row, = self.copies(meta)
                    self.assertEqual(peer_message.receive_peer_message(row["text"], row["to"]), 0)
                    self.claude_says(A, {"type": "user", "sessionId": A, "message": {
                        "content": '\n\n<pasted_content id="1">\n%s\n</pasted_content id="1">\n' % row["text"]}}, died=True)
                    self.lease_ends()
                    self.runner_sends(meta)
                    self.assertEqual((self.next(A), len(self.copies(meta)), self.kept(meta)), ("", 1, "sent-ambiguous"))
                    self.assertEqual(self.hand(to, "rt-" + name)[0], 0)
                    self.assertEqual((self.looks(meta, to, first), self.kept(meta)), ([to], "acked"))

    def copies(self, meta):
        """The messages the runner sealed for this completion."""
        folder = peer_message._pending_dir()
        rows = [json.loads(path.read_text()) for path in folder.glob("*.json")]
        return [row for row in rows if meta["delivery_id"] in (row.get("refs") or ())]

    def test_a_receiver_that_looks_first_finds_the_senders_receipt(self):
        """A busy sender reads its wake long after the carrier's lease ended, so the receiver's own pass can come
        before the sender's next one. Claude's receipt is in the sender's transcript, which the runner already reads
        before it sends a moved result again; the receiver's hook asks the same."""
        for shown in (True, False):
            with self.subTest(shown=shown):
                meta = self.carried("late-%s" % shown, "team")
                self.wake(meta, shown=shown)
                self.assertEqual(self.hand(B, "rt-late-%s" % shown)[0], 0)
                self.assertEqual(self.boundary(B, later=3600), [] if shown else [meta["attempt_id"]])
                self.assertEqual(self.state(meta) == "acked", shown)
                self.transcript(A).unlink(missing_ok=True)


class CodexPair(Received, Cases, unittest.TestCase):
    harness = "codex"

    def claimed_once(self, name, step, read, app_server=None):
        """The courier claimed the completion once when ``step`` moves the route, so its next claim is the first look
        after it. ``read``: when A's thread took the message, if it did. ``app_server`` answers during the move."""
        meta = self.finished(name)
        self.courier(meta, every=15.0)
        self.assertEqual((len(self.queue[A]), pending.read(self.jobs.parent, A, meta["delivery_id"])["attempts"]), (1, 1))
        if read == "before":
            self.codex_reads(A)
        with mock.patch.object(queue, "_rpc", app_server or self._app_server):
            self._walk(step, [("rt-" + name, meta)])
        if read.startswith("after"):
            self.codex_reads(A, hook=read.endswith("hook"))
        self.lease_ends()
        self.courier(meta, every=15.0)
        self.assertEqual([len(self.queue.get(sid, ())) for sid in (A, B)], [0, 0 if read else 1])
        self.codex_reads(B, hook=True)
        self.assertEqual((self.kept(meta), self.next(A), self.next(B)), ("acked", "", ""))

    def test_a_completion_claimed_once_before_a_hand_off_that_could_settle_nothing(self):
        """``taking``: Codex is just starting the turn that takes the item, so its delete says no, and A reads it.
        ``unlisted``: that queue cannot be listed at the hand-off, and the unread item leaves it with the next claim."""
        def taking(path, method, params, **kwargs):
            return {"deleted": False} if method == "thread/queue/delete" else self._app_server(path, method, params, **kwargs)

        def unlisted(path, method, params, **kwargs):
            if method == "thread/queue/list":
                raise queue.QueueDeliveryError("queue-list-refused")
            return self._app_server(path, method, params, **kwargs)

        for name, read, app_server in (("taking", "after", taking), ("taking-hook", "after, hook", taking), ("unlisted", "", unlisted)):
            with self.subTest(case=name):
                self.queue.clear()
                self.claimed_once(name, "hand:B", read, app_server)

    def test_a_completion_claimed_once_and_read_before_a_clear(self):
        self.claimed_once("cleared", "clear:B", "before")

    def test_a_completion_claimed_once_and_unread_at_a_clear(self):
        self.claimed_once("cleared-unread", "clear:B", "")

    def test_what_the_runner_sends_while_a_hand_off_takes_the_old_copy_back_is_not_forgotten(self):
        """B2 is given the route while B's copy is still unread, and a runner pass sends B2 its own between the
        hand-off's look at the duties and its write: the duty keeps that message, so no later pass sends another."""
        listed = peer_obligations.ObligationStore.list
        for overlap in (False, True):
            with self.subTest(overlap=overlap):
                self.queue.clear()
                name, passes = "overlap-%s" % overlap, []
                meta = self.finished(name)
                self.assertEqual(self.hand(B, "rt-" + name)[0], 0)
                self.lease_ends()
                self.runner_sends(meta)
                self.assertEqual(len(self.queue[B]), 1)
                self.lease_ends()

                def listing(store, *args, **kwargs):
                    found = listed(store, *args, **kwargs)
                    if overlap and not passes and sys._getframe(1).f_code.co_name == "_has_completion":
                        passes.append(self.runner_sends(meta))
                    return found
                with mock.patch.object(peer_obligations.ObligationStore, "list", listing):
                    self.assertEqual(self.hand(B2, "rt-" + name, who=B)[0], 0)
                self.assertEqual(len(passes), overlap)
                for _pass in range(3):
                    self.lease_ends()
                    self.runner_sends(meta)
                self.assertEqual([len(self.queue.get(sid, ())) for sid in (B, B2)], [0, 1])

    def test_a_gate_raised_while_the_courier_runs_reaches_whoever_holds_the_route(self):
        """A stage of the running route asks the person (`workflow-supervisor.py gate --block`). The runner leaves a
        Codex holder's notices to the open courier, so that courier's own watch puts the question into the holder's
        queue: the launching thread's while it holds the route, the receiver's after a hand-off, once."""
        import dispatch_batch_obligations as couriers
        for holder in (A, B):
            with self.subTest(holder=holder):
                self.queue.clear()
                name = "gate-" + holder
                meta = self.team(name, transport="headless", execution_surface="registered-headless", launch_claimed="1",
                                 launch_started="1", unit="_kernel/owner", managed_sealed_batch_id="batch-" + name)
                args = argparse.Namespace(jobs=self.jobs, attempt_id=[meta["attempt_id"]], sealed_batch_id="batch-" + name,
                                          parent_attempt_id=None, parent_session_id=A)
                couriers.create(args)
                peer_obligations.retain_registered_completion(self.jobs, meta["attempt_id"], A)
                if holder != A:
                    self.assertEqual(self.hand(holder, "rt-" + name)[0], 0)
                self.asks_person(meta)
                self.assertEqual(self._runner_wakes(meta), [])
                watch = codex_completion.NoticeWatcher(argparse.Namespace(
                    **vars(args), interval=0.05, queue_socket=self.socket), {meta["attempt_id"]})
                for _pass in range(2):
                    for record, storage in watch._candidate_paths():
                        watch._one(record, storage_key=storage)
                    self.lease_ends()
                self.assertEqual([["human-gate" in item["input"][0]["text"] for item in self.queue.get(sid, ())] for sid in (A, B)],
                                 [[True], []] if holder == A else [[], [True]], list(watch.errors))


class OpenCodePair(Received, Cases, unittest.TestCase):
    harness = "opencode"


if __name__ == "__main__":
    unittest.main()
