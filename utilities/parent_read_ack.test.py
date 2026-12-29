#!/usr/bin/env python3
"""One result reaches its parent once: a parent's own read settles the delivery the carriers use.

Real route, commit, settlement and ledger (the terminal-transaction fixture), the real reading
commands in their own process, and each harness's real carrier code; only the native send surface
of Codex (its app-server socket) and the Claude hook's process ancestry are replaced.
"""

import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
import contextlib
import importlib.util
import io
import json
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(HERE))
import artifact_producer as PRODUCER  # noqa: E402
import capability_route_close as CLOSURE  # noqa: E402
import dispatch_completion_join as JOIN  # noqa: E402
import dispatch_pending_delivery as PENDING  # noqa: E402
import dispatch_supervision as SUPERVISION  # noqa: E402
import dispatch_terminal_commit as TERMINAL  # noqa: E402
from parent_next_directive import RUNTIME_READER_ENV  # noqa: E402


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


FIXTURE = _load("terminal_commit_fixture", HERE / "dispatch_terminal_commit.test.py")
PARENT = "fixture-parent"
KINDS = (("claude", "claude-parent-runtime"), ("codex", "codex-native-queue"),
         ("opencode", "opencode-turn"))
SESSION_ENV = {"claude": "CLAUDE_CODE_SESSION_ID", "codex": "CODEX_THREAD_ID",
               "opencode": "OPENCODE_SESSION_ID"}


_OWNERS = {}


def _build_owner(harness, kind, settled):
    """One owner that ended PASS, built once per process; tests put its ledger back instead."""
    case = FIXTURE.CarrierRecordApprovalTest()
    unittest.addModuleCleanup(case.doCleanups)
    compiler = FIXTURE.PRODUCER_FIXTURE.R
    compose = compiler.compose_route
    before = dict(os.environ)
    with mock.patch.object(compiler, "compose_route", lambda **kwargs: compose(
            **kwargs, work_request={"text": "Write the report.", "owner_harness": None})):
        fixture, _route, jobs, owner, meta = case._owner(harness, kind)
    jobs.parent.chmod(0o700)
    if settled:
        made = JOIN.ensure_completion_record(jobs, owner, {})
        assert made.path is not None, made
    route_file = Path(meta["owner_route_file"])
    built = SimpleNamespace(
        jobs=jobs, attempt=owner, meta=meta, route_file=route_file, artifacts=fixture.root,
        root=jobs.resolve().parent, environ=dict(os.environ), route_bytes=route_file.read_bytes(),
        ledger=jobs.parent / "ledger-as-built", unsettled=())
    if settled:
        shutil.copytree(built.root / "pending-delivery", built.ledger)
    else:   # a close writes the route, the cycle and the registry: keep the whole state
        kept = Path(tempfile.mkdtemp())
        unittest.addModuleCleanup(_empty, kept)
        built.unsettled = tuple((source, kept / str(index)) for index, source in enumerate(
            sorted({built.root, Path(built.artifacts).resolve()})))
        for source, copy in built.unsettled:
            shutil.copytree(source, copy, symlinks=True)
    os.environ.clear()
    os.environ.update(before)
    return built


def _empty(directory):
    """Remove everything below, sealed (read-only) revisions included."""
    for parent, _names, _files in os.walk(directory):
        os.chmod(parent, 0o700)
    for entry in Path(directory).iterdir():
        shutil.rmtree(entry) if entry.is_dir() and not entry.is_symlink() else entry.unlink()


class ParentReadFixture(unittest.TestCase):
    def owner(self, harness, kind, *, settled=True):
        """This harness's owner; `settled` closed its route and made its one pending record."""
        key = harness, settled
        if key not in _OWNERS:
            _OWNERS[key] = _build_owner(harness, kind, settled)
        built = _OWNERS[key]
        patch = mock.patch.dict(os.environ, built.environ, clear=True)
        patch.start()
        self.addCleanup(patch.stop)
        self.jobs, self.attempt, self.meta = built.jobs, built.attempt, built.meta
        self.route_file, self.artifacts, self.root = str(built.route_file), built.artifacts, built.root
        for source, copy in built.unsettled:
            _empty(source)
            shutil.copytree(copy, source, symlinks=True, dirs_exist_ok=True)
        built.route_file.write_bytes(built.route_bytes)
        if settled:
            shutil.rmtree(self.root / "pending-delivery", ignore_errors=True)
            shutil.copytree(built.ledger, self.root / "pending-delivery")

    def drop_record(self):
        PENDING.record_path(self.root, PARENT, self.meta["delivery_id"]).unlink()
        self.assertIsNone(self.record())

    def env(self, harness=None, session=PARENT, **extra):
        env = {key: value for key, value in os.environ.items()
               if key not in {*SESSION_ENV.values(), "CLAUDE_SESSION_ID", "CODEX_SESSION_ID"}
               and not key.startswith("AGENT_DISPATCH_")}
        env.update(AGENT_DISPATCH_JOBS=str(self.jobs), AGENT_ARTIFACT_ROOT=str(self.artifacts), **extra)
        if harness:
            env[SESSION_ENV[harness]] = session
        return env

    def command(self, name, *argv, env):
        done = subprocess.run([sys.executable, str(ROOT / name), *argv], cwd=self.jobs.parent,
                              env=env, text=True, capture_output=True, timeout=120)
        self.assertEqual(done.returncode, 0, done.stdout[-1500:] + done.stderr[-1500:])
        return done.stdout

    def read(self, way, env):
        """The parent runs one of its existing commands; returns what it printed."""
        route = ["--route", self.route_file]
        jobs = ["--jobs", str(self.jobs)]
        if way == "status":
            out = self.command("utilities/workflow-supervisor.py", "status", *route, *jobs, "--json", env=env)
            self.assertEqual(json.loads(out)["workflow_state"], "COMPLETE")
        elif way == "start":
            out = self.command("utilities/capability-route.py", "start", *route, *jobs, env=env)
            self.assertEqual(json.loads(out.splitlines()[-1])["state"], "completed", out[-800:])
        elif way == "close":
            out = self.command("utilities/capability-route.py", "close", *route, "--summary", "taken", env=env)
        else:
            out = self.command(way, *jobs, "--attempt-id", self.attempt, "--status", "all", env=env)
            self.assertIn("job_status=done", out)
        return out

    def record(self):
        return PENDING.read(self.root, PARENT, self.meta["delivery_id"])

    def notices(self):
        """Every supervision notice stored for the parent, by reason."""
        found = []
        for path in (self.root / "pending-delivery").glob("*/*.json"):
            receipt = json.loads(path.read_text())["receipt"]
            if receipt.get("kind") == "supervision":
                found.append(receipt["reason"])
        return sorted(found)

    def assert_retired(self, delivery_id):
        """A carrier that takes this stored notice finds it settled and does not send it."""
        from dispatch_notice_state import keep_claim
        identity = self.root, PARENT, delivery_id
        claimed = PENDING.claim(*identity, claim_owner="carrier", lease_seconds=30, jobs=self.jobs)
        self.assertFalse(keep_claim(*identity, claimed, "carrier", jobs=self.jobs))
        self.assertEqual(PENDING.read(*identity)["state"], "rejected")

    # Each harness's carrier, run once as its runtime runs it. Returns what it sent.
    def carry(self, harness):
        return getattr(self, "carry_" + harness)()

    def carry_claude(self):
        rewake = _load("rewake_carrier", ROOT / "hooks" / "dispatch-owner-rewake.py")
        launch = SimpleNamespace(jobs=self.jobs, attempt_id=self.attempt, session_id=PARENT)
        with mock.patch.object(rewake, "_incarnation_binding_matches", return_value=True), \
             mock.patch.object(rewake, "_recipient_decision", return_value=SimpleNamespace(allowed=True)):
            win = rewake._carrier_one_claim(launch, self.meta)
        if win is None:
            return []
        self.assertIsInstance(win, rewake.ClaimWin)
        for delivery_id, _record in win.members:
            PENDING.record_send(self.root, PARENT, delivery_id, source="hook", event_id="hook-1")
            PENDING.mark_sent_ambiguous(self.root, PARENT, delivery_id, claim_owner=win.claim_owner)
        return [delivery_id for delivery_id, _record in win.members]

    def carry_codex(self):
        observer = _load("codex_observer", HERE / "codex-managed-completion.py")
        sent = []

        def send(*_args, **kwargs):
            kwargs["before_add"]()
            sent.append(kwargs["message"])
            return {"status": "consumed", "turn_id": "turn-1", "turn_status": "completed"}

        args = SimpleNamespace(queue_socket=Path("/tmp/none.sock"), thread_id=PARENT, jobs=self.jobs,
                               timeout=10.0, delivery_retry_interval=0.01)
        receipt = self.record()["receipt"]
        with mock.patch.object(observer.codex_queue_delivery, "_rpc",
                               return_value={"thread": {"id": PARENT, "cwd": "/repo"}}), \
             mock.patch.object(observer.codex_queue_delivery, "send_at_least_once", side_effect=send), \
             mock.patch("peer_obligations.retain_registered_completion", return_value=True):
            result = observer.deliver_to_native_queue(args, receipt, {self.attempt})
        self.assertEqual(result["status"], "accepted", result)
        return sent

    def carry_opencode(self):
        done = subprocess.run(
            [sys.executable, str(HERE / "dispatch_session_sweep.py"), "deliver",
             "--recipient-kind", "opencode-turn", "--session", PARENT],
            input=json.dumps({"messages": []}), env=self.env("opencode"),
            text=True, capture_output=True, timeout=120)
        self.assertEqual(done.returncode, 0, done.stderr[-1500:])
        return [row["delivery_id"] for row in json.loads(done.stdout.splitlines()[-1])["records"]]


class ParentReadSettlesTheDeliveryTest(ParentReadFixture):
    def assert_read_once(self, harness):
        record = self.record()
        self.assertEqual((record["state"], record["acked_by"]),
                         ("acked", "parent-read:" + PARENT))
        self.assertEqual(self.carry(harness), [])
        after = self.record()
        self.assertEqual(after, record)
        self.assertEqual(after["timestamp_provenance"]["observed_send_count"], 0)
        print(f"measured parent={harness}: sends=0 acks=1 by={after['acked_by']}", flush=True)

    def assert_owed_once(self, harness):
        """The parent saw that the work ended, not its result: the completion still comes, once."""
        record = self.record()
        self.assertEqual((record["state"], record.get("acked_by")), ("pending", None))
        self.assertEqual(len(self.carry(harness)), 1)
        self.assertEqual(self.carry(harness), [])
        print(f"measured no-result-shown parent={harness}: record=pending sends=1", flush=True)

    def test_a_status_of_a_finished_route_leaves_the_result_owed(self):
        for harness, kind in KINDS:
            with self.subTest(parent=kind):
                self.owner(harness, kind)
                self.read("status", self.env(harness))
                self.assert_owed_once(harness)

    def test_a_harvest_that_prints_no_verdict_leaves_the_result_owed(self):
        # Neither command inspects an OpenCode worker's result: only its registry row is printed.
        for command in ("adapters/opencode/bin/dispatch-harvest.py", "utilities/dispatch-harvest.py"):
            with self.subTest(command=command):
                self.owner("opencode", "opencode-turn")
                self.assertNotIn("terminal_verdict=", self.read(command, self.env("opencode")))
                self.assert_owed_once("opencode")
        with self.subTest(result="unreadable"):
            self.owner("claude", "claude-parent-runtime")
            log = Path(self.meta["log_file"])
            aside = log.rename(log.with_suffix(".aside"))
            self.addCleanup(aside.rename, log)
            self.assertIn("terminal_verdict=-", self.read("utilities/dispatch-harvest.py", self.env("claude")))
            self.assertEqual(self.record()["state"], "pending")

    def test_after_the_parents_start_no_carrier_brings_the_result_again(self):
        for harness, kind in KINDS:
            with self.subTest(parent=kind):
                self.owner(harness, kind)
                self.read("start", self.env(harness))
                self.assert_read_once(harness)

    def test_after_the_parents_harvest_no_carrier_brings_the_result_again(self):
        ways = {"claude": "utilities/dispatch-harvest.py", "codex": "adapters/codex/bin/dispatch-harvest.py"}
        for harness, kind in KINDS:
            if harness in ways:
                with self.subTest(parent=kind):
                    self.owner(harness, kind)
                    out = self.read(ways[harness], self.env(harness))
                    self.assertIn("terminal_verdict=PASS", out)
                    self.assertNotIn("artifact_path_b64=-", out)
                    self.assert_read_once(harness)

    def test_a_result_nobody_read_is_still_brought_once(self):
        for harness, kind in KINDS:
            with self.subTest(parent=kind):
                self.owner(harness, kind)
                self.assertEqual(len(self.carry(harness)), 1)
                self.assertEqual(self.carry(harness), [])

    def test_a_read_before_the_record_exists_leaves_none_to_arrive_later(self):
        # The 2026-12-21 order: the parent went on first, the record was made afterwards.
        for harness, kind in KINDS:
            with self.subTest(parent=kind):
                self.owner(harness, kind)
                self.drop_record()
                JOIN.acknowledge_parent_read(self.jobs, {self.attempt}, environ=self.env(harness))
                self.assert_read_once(harness)

    def test_only_the_parent_session_itself_is_a_reader(self):
        import session_identity
        self.owner("claude", "claude-parent-runtime")
        # A dispatched worker inherits the session id of the parent that launched it.
        self.read("start", self.env("claude", AGENT_DISPATCH_CHILD="1"))
        self.assertEqual(self.record()["state"], "pending")
        for reader, env in {
                "another session": self.env("claude", session="another-session"),
                "no session": self.env(),
                "a worker": self.env("claude", AGENT_DISPATCH_CHILD="1"),
                "a worker's attempt": self.env("claude", AGENT_DISPATCH_ATTEMPT_ID="att-worker"),
                "runtime code": self.env("claude", **{RUNTIME_READER_ENV: "1"})}.items():
            with self.subTest(reader=reader):
                self.assertEqual(JOIN.acknowledge_parent_read(self.jobs, {self.attempt}, environ=env), [])
                self.assertEqual(self.record()["state"], "pending")
        sub_session = session_identity.SessionIdentity(
            "claude", PARENT, "x", "sole", native_session_id="native-child")
        with mock.patch.object(session_identity, "identity", return_value=sub_session):
            self.assertEqual(JOIN.acknowledge_parent_read(self.jobs, {self.attempt}, environ={}), [])
        self.assertEqual(JOIN.acknowledge_parent_read(self.jobs, {self.attempt}, environ=self.env("claude")),
                         [self.meta["delivery_id"]])

    def test_a_read_settles_a_delivery_a_carrier_already_holds(self):
        for state in ("claimed", "sent-ambiguous"):
            with self.subTest(state=state):
                self.owner("claude", "claude-parent-runtime")
                identity = self.root, PARENT, self.meta["delivery_id"]
                PENDING.claim(*identity, claim_owner="carrier", lease_seconds=30)
                if state == "sent-ambiguous":
                    PENDING.mark_sent_ambiguous(*identity, claim_owner="carrier")
                JOIN.acknowledge_parent_read(self.jobs, {self.attempt}, environ=self.env("claude"))
                self.assertEqual(self.record()["acked_by"], "parent-read:" + PARENT)

    def test_a_start_receipt_names_the_results_it_carries(self):
        import start_receipt
        proven = {"terminal_owner_attempt_id": "att-closed"}
        for receipt, expected in (
                ({"state": "completed", "outcome": proven}, {"att-closed"}),
                ({"state": "needs-attention", "outcome": proven}, set()),
                ({"state": "needs-attention", "result": {
                    "attempt_id": "att-blocked", "required_action": "inspect-done-failure"}}, {"att-blocked"}),
                ({"state": "needs-attention", "reason": "owner-settlement-pending", "result": {
                    "attempt_id": "att-unsettled", "required_action": "finish-workflow"}}, set()),
                ({"state": "needs-interview", "frame_results": [
                    {"attempt_id": "a", "required_action": "advance-completed"},
                    {"attempt_id": "b", "required_action": "advance-completed"}]}, {"a", "b"}),
                ({"state": "running", "owner_attempt_id": "att-live"}, set())):
            with self.subTest(receipt=receipt), \
                 mock.patch.object(JOIN, "acknowledge_parent_read") as acknowledge:
                start_receipt.acknowledge_read(receipt, "jobs.log")
                self.assertEqual({aid for aid in acknowledge.call_args.args[1] if aid}, expected)

    def test_a_partly_read_codex_batch_stays_valid_for_its_observer(self):
        self.owner("codex", "codex-native-queue")
        JOIN.acknowledge_parent_read(self.jobs, {self.attempt}, environ=self.env("codex"))
        self.assertIsNotNone(JOIN.acknowledged_attempt_receipt(
            self.jobs, self.attempt, recipient_sid=PARENT, parent_completion_delivery="codex-native-queue"))

    def test_runtime_code_that_runs_start_says_it_is_the_reader(self):
        # A runtime-run `start` carries the parent's session id; its receipt never reaches the parent.
        runs_start = re.compile(r'capability-route\.py"?\)[^\n]*,\s*"start"|"start", "--route"')
        found = set()
        for path in sorted(HERE.glob("*.py")):
            if path.name.endswith(".test.py") or "fixture" in path.name or path.name.startswith("harness_behavior"):
                continue
            text = path.read_text(encoding="utf-8")
            if runs_start.search(text) and "subprocess" in text:
                found.add(path.name)
                if path.name not in {"parent_next_directive.py", "resource-runner.py"}:
                    self.assertIn("RUNTIME_READER_ENV: \"1\"", text, path.name)
        # `parent_next_directive` prints the command; `resource-runner` hands it to the supervisor's
        # `_start_successor`, which marks it.
        self.assertLessEqual({"capacity_auto_resume.py", "session_route_resume.py",
                              "dispatch-orphan-watch.py"}, found)
        supervisor = (HERE / "workflow-supervisor.py").read_text(encoding="utf-8")
        self.assertEqual(supervisor.count("RUNTIME_READER_ENV: \"1\""), 2)


class ParentCloseTest(ParentReadFixture):
    """The parent closes the route before its owner's completion is settled (rt-302243e3, rt-49016c0a).

    That closure names no completion. The settlement met it as another owner's: it stopped, no record
    was made, and a `closure-blocked` notice could follow days later."""

    AXES = ("terminal_commit_id", "terminal_owner_attempt_id", "producer_binding_digest", "terminal_marker_digest")

    def outcome(self):
        return json.loads(CLOSURE.outcome_path(self.route_file).read_text())

    def close_first(self, **by):
        """What the parent's `close` records when the completion cannot be settled at that moment."""
        route = json.loads(Path(self.route_file).read_text())
        closed, created = CLOSURE.close_route(route, self.route_file, None, "taken", jobs=self.jobs,
                                              record_parent_acceptance=True, **by)
        self.assertTrue(created and closed["terminal_gate_proven"], closed)
        self.assertFalse(set(self.AXES) & set(closed))
        return closed

    def assert_converged(self, closed, notices=()):
        """The one closure stays the parent's and now names the owner's completion too."""
        named = self.outcome()
        self.assertEqual({key: named[key] for key in closed}, closed)
        self.assertEqual(set(named) - set(closed), set(self.AXES))
        self.assertEqual(named["terminal_owner_attempt_id"], self.attempt)
        self.assertEqual(self.state().state, "complete")
        self.assertEqual(self.notices(), list(notices))

    def state(self):
        row = JOIN.exact_attempt_row(self.jobs, self.attempt)
        return TERMINAL.owner_completion_state(self.jobs, row.status, row.metadata)

    def test_closing_a_finished_route_takes_its_result_instead_of_blocking_it(self):
        for harness, kind in KINDS:
            with self.subTest(parent=kind):
                self.owner(harness, kind, settled=False)
                self.read("close", self.env(harness))
                record = self.record()
                self.assertEqual((record["state"], record["acked_by"]), ("acked", "parent-read:" + PARENT))
                closed = self.outcome()
                self.assertEqual((closed["summary"], closed["closed_by_session"]), ("taken", PARENT))
                self.assert_converged({key: value for key, value in closed.items() if key not in self.AXES})
                self.assertEqual(self.carry(harness), [])

    def test_a_completion_settled_after_the_parents_close_is_quiet(self):
        for harness, kind in KINDS:
            with self.subTest(parent=kind):
                self.owner(harness, kind, settled=False)
                live = SimpleNamespace(state="live", reason="attempt-process-group-live")
                with mock.patch.object(TERMINAL.dispatch_contract, "attempt_process_quiescence",
                                       return_value=live):   # not settled yet: the read leaves no ack behind
                    self.assertEqual(JOIN.acknowledge_parent_read(
                        self.jobs, {self.attempt}, environ=self.env(harness)), [])
                self.assertIsNone(self.record())
                closed = self.close_first(closed_by_session=PARENT)
                made = JOIN.ensure_completion_record(self.jobs, self.attempt, {})   # the waiting carrier's call
                self.assertIsNotNone(made.path, made)
                self.assert_converged(closed)
                record = self.record()
                self.assertEqual((record["state"], record["acked_by"]), ("acked", "parent-read:" + PARENT))
                self.assertEqual(self.carry(harness), [])
                print(f"measured closed-first parent={harness}: sends=0 acks=1 notices=0", flush=True)

    def test_a_close_by_another_session_leaves_the_completion_owed(self):
        self.owner("claude", "claude-parent-runtime", settled=False)
        closed = self.close_first(closed_by_session="another-session")
        self.assertIsNotNone(JOIN.ensure_completion_record(self.jobs, self.attempt, {}).path)
        self.assert_converged(closed)
        self.assertEqual(self.record()["state"], "pending")
        self.assertEqual(len(self.carry("claude")), 1)

    def test_a_close_before_the_result_was_proven_leaves_a_later_completion_owed(self):
        self.owner("claude", "claude-parent-runtime", settled=False)
        route = json.loads(Path(self.route_file).read_text())
        markers = list(CLOSURE.completion_dir(route["route_id"], jobs=self.jobs).glob("*.json"))
        self.assertTrue(markers)
        for marker in markers:
            marker.rename(marker.with_suffix(".aside"))
        self.read("close", self.env("claude"))
        self.assertIs(self.outcome()["terminal_gate_proven"], False)
        for marker in markers:
            marker.with_suffix(".aside").rename(marker)
        self.assertIsNotNone(JOIN.ensure_completion_record(self.jobs, self.attempt, {}).path)
        promoted = self.outcome()
        self.assertIs(promoted["terminal_gate_proven"], True)
        self.assertNotIn("closed_by_session", promoted)
        self.assertEqual(self.record()["state"], "pending")
        self.assertEqual(len(self.carry("claude")), 1)

    def test_a_settlement_an_earlier_release_refused_goes_on(self):
        # rt-49016c0a: the settlement stopped at `claimed`, and the closure does not say who closed it.
        for goes_on, sends in (("a carrier", 1), ("the parent's harvest", 0)):
            with self.subTest(goes_on=goes_on):
                self.owner("claude", "claude-parent-runtime", settled=False)
                closed = self.close_first()
                with mock.patch.object(CLOSURE, "closes_same_results", return_value=False):
                    self.assertIsNone(JOIN.ensure_completion_record(self.jobs, self.attempt, {}).path)
                    self.assertEqual((self.state().state, self.state().reason),
                                     ("blocked", "route-close-outcome-conflict"))
                told, = (path.stem for path in (self.root / "pending-delivery").glob("*/*.json"))
                self.assertEqual((self.state().state, self.state().reason), ("pending", "claimed"))
                if sends:   # nobody is known to have read the result: it is brought once
                    self.assertIsNotNone(JOIN.ensure_completion_record(self.jobs, self.attempt, {}).path)
                else:
                    self.read("utilities/dispatch-harvest.py", self.env("claude"))
                self.assert_converged(closed, ["workflow-completion-pending"])   # the refusal's own, none new
                self.assert_retired(told)
                self.assertEqual(len(self.carry("claude")), sends)
                self.assertEqual(self.carry("claude"), [])

    def seal_first(self, **by):
        """The parent closed the route and sealed its cycle before the completion was settled."""
        closed = self.close_first(**by)
        route = json.loads(Path(self.route_file).read_text())
        binding = TERMINAL.load_producer_binding(artifact_root=self.artifacts, route_id=route["route_id"],
                                                 owner_attempt_id=self.attempt).binding
        PRODUCER.finalize(self.artifacts, cycle_id=binding["cycle_id"], jobs=self.jobs)
        self.assertEqual(self.sealed(binding), ["already-sealed", "already-sealed"])
        return closed, binding

    def sealed(self, binding):
        """What the sealed cycle's own check says, on its live and on its recorded reading."""
        found = []
        for check in (PRODUCER.verify_finalized_cycle, PRODUCER.observe_finalized_cycle):
            try:
                found.append(check(self.artifacts, cycle_id=binding["cycle_id"], expected_binding=binding)["status"])
            except PRODUCER.ProducerError as exc:
                found.append(f"{exc.code}: {exc.detail}")
        return found

    def test_a_closure_already_sealed_is_never_written_again(self):
        for harness, kind in KINDS:
            with self.subTest(parent=kind):
                self.owner(harness, kind, settled=False)
                _closed, binding = self.seal_first(closed_by_session=PARENT)
                path = CLOSURE.outcome_path(self.route_file)
                before = path.read_bytes()
                made = JOIN.ensure_completion_record(self.jobs, self.attempt, {})
                self.assertIsNotNone(made.path, made)
                self.assertEqual(path.read_bytes(), before)
                self.assertEqual((self.state().state, self.notices()), ("complete", []))
                self.assertEqual(self.sealed(binding), ["already-sealed", "already-sealed"])
                record = self.record()
                self.assertEqual((record["state"], record["acked_by"]), ("acked", "parent-read:" + PARENT))
                row = JOIN.exact_attempt_row(self.jobs, self.attempt)
                self.assertEqual(TERMINAL.settle_owner_completion(self.jobs, row.status, row.metadata).result,
                                 "completed")
                self.assertEqual(path.read_bytes(), before)

    def test_a_sealed_closure_an_earlier_release_named_still_settles(self):
        # rt-302243e3, rt-ff9e412a: releases from v4.130.2 added the names after the seal, and the
        # settlement stopped at `route-closed` over the digest it had moved itself.
        self.owner("claude", "claude-parent-runtime", settled=False)
        closed, binding = self.seal_first()
        row = JOIN.exact_attempt_row(self.jobs, self.attempt)
        request = TERMINAL._completion_request(self.jobs, row.status, row.metadata)
        stopped = TERMINAL.settle_terminal_commit(request, TERMINAL.TerminalCommitServices(crash_after="close-after"))
        self.assertEqual(stopped.detail, "crash-after-close")
        state = json.loads(TERMINAL._commit_state_path(request).read_text())
        self.assertEqual(state["state"], "route-closed")
        path = CLOSURE.outcome_path(self.route_file)
        named = {**closed, "terminal_commit_id": state["terminal_commit_id"],
                 "terminal_owner_attempt_id": self.attempt,
                 "producer_binding_digest": state["producer_binding_digest"],
                 "terminal_marker_digest": state["terminal_marker_digest"]}
        for change in ({"summary": "another"}, {"head_commit": "0" * 40}, {"closed_at": "2026-12-23T00:00:00Z"},
                       {"another": "name"}):
            with self.subTest(change=change):
                CLOSURE.atomic_write(path, {**named, **change})
                self.assertEqual(self.sealed(binding), [
                    "already-sealed-mismatch: completion-evidence",
                    "already-sealed-mismatch: historical-completion-evidence"])
                self.assertIsNone(JOIN.ensure_completion_record(self.jobs, self.attempt, {}).path)
                self.assertNotEqual(self.state().state, "complete")
        CLOSURE.atomic_write(path, named)
        before = path.read_bytes()
        self.assertEqual(self.sealed(binding), ["already-sealed", "already-sealed"])
        self.assertIsNotNone(JOIN.ensure_completion_record(self.jobs, self.attempt, {}).path)
        self.assertEqual(self.state().state, "complete")
        self.assertEqual(path.read_bytes(), before)

    def test_a_close_over_another_executions_result_still_stops_the_settlement(self):
        self.owner("claude", "claude-parent-runtime", settled=False)
        self.close_first(closed_by_session=PARENT)
        path = CLOSURE.outcome_path(self.route_file)
        for change in ({"marker_digest": "0" * 64}, {"marker_digest": None}):
            with self.subTest(change=change):
                other = self.outcome()
                for row in other["terminal_gates"].values():
                    row.update(change)
                path.write_text(json.dumps(other))
                self.assertIsNone(JOIN.ensure_completion_record(self.jobs, self.attempt, {}).path)
                self.assertEqual((self.state().state, self.state().reason),
                                 ("blocked", "route-close-outcome-conflict"))
                self.assertEqual(self.outcome(), other)
                self.assertIsNone(self.record())


class ClosureJudgedAgainTest(ParentReadFixture):
    REASONS = ("workflow-completion-pending", "closure-blocked")

    def finish(self, how):
        """End this owner's completion delivery one way."""
        identity = self.root, PARENT, self.meta["delivery_id"]
        if how == "expired":
            PENDING.expire_if_due(*identity, actor=PENDING.EXPIRY_ACTOR, reason="recipient-session-gone")
            return
        PENDING.claim(*identity, claim_owner="fixture", lease_seconds=30)
        PENDING.ack(*identity, acked_by="fixture")
        if how == "pruned":
            path = PENDING.record_path(*identity)
            os.utime(path, (1, 1))   # past retention: the ordinary bounded prune takes it
            PENDING.prune_bounded(self.root)
            self.assertFalse(path.exists())
            self.assertTrue(PENDING.tombstone_path(path).is_file())

    def test_a_finished_delivery_gets_no_new_closure_notice(self):
        for harness, kind in KINDS:
            for how in ("acked", "expired", "pruned"):
                with self.subTest(parent=kind, delivery=how):
                    self.owner(harness, kind)
                    self.finish(how)
                    for reason in self.REASONS:
                        self.assertEqual(SUPERVISION.materialize(self.jobs, {self.attempt}, reason=reason), [])
                    self.assertEqual(self.notices(), [])

    def test_an_owed_delivery_keeps_its_one_closure_notice(self):
        for harness, kind in KINDS:
            for reason in self.REASONS:
                with self.subTest(parent=kind, reason=reason):
                    self.owner(harness, kind)
                    for _ in range(3):
                        SUPERVISION.materialize(self.jobs, {self.attempt}, reason=reason)
                    self.assertEqual(self.notices(), [reason])

    def test_a_blocked_join_over_a_finished_delivery_writes_nothing(self):
        self.owner("claude", "claude-parent-runtime")
        self.finish("acked")
        row = JOIN.exact_attempt_row(self.jobs, self.attempt)
        child = JOIN.ChildRow(order=0, status="done", slug="owner", attempt_id=self.attempt,
                              raw=row.raw, metadata=row.metadata)
        with mock.patch.object(TERMINAL, "owner_completion_state",
                               return_value=TERMINAL.CompletionState("blocked", "route-close-outcome-conflict")):
            receipt = JOIN._join_snapshot(
                jobs=self.jobs, initial=[child], refresh=lambda _attempts: [child],
                identity={"parent_attempt_id": self.attempt}, interval=0.01, timeout=5.0,
                liveness_command=None, liveness_probe_timeout=1.0, env=None,
                observation_jobs=self.jobs)
        self.assertEqual(receipt["state"], "ready")
        self.assertEqual(self.notices(), [])

    def settle_again(self, times=3):
        for _ in range(times):
            row = JOIN.exact_attempt_row(self.jobs, self.attempt)
            with contextlib.redirect_stderr(io.StringIO()):
                TERMINAL.settle_owner_completion(self.jobs, row.status, row.metadata)

    def test_a_vanished_route_file_after_delivery_never_writes_to_the_parent(self):
        # att-5194bbe4: a scratch route under /tmp was delivered, a reboot removed its file, and
        # settling it again told the parent its closure was pending.
        for harness, kind in KINDS:
            for how in ("acked", "pruned"):
                with self.subTest(parent=kind, delivery=how):
                    self.owner(harness, kind)
                    self.finish(how)
                    Path(self.route_file).unlink()
                    self.settle_again()
                    self.assertEqual(self.notices(), [])

    def test_a_vanished_route_file_before_delivery_is_told_once(self):
        self.owner("opencode", "opencode-turn")
        self.drop_record()
        Path(self.route_file).unlink()
        self.settle_again()
        self.assertEqual(self.notices(), ["workflow-completion-pending"])

    def test_a_notice_written_before_this_rule_is_retired_instead_of_delivered(self):
        for harness, kind in KINDS:
            with self.subTest(parent=kind):
                self.owner(harness, kind)
                with mock.patch.object(JOIN, "completion_delivery_finished", return_value=False):
                    notice, = SUPERVISION.materialize(
                        self.jobs, {self.attempt}, reason="workflow-completion-pending")
                self.finish("pruned")
                Path(self.route_file).unlink()
                self.assert_retired(notice["delivery_id"])


if __name__ == "__main__":
    unittest.main()
