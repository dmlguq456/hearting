#!/usr/bin/env python3
"""Tests for the one-shot Claude interactive owner completion bridge."""

from __future__ import annotations
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])

import ast
import contextlib
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys
import inspect
import time
import tempfile
import unittest
from unittest import mock


MODULE_PATH = Path(__file__).with_name("dispatch-owner-rewake.py")
ROOT = MODULE_PATH.parents[1]
sys.path.insert(0, str(ROOT / "tools"))
sys.path.append(str(Path(__file__).resolve().parents[1] / "utilities"))  # split_module_fixture
from split_module_fixture import patch_split  # noqa: E402
# A holder that is provably dead *from this process's own PID namespace*:
# pid 4194304 is above Linux's pid_max, so `/proc/<pid>` never exists, and
# the namespace is ours so the hook may judge it (a holder recorded from
# another namespace is unobservable and counts as alive -- top review M3).
DEAD_HOLDER = ["4194304", "0", os.readlink(f"/proc/{os.getpid()}/ns/pid")]
SPEC = importlib.util.spec_from_file_location("dispatch_owner_rewake", MODULE_PATH)
assert SPEC is not None and SPEC.loader is not None
rewake = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = rewake
SPEC.loader.exec_module(rewake)
FIXTURE_PROCESSES_SPEC = importlib.util.spec_from_file_location(
    "dispatch_fixture_processes", ROOT / "tools/fixture_processes.py"
)
assert FIXTURE_PROCESSES_SPEC is not None and FIXTURE_PROCESSES_SPEC.loader is not None
fixture_processes = importlib.util.module_from_spec(FIXTURE_PROCESSES_SPEC)
FIXTURE_PROCESSES_SPEC.loader.exec_module(fixture_processes)

_JOIN_PATH = Path(__file__).resolve().parents[1] / "utilities" / "dispatch_completion_join.py"
_JOIN_SPEC = importlib.util.spec_from_file_location("dispatch_completion_join", _JOIN_PATH)
assert _JOIN_SPEC is not None and _JOIN_SPEC.loader is not None
JOIN = importlib.util.module_from_spec(_JOIN_SPEC)
sys.modules[_JOIN_SPEC.name] = JOIN
_JOIN_SPEC.loader.exec_module(JOIN)


def _gate_authority(jobs, recipient, delivery_id):
    """An outstanding receipt alone is not proof that a human gate exists."""
    from route_identity import route_hash
    from workflow_state import WorkflowLedger
    from dispatch_contract import parse_registry_metadata
    record = rewake.pending_delivery.read(jobs.parent, recipient, delivery_id)
    child = record["receipt"]["children"][0]
    Path(child["reason"]).write_text("{}")
    aid = child["attempt_id"]
    route = {"route_id": record["route_id"], "nodes": [{"id": record["route_node"],
        "continuation": {"kind": "human-gate", "gate": "frame-review"}}]}
    route["route_hash"] = route_hash(route)
    path = jobs.parent / (route["route_id"] + ".json")
    path.write_text(json.dumps(route))
    lines = jobs.read_text().splitlines()
    found = False
    for index, line in enumerate(lines):
        fields = line.split("\t")
        meta = parse_registry_metadata(fields[5])
        if meta.get("attempt_id") != aid:
            continue
        found = True
        meta.update(route_file=str(path), route_id=route["route_id"], route_hash=route["route_hash"])
        fields[5] = ",".join(k+"="+v for k,v in meta.items())
        lines[index] = "\t".join(fields)
    if not found:
        lines.append("now\tdone\t/r\t/w\tgate\t" + ",".join(f"{k}={v}" for k,v in dict(
            attempt_id=aid, parent_sid=recipient, route_file=str(path), route_id=route["route_id"],
            route_hash=route["route_hash"]).items()))
    jobs.write_text("\n".join(lines) + "\n")
    journal = WorkflowLedger(route["route_id"], route["route_hash"], jobs=jobs).journal_path
    journal.parent.mkdir(parents=True, exist_ok=True)
    journal.write_text(json.dumps({"workflow_state": "BLOCKED_HUMAN_GATE", "evidence": {
        "gate": "frame-review", "artifact": child["reason"], "delivery": str(
            rewake.pending_delivery.record_path(jobs.parent, recipient, delivery_id))}}) + "\n")


def _wait_for_attempt_bridge_states() -> frozenset[str]:
    """Walk the module source for every state literal `wait_for_attempt`
    can hand to `classified_receipt`/`emit_receipt`. Reading the AST instead
    of hardcoding the list means a new bridge state added to the function
    later is picked up by the exhaustive sweep automatically (A47-1)."""

    tree = ast.parse(MODULE_PATH.read_text(encoding="utf-8"))
    states: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name == "wait_for_attempt":
            for inner in ast.walk(node):
                if isinstance(inner, ast.Return) and isinstance(inner.value, ast.Tuple):
                    first = inner.value.elts[0]
                    if isinstance(first, ast.Constant) and isinstance(first.value, str):
                        states.add(first.value)
    return frozenset(states)


class ReplacementCarrierTest(unittest.TestCase):
    def test_authority_requires_native_binding_and_current_arm_holder(self):
        with tempfile.TemporaryDirectory() as directory:
            jobs = Path(directory) / "jobs.log"
            jobs.write_text("")
            claim = rewake.ArmClaim(Path(directory) / "arm.json", "att-old", "sid", 1, ("7", "8", "ns"))
            launch = rewake.Launch("att-old", jobs, "sid")
            held = {"holder": list(claim.holder), "state": "waiting", "attempt_id": "att-old", "session_id": "sid"}
            metadata = {**rewake.REGISTRY_DEPTH1_START, "parent_sid": "sid", "worker_type": "owner"}
            with mock.patch.object(rewake, "_trusted_jobs", return_value=jobs), \
                 mock.patch.object(rewake, "_read_arm", return_value=held), \
                 mock.patch.object(rewake, "_process_identity", return_value=claim.holder), \
                 mock.patch.object(rewake, "_incarnation_binding_matches", return_value=True) as native:
                self.assertTrue(rewake.replacement_authority(launch, claim, jobs, "att-old", metadata))
                self.assertFalse(rewake.replacement_authority(launch, claim, jobs, "att-old", dict(metadata, parent_sid="foreign")))
                held["state"] = "ended"
                self.assertFalse(rewake.replacement_authority(launch, claim, jobs, "att-old", metadata))
                held["state"] = "waiting"
                native.return_value = False
                self.assertFalse(rewake.replacement_authority(launch, claim, jobs, "att-old", metadata))
                # RV-OWNS-TRI: an unreadable lineage is neither authority nor a refusal; the
                # replacement waits for the same command.
                native.return_value = True
                with mock.patch.object(rewake.seat_handover, "owns", return_value=None), \
                        self.assertRaises(rewake.DispatchContractError) as waiting:
                    rewake.replacement_authority(launch, claim, jobs, "att-old", metadata)
                self.assertEqual((waiting.exception.reason, waiting.exception.next_action),
                                 ("handover-unreadable", "same-command"))

    def test_an_unreadable_lineage_is_not_reported_as_another_session(self):
        with tempfile.TemporaryDirectory() as directory:
            jobs = Path(directory) / "jobs.log"
            jobs.write_text("")
            existing = {"schema": rewake.ARM_SCHEMA, "attempt_id": "att-old", "session_id": "sid",
                        "holder": ["1", "2", "ns"], "state": "waiting", "arms": 1}
            metadata = {**rewake.REGISTRY_DEPTH1_START, "parent_sid": "sid", "worker_type": "owner"}
            with mock.patch.object(rewake, "_row_metadata", return_value=metadata), \
                    mock.patch.object(rewake.seat_handover, "owns", return_value=None):
                self.assertEqual(rewake._reclaim_refusal(existing, jobs, "sid"), "handover-unreadable")
            with mock.patch.object(rewake, "_row_metadata", return_value=metadata), \
                    mock.patch.object(rewake.seat_handover, "owns", return_value=False):
                self.assertEqual(rewake._reclaim_refusal(existing, jobs, "sid"), "foreign-session")
            # RV-BC-P1B: a successor seat re-arming (arm by sid, caller sid-B) reads
            # an unreadable lineage as unknown too, not as another session.
            with mock.patch.object(rewake, "_row_metadata", return_value=metadata), \
                    mock.patch.object(rewake.seat_handover, "owns", return_value=None):
                self.assertEqual(rewake._reclaim_refusal(existing, jobs, "sid-B"), "handover-unreadable")
            with mock.patch.object(rewake, "_row_metadata", return_value=metadata), \
                    mock.patch.object(rewake.seat_handover, "owns", return_value=False):
                self.assertEqual(rewake._reclaim_refusal(existing, jobs, "sid-B"), "foreign-session")

    def test_restarted_carrier_follows_same_registered_successor(self):
        import dispatch_replacement as replacement
        jobs = Path("/tmp/jobs.log")
        source = rewake.Launch("att-old", jobs, "sid")
        claim = rewake.ArmClaim(Path("/tmp/old.json"), "att-old", "sid", 2, ("7", "8", "ns"))
        target = rewake.ArmClaim(Path("/tmp/new.json"), "att-new", "sid", 2, claim.holder)
        edge = {"original_attempt_id": "att-old", "replacement_attempt_id": "att-new"}
        from types import SimpleNamespace
        with mock.patch.object(replacement, "advance_batch", return_value=({"att-new"}, [edge], [])), \
             mock.patch.object(rewake, "current_attempt_row", return_value=SimpleNamespace(status="open", metadata={"launch_claimed": "1"})), \
             mock.patch.object(rewake, "claim_arm", return_value=target):
            launch, held = rewake.follow_replacement(source, claim)
            self.assertEqual(launch.attempt_id, "att-new")
            self.assertEqual(held.predecessors, (claim,))


    def test_replacement_unknown_boundaries_keep_active_pair_deadline_and_predecessors(self):
        for hops in (1, 2):
            for boundary in ("gate", "terminal", "claim", "output"):
                for outcome in ("recover", "moved", "timeout"):
                    with self.subTest(hops=hops, boundary=boundary, outcome=outcome):
                        self._replacement_unknown_case(hops, boundary, outcome)

    def _replacement_unknown_case(self, hops, boundary, outcome):
        import dispatch_replacement as replacement
        from types import SimpleNamespace
        with tempfile.TemporaryDirectory(prefix="replacement-unknown-") as directory, contextlib.ExitStack() as stack:
            root = Path(directory)
            jobs = root / "jobs.log"
            jobs.write_text("")
            identity = ("7", "8", "ns")
            names = ["att-old"] + ["att-new-" + str(i) for i in range(hops)]
            claims = {}
            for name in names:
                claim = rewake.ArmClaim(root / (name + ".json"), name, "sid", 1, identity)
                claims[name] = claim
                claim.path.write_text(json.dumps({"schema": 1, "state": "waiting", "holder": list(identity),
                    "session_id": "sid", "attempt_id": name}))
            seen, armed, deadlines, emissions = [], [], [], []
            clock = [0.0]
            phase = {"injected": False, "unknown": False, "moved": False}
            pd = rewake.pending_delivery
            ids = ["delivery-" + str(i) * 32 for i in (1, 2, 3)]
            for delivery_id in ids:
                receipt = {"state": "attention", "children": [{"attempt_id": names[-1], "status": "done"}]}
                pd.create(root, recipient_kind="claude-parent-runtime", recipient_key="sid", delivery_id=delivery_id,
                    session_generation="", session_generation_supported="0", attempt_ids=[names[-1]],
                    parent_attempt_id="parent", route_id="rt", route_node="execute", receipt=receipt,
                    receipt_digest=pd._canonical_receipt_digest(receipt), row_revisions={names[-1]: "rev"})
            pd.claim(root, "sid", ids[2], claim_owner="foreign-carrier", lease_seconds=100, require_generation_proof=False)
            def inject():
                phase.update(injected=True, unknown=True)
                raise rewake.LineageUnavailable("fixture-lineage-unreadable")
            def decision(launch):
                if phase["unknown"]:
                    raise rewake.LineageUnavailable("fixture-lineage-unreadable")
                return SimpleNamespace(allowed=not phase["moved"])
            def advance(_jobs, attempts, **kwargs):
                name, = attempts
                seen.append(name)
                index = names.index(name)
                if index < hops:
                    target = names[index + 1]
                    return {target}, [{"original_attempt_id": name, "replacement_attempt_id": target}], []
                return attempts, [], []
            def arm(_jobs, name, _sid, **kwargs):
                if name in armed:
                    return rewake.ArmRefusal("held-live")
                armed.append(name)
                return claims[name]
            def wait(launch, _readiness, *, deadline, **kwargs):
                deadlines.append(deadline)
                return ("gate", "human-gate-open") if (launch.attempt_id == names[-1]
                    and boundary == "gate" and not phase["injected"]) else ("ready", "terminal-quiescent")
            def handed(launch):
                if (launch.attempt_id == names[-1] and boundary in {"gate", "terminal"}
                        and not phase["injected"]):
                    return inject()
                return not decision(launch).allowed
            def completion(launch, _owing, **kwargs):
                if boundary == "claim" and not phase["injected"]:
                    return inject()
                members = tuple((delivery_id, pd.claim(root, "sid", delivery_id, claim_owner="owned",
                    lease_seconds=100, require_generation_proof=False)) for delivery_id in ids[:2])
                return rewake.ClaimWin("owned", "sid", ids[0], root, members)
            def emit(launch, claim, *args, **kwargs):
                self.assertEqual((launch.attempt_id, claim.attempt_id), (names[-1], names[-1]))
                if boundary == "output" and not phase["injected"]:
                    return inject()
                self.assertFalse(phase["unknown"])
                emissions.append(launch.attempt_id)
                return 2
            def recover(_seconds):
                clock[0] += 1.0
                self.assertEqual(emissions, [])
                self.assertEqual(rewake._read_arm(claims[names[-1]].path)["state"], "waiting")
                for delivery_id in ids[:2]:
                    record = pd.read(root, "sid", delivery_id)
                    self.assertEqual((record["state"], record["claim_owner"]), ("pending", None))
                foreign = pd.read(root, "sid", ids[2])
                self.assertEqual((foreign["state"], foreign["claim_owner"]), ("claimed", "foreign-carrier"))
                if outcome == "timeout":
                    clock[0] = 9.0
                else:
                    phase.update(unknown=False, moved=outcome == "moved")
            wall_clock = time.time_ns()
            patches = [mock.patch.object(replacement, "advance_batch", side_effect=advance),
                mock.patch.object(rewake, "claim_arm", side_effect=arm),
                mock.patch.object(rewake, "current_attempt_row", return_value=SimpleNamespace(status="done", metadata={})),
                mock.patch.object(rewake, "agent_home", return_value=ROOT),
                mock.patch.object(rewake, "_recipient_decision", side_effect=decision),
                mock.patch.object(rewake, "_handed_away", side_effect=handed),
                mock.patch.object(rewake, "wait_for_attempt", side_effect=wait),
                mock.patch.object(rewake, "_owner_status", return_value="done"),
                mock.patch.object(rewake, "_retain_completion"),
                mock.patch.object(rewake, "classified_receipt", return_value=("attention", "fixture complete")),
                mock.patch.object(rewake, "_delivery_owing_row", return_value={"attempt_id": names[-1]}),
                mock.patch.object(rewake, "_carrier_one_claim", side_effect=completion),
                mock.patch.object(rewake, "_batch_message", return_value="batch"),
                mock.patch.object(rewake, "_emit_with_gates", side_effect=emit),
                mock.patch.object(rewake.time, "sleep", side_effect=recover),
                mock.patch.object(rewake.time, "monotonic", side_effect=lambda: clock[0]),
                mock.patch.object(rewake.time, "time_ns", side_effect=lambda: wall_clock + int(clock[0] * 1e9)),
                mock.patch.dict(os.environ, {"AGENT_CLAUDE_REWAKE_INTERVAL_SECONDS": "1", "AGENT_CLAUDE_REWAKE_MAX_SECONDS": "8"})]
            for patch in patches:
                stack.enter_context(patch)
            released = stack.enter_context(mock.patch.object(pd, "release_claim", wraps=pd.release_claim))
            ack = stack.enter_context(mock.patch.object(pd, "ack"))
            code = rewake._observe_carrier(rewake.Launch(names[0], jobs, "sid"), claims[names[0]], {})
            self.assertEqual(code, 2 if outcome == "recover" else 0)
            self.assertEqual(armed, names[1:])  # No second claim of our live replacement arm.
            expected_seen = names[:-1] if boundary == "gate" and outcome == "timeout" else names
            self.assertEqual(seen[:len(expected_seen)], expected_seen)
            self.assertTrue(all(name == names[-1] for name in seen[hops + 1:]))
            self.assertEqual(set(deadlines), {8.0})
            self.assertEqual(emissions, [names[-1]] if outcome == "recover" else [])
            ack.assert_not_called()
            self.assertEqual({call.args[2] for call in released.call_args_list}, set(ids[:2]) if boundary == "output" else set())
            self.assertTrue(all(call.kwargs["claim_owner"] == "owned" for call in released.call_args_list))
            if outcome == "timeout":
                self.assertEqual(rewake._read_arm(claims[names[-1]].path)["state"], "lapsed")
            for name in names:
                exit_row, = [json.loads(line) for line in claims[name].path.with_suffix(".exits.jsonl").read_text().splitlines()]
                self.assertEqual((exit_row["attempt_id"], exit_row["exit_code"]), (name, code))

    def test_lost_reply_register_only_retains_original_authority_until_spawn(self):
        from types import SimpleNamespace
        import dispatch_replacement as replacement
        jobs = Path("/tmp/jobs.log")
        source = rewake.Launch("att-old", jobs, "sid")
        claim = rewake.ArmClaim(Path("/tmp/old.json"), "att-old", "sid", 2, ("7", "8", "ns"))
        target = rewake.ArmClaim(Path("/tmp/new.json"), "att-new", "sid", 1, claim.holder)
        edge = {"original_attempt_id": "att-old", "replacement_attempt_id": "att-new"}
        row = SimpleNamespace(status="open", metadata={"launch_claimed": "0"})
        with mock.patch.object(replacement, "advance_batch", return_value=({"att-new"}, [edge], [])) as advance, \
             mock.patch.object(rewake, "current_attempt_row", return_value=row), \
             mock.patch.object(rewake, "claim_arm", return_value=target) as arm:
            self.assertIsInstance(rewake.follow_replacement(source, claim), rewake.ReplacementPending)
            arm.assert_not_called()
            row.metadata["launch_claimed"] = "1"
            launch, held = rewake.follow_replacement(source, claim)
            self.assertEqual(launch.attempt_id, "att-new")
            self.assertEqual(held.predecessors, (claim,))
            self.assertEqual([call.args[1] for call in advance.call_args_list], [{"att-old"}, {"att-old"}])


class DispatchOwnerRewakeTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.jobs = self.root / "jobs.log"
        self.jobs.write_text(self.row(), encoding="utf-8")
        # `main()` checks `agent_home()/utilities/dispatch-attempt-ready.py`
        # before it ever waits: without a home that has the helper it takes the
        # `readiness-helper-missing` lapse path and returns 0, so every wake
        # assertion below silently stopped testing the wake. The runner strips
        # AGENT_HOME on purpose, which is why this must be set here rather than
        # inherited (CI 2026-09-10; the peer classes already do this).
        environment = mock.patch.dict(
            os.environ,
            {"AGENT_DISPATCH_JOBS": str(self.jobs), "AGENT_HOME": str(MODULE_PATH.parents[1]),
             "AGENT_CLAUDE_REWAKE_MAX_SECONDS": "1", "AGENT_CLAUDE_REWAKE_INTERVAL_SECONDS": "1"},
            clear=False,
        )
        environment.start()
        self.addCleanup(environment.stop)

    @staticmethod
    def row(*, attempt_id="att-owner-1", status="open", parent_sid="session-1", age_seconds=0.0, **overrides):
        stamp = (datetime.now(timezone.utc) - timedelta(seconds=age_seconds)).isoformat().replace("+00:00", "Z")
        metadata = {"attempt_schema_version": "2", "capability": "autopilot-code", "dispatch_depth": "1", "worker_type": "owner",
                    "parent_sid": parent_sid, "parent_completion_delivery": "claude-parent-runtime",
                    "launch_claimed": "1", "launch_started": "1", "attempt_id": attempt_id}
        metadata.update(overrides)
        pipe = ",".join(f"{k}={v}" for k, v in metadata.items())
        return "\t".join([stamp, status, "/repo", "/repo", "slug", pipe]) + "\n"

    def payload(self, **replacements):
        output = "\n".join(
            (
                "status=eligible",
                "check=ok",
                "status=start",
                "dispatch_depth=1",
                "worker_type=owner",
                "parent_completion_delivery=claude-parent-runtime",
                "parent_session_id=session-1",
                f"job_registry={self.jobs}",
                "attempt_id=att-owner-1",
                "registered=1",
                "started=1",
            )
        )
        payload = {
            "hook_event_name": "PostToolUse",
            "tool_name": "Bash",
            "session_id": "session-1",
            "tool_input": {
                "command": "python3 utilities/dispatch-owner.py --start --slug owner"
            },
            "tool_response": {"stdout": output, "stderr": ""},
        }
        payload.update(replacements)
        return payload

    def test_exact_successful_owner_start_is_armed(self) -> None:
        launch = rewake.parse_launch(self.payload())
        self.assertIsNotNone(launch)
        assert launch is not None
        self.assertEqual(launch.attempt_id, "att-owner-1")
        self.assertEqual(launch.jobs, self.jobs)
        self.assertEqual(launch.session_id, "session-1")

    def test_session_owner_rows_accepts_depth1_review_and_rejects_registry_negatives(self) -> None:
        self.jobs.write_text(self.row(worker_type="review"), encoding="utf-8")
        self.assertEqual(
            [attempt_id for attempt_id, _age in rewake._session_owner_rows(self.jobs, "session-1")],
            ["att-owner-1"],
        )
        for key, value in (
            ("dispatch_depth", "2"),
            ("parent_completion_delivery", "codex-stop-hook"),
            ("launch_claimed", "0"),
            ("launch_started", "0"),
        ):
            with self.subTest(key=key):
                self.jobs.write_text(self.row(worker_type="review", **{key: value}), encoding="utf-8")
                self.assertEqual(rewake._session_owner_rows(self.jobs, "session-1"), [])

    def test_exact_successful_quick_dispatch_node_start_is_armed(self) -> None:
        payload = self.payload()
        payload["tool_input"]["command"] = (
            "python3 utilities/dispatch-node.py --route route.json --node one-shot "
            "--action start --slug quick --adapter claude"
        )
        launch = rewake.parse_launch(payload)
        self.assertIsNotNone(launch)
        assert launch is not None
        self.assertEqual(launch.attempt_id, "att-owner-1")

    def test_foreign_or_incomplete_output_is_ignored(self) -> None:
        foreign = self.payload(session_id="session-2")
        self.assertIsNone(rewake.parse_launch(foreign))
        incomplete = self.payload()
        incomplete["tool_response"]["stdout"] = incomplete["tool_response"]["stdout"].replace(
            "started=1", "started=0"
        )
        self.assertIsNone(rewake.parse_launch(incomplete))
        unrelated_tool = self.payload(tool_name="Read")
        self.assertIsNone(rewake.parse_launch(unrelated_tool))

    def test_the_receipt_decides_and_the_command_text_is_never_read(self) -> None:
        # 2026-09-09: the hook identifies the owner from what the launch
        # wrote (receipt + registry), never from the Bash command string --
        # six reviews in a row had found holes in the shell parsing. Any
        # command whose stdout carries the exact same-session start receipt
        # arms, prefixes and all; `tool_input.command` is not even consulted.
        for command in (
            "git status",
            "echo utilities/dispatch-node.py --action start",
            "time nohup python3 -u utilities/dispatch-owner.py --start | tail -3",
            "bash -c 'python3 utilities/dispatch-owner.py --start'",
        ):
            with self.subTest(command=command):
                launch = rewake.parse_launch(self.payload(tool_input={"command": command}))
                assert launch is not None
                self.assertEqual((launch.attempt_id, launch.armed), ("att-owner-1", "stdout"))
        payload = self.payload()
        payload["tool_input"] = {}
        self.assertEqual(rewake.parse_launch(payload).attempt_id, "att-owner-1")

    def test_a_receipt_names_a_candidate_and_only_the_registry_row_proves_it(self) -> None:
        # Review R1 B1: with the command-surface check gone, any Bash output
        # shaped like a start receipt would otherwise arm an invented, foreign,
        # depth-2, unstarted, or stale attempt. The row is the identity.
        launch = rewake.parse_launch(self.payload())
        assert launch is not None
        self.assertIsNotNone(rewake.receipt_row_age(launch))
        for label, rows in (
            ("no row", ""),
            ("foreign session", self.row(parent_sid="session-2")),
            ("depth-2", self.row(dispatch_depth="2")),
            ("not started", self.row(launch_started="0")),
            ("not an owner", self.row(worker_type="stage")),
            ("other attempt", self.row(attempt_id="att-owner-9")),
        ):
            with self.subTest(label=label):
                self.jobs.write_text(rows, encoding="utf-8")
                self.assertIsNone(rewake.receipt_row_age(launch))
                with mock.patch.object(rewake.sys, "stdin", io.StringIO(json.dumps(self.payload()))), \
                     mock.patch.object(rewake.sys, "stdout", io.StringIO()) as out, \
                     mock.patch.object(rewake.sys, "stderr", io.StringIO()) as err:
                    self.assertEqual(rewake.main(), 2)
                self.assertIn("reason=row-identity-mismatch", err.getvalue())
                self.assertFalse(rewake.arm_path(self.jobs, "att-owner-1").exists())
        # a short owner that already ran to done is still a proven identity
        self.jobs.write_text(self.row(status="done"), encoding="utf-8")
        self.assertIsNotNone(rewake.receipt_row_age(launch))
        # but not when its row is older than the arm window (an echoed old receipt)
        self.jobs.write_text(self.row(status="done", age_seconds=4_000), encoding="utf-8")
        with mock.patch.object(rewake.sys, "stdin", io.StringIO(json.dumps(self.payload()))), \
             mock.patch.object(rewake.sys, "stdout", io.StringIO()), \
             mock.patch.object(rewake.sys, "stderr", io.StringIO()) as err:
            self.assertEqual(rewake.main(), 2)
        self.assertIn("reason=not-fresh", err.getvalue())

    def test_symlink_registry_is_rejected(self) -> None:
        link = self.root / "jobs-link.log"
        link.symlink_to(self.jobs)
        payload = self.payload()
        payload["tool_response"]["stdout"] = payload["tool_response"]["stdout"].replace(
            str(self.jobs), str(link)
        )
        self.assertIsNone(rewake.parse_launch(payload))

    def test_wait_is_one_process_until_exact_attempt_is_ready(self) -> None:
        launch = rewake.parse_launch(self.payload())
        assert launch is not None
        pending = subprocess.CompletedProcess([], 2, stdout="pending")
        ready = subprocess.CompletedProcess([], 0, stdout="ready")
        with mock.patch.object(
            rewake.subprocess, "run", side_effect=[pending, ready]
        ) as run, mock.patch.object(rewake.time, "sleep") as sleep, mock.patch.object(
            rewake.time, "monotonic", side_effect=[0.0, 1.0]
        ), mock.patch.dict(
                os.environ,
                {
                    "AGENT_CLAUDE_REWAKE_INTERVAL_SECONDS": "3",
                    "AGENT_CLAUDE_REWAKE_MAX_SECONDS": "60",
                },
            ):
            state, reason = rewake.wait_for_attempt(launch, self.root / "ready.py")
        self.assertEqual((state, reason), ("ready", "terminal-quiescent"))
        self.assertEqual(run.call_count, 2)
        sleep.assert_called_once_with(3)
        command = run.call_args_list[0].args[0]
        self.assertEqual(command[-2:], ["--attempt-id", "att-owner-1"])
        self.assertIn(str(self.jobs), command)

    def test_canonical_wait_consumes_runner_projection_without_helper_process(self) -> None:
        launch = rewake.parse_launch(self.payload())
        assert launch is not None
        store = mock.Mock()
        store.get.return_value = {"id": "readiness-request"}
        source_root = MODULE_PATH.parents[1]
        with mock.patch.object(rewake, "agent_home", return_value=source_root), \
                mock.patch.object(rewake.peer_obligations, "ObligationStore", return_value=store), \
                mock.patch.object(rewake.peer_obligations, "ensure_normal_runner", return_value=True), \
                mock.patch.object(rewake.shared_readiness, "current_result",
                                  return_value={"state": "ready", "children": []}) as result, \
                mock.patch.object(rewake.subprocess, "run", side_effect=AssertionError("helper spawned")):
            outcome = rewake.wait_for_attempt(
                launch, source_root / "utilities" / "dispatch-attempt-ready.py")
        self.assertEqual(outcome, ("ready", "terminal-quiescent"))
        result.assert_called_once()
        store.create.assert_called_once()
        self.assertEqual(store.update.call_args.kwargs["state"], "complete")

    def test_probe_timeout_keeps_the_exact_owner_wait_armed(self) -> None:
        launch = rewake.parse_launch(self.payload())
        assert launch is not None
        for code, expected in ((0, ("ready", "terminal-quiescent")),
                               (3, ("attention", "terminal-failure-or-unclosed"))):
            with self.subTest(code=code), mock.patch.object(
                    rewake.subprocess, "run", side_effect=[
                        subprocess.TimeoutExpired("readiness", 30),
                        subprocess.CompletedProcess([], code)]
                ) as run, mock.patch.object(rewake.time, "sleep") as sleep, \
                    mock.patch.object(rewake.time, "monotonic", side_effect=[0.0, 31.0]), \
                    mock.patch.dict(os.environ, {"AGENT_CLAUDE_REWAKE_INTERVAL_SECONDS": "3",
                                                 "AGENT_CLAUDE_REWAKE_MAX_SECONDS": "60"}):
                self.assertEqual(rewake.wait_for_attempt(launch, self.root / "ready.py"), expected)
                self.assertEqual(run.call_count, 2)
                self.assertEqual(run.call_args_list[0].args, run.call_args_list[1].args)
                sleep.assert_called_once_with(3)

    def test_probe_timeout_preserves_the_original_wait_deadline(self) -> None:
        launch = rewake.parse_launch(self.payload())
        assert launch is not None
        with mock.patch.object(rewake.subprocess, "run",
                               side_effect=subprocess.TimeoutExpired("readiness", 30)) as run, \
                mock.patch.object(rewake.time, "sleep") as sleep, \
                mock.patch.object(rewake.time, "monotonic", return_value=60.0):
            self.assertEqual(rewake.wait_for_attempt(launch, self.root / "ready.py", deadline=60.0),
                             ("bridge-error", "TimeoutExpired"))
        self.assertEqual(run.call_count, 1)
        sleep.assert_not_called()

    def assert_exact_failure_inspection(self, message: str) -> None:
        commands = [line for line in message.splitlines() if " observed-status " in line]
        self.assertEqual(len(commands), 1)
        self.assertEqual(shlex.split(commands[0]), [
            "python3", str(ROOT / "utilities/dispatch-registry.py"), "observed-status",
            "--jobs", str(self.jobs), "--attempt", "att-owner-1",
        ])
        self.assertNotIn("--mark-done", message)
        self.assertNotIn("--failure-detail", message)

    def test_receipt_forbids_visible_monitor_rearming(self) -> None:
        launch = rewake.parse_launch(self.payload())
        assert launch is not None
        marker = self.root / "plan.json"
        marker.write_text(
            json.dumps(
                {
                    "route_id": "rt-owner",
                    "route_hash": "sha256:owner",
                    "node_id": "plan",
                    "attempt_id": "att-owner-1",
                }
            ),
            encoding="utf-8",
        )
        self.jobs.write_text(
            "2026-08-06T00:00:00Z\tdone\t/repo\t/wt\towner\t"
            "attempt_schema_version=2,attempt_id=att-owner-1,failure_class=pass,"
            "note=completed-marker,route_id=rt-owner,route_hash=sha256:owner,"
            f"route_node=plan,completion_marker={marker},"
            "launch_outcome=never-launched\n",
            encoding="utf-8",
        )
        message = rewake.receipt(launch, "ready", "terminal-quiescent", self.root)
        self.assertIn("attempt_id=att-owner-1", message)
        # The no-waiting rule is every adapter bootstrap's; the receipt does not repeat it.
        self.assertNotIn("re-arm Background Bash", message)
        bootstrap = (Path(__file__).resolve().parents[1] / "adapters/claude/CLAUDE.md").read_text(encoding="utf-8")
        self.assertIn("Do not build your own waiting: no sleep or poll loops, background watchers", bootstrap)
        self.assertIn("required_action=inspect-done-failure", message)
        self.assertIn("state=attention", message)
        self.assertIn("Hearting dispatch requires attention", message)
        self.assert_exact_failure_inspection(message)

    def parked_owner_receipt(self, status: str) -> str:
        launch = rewake.parse_launch(self.payload())
        assert launch is not None
        self.jobs.write_text(
            "2026-08-06T00:00:00Z\tdone\t/repo\t/wt\towner\t"
            "attempt_schema_version=2,attempt_id=att-owner-1,failure_class=blocked,"
            "note=dead-worker-blocked,worker_type=owner,route_id=rt-owner,route_hash=sha256:owner,"
            "launch_outcome=never-launched\n",
            encoding="utf-8",
        )
        parked = {"gate": "full-run-authorization", "status": status, "epoch": 1,
                  "artifact": "/tmp/gate.md", "route_file": "/tmp/rt-owner.json",
                  "route_id": "rt-owner", "route_hash": "sha256:owner", "gated_nodes": ["full-run"]}
        with mock.patch("dispatch_replacement.owner_parked_gate", return_value=parked):
            return rewake.receipt(launch, "ready", "terminal-quiescent", self.root)

    def test_parked_owner_wake_names_the_gate_not_a_failure(self) -> None:
        message = self.parked_owner_receipt("blocked")
        self.assertIn("required_action=human-gate:full-run-authorization", message)
        self.assertIn("reason=owner-parked-at-human-gate", message)
        self.assertIn("this is not a failure", message)
        self.assertIn("workflow-supervisor.py release --route /tmp/rt-owner.json", message)
        self.assertIn("--gate full-run-authorization", message)
        self.assertIn("--decision proceed", message)
        self.assertIn(f"--jobs {self.jobs}", message)
        self.assertNotIn("inspect-done-failure", message)
        self.assertIn("state=attention", message)
        from frame_interview import PENDING_ANSWER_RULE
        self.assertIn(PENDING_ANSWER_RULE, message)

    def test_released_parked_owner_wake_gives_the_start_handle(self) -> None:
        message = self.parked_owner_receipt("proceed")
        self.assertIn("reason=owner-parked-gate-released", message)
        self.assertIn("capability-route.py start --route /tmp/rt-owner.json", message)
        self.assertIn(f"--jobs {self.jobs}", message)
        self.assertNotIn("--status done", message)  # the start handle replaces the harvest command

    def test_unparked_blocked_owner_wake_names_the_log_and_correction(self) -> None:
        launch = rewake.parse_launch(self.payload())
        assert launch is not None
        log = self.root / "owner.jsonl"
        log.write_text("")
        self.jobs.write_text(
            "2026-08-06T00:00:00Z\tdone\t/repo\t/wt\towner\t"
            "attempt_schema_version=2,attempt_id=att-owner-1,failure_class=blocked,"
            f"note=dead-worker-blocked,worker_type=owner,launch_started=1,log_file={log}\n",
            encoding="utf-8",
        )
        with mock.patch("dispatch_replacement.owner_parked_gate", return_value=None):
            message = rewake.receipt(launch, "ready", "terminal-quiescent", self.root)
        self.assertIn("required_action=inspect-done-failure", message)
        self.assertNotIn("owner-parked", message)
        self.assertIn(str(log), message)
        self.assertIn("ask the person only what they must decide", message)
        self.assertLess(message.index(str(log)), message.index("ask the person only what they must decide"))
        self.assertIn("correct --jobs", message)
        self.assertIn("--attempt-id att-owner-1 --message-file <answer file>", message)
        self.assertNotIn("capability-route.py start", message)

    def test_blocked_unit_and_frame_wakes_keep_exact_inspection(self) -> None:
        from uuid import uuid4

        for kind in ("unit", "frame"):
            with self.subTest(kind=kind):
                launch = rewake.parse_launch(self.payload())
                assert launch is not None
                launch = replace(launch, attempt_id=f"att-{uuid4().hex}")
                self.jobs.write_text(
                    "2026-08-06T00:00:00Z\tdone\t/repo\t/wt\tleg\t"
                    f"attempt_schema_version=2,attempt_id={launch.attempt_id},failure_class=blocked,"
                    f"note=dead-worker-blocked,worker_type={kind},launch_started=1\n")
                message = rewake.receipt(launch, "ready", "terminal-quiescent", self.root)
                self.assertNotIn("ask the person only what they must decide", message)
                self.assertNotIn("--message-file", message)
                self.assertIn(f"observed-status --jobs {self.jobs} --attempt {launch.attempt_id}", message)

    def write_marker_bound_owner(self, *, status: str = "open", child: bool = False):
        evidence = self.root / "report.md"
        evidence.write_text("fixture report\n", encoding="utf-8")
        route = self.root / "route.json"
        route_value = {
            "route_id": "rt-owner",
            "route_hash": "sha256:owner",
            "registry_digest": "sha256:registry",
            "nodes": [{
                "id": "report",
                "completion_gate": "code-report",
                "dispatch_depth": 1,
            }],
        }
        route.write_text(json.dumps(route_value), encoding="utf-8")
        marker = self.root / "report.json"
        marker_value = {
            "schema_version": 2,
            "sequence": 1,
            "route_id": "rt-owner",
            "route_hash": "sha256:owner",
            "registry_digest": "sha256:registry",
            "node_id": "report",
            "completion_gate": "code-report",
            "attempt_id": "att-owner-1",
            "dispatch_depth": 1,
            "transport": "headless",
            "execution_surface": "registered-headless",
            "registered_worker": True,
            "fallback_hop": "same-harness-headless",
            "evidence": {
                "path": str(evidence),
                "sha256": hashlib.sha256(evidence.read_bytes()).hexdigest(),
            },
        }
        marker.write_text(json.dumps(marker_value), encoding="utf-8")
        (self.root / "report.1.json").write_text(
            json.dumps(marker_value), encoding="utf-8"
        )
        (self.root / "report.att-owner-1.attempt.json").write_text(
            json.dumps({
                "schema_version": 2,
                "route_id": "rt-owner",
                "node_id": "report",
                "attempt_id": "att-owner-1",
                "dispatch_depth": 1,
                "transport": "headless",
                "execution_surface": "registered-headless",
                "registered_worker": True,
                "fallback_hop": "same-harness-headless",
                "evidence_sha256": marker_value["evidence"]["sha256"],
                "completion_marker": str(marker),
                "completion_marker_history": str(self.root / "report.1.json"),
            }),
            encoding="utf-8",
        )
        terminal = (
            ",failure_class=pass,note=completed-marker" if status == "done" else ""
        )
        target = (
            f"2026-08-25T00:00:00Z\t{status}\t/repo\t/wt\towner\t"
            "attempt_schema_version=2,dispatch_depth=1,transport=headless,"
            "execution_surface=registered-headless,registered_worker=1,"
            "fallback_hop=same-harness-headless,attempt_id=att-owner-1,"
            "route_id=rt-owner,route_hash=sha256:owner,route_node=report,"
            f"route_file={route},completion_marker={marker},"
            f"launch_outcome=never-launched{terminal}\n"
        )
        owned = ""
        if child:
            owned = (
                "2026-08-25T00:00:01Z\topen\t/repo\t/wt\tchild\t"
                "attempt_schema_version=2,dispatch_depth=2,transport=headless,"
                "execution_surface=registered-headless,registered_worker=1,"
                "fallback_hop=same-harness-headless,attempt_id=att-child-1,"
                "parent_attempt_id=att-owner-1\n"
            )
        self.jobs.write_text(target + owned, encoding="utf-8")
        return marker

    def test_marker_open_row_advances_once_then_renders_success(self) -> None:
        self.write_marker_bound_owner()
        launch = rewake.parse_launch(self.payload())
        assert launch is not None
        state, message = rewake.classified_receipt(
            launch, "attention", "terminal-failure-or-unclosed", self.root
        )
        self.assertEqual(state, "success")
        self.assertIn("advanced=1", message)
        self.assertIn("marker_current=1", message)
        self.assertIn("state=success", message)
        self.assertIn("\tdone\t", self.jobs.read_text(encoding="utf-8"))
        self.assertEqual(
            self.jobs.read_text(encoding="utf-8").count("classifier_source=marker-bound-delivery-v1"),
            1,
        )

    def test_success_receipt_close_directive_asks_only_the_persons_decision(self) -> None:
        self.write_marker_bound_owner()
        launch = rewake.parse_launch(self.payload())
        assert launch is not None
        with mock.patch.object(rewake, "_sealed_summary", return_value="[완료 요약] fixture"):
            _state, message = rewake.classified_receipt(
                launch, "attention", "terminal-failure-or-unclosed", self.root)
        flat = " ".join(message.split())
        # The receipt points at the §0.5 close contract, which the bootstrap and WORKFLOW hold.
        self.assertIn("Close per §0.5", flat)
        self.assertIn("do not reproduce it for the person", flat)
        self.assertNotIn("at most one decision", flat)
        workflow = (Path(__file__).resolve().parents[1] / "core/WORKFLOW.md").read_text(encoding="utf-8")
        self.assertIn("### 0.5. Post-Execution Completion Report", workflow)

    def test_marker_open_row_failed_advance_is_nonblocking_attention(self) -> None:
        self.write_marker_bound_owner()
        launch = rewake.parse_launch(self.payload())
        assert launch is not None
        delivery = rewake.CurrentDeliveryState(
            marker={
                "route_id": "rt-owner",
                "route_hash": "sha256:owner",
                "node_id": "report",
                "attempt_id": "att-owner-1",
            },
            marker_digest="a" * 64,
            row_revision="b" * 64,
            row_digest="b" * 64,
            status="open",
            verdict="",
            quiescent=False,
            owned_children=0,
            advanced=False,
        )
        with mock.patch.object(rewake, "current_delivery_state", return_value=delivery):
            state, message = rewake.classified_receipt(
                launch, "attention", "terminal-failure-or-unclosed", self.root
            )
        self.assertEqual(state, "attention")
        self.assertIn("advanced=0", message)
        self.assertIn("owned_children=0", message)
        stdout, stderr = io.StringIO(), io.StringIO()
        with mock.patch.object(sys, "stdout", stdout), mock.patch.object(
            sys, "stderr", stderr
        ):
            rc = rewake.emit_receipt(
                state, message, block=rewake._attention_has_open_child(message)
            )
        # Non-blocking attention is still a terminal receipt: exit 2 wakes
        # the idle session, the receipt is mirrored on stderr.
        self.assertEqual(rc, 2)
        self.assertIn("owned_children=0", stderr.getvalue())
        self.assertEqual(json.loads(stdout.getvalue())["systemMessage"], message)

    def test_only_a_real_open_owned_child_blocks_attention(self) -> None:
        self.write_marker_bound_owner(status="done", child=True)
        launch = rewake.parse_launch(self.payload())
        assert launch is not None
        state, message = rewake.classified_receipt(
            launch, "attention", "terminal-failure-or-unclosed", self.root
        )
        self.assertEqual(state, "attention")
        self.assertIn("owned_children=1", message)
        with mock.patch.object(sys, "stderr", io.StringIO()):
            self.assertEqual(
                rewake.emit_receipt(
                    state, message, block=rewake._attention_has_open_child(message)
                ),
                2,
            )

    def test_delivery_transaction_error_without_open_child_is_nonblocking_attention(self) -> None:
        self.write_marker_bound_owner(status="done")
        launch = rewake.parse_launch(self.payload())
        assert launch is not None
        with mock.patch.object(
            rewake,
            "current_delivery_state",
            side_effect=rewake.DispatchContractError("delivery-cas-race"),
        ):
            state, message = rewake.classified_receipt(
                launch, "attention", "terminal-failure-or-unclosed", self.root
            )
        self.assertEqual(state, "attention")
        self.assertIn("owned_children=0", message)
        self.assertIn("reason=delivery-transaction-failed-delivery-cas-race", message)
        self.assertFalse(rewake._attention_has_open_child(message))

    def test_delivery_transaction_error_with_real_open_child_still_blocks(self) -> None:
        self.write_marker_bound_owner(status="done", child=True)
        launch = rewake.parse_launch(self.payload())
        assert launch is not None
        with mock.patch.object(
            rewake,
            "current_delivery_state",
            side_effect=rewake.DispatchContractError("delivery-cas-race"),
        ):
            state, message = rewake.classified_receipt(
                launch, "attention", "terminal-failure-or-unclosed", self.root
            )
        self.assertEqual(state, "attention")
        self.assertIn("owned_children=1", message)
        self.assertTrue(rewake._attention_has_open_child(message))

    def test_stop_failure_remains_api_error_notification_only(self) -> None:
        payload = self.payload(hook_event_name="StopFailure")
        with mock.patch.object(
            rewake.sys, "stdin", io.StringIO(json.dumps(payload))
        ), mock.patch.object(rewake.sys, "stdout", io.StringIO()) as stdout, mock.patch.object(
            rewake.sys, "stderr", io.StringIO()
        ) as stderr:
            self.assertEqual(rewake.main(), 0)
        self.assertEqual(stdout.getvalue(), "")
        self.assertEqual(stderr.getvalue(), "")

    def test_attention_snapshot_promotes_from_current_completed_supervisor_row(self) -> None:
        launch = rewake.parse_launch(self.payload())
        assert launch is not None
        self.jobs.write_text(
            "2026-08-06T00:00:00Z\tdone\t/repo\t/wt\towner\t"
            "attempt_schema_version=2,attempt_id=att-owner-1,failure_class=pass,"
            "note=completed-supervisor,worker_type=owner,dispatch_depth=1,"
            "launch_outcome=never-launched\n",
            encoding="utf-8",
        )
        state, message = rewake.classified_receipt(
            launch, "attention", "terminal-failure-or-unclosed", self.root
        )
        self.assertEqual(state, "success")
        self.assertIn("state=success", message)
        self.assertIn("reason=row-advanced", message)
        self.assertNotIn("requires attention", message)

    def test_unsealed_pass_row_stays_attention(self) -> None:
        launch = rewake.parse_launch(self.payload())
        assert launch is not None
        self.jobs.write_text(
            "2026-08-06T00:00:00Z\tdone\t/repo\t/wt\towner\t"
            "attempt_schema_version=2,attempt_id=att-owner-1,failure_class=pass\n",
            encoding="utf-8",
        )
        state, message = rewake.classified_receipt(
            launch, "ready", "terminal-quiescent", self.root
        )
        self.assertEqual(state, "attention")
        self.assertIn("reason=terminal-failure-or-unclosed", message)
        self.assertIn("required_action=inspect-done-failure", message)
        self.assertIn(f"--jobs {self.jobs}", message)

    def test_success_is_structured_notification_and_attention_is_warning(self) -> None:
        success_stdout = io.StringIO()
        success_stderr = io.StringIO()
        with mock.patch.object(sys, "stdout", success_stdout), mock.patch.object(
            sys, "stderr", success_stderr
        ):
            success_rc = rewake.emit_receipt("success", "completed")
        # 2026-08-29: success exits 2 too (only exit 2 wakes an idle session).
        self.assertEqual(success_rc, 2)
        self.assertEqual(success_stderr.getvalue(), "completed\n")
        rendered = json.loads(success_stdout.getvalue())
        self.assertEqual(rendered["systemMessage"], "completed")
        self.assertIn("Hearting dispatch completed", rendered["terminalSequence"])

        attention_stdout = io.StringIO()
        attention_stderr = io.StringIO()
        with mock.patch.object(sys, "stdout", attention_stdout), mock.patch.object(
            sys, "stderr", attention_stderr
        ):
            attention_rc = rewake.emit_receipt("attention", "warning")
        self.assertEqual(attention_rc, 2)
        self.assertEqual(attention_stdout.getvalue(), "")
        self.assertEqual(attention_stderr.getvalue(), "warning\n")

    def test_a47_1_exit_code_matches_terminal_state_sweep(self) -> None:
        # A47-1: exhaustively sweep the module's real state vocabulary
        # (TERMINAL_STATES plus every literal `wait_for_attempt` can return,
        # read from source so a new state added later is covered without a
        # test edit) and assert exit_code(state) == 2 for every
        # state in TERMINAL_STATES and == 0 for every state that is not.
        bridge_states = _wait_for_attempt_bridge_states()
        vocabulary = bridge_states | rewake.TERMINAL_STATES
        # Sanity: the vocabulary must actually contain both terminal and
        # non-terminal members, otherwise this sweep would vacuously pass.
        self.assertTrue(vocabulary & rewake.TERMINAL_STATES)
        self.assertTrue(vocabulary - rewake.TERMINAL_STATES)

        for state in sorted(vocabulary):
            message = f"fixture message state={state} owned_children=0"
            if state in rewake.TERMINAL_STATES:
                # Terminal must exit 2 regardless of the caller-supplied
                # block value, and regardless of the default-derived value.
                for block in (None, True, False):
                    stdout, stderr = io.StringIO(), io.StringIO()
                    with mock.patch.object(sys, "stdout", stdout), mock.patch.object(
                        sys, "stderr", stderr
                    ):
                        if block is None:
                            rc = rewake.emit_receipt(state, message)
                        else:
                            rc = rewake.emit_receipt(state, message, block=block)
                    self.assertEqual(
                        rc, 2, f"terminal state {state!r} with block={block!r} must exit 2"
                    )
            else:
                # Non-terminal bridge states (timeout, bridge-error, the
                # unclassified `ready` snapshot) never carry an open owned
                # child (classified_receipt forces owned_children=0 on this
                # path), so `_attention_has_open_child` resolves block=False
                # exactly as `main()` computes it -- the real call shape.
                block = rewake._attention_has_open_child(message)
                self.assertFalse(block)
                stdout, stderr = io.StringIO(), io.StringIO()
                with mock.patch.object(sys, "stdout", stdout), mock.patch.object(
                    sys, "stderr", stderr
                ):
                    rc = rewake.emit_receipt(state, message, block=block)
                self.assertEqual(
                    rc, 0, f"non-terminal state {state!r} must exit 0 on the real call path"
                )
                # Nothing to wake for, nothing to print: exit-0 output is
                # delivered as context on the next turn, so a non-terminal
                # payload taxed every ordinary Bash call in the parent.
                self.assertEqual(stdout.getvalue(), "", state)
                self.assertEqual(stderr.getvalue(), "", state)

    def test_promoted_success_and_attention_both_exit_two_to_wake(
        self,
    ) -> None:
        # SD-97 end to end: an earlier `attention/terminal-failure-or-unclosed`
        # snapshot plus the current sealed `done/completed-supervisor/pass` row must
        # reach the terminal as one exit-2 structured notification. A row that
        # is genuinely unresolved reaches it as an exit-2 warning, and that warning
        # must name this exact registry.
        launch = rewake.parse_launch(self.payload())
        assert launch is not None
        self.jobs.write_text(
            "2026-08-06T00:00:00Z\tdone\t/repo\t/wt\towner\t"
            "attempt_schema_version=2,attempt_id=att-owner-1,failure_class=pass,"
            "note=completed-supervisor,worker_type=owner,dispatch_depth=1,"
            "launch_outcome=never-launched\n",
            encoding="utf-8",
        )
        state, message = rewake.classified_receipt(
            launch, "attention", "terminal-failure-or-unclosed", self.root
        )
        self.assertEqual(state, "success")
        self.assertIn("state=success", message)
        self.assertIn("reason=row-advanced", message)
        self.assertIn("required_action=advance-completed", message)
        self.assertIn("Hearting dispatch completed", message)
        self.assertNotIn("harvest --jobs", message)
        stdout, stderr = io.StringIO(), io.StringIO()
        with mock.patch.object(sys, "stdout", stdout), mock.patch.object(
            sys, "stderr", stderr
        ):
            # 2026-08-29: a terminal success must exit 2 -- Claude Code only
            # wakes an idle session for an asyncRewake hook on exit code 2.
            self.assertEqual(rewake.emit_receipt(state, message), 2)
        self.assertIn("Hearting dispatch completed", stderr.getvalue())
        rendered = json.loads(stdout.getvalue())
        self.assertEqual(rendered["systemMessage"], message)
        self.assertIn("Hearting dispatch completed", rendered["terminalSequence"])

        self.jobs.write_text(
            "2026-08-06T00:00:00Z\topen\t/repo\t/wt\towner\t"
            "attempt_schema_version=2,attempt_id=att-owner-1\n",
            encoding="utf-8",
        )
        state, message = rewake.classified_receipt(
            launch, "attention", "terminal-failure-or-unclosed", self.root
        )
        self.assertEqual(state, "attention")
        self.assertIn("Hearting dispatch requires attention", message)
        self.assertIn("required_action=complete-open", message)
        self.assertIn(f"--jobs {self.jobs} ", message)
        stdout, stderr = io.StringIO(), io.StringIO()
        with mock.patch.object(sys, "stdout", stdout), mock.patch.object(
            sys, "stderr", stderr
        ):
            self.assertEqual(rewake.emit_receipt(state, message), 2)
        self.assertEqual(stdout.getvalue(), "")
        self.assertEqual(stderr.getvalue(), message + "\n")

    def test_terminal_failure_receipt_uses_matching_status(self) -> None:
        launch = rewake.parse_launch(self.payload())
        assert launch is not None
        self.jobs.write_text(
            "2026-08-06T00:00:00Z\tdone\t/repo\t/wt\towner\t"
            "attempt_schema_version=2,attempt_id=att-owner-1,note=dead-worker-fail\n",
            encoding="utf-8",
        )
        message = rewake.receipt(
            launch, "attention", "terminal-failure-or-unclosed", self.root
        )
        self.assertIn("required_action=inspect-done-failure", message)
        self.assert_exact_failure_inspection(message)

    def test_complete_open_receipt_names_the_exact_registry(self) -> None:
        launch = rewake.parse_launch(self.payload())
        assert launch is not None
        self.jobs.write_text(
            "2026-08-06T00:00:00Z\topen\t/repo\t/wt\towner\t"
            "attempt_schema_version=2,attempt_id=att-owner-1\n",
            encoding="utf-8",
        )
        message = rewake.receipt(launch, "attention", "terminal-quiescent", self.root)
        self.assertIn("required_action=complete-open", message)
        # A guard-rejected harvest command an owner cannot act on (SD-97) is the
        # incident this reproduces: the instruction must name this exact
        # registry rather than let dispatch-harvest.py fall back to its default.
        self.assertIn(f"--jobs {self.jobs}", message)
        self.assertIn("--attempt-id att-owner-1", message)
        self.assertIn("--status open --mark-done", message)

    def test_receipt_names_the_shared_harvest_entry_point_not_a_mutable_root(self) -> None:
        # The open-row line names this tree's shared entry point on every
        # harness (PG-35), never the Codex wrapper and never a mutable
        # AGENT_HOME checkout the hook may have inherited.
        launch = rewake.parse_launch(self.payload())
        assert launch is not None
        sealed_home = self.root / "sealed-release"
        (sealed_home / "core").mkdir(parents=True)
        (sealed_home / "core" / "CORE.md").write_text("fixture\n", encoding="utf-8")
        self.jobs.write_text(
            "2026-08-06T00:00:00Z\topen\t/repo\t/wt\towner\t"
            f"attempt_schema_version=2,attempt_id=att-owner-1,launch_home={sealed_home}\n",
            encoding="utf-8",
        )
        mutable_root = self.root / "mutable-checkout"
        mutable_root.mkdir()
        message = rewake.receipt(launch, "attention", "terminal-quiescent", mutable_root)
        commands = JOIN.harvest_command_lines(message)
        self.assertEqual(len(commands), 1, message)
        self.assertEqual(shlex.split(commands[0])[:2],
                         ["python3", str(JOIN.ROOT / "utilities" / "dispatch-harvest.py")])
        self.assertNotIn("/adapters/", message)
        self.assertNotIn(str(mutable_root), message)

    def test_sealed_launch_home_harvest_is_admitted_after_release_rotation(self) -> None:
        # SD-115 axis 4 R1 (conditional, plan.md §8): once (a) seals a row's
        # `launch_home` to the resolved OLD release, a rotation that moves
        # `current`/AGENT_HOME/ROOT to a NEW release means a harvest command
        # naming the OLD sealed release's shared entry point must still be
        # admitted by the supervisor's own command guard --
        # `dispatch_completion_join.py`'s `_local_contract_path`.
        launch = rewake.parse_launch(self.payload())
        assert launch is not None
        sealed_home = self.root / "sealed-old-release"
        (sealed_home / "utilities").mkdir(parents=True)
        (sealed_home / "utilities" / "dispatch-harvest.py").write_text("", encoding="utf-8")
        (sealed_home / "core").mkdir()
        (sealed_home / "core" / "CORE.md").write_text("fixture\n", encoding="utf-8")
        self.jobs.write_text(
            "2026-08-06T00:00:00Z\topen\t/repo\t/wt\towner\t"
            f"attempt_schema_version=2,attempt_id=att-owner-1,launch_home={sealed_home}\n",
            encoding="utf-8",
        )
        new_release = self.root / "new-release"
        (new_release / "core").mkdir(parents=True)
        (new_release / "core" / "CORE.md").write_text("fixture\n", encoding="utf-8")

        harvest_line = (f"python3 {sealed_home / 'utilities' / 'dispatch-harvest.py'} "
                        f"--jobs {self.jobs} --attempt-id att-owner-1 --status open --mark-done")
        self.assertEqual(JOIN.harvest_command_lines(harvest_line), [harvest_line])

        with mock.patch.dict(os.environ, {"AGENT_HOME": str(new_release)}, clear=False), \
             patch_split(JOIN, "ROOT", new_release):
            action = JOIN.classify_supervised_shell_command(
                base=new_release,
                command=harvest_line.strip(),
                open_attempt_ids={"att-owner-1"},
                parent_slug="owner",
                jobs=self.jobs,
            )
        if action is None:
            raise AssertionError(
                "R1 REPRODUCED: _local_contract_path rejects the sealed OLD "
                "release's harvest command once ROOT/AGENT_HOME rotate to a "
                "NEW release -- plan.md §8 R1/§9 decision: "
                "_local_contract_path's roots must be extended to accept a "
                "valid harness root named by the row's own sealed launch_home."
            )
        self.assertEqual(action.attempt_id, "att-owner-1")

    def test_stale_ready_snapshot_uses_current_done_failure_action(self) -> None:
        launch = rewake.parse_launch(self.payload())
        assert launch is not None
        self.jobs.write_text(
            "2026-08-06T00:00:00Z\tdone\t/repo\t/wt\towner\t"
            "attempt_schema_version=2,attempt_id=att-owner-1,note=dead-worker-fail\n",
            encoding="utf-8",
        )
        message = rewake.receipt(launch, "ready", "terminal-quiescent", self.root)
        self.assertIn("reason=terminal-failure-or-unclosed", message)
        self.assertIn("required_action=inspect-done-failure", message)
        self.assertNotIn("--status open", message)

    def test_unrelated_hook_payload_is_a_silent_noop(self) -> None:
        payload = self.payload(tool_name="Read")
        with mock.patch.object(rewake.sys, "stdin", io.StringIO(__import__("json").dumps(payload))):
            self.assertEqual(rewake.main(), 0)

    def test_intact_stdout_never_consults_the_registry(self) -> None:
        self.jobs.write_text(self.row(status="done"), encoding="utf-8")
        launch = rewake.parse_launch(self.payload())
        assert launch is not None
        self.assertEqual(launch.armed, "stdout")
        payload = self.payload()
        with mock.patch.object(rewake.sys, "stdin", io.StringIO(json.dumps(payload))), (
            mock.patch.object(rewake, "registry_launch")
        ) as fallback, mock.patch.object(
            rewake, "wait_for_attempt", return_value=("ready", "terminal-quiescent")
        ), mock.patch.object(rewake.sys, "stdout", io.StringIO()):
            self.assertEqual(rewake.main(), 2)  # a real row behind the receipt: terminal wake
        fallback.assert_not_called()


class RegistryConfirmArmTest(unittest.TestCase):
    """A filtered `dispatch-owner --start` stdout still arms from the registry."""

    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.jobs = self.root / "jobs.log"
        self.jobs.write_text(self.row(), encoding="utf-8")
        # AGENT_HOME must resolve to a real checkout that carries
        # utilities/dispatch-attempt-ready.py -- main() checks
        # `readiness.is_file()` before calling the (here mocked)
        # wait_for_attempt, so an isolated *empty* AGENT_HOME (unlike
        # AGENT_DISPATCH_JOBS, which is a bare path) sends this suite down
        # the readiness-helper-missing bridge-error branch instead of the
        # path each test's `code == 2` assertion expects. This repo
        # checkout is that real, self-contained checkout.
        self.agent_home = MODULE_PATH.parents[1]
        self.environment = mock.patch.dict(
            os.environ,
            {"AGENT_DISPATCH_JOBS": str(self.jobs), "AGENT_HOME": str(self.agent_home),
             "AGENT_CLAUDE_REWAKE_MAX_SECONDS": "1", "AGENT_CLAUDE_REWAKE_INTERVAL_SECONDS": "1"},
            clear=False,
        )
        self.environment.start()
        self.addCleanup(self.environment.stop)

    def _ready_after_terminal(self, launch, *_args, **_kwargs):
        for line in reversed(self.jobs.read_text().splitlines()):
            fields = line.split("\t")
            if f"attempt_id={launch.attempt_id}" in fields[5].split(","):
                fields[1] = "done"
                with self.jobs.open("a") as registry:
                    registry.write("\t".join(fields) + "\n")
                break
        return "ready", "terminal-quiescent"

    def stamp(self, age_seconds: float = 0.0) -> str:
        moment = datetime.now(timezone.utc) - timedelta(seconds=age_seconds)
        return moment.isoformat().replace("+00:00", "Z")

    def row(
        self,
        *,
        attempt_id: str = "att-owner-1",
        status: str = "open",
        parent_sid: str = "session-1",
        age_seconds: float = 0.0,
        slug: str = "slug",
        worktree: str = "/repo",
        **overrides: str,
    ) -> str:
        metadata = {
            "attempt_schema_version": "2",
            "capability": "autopilot-code",
            "dispatch_depth": "1",
            "worker_type": "owner",
            "parent_sid": parent_sid,
            "parent_completion_delivery": "claude-parent-runtime",
            "launch_claimed": "1",
            "launch_started": "1",
            "attempt_id": attempt_id,
        }
        metadata.update(overrides)
        pipe = ",".join(f"{key}={value}" for key, value in metadata.items())
        columns = [self.stamp(age_seconds), status, "/repo", worktree, slug, pipe]
        return "\t".join(columns) + "\n"

    def payload(self, *, stdout: str = "check=ok", **replacements):
        payload = {
            "hook_event_name": "PostToolUse",
            "tool_name": "Bash",
            "session_id": "session-1",
            "tool_input": {
                "command": "python3 utilities/dispatch-owner.py --start --slug owner | tail -5"
            },
            "tool_response": {"stdout": stdout, "stderr": ""},
        }
        payload.update(replacements)
        return payload

    def arm(self, payload=None):
        resolved = rewake.registry_launch(payload or self.payload())
        if resolved is None or isinstance(resolved, rewake.ArmRefusal):
            return None
        launch, claim = resolved
        self.assertEqual(claim.attempt_id, launch.attempt_id)
        self.assertTrue(claim.path.is_file())
        return launch

    def ledger(self, attempt_id: str) -> dict:
        return json.loads(rewake.arm_path(self.jobs, attempt_id).read_text(encoding="utf-8"))

    def holder_exited(self, attempt_id: str) -> None:
        """The real hook process exits right after settling; this test process
        lives on, so mark the ledger holder dead the way exit would."""
        path = rewake.arm_path(self.jobs, attempt_id)
        record = json.loads(path.read_text(encoding="utf-8"))
        record["holder"] = DEAD_HOLDER
        path.write_text(json.dumps(record), encoding="utf-8")

    def test_filtered_stdout_arms_from_the_single_matching_row(self) -> None:
        launch = self.arm()
        assert launch is not None
        self.assertEqual(launch.attempt_id, "att-owner-1")
        self.assertEqual(launch.jobs, self.jobs)
        self.assertEqual(launch.session_id, "session-1")
        self.assertEqual(launch.armed, "registry")
        record = self.ledger("att-owner-1")
        self.assertEqual((record["state"], record["arms"], record["session_id"]), ("waiting", 1, "session-1"))
        self.assertEqual(record["holder"][0], str(os.getpid()))

    def test_codex_and_opencode_owner_attempts_arm_the_original_claude_parent(self) -> None:
        for harness in ("codex", "opencode"):
            attempt_id = f"att-{harness}-owner"
            with self.subTest(harness=harness):
                self.jobs.write_text(self.row(attempt_id=attempt_id, harness=harness,
                    parent_sid="session-1", parent_completion_delivery="claude-parent-runtime"),
                    encoding="utf-8")
                launch = self.arm()
                assert launch is not None
                self.assertEqual((launch.attempt_id, launch.session_id), (attempt_id, "session-1"))
                ledger = self.ledger(attempt_id)
                self.assertEqual((ledger["state"], ledger["session_id"]), ("waiting", "session-1"))

    def test_a_wave_of_starts_is_armed_one_row_per_call_oldest_first(self) -> None:
        # Five concurrent fleet owners (2026-09-01) made every same-session
        # candidate window ambiguous for the old command-slug narrowing. The
        # ledger makes the order irrelevant: each Bash call's hook takes one
        # unclaimed row, so N starts in N calls arm N waiters, and an N+1th
        # call finds nothing left to take.
        self.jobs.write_text(
            self.row(attempt_id="att-owner-a", slug="cleanup-a", age_seconds=20)
            + self.row(attempt_id="att-owner-b", slug="cleanup-b", age_seconds=10),
            encoding="utf-8",
        )
        first = self.arm(self.payload(tool_input={"command": "python3 dispatch-owner.py --start --slug cleanup-b | grep x"}))
        second = self.arm(self.payload(tool_input={"command": "ls"}))
        self.assertEqual([first.attempt_id, second.attempt_id], ["att-owner-a", "att-owner-b"])
        self.assertIsNone(self.arm())

    def test_a_second_claim_for_a_live_holder_is_refused(self) -> None:
        # Two parallel tool calls (or one call's stdout path racing a later
        # call's registry path) converge on one waiter per attempt.
        self.assertIsInstance(rewake.claim_arm(self.jobs, "att-owner-1", "session-1", fresh=True), rewake.ArmClaim)
        refusal = rewake.claim_arm(self.jobs, "att-owner-1", "session-1", fresh=True)
        self.assertEqual((refusal.reason, refusal.watched), ("held-live", True))
        self.assertIsNone(self.arm())

    def test_eight_processes_racing_for_one_attempt_produce_one_claim(self) -> None:
        # The flock is what makes arming exactly-once under parallel tool
        # calls; a sequential second claim cannot prove that (review R1 minor).
        # Every racer must still be *alive* while the others try, or this
        # asserts something the contract does not promise: a claim whose holder
        # has exited is legitimately re-takable, so short-lived children give
        # two honest winners whenever the first finishes before the last
        # starts. That is what made this case flaky under load rather than a
        # real mutual-exclusion failure (CI 2026-09-10: `['held-live', 'won',
        # ..., 'won', 'held-live']`). Each child reports its verdict and then
        # waits for the parent's release file, so all eight attempts land
        # inside the winner's lifetime; the child's own deadline keeps a lost
        # release from hanging the suite. A real file, not `-c`: the wait needs
        # a `while` statement, which a semicolon-joined one-liner cannot hold.
        release = self.root / "race-release"
        racer = self.root / "racer.py"
        racer.write_text(
            "import importlib.util, sys, pathlib, time\n"
            f"spec = importlib.util.spec_from_file_location('h', {str(MODULE_PATH)!r})\n"
            "m = importlib.util.module_from_spec(spec)\n"
            "sys.modules['h'] = m\n"
            "spec.loader.exec_module(m)\n"
            f"r = m.claim_arm(pathlib.Path({str(self.jobs)!r}), 'att-owner-1', 'session-1', fresh=True)\n"
            "print('won' if isinstance(r, m.ArmClaim) else r.reason, flush=True)\n"
            f"gate = pathlib.Path({str(release)!r})\n"
            "deadline = time.monotonic() + 60\n"
            "while not gate.exists() and time.monotonic() < deadline:\n"
            "    time.sleep(0.02)\n",
            encoding="utf-8",
        )
        procs = [subprocess.Popen([sys.executable, str(racer)], stdout=subprocess.PIPE,
                                  stderr=subprocess.STDOUT, text=True) for _ in range(8)]
        try:
            results = [(proc.stdout.readline() or "").strip() for proc in procs]
        finally:
            release.write_text("go", encoding="utf-8")
            for proc in procs:
                proc.communicate()
        self.assertEqual(results.count("won"), 1, results)
        self.assertEqual(set(results) - {"won"}, {"held-live"}, results)

    def test_a_dead_holder_is_reclaimed_but_an_alive_one_is_not(self) -> None:
        sleeper = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
        self.addCleanup(sleeper.kill)
        path = rewake.arm_path(self.jobs, "att-owner-1")
        path.parent.mkdir(parents=True, exist_ok=True)
        alive = list(rewake._process_identity(sleeper.pid))
        record = {"schema": 1, "attempt_id": "att-owner-1", "session_id": "session-1",
                  "holder": alive, "state": "waiting", "arms": 1, "gate_delivery_id": None}
        path.write_text(json.dumps(record), encoding="utf-8")
        self.assertIsNone(self.arm())
        sleeper.kill()
        sleeper.wait()
        launch = self.arm()
        assert launch is not None
        self.assertEqual((launch.attempt_id, launch.armed), ("att-owner-1", "registry-rearm"))
        self.assertEqual(self.ledger("att-owner-1")["arms"], 2)

    def test_a_stale_row_is_refused_first_time_but_a_lapsed_claim_is_rearmed_regardless_of_age(self) -> None:
        self.jobs.write_text(self.row(age_seconds=4_000), encoding="utf-8")
        self.assertIsNone(self.arm())
        path = rewake.arm_path(self.jobs, "att-owner-1")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"schema": 1, "attempt_id": "att-owner-1", "session_id": "session-1",
                                    "holder": DEAD_HOLDER, "state": "lapsed", "arms": 3,
                                    "gate_delivery_id": None}), encoding="utf-8")
        launch = self.arm()
        assert launch is not None
        self.assertEqual(launch.armed, "registry-rearm")
        self.assertEqual(self.ledger("att-owner-1")["arms"], 4)

    def test_a_blank_record_left_by_a_machine_crash_is_retaken_by_the_rows_own_session(self) -> None:
        # 2026-12-22: the machine stopped before the renamed record's bytes reached the disk; the
        # owner kept running, and no later call could watch it again.
        self.jobs.write_text(self.row(age_seconds=4_000), encoding="utf-8")
        path = rewake.arm_path(self.jobs, "att-owner-1")
        path.parent.mkdir(parents=True, exist_ok=True)
        for blank in ("", "\0" * 371):
            for event in ("PostToolUse", "SessionStart"):
                with self.subTest(size=len(blank), event=event):
                    path.write_text(blank, encoding="utf-8")
                    self.assertEqual(rewake.claim_arm(self.jobs, "att-owner-1", "session-2", fresh=True).reason,
                                     "foreign-session")
                    self.assertEqual(path.read_text(encoding="utf-8"), blank)
                    launch = self.arm(self.payload(hook_event_name=event))
                    self.assertIsNotNone(launch)
                    self.assertEqual((launch.attempt_id, launch.armed), ("att-owner-1", "registry-rearm"))
                    self.assertEqual((self.ledger("att-owner-1")["state"], self.ledger("att-owner-1")["arms"]),
                                     ("waiting", 1))
        # Its row is gone: whose wait it was cannot be told, so nobody takes it.
        path.write_text("", encoding="utf-8")
        self.jobs.write_text("", encoding="utf-8")
        self.assertEqual(rewake.claim_arm(self.jobs, "att-owner-1", "session-1", fresh=True).reason,
                         "handover-unreadable")

    def test_ended_exhausted_foreign_or_unreadable_claims_never_rearm(self) -> None:
        path = rewake.arm_path(self.jobs, "att-owner-1")
        path.parent.mkdir(parents=True, exist_ok=True)
        base = {"schema": 1, "attempt_id": "att-owner-1", "session_id": "session-1",
                "holder": DEAD_HOLDER, "state": "lapsed", "arms": 1, "gate_delivery_id": None}
        for label, record, reason in (
            ("ended", {**base, "state": "ended"}, "ended"),
            ("exhausted", {**base, "arms": rewake.ARM_LIMIT}, "exhausted"),
            ("foreign-session", {**base, "session_id": "session-2"}, "foreign-session"),
            ("unknown-state", {**base, "state": "armed"}, "unreadable"),
            ("wrong-schema", {**base, "schema": 99}, "unreadable"),
        ):
            with self.subTest(label=label):
                path.write_text(json.dumps(record), encoding="utf-8")
                self.assertIsNone(self.arm())
                self.assertEqual(rewake.claim_arm(self.jobs, "att-owner-1", "session-1", fresh=True).reason, reason)
        path.write_text("{not json", encoding="utf-8")
        self.assertIsNone(self.arm())
        self.assertEqual(rewake.claim_arm(self.jobs, "att-owner-1", "session-1", fresh=True).reason, "unreadable")

    def test_a_long_wait_can_rearm_at_the_limit(self) -> None:
        now = datetime.now(timezone.utc)
        self.jobs.write_text(self.row(age_seconds=86_400), encoding="utf-8")
        path = rewake.arm_path(self.jobs, "att-owner-1")
        path.parent.mkdir(parents=True, exist_ok=True)
        for state, elapsed, event in (
            ("waiting", 21_600, "SessionStart"),  # Native hook timeout killed the holder.
            ("lapsed", 20_760, "Stop"),          # A sibling took the boundary wake.
            ("lapsed", 601, "PostToolUse"),
        ):
            with self.subTest(state=state, elapsed=elapsed, event=event):
                record = {"schema": 1, "attempt_id": "att-owner-1", "session_id": "session-1",
                          "holder": DEAD_HOLDER, "state": state, "arms": rewake.ARM_LIMIT,
                          "armed_at": (now - timedelta(seconds=elapsed)).isoformat()}
                if state == "lapsed":
                    record["settled_at"] = now.isoformat()
                path.write_text(json.dumps(record), encoding="utf-8")
                launch = self.arm(self.payload(hook_event_name=event))
                self.assertIsNotNone(launch)
                self.assertEqual(launch.armed, "registry-rearm")
                self.assertEqual(self.ledger("att-owner-1")["arms"], 1)
                self.assertIsNone(self.arm())  # The new holder owns this wait.

    def test_rapid_rearms_exhaust_the_budget(self) -> None:
        for arms in range(1, rewake.ARM_LIMIT + 1):
            claim = rewake.claim_arm(self.jobs, "att-owner-1", "session-1", fresh=True)
            self.assertIsInstance(claim, rewake.ArmClaim)
            self.assertEqual(claim.arms, arms)
            self.assertTrue(rewake.settle_arm(claim, "lapsed"))
        # Even if the next call is delayed, the previous settled wait was short.
        record = self.ledger("att-owner-1")
        now = datetime.now(timezone.utc)
        record.update(armed_at=(now - timedelta(seconds=900)).isoformat(),
                      settled_at=(now - timedelta(seconds=301)).isoformat())
        claim.path.write_text(json.dumps(record), encoding="utf-8")
        self.assertEqual(rewake.registry_launch(self.payload()).reason, "exhausted")
        self.assertEqual(rewake.boundary_launch(self.payload(hook_event_name="Stop")).reason, "exhausted")
        self.assertEqual(rewake.claim_arm(self.jobs, "att-owner-1", "session-1", fresh=True).reason, "exhausted")

    def test_a_live_pid_whose_identity_cannot_be_read_counts_as_alive(self) -> None:
        # Review R1 M1: a transient /proc read failure is not a death.
        claim = rewake.claim_arm(self.jobs, "att-owner-1", "session-1", fresh=True)
        assert isinstance(claim, rewake.ArmClaim)
        with mock.patch.object(rewake, "_process_identity", return_value=None):
            self.assertTrue(rewake._holder_alive(list(claim.holder)))
        self.assertFalse(rewake._holder_alive(DEAD_HOLDER))                  # pid does not exist
        self.assertFalse(rewake._holder_alive([str(os.getpid()), "0", DEAD_HOLDER[2]]))  # live pid, wrong start: reuse
        self.assertTrue(rewake._holder_alive([str(os.getpid()), "0", "pid:[0]"]))       # another namespace: unobservable

    def test_a_holder_from_another_pid_namespace_is_never_declared_dead(self) -> None:
        # Top review M3: a pid is a coordinate in the holder's namespace; from
        # another one the number means nothing, so the holder counts as alive.
        foreign = ["4194304", "0", "pid:[4026531999]"]
        self.assertTrue(rewake._holder_alive(foreign))
        path = rewake.arm_path(self.jobs, "att-owner-1")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"schema": 1, "attempt_id": "att-owner-1", "session_id": "session-1",
                                    "holder": foreign, "state": "waiting", "arms": 1, "gate_delivery_id": None}), encoding="utf-8")
        self.assertEqual(rewake.claim_arm(self.jobs, "att-owner-1", "session-1", fresh=True).reason, "held-live")

    def test_a_symlink_swapped_in_after_validation_is_not_followed(self) -> None:
        # Top review N1: the registry is read through O_NOFOLLOW, so a link
        # placed at the trusted path between validation and read is refused.
        other = self.root / "other.log"
        other.write_text(self.row(attempt_id="att-replaced"), encoding="utf-8")
        self.assertEqual([a for a, _ in rewake._session_owner_rows(self.jobs, "session-1")], ["att-owner-1"])
        self.jobs.unlink()
        self.jobs.symlink_to(other)
        self.assertIsNone(rewake._read_registry_lines(self.jobs))
        self.assertEqual(rewake._session_owner_rows(self.jobs, "session-1"), [])

    def test_a_proven_start_whose_ledger_is_unreadable_says_so(self) -> None:
        # Review R1 M2: a claim failure that leaves nobody watching is a loss,
        # and a loss is loud; only a watched attempt stays silent.
        path = rewake.arm_path(self.jobs, "att-owner-1")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("{not json", encoding="utf-8")
        stdout = "\n".join(("check=ok", "status=start", "dispatch_depth=1", "worker_type=owner",
                            "parent_completion_delivery=claude-parent-runtime", "registered=1", "started=1",
                            "attempt_id=att-owner-1", "parent_session_id=session-1", f"job_registry={self.jobs}"))
        with mock.patch.object(rewake.sys, "stdin", io.StringIO(json.dumps(self.payload(stdout=stdout)))), \
             mock.patch.object(rewake.sys, "stdout", io.StringIO()), \
             mock.patch.object(rewake.sys, "stderr", io.StringIO()) as err:
            self.assertEqual(rewake.main(), 2)
        self.assertIn("reason=unreadable", err.getvalue())

    def test_a_receipt_naming_a_forged_registry_binds_nothing(self) -> None:
        # Review R2 B1: the receipt may name the trusted registry (env, else
        # canonical), never replace it -- a writable file full of
        # self-described rows is not a registry.
        forged = self.root / "forged.log"
        forged.write_text(self.row(attempt_id="att-forged"), encoding="utf-8")
        self.jobs.write_text("", encoding="utf-8")
        stdout = "\n".join(("check=ok", "status=start", "dispatch_depth=1", "worker_type=owner",
                            "parent_completion_delivery=claude-parent-runtime", "registered=1", "started=1",
                            "attempt_id=att-forged", "parent_session_id=session-1", f"job_registry={forged}"))
        self.assertIsNone(rewake.parse_launch(self.payload(stdout=stdout)))
        with mock.patch.object(rewake.sys, "stdin", io.StringIO(json.dumps(self.payload(stdout=stdout)))), \
             mock.patch.object(rewake.sys, "stdout", io.StringIO()), \
             mock.patch.object(rewake.sys, "stderr", io.StringIO()) as err:
            self.assertEqual(rewake.main(), 2)
        self.assertIn("state=not-armed", err.getvalue())
        self.assertFalse((forged.parent / rewake.ARM_DIRECTORY / "att-forged.json").exists())
        # the same receipt naming the trusted registry, whose row proves it, arms
        self.jobs.write_text(self.row(attempt_id="att-forged"), encoding="utf-8")
        launch = rewake.parse_launch(self.payload(stdout=stdout.replace(str(forged), str(self.jobs))))
        assert launch is not None
        self.assertEqual((launch.attempt_id, launch.jobs), ("att-forged", self.jobs))

    def test_an_unusable_inherited_registry_trusts_nothing(self) -> None:
        # Review R3 B1: when AGENT_DISPATCH_JOBS is set but unusable, the hook
        # must not quietly trust the canonical registry in its place.
        link = self.root / "inherited-link.log"
        link.symlink_to(self.jobs)
        for bad in (str(link), str(self.root / "absent.log"), ""):
            with self.subTest(inherited=bad), \
                 mock.patch.dict(os.environ, {"AGENT_DISPATCH_JOBS": bad}), \
                 mock.patch.object(rewake, "_canonical_jobs", return_value=str(self.jobs)):
                self.assertIsNone(rewake._trusted_jobs())
                self.assertIsNone(rewake.parse_launch(self.payload(stdout=f"check=ok\njob_registry={self.jobs}")))
                self.assertIsNone(self.arm())
        with mock.patch.dict(os.environ, {}, clear=True), \
             mock.patch.object(rewake, "_canonical_jobs", return_value=str(self.jobs)):
            self.assertEqual(rewake._trusted_jobs(), self.jobs)  # absent variable: canonical

    def test_ended_is_sealed_only_after_the_receipt_went_out(self) -> None:
        # Review R2 B2: a crash between classification and emission must leave
        # the claim re-armable, or the wake is lost forever.
        with mock.patch.object(rewake.sys, "stdin", io.StringIO(json.dumps(self.payload()))), \
             mock.patch.object(rewake, "wait_for_attempt", side_effect=self._ready_after_terminal), \
             mock.patch.object(rewake, "classified_receipt", side_effect=RuntimeError("crash")), \
             mock.patch.object(rewake.sys, "stdout", io.StringIO()), \
             mock.patch.object(rewake.sys, "stderr", io.StringIO()):
            with self.assertRaises(RuntimeError):
                rewake.main()
        self.assertEqual(self.ledger("att-owner-1")["state"], "waiting")
        self.holder_exited("att-owner-1")
        launch = self.arm(self.payload(tool_input={"command": "ls"}))
        assert launch is not None
        self.assertEqual(launch.armed, "registry-rearm")

    def test_the_registry_path_keeps_the_receipt_named_attempts_refusal(self) -> None:
        # Review R2 M2: a partially filtered receipt whose row is stale says
        # `not-fresh`, not a generic `unclaimed`.
        self.jobs.write_text(self.row(attempt_id="att-owner-a", age_seconds=5)
                             + self.row(attempt_id="att-owner-b", age_seconds=4_000), encoding="utf-8")
        self.assertIsInstance(rewake.claim_arm(self.jobs, "att-owner-a", "session-1", fresh=True), rewake.ArmClaim)
        stdout = "check=ok\nstatus=start\nregistered=1\nstarted=1\nattempt_id=att-owner-b\nparent_session_id=session-1"
        refusal = rewake.registry_launch(self.payload(stdout=stdout))
        self.assertEqual(refusal.reason, "not-fresh")
        with mock.patch.object(rewake.sys, "stdin", io.StringIO(json.dumps(self.payload(stdout=stdout)))), \
             mock.patch.object(rewake.sys, "stdout", io.StringIO()), \
             mock.patch.object(rewake.sys, "stderr", io.StringIO()) as err:
            self.assertEqual(rewake.main(), 2)
        self.assertIn("reason=not-fresh", err.getvalue())

    def test_retention_prunes_old_ended_and_ancient_records_only(self) -> None:
        directory = rewake.arm_directory(self.jobs)
        directory.mkdir(parents=True, exist_ok=True)
        now = time.time()
        live = list(rewake._process_identity(os.getpid()))
        cases = {
            "att-ended-old": ({"state": "ended"}, 8 * 86_400, False),
            "att-ended-recent": ({"state": "ended"}, 86_400, True),
            "att-lapsed-old": ({"state": "lapsed"}, 8 * 86_400, True),
            "att-lapsed-ancient": ({"state": "lapsed"}, 31 * 86_400, False),
            "att-waiting-dead-ancient": ({"state": "waiting"}, 31 * 86_400, False),
            # review R2 M1: a live (or unobservable) holder's claim is never pruned
            "att-waiting-live-ancient": ({"state": "waiting", "holder": live}, 31 * 86_400, True),
            "att-gate-live-ancient": ({"state": "gate-wake-sent", "holder": live}, 31 * 86_400, True),
        }
        for name, (record, age, _kept) in cases.items():
            path = directory / f"{name}.json"
            path.write_text(json.dumps({"schema": 1, "attempt_id": name, "session_id": "session-1",
                                        "holder": DEAD_HOLDER, "arms": 1, **record}), encoding="utf-8")
            os.utime(path, (now - age, now - age))
        lock = directory / ".lock"; lock.write_text("", encoding="utf-8"); os.utime(lock, (now - 40 * 86_400,) * 2)
        self.assertIsInstance(rewake.claim_arm(self.jobs, "att-owner-1", "session-1", fresh=True), rewake.ArmClaim)
        for name, (_record, _age, kept) in cases.items():
            with self.subTest(name=name):
                self.assertEqual((directory / f"{name}.json").exists(), kept)
        self.assertTrue(lock.exists())

    def test_a_preserved_prefix_cannot_starve_expired_records_behind_it(self) -> None:
        # Review R3 M2: the scan window rotates, so a full window of live
        # holders in front does not keep an expired record behind it forever.
        directory = rewake.arm_directory(self.jobs)
        directory.mkdir(parents=True, exist_ok=True)
        now = time.time()
        live = list(rewake._process_identity(os.getpid()))
        for index in range(rewake.ARM_PRUNE_SCAN_LIMIT):
            path = directory / f"att-a{index:04d}.json"
            path.write_text(json.dumps({"schema": 1, "attempt_id": path.stem, "session_id": "session-1",
                                        "holder": live, "state": "waiting", "arms": 1}), encoding="utf-8")
            os.utime(path, (now - 31 * 86_400,) * 2)
        expired = directory / "att-zzz-lapsed.json"
        expired.write_text(json.dumps({"schema": 1, "attempt_id": "att-zzz-lapsed", "session_id": "session-1",
                                       "holder": DEAD_HOLDER, "state": "lapsed", "arms": 1}), encoding="utf-8")
        os.utime(expired, (now - 31 * 86_400,) * 2)
        rewake._prune_arm_directory(directory, now)   # first window: the live prefix only
        self.assertTrue(expired.exists())
        rewake._prune_arm_directory(directory, now)   # next window starts after the cursor
        self.assertFalse(expired.exists())
        self.assertEqual(len(list(directory.glob("att-a*.json"))), rewake.ARM_PRUNE_SCAN_LIMIT)

    def test_settle_records_the_outcome_only_for_the_holder(self) -> None:
        claim = rewake.claim_arm(self.jobs, "att-owner-1", "session-1", fresh=True)
        assert isinstance(claim, rewake.ArmClaim)
        self.assertTrue(rewake.settle_arm(claim, "gate-wake-sent", gate_delivery_id="delivery-x"))
        record = self.ledger("att-owner-1")
        self.assertEqual((record["state"], record["gate_delivery_id"]), ("gate-wake-sent", "delivery-x"))
        stranger = rewake.ArmClaim(path=claim.path, attempt_id="att-owner-1", session_id="session-1",
                                   arms=1, holder=tuple(DEAD_HOLDER))
        self.assertFalse(rewake.settle_arm(stranger, "ended"))
        self.assertFalse(rewake.settle_arm(claim, "bogus"))
        self.assertEqual(self.ledger("att-owner-1")["state"], "gate-wake-sent")

    def test_a_partially_filtered_receipt_still_arms_from_the_registry(self) -> None:
        # grep-filtered stdout: started=1 survives but the fields the stdout
        # fast path needs do not. Silence here lost four fleet wakes on
        # 2026-09-01; the ledger arms the rows one call at a time instead.
        self.jobs.write_text(
            self.row(attempt_id="att-owner-a", slug="cleanup-a", age_seconds=5)
            + self.row(attempt_id="att-owner-b", slug="cleanup-b"),
            encoding="utf-8",
        )
        stdout = "check=ok\nstatus=start\nregistered=1\nstarted=1\nattempt_id=att-owner-b"
        with mock.patch.object(rewake.sys, "stdin", io.StringIO(json.dumps(self.payload(stdout=stdout)))), \
             mock.patch.object(rewake, "wait_for_attempt", side_effect=self._ready_after_terminal) as wait, \
             mock.patch.object(rewake.sys, "stdout", io.StringIO()), \
             mock.patch.object(rewake.sys, "stderr", io.StringIO()) as err:
            self.assertEqual(rewake.main(), 2)
        self.assertEqual(wait.call_args.args[0].attempt_id, "att-owner-a")
        self.assertNotIn("state=not-armed", err.getvalue())
        self.assertEqual(self.ledger("att-owner-a")["state"], "ended")

    def test_a_started_receipt_with_no_registry_emits_one_typed_notice(self) -> None:
        stdout = "\n".join(("check=ok", "status=start", "registered=1", "started=1",
                            "attempt_id=att-owner-b", "parent_session_id=session-1"))
        payload = self.payload(stdout=stdout)
        with mock.patch.dict(os.environ, {}, clear=True), \
             mock.patch.object(rewake, "_canonical_jobs", return_value=None), \
             mock.patch.object(rewake.sys, "stdin", io.StringIO(json.dumps(payload))), \
             mock.patch.object(rewake.sys, "stdout", io.StringIO()) as out, \
             mock.patch.object(rewake.sys, "stderr", io.StringIO()) as err:
            self.assertEqual(rewake.main(), 2)
        self.assertIn("state=not-armed", err.getvalue())
        self.assertIn("attempt_id=att-owner-b", err.getvalue())
        self.assertIn("state=not-armed", json.loads(out.getvalue())["systemMessage"])
        # The fallback it names is an absolute command, never a bare name off PATH.
        self.assertRegex(err.getvalue(), r" /\S+/utilities/dispatch-wait\.sh --attempt-id att-owner-b --max \d+")

    def test_a_started_receipt_whose_attempt_is_already_watched_stays_silent(self) -> None:
        self.assertIsInstance(rewake.claim_arm(self.jobs, "att-owner-1", "session-1", fresh=True), rewake.ArmClaim)
        stdout = "\n".join(("check=ok", "status=start", "registered=1", "started=1",
                            "attempt_id=att-owner-1", "parent_session_id=session-1"))
        with mock.patch.object(rewake.sys, "stdout", io.StringIO()) as out, \
             mock.patch.object(rewake.sys, "stderr", io.StringIO()) as err:
            self.assertEqual(rewake.no_arm_notice(self.payload(stdout=stdout)), 0)
        self.assertEqual((out.getvalue(), err.getvalue()), ("", ""))

    def test_a_failed_start_stays_silent_without_a_notice(self) -> None:
        # No registered row exists (the start failed before registration) and
        # stdout says so itself -- the notice must not shout over it.
        self.jobs.write_text("", encoding="utf-8")
        stdout = "check=failed\nreason=invalid-dispatch-capability-mode"
        payload = self.payload(stdout=stdout)
        with mock.patch.object(rewake.sys, "stdin", io.StringIO(json.dumps(payload))), \
             mock.patch.object(rewake.sys, "stdout", io.StringIO()) as out, \
             mock.patch.object(rewake.sys, "stderr", io.StringIO()) as err:
            self.assertEqual(rewake.main(), 0)
        self.assertEqual(out.getvalue(), "")
        self.assertEqual(err.getvalue(), "")

    def test_registry_armed_run_reaches_the_unchanged_wait_path(self) -> None:
        with mock.patch.object(rewake.sys, "stdin", io.StringIO(json.dumps(self.payload()))), (
            mock.patch.object(
                rewake, "wait_for_attempt", side_effect=self._ready_after_terminal
            )
        ) as wait, mock.patch.object(rewake.sys, "stdout", io.StringIO()) as stdout, \
             mock.patch.object(rewake.sys, "stderr", io.StringIO()):
            self.assertEqual(rewake.main(), 2)
            message = json.loads(stdout.getvalue())["systemMessage"]
        self.assertEqual(wait.call_args.args[0].attempt_id, "att-owner-1")
        self.assertIn("armed=registry", message)
        self.assertIn("attempt_id=att-owner-1", message)
        self.assertEqual(self.ledger("att-owner-1")["state"], "ended")

    def test_a_missing_readiness_helper_lapses_the_claim(self) -> None:
        # Review R1 B3: a helper missing from this call's agent home is a lapse
        # the next Bash call may recover from, never a permanent end.
        with mock.patch.object(rewake.sys, "stdin", io.StringIO(json.dumps(self.payload()))), \
             mock.patch.object(rewake, "agent_home", return_value=self.root / "no-such-home"), \
             mock.patch.object(rewake.sys, "stdout", io.StringIO()), \
             mock.patch.object(rewake.sys, "stderr", io.StringIO()):
            self.assertEqual(rewake.main(), 0)
        self.assertEqual(self.ledger("att-owner-1")["state"], "lapsed")

    def test_a_timed_out_wait_lapses_and_the_next_call_rearms(self) -> None:
        with mock.patch.object(rewake.sys, "stdin", io.StringIO(json.dumps(self.payload()))), \
             mock.patch.object(rewake, "wait_for_attempt", return_value=("timeout", "owner-not-quiescent-after-1s")), \
             mock.patch.object(rewake.sys, "stdout", io.StringIO()), \
             mock.patch.object(rewake.sys, "stderr", io.StringIO()):
            self.assertEqual(rewake.main(), 0)
        self.assertEqual(self.ledger("att-owner-1")["state"], "lapsed")
        # Nobody waits on a lapsed arm, even while the settling process is still
        # alive for an instant (RV-PR1565: a boundary wait lives on after lapsing rows).
        launch = self.arm(self.payload(tool_input={"command": "git status"}))
        assert launch is not None
        self.assertEqual(launch.armed, "registry-rearm")
        self.assertIsNone(self.arm())  # the re-armed wait is held by a live process

    def test_foreign_stale_or_sessionless_input_never_arms(self) -> None:
        self.jobs.write_text(self.row(parent_sid="session-2"), encoding="utf-8")
        self.assertIsNone(self.arm())
        self.jobs.write_text(self.row(age_seconds=4_000), encoding="utf-8")
        self.assertIsNone(self.arm())
        self.jobs.write_text(self.row(), encoding="utf-8")
        self.assertIsNone(rewake.registry_launch(self.payload(session_id="")))
        self.assertIsNone(rewake.registry_launch(self.payload(session_id=None)))
        self.assertIsNone(rewake.registry_launch(self.payload(tool_name="Read")))

    def test_a_registered_worker_session_ends_without_scanning_the_registry(self) -> None:
        # HOOK-LATENCY 7-4: a child session cannot hold such a row, so its scan is skipped.
        self.jobs.write_text(self.row(), encoding="utf-8")
        with mock.patch.dict(os.environ, {"AGENT_DISPATCH_CHILD": "1"}), \
                mock.patch.object(rewake, "_session_owner_states",
                                  side_effect=AssertionError("scanned")) as scan:
            self.assertIsNone(rewake.registry_launch(self.payload()))
        scan.assert_not_called()
        with mock.patch.dict(os.environ, {"AGENT_DISPATCH_CHILD": "0"}):
            self.assertIsNotNone(self.arm())

    def test_closed_or_non_owner_rows_never_arm(self) -> None:
        self.jobs.write_text(
            self.row() + self.row(status="done", note="completed-marker"), encoding="utf-8"
        )
        self.assertIsNone(self.arm())
        self.jobs.write_text(self.row(dispatch_depth="2"), encoding="utf-8")
        self.assertIsNone(self.arm())
        self.jobs.write_text(self.row(launch_started="0"), encoding="utf-8")
        self.assertIsNone(self.arm())
        self.jobs.write_text(
            self.row(parent_completion_delivery="one-shot"), encoding="utf-8"
        )
        self.assertIsNone(self.arm())

    def test_the_command_jobs_literal_is_not_read_and_symlinked_receipts_are_rejected(self) -> None:
        other = self.root / "explicit.log"
        other.write_text(self.row(attempt_id="att-owner-explicit"), encoding="utf-8")
        payload = self.payload()
        payload["tool_input"]["command"] = (
            f"python3 utilities/dispatch-owner.py --start --jobs {other} --slug owner | tail -5"
        )
        launch = self.arm(payload)
        assert launch is not None
        self.assertEqual((launch.attempt_id, launch.jobs), ("att-owner-1", self.jobs))
        link = self.root / "jobs-link.log"
        link.symlink_to(other)
        self.jobs.write_text(self.row(attempt_id="att-owner-2"), encoding="utf-8")
        # a receipt naming a symlink (or any file other than the trusted registry) binds nothing
        self.assertIsNone(self.arm(self.payload(stdout=f"check=ok\njob_registry={link}",
                                                tool_input={"command": "x"})))
        self.assertIsNone(self.arm(self.payload(stdout=f"check=ok\njob_registry={other}",
                                                tool_input={"command": "x"})))

    def test_missing_all_sealed_registry_sources_does_not_reconstruct_agent_home(self) -> None:
        payload = self.payload(stdout="check=ok")
        # Keep this negative fixture hermetic: a maintainer machine may have a
        # live fallback registry under its stable per-user state root.
        with mock.patch.dict(os.environ, {}, clear=True), mock.patch.object(
            rewake, "_canonical_jobs", return_value=None
        ):
            self.assertIsNone(rewake.registry_launch(payload))

    def test_space_delimited_registry_metadata_is_tolerated(self) -> None:
        self.jobs.write_text(self.row().replace(",", " "), encoding="utf-8")
        launch = self.arm()
        assert launch is not None
        self.assertEqual(launch.attempt_id, "att-owner-1")

    def test_every_launcher_surface_arms_the_fresh_row_once(self) -> None:
        # Whatever launched the owner -- `preflight.sh dispatch-owner`, a
        # `time`/`nohup`/`bash -c`/`python3 -u` prefix (the R8 majors the
        # parser never closed), or a foreign command that merely mentions the
        # utility -- the fresh same-session row arms exactly once. Arming is
        # the row's debt to this session, not a property of the command
        # surface; the ledger, not the parser, keeps a foreign mention from
        # re-arming a prior attempt.
        commands = (
            '"$AGENT_HOME/adapters/codex/bin/preflight.sh" dispatch-owner --start --slug s',
            "time nohup python3 -u utilities/dispatch-owner.py --start --slug s > /dev/null 2>&1",
            "bash -c 'python3 utilities/dispatch-owner.py --start --slug s'",
            "grep dispatch-owner --start jobs.log",
            "cat preflight.sh dispatch-owner",
        )
        for index, command in enumerate(commands):
            with self.subTest(command=command):
                self.jobs.write_text(self.row(attempt_id=f"att-owner-{index}"), encoding="utf-8")
                launch = self.arm(self.payload(tool_input={"command": command}))
                assert launch is not None
                self.assertEqual(launch.attempt_id, f"att-owner-{index}")
                self.assertIsNone(self.arm(self.payload(tool_input={"command": command})))


import dispatch_contract as D  # noqa: E402
from split_module_fixture import patch_split  # noqa: E402
import dispatch_completion_join as JOIN  # noqa: E402


import peer_session_fixture  # noqa: E402


def _install_session_bridge(test, steward):
    """Live sessions for ``peer_address`` come from the mocked ``agent list`` reply;
    no Codex thread owner is read from this machine's processes."""
    import peer_address
    test.enterContext(mock.patch.object(peer_address, "native_sessions", peer_address.native_sessions))
    peer_session_fixture.install(steward)
    from fleet.collectors import codex as codex_collector
    test.enterContext(mock.patch.object(codex_collector, "process_for_thread", return_value=None))


class CarrierOneClaimGateTest(unittest.TestCase):
    """SD-111 P3 (C-3): carrier 1 only emits when it wins a claim on an
    already-materialized record, gated first by the incarnation-ancestry
    binding. Never materializes -- DispatchOwnerRewakeMaterializeAbsenceTest
    statically asserts that."""

    ANCESTRY = ("111", "222", "pid:[333]")

    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self._fixture_child_handles = []
        self.root = Path(self.temporary.name)
        fixture_root = str(self.root)
        child_handles = self._fixture_child_handles

        def reap_fixture_processes():
            fixture_processes.reap(fixture_root)
            for child in child_handles:
                child.wait(timeout=10)

        self.addCleanup(reap_fixture_processes)
        self.jobs = self.root / "jobs.log"
        self.agent_home = MODULE_PATH.parents[1]
        home = self.root / "home"
        artifacts = self.root / "artifacts"
        runtime = self.root / "runtime"
        for path in (home, artifacts / "cycle" / "artifacts", runtime,
                     self.root / "xdg-state", self.root / "xdg-config",
                     self.root / "xdg-data", self.root / "xdg-cache",
                     self.root / "peer-ledger", self.root / "harness-state"):
            path.mkdir(parents=True, exist_ok=True)
        fixture_env = {key: os.environ[key] for key in ("PATH", "LANG", "LC_ALL", "TERM")
                       if key in os.environ}
        fixture_env.update({
            "AGENT_HOME": str(self.agent_home),
            "AGENT_DISPATCH_JOBS": str(self.jobs),
            "AGENT_PEER_LEDGER_ROOT": str(self.root / "peer-ledger"),
            "AGENT_RUNTIME_DIR": str(runtime),
            "AGENT_ARTIFACT_ROOT": str(artifacts),
            "AGENT_ARTIFACT_CYCLE_DIR": str(artifacts / "cycle"),
            "AGENT_ARTIFACT_OUTPUT_DIR": str(artifacts / "cycle" / "artifacts"),
            "AGENT_ARTIFACT_CAMPAIGN_ID": "campaign-fixture",
            "AGENT_ARTIFACT_CYCLE_ID": "cycle-fixture",
            "AGENT_ARTIFACT_PRODUCER_ID": "producer-fixture",
            "HOME": str(home),
            "XDG_STATE_HOME": str(self.root / "xdg-state"),
            "XDG_CONFIG_HOME": str(self.root / "xdg-config"),
            "XDG_DATA_HOME": str(self.root / "xdg-data"),
            "XDG_CACHE_HOME": str(self.root / "xdg-cache"),
            "HARNESS_STATE_ROOT": str(self.root / "harness-state"),
            "CODEX_HOME": str(home / ".codex"),
            "CLAUDE_CONFIG_DIR": str(home / ".claude"),
        })
        self.environment = mock.patch.dict(os.environ, fixture_env, clear=True)
        self.environment.start()
        self.addCleanup(self.environment.stop)

    def payload(self):
        output = "\n".join((
            "check=ok", "status=start", "dispatch_depth=1", "worker_type=owner",
            "parent_completion_delivery=claude-parent-runtime",
            "parent_session_id=session-1", f"job_registry={self.jobs}",
            "attempt_id=att-owner-1", "registered=1", "started=1",
        ))
        return {
            "hook_event_name": "PostToolUse",
            "tool_name": "Bash",
            "session_id": "session-1",
            "tool_input": {
                "command": "python3 utilities/dispatch-owner.py --start --slug owner"
            },
            "tool_response": {"stdout": output, "stderr": ""},
        }

    def _open_row(self, *, ancestry=ANCESTRY, with_ancestry=True):
        pipe = (
            "attempt_schema_version=2,dispatch_depth=1,transport=headless,"
            "execution_surface=registered-headless,registered_worker=1,"
            "fallback_hop=same-harness-headless,attempt_id=att-owner-1,"
            "worker_type=owner,launch_claimed=1,launch_started=1,"
            "parent_attempt_id=att-owner-parent,"
            "parent_completion_delivery=claude-parent-runtime,parent_sid=session-1,"
            "route_id=rt-owner,route_node=report,harness=claude"
        )
        if with_ancestry:
            pipe += (
                f",parent_runtime_pid={ancestry[0]}"
                f",parent_runtime_pid_start={ancestry[1]}"
                f",parent_runtime_ns={ancestry[2]}"
            )
        stamp = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
        self.jobs.write_text(
            f"{stamp}\topen\t/repo\t/wt\towner\t{pipe}\n", encoding="utf-8"
        )

    def _close_and_materialize(self, note="completed-marker"):
        self.assertTrue(D.close_attempt_row(self.jobs, "att-owner-1", note))
        fields = self.jobs.read_text(encoding="utf-8").splitlines()[0].split("\t")
        path = JOIN.materialize_pending_delivery(self.jobs, fields)
        self.assertIsNotNone(path)
        return path

    def _run_main(self):
        stdout = io.StringIO()
        stderr = io.StringIO()
        with mock.patch.object(rewake.sys, "stdin", io.StringIO(json.dumps(self.payload()))), \
             mock.patch.object(rewake.sys, "stdout", stdout), \
             mock.patch.object(rewake.sys, "stderr", stderr), \
             mock.patch.object(
                 rewake, "wait_for_attempt", return_value=("ready", "terminal-quiescent")
             ):
            code = rewake.main()
        return code, stdout.getvalue(), stderr.getvalue()

    def handed_to(self, successor):
        resolver = lambda meta, jobs=None: successor if meta.get("parent_sid") == "session-1" else meta.get("parent_sid")
        @contextlib.contextmanager
        def answers():
            def result(question, **kwargs):
                meta = kwargs.get("metadata") or {}
                current = resolver(meta)
                return rewake.seat_handover.RecipientResolution(current, "claude", "confirmed",
                    meta.get("parent_sid", ""), "claude")
            with mock.patch.object(rewake.seat_handover, "effective_parent", side_effect=resolver), \
                 mock.patch.object(rewake.seat_handover, "resolve_recipient", side_effect=result):
                yield
        return (answers(), mock.patch.object(rewake.seat_handover, "owns",
            side_effect=lambda meta, session, jobs=None, **kw: meta.get("parent_sid") == session or resolver(meta, jobs) == session))

    def test_successor_seat_claims_the_registered_parent_record(self):
        """After a session-tidy handover the successor carrier (session-2) claims the
        pending record the owner row registered under its launch parent (session-1)."""
        self._open_row(ancestry=self.ANCESTRY)
        record_path = self._close_and_materialize()
        metadata = rewake._row_metadata(self.jobs, "att-owner-1")
        self.assertEqual((metadata["parent_sid"], metadata["delivery_intent"]), ("session-1", "1"))
        effective, owns = self.handed_to("session-2")
        with effective, owns, mock.patch.object(
                rewake, "runtime_ancestry_binding", return_value=self.ANCESTRY):
            claim = rewake.claim_arm(self.jobs, "att-owner-1", "session-2", fresh=True)
            self.assertIsInstance(claim, rewake.ArmClaim)
            launch = rewake.Launch("att-owner-1", self.jobs, "session-2", armed="automatic-replacement")
            win = rewake._carrier_one_claim(launch, metadata, arm=claim)
        self.assertIsInstance(win, rewake.ClaimWin)
        self.assertEqual((win.recipient_key, win.delivery_id),
                         ("session-1", metadata["delivery_id"]))
        self.assertEqual(json.loads(record_path.read_text())["state"], "claimed")

    def test_successor_carrier_wakes_the_current_seat_for_the_registered_record(self):
        """The successor window's own carrier pass (arm re-taken by session-2 + the real
        carrier run) claims the record registered under the launch parent and wakes session-2."""
        self._open_row(ancestry=self.ANCESTRY)
        record_path = self._close_and_materialize()
        effective, owns = self.handed_to("session-2")
        stdout, stderr = io.StringIO(), io.StringIO()
        with effective, owns, mock.patch.object(
                rewake, "runtime_ancestry_binding", return_value=self.ANCESTRY), \
                mock.patch.object(rewake, "wait_for_attempt",
                                  return_value=("ready", "terminal-quiescent")), \
                mock.patch.object(rewake.sys, "stdout", stdout), \
                mock.patch.object(rewake.sys, "stderr", stderr):
            claim = rewake.claim_arm(self.jobs, "att-owner-1", "session-2", fresh=True)
            self.assertIsInstance(claim, rewake.ArmClaim)
            launch = rewake.Launch("att-owner-1", self.jobs, "session-2", armed="registry-rearm")
            code = rewake._run_carrier_once(launch, claim, self.payload(), {},
                                            {"launch": launch, "claim": claim},
                                            time.monotonic() + 60)
        self.assertEqual(code, 2)   # the one exit that wakes an idle Claude session
        self.assertIn("Hearting dispatch", stdout.getvalue())
        self.assertEqual(json.loads(record_path.read_text())["state"], "sent-ambiguous")

    def test_lost_carrier_completion_reaches_existing_runner_without_user_prompt(self):
        self._check_lost_carrier_completion()

    def test_successor_carrier_crash_preserves_original_storage_recipient(self):
        self._check_lost_carrier_completion(crash_sid="session-2", recipient_sid="session-2")

    def test_original_retained_duty_follows_confirmed_handover(self):
        self._check_lost_carrier_completion(recipient_sid="session-2")

    def test_a_live_native_holder_cannot_suppress_wake_after_its_parent_died(self):
        self._check_lost_carrier_completion(live_holder=True)

    def test_restored_parent_uses_existing_courier_without_user_prompt_all_harnesses(self):
        self._check_restored_courier(immediate=True)

    def test_queued_restored_wake_waits_for_exact_receipt_without_another_send(self):
        self._check_restored_courier(immediate=False)

    def test_a_notice_consumed_by_another_carrier_suppresses_its_deferred_peer_payload(self):
        self._check_restored_courier(immediate=False, other_carrier=True)

    def test_repeated_received_callback_repairs_ack_after_transient_failure(self):
        self._check_restored_courier(immediate=True, recovery="repeat-receive")

    def test_retained_courier_repairs_ack_after_reclaim_without_resend(self):
        self._check_restored_courier(immediate=True, recovery="courier-reentry",
                                     close_note="dead-worker-fail")

    def test_new_courier_instance_repairs_ack_after_receiver_interruption(self):
        self._check_restored_courier(immediate=True, recovery="crash-before-ack")

    def _check_restored_courier(self, *, immediate, other_carrier=False, recovery=None,
                                close_note="completed-marker"):
        spec = importlib.util.spec_from_file_location("restored_steward_test", ROOT / "utilities/peer-steward.py")
        steward = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(steward)
        import codex_queue_delivery
        import codex_queue_dispatch
        from dispatch_session_sweep import activate, sweep_deliver
        self.enterContext(mock.patch.dict(os.environ, {"AGENT_PEER_LEDGER_ROOT": str(self.root)}))
        self.enterContext(mock.patch.object(steward.peer_obligations, "ensure_normal_runner"))
        _install_session_bridge(self, steward)
        # The recipient is a restorable native session: activation happens
        # while its agent is unavailable, then the same session becomes
        # available below. Keep the recorded parent process live for this
        # scenario; the class-level synthetic ancestry is positively dead and
        # would correctly trigger the separate recipient-death expiry path.
        restorable_parent = rewake._process_identity(os.getpid())
        self.assertIsNotNone(restorable_parent)
        for harness, carrier in (("claude", "claude-parent-runtime"),
                                 ("codex", "codex-native-queue"), ("opencode", "opencode-turn")):
            with self.subTest(harness=harness):
                self._open_row(ancestry=restorable_parent)
                self.jobs.write_text(self.jobs.read_text().replace("claude-parent-runtime", carrier))
                path = self._close_and_materialize(close_note)
                with mock.patch.object(rewake.peer_obligations, "ensure_normal_runner"), \
                        mock.patch.object(steward.peer_obligations, "request_dispatch_reconciliation") as reconcile:
                    activate(self.root, carrier, "session-1")
                    reconcile.assert_called_once_with(self.root)
                store = rewake.peer_obligations.ObligationStore(self.root)
                duty = next(d for d in store.list() if d["intent"]["identity"]["harness"] == harness)
                self.assertEqual(json.loads(path.read_text())["attempts"], 0)
                agents = {"result": {"agents": []}}
                recipient_agent = {"agent": harness, "pane_id": "w1:p9", "name": "fixture",
                                   "agent_status": "idle",
                                   "agent_session": {"kind": "id", "value": "session-1"}}
                process_pid = 73101
                process_info = {"pane_id": "w1:p9", "shell_pid": 73100,
                                "foreground_process_group_id": process_pid,
                                "foreground_processes": [{"pid": process_pid, "argv": [harness]}]}
                observed_commands = []
                native_identity_calls = []
                codex_thread_calls = []

                def external_observation(argv, **_kwargs):
                    command = list(argv)
                    if command[:2] == ["herdr", "--session"]:
                        command = command[3:]
                    elif command[:1] == ["herdr"]:
                        command = command[1:]
                    observed_commands.append(tuple(command))
                    if command[:2] == ["agent", "list"]:
                        payload = agents
                    elif command[:2] == ["agent", "get"]:
                        self.assertEqual(command[2], "w1:p9")
                        payload = {"result": {"agent": recipient_agent}}
                    elif command[:2] == ["pane", "list"]:
                        payload = {"result": {"panes": [{
                            "pane_id": "w1:p9", "agent": harness, "agent_status": "idle",
                            "agent_session": {"kind": "id", "value": "session-1"},
                            "title": "fixture", "cwd": str(self.root),
                        }]}}
                    elif command[:2] == ["pane", "process-info"]:
                        self.assertEqual(command[command.index("--pane") + 1], "w1:p9")
                        payload = {"result": {"process_info": process_info}}
                    else:
                        self.fail(f"unexpected herdr observation request: {command!r}")
                    return subprocess.CompletedProcess(
                        argv, 0, stdout=json.dumps(payload), stderr="")

                from types import SimpleNamespace
                from fleet import process_identity as native_identity
                import pane_ownership

                def process_identity(pid, observed_harness):
                    native_identity_calls.append((pid, observed_harness))
                    if pid == process_pid and observed_harness == harness:
                        return SimpleNamespace(confidence=native_identity.PROVEN,
                                               session_id="session-1")
                    return SimpleNamespace(confidence=native_identity.HARNESS_ONLY,
                                           session_id="")

                def current_codex_thread(pane, pid=None, server=None, **_kwargs):
                    codex_thread_calls.append((pane, pid, server))
                    return "session-1" if pane == "w1:p9" and pid == process_pid else ""

                real_prompt = steward.cmd_prompt
                delivered = []
                sent_texts = []
                prepared_refs = []
                real_write = rewake.pending_delivery._write_unlocked
                real_receiver_ack = steward.peer_message._ack_registered_delivery
                # Retain a storage outage for the whole initial native callback,
                # including its exact duplicate receipts. The next callback or
                # courier reentry runs outside this prompt's write patch.
                ack_failure = recovery in {"repeat-receive", "courier-reentry"}
                crash_failure = {"remaining": 1 if recovery == "crash-before-ack" else 0}
                def write_record(path, value):
                    if ack_failure and value.get("state") == "acked":
                        raise OSError("simulated received-delivery ACK write failure")
                    return real_write(path, value)
                def receiver_ack(received):
                    if crash_failure["remaining"]:
                        crash_failure["remaining"] -= 1
                        raise SystemExit("simulated interruption after received persistence")
                    return real_receiver_ack(received)
                real_bind = steward.peer_message.bind_dispatch_notice
                def bind(ref, binding):
                    prepared_refs.append(ref)
                    return real_bind(ref, binding)

                def receive_native(text):
                    sent_texts.append(text)
                    record = json.loads(path.read_text())
                    self.assertGreater(record["claim_deadline_ns"], time.monotonic_ns())
                    self.assertEqual(sweep_deliver(self.root, carrier, "session-1")[0], [])
                    ref = steward.peer_message.parse_peer_trailer(
                        text, {"harness": harness, "session_id": "session-1"}, include_ref=True
                    )["transfer_ref"]
                    if harness == "claude":
                        # No Claude hook carries the runner's copy of a completion (the rewake
                        # sends the completion; the copy is for a resting session). The shell
                        # injects it, and the prompt hook receives that prompt.
                        stream = io.StringIO()
                        steward.peer_message.emit_peer_context(
                            {"harness": harness, "session_id": "session-1"},
                            "UserPromptSubmit", stream=stream)
                        self.assertEqual(stream.getvalue(), "")
                    elif harness == "opencode":
                        # Match the plugin's existing promptAsync acceptance transition.
                        message_id = "opencode-item-" + ref
                        queued = steward.peer_message.argparse.Namespace(
                            to_harness=harness, to_session_id="session-1", claim=None,
                            queued=ref, resuming=None, received=None, message_id=message_id)
                        self.assertEqual(steward.peer_message.cmd_pending(queued), 0)
                    self.assertEqual(steward.peer_message.receive_peer_message(text, {
                        "harness": harness, "session_id": "session-1"}), 0)
                    if harness == "opencode":
                        received = steward.peer_message.argparse.Namespace(
                            to_harness=harness, to_session_id="session-1", claim=None,
                            queued=None, resuming=None, received=ref, message_id=message_id)
                        self.assertEqual(steward.peer_message.cmd_pending(received), 0)
                    delivered.append(text)

                native_sends = []
                native_send_restarts = []
                shell_injects = []
                shell_attachment = {"harness": "claude", "sid": "session-1", "incarnation": "i1",
                                    "host_pid": 4242, "host_start": "1", "native_pid": 4243,
                                    "native_start": "1", "socket": "/nonexistent.sock"}

                def shell_control(_binding, operation, **fields):
                    # The resting shell's host: idle, empty input, takes the injected prompt.
                    if operation == "status":
                        return {"ok": True, "state": "idle", "empty": True, "epoch": 1}
                    self.assertEqual(operation, "inject")
                    shell_injects.append(fields["ref"])
                    return {"ok": True}
                def codex_native_send(_socket, *, thread_id, client_message_id, message,
                                      before_add, **_options):
                    native_sends.append((thread_id, client_message_id, message))
                    native_send_restarts.append(_options.get("allow_restart"))
                    self.assertEqual(thread_id, "session-1")
                    self.assertEqual(client_message_id, "delivery-peer-" + prepared_refs[0])
                    before_add()
                    if not immediate:
                        return {"status": "queued", "queued_submission_id": "queue-item-1"}
                    receive_native(message)
                    return {"status": "consumed", "queued_submission_id": None}

                def prompt(args, **kwargs):
                    # Keep native claim/receiver accounting real. Only Codex's external
                    # socket API is replaced; Claude/OpenCode callbacks use their existing
                    # native context/pending transitions and exact-session receiver.
                    with mock.patch.object(rewake.pending_delivery, "_write_unlocked",
                                           side_effect=write_record), \
                            mock.patch.object(steward.peer_message, "_ack_registered_delivery",
                                              side_effect=receiver_ack), \
                            mock.patch.object(steward.peer_message, "bind_dispatch_notice", side_effect=bind), \
                            mock.patch.object(steward, "_current_session_identity", return_value=("sender-1", "claude")), \
                            mock.patch.object(steward, "_from_name", return_value="fixture"), \
                            mock.patch.object(steward, "_pane_readiness", return_value=type(
                                "Ready", (), {"state": "ready", "reason": ""})()), \
                            mock.patch.object(steward, "_schedule_message_obligation") as scheduled, \
                            mock.patch.object(steward, "_herdr_prompt",
                                              side_effect=AssertionError("native courier used PTY prompt")), \
                            mock.patch.object(codex_queue_dispatch, "resolve_queue_socket",
                                              return_value=self.root / "codex.sock"), \
                            mock.patch.object(codex_queue_delivery, "send_at_least_once",
                                              side_effect=codex_native_send), \
                            mock.patch.object(steward, "_record"):
                        code = real_prompt(args, **kwargs)
                        # A runtime-produced notice is retried by its registered
                        # duty, never by a separate peer message duty.
                        scheduled.assert_not_called()
                        if immediate and harness in {"claude", "opencode"}:
                            receive_native(steward.peer_message._read_pending(prepared_refs[0])["text"])
                        if immediate and recovery is None:
                            received = steward.peer_message._read_pending(prepared_refs[0])
                            with mock.patch.object(
                                    steward.peer_message, "_observe_continue_receipt",
                                    wraps=steward.peer_message._observe_continue_receipt) as observe, \
                                    mock.patch.object(steward.peer_message, "_ack_registered_delivery",
                                                      wraps=real_receiver_ack) as repair_ack:
                                self.assertEqual(
                                    steward.peer_message.deliver_pending_codex(prepared_refs[0])["status"],
                                    "received")
                            observe.assert_called_once_with(
                                steward.peer_message.pending_delivery_recipient(received) or {},
                                prepared_refs[0])
                            repair_ack.assert_called_once_with(received)
                        return code
                import session_shell
                real_exact = session_shell.exact_binding
                real_current_binding = steward._current_shell_binding

                def shell_for(harness_name, sid):
                    # The Claude recipient is a resting session inside a Hearting shell once
                    # it is available; before that the shell is not there to take anything.
                    if harness == "claude" and harness_name == "claude" and agents["result"]["agents"]:
                        return shell_attachment, ""
                    return None, "attachment-unavailable"

                with mock.patch.object(steward.shutil, "which", return_value="/usr/bin/herdr"), \
                        mock.patch.object(session_shell, "exact_binding", side_effect=shell_for), \
                        mock.patch.object(steward, "_current_shell_binding", side_effect=shell_for), \
                        mock.patch.object(session_shell, "control", side_effect=shell_control), \
                        mock.patch.object(steward.subprocess, "run", side_effect=external_observation), \
                        mock.patch.object(native_identity, "process_identity", side_effect=process_identity), \
                        mock.patch.object(pane_ownership, "current_codex_thread",
                                          side_effect=current_codex_thread), \
                        mock.patch.object(rewake.pending_delivery, "claim",
                                          wraps=rewake.pending_delivery.claim) as claim_spy, \
                        mock.patch.object(steward, "cmd_prompt", side_effect=prompt) as prompt_call:
                    steward._resume_registered_obligation(duty, store)
                    prompt_call.assert_not_called()
                    self.assertEqual(json.loads(path.read_text())["state"], "pending")
                    self.assertEqual(store.get(duty["id"])["observation"]["reason"], "recipient-unavailable")
                    agents["result"]["agents"] = [{"agent": harness, "pane_id": "w1:p9",
                                                    "agent_session": {"value": "session-1"}}]
                    if recovery == "crash-before-ack":
                        with self.assertRaisesRegex(SystemExit, "after received persistence"):
                            steward._resume_registered_obligation(store.get(duty["id"]), store)
                    else:
                        steward._resume_registered_obligation(store.get(duty["id"]), store)
                    self.assertEqual(prompt_call.call_count, 1)
                    self.assertEqual(prompt_call.call_args.kwargs["expected_recipient"], (harness, "session-1"))
                    self.assertTrue(any(call.kwargs.get("jobs") == self.jobs
                                        for call in claim_spy.call_args_list))
                    # The recipient is addressed as harness:session from Hearting's
                    # records: only the live-session table is read, never the window
                    # (no agent get, process-info or screen read).
                    self.assertEqual(set(observed_commands), {("agent", "list")})
                    self.assertEqual(prompt_call.call_args.args[0].target, harness + ":session-1")
                    # A Claude completion copy reaches the session only through its resting
                    # shell's host, once: the real session-shell delivery reserves and injects.
                    self.assertEqual(shell_injects, [prepared_refs[0]] if harness == "claude" else [])
                    if harness == "codex":
                        # Without a shell attachment there is no input evidence to
                        # restart an interrupted thread; the exact queue holds it.
                        self.assertEqual(native_send_restarts[:1], [False])
                    if not immediate:
                        queued = store.get(duty["id"])
                        self.assertEqual(queued["state"], "pending")
                        self.assertEqual(json.loads(path.read_text())["state"], "sent-ambiguous")
                        transfer = steward.peer_message._read_pending(queued["observation"]["transfer_ref"])
                        text = transfer["text"]
                        if harness == "codex":
                            self.assertEqual(transfer["state"], "queued")
                            self.assertEqual(len(native_sends), 1)
                        steward._resume_registered_obligation(queued, store)
                        self.assertEqual(prompt_call.call_count, 1)
                        self.assertEqual(len(native_sends), 1 if harness == "codex" else 0)
                        # An unrelated session and an altered body cannot consume the notice.
                        steward.peer_message.receive_peer_message(text, {"harness": harness, "session_id": "stranger"})
                        steward.peer_message.receive_peer_message("altered " + text, {"harness": harness, "session_id": "session-1"})
                        self.assertEqual(json.loads(path.read_text())["state"], "sent-ambiguous")
                        if other_carrier:
                            rewake.pending_delivery.ack(self.root, "session-1", queued["observation"]["delivery_id"],
                                                         acked_by="other-native-carrier")
                            self.assertEqual(steward.peer_message.pending_messages({
                                "harness": harness, "session_id": "session-1"}), [])
                            self.assertIsNone(steward.peer_message.claim_pending_herdr(transfer["ref"], transfer["to"]))
                            self.assertEqual(steward.peer_message.deliver_pending_codex(transfer["ref"])["status"], "not-required")
                            msg = store.get("message-" + transfer["ref"])
                            if harness == "codex":
                                # The exact-thread queue is the retry owner for Codex;
                                # this route does not mint a separate peer duty.
                                self.assertIsNone(msg)
                                send_count = len(native_sends)
                                steward.peer_message.retry_pending_codex({
                                    "harness": harness, "session_id": "session-1"})
                                self.assertEqual(len(native_sends), send_count)
                            else:
                                self.assertIsNotNone(msg)
                                import session_shell
                                with mock.patch.object(session_shell, "deliver_pending") as resend, \
                                        mock.patch.object(steward.peer_message,
                                                          "deliver_pending_codex") as requeue:
                                    steward._resume_message_obligation(msg, store)
                                    resend.assert_not_called()
                                    requeue.assert_not_called()
                            if msg is not None:
                                self.assertEqual(store.get(msg["id"])["state"], "complete")
                            self.assertEqual(
                                steward.peer_message._read_pending(transfer["ref"])["state"],
                                "queued" if harness == "codex" else "pending")
                            steward._resume_registered_obligation(queued, store)
                            self.assertEqual(prompt_call.call_count, 1)
                            self.assertEqual(store.get(duty["id"])["state"], "complete")
                            self.jobs.write_text("")
                            continue
                        receive_native(text)
                    elif recovery != "crash-before-ack":
                        self.assertEqual(len(delivered), 1)
                    if recovery == "repeat-receive":
                        self.assertIn("required_action=advance-completed", sent_texts[-1])
                        self.assertEqual(json.loads(path.read_text())["state"], "sent-ambiguous")
                        self.assertEqual(steward.peer_message.receive_peer_message(sent_texts[-1], {
                            "harness": harness, "session_id": "session-1"}), 0)
                        self.assertEqual(json.loads(path.read_text())["state"], "acked")
                        self.assertEqual(prompt_call.call_count, 1)
                        self.assertEqual(len(prepared_refs), 1)
                    elif recovery == "courier-reentry":
                        self.assertIn("required_action=inspect-done-failure", sent_texts[-1])
                        current = json.loads(path.read_text())
                        current_duty = store.get(duty["id"])
                        rewake.pending_delivery.reclaim(self.root, "session-1",
                            current_duty["observation"]["delivery_id"],
                            now_ns=current["claim_deadline_ns"] + 1)
                        steward._resume_registered_obligation(current_duty, store)
                        self.assertEqual(json.loads(path.read_text())["state"], "acked")
                        self.assertEqual(prompt_call.call_count, 1)
                        self.assertEqual(len(prepared_refs), 1)
                        self.assertEqual(len(native_sends), 0 if harness != "codex" else 1)
                    elif recovery == "crash-before-ack":
                        self.assertEqual(json.loads(path.read_text())["state"], "claimed")
                        fresh_spec = importlib.util.spec_from_file_location(
                            "restarted_steward_test", ROOT / "utilities/peer-steward.py")
                        fresh = importlib.util.module_from_spec(fresh_spec)
                        fresh_spec.loader.exec_module(fresh)
                        with mock.patch.object(fresh.subprocess, "run",
                                               side_effect=AssertionError("received work must not rerun transport")), \
                                mock.patch.object(fresh, "cmd_prompt",
                                                  side_effect=AssertionError("received notice must not be resent")):
                            fresh._resume_registered_obligation(store.get(duty["id"]), store)
                        self.assertEqual(json.loads(path.read_text())["state"], "acked")
                        self.assertEqual(prompt_call.call_count, 1)
                        self.assertEqual(len(prepared_refs), 1)
                        self.assertEqual(len(native_sends), 0 if harness != "codex" else 1)
                        self.assertEqual(store.get(duty["id"])["state"], "complete")
                    else:
                        self.assertEqual(json.loads(path.read_text())["state"], "acked")
                        self.assertEqual(store.get(duty["id"])["state"], "complete")
                        self.assertEqual(len(native_sends), 0 if harness != "codex" else 1)
                with mock.patch.object(steward, "cmd_prompt") as prompt:
                    steward._resume_registered_obligation(store.get(duty["id"]), store)
                    prompt.assert_not_called()
                # The next subcase uses a distinct notice identity.
                self.jobs.write_text("")

    def test_a_claude_completion_stays_pending_unless_a_resting_shell_takes_it(self):
        # Outside a Hearting shell, or in a busy or typed-into one, the runner holds no
        # lease on the completion: it stays pending for the turn's Stop and the next
        # input, which a 30 s claim would have kept from carrying it.
        for label, shell in (("no shell", None),
                             ("busy shell", {"ok": True, "state": "busy", "empty": True}),
                             ("typed input", {"ok": True, "state": "idle", "empty": False}),
                             ("host unreachable", {"ok": False, "reason": "control-unavailable"})):
            with self.subTest(label):
                sent, path, store, duty = self._lost_carrier_runner(shell=shell)
                self.assertEqual(sent, [])
                self.assertEqual(json.loads(path.read_text())["state"], "pending")
                self.assertEqual(store.get(duty["id"])["state"], "pending")
                self.jobs.write_text("")
        sent, path, store, duty = self._lost_carrier_runner(
            shell={"ok": True, "state": "idle", "empty": True})
        self.assertEqual(len(sent), 1)
        self.assertEqual(json.loads(path.read_text())["state"], "sent-ambiguous")

    def _check_lost_carrier_completion(self, crash_sid="session-1", recipient_sid="session-1",
                                       live_holder=False):
        self._lost_carrier_runner(crash_sid=crash_sid, recipient_sid=recipient_sid,
                                  live_holder=live_holder,
                                  shell={"ok": True, "state": "idle", "empty": True}, ack=True)

    def _lost_carrier_runner(self, crash_sid="session-1", recipient_sid="session-1",
                             live_holder=False, shell=None, ack=False):
        """Run the runner over a completion its dead carrier left; ``shell`` is the status the
        recipient's Hearting shell reports, ``None`` for a session outside any shell."""
        self._open_row()
        from route_identity import route_hash
        route = {"route_id": "rt-owner", "nodes": [{"id": "report"}]}
        route["route_hash"] = route_hash(route)
        route_path = self.root / "rt-owner.json"
        route_path.write_text(json.dumps(route))
        row_text = self.jobs.read_text().rstrip()
        self.jobs.write_text(row_text + ",route_file=" + str(route_path)
                             + ",route_hash=" + route["route_hash"] + "\n")
        spec = importlib.util.spec_from_file_location("retained_steward_test", ROOT / "utilities/peer-steward.py")
        steward = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(steward)
        _install_session_bridge(self, steward)
        launch = rewake.Launch("att-owner-1", self.jobs, crash_sid)
        claim = rewake.ArmClaim(rewake.arm_path(self.jobs, launch.attempt_id), launch.attempt_id,
                                launch.session_id, 1, tuple(DEAD_HOLDER))
        with mock.patch.object(rewake.peer_obligations, "ensure_normal_runner"), \
                mock.patch.object(rewake.seat_handover, "effective_parent", return_value=crash_sid), \
                mock.patch.object(rewake, "_run_carrier", side_effect=RuntimeError("carrier crashed")):
            with self.assertRaisesRegex(RuntimeError, "carrier crashed"):
                rewake._observe_carrier(launch, claim, {})
        store = rewake.peer_obligations.ObligationStore(self.root)
        duty, = store.list()
        if recipient_sid != "session-1":
            import session_tidy
            meta = rewake._row_metadata(self.jobs, launch.attempt_id)
            session_tidy._append_ledger_entry(session_tidy.Seat("pane", "lost-carrier-holder"),
                dict(event="handover", source="retire", harness="claude", sid=recipient_sid,
                     **{"from": "session-1"}, ts=1,
                     bindings=[rewake.seat_handover.binding_of(self.jobs, meta)]))
        sent = []
        def prompt(args, *, expected_recipient, on_prepared=None, producer_binding=None):
            self.assertEqual(expected_recipient, ("claude", recipient_sid))
            self.assertIsInstance(producer_binding, dict)
            delivery = json.loads(path.read_text())
            self.assertEqual(producer_binding["schema"], steward.peer_message._RUNTIME_PRODUCER_SCHEMA)
            self.assertEqual(producer_binding["duty_id"], duty["id"])
            self.assertEqual(producer_binding["jobs"], str(self.jobs))
            self.assertEqual(producer_binding["attempt_id"], duty["intent"]["identity"]["attempt_id"])
            self.assertEqual(producer_binding["carrier"], duty["intent"]["carrier"])
            self.assertEqual(producer_binding["delivery_id"], delivery["delivery_id"])
            self.assertEqual(producer_binding["receipt_digest"], delivery["receipt_digest"])
            self.assertEqual(producer_binding["recipient"], {
                "harness": expected_recipient[0], "session_id": expected_recipient[1]})
            self.assertEqual(producer_binding["route_id"], "rt-owner")
            self.assertEqual(producer_binding["route_node"], "report")
            self.assertEqual(args.ref, [duty["id"], duty["intent"]["identity"]["attempt_id"],
                                        delivery["delivery_id"]])
            self.assertEqual(args.target, "claude:" + recipient_sid)
            sent.append(Path(args.body_file).read_text())
            return 0
        agents = {"result": {"agents": [{"agent": "claude", "pane_id": "w1:p9",
                                        "agent_session": {"value": recipient_sid}}]}}
        holder_alive = (lambda holder: holder == list(DEAD_HOLDER)) if live_holder else rewake._holder_alive
        import session_shell
        attachment = {"harness": "claude", "sid": recipient_sid, "incarnation": "i1", "host_pid": 4242,
                      "host_start": "1", "native_pid": 4243, "native_start": "1",
                      "socket": "/nonexistent.sock"}
        with mock.patch.dict(sys.modules, {"_retained_rewake": rewake}), \
                mock.patch.object(steward, "_current_shell_binding", return_value=(
                    (attachment, "") if shell is not None else (None, "attachment-unavailable"))), \
                mock.patch.object(session_shell, "control", return_value=shell or {}), \
                mock.patch.object(rewake, "_holder_alive", side_effect=holder_alive), \
                mock.patch.object(steward.subprocess, "run", return_value=type("Reply", (), {
                    "stdout": json.dumps(agents), "returncode": 0})()), \
                mock.patch.object(rewake.seat_handover, "effective_parent", return_value=recipient_sid), \
                mock.patch.object(steward, "_resolve_target", return_value=("claude", recipient_sid, None)), \
                mock.patch.object(steward, "cmd_prompt", side_effect=prompt):
            # A dead carrier is not completed work and must wait for its owner.
            steward._resume_registered_obligation(duty, store)
            self.assertEqual(sent, [])
            path = self._close_and_materialize()
            steward._resume_registered_obligation(duty, store)
            if not (shell or {}).get("ok") or (shell["state"], shell["empty"]) != ("idle", True):
                return sent, path, store, duty
            self.assertEqual(len(sent), 1)
            self.assertIn("att-owner-1", sent[0])
            self.assertEqual(store.get(duty["id"])["state"], "pending")
            self.assertEqual(json.loads(path.read_text())["state"], "sent-ambiguous")
            if ack:
                # Acknowledged notices retain their original delivery identity.
                rewake.pending_delivery.ack(self.root, "session-1", json.loads(path.read_text())["delivery_id"],
                                             acked_by="session-sweep:session-1")
                steward._resume_registered_obligation(duty, store)
                self.assertEqual(len(sent), 1)
        return sent, path, store, duty

    def test_claim_win_emits_and_transitions_to_sent_ambiguous(self):
        self._open_row()
        record_path = self._close_and_materialize()
        with mock.patch.object(rewake, "runtime_ancestry_binding", return_value=self.ANCESTRY):
            code, stdout, stderr = self._run_main()
        # Terminal receipt -> exit 2 (the only exit code that wakes an idle
        # Claude session), receipt mirrored on stderr.
        self.assertEqual(code, 2)
        # No completion-marker fixture here, so classification lands on
        # "attention" (required_action=inspect-done-failure), not "success"
        # -- the point of this test is that the notice is emitted at all
        # (byte-identical to the pre-claim-gate `classified_receipt` output)
        # and the record transitions, not which of the two it is.
        self.assertIn("Hearting dispatch requires attention", stdout)
        self.assertIn("systemMessage", stdout)
        self.assertIn("Hearting dispatch requires attention", stderr)
        record = json.loads(record_path.read_text(encoding="utf-8"))
        self.assertEqual(record["state"], "sent-ambiguous")

    def test_claim_lost_when_already_claimed_is_silent(self):
        self._open_row()
        record_path = self._close_and_materialize()
        record = json.loads(record_path.read_text(encoding="utf-8"))
        root = self.jobs.resolve(strict=False).parent
        rewake.pending_delivery.claim(
            root, "session-1", record["delivery_id"],
            claim_owner="someone-else", lease_seconds=30.0,
        )
        with mock.patch.object(rewake, "runtime_ancestry_binding", return_value=self.ANCESTRY):
            code, stdout, stderr = self._run_main()
        self.assertEqual(code, 0)
        self.assertEqual(stdout, "")
        self.assertEqual(stderr, "")

    def test_acked_record_is_silent(self):
        self._open_row()
        record_path = self._close_and_materialize()
        record = json.loads(record_path.read_text(encoding="utf-8"))
        root = self.jobs.resolve(strict=False).parent
        rewake.pending_delivery.claim(
            root, "session-1", record["delivery_id"],
            claim_owner="someone-else", lease_seconds=30.0,
        )
        rewake.pending_delivery.ack(
            root, "session-1", record["delivery_id"], acked_by="codex-managed-gateway",
        )
        with mock.patch.object(rewake, "runtime_ancestry_binding", return_value=self.ANCESTRY):
            code, stdout, stderr = self._run_main()
        self.assertEqual(code, 0)
        self.assertEqual(stdout, "")
        self.assertEqual(stderr, "")

    def test_record_not_yet_materialized_is_made_by_the_hook_and_wakes_once(self):
        # Intent stamped (row closed) but the close's first call made no record
        # (the reap-watch retry that used to follow is gone): the waiting hook
        # makes it through the shared creator and wakes the parent once.
        self._open_row()
        self.assertTrue(D.close_attempt_row(self.jobs, "att-owner-1", "completed-marker"))
        root = self.jobs.resolve(strict=False).parent
        self.assertEqual(list((root / "pending-delivery").glob("*/*.json")), [])
        with mock.patch.object(rewake, "runtime_ancestry_binding", return_value=self.ANCESTRY):
            code, stdout, stderr = self._run_main()
        self.assertEqual(code, 2)
        self.assertIn("systemMessage", stdout)
        records = list((root / "pending-delivery").glob("*/*.json"))
        self.assertEqual(len(records), 1)
        self.assertEqual(json.loads(records[0].read_text(encoding="utf-8"))["state"], "sent-ambiguous")

    def test_a_record_that_materializes_while_the_hook_waits_is_claimed_and_wakes(self):
        # 2026-09-17: an owner's supervisor closed its row while alive; the
        # record appeared only after the process group drained. The carrier
        # must wait for it instead of treating "not yet" as "someone else".
        self._open_row()
        self.assertTrue(D.close_attempt_row(self.jobs, "att-owner-1", "completed-marker"))
        fields = self.jobs.read_text(encoding="utf-8").splitlines()[0].split("\t")
        calls = {"sleep": 0, "ask": 0}
        real_sleep = rewake.time.sleep

        def not_yet(_seconds):
            calls["sleep"] += 1
            real_sleep(0)

        def ask(_jobs, _attempt, _memo, **_kwargs):
            calls["ask"] += 1
            if calls["ask"] < 3:
                return JOIN.RecordOutcome(None, "admission-pending", True)
            path = JOIN.materialize_pending_delivery(self.jobs, fields)
            return JOIN.RecordOutcome(path, "created", False)

        with mock.patch.object(rewake, "runtime_ancestry_binding", return_value=self.ANCESTRY), \
             mock.patch.object(rewake, "ensure_completion_record", side_effect=ask), \
             mock.patch.object(rewake.time, "sleep", side_effect=not_yet), \
             mock.patch.dict(rewake.os.environ, {"AGENT_CLAUDE_REWAKE_INTERVAL_SECONDS": "1"}):
            code, stdout, stderr = self._run_main()
        self.assertEqual(code, 2)
        self.assertIn("systemMessage", stdout)
        self.assertEqual(calls, {"sleep": 2, "ask": 3})

    def test_an_unapproved_result_ends_the_hook_at_the_longest_step_and_its_duty_makes_the_one_record(self):
        # No approval for a long while: the hook asks, backing off, and writes nothing. Once the
        # creator has backed off to its longest step the hook ends its arm without a word, long
        # before its main deadline, and no later call arms a second hook for the attempt. The duty
        # it retained goes on asking and makes the one record once the result is approved.
        self._open_row()
        self.assertTrue(D.close_attempt_row(self.jobs, "att-owner-1", "completed-marker"))
        root = self.jobs.resolve(strict=False).parent
        clock = iter(range(0, 100_000_000, 20))
        with mock.patch.object(rewake, "runtime_ancestry_binding", return_value=self.ANCESTRY), \
             mock.patch.dict(rewake.ensure_completion_record.__globals__,
                             owner_delivery_admission=lambda *_row: "pending"), \
             mock.patch.object(rewake, "ensure_completion_record", wraps=rewake.ensure_completion_record) as ask, \
             mock.patch.object(rewake.time, "sleep", side_effect=lambda _s: None), \
             mock.patch.object(rewake.time, "monotonic", side_effect=lambda: float(next(clock))), \
             mock.patch.dict(rewake.os.environ, {"AGENT_CLAUDE_REWAKE_MAX_SECONDS": "3600"}):
            code, stdout, stderr = self._run_main()
        self.assertEqual((code, stdout, stderr), (0, "", ""))
        self.assertGreater(ask.call_count, 3)
        self.assertEqual(list((root / "pending-delivery").glob("*/*.json")), [])
        exits = [json.loads(line) for path in self.root.rglob("*.exits.jsonl")
                 for line in path.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(exits[-1]["reason"], "record-left-to-retained-duty")
        arm = rewake._read_arm(rewake.arm_path(self.jobs, "att-owner-1"))
        self.assertEqual((arm["state"], arm["arms"]), ("ended", 1))
        with mock.patch.object(rewake, "runtime_ancestry_binding", return_value=self.ANCESTRY), \
             mock.patch.object(rewake, "_observe_carrier", side_effect=AssertionError("must not arm again")):
            self.assertEqual(self._run_main(), (0, "", ""))
        spec = importlib.util.spec_from_file_location("retained_steward_test", ROOT / "utilities/peer-steward.py")
        steward = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(steward)
        import peer_address
        store = rewake.peer_obligations.ObligationStore(self.root)
        duty, = store.list(kinds={"registered-batch"})
        self.assertEqual(duty["state"], "pending")
        with mock.patch.dict(sys.modules, {"_retained_rewake": rewake}), \
             mock.patch.object(peer_address, "presence", return_value="present"), \
             mock.patch.object(steward, "_current_shell_binding", return_value=(None, "attachment-unavailable")):
            for _pass in range(2):
                steward._resume_registered_obligation(store.get(duty["id"]), store)
        record, = (root / "pending-delivery").glob("*/*.json")
        self.assertEqual(json.loads(record.read_text(encoding="utf-8"))["state"], "pending")

    def test_a_record_claimed_elsewhere_is_not_waited_for(self):
        self._open_row()
        record_path = self._close_and_materialize()
        record = json.loads(record_path.read_text(encoding="utf-8"))
        root = self.jobs.resolve(strict=False).parent
        rewake.pending_delivery.claim(
            root, "session-1", record["delivery_id"],
            claim_owner="someone-else", lease_seconds=30.0,
        )
        with mock.patch.object(rewake, "runtime_ancestry_binding", return_value=self.ANCESTRY), \
             mock.patch.object(rewake.time, "sleep", side_effect=AssertionError("must not wait")):
            code, stdout, stderr = self._run_main()
        self.assertEqual(code, 0)
        self.assertEqual(stdout, "")

    def test_second_incarnation_mismatch_reads_claims_and_injects_nothing(self):
        # Same session_id, different runtime process (pid, start) than the
        # one recorded at launch -- carrier 1 must not claim or emit.
        self._open_row(ancestry=self.ANCESTRY)
        record_path = self._close_and_materialize()
        other_incarnation = ("999", "888", "pid:[777]")
        with mock.patch.object(
            rewake, "runtime_ancestry_binding", return_value=other_incarnation
        ):
            code, stdout, stderr = self._run_main()
        self.assertEqual(code, 0)
        self.assertEqual(stdout, "")
        self.assertEqual(stderr, "")
        record = json.loads(record_path.read_text(encoding="utf-8"))
        self.assertEqual(record["state"], "pending")
        self.assertEqual(record["attempts"], 0)
        self.assertIsNone(record["claim_owner"])

    def test_missing_ancestry_fields_is_silent(self):
        # A row from before 2-a-5 (or a non-Claude harness) carries no
        # parent_runtime_* fields at all -- fail closed, not "trust it".
        self._open_row(with_ancestry=False)
        record_path = self._close_and_materialize()
        with mock.patch.object(rewake, "runtime_ancestry_binding", return_value=self.ANCESTRY):
            code, stdout, stderr = self._run_main()
        self.assertEqual(code, 0)
        self.assertEqual(stdout, "")
        self.assertEqual(stderr, "")
        record = json.loads(record_path.read_text(encoding="utf-8"))
        self.assertEqual(record["state"], "pending")

    def test_still_open_row_is_ungated_by_the_claim_mechanism(self):
        # No terminal edge has happened yet (still open) -- SD-111's claim
        # gate must not silence this, or a live timeout/bridge-error
        # diagnostic could vanish forever with no future trigger to recover
        # it. Regression guard for the claim-gate addition itself.
        #
        # A still-open owner is no longer announced as `attention` by a stale
        # `ready` readout; the wait lapses at its deadline ungated, with the
        # arm left re-armable. The lapse prints nothing: a non-terminal
        # payload costs context on every later turn while waking nobody, and
        # the lapsed arm (re-armed by the next Bash call) is the record.
        self._open_row()
        with mock.patch.dict(os.environ, {"AGENT_CLAUDE_REWAKE_INTERVAL_SECONDS": "1",
                                          "AGENT_CLAUDE_REWAKE_MAX_SECONDS": "1"}), \
             mock.patch.object(rewake, "runtime_ancestry_binding", return_value=self.ANCESTRY):
            code, stdout, stderr = self._run_main()
        self.assertEqual(code, 0)
        self.assertEqual(stdout, "")
        self.assertEqual(stderr, "")
        self.assertEqual(rewake._read_arm(rewake.arm_path(self.jobs, "att-owner-1"))["state"], "lapsed")


class RuntimeDeathSuccessorTest(CarrierOneClaimGateTest):
    """d1/d2: the owner's supervisor dies after its resource stage finished. The parent's
    bound carrier launches a successor from the recorded reuse, without a person's `start`,
    and the current seat (session-2) is woken with the successor's completion."""

    NODE = "execute"

    def setUp(self) -> None:
        super().setUp()
        from types import SimpleNamespace
        import dispatch_replacement as replacement
        self.replacement = replacement
        self.route = {"route_id": "rt-runtime", "route_hash": "sha256:runtime",
                      "artifact_root": str(self.root / "artifacts"), "cwd": str(self.root),
                      "capability": "autopilot-code",
                      "nodes": [{"id": self.NODE, "worker_type": "stage"}]}
        self.route_path = self.root / "route.json"
        self.route_path.write_text(json.dumps(self.route), encoding="utf-8")
        self.reuse = {"completed": [{"node": self.NODE, "attempt_id": "att-resource"}],
                      "invalidated": [], "cycle_id": "cyc-fixture", "producer_id": "prod-fixture",
                      "gate_releases": []}
        self.launches, self.finished = [], {}
        self.second_end = False
        self.launch_session = "session-2"   # the successor carrier is what launches now
        self.enterContext(mock.patch.object(replacement, "_route",
                                            return_value=(self.route_path, self.route)))
        self.enterContext(mock.patch.object(replacement, "_logical_key",
            side_effect=lambda route, meta: {"root_route_id": route["route_id"], "node": "owner"}))
        self.enterContext(mock.patch.object(replacement, "_reuse_snapshot",
                                            side_effect=lambda *a, **k: self.reuse))
        self.enterContext(patch_split(D, "attempt_process_quiescence",
            return_value=SimpleNamespace(state="quiescent", reason="process-absent")))
        self.enterContext(mock.patch.object(D, "resolve_attempt_cleanup",
                                            return_value={"settled": True}))
        self.enterContext(mock.patch("dispatch_capacity_evidence.harness_hold", return_value=None))
        self.enterContext(mock.patch("artifact_producer.prepare_route_artifact_env", return_value={}))
        # The one fake seam the plan allows: the launcher `run`. `follow_replacement`
        # calls `advance_batch` without a `run`, so the fixture supplies it here.
        real_advance = replacement.advance
        def advance_with_fixture_launcher(*args, **kwargs):
            kwargs["run"] = self._launcher
            return real_advance(*args, **kwargs)
        self.enterContext(mock.patch.object(replacement, "advance",
                                            side_effect=advance_with_fixture_launcher))

    def _write_runtime_owner(self, *, status="done"):
        """The owner row a dead supervisor leaves: no result, runtime columns recorded.

        `status="open"` writes the same row while its supervisor is still alive, so
        the real terminal-close writer can stamp the delivery intent itself.
        """
        from types import SimpleNamespace
        log = self.root / "att-owner-1.log"
        log.write_text("the supervisor's runtime exited without a result\n", encoding="utf-8")
        meta = {
            "attempt_schema_version": "2", "dispatch_depth": "1", "transport": "headless",
            "execution_surface": "registered-headless", "registered_worker": "1",
            "fallback_hop": "same-harness-headless", "launch_claimed": "1", "launch_started": "1",
            "parent_completion_delivery": "claude-parent-runtime", "parent_sid": "session-1",
            "attempt_id": "att-owner-1", "worker_type": "owner", "harness": "claude",
            "route_id": self.route["route_id"], "route_hash": self.route["route_hash"],
            "route_node": "owner", "route_file": str(self.route_path),
            "supervisor_lease": "flock-v1",
            "supervisor_lease_file": str(D.supervisor_lease_path(self.jobs, "att-owner-1")),
            "log_file": str(log),
            "parent_runtime_pid": self.ANCESTRY[0],
            "parent_runtime_pid_start": self.ANCESTRY[1],
            "parent_runtime_ns": self.ANCESTRY[2],
        }
        if status != "open":
            meta.update({"note": "dead-runtime-exit", "failure_class": "runtime",
                         "terminal_event": "dispatch.supervisor.error"})
        args = SimpleNamespace(attempt_id="att-owner-1", jobs_path=self.jobs, worktree=str(self.root),
                               route_id=self.route["route_id"], route_node="owner",
                               replacement_input_argv=["--start", "--attempt-id", "att-owner-1",
                                                       "--prompt-text", "the raw task"])
        meta.update(D.parse_registry_metadata(
            self.replacement.seal_launch_input(args, "claude", "the raw task")))
        stamp = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
        pipe = ",".join(f"{key}={value}" for key, value in meta.items())
        self.jobs.write_text(
            f"{stamp}\t{status}\t{self.root}\t{self.root}\tsource\t{pipe}\n", encoding="utf-8")

    def _supervisor_death(self):
        """The incident's writer chain: the terminal close stamps the delivery intent,
        `materialize_after_terminal_close` accepts the replacement duty and then writes
        the pending record in the old seat's (session-1) store."""
        self.assertTrue(D.close_attempt_row(
            self.jobs, "att-owner-1", "dead-runtime-exit",
            evidence={"failure_class": "runtime",
                      "terminal_event": "dispatch.supervisor.error"}))
        path = JOIN.materialize_after_terminal_close(self.jobs, "att-owner-1")
        self.assertIsNotNone(path)
        return path

    def _launcher(self, command, **kwargs):
        """The one fake seam: the launcher registers the replacement row the adapter would."""
        from types import SimpleNamespace
        self.launches.append(command)
        argv = command[2:]
        def value(flag):
            return argv[argv.index(flag) + 1]
        aid, prior = value("--attempt-id"), value("--automatic-retry-of")
        source = self.replacement._rows(self.jobs.read_text().splitlines())[prior][1]
        task = Path(value("--prompt-file")).read_text(encoding="utf-8")
        args = SimpleNamespace(attempt_id=aid, jobs_path=self.jobs, worktree=value("--worktree"),
                               route_id=self.route["route_id"], route_node=source.get("route_node", "owner"),
                               replacement_input_argv=list(argv))
        terminal = {"note", "failure_class", "terminal_event", "launch_outcome", "replacement_input_digest",
                    "replacement_family_id", "replacement_attempt_id", "replacement_claim_digest",
                    "replacement_original_attempt_id", "replacement_ordinal", "automatic_retry_of",
                    "log_file", "cleanup_receipt_digest",
                    # A new launch builds its own row: the source's delivery intent
                    # describes the source completion, never the successor.
                    "delivery_intent", "delivery_id", "delivery_recipient_kind",
                    "delivery_recipient_digest", "delivery_receipt_digest",
                    "delivery_row_revision", "delivery_intent_at_ns", "delivery_receipt_b64"}
        meta = {key: val for key, val in source.items() if key not in terminal}
        meta.update(attempt_id=aid, automatic_retry_of=prior, launch_claimed="1",
                    log_file=str(self.root / (aid + ".log")))
        # `bind_runtime_parent`: the running session overrides a synthetic
        # `--parent-session-id`, so a launch by the successor binds session-2.
        meta["parent_sid"] = self.launch_session
        meta["parent_harness"] = "claude"
        meta.update(D.parse_registry_metadata(self.replacement.seal_launch_input(args, "claude", task)))
        stamp = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
        pipe = ",".join(f"{key}={val}" for key, val in meta.items())
        row = f"{stamp}\topen\t{self.root}\t{self.root}\tsource\t{pipe}"
        with self.replacement._locked(self.jobs) as lines:
            row, _ = self.replacement.replacement_row(self.jobs, lines, row)
            with self.jobs.open("a", encoding="utf-8") as handle:
                handle.write(row + "\n")
        return subprocess.CompletedProcess(
            command, 0, "registered=1 started=1 child_spawned=1\n", "")

    def _finish(self, aid, *, note="completed-marker", failure_class="pass", terminal_event=""):
        self.assertTrue(D.close_attempt_row(self.jobs, aid, note))
        rows, chosen = [], None
        for line in self.jobs.read_text().splitlines():
            fields = line.split("\t")
            if len(fields) == 6 and D.row_has_attempt(fields[5], aid):
                meta = {**D.parse_registry_metadata(fields[5]),
                        "failure_class": failure_class, "terminal_event": terminal_event}
                fields[5] = ",".join(f"{key}={val}" for key, val in meta.items())
                line = "\t".join(fields)
                chosen = fields
            rows.append(line)
        self.jobs.write_text("\n".join(rows) + "\n", encoding="utf-8")
        path = JOIN.materialize_pending_delivery(self.jobs, chosen)
        self.assertIsNotNone(path)
        self.finished[aid] = path
        return path

    def _die_runtime(self, aid, *, note="dead-runtime-exit"):
        """A supervisor death: terminal runtime columns, no delivery intent (not a completion)."""
        rows, chosen = [], None
        for line in self.jobs.read_text().splitlines():
            fields = line.split("\t")
            if len(fields) == 6 and D.row_has_attempt(fields[5], aid):
                fields[1] = "done"
                meta = {**D.parse_registry_metadata(fields[5]), "note": note,
                        "failure_class": "runtime", "terminal_event": "dispatch.supervisor.error",
                        "launch_started": "1"}
                meta.pop("delivery_intent", None)
                meta.pop("delivery_id", None)
                fields[5] = ",".join(f"{key}={val}" for key, val in meta.items())
                line = "\t".join(fields)
                chosen = fields
            rows.append(line)
        self.jobs.write_text("\n".join(rows) + "\n", encoding="utf-8")
        return chosen

    def _wait(self, launch, readiness, *, deadline, **kwargs):
        if launch.attempt_id == "att-owner-1":
            return ("ready", "terminal-quiescent")
        if launch.attempt_id not in self.finished and self.second_end:
            self._die_runtime(launch.attempt_id)
        elif launch.attempt_id not in self.finished:
            self._finish(launch.attempt_id)
        return ("ready", "terminal-quiescent")

    def _carrier(self, deadline=None):
        effective, owns = self.handed_to("session-2")
        observation = {}
        stdout, stderr = io.StringIO(), io.StringIO()
        with effective, owns, mock.patch.object(
                rewake, "runtime_ancestry_binding", return_value=self.ANCESTRY), \
                mock.patch.object(rewake, "wait_for_attempt", side_effect=self._wait), \
                mock.patch.object(rewake.sys, "stdout", stdout), \
                mock.patch.object(rewake.sys, "stderr", stderr):
            claim = rewake.claim_arm(self.jobs, "att-owner-1", "session-2", fresh=True)
            self.assertIsInstance(claim, rewake.ArmClaim)
            launch = rewake.Launch("att-owner-1", self.jobs, "session-2", armed="automatic-replacement")
            holder = {"launch": launch, "claim": claim}
            code = rewake._run_carrier_once(launch, claim, self.payload(), observation, holder,
                                            deadline or time.monotonic() + 120)
        return code, observation, stdout.getvalue(), stderr.getvalue(), holder

    def _record(self):
        index = self.replacement.source_reservation(self.jobs, "att-owner-1")
        return self.replacement._check_record(
            self.replacement._read(self.replacement._record_path(self.jobs, index["family_id"])),
            index["family_id"])

    def _outage(self, *, returns):
        """The owner's log ends as on 2026-12-25 and the name does not resolve; with `returns`, the
        third interval of the carrier's wait finds it resolving again."""
        (self.root / "att-owner-1.log").write_text(json.dumps({
            "type": "result", "subtype": "success", "is_error": True, "api_error_status": None,
            "api_error": "connection_failed",
            "result": "API Error: Can't reach the API server \u2014 check your internet or DNS (EAI_AGAIN)",
        }) + "\n", encoding="utf-8")
        import socket
        slept, launched_at = [], []

        def resolver(_host, port, **_kwargs):   # forked with the probe
            if returns and len(slept) >= 3:
                return [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("192.0.2.1", port))]
            raise socket.gaierror(socket.EAI_AGAIN, "Temporary failure in name resolution")

        clock = [1000.0]

        def sleep(seconds):
            slept.append(seconds)
            clock[0] += seconds

        self.enterContext(mock.patch("socket.getaddrinfo", side_effect=resolver))
        self.enterContext(mock.patch("socket.socket", return_value=mock.MagicMock()))
        self.enterContext(mock.patch.object(rewake, "time", mock.Mock(
            wraps=time, sleep=sleep, monotonic=lambda: clock[0])))
        self.enterContext(mock.patch.dict(os.environ, {"AGENT_CLAUDE_REWAKE_INTERVAL_SECONDS": "5"}))
        launcher = self._launcher
        self._launcher = lambda *args, **kwargs: launched_at.append(len(slept)) or launcher(*args, **kwargs)
        return slept, launched_at

    def test_a_replacement_waits_until_the_api_host_answers_again(self):
        self._write_runtime_owner()
        slept, launched_at = self._outage(returns=True)
        code, observation, stdout, _stderr, holder = self._carrier(deadline=1600.0)
        self.assertEqual((launched_at, slept[:3]), ([3], [30, 30, 30]), observation)   # one, and not before
        self.assertEqual(code, 2, observation)
        self.assertEqual(holder["launch"].attempt_id, self._record()["replacement_attempt_id"])
        self.assertNotIn("network", stdout)

    def _outage_with_one_failed_look(self, name, failure):
        """A single read error or refusal among thousands of looks used to give the replacement up."""
        self._write_runtime_owner()
        real, calls = getattr(rewake, name), []

        def look(*args):
            calls.append(1)
            if len(calls) != 2:
                return real(*args)
            if isinstance(failure, Exception):
                raise failure
            return failure

        slept, launched_at = self._outage(returns=True)
        with mock.patch.object(rewake, name, look):
            code, observation, _stdout, _stderr, holder = self._carrier(deadline=1600.0)
        self.assertEqual((code, launched_at), (2, [3]), observation)
        self.assertEqual(holder["launch"].attempt_id, self._record()["replacement_attempt_id"])

    def test_one_read_error_does_not_end_the_wait(self):
        self._outage_with_one_failed_look("follow_replacement", OSError(116, "Stale file handle"))

    def test_one_refused_look_does_not_end_the_wait(self):
        self._outage_with_one_failed_look("replacement_authority", False)

    def _refused_when_the_network_returns(self, reason):
        """The host answers again and the claim itself is refused: that is an answer, not an outage."""
        self._write_runtime_owner(status="open")
        self._supervisor_death()
        slept, launched_at = self._outage(returns=True)
        real = self.replacement.claim

        def claim(*args, **kwargs):
            if len(slept) >= 3:
                raise D.DispatchContractError(reason)
            return real(*args, **kwargs)

        with mock.patch.object(self.replacement, "claim", claim):
            code, observation, stdout, _stderr, _holder = self._carrier(deadline=1000.0 + 21_600)
        self.assertEqual((code, launched_at, slept), (2, [], [30, 30, 30]), observation)
        message = json.loads(stdout)["systemMessage"]
        self.assertIn("\nCause for att-owner-1: network \u2014 its API server could not be reached (EAI_AGAIN). "
                      f"Its replacement did not start: {reason}.", message)
        self.assertEqual(message.count(reason), 1)
        self.assertFalse(self.replacement.network_wait_recorded(self.jobs, "att-owner-1"))

    def test_a_persons_no_ends_the_wait_with_its_name(self):
        self._refused_when_the_network_returns("replacement-human-gate-changed-scope")

    def test_a_refusal_nobody_listed_ends_the_wait_with_its_name(self):
        self._refused_when_the_network_returns("replacement-a-name-no-one-has-seen-yet")

    def test_the_arm_record_says_the_wait_is_for_the_network_only_while_it_is(self):
        self._write_runtime_owner(status="open")
        self._supervisor_death()
        self._outage(returns=False)
        path, seen = rewake.arm_path(self.jobs, "att-owner-1"), []
        inner = rewake.time.sleep

        def sleep(seconds):
            seen.append((json.loads(path.read_text()).get("wait"),
                         self.replacement.network_wait_recorded(self.jobs, "att-owner-1")))
            inner(seconds)

        with mock.patch.object(rewake.time, "sleep", sleep):
            self._carrier(deadline=1192.0)
        self.assertEqual(seen, [(self.replacement.NETWORK_WAIT, True)] * 3)
        self.assertNotIn("wait", json.loads(path.read_text()))
        self.assertFalse(self.replacement.network_wait_recorded(self.jobs, "att-owner-1"))

    def test_an_outage_past_the_window_goes_to_the_parent_with_its_cause(self):
        self._write_runtime_owner(status="open")
        self._supervisor_death()
        slept, launched_at = self._outage(returns=False)
        # The wait for the network ends early enough for the hand-over to beat the hook's own timeout.
        self.assertEqual(rewake.NETWORK_HANDOVER_SECONDS, 120)
        code, observation, stdout, _stderr, holder = self._carrier(deadline=1192.0)
        self.assertEqual((code, launched_at, slept), (2, [], [30, 30, 12]), observation)
        message = json.loads(stdout)["systemMessage"]
        self.assertIn("state=attention attempt_id=att-owner-1", message)
        self.assertIn("\nCause for att-owner-1: network \u2014 its API server could not be reached (EAI_AGAIN).", message)
        self.assertIn("`start` on the route continues it", message)
        self.assertEqual(holder["launch"].attempt_id, "att-owner-1")

    def test_park_resource_exit_and_supervisor_death_continue_without_a_person_start(self):
        self._write_runtime_owner()
        code, observation, stdout, _stderr, holder = self._carrier()
        record = self._record()
        # (i) one launch, from the bound carrier, with no person's `start`.
        self.assertEqual(len(self.launches), 1, observation)
        self.assertIn("--automatic-retry-of", self.launches[0])
        self.assertEqual(self.launches[0][self.launches[0].index("--automatic-retry-of") + 1],
                         "att-owner-1")
        self.assertEqual(record["proof"]["death_kind"], "runtime")
        # (ii) the claim inherits the finished resource stage and never reruns it.
        self.assertEqual([row["node"] for row in record["reuse"]["completed"]], [self.NODE])
        text = self.replacement.recovery_instructions(self._instructions(record))
        self.assertIn(f"Reuse the existing cycle cyc-fixture and completion evidence for: {self.NODE}", text)
        self.assertIn("Continue only unfinished work. Do not rerun completed nodes", text)
        # (iii) the carrier follows the successor arm and wakes the current seat.
        self.assertEqual(code, 2, observation)
        self.assertIn("Hearting dispatch", stdout)
        self.assertEqual(holder["launch"].attempt_id, record["replacement_attempt_id"])
        self.assertEqual(holder["claim"].session_id, "session-2")
        finished = json.loads(self.finished[record["replacement_attempt_id"]].read_text())
        self.assertEqual(finished["state"], "sent-ambiguous")

    def test_second_same_runtime_end_alerts_the_current_seat_without_a_launch(self):
        self._write_runtime_owner()
        self.second_end = True
        code, observation, stdout, _stderr, holder = self._carrier()
        record = self._record()
        # d2: the second death on the same observed columns launches nobody and says so.
        self.assertEqual((code, len(self.launches)), (2, 1), observation)
        self.assertIn("Automatic replacement exhausted", stdout)
        self.assertEqual(holder["launch"].attempt_id, record["replacement_attempt_id"])
        # An explicit `start` still replaces without a count cutoff.
        successor = record["replacement_attempt_id"]
        result = self.replacement.advance(self.jobs, successor, authority_check=lambda *a: True,
                                          resume_capacity=True, run=self._launcher)
        self.assertEqual(result["state"], "running", result)
        self.assertEqual(len(self.launches), 2)

    def test_the_accepted_terminal_claim_still_launches_and_wakes_the_current_seat(self):
        """d1 (gap session): the incident's own terminal writer accepted the replacement
        duty and materialized the old seat's notice before the successor carrier ran.
        That accepted claim must not degrade the carrier into a silent
        `completion-claim-unavailable` exit: it launches exactly one successor without a
        person's `start`, and the successor's PASS wakes the current seat."""
        self._write_runtime_owner(status="open")
        record_path = self._supervisor_death()
        metadata = rewake._row_metadata(self.jobs, "att-owner-1")
        # (i) the accepted claim is durable before any carrier runs, and no
        # successor row has been registered by anyone yet.
        self.assertEqual(self.replacement.recovery_delivery_state(self.jobs, "att-owner-1"),
                         "accepted")
        pending = rewake.pending_delivery.read(self.root, "session-1", metadata["delivery_id"])
        self.assertEqual((pending["state"], pending["attempts"]), ("pending", 0))
        record = self._record()
        self.assertNotIn(record["replacement_attempt_id"],
                         self.replacement._rows(self.jobs.read_text().splitlines()))
        code, observation, stdout, _stderr, holder = self._carrier()
        # (ii) one launch from the bound carrier, no person's `start`.
        self.assertEqual(len(self.launches), 1, observation)
        self.assertEqual(self.launches[0][self.launches[0].index("--automatic-retry-of") + 1],
                         "att-owner-1")
        self.assertEqual(record["proof"]["death_kind"], "runtime")
        # (iii) the successor's PASS wakes session-2 (exit 2), and the launch closed the
        # old seat's failure notice, so nothing is left there to tell.
        self.assertEqual(code, 2, observation)
        self.assertIn("Hearting dispatch", stdout)
        self.assertEqual(holder["launch"].attempt_id, record["replacement_attempt_id"])
        self.assertEqual(holder["claim"].session_id, "session-2")
        finished = json.loads(self.finished[record["replacement_attempt_id"]].read_text())
        self.assertEqual(finished["state"], "sent-ambiguous")
        closed = json.loads(record_path.read_text())
        self.assertEqual((closed["state"], closed["expiry_reason"], closed["attempts"]),
                         ("rejected", rewake.pending_delivery.REPLACEMENT_LAUNCHED, 0))

    def test_a_deferred_claim_that_did_not_launch_reaches_the_current_seat(self):
        """d2 (gap session): when the bound carrier's launch refuses non-conclusively the
        accepted claim's delivery is deferred. The carrier must not exit 0 silently: it
        announces the reserved-but-unlaunched replacement to the current seat, and it
        never claims, acks or expires the deferred record."""
        self._write_runtime_owner(status="open")
        record_path = self._supervisor_death()
        metadata = rewake._row_metadata(self.jobs, "att-owner-1")
        record = self._record()
        with mock.patch.object(rewake, "replacement_authority", return_value=False):
            code, observation, stdout, _stderr, holder = self._carrier()
        self.assertEqual(len(self.launches), 0, observation)
        self.assertEqual(code, 2, observation)
        self.assertIn(
            "Runtime fact: a replacement is reserved for this owner and was not launched; "
            "`start` on the route continues it.", stdout)
        self.assertEqual(holder["claim"].session_id, "session-2")
        pending = rewake.pending_delivery.read(self.root, "session-1", metadata["delivery_id"])
        self.assertEqual((pending["state"], pending["attempts"], pending.get("claim_owner")),
                         ("pending", 0, None))
        self.assertEqual(json.loads(record_path.read_text())["state"], "pending")
        self.assertEqual(self.replacement.recovery_delivery_state(self.jobs, "att-owner-1"),
                         "accepted")

    def test_a_deferred_claim_whose_successor_is_unreadable_does_not_say_not_launched(self):
        """#1153 impl-review: an unreadable successor row still announces (never a
        silent exit), but no longer asserts that nothing launched."""
        self._write_runtime_owner(status="open")
        self._supervisor_death()
        with mock.patch.object(rewake, "replacement_authority", return_value=False), \
                mock.patch("dispatch_replacement.source_binding",
                           side_effect=OSError("registry unreadable")):
            code, observation, stdout, _stderr, _holder = self._carrier()
        self.assertEqual(code, 2, observation)
        self.assertNotIn("was not launched", stdout)
        self.assertIn("whether it launched could not be read", stdout)

    def test_a_carrier_whose_successor_already_launched_keeps_the_silent_exit(self):
        """Existing behavior kept: once the reserved successor crossed the launch fence,
        the ordinary follow path owns the continuation, so a carrier that did not follow
        it exits silently instead of announcing a reservation that is already launched.
        The launch closed the notice, so there is nothing to claim either."""
        self._write_runtime_owner(status="open")
        record_path = self._supervisor_death()
        record = self._record()
        # The exact ordinary launch the bound carrier would perform.
        effective, owns = self.handed_to("session-2")
        with effective, owns:
            launched = self.replacement.advance(self.jobs, "att-owner-1",
                                                authority_check=lambda *args: True)
        self.assertEqual(launched["state"], "running", launched)
        self.assertEqual(len(self.launches), 1)
        wins = []
        real_claim = rewake._carrier_one_claim

        def record_claim(*args, **kwargs):
            win = real_claim(*args, **kwargs)
            wins.append(win)
            return win

        with mock.patch.object(rewake, "follow_replacement", return_value=None), \
                mock.patch.object(rewake, "_carrier_one_claim", side_effect=record_claim):
            code, observation, stdout, _stderr, _holder = self._carrier()
        self.assertEqual(wins, [None])
        self.assertEqual(json.loads(record_path.read_text())["expiry_reason"],
                         rewake.pending_delivery.REPLACEMENT_LAUNCHED)
        self.assertEqual((code, stdout, len(self.launches)), (0, "", 1))
        self.assertEqual(observation["reason"], "completion-claim-unavailable")
        self.assertEqual(record["replacement_attempt_id"], launched["attempt_id"])

    def _instructions(self, record):
        from types import SimpleNamespace
        return SimpleNamespace(automatic_retry_of="att-owner-1", worker_type="owner",
                               jobs_path=self.jobs, attempt_id=record["replacement_attempt_id"])


class CarrierFixtureCleanupBoundaryTest(unittest.TestCase):
    def _run_probe(self, fail_body):
        observations = {}
        original_cleanup = tempfile.TemporaryDirectory.cleanup
        writer = (
            "import os,time\n"
            "d=os.environ['FIXTURE_DIR']\n"
            # Publish the ready file whole: setUp reads it as soon as it exists.
            "f=open(os.path.join(d,'writer-ready.tmp'),'w'); f.write(str(os.getpid())); f.close()\n"
            "os.replace(os.path.join(d,'writer-ready.tmp'),os.path.join(d,'writer-ready'))\n"
            "i=0\n"
            "while True:\n"
            "    i+=1; open(os.path.join(d,'writer-%d'%i),'w').close(); time.sleep(0.005)\n"
        )

        class Probe(CarrierOneClaimGateTest):
            def __init__(self):
                super().__init__("runTest")

            def setUp(self):
                super().setUp()
                env = dict(os.environ, FIXTURE_DIR=str(self.root))
                child = subprocess.Popen([sys.executable, "-c", writer], env=env,
                                         start_new_session=True, stdin=subprocess.DEVNULL)
                self._fixture_child_handles.append(child)
                deadline = time.monotonic() + 10
                ready = self.root / "writer-ready"
                while not ready.exists() and time.monotonic() < deadline:
                    time.sleep(0.01)
                self.assertTrue(ready.exists(), "fixture writer did not start")
                pid = int(ready.read_text(encoding="utf-8"))
                start = fixture_processes._start_ticks(pid)
                self.assertIsNotNone(start)
                observations.update(root=str(self.root), pid=pid, start=start)

            def runTest(self):
                self.assertIn(observations["pid"],
                              fixture_processes.marked_processes(observations["root"]))
                if fail_body:
                    self.fail("intentional carrier fixture assertion failure")

        def observe_before_delete(temporary_directory):
            if temporary_directory.name == observations.get("root"):
                pid, start = observations["pid"], observations["start"]
                observations["remaining"] = fixture_processes.marked_processes(temporary_directory.name)
                observations["gone_before_delete"] = fixture_processes._gone(pid, start)
                observations["root_present_before_delete"] = Path(temporary_directory.name).is_dir()
            return original_cleanup(temporary_directory)

        result = unittest.TestResult()
        with mock.patch.object(tempfile.TemporaryDirectory, "cleanup", observe_before_delete):
            Probe().run(result)
        return result, observations

    def _assert_cleanup_evidence(self, observations):
        self.assertTrue(observations["root_present_before_delete"])
        self.assertTrue(observations["gone_before_delete"])
        self.assertEqual(observations["remaining"], {})
        self.assertFalse(Path(observations["root"]).exists())

    def test_carrier_fixture_drains_writer_after_normal_body(self):
        result, observations = self._run_probe(False)
        self.assertTrue(result.wasSuccessful(), result.errors + result.failures)
        self._assert_cleanup_evidence(observations)

    def test_carrier_fixture_preserves_body_failure_and_drains_writer(self):
        result, observations = self._run_probe(True)
        self.assertEqual(len(result.failures), 1)
        self.assertIn("intentional carrier fixture assertion failure", result.failures[0][1])
        self.assertEqual(result.errors, [])
        self._assert_cleanup_evidence(observations)


class LosingCarrierLeavesGatesTest(CarrierOneClaimGateTest):
    """Top review B1: a hook that lost the completion claim must not consume
    the recipient's gate records on its way to a silent exit, and a winning
    hook acks a folded gate only after its receipt went out."""

    def _gate(self, delivery_id="delivery-independent-gate", owner="att-parallel-owner"):
        receipt = {"schema_version": 2, "state": "attention", "parent_attempt_id": owner,
                   "job_registry": str(self.jobs), "delivery_classification": "attention",
                   "children": [{"attempt_id": owner, "status": "open", "readiness": "human-gate",
                                 "reason": str(self.root / "interview.json"),
                                 "required_action": "human-gate:frame-review", "harness": "claude",
                                 "delivery_classification": "attention"}]}
        rewake.pending_delivery.create(
            self.root, recipient_kind="claude-parent-runtime", recipient_key="session-1",
            delivery_id=delivery_id, session_generation="unsupported", session_generation_supported="0",
            attempt_ids=[owner], parent_attempt_id=owner, route_id="rt-parallel", route_node="frame",
            receipt=receipt, receipt_digest=rewake.pending_delivery._canonical_receipt_digest(receipt),
            row_revisions={owner: "human-gate:frame-review"})
        _gate_authority(self.jobs, "session-1", delivery_id)
        rewake._RECIPIENT_KEY_CACHE.clear()
        return delivery_id

    def test_a_losing_carrier_leaves_an_undelivered_gate_for_the_sweep(self):
        from dispatch_session_sweep import sweep_deliver, ack_delivered
        self._open_row()
        self._close_and_materialize()
        claimed, _ = sweep_deliver(self.root, "claude-parent-runtime", "session-1")
        self.assertEqual(len(claimed), 1)
        gate_id = self._gate()
        with mock.patch.object(rewake, "runtime_ancestry_binding", return_value=self.ANCESTRY):
            code, out, err = self._run_main()
        self.assertEqual((code, out, err), (0, "", ""))
        gate = rewake.pending_delivery.read(self.root, "session-1", gate_id)
        self.assertEqual(gate["state"], "pending")   # untouched, not acked
        ack_delivered(self.root, "session-1", claimed, acked_by="test-sweep")
        later, _ = sweep_deliver(self.root, "claude-parent-runtime", "session-1")
        self.assertEqual([r["delivery_id"] for r in later], [gate_id])

    def _run_main_patched(self, **patches):
        """`_run_main` pins the wait to `ready`; these cases need the failure
        states, so they drive `main` themselves."""
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(rewake.sys, "stdin", io.StringIO(json.dumps(self.payload()))), \
             mock.patch.object(rewake.sys, "stdout", out), \
             mock.patch.object(rewake.sys, "stderr", err), \
             mock.patch.object(rewake, "runtime_ancestry_binding", return_value=self.ANCESTRY):
            stack = [mock.patch.object(rewake, key, value) for key, value in patches.items()]
            for patch in stack:
                patch.start()
            try:
                code = rewake.main()
            finally:
                for patch in stack:
                    patch.stop()
        return code, out.getvalue(), err.getvalue()

    def test_another_owners_gate_never_ends_a_non_terminal_wait(self):
        # Top review R2-M1: a timeout or a missing readiness helper lapses the
        # claim; folding in someone else's gate changes only what the receipt
        # displays, never whether this owner finished.
        for label, patches in (
            ("timeout", {"wait_for_attempt": mock.Mock(return_value=("timeout", "owner-not-quiescent"))}),
            ("no-helper", {"agent_home": mock.Mock(return_value=self.root / "no-such-home")}),
        ):
            with self.subTest(label=label):
                self._open_row()                      # still open: the owner never finished
                self._gate(f"delivery-foreign-{label}", owner="att-someone-else")
                code, _out, err = self._run_main_patched(**patches)
                self.assertEqual(code, 2)             # the gate is worth waking for
                self.assertIn("required_action=human-gate:frame-review", err)
                ledger = rewake._read_arm(rewake.arm_path(self.jobs, "att-owner-1"))
                self.assertEqual(ledger["state"], "lapsed")   # not `ended`
                rewake.arm_path(self.jobs, "att-owner-1").unlink()

        # and with no foreign gate the same failures lapse exactly as before
        self._open_row()
        code, _out, _err = self._run_main_patched(
            wait_for_attempt=mock.Mock(return_value=("timeout", "owner-not-quiescent")))
        self.assertEqual(code, 0)
        self.assertEqual(rewake._read_arm(rewake.arm_path(self.jobs, "att-owner-1"))["state"], "lapsed")

    def test_a_winning_carrier_keeps_a_folded_gate_ambiguous_after_output(self):
        self._open_row()
        self._close_and_materialize()
        gate_id = self._gate()
        with mock.patch.object(rewake, "runtime_ancestry_binding", return_value=self.ANCESTRY):
            code, out, err = self._run_main()
        self.assertEqual(code, 2)
        self.assertIn("required_action=human-gate:frame-review", err)
        gate = rewake.pending_delivery.read(self.root, "session-1", gate_id)
        self.assertEqual(gate["state"], "sent-ambiguous")
        from dispatch_recipient_receipt import receipt_marker
        self.assertIn(receipt_marker(gate, "session-1"), err)
        # and when the emit itself fails, the gate stays retryable
        rewake.arm_path(self.jobs, "att-owner-1").unlink()   # a fresh claim for the second run
        self._open_row()
        self._close_and_materialize()
        gate_id = self._gate("delivery-independent-gate-2")
        with mock.patch.object(rewake, "runtime_ancestry_binding", return_value=self.ANCESTRY), \
             mock.patch.object(rewake, "emit_receipt", side_effect=RuntimeError("no emit")):
            with self.assertRaises(RuntimeError):
                self._run_main()
        self.assertEqual(rewake.pending_delivery.read(self.root, "session-1", gate_id)["state"], "sent-ambiguous")


class TransientAttentionCompletionTest(unittest.TestCase):
    """A transient `attention`/`ready` readout while the exact owner row is
    still open must not spend the arm's one wake or seal it `ended`: the real
    completion still has to wake the session. The fixtures are borrowed from
    the claim-gate suite so this class adds no inherited tests."""

    ANCESTRY = CarrierOneClaimGateTest.ANCESTRY
    setUp = CarrierOneClaimGateTest.setUp
    payload = CarrierOneClaimGateTest.payload
    _open_row = CarrierOneClaimGateTest._open_row
    _close_and_materialize = CarrierOneClaimGateTest._close_and_materialize

    def setUp(self) -> None:  # noqa: F811 -- extends the borrowed fixture
        CarrierOneClaimGateTest.setUp(self)
        env = mock.patch.dict(os.environ, {
            "AGENT_CLAUDE_REWAKE_INTERVAL_SECONDS": "1",
            "AGENT_CLAUDE_REWAKE_MAX_SECONDS": "5",
        }, clear=False)
        env.start()
        self.addCleanup(env.stop)
        self.sleeps = 0
        self.on_sleep = None
        self.offset = 0.0
        real_monotonic = time.monotonic

        def fake_sleep(seconds):
            self.sleeps += 1
            self.offset += seconds
            if self.on_sleep is not None:
                self.on_sleep(self.sleeps)

        for patch in (
            mock.patch.object(rewake.time, "sleep", fake_sleep),
            mock.patch.object(rewake.time, "monotonic", lambda: real_monotonic() + self.offset),
            mock.patch.object(rewake, "runtime_ancestry_binding", return_value=self.ANCESTRY),
        ):
            patch.start()
            self.addCleanup(patch.stop)

    def _run(self, waits):
        stdout, stderr = io.StringIO(), io.StringIO()
        wait = mock.Mock(side_effect=list(waits) if isinstance(waits, list) else None,
                         return_value=None if isinstance(waits, list) else waits)
        with mock.patch.object(rewake.sys, "stdin", io.StringIO(json.dumps(self.payload()))), \
             mock.patch.object(rewake.sys, "stdout", stdout), \
             mock.patch.object(rewake.sys, "stderr", stderr), \
             mock.patch.object(rewake, "wait_for_attempt", wait):
            code = rewake.main()
        return code, stdout.getvalue(), stderr.getvalue(), wait

    def _arm_state(self):
        return rewake._read_arm(rewake.arm_path(self.jobs, "att-owner-1"))["state"]

    def test_open_attention_never_seals_arm_ended(self):
        self._open_row()
        attention = ("attention", "terminal-failure-or-unclosed")
        code, out, err, wait = self._run(attention)
        # The owner never finished: keep waiting on the original deadline, then
        # lapse with no completion notice, no claim, and no `ended` seal.
        self.assertNotEqual(self._arm_state(), "ended")
        self.assertEqual(self._arm_state(), "lapsed")
        self.assertEqual(code, 0)
        self.assertNotIn("state=attention", out + err)
        self.assertGreater(wait.call_count, 1)
        self.assertGreaterEqual(self.sleeps, 1)
        self.assertLessEqual(self.sleeps, 6)   # bounded by the original deadline

    def test_ready_snapshot_races_back_to_open_keeps_waiting(self):
        # Readiness said terminal-quiescent, but the current delivery snapshot
        # reads the row open again.
        self._open_row()
        code, out, err, wait = self._run(("ready", "terminal-quiescent"))
        self.assertEqual(self._arm_state(), "lapsed")
        self.assertEqual(code, 0)
        self.assertNotIn("state=success", out + err)
        self.assertGreater(wait.call_count, 1)

    def test_transient_attention_then_terminal_wakes_once(self):
        self._open_row()
        record_path = []

        def finish(count):
            if count == 2 and not record_path:
                record_path.append(self._close_and_materialize())

        self.on_sleep = finish
        attention = ("attention", "terminal-failure-or-unclosed")
        code, out, err, wait = self._run(attention)
        self.assertEqual(code, 2)
        self.assertEqual(out.count('"systemMessage"'), 1)   # exactly one wake
        self.assertIn("status=done", out)
        self.assertEqual(self._arm_state(), "ended")
        self.assertEqual(json.loads(record_path[0].read_text(encoding="utf-8"))["state"], "sent-ambiguous")
        self.assertGreaterEqual(wait.call_count, 3)

    def test_terminal_failure_still_wakes_and_ends(self):
        self._open_row()
        record_path = self._close_and_materialize()
        code, out, err, wait = self._run(("attention", "terminal-failure-or-unclosed"))
        self.assertEqual(code, 2)
        self.assertIn("Hearting dispatch requires attention", err)
        self.assertIn("status=done", out)
        self.assertEqual(self._arm_state(), "ended")
        self.assertEqual(wait.call_count, 1)
        self.assertEqual(self.sleeps, 0)
        self.assertEqual(json.loads(record_path.read_text(encoding="utf-8"))["state"], "sent-ambiguous")

    def test_unreadable_evidence_is_never_sealed_ended(self):
        self._open_row()
        broken = mock.Mock(side_effect=rewake.DispatchContractError("snapshot-unreadable"))
        with mock.patch.object(rewake, "current_delivery_state", broken):
            code, out, err, wait = self._run(("attention", "terminal-failure-or-unclosed"))
        self.assertEqual(self._arm_state(), "lapsed")   # the notice may go out, the arm stays re-armable
        self.assertNotEqual(self._arm_state(), "ended")

    def test_an_open_gate_still_wakes_while_the_owner_is_open(self):
        self._open_row()

        def notices(launch, *, announced, **_kwargs):
            announced.append("delivery-gate-1")
            return ["gate notice"]

        with mock.patch.object(rewake, "_open_gate_pending", return_value=True), \
             mock.patch.object(rewake, "_gate_notices", side_effect=notices):
            code, out, err, wait = self._run(("attention", "terminal-failure-or-unclosed"))
        self.assertEqual(code, 2)
        self.assertEqual(self._arm_state(), "gate-wake-sent")


class CarrierExitRecordTest(unittest.TestCase):
    def setUp(self):
        self.fixture = LosingCarrierLeavesGatesTest("runTest")
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.path = rewake.arm_path(self.fixture.jobs, "att-owner-1")

    def rows(self):
        return [json.loads(line) for line in self.path.with_suffix(".exits.jsonl").read_text().splitlines()]

    def test_normal_wake_keeps_original_exit_two_and_records_reason(self):
        self.fixture._open_row()
        self.fixture._close_and_materialize()
        with mock.patch.object(rewake, "runtime_ancestry_binding", return_value=self.fixture.ANCESTRY):
            code, out, err = self.fixture._run_main()
        self.assertEqual(code, 2)
        self.assertIn("Hearting dispatch requires attention", err)
        self.assertTrue(out)
        row, = self.rows()
        self.assertEqual((row["wait_state"], row["reason"], row["exit_code"], row["exit_text"]),
                         ("ready", "terminal-quiescent", 2, "2"))
        self.assertEqual(row["arms"], 1)
        self.assertEqual(row["holder"], rewake._read_arm(self.path)["holder"])
        self.assertIsNotNone(datetime.fromisoformat(row["ended_at"]).tzinfo)

    def test_timeout_and_bridge_error_keep_raw_reason_and_existing_outcome(self):
        for wait_state in ("timeout", "bridge-error"):
            with self.subTest(wait_state=wait_state):
                self.fixture._open_row()
                code, _out, _err = self.fixture._run_main_patched(
                    wait_for_attempt=mock.Mock(return_value=(wait_state, "original probe detail")))
                row = self.rows()[-1]
                self.assertEqual((row["wait_state"], row["reason"], row["exit_code"]),
                                 (wait_state, "original probe detail", code))
                self.assertEqual(rewake._read_arm(self.path)["state"], "lapsed")
                self.path.unlink()

    def test_old_carrier_and_rearm_append_without_overwriting_current_arm(self):
        self.path.parent.mkdir()
        self.path.write_text('current successor arm\n')
        before = self.path.read_bytes()
        first = rewake.ArmClaim(self.path, "att-owner-1", "session-1", 1, ("7", "8", "ns"))
        second = replace(first, arms=2, holder=("9", "10", "ns"))
        rewake._record_carrier_exit(first, {"reason": "first", "exit_code": 0})
        first_bytes = self.path.with_suffix(".exits.jsonl").read_bytes()
        rewake._record_carrier_exit(second, {"reason": "second", "exit_code": 2})
        self.assertTrue(self.path.with_suffix(".exits.jsonl").read_bytes().startswith(first_bytes))
        self.assertEqual([(r["arms"], r["holder"][0]) for r in self.rows()], [(1, "7"), (2, "9")])
        self.assertEqual(self.path.read_bytes(), before)

    def test_two_replacements_record_all_earlier_arms(self):
        self.path.parent.mkdir()
        first = rewake.ArmClaim(self.path, "att-owner-1", "session-1", 1, ("7", "8", "ns"))
        second = replace(first, path=self.path.with_name("att-owner-2.json"),
                         attempt_id="att-owner-2", predecessors=(first,))
        third = replace(first, path=self.path.with_name("att-owner-3.json"),
                        attempt_id="att-owner-3", predecessors=(second,))
        for claim in (first, second, third):
            claim.path.write_text("original arm")
        with mock.patch.object(rewake, "_run_carrier", return_value=2):
            self.assertEqual(rewake._observe_carrier(
                rewake.Launch(third.attempt_id, self.fixture.jobs, third.session_id), third, {}), 2)
        for claim in (first, second, third):
            row, = [json.loads(line) for line in claim.path.with_suffix(".exits.jsonl").read_text().splitlines()]
            self.assertEqual((row["attempt_id"], row["exit_code"]), (claim.attempt_id, 2))
            self.assertEqual(claim.path.read_text(), "original arm")

    def test_exception_is_recorded_and_still_raised(self):
        self.path.parent.mkdir()
        claim = rewake.ArmClaim(self.path, "att-owner-1", "session-1", 1, ("7", "8", "ns"))
        with mock.patch.object(rewake, "_run_carrier", side_effect=RuntimeError("raw failure")):
            with self.assertRaisesRegex(RuntimeError, "raw failure"):
                rewake._observe_carrier(rewake.Launch(claim.attempt_id, self.fixture.jobs, claim.session_id), claim, {})
        row, = self.rows()
        self.assertEqual((row["exit_kind"], row["reason"], row["exit_code"], row["exit_text"]),
                         ("exception", "exception:RuntimeError", 1, "raw failure"))

    def test_diagnostic_write_failure_never_changes_return_or_foreign_file(self):
        self.path.parent.mkdir()
        foreign = self.fixture.root / "foreign"
        foreign.write_text("keep me")
        self.path.with_suffix(".exits.jsonl").symlink_to(foreign)
        claim = rewake.ArmClaim(self.path, "att-owner-1", "session-1", 1, ("7", "8", "ns"))
        with mock.patch.object(rewake, "_run_carrier", return_value=2):
            self.assertEqual(rewake._observe_carrier(rewake.Launch(claim.attempt_id, self.fixture.jobs, claim.session_id), claim, {}), 2)
        self.assertEqual(foreign.read_text(), "keep me")

    def test_append_failure_preserves_completed_claim_and_folded_gate_recovery(self):
        self.fixture._open_row()
        record_path = self.fixture._close_and_materialize()
        gate_id = self.fixture._gate()
        self.path.parent.mkdir(exist_ok=True)
        self.path.with_suffix(".exits.jsonl").symlink_to(self.fixture.root / "missing-target")
        with mock.patch.object(rewake, "runtime_ancestry_binding", return_value=self.fixture.ANCESTRY):
            code, out, err = self.fixture._run_main()
        self.assertEqual(code, 2)
        self.assertTrue(out)
        self.assertIn("required_action=human-gate:frame-review", err)
        self.assertEqual(json.loads(record_path.read_text())["state"], "sent-ambiguous")
        gate = rewake.pending_delivery.read(self.fixture.root, "session-1", gate_id)
        self.assertEqual(gate["state"], "sent-ambiguous")
        from dispatch_recipient_receipt import receipt_marker
        self.assertIn(receipt_marker(gate, "session-1"), err)
        self.assertEqual(rewake._read_arm(self.path)["state"], "ended")

    def test_term_and_hup_record_then_keep_native_signal_exit(self):
        import select
        import signal
        import subprocess
        script = '''import importlib.util, pathlib, signal, sys
spec = importlib.util.spec_from_file_location("carrier_fixture", sys.argv[1])
mod = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = mod
spec.loader.exec_module(mod)
path = pathlib.Path(sys.argv[2])
claim = mod.ArmClaim(path, "att-owner-1", "session-1", 1, ("7", "8", "ns"))
def wait(*args):
    print("ready", flush=True)
    signal.pause()
mod._run_carrier = wait
mod._observe_carrier(mod.Launch(claim.attempt_id, path.parent.parent / "jobs.log", claim.session_id), claim, {})
'''
        self.path.parent.mkdir()
        self.path.write_text("original arm")
        for sig in (signal.SIGTERM, signal.SIGHUP):
            with self.subTest(signal=sig):
                proc = subprocess.Popen([sys.executable, "-c", script, str(MODULE_PATH), str(self.path)],
                                        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                try:
                    self.assertTrue(select.select([proc.stdout], [], [], 5)[0])
                    self.assertEqual(proc.stdout.readline().strip(), "ready")
                    proc.send_signal(sig)
                    out, err = proc.communicate(timeout=5)
                    self.assertEqual((proc.returncode, out, err), (-sig, "", ""))
                finally:
                    if proc.poll() is None:
                        proc.kill()
                        proc.communicate()
                row = self.rows()[-1]
                self.assertEqual((row["exit_kind"], row["reason"], row["exit_code"]),
                                 ("signal", f"signal:{sig.name}", -sig))
                self.assertEqual(self.path.read_text(), "original arm")


class DispatchOwnerRewakeCreatorImportTest(unittest.TestCase):
    def test_hook_module_reaches_the_creator_only_through_the_shared_carrier_function(self):
        source = MODULE_PATH.read_text(encoding="utf-8")
        self.assertIn("ensure_completion_record", source)
        self.assertNotIn("materialize_pending_delivery", source)
        self.assertNotIn("materialize_after_terminal_close", source)


class A12ArmingFailureFixture(unittest.TestCase):
    """SD-111 A-12 (round 2 C-4 full replacement, plan §7).

    Reproduces the three real arming failures -- stdout truncation, missing
    ``AGENT_DISPATCH_JOBS`` with no other jobs source, and an unrecognized
    launcher string -- then counts *independently*: carrier invocations
    (this hook's own emitted notices), terminal edges (the row closing),
    and pending records. The row closes and materializes exactly like the
    real launcher process would (§2-b-1) -- this fixture calls
    `close_attempt_row`/`materialize_after_terminal_close` directly to model
    that separate process, never through the hook, which never
    materializes in the hook's stead (the hook's own creation is tested separately).
    """

    ATTEMPT = "att-a12-fixture"

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.jobs = self.root / "jobs.log"
        pipe = (
            "attempt_schema_version=2,dispatch_depth=1,transport=headless,"
            "execution_surface=registered-headless,registered_worker=1,"
            "fallback_hop=same-harness-headless,worker_type=owner,launch_claimed=1,launch_started=1,"
            f"attempt_id={self.ATTEMPT},parent_attempt_id=att-a12-parent,"
            "parent_completion_delivery=claude-parent-runtime,parent_sid=session-a12,"
            "route_id=rt-a12-fixture,route_node=report,harness=claude"
        )
        stamp = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
        self.jobs.write_text(
            f"{stamp}\topen\t/repo\t/wt\towner\t{pipe}\n", encoding="utf-8"
        )

    def _run_main_with(self, payload, *, env=None):
        stdout = io.StringIO()
        stderr = io.StringIO()
        clean_env = {
            k: v for k, v in os.environ.items() if k != "AGENT_DISPATCH_JOBS"
        }
        clean_env.update(env or {})
        with mock.patch.object(rewake.sys, "stdin", io.StringIO(json.dumps(payload))), \
             mock.patch.object(rewake.sys, "stdout", stdout), \
             mock.patch.object(rewake.sys, "stderr", stderr), \
             mock.patch.object(rewake.os, "environ", clean_env), \
             mock.patch.object(rewake, "_canonical_jobs", return_value=None):
            code = rewake.main()
        return code, stdout.getvalue(), stderr.getvalue()

    def _terminal_edge_and_recover(self):
        """Models the real launcher: close the row, materialize (trigger 1),
        then recover by exact harvest -- entirely independent of the hook."""

        self.assertTrue(D.close_attempt_row(self.jobs, self.ATTEMPT, "completed-marker"))
        record_path = JOIN.materialize_after_terminal_close(self.jobs, self.ATTEMPT)
        self.assertIsNotNone(record_path)
        records = list((self.root / "pending-delivery").glob("*/*.json"))
        self.assertEqual(len(records), 1)
        record = json.loads(record_path.read_text(encoding="utf-8"))
        claimed = rewake.pending_delivery.claim(
            self.root, "session-a12", record["delivery_id"],
            claim_owner="exact-harvest", lease_seconds=30.0,
        )
        self.assertEqual(claimed["state"], "claimed")
        acked = rewake.pending_delivery.ack(
            self.root, "session-a12", record["delivery_id"], acked_by="exact-harvest",
        )
        self.assertEqual(acked["state"], "acked")

    def test_condition_1_stdout_truncation_zero_carrier_one_terminal_edge_one_record(self):
        payload = {
            "hook_event_name": "PostToolUse",
            "tool_name": "Bash",
            "session_id": "session-a12",
            "tool_input": {
                "command": "python3 utilities/dispatch-owner.py --start --slug owner"
            },
            # Piped through `| tail` or `> /dev/null` in practice -- the
            # receipt fast path (parse_launch) never even sees a candidate.
            "tool_response": {"stdout": "", "stderr": ""},
        }
        code, stdout, stderr = self._run_main_with(payload)
        self.assertEqual(code, 0)
        self.assertEqual(stdout, "")
        self.assertEqual(stderr, "")
        self._terminal_edge_and_recover()

    def test_condition_2_no_jobs_source_one_typed_notice_one_terminal_edge_one_record(self):
        # stdout is present but the one field registry_launch would need
        # (job_registry) is missing -- and no other jobs source (env,
        # --jobs, canonical) resolves either.  A-12's sealed outcome (writer
        # invocation 1, pending record 1, loss 0) is unchanged; since
        # 2026-09-01 the *arming* loss itself is additionally loud: a start
        # that reported started=1 but armed neither path emits one typed
        # not-armed notice instead of silence (five fleet owners launched
        # with grep-filtered stdout lost their wakes silently).
        output = "\n".join((
            "check=ok", "status=start", "dispatch_depth=1", "worker_type=owner",
            "parent_completion_delivery=claude-parent-runtime",
            "parent_session_id=session-a12", f"attempt_id={self.ATTEMPT}",
            "registered=1", "started=1",
        ))
        payload = {
            "hook_event_name": "PostToolUse",
            "tool_name": "Bash",
            "session_id": "session-a12",
            "tool_input": {
                "command": "python3 utilities/dispatch-owner.py --start --slug owner"
            },
            "tool_response": {"stdout": output, "stderr": ""},
        }
        code, stdout, stderr = self._run_main_with(payload)
        self.assertEqual(code, 2)
        self.assertIn("state=not-armed", stderr)
        self.assertIn(f"attempt_id={self.ATTEMPT}", stderr)
        self.assertIn("state=not-armed", json.loads(stdout)["systemMessage"])
        self._terminal_edge_and_recover()

    def test_condition_3_unrecognized_launcher_now_arms_from_the_receipt(self):
        # Pre-2026-09-09 this condition was "zero carrier": the hook did not
        # recognize `bash -c` as an owner-start command. The receipt is the
        # identity now, so the same call arms and the wake is delivered;
        # the row still closes and materializes independently (§4.4 -- the
        # hook never materializes, see the static import test below).
        output = "\n".join((
            "check=ok", "status=start", "dispatch_depth=1", "worker_type=owner",
            "parent_completion_delivery=claude-parent-runtime",
            "parent_session_id=session-a12", f"job_registry={self.jobs}",
            f"attempt_id={self.ATTEMPT}", "registered=1", "started=1",
        ))
        payload = {
            "hook_event_name": "PostToolUse",
            "tool_name": "Bash",
            "session_id": "session-a12",
            "tool_input": {"command": "bash -c 'echo hi'"},
            "tool_response": {"stdout": output, "stderr": ""},
        }
        with mock.patch.object(rewake, "wait_for_attempt", return_value=("ready", "terminal-quiescent")) as wait, \
             mock.patch.object(rewake, "_owner_status", return_value="done"), \
             mock.patch.dict(os.environ, {"AGENT_HOME": str(MODULE_PATH.parents[1])}):
            code, stdout, stderr = self._run_main_with(payload, env={"AGENT_DISPATCH_JOBS": str(self.jobs)})
        self.assertEqual(code, 2)
        self.assertEqual(wait.call_args.args[0].attempt_id, self.ATTEMPT)
        self.assertIn("armed=stdout", stderr)
        ledger = json.loads(rewake.arm_path(self.jobs, self.ATTEMPT).read_text(encoding="utf-8"))
        self.assertEqual(ledger["state"], "ended")
        self._terminal_edge_and_recover()


class RegistryCanonicalJobsFallbackTest(RegistryConfirmArmTest):
    """An unexpanded `--jobs "$J"` plus no AGENT_DISPATCH_JOBS still arms from the
    canonical registry the wrapper actually wrote (2026-08-26 incident)."""

    def setUp(self) -> None:
        super().setUp()
        self.environment.stop()
        # This subclass removes only the registry env var; it still needs the
        # checkout's real readiness helper under isolated `env -i` runs.
        self.no_env = mock.patch.dict(
            os.environ, {"AGENT_HOME": str(self.agent_home)}, clear=False
        )
        self.no_env.start()
        os.environ.pop("AGENT_DISPATCH_JOBS", None)
        self.addCleanup(self.no_env.stop)
        self.canonical = mock.patch.object(rewake, "_canonical_jobs", return_value=str(self.jobs))
        self.canonical.start()
        self.addCleanup(self.canonical.stop)

    def payload(self, *, stdout: str = "status=start\nattempt_id=att-owner-1", **replacements):
        payload = super().payload(stdout=stdout, **replacements)
        payload["tool_input"] = {
            "command": 'cd $AGENT_HOME && python3 utilities/dispatch-owner.py --start '
                       '--jobs "$J" --slug owner 2>&1 | tee out.txt | grep -E "^(status|attempt_id)="'
        }
        return payload

    def test_unexpanded_jobs_variable_falls_back_to_canonical_registry(self) -> None:
        launch = self.arm()
        assert launch is not None
        self.assertEqual(launch.attempt_id, "att-owner-1")
        self.assertEqual(launch.jobs, self.jobs)
        self.assertEqual(launch.armed, "registry")

    def test_without_canonical_registry_it_still_never_arms(self) -> None:
        self.canonical.stop()
        with mock.patch.object(rewake, "_canonical_jobs", return_value=None):
            self.assertIsNone(rewake.registry_launch(self.payload()))
        self.canonical.start()


class GateCarrierTest(unittest.TestCase):
    """SD-123 (8)(b) carrier 1. This file had zero references to `human-gate`
    before, which is exactly why the missing `now_ns` in `_gate_notices`'
    `reclaim` call shipped: nothing here ever executed that branch."""

    def test_supervision_wake_type_does_not_depend_on_rendered_words(self):
        from dispatch_session_sweep import is_human_gate_record
        for reason in ("workflow-completion-pending", "closure-blocked", "watch-deadline",
                       "receiver-unavailable", "terminal-evidence-conflict"):
            record = {"receipt": {"kind": "supervision", "reason": reason,
                                  "required_action": "inspect-recovery"}}
            notice = "A closure diagnostic whose wording may change."
            text = rewake.gate_wake_message(self._launch(), [notice],
                                             human_gate=is_human_gate_record(record))
            self.assertEqual(text, notice)
            self.assertNotIn("human-gate", text)
            self.assertNotIn("AskUserQuestion", text)
        gate = {"receipt": {"children": [{"required_action": "human-gate:frame-review"}]}}
        text = rewake.gate_wake_message(self._launch(), [notice, "actual gate"],
                                         human_gate=is_human_gate_record(gate))
        self.assertIn("question board", text)
        self.assertNotIn("AskUserQuestion", text)
        self.assertIn(notice, text)

    def setUp(self) -> None:
        CarrierOneClaimGateTest.setUp(self)
        self.state = self.root / "dispatch"
        self.state.mkdir()
        self.jobs = self.state / "jobs.log"
        os.environ["AGENT_DISPATCH_JOBS"] = str(self.jobs)
        os.environ["AGENT_PEER_LEDGER_ROOT"] = str(self.state)
        # `_gate_notices` finds the recipient through the owner row's `parent_sid`,
        # so an empty registry means it returns [] and exercises nothing.
        meta = ",".join([
            "attempt_schema_version=2", "dispatch_depth=1", "transport=headless",
            "execution_surface=registered-headless", "registered_worker=1",
            "worker_type=owner", "launch_claimed=1", "launch_started=1",
            "attempt_id=att-gate-owner", "parent_sid=session-gate",
            "parent_completion_delivery=claude-parent-runtime",
            "route_id=rt-gate", "route_node=frame", "harness=claude",
        ])
        stamp = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
        self.jobs.write_text(
            "\t".join([stamp, "open", "/repo", "/wt", "owner", meta])
            + "\n",
            encoding="utf-8",
        )

    def _gate_record(self, *, delivery_id="delivery-gate-0001", state=None):
        rewake._PROBE_DIRECTORY_MTIME.clear()
        rewake._PROBE_NEXT_DEADLINE_NS.clear()
        rewake._RECIPIENT_KEY_CACHE.clear()
        receipt = {
            "schema_version": 2, "state": "attention",
            "parent_attempt_id": "att-gate-owner", "job_registry": str(self.jobs),
            "delivery_classification": "attention",
            "children": [{
                "attempt_id": "att-gate-owner", "status": "open",
                "readiness": "human-gate", "reason": str(self.root / "frame-summary.json"),
                "required_action": "human-gate:frame-review", "harness": "claude",
                "delivery_classification": "attention",
            }],
        }
        rewake.pending_delivery.create(
            self.state,
            recipient_kind="claude-parent-runtime", recipient_key="session-gate",
            delivery_id=delivery_id, session_generation="unsupported",
            session_generation_supported="0", attempt_ids=["att-gate-owner"],
            parent_attempt_id="att-gate-owner", route_id="rt-gate",
            route_node="frame", receipt=receipt,
            receipt_digest=rewake.pending_delivery._canonical_receipt_digest(receipt),
            row_revisions={"att-gate-owner": "human-gate:frame-review"},
        )
        _gate_authority(self.jobs, "session-gate", delivery_id)
        if state in {"claimed", "sent-ambiguous"}:
            rewake.pending_delivery.claim(
                self.state, "session-gate", delivery_id,
                claim_owner="someone-else", lease_seconds=0.001,
            )
            if state == "sent-ambiguous":
                rewake.pending_delivery.mark_sent_ambiguous(
                    self.state, "session-gate", delivery_id,
                    claim_owner="someone-else",
                )
        return delivery_id

    def test_a_gate_record_is_recognised_as_one(self):
        record = json.loads(
            rewake.pending_delivery.record_path(
                self.state, "session-gate", self._gate_record()
            ).read_text(encoding="utf-8")
        )
        self.assertTrue(rewake.is_human_gate_record(record))

    def _launch(self):
        return rewake.Launch(
            attempt_id="att-gate-owner", jobs=self.jobs, session_id="session-gate",
        )

    def test_gate_notices_surfaces_an_open_gate(self):
        self._gate_record()
        notices = rewake._gate_notices(self._launch())
        self.assertEqual(len(notices), 1)
        self.assertIn("human-gate:frame-review", notices[0])

    def test_supervision_is_never_introduced_as_a_human_gate(self):
        notice = "Hearting supervision needs attention. reason=supervisor-exited required_action=inspect-recovery"
        with mock.patch.object(rewake, "_gate_notices", return_value=[notice]), \
                mock.patch.object(rewake, "emit_receipt", return_value=2) as emit, \
                mock.patch.object(rewake, "_ended", return_value=2):
            rewake._emit_with_gates_locked(self._launch(), None, "success", "Finished.", block=False)
        message = emit.call_args.args[1]
        self.assertIn(notice, message)
        self.assertNotIn("human gate", message)
        self.assertNotIn("your decision", message)

    def test_an_answer_awaiting_this_parent_is_started_by_the_wake_that_carries_it(self):
        # D1: the parent's wake schedules a start handoff; the existing start
        # checks remain authoritative and the notice does not claim launch.
        import dispatch_supervision as supervision
        kept = [{"id": "input-1", "digest": "d1", "text": "use the smaller batch"}]
        armed = []
        with mock.patch("dispatch_owner_input.blocked_owner_answers", return_value=kept), \
             mock.patch("dispatch_replacement._replacement_in_flight", return_value=False), \
             mock.patch("dispatch_replacement._route", return_value=(self.root / "route.json", {"route_id": "rt-gate"})), \
             mock.patch("capacity_auto_resume.arm", side_effect=lambda result, route_file, jobs, environ:
                        armed.append(environ) or {"state": "armed", "cause": "answer"}):
            supervision.materialize(self.jobs, {"att-gate-owner"}, reason=supervision.ANSWER_AWAITING_PARENT)
            rewake._RECIPIENT_KEY_CACHE.clear()
            notices = rewake._gate_notices(self._launch())
        self.assertEqual(len(notices), 1)
        self.assertIn("scheduled the route's start under the parent's identity", notices[0])
        self.assertIn("existing launch checks still decide whether a new owner starts", notices[0])
        self.assertIn("This is a handoff, not completion", notices[0])
        self.assertNotIn("started the route's continuation", notices[0])
        self.assertEqual([env["AGENT_DISPATCH_CALLER_HARNESS"] for env in armed], ["claude"])

    def test_gate_notices_survives_an_expired_claim(self):
        """The regression, executed rather than inspected. `reclaim` is
        keyword-only in `now_ns`; omitting it raised TypeError, which is not a
        `PendingDeliveryError`, so it escaped the surrounding except and took the
        whole hook down — the parent then got no completion receipt at all, not
        merely no gate. Reached when a sweep claimed the record first, or after
        `mark_sent_ambiguous`."""
        for state in ("claimed", "sent-ambiguous"):
            with self.subTest(state=state):
                self._gate_record(delivery_id=f"delivery-gate-{state[:4]}",
                                  state=state)
                time.sleep(0.01)  # let the 1 ms lease lapse
                notices = rewake._gate_notices(self._launch())
                self.assertTrue(notices, "the hook produced no notice")
                self.assertTrue(any("human-gate:frame-review" in n for n in notices))

    def test_a_live_claim_is_left_to_its_holder(self):
        """The other half of the same branch: an unexpired lease belongs to
        whoever holds it, so this carrier stays quiet rather than reclaiming."""
        delivery_id = self._gate_record(delivery_id="delivery-gate-live")
        rewake.pending_delivery.claim(
            self.state, "session-gate", delivery_id,
            claim_owner="the-sweep", lease_seconds=120.0,
        )
        self.assertEqual(rewake._gate_notices(self._launch()), [])
        record = json.loads(
            rewake.pending_delivery.record_path(
                self.state, "session-gate", delivery_id
            ).read_text(encoding="utf-8")
        )
        self.assertEqual(record["claim_owner"], "the-sweep")

    def test_reclaim_is_keyword_only_so_the_omission_was_a_type_error(self):
        """Why the omission was fatal rather than a refusal: the signature makes
        it a TypeError, and only `PendingDeliveryError` was being caught."""
        signature = inspect.signature(rewake.pending_delivery.reclaim)
        self.assertEqual(signature.parameters["now_ns"].kind,
                         inspect.Parameter.KEYWORD_ONLY)
        with self.assertRaises(TypeError):
            rewake.pending_delivery.reclaim(self.state, "session-gate", "delivery-x")

    # -- SD-129: the gate wakes the person while the owner is still alive ------

    def test_the_wait_ends_on_an_open_gate_for_this_attempt(self):
        self._gate_record()
        pending = subprocess.CompletedProcess([], 2, stdout="pending")
        with mock.patch.object(rewake.subprocess, "run", return_value=pending), \
                mock.patch.object(rewake.time, "sleep") as sleep:
            state, reason = rewake.wait_for_attempt(
                self._launch(), self.root / "ready.py",
                gate_probe=lambda: rewake._open_gate_pending(self._launch()),
            )
        self.assertEqual((state, reason), ("gate", "human-gate-open"))
        sleep.assert_not_called()

    def test_another_attempts_gate_does_not_end_this_wait(self):
        self._gate_record()
        other = rewake.Launch(attempt_id="att-other-owner", jobs=self.jobs,
                              session_id="session-gate")
        # The registry row is the gate owner's; `current_attempt_row` for the
        # other attempt finds no row, so the probe sees nothing.
        self.assertFalse(rewake._open_gate_pending(other))
        self.assertTrue(rewake._open_gate_pending(self._launch()))

    def test_a_record_already_taken_by_the_sweep_is_not_probed_open(self):
        delivery_id = self._gate_record()
        rewake.pending_delivery.claim(
            self.state, "session-gate", delivery_id,
            claim_owner="session-sweep:claude-parent-runtime:1:1", lease_seconds=120.0,
        )
        self.assertFalse(rewake._open_gate_pending(self._launch()))
        rewake.pending_delivery.ack(self.state, "session-gate", delivery_id,
                                    acked_by="session-sweep:x")
        self.assertFalse(rewake._open_gate_pending(self._launch()))
        self.assertEqual(rewake._gate_notices(self._launch(), attempt_only=True), [])

    def test_attempt_only_notices_skip_a_foreign_owners_gate(self):
        receipt = {
            "schema_version": 2, "state": "attention",
            "parent_attempt_id": "att-foreign", "job_registry": str(self.jobs),
            "delivery_classification": "attention",
            "children": [{
                "attempt_id": "att-foreign", "status": "open",
                "readiness": "human-gate", "reason": str(self.root / "foreign.json"),
                "required_action": "human-gate:frame-review", "harness": "claude",
                "delivery_classification": "attention",
            }],
        }
        rewake.pending_delivery.create(
            self.state, recipient_kind="claude-parent-runtime", recipient_key="session-gate",
            delivery_id="delivery-foreign-gate", session_generation="unsupported",
            session_generation_supported="0", attempt_ids=["att-foreign"],
            parent_attempt_id="att-foreign", route_id="rt-foreign", route_node="frame",
            receipt=receipt,
            receipt_digest=rewake.pending_delivery._canonical_receipt_digest(receipt),
            row_revisions={"att-foreign": "human-gate:frame-review"},
        )
        _gate_authority(self.jobs, "session-gate", "delivery-foreign-gate")
        self.assertEqual(rewake._gate_notices(self._launch(), attempt_only=True), [])
        # the terminal wake still folds every open gate for the recipient in
        self.assertEqual(len(rewake._gate_notices(self._launch())), 1)

    def test_the_probe_rescans_only_on_a_directory_write_or_an_expired_lease(self):
        """review round 2, N1 / N4: the mtime gate is exercised, not cleared."""
        delivery_id = self._gate_record()
        launch = self._launch()
        self.assertTrue(rewake._open_gate_pending(launch))          # first scan: pending
        with mock.patch.object(rewake, "_recipient_gate_records") as scan:
            self.assertFalse(rewake._open_gate_pending(launch))     # no write: no scan
            scan.assert_not_called()
        claimed = rewake.pending_delivery.claim(self.state, "session-gate", delivery_id,
                                                claim_owner="session-sweep:x:1:1",
                                                lease_seconds=120.0)
        self.assertFalse(rewake._open_gate_pending(launch))         # write: scanned, lease live
        # no directory write since, but the lease seen at the last scan expired;
        # the clock is stepped past the deadline, not slept past a short lease
        # that a stalled claim fsync can outlive before the scan above runs
        with mock.patch.object(rewake.time, "monotonic_ns",
                               return_value=claimed["claim_deadline_ns"] + 1):
            self.assertTrue(rewake._open_gate_pending(launch))
        # the registry was read once for the whole sequence
        with mock.patch.object(rewake, "current_attempt_row") as row:
            rewake._open_gate_pending(launch)
            row.assert_not_called()

    def test_a_gate_claimed_before_a_reboot_is_due_at_once(self):
        delivery_id = self._gate_record()
        launch = self._launch()
        with mock.patch.object(rewake.pending_delivery.time, "monotonic_ns",
                               return_value=time.monotonic_ns() + 80 * 3600 * 10**9):
            rewake.pending_delivery.claim(self.state, "session-gate", delivery_id,
                                          claim_owner="session-sweep:x:1:1", lease_seconds=120.0)
        self.assertTrue(rewake._open_gate_pending(launch))
        self.assertEqual(rewake._gate_due_attempt([launch], {}), launch.attempt_id)

    def test_repeated_claim_failure_still_wakes_once_when_delivery_recovers(self):
        delivery_id = self._gate_record()
        for _ in range(10):
            rewake.pending_delivery.claim(self.state, "session-gate", delivery_id,
                                          claim_owner="x", lease_seconds=0.001)
            rewake.pending_delivery.reclaim(self.state, "session-gate", delivery_id,
                                            now_ns=time.monotonic_ns() + 10**12)
        rewake._PROBE_DIRECTORY_MTIME.clear()
        payload = {
            "hook_event_name": "PostToolUse", "tool_name": "Bash",
            "session_id": "session-gate",
            "tool_input": {"command": "python3 utilities/dispatch-owner.py --start --slug owner"},
            "tool_response": {"stdout": "\n".join((
                "check=ok", "status=start", "dispatch_depth=1", "worker_type=owner",
                "parent_completion_delivery=claude-parent-runtime",
                "parent_session_id=session-gate", f"job_registry={self.jobs}",
                "attempt_id=att-gate-owner", "registered=1", "started=1")), "stderr": ""},
        }
        (self.root / "utilities").mkdir()
        (self.root / "utilities" / "dispatch-attempt-ready.py").write_text("", encoding="utf-8")
        pending = subprocess.CompletedProcess([], 2, stdout="pending")
        clock = {"t": 0.0}

        def monotonic():
            clock["t"] += 1.0
            return clock["t"]

        with mock.patch.object(rewake.subprocess, "run", return_value=pending) as run, \
                mock.patch.object(rewake, "agent_home", return_value=self.root), \
                mock.patch.object(rewake.time, "monotonic", side_effect=monotonic), \
                mock.patch.object(rewake.time, "sleep") as sleep, \
                mock.patch.dict(os.environ, {"AGENT_CLAUDE_REWAKE_INTERVAL_SECONDS": "1",
                                             "AGENT_CLAUDE_REWAKE_MAX_SECONDS": "6"}), \
                mock.patch.object(sys, "stdin", io.StringIO(json.dumps(payload))), \
                mock.patch.object(sys, "stdout", io.StringIO()), \
                mock.patch.object(sys, "stderr", io.StringIO()) as stderr:
            code = rewake.main()
        self.assertEqual(code, 2)
        self.assertIn("owner=waiting-or-parked", stderr.getvalue())
        self.assertLessEqual(run.call_count, 1)

    def test_probe_recovers_expired_claims_without_an_eight_attempt_dead_end(self):
        delivery_id = self._gate_record()
        for _ in range(10):
            rewake.pending_delivery.claim(self.state, "session-gate", delivery_id,
                                          claim_owner="x", lease_seconds=0.001)
            rewake.pending_delivery.reclaim(self.state, "session-gate", delivery_id,
                                            now_ns=time.monotonic_ns() + 10**12)
        record = rewake.pending_delivery.read(self.state, "session-gate", delivery_id)
        self.assertEqual(record["attempts"], 10)
        rewake._PROBE_DIRECTORY_MTIME.clear()
        self.assertTrue(rewake._open_gate_pending(self._launch()))

    def test_an_unannounced_probe_sleeps_and_the_wait_stays_bounded(self):
        """review round 1, B3: when the probe fires but nothing can be announced the
        loop sleeps one interval, and the overall deadline is the caller's."""
        self._gate_record()
        payload = {
            "hook_event_name": "PostToolUse", "tool_name": "Bash",
            "session_id": "session-gate",
            "tool_input": {"command": "python3 utilities/dispatch-owner.py --start --slug owner"},
            "tool_response": {"stdout": "\n".join((
                "check=ok", "status=start", "dispatch_depth=1", "worker_type=owner",
                "parent_completion_delivery=claude-parent-runtime",
                "parent_session_id=session-gate", f"job_registry={self.jobs}",
                "attempt_id=att-gate-owner", "registered=1", "started=1")), "stderr": ""},
        }
        (self.root / "utilities").mkdir()
        (self.root / "utilities" / "dispatch-attempt-ready.py").write_text("", encoding="utf-8")
        pending = subprocess.CompletedProcess([], 2, stdout="pending")
        clock = {"t": 0.0}

        def monotonic():
            clock["t"] += 1.0
            return clock["t"]

        with mock.patch.object(rewake.subprocess, "run", return_value=pending) as run, \
                mock.patch.object(rewake, "_open_gate_pending", return_value=True), \
                mock.patch.object(rewake, "_gate_notices", return_value=[]), \
                mock.patch.object(rewake, "agent_home", return_value=self.root), \
                mock.patch.object(rewake.time, "monotonic", side_effect=monotonic), \
                mock.patch.object(rewake.time, "sleep") as sleep, \
                mock.patch.dict(os.environ, {"AGENT_CLAUDE_REWAKE_INTERVAL_SECONDS": "1",
                                             "AGENT_CLAUDE_REWAKE_MAX_SECONDS": "6"}), \
                mock.patch.object(sys, "stdin", io.StringIO(json.dumps(payload))), \
                mock.patch.object(sys, "stdout", io.StringIO()), \
                mock.patch.object(sys, "stderr", io.StringIO()):
            code = rewake.main()
        self.assertEqual(code, 0)              # timeout: a non-terminal bridge state
        # one sleep per empty announce; the last probe hits the deadline and
        # returns timeout without sleeping
        self.assertEqual(sleep.call_count, run.call_count - 1)
        self.assertLessEqual(run.call_count, 8)              # bounded by the deadline

    def test_main_wakes_once_on_the_gate_and_leaves_the_record_for_the_sweep(self):
        delivery_id = self._gate_record()
        payload = {
            "hook_event_name": "PostToolUse", "tool_name": "Bash",
            "session_id": "session-gate",
            "tool_input": {"command": "python3 utilities/dispatch-owner.py --start --slug owner"},
            "tool_response": {"stdout": "\n".join((
                "check=ok", "status=start", "dispatch_depth=1", "worker_type=owner",
                "parent_completion_delivery=claude-parent-runtime",
                "parent_session_id=session-gate", f"job_registry={self.jobs}",
                "attempt_id=att-gate-owner", "registered=1", "started=1")), "stderr": ""},
        }
        pending = subprocess.CompletedProcess([], 2, stdout="pending")
        stdout, stderr = io.StringIO(), io.StringIO()
        (self.root / "utilities").mkdir()
        (self.root / "utilities" / "dispatch-attempt-ready.py").write_text("", encoding="utf-8")
        with mock.patch.object(rewake.subprocess, "run", return_value=pending), \
                mock.patch.object(rewake, "agent_home", return_value=self.root), \
                mock.patch.object(rewake.time, "sleep"), \
                mock.patch.object(sys, "stdin", io.StringIO(json.dumps(payload))), \
                mock.patch.object(sys, "stdout", stdout), mock.patch.object(sys, "stderr", stderr):
            code = rewake.main()
        self.assertEqual(code, 2)
        text = stderr.getvalue()
        self.assertIn("human gate awaiting your decision", text)
        self.assertIn("owner=waiting-or-parked", text)
        self.assertIn("or has paused at the gate", text)
        self.assertIn("human-gate:frame-review", text)
        self.assertIn("await-release", text)
        self.assertIn("question board", text)
        self.assertNotIn("AskUserQuestion", text)
        self.assertNotIn("harvest --jobs", text)
        # review round 1, M6: the in-wait wake is speculative, so the record is
        # left `sent-ambiguous` -- the next-prompt sweep can still deliver it if
        # this wake was lost, and the release retires it either way.
        record = rewake.pending_delivery.read(self.state, "session-gate", delivery_id)
        self.assertEqual(record["state"], "sent-ambiguous")
        self.assertTrue(record["claim_owner"].startswith("claude-async-rewake-gate:"))
        rewake._PROBE_DIRECTORY_MTIME.clear()
        self.assertFalse(rewake._open_gate_pending(self._launch()))   # lease still live
        # the spent wake is on the ledger: no Bash call re-arms while this
        # gate record is open, and the first one after it closes does
        ledger = json.loads(rewake.arm_path(self.jobs, "att-gate-owner").read_text(encoding="utf-8"))
        self.assertEqual((ledger["state"], ledger["gate_delivery_id"]), ("gate-wake-sent", delivery_id))
        # the terminal wake still acks
        from dispatch_session_sweep import sweep_deliver
        records, _n = sweep_deliver(self.state, "claude-parent-runtime", "session-gate",
                                    now_ns=time.monotonic_ns() + 10**12)
        self.assertEqual([r["delivery_id"] for r in records], [delivery_id])

    def test_a_probe_raced_by_the_sweep_resumes_waiting_for_the_terminal(self):
        delivery_id = self._gate_record()
        payload = {
            "hook_event_name": "PostToolUse", "tool_name": "Bash",
            "session_id": "session-gate",
            "tool_input": {"command": "python3 utilities/dispatch-owner.py --start --slug owner"},
            "tool_response": {"stdout": "\n".join((
                "check=ok", "status=start", "dispatch_depth=1", "worker_type=owner",
                "parent_completion_delivery=claude-parent-runtime",
                "parent_session_id=session-gate", f"job_registry={self.jobs}",
                "attempt_id=att-gate-owner", "registered=1", "started=1")), "stderr": ""},
        }
        (self.root / "utilities").mkdir()
        (self.root / "utilities" / "dispatch-attempt-ready.py").write_text("", encoding="utf-8")
        pending = subprocess.CompletedProcess([], 2, stdout="pending")
        ready = subprocess.CompletedProcess([], 0, stdout="ready")

        def sweep_takes_it():
            rewake.pending_delivery.claim(self.state, "session-gate", delivery_id,
                                          claim_owner="session-sweep:x:1:1",
                                          lease_seconds=120.0)
            rewake.pending_delivery.ack(self.state, "session-gate", delivery_id,
                                        acked_by="session-sweep:x")
            return True

        with mock.patch.object(rewake.subprocess, "run", side_effect=[pending, ready]) as run, \
                mock.patch.object(rewake, "_open_gate_pending", side_effect=[sweep_takes_it(), False]), \
                mock.patch.object(rewake, "_owner_status", return_value="done"), \
                mock.patch.object(rewake, "agent_home", return_value=self.root), \
                mock.patch.object(rewake.time, "sleep"), \
                mock.patch.object(sys, "stdin", io.StringIO(json.dumps(payload))), \
                mock.patch.object(sys, "stdout", io.StringIO()), \
                mock.patch.object(sys, "stderr", io.StringIO()) as stderr:
            code = rewake.main()
        # the wait resumed to the terminal receipt: two readiness probes, and
        # the notice on stderr is the ordinary attempt receipt, not a gate wake
        self.assertNotIn("owner=waiting-or-parked", stderr.getvalue())
        self.assertIn("attempt_id=att-gate-owner", stderr.getvalue())
        self.assertIn(code, (0, 2))
        self.assertEqual(run.call_count, 2)


    def test_a_non_gate_record_is_left_to_the_ordinary_path(self):
        receipt = {
            "schema_version": 2, "state": "success",
            "parent_attempt_id": "att-gate-owner", "job_registry": str(self.jobs),
            "delivery_classification": "success",
            "children": [{
                "attempt_id": "att-gate-owner", "status": "done",
                "readiness": "ready", "reason": "terminal-complete",
                "required_action": "advance-completed", "harness": "claude",
                "delivery_classification": "success",
            }],
        }
        rewake.pending_delivery.create(
            self.state, recipient_kind="claude-parent-runtime",
            recipient_key="session-gate", delivery_id="delivery-ordinary-1",
            session_generation="unsupported", session_generation_supported="0",
            attempt_ids=["att-gate-owner"], parent_attempt_id="att-gate-owner",
            route_id="rt-gate", route_node="report", receipt=receipt,
            receipt_digest=rewake.pending_delivery._canonical_receipt_digest(receipt),
            row_revisions={"att-gate-owner": "rev"},
        )
        record = json.loads(
            rewake.pending_delivery.record_path(
                self.state, "session-gate", "delivery-ordinary-1"
            ).read_text(encoding="utf-8")
        )
        self.assertFalse(rewake.is_human_gate_record(record))


def _resource_notice(state_root, jobs, *, session, key, lineage="attempt-parent", attempt="att-gate-owner",
                     subject="experiment attention (1/1)"):
    """The notice `resource_progress` stores for a supervising session (the runner wake is not started)."""
    import session_notice
    binding = {"kind": lineage, "harness": "claude", "session_id": session}
    if lineage != "provenance":
        binding["attempt_id"] = attempt
    with mock.patch.object(session_notice, "_retain"):
        return session_notice.notify("claude", session, key=key, subject=subject, text="loss is NaN",
                                     jobs=jobs, lineage=binding)


class ResourceNoticeWakeTest(unittest.TestCase):
    """A resting Claude supervisor is woken, while its owner is waited on, by an experiment's
    attention or failure (BC-AMI-CHILD-FAIL-NO-WAKE-1111, observation 2)."""

    _launch = GateCarrierTest._launch

    def setUp(self):
        GateCarrierTest.setUp(self)
        for table in (rewake._PROBE_DIRECTORY_MTIME, rewake._PROBE_NEXT_DEADLINE_NS, rewake._RECIPIENT_KEY_CACHE):
            table.clear()

    def notice(self, key="experiment:run-1:attention:id:0123:1:claude:session-gate", **kw):
        return _resource_notice(self.state, self.jobs, session="session-gate", key=key, **kw)

    def other_owner(self, attempt="att-gate-owner-b"):
        row = self.jobs.read_text().strip().split("\t")
        row[5] = row[5].replace("attempt_id=att-gate-owner", f"attempt_id={attempt}")
        self.jobs.write_text(self.jobs.read_text() + "\t".join(row) + "\n")
        return rewake.Launch(attempt_id=attempt, jobs=self.jobs, session_id="session-gate")

    def test_capacity_last_notice_wakes_once_without_running_owner_header(self):
        import session_notice
        with mock.patch.object(session_notice, "_retain"):
            session_notice.notify("claude", "session-gate", key="capacity-resume:rt:3",
                subject="capacity resume: report live process", text="Report this to the user now and end this turn.",
                required_action="report-to-user", jobs=self.jobs,
                lineage={"kind": "attempt-parent", "harness": "claude", "session_id": "session-gate",
                         "attempt_id": "att-gate-owner"})
        payload = {"hook_event_name": "PostToolUse", "tool_name": "Bash", "session_id": "session-gate",
                   "tool_input": {"command": "python3 utilities/dispatch-owner.py --start --slug owner"},
                   "tool_response": {"stdout": "\n".join(("check=ok", "status=start", "dispatch_depth=1",
                       "worker_type=owner", "parent_completion_delivery=claude-parent-runtime",
                       "parent_session_id=session-gate", f"job_registry={self.jobs}",
                       "attempt_id=att-gate-owner", "registered=1", "started=1")), "stderr": ""}}
        (self.root / "utilities").mkdir()
        (self.root / "utilities" / "dispatch-attempt-ready.py").write_text("")
        stderr = io.StringIO()
        clock = iter(range(1000))
        with mock.patch.object(rewake.subprocess, "run", return_value=subprocess.CompletedProcess([], 2, stdout="pending")), \
             mock.patch.object(rewake, "agent_home", return_value=self.root), \
             mock.patch.object(rewake.time, "sleep"), mock.patch.object(rewake.time, "monotonic", side_effect=lambda: next(clock)), \
             mock.patch.dict(os.environ, {"AGENT_CLAUDE_REWAKE_INTERVAL_SECONDS": "1", "AGENT_CLAUDE_REWAKE_MAX_SECONDS": "6"}), \
             mock.patch.object(sys, "stdin", io.StringIO(json.dumps(payload))), \
             mock.patch.object(sys, "stdout", io.StringIO()), mock.patch.object(sys, "stderr", stderr):
            self.assertEqual(rewake.main(), 2)
        self.assertIn("Report this to the user", stderr.getvalue())
        self.assertNotIn("still running", stderr.getvalue())
        self.assertEqual(rewake._gate_notices(self._launch(), attempt_only=True), [])

    def test_the_hook_and_the_notice_use_the_same_recipient_directory(self):
        record = self.notice()
        launch = self._launch()
        self.assertEqual(rewake._recipient_key(launch), "session-gate")
        directory = rewake.pending_delivery.record_directory(launch.jobs.resolve(strict=False).parent,
                                                              rewake._recipient_key(launch))
        self.assertTrue((directory / (record["delivery_id"] + ".json")).is_file())

    def test_an_attention_notice_for_this_owner_is_announced_once_and_touches_no_owner_row(self):
        record = self.notice()
        rows_before = self.jobs.read_bytes()
        self.assertTrue(rewake._open_gate_pending(self._launch()))
        claims = []
        notices = rewake._gate_notices(self._launch(), attempt_only=True, supervision_claims=claims)
        self.assertEqual(len(notices), 1)
        self.assertIn("loss is NaN", notices[0])
        self.assertEqual(rewake.pending_delivery.read(self.state, "session-gate", record["delivery_id"])["state"],
                         "sent-ambiguous")
        self.assertEqual([c[2] for c in claims], [record["delivery_id"]])
        self.assertEqual(rewake._gate_notices(self._launch(), attempt_only=True), [])
        self.assertEqual(self.jobs.read_bytes(), rows_before)
        text = rewake.gate_wake_message(self._launch(), notices, human_gate=False, resource_notice=True)
        self.assertIn("not the owner's completion", text)
        self.assertIn("loss is NaN", text)

    def test_only_what_needs_a_decision_wakes(self):
        import session_notice
        self.notice("experiment:run-2:checkpoint:id:1:claude:session-gate", subject="experiment checkpoint (1/1)")
        self.notice("experiment:run-3:final:id:1:claude:session-gate", subject="experiment final (1/1)")
        with mock.patch.object(session_notice, "_run_state", return_value={"status": "succeeded"}):
            self.assertFalse(rewake._open_gate_pending(self._launch()))
            self.assertEqual(rewake._gate_notices(self._launch(), attempt_only=True), [])
        rewake._PROBE_DIRECTORY_MTIME.clear()
        with mock.patch.object(session_notice, "_run_state", return_value={"status": "failed"}):
            self.assertTrue(rewake._open_gate_pending(self._launch()))

    def test_a_notice_whose_lineage_does_not_check_out_is_not_this_hooks_to_wake(self):
        record = self.notice()
        path = rewake.pending_delivery.record_path(self.state, "session-gate", record["delivery_id"])
        value = json.loads(path.read_text())
        value["lineage"] = []
        path.write_text(json.dumps(value))
        self.assertFalse(rewake._open_gate_pending(self._launch()))
        self.assertEqual(rewake._gate_notices(self._launch(), attempt_only=True), [])

    def test_parallel_owners_wake_for_their_own_notice_and_a_shared_one_exactly_once(self):
        other = self.other_owner()
        self.notice()  # attempt-parent of att-gate-owner
        self.assertFalse(rewake._open_gate_pending(other))
        self.assertEqual(rewake._gate_notices(other, attempt_only=True), [])
        self.assertEqual(len(rewake._gate_notices(self._launch(), attempt_only=True)), 1)
        self.notice("experiment:run-9:attention:id:abcd:1:claude:session-gate", lineage="provenance")
        woken = [len(rewake._gate_notices(launch, attempt_only=True)) for launch in (other, self._launch())]
        self.assertEqual(sorted(woken), [0, 1])

    def test_a_notice_another_carrier_holds_live_is_left_alone(self):
        record = self.notice()
        rewake.pending_delivery.claim(self.state, "session-gate", record["delivery_id"],
                                      claim_owner="courier", lease_seconds=600)
        rewake._PROBE_DIRECTORY_MTIME.clear()
        self.assertFalse(rewake._open_gate_pending(self._launch()))
        self.assertEqual(rewake._gate_notices(self._launch(), attempt_only=True), [])

    def _wake_and_ack(self, record):
        """One hook look: whether it wakes, and the notice acknowledged as the sweep would."""
        rewake._PROBE_DIRECTORY_MTIME.clear()
        woke = rewake._open_gate_pending(self._launch())
        announced = rewake._gate_notices(self._launch(), attempt_only=True)
        if announced:
            rewake.pending_delivery.ack(self.state, "session-gate", record["delivery_id"],
                                        acked_by="session-sweep:fixture")
        return woke, len(announced)

    def test_the_same_attention_reposted_at_a_checkpoint_does_not_wake_again(self):
        """RV-PR1602 finding 1 (direct keys): the first attention wakes once; the same digest
        at the 2h checkpoint waits for the next input; a changed attention wakes again."""
        first = self.notice("experiment:run-1:attention:id:0123:1:claude:session-gate")
        self.assertEqual(self._wake_and_ack(first), (True, 1))
        repost = self.notice("experiment:run-1:attention-checkpoint:id:7200:0123:1:claude:session-gate")
        self.assertEqual(self._wake_and_ack(repost), (False, 0))
        # Not lost: it stays pending for the recipient's next input.
        self.assertEqual(rewake.pending_delivery.read(self.state, "session-gate", repost["delivery_id"])["state"],
                         "pending")
        changed = self.notice("experiment:run-1:attention:id:4567:1:claude:session-gate")
        self.assertEqual(self._wake_and_ack(changed), (True, 1))

    def test_an_unchanged_attention_from_the_producer_wakes_once_across_a_checkpoint(self):
        """RV-PR1602 finding 1 (real producer): epoch 1's NaN, unchanged, observed at 100s and
        again at the 7201s checkpoint wakes the resting session once; a new NaN wakes again."""
        import resource_progress as progress
        import session_notice
        original_notify = session_notice.notify
        output = self.root / "training"
        (output / "logs").mkdir(parents=True)
        epochs = output / "logs" / "epochs.jsonl"
        epochs.write_text('{"epoch":1,"split":"valid","losses":{"L_se":NaN}}\n')
        artifact = self.root / "artifacts"
        artifact.mkdir(exist_ok=True)
        run = {"run_id": "run-1", "status": "running", "started_at": 1, "artifact_root": str(artifact),
               "route_id": "rt-gate", "node": "full-run", "jobs": str(self.jobs)}
        notices = []

        def notify(harness, session_id, **kw):
            with mock.patch.object(session_notice, "notify", original_notify):
                record = self.notice(kw["key"], subject=kw["subject"])
            woke, announced = self._wake_and_ack(record)
            notices.append({"key": kw["key"], "wake": woke, "announced": announced})
            return {"state": "acked"}

        with mock.patch.object(progress, "_observation_state_path", return_value=self.root / "observation.json"), \
             mock.patch.object(progress, "_notice_targets", return_value=[("claude", "session-gate")]), \
             mock.patch("session_notice.notify", side_effect=notify):
            due = [progress.observe_experiment(run, self.root / "runs.json", now,
                                               root=str(output), row_key="ident", started_at=1
                                               )["observation"]["checkpoint_due"] for now in (100, 7201)]
            self.assertTrue(due[1])
            self.assertEqual([n["wake"] for n in notices], [True, False], notices)
            self.assertTrue(notices[0]["key"].startswith("experiment:run-1:attention:"))
            self.assertTrue(notices[1]["key"].startswith("experiment:run-1:attention-checkpoint:"))
            # A new NaN (epoch 2) at the next (12h) checkpoint is a changed attention: it wakes.
            epochs.write_text(epochs.read_text() + '{"epoch":2,"split":"valid","losses":{"L_se":NaN}}\n')
            changed = progress.observe_experiment(run, self.root / "runs.json", 7201 + progress.CHECKPOINT_INTERVAL,
                                                  root=str(output), row_key="ident", started_at=1)
            self.assertTrue(changed["observation"]["checkpoint_due"])
        self.assertEqual([n["wake"] for n in notices], [True, False, True], notices)
        self.assertTrue(notices[2]["key"].startswith("experiment:run-1:attention:"))

    def _eta_notices(self, planned, total, sequence):
        """The real producer over step progress only (an ETA attention, no metric); one
        hook look per notice it sends, acknowledged as the next prompt's sweep would."""
        import resource_progress as progress
        import session_notice
        original_notify = session_notice.notify
        output = self.root / "training"
        output.mkdir()
        artifact = self.root / "artifacts"
        artifact.mkdir(exist_ok=True)
        run = {"run_id": "run-1", "status": "running", "started_at": 1, "artifact_root": str(artifact),
               "route_id": "rt-gate", "node": "full-run", "jobs": str(self.jobs)}
        notices, predicted = [], []

        def notify(harness, session_id, **kw):
            with mock.patch.object(session_notice, "notify", original_notify):
                record = self.notice(kw["key"], subject=kw["subject"])
            woke, announced = self._wake_and_ack(record)
            notices.append({"key": kw["key"], "wake": woke, "announced": announced})
            return {"state": "acked"}

        with mock.patch.object(progress, "_observation_state_path", return_value=self.root / "observation.json"), \
             mock.patch.object(progress, "_notice_targets", return_value=[("claude", "session-gate")]), \
             mock.patch("session_notice.notify", side_effect=notify):
            for now, completed in sequence:
                result = progress.observe_experiment(
                    run, self.root / "runs.json", now, root=str(output), row_key="ident", started_at=1,
                    planned_seconds=planned,
                    progress={"completed": completed, "total": total, "unit": "step", "updated_at": now})
                predicted.append(result["observation"]["predicted_total_seconds"])
        return notices, predicted

    def test_an_eta_attention_that_grew_several_fold_wakes_again_at_a_checkpoint(self):
        """RV-PR1602-R2 finding 1: the predicted total grew from ~1.0M to ~4.0M seconds; that
        is a changed attention even at the 7201s checkpoint, so it wakes instead of reposting."""
        notices, predicted = self._eta_notices(100000, 10000, [(6700, 0), (6800, 1), (7201, 2)])
        self.assertEqual([round(value) if value else value for value in predicted], [None, 1006699, 4016398])
        self.assertEqual([n["wake"] for n in notices], [True, True], notices)
        self.assertTrue(all(n["key"].startswith("experiment:run-1:attention:") for n in notices), notices)

    def test_an_eta_attention_that_cleared_and_came_back_wakes_again(self):
        """RV-PR1602-R2 finding 1: ETA over plan, then back within plan, then over plan again
        is a new episode of the attention, not the first one still standing."""
        notices, predicted = self._eta_notices(1000, 1000, [(100, 0), (200, 1), (300, 900), (400, 901)])
        self.assertLess(predicted[2], 1000)
        attention = [n for n in notices if n["key"].startswith("experiment:run-1:attention:")]
        self.assertEqual([n["wake"] for n in attention], [True, True], notices)
        # The plain 250s checkpoint in between (no attention then) does not wake.
        self.assertEqual(sum(n["wake"] for n in notices), 2, notices)

    def test_the_same_eta_attention_wobbling_does_not_wake_again(self):
        """The same attention whose prediction only wobbles (under the rule's own 1.5x step,
        or around its 1.5x-plan boundary without coming back within plan) does not wake again;
        at a checkpoint it is reposted for the next input."""
        notices, predicted = self._eta_notices(
            100000, 10000, [(6700, 0), (6800, 1), (6940, 2), (7201, 4)])
        self.assertLess(max(predicted[1:]), 1.5 * predicted[1])
        self.assertEqual([n["wake"] for n in notices], [True, False], notices)
        self.assertTrue(notices[1]["key"].startswith("experiment:run-1:attention-checkpoint:"), notices)

    def test_an_eta_attention_wobbling_at_its_boundary_does_not_wake_again(self):
        notices, predicted = self._eta_notices(
            1000, 1000, [(901, 450), (1001, 500), (1101, 600), (1201, 702), (1301, 800)])
        # Over 1.5x plan, just under it (not back within plan), and over it again.
        self.assertGreaterEqual(predicted[1], 1500)
        self.assertTrue(1000 < predicted[3] < 1500, predicted)
        self.assertGreaterEqual(predicted[4], 1500)
        # The plain 100s checkpoint (no attention yet) does not wake; the attention wakes once.
        self.assertEqual([n["wake"] for n in notices], [False, True], notices)
        self.assertTrue(notices[0]["key"].startswith("experiment:run-1:checkpoint:"), notices)


class SupervisionWakeRearmTest(unittest.TestCase):
    """An attention wake must hand its notice to the immediate prompt sweep,
    so that turn can arm a second carrier for the same owner's success."""

    ANCESTRY = CarrierOneClaimGateTest.ANCESTRY
    payload = CarrierOneClaimGateTest.payload

    def setUp(self):
        CarrierOneClaimGateTest.setUp(self)
        CarrierOneClaimGateTest._open_row(self)
        self.jobs.write_text(self.jobs.read_text().replace(
            "parent_attempt_id=att-owner-parent,", ""), encoding="utf-8")
        rewake._RECIPIENT_KEY_CACHE.clear()
        rewake._PROBE_DIRECTORY_MTIME.clear()
        rewake._PROBE_NEXT_DEADLINE_NS.clear()
        from dispatch_supervision import materialize
        self.notice = materialize(self.jobs, {"att-owner-1"}, reason="join-deadline")[0]

    def _run(self, wait_state, payload=None):
        stdout, stderr = io.StringIO(), io.StringIO()
        with mock.patch.object(rewake.sys, "stdin", io.StringIO(json.dumps(payload or self.payload()))), \
             mock.patch.object(rewake.sys, "stdout", stdout), \
             mock.patch.object(rewake.sys, "stderr", stderr), \
             mock.patch.object(rewake, "runtime_ancestry_binding", return_value=self.ANCESTRY), \
             mock.patch.object(rewake, "wait_for_attempt",
                               side_effect=wait_state if callable(wait_state) else None,
                               return_value=(wait_state, "test-readiness")):
            code = rewake.main()
        return code, stderr.getvalue()

    def _parent_call(self):
        payload = self.payload()
        payload["tool_input"] = {"command": "git status"}
        payload["tool_response"] = {"stdout": "", "stderr": ""}
        return payload

    def _dead_holder(self):
        path = rewake.arm_path(self.jobs, "att-owner-1")
        record = json.loads(path.read_text())
        record["holder"] = DEAD_HOLDER
        path.write_text(json.dumps(record), encoding="utf-8")

    def _complete_owner(self):
        namespace = DEAD_HOLDER[2]
        drained = (
            f",failure_class=pass,pid=4194304,pid_start=1,pgid=4194304,"
            f"pid_ns={namespace},pid_observer_ns={namespace},pid_scope=namespace-local,"
            "launch_lifecycle=detached,launch_outcome=governed-process-group-drained,"
            "group_reap_pgid=4194304,group_reap_proof=pgid-empty-v1,"
            f"attempt_descendant_proof=attempt-tagged-empty-v1,attempt_descendant_observer_ns={namespace}"
        )
        self.jobs.write_text(self.jobs.read_text().rstrip() + drained + "\n", encoding="utf-8")
        self.assertTrue(D.close_attempt_row(self.jobs, "att-owner-1", "completed-supervisor"))
        path = JOIN.materialize_pending_delivery(self.jobs, self.jobs.read_text().splitlines()[0].split("\t"))
        self.assertIsNotNone(path)
        return path

    def test_attention_sweep_rearm_success_without_waiting_for_a_lease(self):
        from dispatch_session_sweep import sweep_deliver, ack_delivered
        code, text = self._run("gate")
        self.assertEqual(code, 2)
        self.assertIn("Hearting supervision needs attention", text)
        self.assertNotIn("human gate", text)
        self._dead_holder()  # the first async hook process exited
        records, _ = sweep_deliver(self.root, "claude-parent-runtime", "session-1")
        self.assertEqual([r["delivery_id"] for r in records], [self.notice["delivery_id"]])
        self.assertEqual(ack_delivered(self.root, "session-1", records, acked_by="parent-prompt"), 1)
        # The ordinary Bash call in that awakened turn arms again while open.
        launch, claim = rewake.registry_launch(self._parent_call())
        self.assertEqual((launch.armed, claim.arms), ("registry-rearm", 2))
        self.assertFalse(rewake._open_gate_pending(launch))
        self._dead_holder()
        completion = self._complete_owner()
        code, text = self._run("ready", self._parent_call())
        self.assertEqual(code, 2)
        self.assertIn("state=success", text)
        self.assertIn("advance-completed", text)
        self.assertEqual(json.loads(completion.read_text())["state"], "sent-ambiguous")
        self.assertEqual(rewake._read_arm(claim.path)["state"], "ended")
        self.assertEqual(rewake.registry_launch(self._parent_call()).reason, "ended")

    def test_native_supervision_receipt_settles_delivery_but_not_open_owner(self):
        import dispatch_recipient_receipt as recipient_receipt
        code, text = self._run("gate")
        self.assertEqual(code, 2)
        record = rewake.pending_delivery.read(
            self.root, "session-1", self.notice["delivery_id"])
        self.assertEqual(record["receipt"]["kind"], "supervision")
        evidence = recipient_receipt.claude_feedback_evidence([{
            "type": "user", "sessionId": "session-1", "summary": "Stop hook feedback",
            "message": {"content": text},
        }, {"type": "assistant", "sessionId": "session-1", "message": {"id": "msg-1", "content": [
            {"type": "text", "text": "Read."}]}}], "session-1")
        settled = recipient_receipt.settle_native_receipt(
            self.root, "session-1", "claude", "session-1", record, evidence,
            acked_by="native-receipt:claude:session-1")
        self.assertTrue(settled["received"])
        self.assertTrue(settled["settled"])
        self.assertEqual(rewake.pending_delivery.read(
            self.root, "session-1", self.notice["delivery_id"])["state"], "acked")
        from dispatch_session_sweep import sweep_deliver
        self.assertEqual(sweep_deliver(
            self.root, "claude-parent-runtime", "session-1")[0], [])
        duty, = [item for item in rewake.peer_obligations.ObligationStore(self.root).list()
                 if item["intent"]["identity"].get("attempt_id") == "att-owner-1"]
        self.assertEqual(duty["state"], "pending")
        owner = JOIN.current_attempt_row(self.jobs, "att-owner-1")
        self.assertEqual(owner.status, "open")
        self.assertEqual(json.loads(rewake.arm_path(
            self.jobs, "att-owner-1").read_text())["state"], "gate-wake-sent")

        self._dead_holder()
        launch, claim = rewake.registry_launch(self._parent_call())
        self.assertEqual(launch.armed, "registry-rearm")
        self.assertEqual(claim.arms, 2)
        self.assertEqual(JOIN.current_attempt_row(self.jobs, "att-owner-1").status, "open")
        self._dead_holder()
        completion = self._complete_owner()
        self.assertNotEqual(completion.stem, self.notice["delivery_id"])
        code, completion_text = self._run("ready", self._parent_call())
        self.assertEqual(code, 2)
        self.assertIn("state=success", completion_text)
        completion_record = rewake.pending_delivery.read(
            self.root, "session-1", completion.stem)
        self.assertEqual(completion_record["state"], "sent-ambiguous")
        self.assertIn(recipient_receipt.receipt_marker(completion_record, "session-1"),
                      completion_text)

    def test_supervision_ack_write_failure_keeps_watch_until_native_retry(self):
        import dispatch_recipient_receipt as recipient_receipt
        code, text = self._run("gate")
        self.assertEqual(code, 2)
        did = self.notice["delivery_id"]
        record = rewake.pending_delivery.read(self.root, "session-1", did)
        evidence = recipient_receipt.claude_feedback_evidence([{
            "type": "user", "sessionId": "session-1", "summary": "Stop hook feedback",
            "message": {"content": text},
        }, {"type": "assistant", "sessionId": "session-1", "message": {"id": "msg-1", "content": [
            {"type": "text", "text": "Read."}]}}], "session-1")
        with mock.patch.object(rewake.pending_delivery, "ack_received",
                               side_effect=OSError("simulated receipt write failure")):
            first = recipient_receipt.settle_native_receipt(
                self.root, "session-1", "claude", "session-1", record, evidence,
                acked_by="native-receipt:claude:session-1")
        self.assertTrue(first["received"])
        self.assertFalse(first["settled"])
        self.assertEqual(rewake.pending_delivery.read(self.root, "session-1", did)["state"],
                         "pending")
        self.assertEqual(JOIN.current_attempt_row(self.jobs, "att-owner-1").status, "open")
        duty, = [item for item in rewake.peer_obligations.ObligationStore(self.root).list()
                 if item["intent"]["identity"].get("attempt_id") == "att-owner-1"]
        self.assertEqual(duty["state"], "pending")
        self._dead_holder()
        self.assertEqual(rewake.registry_launch(self._parent_call()).reason, "gate-open")

        retry = recipient_receipt.settle_native_receipt(
            self.root, "session-1", "claude", "session-1", record, evidence,
            acked_by="native-receipt:claude:session-1")
        self.assertTrue(retry["received"])
        self.assertTrue(retry["settled"])
        self.assertEqual(rewake.pending_delivery.read(self.root, "session-1", did)["state"],
                         "acked")
        from dispatch_session_sweep import sweep_deliver
        self.assertEqual(sweep_deliver(
            self.root, "claude-parent-runtime", "session-1")[0], [])
        self.assertEqual(JOIN.current_attempt_row(self.jobs, "att-owner-1").status, "open")
        duty, = [item for item in rewake.peer_obligations.ObligationStore(self.root).list()
                 if item["intent"]["identity"].get("attempt_id") == "att-owner-1"]
        self.assertEqual(duty["state"], "pending")

        self._dead_holder()
        launch, claim = rewake.registry_launch(self._parent_call())
        self.assertEqual(launch.armed, "registry-rearm")
        self.assertEqual(claim.arms, 2)
        self._dead_holder()
        completion = self._complete_owner()
        self.assertNotEqual(completion.stem, did)
        code, completion_text = self._run("ready", self._parent_call())
        self.assertEqual(code, 2)
        self.assertIn("state=success", completion_text)
        completion_record = rewake.pending_delivery.read(
            self.root, "session-1", completion.stem)
        self.assertEqual(completion_record["state"], "sent-ambiguous")
        self.assertIn(recipient_receipt.receipt_marker(completion_record, "session-1"),
                      completion_text)

    def test_lost_wake_is_not_acked_and_successor_claim_is_preserved(self):
        pending = rewake.pending_delivery
        delivery_id = self.notice["delivery_id"]

        def other_carrier_claims(*args, **kwargs):
            pending.reclaim(self.root, "session-1", delivery_id, now_ns=time.monotonic_ns() + 10**12)
            pending.claim(self.root, "session-1", delivery_id, claim_owner="successor", lease_seconds=120)
            return 2

        with mock.patch.object(rewake, "emit_receipt", side_effect=other_carrier_claims):
            self.assertEqual(self._run("gate")[0], 2)
        record = pending.read(self.root, "session-1", delivery_id)
        self.assertEqual((record["state"], record["claim_owner"]), ("claimed", "successor"))
        self.assertIsNone(record["acked_by"])

    def test_emit_failure_keeps_the_notice_recoverable(self):
        with mock.patch.object(rewake, "emit_receipt", side_effect=RuntimeError("emit failed")):
            with self.assertRaisesRegex(RuntimeError, "emit failed"):
                self._run("gate")
        record = rewake.pending_delivery.read(self.root, "session-1", self.notice["delivery_id"])
        self.assertEqual(record["state"], "sent-ambiguous")
        self.assertIsNone(record["acked_by"])

    def test_handoff_io_failure_preserves_the_native_wake_and_retryable_notice(self):
        with mock.patch.object(rewake.pending_delivery, "release_claim", side_effect=OSError("disk error")):
            self.assertEqual(self._run("gate")[0], 2)
        record = rewake.pending_delivery.read(self.root, "session-1", self.notice["delivery_id"])
        self.assertEqual(record["state"], "sent-ambiguous")
        self.assertIsNone(record["acked_by"])

    def _wake_and_sweep(self):
        from dispatch_session_sweep import sweep_deliver, ack_delivered
        self.assertEqual(self._run("gate")[0], 2)
        self._dead_holder()
        records, _ = sweep_deliver(self.root, "claude-parent-runtime", "session-1")
        self.assertEqual(ack_delivered(self.root, "session-1", records, acked_by="parent-prompt"), 1)

    def test_stop_keeps_watching_after_an_attention_turn_with_no_bash(self):
        self._wake_and_sweep()
        completion = []

        def finish_during_wait(*args, **kwargs):
            arm = rewake._read_arm(rewake.arm_path(self.jobs, "att-owner-1"))
            self.assertEqual((arm["arms"], arm["state"]), (2, "waiting"))
            completion.append(self._complete_owner())
            return "ready", "terminal-quiescent"

        stop = {"hook_event_name": "Stop", "session_id": "session-1", "stop_hook_active": True}
        code, text = self._run(finish_during_wait, stop)
        self.assertEqual(code, 2)
        self.assertIn("state=success", text)
        self.assertEqual(json.loads(completion[0].read_text())["state"], "sent-ambiguous")
        self.assertEqual(rewake.registry_launch(stop).reason, "ended")

    def test_stop_delivers_a_completion_that_preceded_the_turn_end(self):
        self._wake_and_sweep()
        completion = self._complete_owner()
        stop = {"hook_event_name": "Stop", "session_id": "session-1"}
        self.assertEqual(self._run("ready", stop)[0], 2)
        self.assertEqual(json.loads(completion.read_text())["state"], "sent-ambiguous")

    def test_stop_first_arms_a_fresh_unwatched_row_never_a_foreign_or_live_arm(self):
        # A launch registered after its own Bash call returned (a start the TUI
        # moved to the background) has no arm yet: the turn end arms it.
        stop = {"hook_event_name": "Stop", "session_id": "session-1"}
        launch, claim = rewake.registry_launch(stop)
        self.assertEqual((launch.attempt_id, launch.armed, claim.arms),
                         ("att-owner-1", "registry", 1))
        self.assertEqual(rewake.registry_launch(stop).reason, "held-live")
        self._dead_holder()
        self.assertIsNone(rewake.registry_launch({**stop, "session_id": "foreign"}))
        self.assertEqual(rewake._read_arm(claim.path)["arms"], 1)
        self.assertIsNone(rewake.registry_launch({**stop, "hook_event_name": "SubagentStop"}))

    def test_claude_stop_and_session_start_register_the_same_async_completion_carrier(self):
        settings = json.loads((ROOT / "adapters/claude/settings.json").read_text())
        by_event = {}
        for event in ("PostToolUse", "Stop", "SessionStart"):
            by_event[event] = [hook for entry in settings["hooks"][event]
                               for hook in entry["hooks"]
                               if "dispatch-owner-rewake.py" in hook.get("command", "")]
        for event in ("Stop", "SessionStart"):
            self.assertEqual(len(by_event[event]), 1)
            self.assertEqual(by_event[event], by_event["PostToolUse"])
            self.assertTrue(by_event[event][0]["asyncRewake"])



class ResourceNoticeRearmTest(unittest.TestCase):
    """The wake a resource notice causes hands the notice to the prompt sweep, so that turn
    re-arms the same owner and its own completion still wakes the session (observation 2, R5)."""

    ANCESTRY = CarrierOneClaimGateTest.ANCESTRY
    payload = CarrierOneClaimGateTest.payload
    _run = SupervisionWakeRearmTest._run
    _parent_call = SupervisionWakeRearmTest._parent_call
    _dead_holder = SupervisionWakeRearmTest._dead_holder
    _complete_owner = SupervisionWakeRearmTest._complete_owner

    def setUp(self):
        CarrierOneClaimGateTest.setUp(self)
        CarrierOneClaimGateTest._open_row(self)
        self.jobs.write_text(self.jobs.read_text().replace("parent_attempt_id=att-owner-parent,", ""), encoding="utf-8")
        for table in (rewake._RECIPIENT_KEY_CACHE, rewake._PROBE_DIRECTORY_MTIME, rewake._PROBE_NEXT_DEADLINE_NS):
            table.clear()
        self.notice = _resource_notice(self.root, self.jobs, session="session-1", attempt="att-owner-1",
                                       key="experiment:run-1:attention:id:0123:1:claude:session-1")

    def test_a_notice_wake_then_the_owners_own_completion_wake(self):
        from dispatch_session_sweep import sweep_deliver, ack_delivered
        code, text = self._run("gate")
        self.assertEqual(code, 2)
        self.assertIn("not the owner's completion", text)
        self.assertIn("loss is NaN", text)
        self._dead_holder()  # the first async hook process exited with its wake
        records, _ = sweep_deliver(self.root, "claude-parent-runtime", "session-1")
        self.assertEqual([r["delivery_id"] for r in records], [self.notice["delivery_id"]])
        self.assertEqual(ack_delivered(self.root, "session-1", records, acked_by="parent-prompt"), 1)
        # The ordinary Bash call in that awakened turn arms the same owner again.
        launch, claim = rewake.registry_launch(self._parent_call())
        self.assertEqual((launch.attempt_id, claim.arms), ("att-owner-1", 2))
        self.assertFalse(rewake._open_gate_pending(launch))
        self._dead_holder()
        completion = self._complete_owner()
        code, text = self._run("ready", self._parent_call())
        self.assertEqual(code, 2)
        self.assertIn("state=success", text)
        self.assertEqual(json.loads(completion.read_text())["state"], "sent-ambiguous")

class GateCloseRearmTest(GateCarrierTest):
    """SD-129 without command parsing: the wake spent on a gate is re-armed by
    the first same-session Bash call after that gate record closes -- the
    release retires it (`retire_gate_delivery`), or the next-prompt sweep
    acks it -- whichever command that call happens to be. The release command
    itself is such a call, so "the release is the second arming event" still
    holds; a release from another pane, and SD-OPEN-48's refused-as-already-
    released case (record already closed), are covered by the same rule."""

    def setUp(self) -> None:
        super().setUp()
        self.environment = mock.patch.dict(os.environ, {"AGENT_DISPATCH_JOBS": str(self.jobs)}, clear=False)
        self.environment.start()
        self.addCleanup(self.environment.stop)

    def spend_wake_on(self, delivery_id) -> rewake.ArmClaim:
        claim = rewake.claim_arm(self.jobs, "att-gate-owner", "session-gate", fresh=True)
        assert isinstance(claim, rewake.ArmClaim)
        self.assertTrue(rewake.settle_arm(claim, "gate-wake-sent", gate_delivery_id=delivery_id))
        path = rewake.arm_path(self.jobs, "att-gate-owner")  # that hook process has exited
        record = json.loads(path.read_text(encoding="utf-8"))
        record["holder"] = DEAD_HOLDER
        path.write_text(json.dumps(record), encoding="utf-8")
        return claim

    def call(self, command="python3 utilities/workflow-supervisor.py release --route r.json --gate frame-review --decision proceed",
             session="session-gate"):
        return {"hook_event_name": "PostToolUse", "tool_name": "Bash", "session_id": session,
                "tool_input": {"command": command}, "tool_response": {"stdout": "", "stderr": ""}}

    def test_no_call_rearms_while_the_announced_gate_is_open(self):
        delivery_id = self._gate_record(state="sent-ambiguous")
        self.spend_wake_on(delivery_id)
        for command in ("cat shards/frame/interview.md", "git status",
                        self.call()["tool_input"]["command"]):
            with self.subTest(command=command):
                self.assertNotIsInstance(rewake.registry_launch(self.call(command)), tuple)

    def test_stop_rearms_only_after_the_human_gate_record_closes(self):
        delivery_id = self._gate_record(state="sent-ambiguous")
        self.spend_wake_on(delivery_id)
        stop = {"hook_event_name": "Stop", "session_id": "session-gate"}
        self.assertEqual(rewake.registry_launch(stop).reason, "gate-open")
        rewake.pending_delivery.ack(self.state, "session-gate", delivery_id, acked_by="gate-release")
        launch, claim = rewake.registry_launch(stop)
        self.assertEqual((launch.attempt_id, claim.arms), ("att-gate-owner", 2))

    def test_the_first_call_after_the_gate_closes_rearms_the_owner(self):
        delivery_id = self._gate_record(state="sent-ambiguous")
        self.spend_wake_on(delivery_id)
        # what `retire_gate_delivery` (release) or the prompt sweep does
        rewake.pending_delivery.ack(self.state, "session-gate", delivery_id, acked_by="gate-release")
        resolved = rewake.registry_launch(self.call())
        assert resolved is not None
        launch, claim = resolved
        self.assertEqual((launch.attempt_id, launch.armed, claim.arms), ("att-gate-owner", "registry-rearm", 2))
        self.assertNotIsInstance(rewake.registry_launch(self.call("ls")), tuple)  # one waiter again

    def test_an_owner_that_finished_right_after_the_release_is_still_rearmed(self):
        # Top review M1: the release closed the gate, and the owner ran to
        # `done` before this Bash call's hook ran; the spent claim is still
        # owed its wake, so the done row is a candidate and the wait ends at
        # once with the terminal receipt.
        import dispatch_contract as D
        delivery_id = self._gate_record(state="sent-ambiguous")
        self.spend_wake_on(delivery_id)
        rewake.pending_delivery.ack(self.state, "session-gate", delivery_id, acked_by="gate-release")
        text = self.jobs.read_text(encoding="utf-8").replace(
            "attempt_schema_version=2,", "attempt_schema_version=2,fallback_hop=same-harness-headless,")
        self.jobs.write_text(text, encoding="utf-8")
        self.assertTrue(D.close_attempt_row(self.jobs, "att-gate-owner", "completed-marker"))
        resolved = rewake.registry_launch(self.call())
        assert isinstance(resolved, tuple), resolved
        launch, claim = resolved
        self.assertEqual((launch.attempt_id, launch.armed, claim.arms), ("att-gate-owner", "registry-rearm", 2))
        # a done row with no claim of this session's is never a new candidate
        self.jobs.write_text(self.jobs.read_text(encoding="utf-8").replace("att-gate-owner", "att-other-done"), encoding="utf-8")
        self.assertIsNone(rewake.registry_launch(self.call()))

    def test_the_chain_end_rearms_what_the_cleared_arming_session_left_after_two_clears(self):
        # Registered parent A (`session-gate`) -> B -> C by same-seat /clear. B armed the wake and spent it on
        # a gate record stored under A's key (the owner row's recipient key); B no longer answers for the owner.
        delivery_id = self._gate_record(state="sent-ambiguous")
        claim = rewake.claim_arm(self.jobs, "att-gate-owner", "session-B", fresh=True)
        assert isinstance(claim, rewake.ArmClaim)
        self.assertTrue(rewake.settle_arm(claim, "gate-wake-sent", gate_delivery_id=delivery_id))
        path = rewake.arm_path(self.jobs, "att-gate-owner")
        record = json.loads(path.read_text(encoding="utf-8"))
        record.update(holder=DEAD_HOLDER, arms=2)
        path.write_text(json.dumps(record), encoding="utf-8")
        resolver = lambda meta, jobs=None, **kw: "session-C" if meta.get("parent_sid") == "session-gate" else meta.get("parent_sid")
        lineage = (mock.patch.object(rewake.seat_handover, "effective_parent", side_effect=resolver),
                   mock.patch.object(rewake.seat_handover, "owns",
                                     side_effect=lambda meta, session, jobs=None, **kw:
                                     meta.get("parent_sid") == session or resolver(meta, jobs) == session))
        with lineage[0], lineage[1]:
            existing = rewake._read_arm(path)
            # Safety unchanged: while the gate record under A's key is open, nobody re-arms.
            self.assertEqual(rewake._reclaim_refusal(existing, self.jobs, "session-C"), "gate-open")
            rewake.pending_delivery.ack(self.state, "session-gate", delivery_id, acked_by="gate-release")
            self.assertIsNone(rewake._reclaim_refusal(existing, self.jobs, "session-C"))
            self.assertEqual(rewake._reclaim_refusal(existing, self.jobs, "session-B"), "foreign-session")
            self.assertEqual([a for a, _age in rewake._session_owner_rows(self.jobs, "session-C")], ["att-gate-owner"])
            self.assertEqual(rewake._session_owner_rows(self.jobs, "session-B"), [])
            taken = rewake.claim_arm(self.jobs, "att-gate-owner", "session-C", fresh=False)
            self.assertIsInstance(taken, rewake.ArmClaim)
            self.assertEqual((taken.session_id, taken.arms), ("session-C", 3))

    def test_a_missing_or_unnamed_gate_record_counts_as_open(self):
        # Review R1 B2: only a record that was read and is closed re-arms; an
        # unnamed or *missing* record is no closing evidence. The holder is
        # marked dead so this branch, not liveness, is what refuses.
        for delivery_id in (None, "delivery-never-written"):
            with self.subTest(delivery_id=delivery_id):
                self.spend_wake_on(delivery_id)
                refusal = rewake.claim_arm(self.jobs, "att-gate-owner", "session-gate", fresh=False)
                self.assertEqual((refusal.reason, refusal.watched), ("gate-open", True))
                self.assertNotIsInstance(rewake.registry_launch(self.call()), tuple)
                rewake.arm_path(self.jobs, "att-gate-owner").unlink()

    def test_a_foreign_sessions_call_never_rearms_this_owner(self):
        delivery_id = self._gate_record(state="sent-ambiguous")
        self.spend_wake_on(delivery_id)
        rewake.pending_delivery.ack(self.state, "session-gate", delivery_id, acked_by="gate-release")
        self.assertNotIsInstance(rewake.registry_launch(self.call(session="someone-else")), tuple)

    def test_a_registered_but_never_started_owner_never_arms(self):
        """review round 1, M2: the row the fence leaves behind (registered, refused
        at start) must not arm a six-hour wait on nothing."""
        lines = self.jobs.read_text(encoding="utf-8").replace("launch_started=1", "launch_started=0")
        self.jobs.write_text(lines, encoding="utf-8")
        self.assertNotIsInstance(rewake.registry_launch(self.call()), tuple)

    def test_main_rearms_through_the_release_call_and_waits_to_the_terminal(self):
        delivery_id = self._gate_record(state="sent-ambiguous")
        self.spend_wake_on(delivery_id)
        rewake.pending_delivery.ack(self.state, "session-gate", delivery_id, acked_by="gate-release")
        ready = subprocess.CompletedProcess([], 0, stdout="ready")
        (self.root / "utilities").mkdir()
        (self.root / "utilities" / "dispatch-attempt-ready.py").write_text("", encoding="utf-8")
        with mock.patch.object(rewake.subprocess, "run", return_value=ready), \
                mock.patch.object(rewake, "_owner_status", return_value="done"), \
                mock.patch.object(rewake, "agent_home", return_value=self.root), \
                mock.patch.object(sys, "stdin", io.StringIO(json.dumps(self.call()))), \
                mock.patch.object(sys, "stdout", io.StringIO()), \
                mock.patch.object(sys, "stderr", io.StringIO()) as stderr:
            rewake.main()
        self.assertIn("attempt_id=att-gate-owner", stderr.getvalue())
        self.assertIn("armed=registry-rearm", stderr.getvalue())
        ledger = json.loads(rewake.arm_path(self.jobs, "att-gate-owner").read_text(encoding="utf-8"))
        self.assertEqual(ledger["state"], "ended")


class Depth1WorkerTypeProjectionTest(unittest.TestCase):
    def test_only_owner_frame_review_are_depth1(self):
        for worker_type in ("owner", "frame", "review"):
            self.assertTrue(rewake._worker_type_is_depth1(worker_type))
        for worker_type in ("stage", "dev/backend", ""):
            self.assertFalse(rewake._worker_type_is_depth1(worker_type))
        self.assertTrue(rewake._worker_type_is_depth1({"review", "other"}))
        self.assertFalse(rewake._worker_type_is_depth1({"stage", "other"}))

    def test_depth1_projection_is_not_duplicated_in_adapters(self):
        for adapter in ("claude", "codex", "opencode"):
            source = (ROOT / "adapters" / adapter / "bin" / "dispatch-headless.py").read_text(encoding="utf-8")
            self.assertNotIn("def _worker_type_is_depth1", source)
            self.assertNotIn("DEPTH1_WORKER_TYPES", source)

    def test_stdout_review_worker_uses_the_same_depth_one_gate(self):
        payload = {
            "hook_event_name": "PostToolUse", "tool_name": "Bash",
            "session_id": "session-1",
            "tool_input": {"command": "python3 utilities/dispatch-headless.py --start"},
            "tool_response": {"stdout": "\n".join((
                "check=ok", "status=start", "dispatch_depth=1",
                "worker_type=review", "parent_completion_delivery=claude-parent-runtime",
                "registered=1", "started=1", "attempt_id=att-review",
                "parent_session_id=session-1", "job_registry=/tmp/jobs.log",
            ))},
        }
        with mock.patch.object(rewake, "_trusted_jobs", return_value=Path("/tmp/jobs.log")), \
                mock.patch.object(rewake, "_validated_jobs", return_value=Path("/tmp/jobs.log")):
            launch = rewake.parse_launch(payload)
        self.assertIsNotNone(launch)
        self.assertEqual(launch.attempt_id, "att-review")


class FrameWorkerTypeArmingTest(unittest.TestCase):
    """W2 (frame-bootstrap-layer, 2026-09-10): a depth-1 `frame` worker must
    arm the same wait a depth-1 `owner` worker does, through both arming
    paths, via the shared `DEPTH1_WORKER_TYPES` constant and the shared
    `_worker_type_is_depth1` comparison helper both paths call."""

    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.jobs = self.root / "jobs.log"
        environment = mock.patch.dict(os.environ, {"AGENT_DISPATCH_JOBS": str(self.jobs)}, clear=False)
        environment.start()
        self.addCleanup(environment.stop)

    @staticmethod
    def row(*, attempt_id="att-frame-1", status="open", parent_sid="session-1",
             worker_type="frame", age_seconds=0.0, **overrides):
        stamp = (datetime.now(timezone.utc) - timedelta(seconds=age_seconds)).isoformat().replace("+00:00", "Z")
        metadata = {"capability": "autopilot-code", "dispatch_depth": "1", "worker_type": worker_type,
                    "parent_sid": parent_sid, "parent_completion_delivery": "claude-parent-runtime",
                    "launch_claimed": "1", "launch_started": "1", "attempt_id": attempt_id}
        metadata.update(overrides)
        pipe = ",".join(f"{k}={v}" for k, v in metadata.items())
        return "\t".join([stamp, status, "/repo", "/repo", "slug", pipe]) + "\n"

    def stdout_payload(self, *, worker_type="frame", attempt_id="att-frame-1", session_id="session-1"):
        output = "\n".join((
            "check=ok", "status=start", "dispatch_depth=1", f"worker_type={worker_type}",
            "parent_completion_delivery=claude-parent-runtime",
            f"parent_session_id={session_id}", f"job_registry={self.jobs}",
            f"attempt_id={attempt_id}", "registered=1", "started=1",
        ))
        return {
            "hook_event_name": "PostToolUse", "tool_name": "Bash", "session_id": session_id,
            "tool_input": {"command": "python3 utilities/dispatch-owner.py --start --worker-type frame"},
            "tool_response": {"stdout": output, "stderr": ""},
        }

    def test_frame_stdout_start_receipt_arms_through_parse_launch(self) -> None:
        # Item 1 of W2's required tests: the real stdout fast path (parse_launch,
        # the module's *only* entry to the "worker_type=frame" stdout receipt)
        # recognizes and arms a frame launch exactly as it does an owner one.
        self.jobs.write_text(self.row(), encoding="utf-8")
        launch = rewake.parse_launch(self.stdout_payload())
        self.assertIsNotNone(launch)
        assert launch is not None
        self.assertEqual((launch.attempt_id, launch.armed), ("att-frame-1", "stdout"))

    def test_frame_registry_row_arms_through_registry_launch(self) -> None:
        # Item 2: a filtered stdout (no worker_type/status fields survive) still
        # arms from the registry row alone, through the real registry-path
        # function `registry_launch` -> `_session_owner_rows`.
        self.jobs.write_text(self.row(), encoding="utf-8")
        filtered = self.stdout_payload()
        filtered["tool_response"]["stdout"] = "check=ok"
        resolved = rewake.registry_launch(filtered)
        self.assertIsInstance(resolved, tuple)
        launch, claim = resolved
        self.assertEqual((launch.attempt_id, launch.armed), ("att-frame-1", "registry"))
        self.assertEqual(claim.attempt_id, "att-frame-1")

    def test_registry_consumer_uses_membership_not_equality_against_the_shared_set(self) -> None:
        # Item 3: the structural regression test. If `worker_type` were ever
        # folded back into `REGISTRY_DEPTH1_START`'s equality dict (comparing
        # a scalar with `!=` against `DEPTH1_WORKER_TYPES`, a set), a real
        # frame row could never match -- `metadata.get(key) != value` is true
        # for every string against a frozenset -- and `_session_owner_rows`
        # would silently return nothing for every frame launch. This exercises
        # the literal consumer function directly.
        self.jobs.write_text(self.row(worker_type="frame"), encoding="utf-8")
        rows = rewake._session_owner_rows(self.jobs, "session-1")
        self.assertEqual([attempt_id for attempt_id, _age in rows], ["att-frame-1"])
        # The vocabulary itself must be a real collection checked by
        # membership, and worker_type must not sit inside the equality dict.
        self.assertIsInstance(rewake.DEPTH1_WORKER_TYPES, frozenset)
        self.assertEqual(rewake.DEPTH1_WORKER_TYPES, frozenset({"owner", "frame", "review"}))
        self.assertNotIn("worker_type", rewake.REGISTRY_DEPTH1_START)

    def test_owner_worker_type_still_arms_unchanged(self) -> None:
        # The pre-existing vocabulary member must keep working after the widening.
        self.jobs.write_text(self.row(worker_type="owner", attempt_id="att-owner-frame-sibling"), encoding="utf-8")
        rows = rewake._session_owner_rows(self.jobs, "session-1")
        self.assertEqual([attempt_id for attempt_id, _age in rows], ["att-owner-frame-sibling"])

    def test_a_worker_type_outside_the_vocabulary_still_never_arms(self) -> None:
        for worker_type in ("stage", "support"):
            with self.subTest(worker_type=worker_type):
                self.jobs.write_text(self.row(worker_type=worker_type), encoding="utf-8")
                self.assertEqual(rewake._session_owner_rows(self.jobs, "session-1"), [])
                stdout_launch = rewake.parse_launch(self.stdout_payload(worker_type=worker_type))
                self.assertIsNone(stdout_launch)


    def test_a_support_leg_of_a_unit_route_arms_but_a_route_free_support_row_does_not(self) -> None:
        # G1: `general/explore` is a support unit; the one leg of its route wakes the session like a review leg.
        self.jobs.write_text(self.row(worker_type="support", route_id="rt-0123456789abcdef", route_node="unit",
                                      attempt_id="att-lookup-1"), encoding="utf-8")
        rows = rewake._session_owner_rows(self.jobs, "session-1")
        self.assertEqual([attempt_id for attempt_id, _age in rows], ["att-lookup-1"])
        self.jobs.write_text(self.row(worker_type="support", attempt_id="att-tidy-1"), encoding="utf-8")
        self.assertEqual(rewake._session_owner_rows(self.jobs, "session-1"), [])
        self.jobs.write_text(self.row(worker_type="support", route_id="rt-0123456789abcdef", attempt_id="att-no-node"),
                             encoding="utf-8")
        self.assertEqual(rewake._session_owner_rows(self.jobs, "session-1"), [])


class SeatHandoverRewakeTest(unittest.TestCase):
    """After a /clear the same pane's successor takes over an owner's wake; the old hook goes quiet."""

    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.jobs = Path(self.temporary.name) / "jobs.log"
        self.jobs.write_text(DispatchOwnerRewakeTest.row(attempt_schema_version="2"), encoding="utf-8")   # parent_sid=session-1 (the old window)
        environment = mock.patch.dict(os.environ, {"AGENT_DISPATCH_JOBS": str(self.jobs)}, clear=False)
        environment.start()
        self.addCleanup(environment.stop)

    def test_real_fork_descendant_registry_row_arms_but_unbound_ancestor_cannot(self):
        import session_tidy as tidy
        root = Path(self.temporary.name)
        with mock.patch.dict(os.environ, {"HOME": str(root / "home"), "XDG_STATE_HOME": str(root / "state"),
                "HARNESS_STATE_ROOT": str(root / "harness"), "AGENT_HOME": str(ROOT)}):
            seat = tidy.Seat("pane", "rewake-fork")
            for origin, target in (("P", "A"), ("A", "B"), ("B", "C"), ("A", "D")):
                tidy._append_ledger_entry(seat, dict(event="succession", source="tidy-clear", harness="claude",
                    sid=target, ts=1, **{"from": origin}))
            self.jobs.write_text("".join(DispatchOwnerRewakeTest.row(attempt_id="att-fork-" + sid, parent_sid=sid,
                parent_harness="claude", route_id="rt-fork-" + sid, route_hash="sha256:fork", route_node="execute")
                for sid in ("P", "A", "B", "C")))
            found = {attempt for attempt, _age in rewake._session_owner_rows(self.jobs, "C")}
            self.assertEqual(found, {"att-fork-B", "att-fork-C"})
            for sid in ("P", "A", "B", "C"):
                launch = rewake.Launch(attempt_id="att-fork-" + sid, jobs=self.jobs, session_id="C", armed="registry")
                age = rewake.receipt_row_age(launch)
                if sid in ("P", "A"):
                    self.assertIsNone(age)
                    self.assertFalse(rewake.arm_path(self.jobs, launch.attempt_id).exists())
                else:
                    self.assertIsNotNone(age)
                    claim = rewake.claim_arm(self.jobs, launch.attempt_id, "C", fresh=True)
                    self.assertIsInstance(claim, rewake.ArmClaim)
                    self.assertTrue(rewake._holds_arm(claim))

    def handed_to(self, successor):
        resolver = lambda meta, jobs=None: successor if meta.get("parent_sid") == "session-1" else meta.get("parent_sid")
        @contextlib.contextmanager
        def answers():
            def result(question, **kwargs):
                meta = kwargs.get("metadata") or {}
                current = resolver(meta)
                return rewake.seat_handover.RecipientResolution(current, "claude", "confirmed",
                    meta.get("parent_sid", ""), "claude")
            with mock.patch.object(rewake.seat_handover, "effective_parent", side_effect=resolver), \
                 mock.patch.object(rewake.seat_handover, "resolve_recipient", side_effect=result):
                yield
        return (answers(), mock.patch.object(rewake.seat_handover, "owns",
            side_effect=lambda meta, session, jobs=None, **kw: meta.get("parent_sid") == session or resolver(meta, jobs) == session))

    def test_one_scan_reads_the_handover_snapshots_once_however_many_rows(self) -> None:
        # 2026-10-28: `owns` without a shared read context re-read every
        # snapshot and seat ledger per row, ~40s per Bash call on a live registry.
        self.jobs.write_text("".join(
            DispatchOwnerRewakeTest.row(attempt_id=f"att-owner-{n}", status="done" if n % 2 else "open",
                                        route_id=f"rt-{n}", route_hash="digest")
            for n in range(1, 21)), encoding="utf-8")
        tidy = rewake.seat_handover._st()
        with mock.patch.dict(os.environ, {"XDG_STATE_HOME": str(self.jobs.parent / "state")}):
            tidy._append_ledger_entry(tidy.Seat("pane", "scan-fixture"),
                                     dict(event="start", harness="claude", sid="session-1"))
            ledgers = sorted((tidy.state_root() / "sessions").glob("*.jsonl"))
            rewake.seat_handover._LINEAGE_GRAPH_CACHE.clear()
            with mock.patch.object(tidy, "read_bytes", wraps=tidy.read_bytes) as reads, \
                    mock.patch.object(rewake.seat_handover, "_readable_lineage_signature",
                                      wraps=rewake.seat_handover._readable_lineage_signature) as scans, \
                    mock.patch.object(rewake.seat_handover, "_lineage_signature",
                                      wraps=rewake.seat_handover._lineage_signature) as walks:
                # The scan itself, in this process: a forked child's reads are not counted here.
                rows = rewake._session_owner_states(self.jobs, "session-1", rewake.RECEIPT_ROW_STATUSES)
            self.jobs.write_text("".join(
                DispatchOwnerRewakeTest.row(attempt_id=f"att-owner-{n}", status="done" if n % 2 else "open",
                                            route_id=f"rt-{n}", route_hash="digest")
                for n in (1, 2)), encoding="utf-8")
            rewake.seat_handover._LINEAGE_GRAPH_CACHE.clear()
            with mock.patch.object(rewake.seat_handover, "_lineage_signature",
                                   wraps=rewake.seat_handover._lineage_signature) as two_row_walks:
                rewake._session_owner_states(self.jobs, "session-1", rewake.RECEIPT_ROW_STATUSES)
        self.assertEqual(len(rows), 20)
        self.assertEqual(scans.call_count, 1)
        self.assertEqual([call.args[0] for call in reads.call_args_list], ledgers,
                         "one scan reads each current logical/physical ledger once")
        # 2026-11-03: the graph was built once, but every row's `owns` still listed and
        # stat'ed the whole sessions directory again (~8s of CPU per Bash call on a
        # 1,600-row registry). The directory walks must not grow with the row count.
        self.assertEqual(walks.call_count, two_row_walks.call_count,
                         "one scan walks the sessions directory a fixed number of times")

    def test_the_successor_arms_the_row_the_old_window_launched_and_a_stranger_does_not(self) -> None:
        self.assertEqual(rewake._session_owner_rows(self.jobs, "session-2"), [])
        effective, owns = self.handed_to("session-2")
        with effective, owns:
            self.assertEqual([a for a, _ in rewake._session_owner_rows(self.jobs, "session-2")], ["att-owner-1"])
            self.assertEqual(rewake._session_owner_rows(self.jobs, "session-9"), [])
            self.assertEqual([a for a, _ in rewake._session_owner_rows(self.jobs, "session-1")], ["att-owner-1"])

    def test_the_successor_takes_the_wait_over_even_while_the_old_hook_is_alive(self) -> None:
        old = rewake.claim_arm(self.jobs, "att-owner-1", "session-1", fresh=True)
        assert isinstance(old, rewake.ArmClaim)            # this very process stands in for the old hook: alive
        self.assertEqual(rewake.claim_arm(self.jobs, "att-owner-1", "session-2", fresh=True).reason, "foreign-session")
        effective, owns = self.handed_to("session-2")
        with effective, owns:
            self.assertTrue(rewake._holds_arm(old))
            new = rewake.claim_arm(self.jobs, "att-owner-1", "session-2", fresh=True)
            self.assertIsInstance(new, rewake.ArmClaim)
            self.assertEqual((new.session_id, new.arms), ("session-2", 2))
            held = json.loads(rewake.arm_path(self.jobs, "att-owner-1").read_text(encoding="utf-8"))
            self.assertEqual(held["session_id"], "session-2")
            # The old hook no longer holds the claim, so it must not speak into the new conversation.
            # (Same process here: only the session differs.)
            self.assertFalse(rewake._holds_arm(old))

    def test_the_old_hook_is_quiet_once_the_attempt_belongs_to_another_session(self) -> None:
        launch = rewake.Launch(attempt_id="att-owner-1", jobs=self.jobs, session_id="session-1", armed="registry")
        self.assertFalse(rewake._handed_away(launch))
        effective, owns = self.handed_to("session-2")
        with effective, owns:
            self.assertTrue(rewake._handed_away(launch))
            self.assertFalse(rewake._handed_away(replace_session(launch, "session-2")))

    def test_the_wake_still_belongs_to_the_registered_session_without_a_handover(self) -> None:
        claim = rewake.claim_arm(self.jobs, "att-owner-1", "session-1", fresh=True)
        assert isinstance(claim, rewake.ArmClaim)
        launch = rewake.Launch(attempt_id="att-owner-1", jobs=self.jobs, session_id="session-1", armed="registry")
        self.assertTrue(rewake._holds_arm(claim))
        self.assertFalse(rewake._handed_away(launch))


class BatchWakeCarrierTest(unittest.TestCase):
    """A ready sibling success batch wakes the parent once through this carrier;
    a held batch wakes nobody and leaves every record pending; failures and
    already-received members never ride the batch."""

    RECIPIENT = "session-1"
    SIZE = 24

    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.jobs = self.root / "jobs.log"
        self.jobs.write_text("", encoding="utf-8")
        self.pd = rewake.pending_delivery
        for name, value in (("AGENT_HOME", str(MODULE_PATH.parents[1])),
                            ("AGENT_CLAUDE_REWAKE_INTERVAL_SECONDS", "1"),
                            ("AGENT_CLAUDE_REWAKE_MAX_SECONDS", "1")):
            self.enterContext(mock.patch.dict(os.environ, {name: value}))
        self.ids = [(f"att-{i:032x}", f"delivery-{i:032x}") for i in range(self.SIZE)]
        for attempt_id, delivery_id in self.ids:
            self._create(attempt_id, delivery_id, success=True)
        self.batch_ids = tuple(sorted(d for _, d in self.ids))
        self.held = False
        self.retired: set[str] = set()
        self.enterContext(mock.patch.object(
            self.pd, "claim_ready_batch", wraps=self.pd.claim_ready_batch))
        self.enterContext(mock.patch("dispatch_notice_state.resolve_delivery_batch", side_effect=self._resolve))
        self.enterContext(mock.patch("dispatch_notice_state.keep_claim", side_effect=self._keep))

    def _create(self, attempt_id, delivery_id, *, success):
        receipt = {
            "schema_version": 2, "state": "ready", "parent_attempt_id": "att-parent",
            "job_registry": str(self.jobs),
            "children": [{"attempt_id": attempt_id, "status": "done", "readiness": "ready",
                          "reason": "terminal-complete" if success else "terminal-failure-or-unclosed",
                          "required_action": "advance-completed" if success else "inspect-done-failure",
                          "harness": "claude",
                          "delivery_classification": "success" if success else "attention"}],
            "delivery_classification": "success" if success else "attention",
        }
        with self.jobs.open("a") as registry:
            registry.write("now\tdone\t/repo\t/wt\tbatch\tattempt_schema_version=2,"
                + f"attempt_id={attempt_id},parent_sid={self.RECIPIENT},parent_harness=claude\n")
        self.pd.create(
            self.root, recipient_kind="claude-parent-runtime", recipient_key=self.RECIPIENT,
            delivery_id=delivery_id, session_generation="", session_generation_supported="0",
            attempt_ids=[attempt_id], parent_attempt_id="att-parent", route_id="rt-batch",
            route_node="frame", receipt=receipt, receipt_digest=self.pd._canonical_receipt_digest(receipt),
            row_revisions={attempt_id: "rev"})

    def _resolve(self, jobs, record, **_options):
        if record["delivery_id"] not in self.batch_ids:
            return None
        return {"delivery_ids": self.batch_ids, "held": self.held}

    def _keep(self, root, recipient, delivery_id, record, claim_owner, *, jobs=None):
        if delivery_id in self.retired:
            self.pd.reject_claimed(root, recipient, delivery_id, claim_owner=claim_owner,
                                   reason="notice-obligation-resolved")
            return False
        return True

    def _wake(self, attempt_id, delivery_id):
        """One sibling's carrier from the ready wait to its exit; returns (code, stdout, stderr)."""
        launch = rewake.Launch(attempt_id=attempt_id, jobs=self.jobs, session_id=self.RECIPIENT, armed="registry")
        owing = {"delivery_id": delivery_id, "parent_sid": self.RECIPIENT}
        stdout, stderr = io.StringIO(), io.StringIO()
        with mock.patch.object(rewake.sys, "stdout", stdout), mock.patch.object(rewake.sys, "stderr", stderr), \
                mock.patch.object(rewake, "wait_for_attempt", return_value=("ready", "terminal-quiescent")), \
                mock.patch.object(rewake, "follow_replacement", return_value=None), \
                mock.patch.object(rewake, "_owner_status", return_value="done"), \
                mock.patch.object(rewake, "classified_receipt", side_effect=lambda l, st, r, root: (
                    "success", f"RECEIPT {l.attempt_id} state=success status=done")), \
                mock.patch.object(rewake, "_delivery_owing_row", return_value=owing), \
                mock.patch.object(rewake, "_incarnation_binding_matches", return_value=True), \
                mock.patch.object(rewake, "_holds_arm", return_value=True), \
                mock.patch.object(rewake, "_handed_away", return_value=False), \
                mock.patch.object(rewake, "_open_gate_pending", return_value=False), \
                mock.patch.object(rewake, "_gate_notices", return_value=[]), \
                mock.patch.object(rewake, "settle_arm", return_value=True), \
                mock.patch.object(rewake.time, "sleep"):
            code = rewake._run_carrier(launch, mock.sentinel.arm, {}, {}, {"claim": mock.sentinel.arm})
        return code, stdout.getvalue(), stderr.getvalue()

    def _states(self):
        return {d: self.pd.read(self.root, self.RECIPIENT, d)["state"] for _, d in self.ids}

    def test_ready_batch_of_24_wakes_once_with_every_receipt_and_marker(self):
        results = [self._wake(a, d) for a, d in self.ids]
        emissions = [r for r in results if r[0] == 2]
        self.assertEqual(len(emissions), 1)
        self.assertTrue(all(r == (0, "", "") for r in results if r[0] != 2))
        text = emissions[0][2]
        self.assertEqual(text.count("HEARTING_RECEIPT_V1 "), self.SIZE)
        for attempt_id, delivery_id in self.ids:
            self.assertIn(f"RECEIPT {attempt_id} ", text)
            self.assertIn(f"HEARTING_RECEIPT_V1 {delivery_id} ", text)
        self.assertEqual(set(self._states().values()), {"sent-ambiguous"})
        print(f"batch24 emissions={len(emissions)} wakes={len(emissions)} chars={len(text)}")

    def test_held_batch_emits_nothing_and_keeps_every_record_pending(self):
        self.held = True
        for attempt_id, delivery_id in self.ids[:3]:
            self.assertEqual(self._wake(attempt_id, delivery_id), (0, "", ""))
        self.assertEqual(set(self._states().values()), {"pending"})
        for _, delivery_id in self.ids:
            self.assertEqual(self.pd.read(self.root, self.RECIPIENT, delivery_id)["attempts"], 0)
        self.held = False
        code, _out, text = self._wake(*self.ids[0])
        self.assertEqual((code, text.count("HEARTING_RECEIPT_V1 ")), (2, self.SIZE))

    def test_a_failure_record_is_delivered_immediately_on_its_own(self):
        self.held = True
        failed = ("att-" + "f" * 32, "delivery-" + "f" * 32)
        self._create(*failed, success=False)
        code, _out, text = self._wake(*failed)
        self.assertEqual((code, text.count("HEARTING_RECEIPT_V1 ")), (2, 1))
        self.assertIn(f"HEARTING_RECEIPT_V1 {failed[1]} ", text)
        self.assertEqual(self.pd.read(self.root, self.RECIPIENT, failed[1])["state"], "sent-ambiguous")
        self.assertEqual(set(self._states().values()), {"pending"})

    def test_an_already_received_member_is_not_emitted_again(self):
        received = self.ids[5][1]
        self.pd.claim(self.root, self.RECIPIENT, received, claim_owner="earlier", lease_seconds=30)
        self.pd.ack(self.root, self.RECIPIENT, received, acked_by="earlier")
        self.retired.add(received)
        results = [self._wake(a, d) for a, d in self.ids]
        emissions = [r for r in results if r[0] == 2]
        self.assertEqual(len(emissions), 1)
        text = emissions[0][2]
        self.assertEqual(text.count("HEARTING_RECEIPT_V1 "), self.SIZE - 1)
        self.assertNotIn(received, text)
        self.assertEqual(self.pd.read(self.root, self.RECIPIENT, received)["state"], "acked")


def replace_session(launch, session):
    return rewake.Launch(attempt_id=launch.attempt_id, jobs=launch.jobs, session_id=session, armed=launch.armed)


class SeatGateChainTest(unittest.TestCase):
    """Real session-tidy seat lineage and delivery records across A → B → C."""

    def setUp(self) -> None:
        GateCarrierTest.setUp(self)
        self.pane = "test:seat-gate-chain-" + self.root.name
        self.agent_home = self.root / "agent-home"
        (self.agent_home / "core").mkdir(parents=True)
        (self.agent_home / "core" / "CORE.md").write_text("isolated hook fixture\n", encoding="utf-8")
        readiness = self.agent_home / "utilities" / "dispatch-attempt-ready.py"
        readiness.parent.mkdir(parents=True)
        self.probe = self.root / "readiness-probed"
        readiness.write_text(
            "#!/usr/bin/env python3\nfrom pathlib import Path\n"
            f"Path({str(self.probe)!r}).touch()\nraise SystemExit(2)\n", encoding="utf-8")
        self.env_patch = mock.patch.dict(os.environ, {
            "AGENT_HOME": str(self.agent_home),
            "AGENT_DISPATCH_JOBS": str(self.jobs),
            "HARNESS_STATE_ROOT": str(self.state),
            "XDG_STATE_HOME": str(self.root / "xdg-state"),
            "HERDR_PANE_ID": self.pane,
            "AGENT_CLAUDE_REWAKE_INTERVAL_SECONDS": "1",
            "AGENT_CLAUDE_REWAKE_MAX_SECONDS": "8",
        }, clear=False)
        self.env_patch.start()
        self.addCleanup(self.env_patch.stop)
        import pane_ownership
        import dispatch_seat_handover
        import session_tidy
        self.tidy = session_tidy
        self.handover = dispatch_seat_handover
        # Match TidyCase's fixture for the platform pane-verification boundary;
        # snapshot, adoption, effective_parent and storage lookup remain real.
        self.pane_proof = mock.patch.object(
            pane_ownership, "verified_pane", side_effect=lambda pane, *args, **kwargs: pane or "")
        self.pane_proof.start()
        self.addCleanup(self.pane_proof.stop)
        self._prepare_owner_route()

    def _prepare_owner_route(self):
        from route_identity import route_hash
        route = {"route_id": "rt-gate", "nodes": [{"id": "frame", "continuation": {
            "kind": "human-gate", "gate": "frame-review"}}]}
        route["route_hash"] = route_hash(route)
        route_path = self.root / "rt-gate.json"
        route_path.write_text(json.dumps(route), encoding="utf-8")
        fields = self.jobs.read_text(encoding="utf-8").strip().split("\t")
        metadata = dict(part.split("=", 1) for part in fields[5].split(",") if "=" in part)
        metadata.update(route_hash=route["route_hash"], route_file=str(route_path))
        fields[5] = ",".join(f"{key}={value}" for key, value in metadata.items())
        self.jobs.write_text("\t".join(fields) + "\n", encoding="utf-8")

    def _create_gate(self):
        self.delivery_id = GateCarrierTest._gate_record(self, state=None)

    def _snapshot(self, sid):
        seat = self.tidy.resolve_seat("claude", str(self.root), os.environ)
        with self.tidy.seat_lock(seat.key):
            self.tidy.record_event(seat, "claude", sid, "start", cwd=str(self.root))
            self.assertEqual(self.handover.write_snapshot_locked(
                seat, "claude", sid, jobs=self.jobs), 1)

    def _clear_to(self, sid):
        self.tidy.run_hook("claude", "start", sid, source="clear", cwd=str(self.root),
                           env=os.environ, emit=lambda _text: None)

    def _adopt_b(self):
        self._snapshot("session-gate")
        self._clear_to("session-B")
        owner = rewake._row_metadata(self.jobs, "att-gate-owner")
        self.assertEqual(rewake.seat_handover.effective_parent(owner, self.jobs), "session-B",
                         rewake.seat_handover.handover_rows(
                             self.tidy.resolve_seat("claude", str(self.root), {"HERDR_PANE_ID": self.pane})))

    def _adopt_c(self):
        self._snapshot("session-B")
        self._clear_to("session-C")
        owner = rewake._row_metadata(self.jobs, "att-gate-owner")
        self.assertEqual(rewake.seat_handover.effective_parent(owner, self.jobs), "session-C",
                         rewake.seat_handover.handover_rows(
                             self.tidy.resolve_seat("claude", str(self.root), {"HERDR_PANE_ID": self.pane})))

    def _carrier(self, session, claim):
        launch = rewake.Launch("att-gate-owner", self.jobs, session, armed="registry")
        payload = {"hook_event_name": "PostToolUse", "tool_name": "Bash", "session_id": session,
                   "tool_input": {"command": "python3 utilities/workflow-supervisor.py"},
                   "tool_response": {"stdout": "", "stderr": ""}}
        observation = {}
        holder = {"claim": claim}
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = rewake._run_carrier(launch, claim, payload, observation, holder)
        return code, out.getvalue(), err.getvalue(), observation

    def _start_live_b_carrier(self):
        helper = self.root / "live-b-carrier.py"
        helper.write_text("""
import contextlib, importlib.util, io, json, os, sys, time
from pathlib import Path
module_path = Path(sys.argv[1])
spec = importlib.util.spec_from_file_location('live_b_rewake', module_path)
module = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = module
spec.loader.exec_module(module)
jobs = Path(os.environ['AGENT_DISPATCH_JOBS'])
claim = module.claim_arm(jobs, 'att-gate-owner', 'session-B', fresh=True)
ready = Path(sys.argv[2])
if not isinstance(claim, module.ArmClaim):
    ready.write_text(json.dumps({'error': getattr(claim, 'reason', 'claim-refused')}))
    raise SystemExit(1)
ready.write_text(json.dumps({'holder': list(claim.holder), 'session_id': claim.session_id}))
release = Path(sys.argv[3])
deadline = time.monotonic() + 10
while not release.exists() and time.monotonic() < deadline:
    time.sleep(0.01)
if not release.exists():
    raise SystemExit(2)
payload = {'hook_event_name': 'PostToolUse', 'tool_name': 'Bash', 'session_id': 'session-B',
           'tool_input': {'command': 'python3 utilities/workflow-supervisor.py'},
           'tool_response': {'stdout': '', 'stderr': ''}}
out, err = io.StringIO(), io.StringIO()
with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
    code = module._run_carrier(module.Launch('att-gate-owner', jobs, 'session-B', armed='registry'),
                               claim, payload, {}, {'claim': claim})
print(json.dumps({'code': code, 'stdout': out.getvalue(), 'stderr': err.getvalue()}), flush=True)
""", encoding="utf-8")
        ready = self.root / "b-claimed.json"
        release = self.root / "release-b"
        process = subprocess.Popen(
            [sys.executable, str(helper), str(MODULE_PATH), str(ready), str(release)],
            cwd=str(self.root), env=dict(os.environ), stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, text=True,
        )
        deadline = time.monotonic() + 5
        while not ready.exists() and time.monotonic() < deadline:
            if process.poll() is not None:
                break
            time.sleep(0.01)
        self.assertTrue(ready.exists(), "B carrier did not publish its real arm claim")
        claim = json.loads(ready.read_text(encoding="utf-8"))
        self.assertNotIn("error", claim, claim)
        self.addCleanup(self._stop_b_carrier, process, release)
        return process, release, claim

    @staticmethod
    def _stop_b_carrier(process, release):
        if process.poll() is None:
            release.touch(exist_ok=True)
            try:
                process.communicate(timeout=5)
            except subprocess.TimeoutExpired:
                process.terminate()
                process.communicate(timeout=2)

    def test_unreadable_effect_boundaries_never_claim_ack_or_emit(self):
        self._adopt_b()
        self._create_gate()
        claim = rewake.claim_arm(self.jobs, "att-gate-owner", "session-B", fresh=True)
        launch = rewake.Launch("att-gate-owner", self.jobs, "session-B", armed="registry")
        metadata = rewake._row_metadata(self.jobs, launch.attempt_id)
        seat = self.tidy.resolve_seat("claude", str(self.root), os.environ)
        path = self.handover._snapshot_path(seat.key)
        path.write_text('{unreadable')
        self._followed(seat)
        with mock.patch.object(rewake.pending_delivery, "claim_ready_batch") as take, \
             mock.patch.object(rewake, "_gate_notices") as gates, \
             mock.patch.object(rewake, "emit_receipt") as emit:
            for action in (lambda: rewake._carrier_one_claim(launch, metadata, arm=claim),
                           lambda: rewake._announce_gate(launch, claim, {}),
                           lambda: rewake._emit_with_gates(launch, claim, "success", "body", block=False)):
                with self.assertRaises(rewake.LineageUnavailable):
                    action()
            take.assert_not_called(); gates.assert_not_called(); emit.assert_not_called()
        record = rewake.pending_delivery.read(self.state, "session-gate", self.delivery_id)
        self.assertEqual((record["state"], record["attempts"]), ("pending", 0))

    def test_real_carrier_waits_through_unreadable_lineage_and_recovers(self):
        self._unreadable_wait_case("session-B")

    def test_real_carrier_waits_through_unreadable_lineage_then_hands_away(self):
        self._unreadable_wait_case("session-C")

    def _followed(self, seat):
        """Another session started at B's seat: with its handover file unreadable, B may have handed on."""
        with self.tidy.seat_lock(seat.key):
            self.tidy.record_event(seat, "claude", "session-next", "start", cwd=str(self.root))

    def _unreadable_wait_case(self, successor):
        self._adopt_b()
        self._create_gate()
        seat = self.tidy.resolve_seat("claude", str(self.root), os.environ)
        path = self.handover._snapshot_path(seat.key)
        original = path.read_bytes()
        self._followed(seat)
        for successor in (successor,):
            with self.subTest(successor=successor):
                claim = rewake.claim_arm(self.jobs, "att-gate-owner", "session-B", fresh=True)
                self.assertIsInstance(claim, rewake.ArmClaim)
                path.write_text('{broken')
                waits = []
                def recover(_seconds):
                    waits.append(1)
                    record = rewake.pending_delivery.read(self.state, "session-gate", self.delivery_id)
                    self.assertEqual(record["state"], "pending")
                    self.assertEqual(record.get("attempts"), 0)
                    path.write_bytes(original)
                    if successor == "session-C":
                        self._adopt_c()
                # Only the carrier's own wait recovers the lineage. Patching the
                # shared time.sleep also caught subprocess's internal polling
                # while a slow readiness child ran, counting a second wait.
                class CarrierTime:
                    sleep = staticmethod(recover)

                    def __getattr__(self, name):
                        return getattr(time, name)

                with mock.patch.object(rewake, "time", CarrierTime()):
                    code, output, error, observation = self._carrier("session-B", claim)
                self.assertEqual(len(waits), 1)
                self.assertEqual(code, 2 if successor == "session-B" else 0)
                if successor == "session-B":
                    self.assertIn("human-gate", output + error)
                    # Return only the fixture's own sent claim for the second scenario.
                    record = rewake.pending_delivery.read(self.state, "session-gate", self.delivery_id)
                    if record.get("claim_owner"):
                        rewake.pending_delivery.release_claim(self.state, "session-gate", self.delivery_id,
                            claim_owner=record["claim_owner"])
                    self._create_gate()
                else:
                    self.assertEqual(output + error, "")
                    record = rewake.pending_delivery.read(self.state, "session-gate", self.delivery_id)
                    self.assertEqual(record["state"], "pending")

    def test_handed_away_gate_carrier_is_silent_and_c_can_wake(self):
        self._adopt_b()
        process, release, b_claim = self._start_live_b_carrier()
        release.touch()
        deadline = time.monotonic() + 5
        while not self.probe.exists() and time.monotonic() < deadline:
            if process.poll() is not None:
                break
            time.sleep(0.01)
        self.assertTrue(self.probe.exists(), "B carrier did not begin its real readiness wait")
        self._snapshot("session-B")
        self._adopt_c()
        self._create_gate()
        c_claim = rewake.claim_arm(self.jobs, "att-gate-owner", "session-C", fresh=True)
        self.assertIsInstance(c_claim, rewake.ArmClaim)

        output, error = process.communicate(timeout=10)
        self.assertEqual(process.returncode, 0, error)
        stale = json.loads(output)
        self.assertEqual((stale["code"], stale["stdout"], stale["stderr"]), (0, "", ""))
        record = rewake.pending_delivery.read(self.state, "session-gate", self.delivery_id)
        self.assertEqual(record["state"], "pending")
        self.assertEqual(rewake._read_arm(rewake.arm_path(self.jobs, "att-gate-owner"))["session_id"],
                         "session-C")
        arm = rewake._read_arm(rewake.arm_path(self.jobs, "att-gate-owner"))
        self.assertEqual((arm["state"], arm["session_id"], arm["holder"]),
                         ("waiting", "session-C", list(c_claim.holder)))

        code, stdout, stderr, _observation = self._carrier("session-C", c_claim)
        self.assertEqual(code, 2)
        self.assertIn("human-gate:frame-review", stdout + stderr)
        self.assertEqual(rewake.pending_delivery.read(self.state, "session-gate", self.delivery_id)["state"],
                         "sent-ambiguous")
        self.assertEqual(rewake._read_arm(rewake.arm_path(self.jobs, "att-gate-owner"))["state"],
                         "gate-wake-sent")

    def test_first_c_prompt_surfaces_gate_written_while_b_owned_the_seat(self):
        self._adopt_b()
        b_claim = rewake.claim_arm(self.jobs, "att-gate-owner", "session-B", fresh=True)
        self.assertIsInstance(b_claim, rewake.ArmClaim)
        self._create_gate()
        code, stdout, stderr, _observation = self._carrier("session-B", b_claim)
        self.assertEqual(code, 2)
        self.assertIn("human-gate:frame-review", stdout + stderr)
        record = rewake.pending_delivery.read(self.state, "session-gate", self.delivery_id)
        self.assertEqual(record["state"], "sent-ambiguous")

        # Advance only this isolated record's real delivery lease as the short
        # transport fixture; the following operation is the actual prompt hook.
        rewake.pending_delivery.reclaim(
            self.state, "session-gate", self.delivery_id, now_ns=time.monotonic_ns() + 60_000_000_000)
        self._adopt_c()
        sweep_payload = {"hook_event_name": "UserPromptSubmit", "session_id": "session-C",
                         "cwd": str(self.root), "prompt": ""}
        sweep_spec = importlib.util.spec_from_file_location(
            "dispatch_session_sweep_hook", ROOT / "hooks" / "dispatch-session-sweep.py")
        dispatch_session_sweep = importlib.util.module_from_spec(sweep_spec)
        sweep_spec.loader.exec_module(dispatch_session_sweep)
        output = io.StringIO()
        with mock.patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": "session-C",
                                          "CODEX_THREAD_ID": "", "OPENCODE_SESSION_ID": ""},
                             clear=False), contextlib.redirect_stdout(output):
            result = dispatch_session_sweep._process_session(sweep_payload, "session-C")
        self.assertEqual(result, 0)
        context = json.loads(output.getvalue())["hookSpecificOutput"]["additionalContext"]
        self.assertIn(self.delivery_id, context)
        self.assertIn("human-gate:frame-review", context)
        self.assertEqual(rewake.pending_delivery.read(
            self.state, "session-gate", self.delivery_id)["state"], "acked")

        resumed = rewake.registry_launch({
            "hook_event_name": "PostToolUse", "tool_name": "Bash", "session_id": "session-C",
            "tool_input": {"command": "git status"}, "tool_response": {"stdout": "", "stderr": ""},
        })
        self.assertIsInstance(resumed, tuple, resumed)
        self.assertEqual(resumed[0].session_id, "session-C")
        self.assertEqual(resumed[1].arms, 2)

    def test_first_cross_pane_retire_preserves_gate_for_successor(self):
        self._create_gate()
        owner = rewake._row_metadata(self.jobs, "att-gate-owner")
        source_seat = self.tidy.resolve_seat(
            "claude", str(self.root), {"HERDR_PANE_ID": self.pane})
        self.assertIsNone(self.handover.read_snapshot(source_seat.key))
        a_claim = rewake.claim_arm(self.jobs, "att-gate-owner", "session-gate", fresh=True)
        self.assertIsInstance(a_claim, rewake.ArmClaim)

        target_seat = self.tidy.resolve_seat(
            "claude", str(self.root), {**os.environ,
                                       "HERDR_PANE_ID": "fixture:retire-successor-" + self.root.name})
        self.assertIsNone(self.handover.read_snapshot(target_seat.key))
        row = self.handover.record_retire_handover(
            "session-gate", "claude", "session-C", "claude",
            jobs=self.jobs, successor_seat=target_seat)
        self.assertIsNotNone(row)
        self.assertEqual(self.handover.effective_parent(owner, self.jobs), "session-C")

        with mock.patch.object(rewake, "wait_for_attempt",
                               return_value=("gate", "human-gate-open")):
            code, stdout, stderr, _ = self._carrier("session-gate", a_claim)
        self.assertEqual((code, stdout, stderr), (0, "", ""))
        self.assertEqual(rewake.pending_delivery.read(
            self.state, "session-gate", self.delivery_id)["state"], "pending")
        arm = rewake._read_arm(rewake.arm_path(self.jobs, "att-gate-owner"))
        self.assertEqual((arm["session_id"], arm["state"]),
                         ("session-gate", "waiting"))

        c_claim = rewake.claim_arm(self.jobs, "att-gate-owner", "session-C", fresh=True)
        self.assertIsInstance(c_claim, rewake.ArmClaim)
        with mock.patch.object(rewake, "wait_for_attempt",
                               return_value=("gate", "human-gate-open")):
            code, stdout, stderr, _ = self._carrier("session-C", c_claim)
        self.assertEqual(code, 2)
        self.assertIn("human-gate:frame-review", stdout + stderr)
        self.assertEqual(rewake.pending_delivery.read(
            self.state, "session-gate", self.delivery_id)["state"], "sent-ambiguous")
        self.assertEqual(rewake._read_arm(
            rewake.arm_path(self.jobs, "att-gate-owner"))["state"], "gate-wake-sent")


class GateCheckEffectRaceTest(unittest.TestCase):
    """A real C adoption commits after B's final pre-effect ownership read."""

    def setUp(self):
        self.fixture = SeatGateChainTest("runTest")
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)

    def test_adoption_invalidates_b_before_gate_claim_and_emission(self):
        f = self.fixture
        f._adopt_b()
        f._create_gate()
        helper = f.root / "controlled-b-gate.py"
        signal_path, release_path = f.root / "b-read-owner", f.root / "continue-b"
        helper.write_text("""
import contextlib, importlib.util, io, json, os, sys, time
from pathlib import Path
spec = importlib.util.spec_from_file_location('controlled_rewake', Path(sys.argv[1]))
module = importlib.util.module_from_spec(spec); sys.modules[spec.name] = module; spec.loader.exec_module(module)
jobs = Path(os.environ['AGENT_DISPATCH_JOBS'])
claim = module.claim_arm(jobs, 'att-gate-owner', 'session-B', fresh=True)
if not isinstance(claim, module.ArmClaim): raise SystemExit(10)
signal_path, release_path = Path(sys.argv[2]), Path(sys.argv[3])
real_parent = module.seat_handover.resolve_recipient
def gate_wait(*args, **kwargs): return ('gate', 'human-gate-open')
def paused_parent(question, **kwargs):
    current = real_parent(question, **kwargs)
    if current.session_id == 'session-B' and not signal_path.exists():
        signal_path.touch()
        deadline = time.monotonic() + 5
        while not release_path.exists() and time.monotonic() < deadline: time.sleep(0.01)
        if not release_path.exists(): raise SystemExit(11)
    return current
module.wait_for_attempt = gate_wait
module.seat_handover.resolve_recipient = paused_parent
launch = module.Launch('att-gate-owner', jobs, 'session-B', armed='registry')
payload = {'hook_event_name':'PostToolUse','tool_name':'Bash','session_id':'session-B',
 'tool_input':{'command':'python3 utilities/workflow-supervisor.py'},'tool_response':{'stdout':'','stderr':''}}
out, err = io.StringIO(), io.StringIO()
with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
 code = module._run_carrier(launch, claim, payload, {}, {'claim':claim})
print(json.dumps({'code':code,'stdout':out.getvalue(),'stderr':err.getvalue()}), flush=True)
""", encoding="utf-8")
        process = subprocess.Popen(
            [sys.executable, str(helper), str(MODULE_PATH), str(signal_path), str(release_path)],
            cwd=str(f.root), env=dict(os.environ), stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, text=True)
        try:
            deadline = time.monotonic() + 5
            while not signal_path.exists() and time.monotonic() < deadline:
                if process.poll() is not None:
                    break
                time.sleep(0.01)
            self.assertTrue(signal_path.exists(), "B did not reach the ownership/effect seam")
            f._adopt_c()
            c_claim = rewake.claim_arm(f.jobs, "att-gate-owner", "session-C", fresh=True)
            self.assertIsInstance(c_claim, rewake.ArmClaim)
            release_path.touch()
            output, error = process.communicate(timeout=8)
            self.assertEqual(process.returncode, 0, error)
            stale = json.loads(output)
            self.assertEqual((stale["code"], stale["stdout"], stale["stderr"]), (0, "", ""))
            record = rewake.pending_delivery.read(f.state, "session-gate", f.delivery_id)
            self.assertEqual(record["state"], "pending")
            arm = rewake._read_arm(rewake.arm_path(f.jobs, "att-gate-owner"))
            self.assertEqual((arm["state"], arm["session_id"]), ("waiting", "session-C"))
            code, stdout, stderr, _ = f._carrier("session-C", c_claim)
            self.assertEqual(code, 2)
            self.assertIn("human-gate:frame-review", stdout + stderr)
            self.assertEqual(rewake.pending_delivery.read(
                f.state, "session-gate", f.delivery_id)["state"], "sent-ambiguous")
        finally:
            if process.poll() is None:
                release_path.touch(exist_ok=True)
                process.communicate(timeout=5)

    def test_first_cross_pane_binding_waits_behind_gate_effect(self):
        import threading
        f = self.fixture
        f._create_gate()
        owner = rewake._row_metadata(f.jobs, "att-gate-owner")
        source = f.tidy.resolve_seat("claude", str(f.root), os.environ)
        self.assertIsNone(f.handover.read_snapshot(source.key))
        claim = rewake.claim_arm(f.jobs, "att-gate-owner", "session-gate", fresh=True)
        self.assertIsInstance(claim, rewake.ArmClaim)
        successor = "session-retired-first-binding"
        target = f.tidy.resolve_seat("claude", str(f.root), {
            **os.environ, "HERDR_PANE_ID": "fixture:retire-race-" + f.root.name,
        })
        self.assertIsNone(f.handover.read_snapshot(target.key))
        order = []
        writer_lock_attempt = threading.Event()
        adopted = threading.Event()
        local = threading.local()
        effect_thread = threading.get_ident()
        real_lock = f.tidy.seat_lock
        real_parent = f.handover.resolve_recipient
        reads = {"count": 0}

        def retire():
            self.assertIsNotNone(f.handover.record_retire_handover(
                "session-gate", "claude", successor, "claude",
                jobs=f.jobs, successor_seat=target))
            order.append("adopted")
            adopted.set()

        @contextlib.contextmanager
        def observed_lock(key, *, wait=None):
            if (key.startswith("lineage-binding-")
                    and threading.get_ident() != effect_thread):
                writer_lock_attempt.set()
            with real_lock(key, wait=wait):
                previous = getattr(local, "binding", False)
                if key.startswith("lineage-binding-"):
                    local.binding = True
                try:
                    yield
                finally:
                    local.binding = previous

        def synchronized_real_read(question, **kwargs):
            current = real_parent(question, **kwargs)
            meta = kwargs.get("metadata") or {}
            if (meta.get("attempt_id") == "att-gate-owner" and current.session_id == "session-gate"
                    and getattr(local, "binding", False) and not reads["count"]):
                reads["count"] += 1
                threading.Thread(target=retire, daemon=True).start()
                self.assertTrue(writer_lock_attempt.wait(2),
                                "retire writer did not reach the real binding lock")
            return current

        real_settle = rewake.settle_arm

        def mark_gate_settlement(current_claim, state, **kwargs):
            result = real_settle(current_claim, state, **kwargs)
            if state == "gate-wake-sent":
                order.append("gate-effect")
            return result

        with mock.patch.object(f.tidy, "seat_lock", side_effect=observed_lock), \
             mock.patch.object(f.handover, "resolve_recipient",
                               side_effect=synchronized_real_read), \
             mock.patch.object(rewake, "wait_for_attempt",
                               return_value=("gate", "human-gate-open")), \
             mock.patch.object(rewake, "settle_arm", side_effect=mark_gate_settlement):
            code, stdout, stderr, _ = f._carrier("session-gate", claim)
        self.assertEqual(code, 2)
        self.assertIn("human-gate:frame-review", stdout + stderr)
        self.assertTrue(adopted.wait(3), "retire did not commit after the gate effect released its mutex")
        self.assertLess(order.index("gate-effect"), order.index("adopted"), order)
        self.assertEqual(f.handover.effective_parent(owner, f.jobs), successor)
        record = rewake.pending_delivery.read(f.state, "session-gate", f.delivery_id)
        self.assertEqual(record["state"], "sent-ambiguous")
        self.assertEqual(rewake._read_arm(
            rewake.arm_path(f.jobs, "att-gate-owner"))["state"], "gate-wake-sent")




class ExpandedBatchAuthorityTest(unittest.TestCase):

    def case(self, mode, count=2):
        import dispatch_pending_delivery as pending
        import dispatch_seat_handover as handover
        from dispatch_notice_state import resolve_delivery_batch
        from route_identity import route_hash
        mod = rewake
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            jobs = root / 'jobs.log'
            sid = 'registered-parent'
            ids = []
            metas = []
            receipts = []
            for i in range(count):
                aid = f'att-review-{i}'
                did = f'delivery-{i:032x}'
                rid = f'rt-review-{i}'
                route = {'route_id': rid, 'parent_cycle_id': 'cycle-review-batch', 'nodes': [{'id': 'frame'}]}
                route['route_hash'] = route_hash(route)
                rp = root / (rid + '.json')
                rp.write_text(json.dumps(route))
                child = {'attempt_id': aid, 'status': 'done', 'readiness': 'ready', 'reason': 'terminal-complete', 'required_action': 'advance-completed', 'harness': 'claude', 'delivery_classification': 'success'}
                receipt = {'schema_version': 2, 'state': 'ready', 'parent_attempt_id': 'att-review-parent', 'job_registry': str(jobs), 'children': [child], 'delivery_classification': 'success'}
                record = pending.create(root, recipient_kind='claude-parent-runtime', recipient_key=sid, delivery_id=did, session_generation='', session_generation_supported='0', attempt_ids=[aid], parent_attempt_id='att-review-parent', route_id=rid, route_node='frame', receipt=receipt, receipt_digest=pending._canonical_receipt_digest(receipt), row_revisions={aid: 'revision'})
                meta = {'attempt_id': aid, 'attempt_schema_version': '2', 'execution_surface': 'registered-headless', 'launch_claimed': '1', 'launch_outcome': 'reaped-before-publish', 'dispatch_depth': '1', 'registered_worker': '1', 'worker_type': 'frame', 'parent_sid': sid, 'parent_harness': 'claude', 'harness': 'claude', 'parent_attempt_id': 'att-review-parent', 'route_file': str(rp), 'route_id': rid, 'route_hash': route['route_hash'], 'route_node': 'frame', 'delivery_intent': '1', 'delivery_intent_at_ns': str(time.monotonic_ns()), 'failure_class': 'pass', 'note': 'completed-marker', 'delivery_id': did, 'parent_completion_delivery': 'claude-parent-runtime', 'delivery_recipient_kind': 'claude-parent-runtime', 'delivery_row_revision': 'revision', 'delivery_receipt_digest': record['receipt_digest']}
                ids.append(did)
                metas.append(meta)
                receipts.append(receipt)
            jobs.write_text(''.join(('2026-10-25T00:00:00Z\tdone\t/fixture/repo\t/fixture/wt\tframe\t' + ','.join((k + '=' + v for k, v in meta.items())) + '\n' for meta in metas)))
            with mock.patch.dict(os.environ, {'AGENT_DISPATCH_JOBS': str(jobs), 'XDG_STATE_HOME': str(root / 'state')}, clear=False):
                getattr(handover, '_LINEAGE_GRAPH_CACHE', {}).clear()
                seen = []
                sent = []
                protected = {}

                def targets():
                    return [handover.effective_parent(meta, jobs) for meta in metas]

                def move(index):
                    folder = root / 'state/hearting/session-tidy/sessions'
                    folder.mkdir(parents=True, exist_ok=True)
                    (folder / 'explicit-away.jsonl').write_text(json.dumps({'event': 'handover', 'source': 'retire', 'harness': 'claude', 'sid': 'new-holder', 'from': {'harness': 'claude', 'sid': sid}, 'ts': 1, 'bindings': [handover.binding_of(jobs, metas[index])]}) + '\n')
                    snapshots = root / 'state/hearting/session-tidy/handover'
                    snapshots.mkdir(parents=True, exist_ok=True)
                    (snapshots / 'explicit-away.json').write_text(json.dumps({'schema': 1, 'seat': {'kind': 'pane', 'key': 'explicit-away'}, 'from': {'harness': 'claude', 'sid': sid}, 'bindings': [handover.binding_of(jobs, metas[index])]}))
                batch = resolve_delivery_batch(jobs, pending.read(root, sid, ids[0]), recipient_key=sid, delivery_root=root)
                self.assertFalse(batch['held'])
                self.assertEqual(set(batch['delivery_ids']), set(ids))
                self.assertEqual(targets(), [sid] * count)
                if mode == 'already-away':
                    move(1)
                    self.assertEqual(targets(), [sid, 'new-holder'])

                def mutate(index):
                    if mode.startswith('native-away') or mode.startswith('emit-away'):
                        move(index)
                    elif mode.startswith(('owner-', 'lease-', 'identity-')):
                        path = pending.record_path(root, sid, ids[index])
                        raw = json.loads(path.read_text())
                        if mode.startswith('owner-'):
                            raw['claim_owner'] = 'other-carrier'
                        elif mode.startswith('lease-'):
                            raw['claim_deadline_ns'] = True
                        else:
                            raw['row_revisions'] = {metas[index]['attempt_id']: 'changed'}
                        path.write_text(json.dumps(raw))
                        protected[index] = path.read_bytes()

                def keep(_r, _s, did, _record, _owner, **kw):
                    seen.append(did)
                    if mode == 'late-away' and did == ids[-1]:
                        move(0)
                    return True

                launch = mod.Launch(attempt_id=metas[0]['attempt_id'], jobs=jobs, session_id=sid, armed='registry')

                def emit(_state, message, **kwargs):
                    sent.append(dict(thread_id=sid, message=message, actual_current_recipients=targets()))
                    return 0

                def gates(*a, **kw):
                    if mode.startswith(('emit-away', 'owner-', 'lease-', 'identity-')):
                        mutate(int(mode.rsplit('-', 1)[1]))
                    return []
                with mock.patch.object(mod, '_incarnation_binding_matches', return_value=True), mock.patch.object(mod, 'wait_for_attempt', return_value=('ready', 'terminal-complete')), mock.patch.object(mod, 'follow_replacement', return_value=None), mock.patch.object(mod, '_holds_arm', return_value=True), mock.patch.object(mod, 'classified_receipt', side_effect=lambda launch, *args: ('success', 'RECEIPT ' + launch.attempt_id)), mock.patch.object(mod, '_gate_notices', side_effect=gates), mock.patch.object(mod, 'settle_arm', return_value=True), mock.patch.object(mod, 'emit_receipt', side_effect=emit), mock.patch('dispatch_notice_state.keep_claim', side_effect=keep):
                    self.assertFalse(mod._handed_away(launch))
                    result = mod._run_carrier(launch, mock.sentinel.arm, {}, {}, {'claim': mock.sentinel.arm})
                print(json.dumps({'mode': mode, 'real_batch_ids': list(batch['delivery_ids']), 'keep_order': seen, 'sends': sent, 'result': result, 'states': [pending.read(root, sid, d)['state'] for d in ids]}, sort_keys=True), flush=True)
                if mode == 'current':
                    self.assertEqual(len(sent), 1)
                    self.assertTrue(all((d in sent[0]['message'] for d in ids)))
                elif mode == 'already-away':
                    # A sibling handed on before the batch was read is not in it: only the rest is sent.
                    self.assertEqual([[d in item['message'] for d in ids] for item in sent], [[True, False]])
                    self.assertEqual(pending.read(root, sid, ids[1])['state'], 'pending')
                else:
                    self.assertEqual(sent, [], 'an expanded sibling batch must not send any member whose current recipient differs')
                    for index, did in enumerate(ids):
                        current = pending.read(root, sid, did)
                        self.assertIsNone(pending.read(root, 'new-holder', did))
                        if index in protected:
                            self.assertEqual(pending.record_path(root, sid, did).read_bytes(), protected[index])
                        else:
                            self.assertEqual(current['state'], 'pending')

    def test_current_batch_positive(self):
        self.case('current')

    def test_an_already_reassigned_sibling_is_left_out_and_the_rest_is_sent(self):
        self.case('already-away')

    def test_later_member_check_cannot_leave_first_member_authority_stale(self):
        self.case('late-away')

    def test_singleton_and_four_member_positive(self):
        for count in (1, 4):
            with self.subTest(count=count):
                self.case('current', count)

    def test_every_member_at_native_boundary_and_mutable_claims(self):
        for kind in ('emit-away', 'owner', 'lease', 'identity'):
            for index in (0, 1):
                with self.subTest(kind=kind, index=index):
                    self.case(kind + '-' + str(index))


class ReopenedConversationWakeTest(CarrierOneClaimGateTest):
    """BC-IDLE-WAKE-MISSED-1112: a supervising Claude conversation reopened in a
    new process (to pick up a release) lost every waiter with the old process
    and was woken only by the next typed prompt. Its session start now watches
    its unwatched attempts, and its own runtime carries the wake once the
    launching runtime is provably gone."""

    START = {"hook_event_name": "SessionStart", "session_id": "session-1", "source": "resume"}

    def _arm_then_lose_holder(self, attempt_id="att-owner-1", runtime=None):
        with mock.patch.object(rewake, "runtime_ancestry_binding", return_value=runtime):
            claim = rewake.claim_arm(self.jobs, attempt_id, "session-1", fresh=True)
        self.assertIsInstance(claim, rewake.ArmClaim)
        record = rewake._read_arm(claim.path)
        record["holder"] = DEAD_HOLDER   # the old Claude process took its hook down with it
        claim.path.write_text(json.dumps(record), encoding="utf-8")
        return claim

    def _main(self, payload, runtime):
        stdout, stderr = io.StringIO(), io.StringIO()
        with mock.patch.object(rewake.sys, "stdin", io.StringIO(json.dumps(payload))), \
             mock.patch.object(rewake.sys, "stdout", stdout), \
             mock.patch.object(rewake.sys, "stderr", stderr), \
             mock.patch.object(rewake, "runtime_ancestry_binding", return_value=runtime), \
             mock.patch.object(rewake, "wait_for_attempt", return_value=("ready", "terminal-quiescent")):
            code = rewake.main()
        return code, stdout.getvalue(), stderr.getvalue()

    def test_a_reopened_conversation_is_woken_for_work_its_old_process_started(self):
        launched_under = tuple(DEAD_HOLDER)          # the launching Claude process, now gone
        reopened = ("999", "888", DEAD_HOLDER[2])    # the same conversation in a new process
        self._open_row(ancestry=launched_under)
        claim = self._arm_then_lose_holder(runtime=launched_under)
        self.assertEqual(rewake._read_arm(claim.path)["runtime"], list(launched_under))
        record_path = self._close_and_materialize()
        code, _stdout, stderr = self._main(self.START, reopened)
        self.assertEqual(code, 2)   # the one exit that wakes the resting session
        self.assertIn("attempt_id=att-owner-1 armed=registry-rearm", stderr)
        self.assertIn("HEARTING_RECEIPT_V1", stderr)
        self.assertEqual(json.loads(record_path.read_text())["state"], "sent-ambiguous")
        arm = rewake._read_arm(claim.path)
        self.assertEqual((arm["arms"], arm["state"], arm["runtime"]), (2, "ended", list(reopened)))

    def test_a_second_live_process_on_the_same_session_still_claims_nothing(self):
        live = rewake._process_identity(os.getpid())
        self._open_row(ancestry=live)
        record_path = self._close_and_materialize()
        with mock.patch.object(rewake, "runtime_ancestry_binding",
                               return_value=("999", "888", live[2])):
            code, stdout, stderr = self._run_main()
        self.assertEqual((code, stdout, stderr), (0, "", ""))
        record = json.loads(record_path.read_text())
        self.assertEqual((record["state"], record["claim_owner"]), ("pending", None))

    def test_session_start_without_unwatched_work_stays_silent(self):
        self._open_row()
        self.assertIsNone(rewake.registry_launch({**self.START, "session_id": "foreign"}))
        stale = self.jobs.read_text().replace(
            datetime.now(timezone.utc).strftime("%Y-%m-%d"), "2020-01-01", 1)
        self.jobs.write_text(stale, encoding="utf-8")  # older than the arm window, never armed
        self.assertEqual(self._main(self.START, self.ANCESTRY), (0, "", ""))
        self.assertFalse(rewake.arm_path(self.jobs, "att-owner-1").exists())

    def test_one_boundary_process_wakes_for_the_first_due_of_several(self):
        self._open_row()
        row = self.jobs.read_text()
        self.jobs.write_text(row + row.replace("att-owner-1", "att-owner-2"), encoding="utf-8")
        for attempt_id in ("att-owner-1", "att-owner-2"):
            self._arm_then_lose_holder(attempt_id)
        statuses = {"att-owner-1": iter(()), "att-owner-2": iter(("open", "done"))}
        with mock.patch.object(rewake, "_owner_status",
                               side_effect=lambda launch: next(statuses[launch.attempt_id], "open")), \
             mock.patch.object(rewake, "_retain_completion") as retained, \
             mock.patch.object(rewake.time, "sleep"):
            launch, claim = rewake.registry_launch(self.START)
        self.assertEqual((launch.attempt_id, launch.armed), ("att-owner-2", "registry-rearm"))
        self.assertEqual(sorted(call.args[0].attempt_id for call in retained.call_args_list),
                         ["att-owner-1", "att-owner-2"])
        self.assertEqual(rewake._read_arm(claim.path)["state"], "waiting")
        other = rewake._read_arm(rewake.arm_path(self.jobs, "att-owner-1"))
        self.assertEqual((other["state"], other["arms"]), ("lapsed", 2))

    def test_a_replaced_owners_wait_goes_on_to_its_successor(self):
        # The launch closes the source's failure notice; the wait that held the source still
        # follows the replacement. Any other closed record ended with another carrier.
        launch = rewake.Launch("att-owner-1", self.jobs, "session-1")
        owing = {"delivery_id": "delivery-" + "a" * 32, "parent_sid": "session-1"}
        for reason, expected in ((rewake.pending_delivery.REPLACEMENT_LAUNCHED, "due"),
                                 ("replacement-consumed", "ended"), (None, "ended")):
            with self.subTest(reason=reason), \
                 mock.patch.object(rewake, "_delivery_owing_row", return_value=owing), \
                 mock.patch.object(rewake.pending_delivery, "read",
                                   return_value={"state": "rejected", "expiry_reason": reason}):
                self.assertEqual(rewake._completion_due(launch), expected)

    def test_an_owner_gate_waiting_for_a_carrier_is_due(self):
        launches = [rewake.Launch("att-owner-1", self.jobs, "session-1"),
                    rewake.Launch("att-owner-2", self.jobs, "session-1")]
        rewake.pending_delivery.record_directory(self.jobs.parent, "session-1").mkdir(
            parents=True, exist_ok=True)
        records = [(self.jobs.parent, "session-1", "delivery-gate",
                    {"state": "pending", "attempt_ids": ["att-owner-2"]})]
        scans = {}
        with mock.patch.object(rewake, "_recipient_key", return_value="session-1"), \
             mock.patch.object(rewake, "_recipient_gate_records", side_effect=lambda _l: records):
            self.assertEqual(rewake._gate_due_attempt(launches, scans), "att-owner-2")
            records[0][3]["state"] = "claimed"
            records[0][3]["claim_deadline_ns"] = time.monotonic_ns() + 10**12
            scans.clear()
            self.assertIsNone(rewake._gate_due_attempt(launches, scans))
            records[0][3]["claim_deadline_ns"] = time.monotonic_ns() - 1
            self.assertIsNone(rewake._gate_due_attempt(launches, scans))  # unchanged, lease still read as live
            scans.clear()
            self.assertEqual(rewake._gate_due_attempt(launches, scans), "att-owner-2")


class BoundaryWaitOverSeveralRowsTest(CarrierOneClaimGateTest):
    """RV-PR1565 required 2: one boundary wait holding several rows must not
    spend its one wake on a finished row whose completion another carrier
    already delivered, and the rows it leaves `lapsed` are armed again while
    that wait still runs (review probe `rv1565_probe.test.py.txt`)."""

    def _rows(self, n):
        self._open_row()
        row = self.jobs.read_text(encoding="utf-8")
        self.jobs.write_text("".join(row.replace("att-owner-1", f"att-owner-{i}") for i in range(1, n + 1)),
                             encoding="utf-8")

    def _arm(self, attempt_id, state):
        claim = rewake.claim_arm(self.jobs, attempt_id, "session-1", fresh=True)
        self.assertIsInstance(claim, rewake.ArmClaim)
        record = rewake._read_arm(claim.path)
        record["holder"] = DEAD_HOLDER      # the hook process that held it has exited
        record["state"] = state
        claim.path.write_text(json.dumps(record), encoding="utf-8")

    def _hook_process_exited(self, *attempt_ids):
        for attempt_id in attempt_ids:
            path = rewake.arm_path(self.jobs, attempt_id)
            record = rewake._read_arm(path)
            record["holder"] = DEAD_HOLDER
            path.write_text(json.dumps(record), encoding="utf-8")

    def _state(self, attempt_id):
        return rewake._read_arm(rewake.arm_path(self.jobs, attempt_id))["state"]

    def _close(self, attempt_id):
        self.assertTrue(D.close_attempt_row(self.jobs, attempt_id, "completed-marker"))
        line = next(line for line in reversed(self.jobs.read_text(encoding="utf-8").splitlines())
                    if f"attempt_id={attempt_id}," in line)
        path = JOIN.materialize_pending_delivery(self.jobs, line.split("\t"))
        self.assertIsNotNone(path)
        return Path(path)

    def _deliver_elsewhere(self, path):
        # The woken turn's in-turn sweep (or a sibling's batch claim) delivered it.
        record = json.loads(path.read_text(encoding="utf-8"))
        rewake.pending_delivery.claim(self.jobs.parent, "session-1", record["delivery_id"],
                                      claim_owner="sweep-sim", lease_seconds=30)
        rewake.pending_delivery.ack(self.jobs.parent, "session-1", record["delivery_id"],
                                    acked_by="sweep-sim")
        self.assertEqual(json.loads(path.read_text(encoding="utf-8"))["state"], "acked")

    def _boundary(self, event, *, meanwhile=None):
        # `meanwhile` runs at the wait's first sleep (work finishing while the session rests);
        # a second sleep means the wait outlived every row it watches.
        sleeps = iter([meanwhile] if meanwhile else [])

        def sleep(_seconds):
            step = next(sleeps, None)
            if step is None:
                raise AssertionError("boundary kept waiting")
            step()

        payload = {"hook_event_name": event, "session_id": "session-1", "source": "resume"}
        stderr = io.StringIO()
        with mock.patch.object(rewake.sys, "stdin", io.StringIO(json.dumps(payload))), \
             mock.patch.object(rewake.sys, "stdout", io.StringIO()), \
             mock.patch.object(rewake.sys, "stderr", stderr), \
             mock.patch.object(rewake, "runtime_ancestry_binding", return_value=self.ANCESTRY), \
             mock.patch.object(rewake, "_retain_completion"), \
             mock.patch.object(rewake, "wait_for_attempt", return_value=("ready", "terminal-quiescent")), \
             mock.patch.object(rewake.time, "sleep", side_effect=sleep):
            return rewake.main(), stderr.getvalue()

    def test_a_row_delivered_elsewhere_leaves_the_stop_wait_on_the_open_row(self):
        self._rows(2)
        self._arm("att-owner-1", "lapsed")       # left lapsed by an earlier boundary wait
        self._arm("att-owner-2", "lapsed")
        self._deliver_elsewhere(self._close("att-owner-1"))
        late = {}
        code, stderr = self._boundary("Stop", meanwhile=lambda: late.update(path=self._close("att-owner-2")))
        self.assertEqual(code, 2)                 # the wake is spent on the open row's completion
        self.assertIn("attempt_id=att-owner-2", stderr)
        self.assertNotIn("attempt_id=att-owner-1", stderr)
        self.assertEqual(json.loads(late["path"].read_text(encoding="utf-8"))["state"], "sent-ambiguous")
        self.assertEqual((self._state("att-owner-1"), self._state("att-owner-2")), ("ended", "ended"))

    def test_rows_lapsed_by_a_live_boundary_wait_are_armed_again_and_the_last_completion_wakes(self):
        self._rows(3)
        for attempt_id in ("att-owner-1", "att-owner-2", "att-owner-3"):
            self._arm(attempt_id, "waiting")      # waiters SIGTERMed with the old Claude process
        self._close("att-owner-1")                # finished while the conversation was closed
        code, stderr = self._boundary("SessionStart")
        self.assertEqual(code, 2)
        self.assertIn("attempt_id=att-owner-1", stderr)
        self.assertEqual([self._state(a) for a in ("att-owner-1", "att-owner-2", "att-owner-3")],
                         ["ended", "lapsed", "lapsed"])
        # That hook process (this one) still lives: a rest it lapsed is not `held-live`.
        again = rewake.claim_arm(self.jobs, "att-owner-2", "session-1", fresh=False)
        self.assertIsInstance(again, rewake.ArmClaim)
        self.assertEqual(rewake._read_arm(again.path)["arms"], 3)
        self._hook_process_exited("att-owner-2", "att-owner-3")
        self._deliver_elsewhere(self._close("att-owner-2"))   # the woken turn's sweep shows it
        late = {}
        code, stderr = self._boundary("Stop", meanwhile=lambda: late.update(path=self._close("att-owner-3")))
        self.assertEqual(code, 2)                 # the session rests; row 3's completion wakes it
        self.assertIn("attempt_id=att-owner-3", stderr)
        self.assertEqual(json.loads(late["path"].read_text(encoding="utf-8"))["state"], "sent-ambiguous")
        self.assertEqual((self._state("att-owner-2"), self._state("att-owner-3")), ("ended", "ended"))


class SettledArmClaimLoopTest(unittest.TestCase):
    """A settled arm (`ended`, or `arms` at the limit) refuses before the ledger lock.

    2026-11-17: every ended arm of a long session re-took the shared `rewake-arms/.lock`
    and re-read the registry row and lineage under it (~40ms each), so one hook held the
    lock ~700 times for ~23s of CPU and the session's other hooks queued behind it."""

    PAYLOAD = {"hook_event_name": "PostToolUse", "tool_name": "Bash", "session_id": "session-1",
               "tool_input": {"command": "true"}, "tool_response": {"stdout": "", "stderr": ""}}

    def _fixture(self, settled: int, *, live: bool = True) -> Path:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        tmp = Path(temporary.name)
        jobs = tmp / "jobs.log"
        row = DispatchOwnerRewakeTest.row
        rows = [row(attempt_id=f"att-done-{i}", status="done", age_seconds=300 + i) for i in range(1, settled + 1)]
        if live:
            rows.append(row(attempt_id="att-lapsed", status="done", age_seconds=120))
            rows.append(row(attempt_id="att-fresh", status="open", age_seconds=0))
        jobs.write_text("".join(rows), encoding="utf-8")

        def arm(attempt_id: str, **fields) -> None:
            path = rewake.arm_path(jobs, attempt_id)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps({"schema": 1, "attempt_id": attempt_id, "session_id": "session-1",
                                        "holder": DEAD_HOLDER, "gate_delivery_id": None, **fields}), encoding="utf-8")

        for i in range(1, settled + 1):
            if i % 2 == 0:
                arm(f"att-done-{i}", state="ended", arms=1)
            else:
                arm(f"att-done-{i}", state="lapsed", arms=rewake.ARM_LIMIT)
        if live:
            arm("att-lapsed", state="lapsed", arms=1)
        environment = mock.patch.dict(os.environ, {
            "AGENT_DISPATCH_JOBS": str(jobs), "XDG_STATE_HOME": str(tmp / "state"), "HOME": str(tmp / "home")},
            clear=False)
        environment.start()
        self.addCleanup(environment.stop)
        child = mock.patch.dict(os.environ)
        child.start()
        self.addCleanup(child.stop)
        os.environ.pop("AGENT_DISPATCH_CHILD", None)
        return jobs

    @staticmethod
    def _counted(call):
        with mock.patch.object(rewake, "claim_arm", wraps=rewake.claim_arm) as claims, \
                mock.patch.object(rewake, "_row_metadata", wraps=rewake._row_metadata) as metadata, \
                mock.patch.object(rewake.seat_handover, "owns", wraps=rewake.seat_handover.owns) as owns:
            result = call()
        # The scan (`_session_owner_states`) passes a shared `read_context` to `owns` for every
        # row; that cost is bounded by #935 and follows the row count. The lock path
        # (`_handed_to`, `_reclaim_refusal`) passes none, and that is what must not grow.
        lock_path_owns = sum(1 for c in owns.call_args_list if c.kwargs.get("read_context") is None)
        return result, (claims.call_count, metadata.call_count, lock_path_owns)

    def test_settled_arms_take_no_lock_or_lineage_read_however_many_on_a_bash_call(self) -> None:
        counts, armed = {}, {}
        for settled in (2, 20):
            self._fixture(settled)
            first, counts[settled] = self._counted(lambda: rewake.registry_launch(dict(self.PAYLOAD)))
            self.assertIsInstance(first, tuple)
            self.assertEqual((first[0].attempt_id, first[0].armed), ("att-lapsed", "registry-rearm"))
            second = rewake.registry_launch(dict(self.PAYLOAD))   # this live process now holds the lapsed arm
            self.assertIsInstance(second, tuple)
            armed[settled] = (second[0].attempt_id, second[0].armed, second[1].arms)
        self.assertEqual(counts[2], counts[20])
        self.assertEqual(counts[20][0], 1, "only the lapsed row is claimed under the lock")
        self.assertEqual(armed[2], ("att-fresh", "registry", 1))
        self.assertEqual(armed[20], ("att-fresh", "registry", 1))

    def test_settled_arms_take_no_lock_or_lineage_read_however_many_at_a_turn_end(self) -> None:
        counts, taken = {}, {}
        for settled in (2, 20):
            self._fixture(settled)
            seen: list = []

            def first_due(claims):
                seen.extend(claims)
                return claims[0]

            with mock.patch.object(rewake, "_first_due", side_effect=first_due):
                result, counts[settled] = self._counted(
                    lambda: rewake.boundary_launch({"hook_event_name": "Stop", "session_id": "session-1"}))
            self.assertIsInstance(result, tuple)
            taken[settled] = {launch.attempt_id: launch.armed for launch, _claim in seen}
        self.assertEqual(counts[2], counts[20])
        self.assertEqual(counts[20][0], 2, "only the lapsed and the fresh row are claimed under the lock")
        for settled in (2, 20):
            self.assertEqual(taken[settled], {"att-lapsed": "registry-rearm", "att-fresh": "registry"})

    def test_a_session_with_only_settled_arms_still_gets_the_same_refusal(self) -> None:
        for settled in (2, 20):
            self._fixture(settled, live=False)
            for call in (lambda: rewake.registry_launch(dict(self.PAYLOAD)),
                         lambda: rewake.boundary_launch({"hook_event_name": "Stop", "session_id": "session-1"})):
                with self.subTest(settled=settled):
                    result, counts = self._counted(call)
                    self.assertIsInstance(result, rewake.ArmRefusal)
                    self.assertIn(result.reason, {"ended", "exhausted"})
                    self.assertEqual(counts, (0, 0, 0))


class RegistryScanChildTest(unittest.TestCase):
    """The registry scan runs in a forked child and only its rows come back.

    2026-12-22: the scan unfolded a 54MB registry inside the hook, and each of 36 waiting
    hooks kept ~350MB for as long as its attempt ran."""

    STATUSES = rewake.RECEIPT_ROW_STATUSES

    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.jobs = self.root / "jobs.log"
        environment = mock.patch.dict(os.environ, {
            "AGENT_DISPATCH_JOBS": str(self.jobs), "XDG_STATE_HOME": str(self.root / "state"),
            "HOME": str(self.root / "home")})
        environment.start()
        self.addCleanup(environment.stop)
        os.environ.pop("AGENT_DISPATCH_CHILD", None)
        # One clock for both scans, so the ages compare exactly.
        clock = mock.patch.object(rewake.time, "time", return_value=time.time())
        clock.start()
        self.addCleanup(clock.stop)
        self.forked: list[int] = []
        real_fork = os.fork

        def fork():
            pid = real_fork()
            if pid:
                self.forked.append(pid)
            return pid

        forks = mock.patch.object(rewake.os, "fork", side_effect=fork)
        forks.start()
        self.addCleanup(forks.stop)
        self.real_scan = rewake._session_owner_states
        self.descriptors = len(os.listdir("/proc/self/fd"))

    def scans(self, in_child=None):
        """Record scans made by this process; a forked child runs `in_child` first."""
        here, parent = [], os.getpid()

        def scan(*args):
            if os.getpid() == parent:
                here.append(args)
            elif in_child is not None:
                in_child()
            return self.real_scan(*args)

        return here, mock.patch.object(rewake, "_session_owner_states", side_effect=scan)

    def assert_nothing_left(self, children: int = 1) -> None:
        self.assertEqual(len(self.forked), children)
        for pid in self.forked:
            with self.assertRaises(ChildProcessError):
                os.waitpid(pid, os.WNOHANG)
        self.assertEqual(len(os.listdir("/proc/self/fd")), self.descriptors)
        self.forked.clear()

    def write_mixed_registry(self) -> None:
        row = DispatchOwnerRewakeTest.row
        rows = [row(attempt_id=f"att-mine-{n}-" + "x" * 200, age_seconds=n / 7) for n in range(500)]
        rows += [
            row(attempt_id="att-foreign", parent_sid="session-2"),
            row(attempt_id="att-twice", status="open", age_seconds=900),
            row(attempt_id="att-twice", status="done", age_seconds=800),
            row(attempt_id="att-reopened", status="done", age_seconds=700),
            row(attempt_id="att-reopened", status="cancelled", age_seconds=600),
            row(attempt_id="att-depth-2", dispatch_depth="2"),
            row(attempt_id="att-bad-stamp").replace("20", "??", 1),
            "short\tline\n", "\n", "a\tb\tc\td\te\tno-metadata\n",
        ]
        broken = row(attempt_id="att-broken-text", age_seconds=5).encode().replace(b"/repo", b"/r\xff\xfepo", 1)
        self.jobs.write_bytes("".join(rows).encode() + broken + b"\xc3(\topen\t\xff\n"
                              + row(attempt_id="att-cut").encode()[:-40])

    def test_the_child_hands_back_exactly_the_rows_of_a_scan_made_here(self) -> None:
        self.write_mixed_registry()
        for session in ("session-1", "session-2", "session-none"):
            with self.subTest(session=session):
                expected = self.real_scan(self.jobs, session, self.STATUSES)
                here, scan = self.scans()
                with scan:
                    rows = rewake._session_owner_states_in_child(self.jobs, session, self.STATUSES)
                self.assertEqual(rows, expected)
                self.assertEqual([tuple(map(type, row)) for row in rows],
                                 [tuple(map(type, row)) for row in expected])
                self.assertEqual(here, [], "the waiting process scanned the registry itself")
                self.assert_nothing_left()
        mine = {attempt: status for attempt, _age, status
                in self.real_scan(self.jobs, "session-1", self.STATUSES)}
        self.assertEqual(len(mine), 502)  # more than one pipe buffer of rows
        self.assertEqual((mine["att-twice"], mine["att-broken-text"]), ("done", "open"))

    def test_an_empty_missing_or_linked_registry_answers_as_before(self) -> None:
        target = self.root / "target.log"
        target.write_text(DispatchOwnerRewakeTest.row(), encoding="utf-8")
        for name, prepare in (("missing", lambda: None), ("empty", self.jobs.touch),
                              ("linked", lambda: (self.jobs.unlink(), self.jobs.symlink_to(target)))):
            with self.subTest(name):
                prepare()
                here, scan = self.scans()
                with scan:
                    self.assertEqual(
                        rewake._session_owner_states_in_child(self.jobs, "session-1", self.STATUSES), [])
                self.assertEqual(here, [])
                self.assert_nothing_left()

    def test_every_arming_path_scans_in_the_child(self) -> None:
        bash = dict(SettledArmClaimLoopTest.PAYLOAD)
        for name, call in (
            ("registry", lambda: rewake.registry_launch(bash)),
            ("boundary", lambda: rewake.boundary_launch({"hook_event_name": "Stop", "session_id": "session-1"})),
        ):
            with self.subTest(name):
                attempt = f"att-{name}"
                self.jobs.write_text(DispatchOwnerRewakeTest.row(attempt_id=attempt), encoding="utf-8")
                here, scan = self.scans()
                with scan:
                    launch, claim = call()
                self.assertEqual((launch.attempt_id, launch.armed, claim.arms), (attempt, "registry", 1))
                self.assertEqual(here, [])
                self.assert_nothing_left()
        here, scan = self.scans()
        with scan:
            age = rewake.receipt_row_age(rewake.Launch("att-boundary", self.jobs, "session-1"))
        self.assertIsNotNone(age)
        self.assertEqual(here, [])
        self.assert_nothing_left()

    def test_no_pipe_or_no_fork_scans_here(self) -> None:
        self.write_mixed_registry()
        expected = self.real_scan(self.jobs, "session-1", self.STATUSES)
        for name in ("pipe", "fork"):
            with self.subTest(name):
                here, scan = self.scans()
                with scan, mock.patch.object(rewake.os, name, side_effect=OSError(11, "unavailable")):
                    rows = rewake._session_owner_states_in_child(self.jobs, "session-1", self.STATUSES)
                self.assertEqual(rows, expected)
                self.assertEqual(len(here), 1)
                self.assert_nothing_left(children=0)

    def test_a_failed_read_or_a_child_that_dies_or_stays_silent_scans_here(self) -> None:
        self.write_mixed_registry()
        expected = self.real_scan(self.jobs, "session-1", self.STATUSES)

        def cut_short():
            # The answer's own descriptor is the newest pipe this child holds.
            writer = max(int(fd) for fd in os.listdir("/proc/self/fd")
                         if os.path.exists(f"/proc/self/fd/{fd}")
                         and os.readlink(f"/proc/self/fd/{fd}").startswith("pipe:"))
            os.write(writer, b'[["att-mine-1", 1.0, "open"], ["att-')
            os._exit(0)

        for name, in_child, patch in (
            ("killed", lambda: os.kill(os.getpid(), 9), contextlib.nullcontext()),
            ("cut-short", cut_short, contextlib.nullcontext()),
            ("silent", lambda: time.sleep(60), mock.patch.object(rewake, "HOLD_MAX_SECONDS", 0.3)),
            ("read-error", None, mock.patch.object(rewake.select, "select", side_effect=OSError(5, "io"))),
        ):
            with self.subTest(name):
                here, scan = self.scans(in_child)
                started = time.monotonic()
                with scan, patch:
                    rows = rewake._session_owner_states_in_child(self.jobs, "session-1", self.STATUSES)
                self.assertLess(time.monotonic() - started, 30, "waited for a silent child")
                self.assertEqual(rows, expected)
                self.assertEqual(len(here), 1)
                self.assert_nothing_left()

    def test_a_scan_that_raises_raises_the_same_error_here_and_prints_nothing(self) -> None:
        self.jobs.write_text(DispatchOwnerRewakeTest.row(), encoding="utf-8")
        with mock.patch.object(rewake.seat_handover, "owns", side_effect=RuntimeError("lineage broke")), \
                tempfile.TemporaryFile() as captured:
            saved = os.dup(2)
            try:
                os.dup2(captured.fileno(), 2)
                with self.assertRaisesRegex(RuntimeError, "lineage broke"):
                    rewake._session_owner_states_in_child(self.jobs, "session-1", self.STATUSES)
            finally:
                os.dup2(saved, 2)
                os.close(saved)
            captured.seek(0)
            self.assertEqual(captured.read(), b"")
        self.assert_nothing_left()

    def test_an_open_wait_holds_no_registry_view_or_lineage_and_a_closed_run_keeps_them(self) -> None:
        cache = rewake.dispatch_registry_cache
        self.jobs.write_text(DispatchOwnerRewakeTest.row(), encoding="utf-8")
        launch = rewake.Launch("att-owner-1", self.jobs, "session-1")
        store = mock.Mock()
        held: list[tuple[int, int]] = []
        lineage = rewake.seat_handover._LINEAGE_GRAPH_CACHE
        lineage.clear()
        cache.clear_cache()
        self.addCleanup(lineage.clear)
        self.addCleanup(cache.clear_cache)

        def child(status):
            return {"state": "pending", "children": [{"status": status}]}

        with mock.patch.object(rewake.peer_obligations, "ObligationStore", return_value=store), \
                mock.patch.object(rewake.peer_obligations, "ensure_normal_runner", return_value=True), \
                mock.patch.object(rewake.shared_readiness, "wake_runner"), \
                mock.patch.object(rewake, "ensure_completion_record"), \
                mock.patch.object(rewake.shared_readiness, "current_result", side_effect=[
                    None, child("open"), child("done"), {"state": "ready", "children": []}]), \
                mock.patch.object(rewake.time, "sleep", side_effect=lambda _seconds: held.append(
                    (cache.metrics_snapshot()["cache_entries"], len(lineage)))):
            def read():
                row = rewake.current_attempt_row(self.jobs, "att-owner-1")
                return row, rewake.seat_handover.owns(row.metadata, "session-1", self.jobs)

            before = read()
            self.assertIs(before[1], True)
            self.assertEqual((cache.metrics_snapshot()["cache_entries"], len(lineage)), (1, 1))

            def probe():
                self.assertEqual(read(), before)
                return False

            self.assertEqual(rewake._wait_for_shared_attempt(launch, gate_probe=probe),
                             ("ready", "terminal-quiescent"))
        self.assertEqual(held, [(0, 0), (0, 0), (1, 1)])


class ParentClosedOwnerWakeTest(unittest.TestCase):
    """RV-PR1881 🔴1: a parent's full close of a watched owner is a terminal wake."""

    def test_parent_closed_owner_wakes_once_and_its_arm_ends_on_every_harness(self) -> None:
        spec = importlib.util.spec_from_file_location(
            "rewake_parent_close_fixture", ROOT / "utilities" / "route_parent_close.test.py")
        fixtures = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = fixtures
        spec.loader.exec_module(fixtures)
        # A Claude parent waits on an owner of any harness through this one carrier.
        for harness in ("claude", "codex", "opencode"):
            with self.subTest(harness=harness):
                fixture = fixtures.ParentCloseTest()
                fixture.setUp()
                try:
                    (meta, *_), = list(fixture.full_stop_fixture("owner", harness, "claude-parent-runtime"))
                    aid = meta["attempt_id"]
                    claim = rewake.claim_arm(fixture.jobs, aid, "fixture-parent", fresh=True)
                    self.assertIsInstance(claim, rewake.ArmClaim)
                    closed = subprocess.run([sys.executable, str(ROOT / "utilities" / "capability-route.py"),
                        "close", "--route", fixture.route["route_id"], "--summary", "fixture only",
                        "--stop-resources"], cwd=fixture.base, capture_output=True, text=True, timeout=60)
                    self.assertEqual(json.loads(closed.stdout)["state"], "cancelled", closed.stderr)
                    launch = rewake.Launch(aid, fixture.jobs, "fixture-parent")
                    state, message = rewake.classified_receipt(launch, "ready", "terminal-complete", ROOT)
                    self.assertEqual(state, "cancelled", message)
                    self.assertIn("reason=cancelled-by-parent required_action=advance-completed", message)
                    self.assertIn("Parent-requested close has settled", message)
                    self.assertNotIn("requires attention", message)
                    stdout, stderr = io.StringIO(), io.StringIO()
                    with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
                        code = rewake._emit_with_gates_locked(launch, claim, state, message, block=False)
                    self.assertEqual(code, 2, "a terminal receipt wakes a resting session")
                    self.assertIn("Parent-requested close has settled", stderr.getvalue())
                    self.assertEqual(rewake._read_arm(rewake.arm_path(fixture.jobs, aid))["state"], "ended")
                    # The next turn end and a new session start see the row and leave it settled.
                    self.assertIn(aid, [row[0] for row in rewake._session_owner_states(
                        fixture.jobs, "fixture-parent", rewake.RECEIPT_ROW_STATUSES)])
                    for event in ("Stop", "SessionStart"):
                        armed = rewake.boundary_launch({"hook_event_name": event, "session_id": "fixture-parent"})
                        self.assertNotIsInstance(armed, tuple, event)
                        self.assertEqual(rewake._read_arm(rewake.arm_path(fixture.jobs, aid))["arms"], 1)
                finally:
                    fixture.doCleanups()


# These subclasses reuse the parent's fixture for their own tests and override none of its
# setUp, tearDown, class attributes or helpers: the inherited tests would only run again.
for _klass, _parent in (
    (LosingCarrierLeavesGatesTest, CarrierOneClaimGateTest),
    (ReopenedConversationWakeTest, CarrierOneClaimGateTest),
    (BoundaryWaitOverSeveralRowsTest, CarrierOneClaimGateTest),
):
    for _name in dir(_parent):
        if _name.startswith("test") and callable(getattr(_parent, _name)) and _name not in _klass.__dict__:
            setattr(_klass, _name, None)
del _klass, _parent, _name  # a module-level class alias would be collected again


if __name__ == "__main__":
    # Unit fixtures exercise records without observers racing their cleanup;
    # runner startup is exercised by peer_obligations.test.py.
    with mock.patch.object(rewake.peer_obligations, "ensure_normal_runner", return_value=True):
        unittest.main()
