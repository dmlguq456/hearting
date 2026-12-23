#!/usr/bin/env python3
"""Replacement, release-pinning and re-exec starts through real, isolated wrappers.

Split from execution_access_owner_start.test.py, which keeps the shared fixture,
so the two halves run on separate CI shards. Substitutions are the same: the
model payload, runtime bootstrap/observations and frame readiness are replaced;
route/request validation, registration, fencing, spawning and grant I/O are real.
"""
from __future__ import annotations
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])

from contextlib import ExitStack
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import time
import unittest
from unittest import mock

import route_identity
from owner_route_binding import current_owner_route
from split_module_fixture import patch_split
from work_start import capture_request_context

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(ROOT / "tools"))
from fixture_processes import unique_attempt_id  # noqa: E402


def load_module(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


FIXTURE = load_module("owner_grant_start_fixture", HERE / "execution_access_owner_start.test.py")


class OwnerGrantReplacementStartTest(FIXTURE.OwnerGrantStartFixture):
    def test_two_blocked_corrections_spawn_the_exact_final_replacement_once_on_each_adapter(self):
        import dispatch_owner_input as owner_input
        import dispatch_replacement as replacement

        self.env["CLAUDE_SESSION_ID"] = "fixture-parent-session"
        self.worker.write_text(
            "import os,pathlib,sys,time\n"
            "marker=pathlib.Path(sys.argv[1]); release=pathlib.Path(sys.argv[2])\n"
            "with (marker.parent/'spawn-ledger').open('a') as ledger:\n"
            " ledger.write(marker.name.removesuffix('.started')+'\\t'+str(os.getpid())+'\\n')\n"
            "marker.write_text(str(os.getpid()))\n"
            "while not release.exists(): time.sleep(.01)\n")

        for adapter in ("codex", "claude", "opencode"):
            with self.subTest(adapter=adapter):
                route = self.route(adapter)
                external_read = self.root / (adapter + "-external-read")
                external_read.mkdir()
                request = self.request(adapter + "-lineage", read_roots=(external_read,))
                origin = unique_attempt_id("att-" + hashlib.sha256((adapter + "-blocked-origin").encode()).hexdigest()[:32])
                corrections = {}
                starts = []

                first_start, first_output = self.start(
                    adapter, origin, request, route=route, capture_native=True)
                self.assertEqual(first_start, 0, first_output)
                self.assertIn("started=1", first_output)
                _origin_fields, origin_row = self.row(origin)
                origin_pid = (self.root / (origin + ".started")).read_text()
                self.assertTrue(origin_row["pid"])
                self.assertEqual(sum(line.startswith(origin + "\t") for line in
                                     (self.root / "spawn-ledger").read_text().splitlines()), 1)
                self.assertIn(f"{origin}\t{origin_pid}",
                              (self.root / "spawn-ledger").read_text().splitlines())
                signatures = [self._assert_replacement_launch_evidence(adapter, origin, external_read)]

                parent_env = dict(self.env)
                def launch_replacement(command, *, env=None, **_kwargs):
                    self.assertEqual(Path(command[1]), ROOT / "utilities/dispatch-owner.py")
                    def option(name):
                        return command[command.index(name) + 1]
                    predecessor = option("--automatic-retry-of")
                    attempt = option("--attempt-id")
                    prompt_file = Path(option("--prompt-file"))
                    self.assertEqual(Path(option("--route-evidence")), route[0])
                    self.assertEqual(Path(option("--jobs")), self.jobs)
                    self.assertEqual(Path(option("--execution-access-file")), request)
                    result, output = self.start(
                        adapter, attempt, request, route=route,
                        automatic_retry_of=predecessor, prompt_file=prompt_file,
                        runtime_env=env, slug=option("--slug"), capture_native=True)
                    self.assertEqual(result, 0, output)
                    self.assertIn("started=1", output)
                    rendered_prompt = next(
                        Path(line.split("=", 1)[1]) for line in output.splitlines()
                        if line.startswith("prompt_file=")
                    )
                    self.assertIn(corrections[predecessor],
                                  rendered_prompt.read_text(encoding="utf-8"))
                    _fields, row = self.row(attempt)
                    self.assertEqual(row["automatic_retry_of"], predecessor)
                    self.assertEqual(row["harness"], adapter)
                    self.assertTrue(row["pid"])
                    ledger_rows = (self.root / "spawn-ledger").read_text().splitlines()
                    self.assertIn(f"{attempt}\t{(self.root / (attempt + '.started')).read_text()}",
                                  ledger_rows)
                    starts.append((attempt, predecessor, prompt_file))
                    signatures.append(self._assert_replacement_launch_evidence(
                        adapter, attempt, external_read))
                    return subprocess.CompletedProcess(command, result, output, "")

                def advance(attempt):
                    with mock.patch.dict(os.environ, parent_env, clear=True):
                        with mock.patch("dispatch_capacity_evidence.harness_hold", return_value=None):
                            with mock.patch.object(replacement, "_reuse_snapshot", return_value={
                                    "completed": [], "cycle_id": "cyc-fixture",
                                    "producer_id": "prod-fixture", "gate_releases": []}):
                                return replacement.advance(
                                    self.jobs, attempt, run=launch_replacement, resume_capacity=True)

                self._end_blocked_and_correct(
                    adapter, origin, "approved: start full run", "answer-origin")
                corrections[origin] = "approved: start full run"
                first_result = advance(origin)
                self.assertEqual(len(starts), 1, first_result)
                self.assertIn("record", first_result, first_result)
                first_record = first_result["record"]
                first = first_record["replacement_attempt_id"]
                self.assertEqual(first_result["attempt_id"], first, first_result)
                self.assertEqual(first_record["original_attempt_id"], origin)
                self.assertEqual(first_record["proof"]["death_kind"], replacement.CORRECTED)
                self.assertEqual(len(starts), 1)
                self._end_blocked_and_correct(
                    adapter, first, "approved: continue phase two", "answer-first")
                corrections[first] = "approved: continue phase two"
                second_result = advance(first)
                self.assertEqual(len(starts), 2, second_result)
                self.assertIn("record", second_result, second_result)
                second_record = second_result["record"]
                second = second_record["replacement_attempt_id"]
                self.assertEqual(second_result["attempt_id"], second, second_result)
                self.assertEqual(second_record["original_attempt_id"], first)
                self.assertEqual(second_record["proof"]["death_kind"], replacement.CORRECTED)
                self.assertEqual(len(starts), 2)
                self.assertEqual(starts[0][1], origin)
                self.assertEqual(starts[1][1], first)

                for predecessor, record in ((origin, first_record), (first, second_record)):
                    _fields, source = self.row(predecessor)
                    self.assertEqual(replacement.source_binding(self.jobs, source),
                                     (record["family_id"], record["replacement_attempt_id"],
                                      replacement._digest(record)))
                    _child_fields, child = self.row(record["replacement_attempt_id"])
                    self.assertEqual(child["replacement_original_attempt_id"], predecessor)
                    self.assertEqual(child["replacement_family_id"], record["family_id"])
                    self.assertEqual(child["replacement_claim_digest"], replacement._digest(record))
                    self.assertEqual(child["automatic_retry_of"], predecessor)
                    self.assertEqual(replacement.claim(self.jobs, predecessor), record)

                effective, lineage = replacement.effective_attempts(self.jobs, {origin})
                self.assertEqual(effective, {second})
                self.assertEqual(len(lineage), 1)
                self.assertEqual(lineage[0]["original_attempt_id"], origin)
                self.assertEqual(lineage[0]["replacement_attempt_id"], second)
                self.assertEqual(lineage[0]["family_id"], first_record["family_id"])
                self.assertEqual(signatures[0], signatures[1])
                self.assertEqual(signatures[1], signatures[2])

                ledger = self.root / "spawn-ledger"
                before_duplicate = ledger.read_text(encoding="utf-8").splitlines()
                counts = {attempt: sum(line.split("\t", 1)[0] == attempt
                                       for line in before_duplicate)
                          for attempt in (origin, first, second)}
                self.assertEqual(counts, {origin: 1, first: 1, second: 1})
                final_pid = (self.root / (second + ".started")).read_text()
                self.assertTrue(self.row(second)[1]["pid"])
                self.assertIn(f"{second}\t{final_pid}", before_duplicate)

                calls_before = len(starts)
                replayed = advance(origin)
                self.assertIn(replayed["state"], {"running", "reused"}, replayed)
                self.assertEqual(replayed["attempt_id"], second)
                self.assertEqual(len(starts), calls_before)
                with mock.patch.object(replacement, "_reuse_snapshot", return_value={
                        "completed": [], "cycle_id": "cyc-fixture",
                        "producer_id": "prod-fixture", "gate_releases": []}):
                    duplicate, duplicate_output = self.start(
                        adapter, second, request, route=route, automatic_retry_of=first,
                        prompt_file=starts[1][2], capture_native=True)
                self.assertNotEqual(duplicate, 0, duplicate_output)
                self.assertIn("child_spawned=0", duplicate_output)
                self.assertEqual(ledger.read_text(encoding="utf-8").splitlines(), before_duplicate)
                self.assertEqual((self.root / (second + ".started")).read_text(), final_pid)
                after_duplicate = replacement.effective_attempts(self.jobs, {origin})
                self.assertEqual(after_duplicate, (effective, lineage))

    # #1510: a Claude owner sealed on release vA (before task-branch publication was granted to
    # an unscoped route) is replaced on release vB, which would compute a longer allow list.
    def _release_move_lineage(self, *, dies=False):
        import commit_policy
        import dispatch_replacement as replacement

        releases = self.root / "managed" / "releases"
        va, vb = releases / "vA", releases / "vB"
        self.make_release_fixture(va)
        self.make_release_fixture(vb)
        va, vb = va.resolve(), vb.resolve()
        wrapper = self.wrappers["claude"]
        # A worktree that may publish its task branch: an origin and a task branch at HEAD.
        bare = self.root / "origin.git"
        subprocess.run(["git", "init", "--bare", "-q", str(bare)], check=True)
        for args in (("remote", "add", "origin", str(bare)), ("checkout", "-q", "-b", "task-1510")):
            subprocess.run(["git", "-C", str(self.worktree), *args], check=True)
        output_dir = self.artifacts / "campaigns" / "fixture" / "cycle" / "artifacts"
        output_dir.mkdir(parents=True)
        self.env["AGENT_ARTIFACT_OUTPUT_DIR"] = str(output_dir)
        self.env["CLAUDE_SESSION_ID"] = "fixture-parent-session"
        self.worker.write_text(
            "import os,pathlib,sys,time\n"
            "marker=pathlib.Path(sys.argv[1]); release=pathlib.Path(sys.argv[2])\n"
            "pathlib.Path(sys.argv[1] + '.ctx').write_text("
            "os.environ.get('AGENT_OWNER_RUNTIME_PERMISSION_CONTEXT', ''))\n"
            "marker.write_text(str(os.getpid()))\n"
            "while not release.exists(): time.sleep(.01)\n")
        route = self.route("claude")
        external_read = self.root / "external-read"
        external_read.mkdir()
        request = self.request("release-move", read_roots=(external_read,))

        # Before #1438 only a sealed `complete` scope published; the route here is unscoped.
        def sealed_scope_only(route_record):
            version = route_record.get("entry_scope_contract_version")
            return (type(version) is int and version == 1
                    and route_record.get("entry_execution_scope") == "complete")

        def on_release(release, *, publish_rule=None):
            stack = ExitStack()
            for context in (
                    mock.patch.object(wrapper.WRAPPER_COMMON, "select_execution_root", return_value=release),
                    patch_split(wrapper, "ROOT", release),
                    mock.patch.object(replacement, "ROOT", release)):
                stack.enter_context(context)
            if publish_rule is not None:
                stack.enter_context(mock.patch.object(
                    commit_policy, "_entry_scope_allows_publication", side_effect=publish_rule))
            return stack

        origin = "att-" + hashlib.sha256(b"release-move-origin").hexdigest()[:32]
        self.env["AGENT_HOME"] = str(va)
        with on_release(va, publish_rule=sealed_scope_only):
            status, output = self.start("claude", origin, request, route=route, capture_native=True)
        self.assertEqual(status, 0, output)
        self.assertIn("started=1", output)
        _fields, origin_row = self.row(origin)
        self.assertEqual(origin_row["launch_home"], str(va))
        sealed = replacement.launch_input(self.jobs, origin, origin_row)
        self.assertEqual(sealed["launch_home"], str(va))
        sealed_rules = sealed["applied_permissions"]["claude"]["allowed_tools"]
        self.assertTrue(any(rule.startswith(f"Bash(python3 {va}/utilities/") for rule in sealed_rules))
        self.assertFalse(any("git push" in rule or "gh pr" in rule for rule in sealed_rules))
        if dies:
            self._die(origin)
        else:
            self._end_blocked_and_correct("claude", origin, "approved: continue the work", "answer-origin")

        def advance(attempt, *, release, launches, carried=None):
            parent_env = dict(self.env, AGENT_HOME=str(release))

            def launch(command, *, env=None, **_kwargs):
                def option(name):
                    return command[command.index(name) + 1]
                attempt_id = option("--attempt-id")
                # The replacement launcher rebinds the route's artifact cycle; this unscoped
                # fixture route has none, so name the output directory the owner publishes under.
                launch_env = {**(env or {}), "AGENT_ARTIFACT_OUTPUT_DIR": str(output_dir)}
                with on_release(release):
                    result, text = self.start(
                        "claude", attempt_id, request, route=route,
                        automatic_retry_of=option("--automatic-retry-of"),
                        prompt_file=Path(option("--prompt-file")), runtime_env=launch_env,
                        slug=option("--slug"), capture_native=True)
                launches.append((attempt_id, result, text))
                return subprocess.CompletedProcess(command, result, text, "")

            with mock.patch.dict(os.environ, parent_env, clear=True):
                with mock.patch("dispatch_capacity_evidence.harness_hold", return_value=None):
                    with mock.patch.object(replacement, "_reuse_snapshot", return_value={
                            "completed": [], "cycle_id": "cyc-fixture",
                            "producer_id": "prod-fixture", "gate_releases": []}):
                        with on_release(release):
                            return replacement.advance(
                                self.jobs, attempt, run=launch, resume_capacity=True)

        return {"va": va, "vb": vb, "origin": origin, "sealed_rules": sealed_rules, "on_release": on_release,
                "advance": advance, "external_read": external_read, "route": route,
                "output_dir": output_dir}

    def test_claude_owner_replacement_after_a_release_move_keeps_the_sealed_allow_list(self):
        import commit_policy
        import dispatch_replacement as replacement
        import route_authority
        from types import SimpleNamespace

        fixture = self._release_move_lineage()
        va, vb, origin = fixture["va"], fixture["vb"], fixture["origin"]
        launches = []
        result = fixture["advance"](origin, release=vb, launches=launches)
        self.assertEqual([(attempt, status) for attempt, status, _ in launches[:1]],
                         [(result["attempt_id"], 0)], [text for *_x, text in launches])
        self.assertIn("record", result, result)
        replaced = result["attempt_id"]
        self.assertEqual(result["record"]["original_attempt_id"], origin)
        _fields, row = self.row(replaced)
        self.assertEqual(row["automatic_retry_of"], origin)
        self.assertEqual(row["launch_home"], str(vb))
        self.assertTrue(row["pid"])

        # The replacement is sealed with the predecessor's list, its release moved to vB.
        _fields, origin_row = self.row(origin)
        origin_input = replacement.launch_input(self.jobs, origin, origin_row)
        replaced_input = replacement.launch_input(self.jobs, replaced, row)
        carried = replaced_input["applied_permissions"]["claude"]["allowed_tools"]
        self.assertEqual(carried, [rule.replace(f"{va}/", f"{vb}/") for rule in fixture["sealed_rules"]])
        self.assertEqual(len(carried), len(fixture["sealed_rules"]))
        self.assertFalse(any("git push" in rule or "gh pr" in rule for rule in carried))
        self.assertFalse(any(str(va) in rule for rule in carried))
        self.assertTrue(any(f"{vb}/utilities/" in rule for rule in carried))
        self.assertEqual(
            route_authority.granted_permissions(origin_input["applied_permissions"], va)["claude"],
            route_authority.granted_permissions(replaced_input["applied_permissions"], vb)["claude"])
        # The native launch and the seal agree, and everything else is the same grant.
        self._assert_replacement_launch_evidence("claude", replaced, fixture["external_read"])
        self.assertEqual(list(self.native_settings[replaced]["claude"]["allowed_tools"]), carried)
        # Publication is withheld on this lineage, and the network that follows it with it.
        effective = json.loads(Path(row["execution_access_effective_file"]).read_text())
        self.assertFalse(effective["network_allowed"])
        # Control: this worktree may publish, so the release's own computation would have added
        # the publication rules the sealed lineage never held.
        with mock.patch.dict(os.environ, dict(self.env, AGENT_HOME=str(vb)), clear=True):
            scope = commit_policy.task_publish_scope(SimpleNamespace(
                worker_type="owner", dispatch_depth=1, worktree=str(self.worktree),
                route_file=str(fixture["route"][0]), route_id=fixture["route"][1]["route_id"],
                route_hash=fixture["route"][1]["route_hash"]))
        self.assertEqual(scope["branch"], "task-1510")

        # Every supervised turn of the replacement holds the same list.
        context = json.loads((self.root / (replaced + ".started.ctx")).read_text())
        self.assertEqual(context["carried_allowed_tools"], carried)
        self.assertEqual(context["agent_home"], str(vb))
        supervisor = load_module("release_move_session_supervisor",
                                 ROOT / "utilities/claude-session-supervisor.py")
        turn = SimpleNamespace(runtime_harness="claude", parent_attempt_id=replaced,
                               worktree=str(self.worktree), allowed_tool=[], permission_mode="")
        env = dict(self.env, AGENT_OWNER_RUNTIME_PERMISSION_CONTEXT=json.dumps(context),
                   AGENT_OWNER_ROUTE_FILE=str(fixture["route"][0]))
        for _turn in range(2):
            with mock.patch.dict(os.environ, env, clear=True):
                supervisor.refresh_owner_runtime_permissions(turn)
            self.assertEqual(turn.allowed_tool, carried)

    def test_claude_owner_replacement_refused_candidate_is_resealed_after_the_fix(self):
        import dispatch_replacement as replacement

        fixture = self._release_move_lineage()
        vb, origin = fixture["vb"], fixture["origin"]
        # A launcher without the fix computes the allow list afresh, publication rules of the
        # checked-out branch included, and is refused for it.
        refused = []
        with mock.patch.object(replacement, "carried_allowed_tools", return_value=None), \
                mock.patch.object(replacement, "sealed_publish_branch", return_value=None):
            first = fixture["advance"](origin, release=vb, launches=refused)
        self.assertEqual(refused[0][1] != 0, True, refused)
        self.assertIn("replacement-input-tuple-mismatch", refused[0][2])
        self.assertIn("axis=adapter-permission field=claude.allowed_tools", refused[0][2])
        self.assertNotEqual(first.get("state"), "started", first)
        replaced = refused[0][0]
        stored = replacement._directory(self.jobs) / "inputs" / (replaced + ".json")
        before = json.loads(stored.read_text())
        self.assertTrue(any("git push" in rule for rule in
                            before["applied_permissions"]["claude"]["allowed_tools"]))
        # The next start of the same replacement computes the sealed list and replaces the
        # refused stored candidate rather than replaying it.
        started = []
        second = fixture["advance"](origin, release=vb, launches=started)
        self.assertEqual([(attempt, status) for attempt, status, _ in started], [(replaced, 0)],
                         [text for *_x, text in started])
        self.assertEqual(second["attempt_id"], replaced, second)
        after = json.loads(stored.read_text())
        rules = after["applied_permissions"]["claude"]["allowed_tools"]
        self.assertFalse(any("git push" in rule or "gh pr" in rule for rule in rules))
        self.assertEqual(rules, [rule.replace(f"{fixture['va']}/", f"{vb}/")
                                 for rule in fixture["sealed_rules"]])
        registered = [dict(part.split("=", 1) for part in line.split("\t", 5)[5].split(",") if "=" in part)
                      for line in self.jobs.read_text().splitlines()]
        self.assertEqual(sum(row.get("attempt_id") == replaced for row in registered), 1)

    def test_a_failing_carry_helper_is_named_on_stderr_and_admission_still_judges(self):
        import dispatch_replacement as replacement

        fixture = self._release_move_lineage()
        launches = []
        # No sealed branch either, so the fresh list really differs and admission has it to judge.
        with mock.patch.object(replacement, "carried_allowed_tools", side_effect=RuntimeError("boom")), \
                mock.patch.object(replacement, "sealed_publish_branch", return_value=None):
            fixture["advance"](fixture["origin"], release=fixture["vb"], launches=launches)
        status, output = launches[0][1], launches[0][2]
        # The failure is one existing-format caution line naming only the exception type; the launch
        # falls back to the ordinary computation, which admission refuses exactly as before the fix.
        self.assertIn("caution=owner-replacement-carry-skipped error=RuntimeError", output)
        self.assertNotIn("boom", output)
        self.assertNotEqual(status, 0, output)
        self.assertIn("replacement-input-tuple-mismatch", output)

    # rt-65ac8ab53e797dd8: a worker moved the route's worktree to another branch at the same
    # commit, the owner died with the host, and every `start --route` was refused because the
    # launcher named the branch checked out now in the publication rules.
    def _dead_owner_on_a_moved_branch(self, adapter, *, start="task-route", moves_route=False):
        import dispatch_replacement as replacement

        def git(*args):
            subprocess.run(["git", "-C", str(self.worktree), *args], check=True)
        bare = self.root / "origin.git"
        if not bare.exists():
            subprocess.run(["git", "init", "--bare", "-q", str(bare)], check=True)
            git("remote", "add", "origin", str(bare))
        git("checkout", "-q", "-B", start)
        output_dir = self.artifacts / "campaigns" / "fixture" / "cycle" / "artifacts"
        output_dir.mkdir(parents=True, exist_ok=True)
        self.env["AGENT_ARTIFACT_OUTPUT_DIR"] = str(output_dir)
        self.env["CLAUDE_SESSION_ID"] = "fixture-parent-session"
        self.worker.write_text(
            "import os,pathlib,sys,time\n"
            "marker=pathlib.Path(sys.argv[1]); release=pathlib.Path(sys.argv[2])\n"
            "import json\n"
            "pathlib.Path(sys.argv[1] + '.ctx').write_text("
            "os.environ.get('AGENT_OWNER_RUNTIME_PERMISSION_CONTEXT', ''))\n"
            "pathlib.Path(sys.argv[1] + '.env').write_text(json.dumps(dict(os.environ)))\n"
            "marker.write_text(str(os.getpid()))\n"
            "while not release.exists(): time.sleep(.01)\n")
        route = self.route(adapter, child_adapter=adapter)
        if moves_route:
            # A composed route keeps its request, and a moved owner's replacement works from it.
            with mock.patch.dict(os.environ, self.env, clear=True):
                record = dict(route[1], work_request=capture_request_context(
                    {"text": "fixture request", "owner_harness": adapter}, route[1]))
            record["route_hash"] = route_identity.route_hash(record)
            record["route_id"] = route_identity.route_id_from_hash(record["route_hash"])
            route = (route[0].with_name(record["route_id"] + ".json"), record)
            route[0].write_text(json.dumps(record))
        request = self.request(adapter + "-moved-branch")
        origin = unique_attempt_id(
            "att-" + hashlib.sha256((adapter + start).encode()).hexdigest()[:32])
        status, output = self.start(adapter, origin, request, route=route, capture_native=True)
        self.assertEqual(status, 0, output)
        if moves_route:
            # The live owner compiles a continuation and starts a stage of it: that is its move.
            owner_env = json.loads((self.root / (origin + ".started.env")).read_text())
            route = self._continuation(route, env=owner_env)
            stage = unique_attempt_id("att-" + hashlib.sha256((adapter + "-stage").encode()).hexdigest()[:32])
            with mock.patch.dict(self.env):
                del self.env["AGENT_ARTIFACT_OUTPUT_DIR"]  # the owner's publication folder, not a stage's cycle
                status, output = self.start(
                    adapter, stage, request, route=route, owner=origin, parent_adapter=adapter)
            self.assertEqual(status, 0, output)
            self._die(stage)
        self._die(origin)
        git("checkout", "-q", "-B", "task-moved")

        def resume(attempt, launches):
            def launch(command, *, env=None, **_kwargs):
                def option(name):
                    return command[command.index(name) + 1]
                launch_env = {**(env or {}), "AGENT_ARTIFACT_OUTPUT_DIR": str(output_dir)}
                result, text = self.start(
                    adapter, option("--attempt-id"), request, route=route,
                    automatic_retry_of=option("--automatic-retry-of"),
                    prompt_file=Path(option("--prompt-file")), runtime_env=launch_env,
                    slug=option("--slug"), capture_native=True)
                launches.append((option("--attempt-id"), result, text))
                return subprocess.CompletedProcess(command, result, text, "")
            with mock.patch.dict(os.environ, dict(self.env), clear=True):
                with mock.patch("dispatch_capacity_evidence.harness_hold", return_value=None):
                    with mock.patch.object(replacement, "_reuse_snapshot", return_value={
                            "completed": [], "cycle_id": "cyc-fixture",
                            "producer_id": "prod-fixture", "gate_releases": []}):
                        return replacement.advance(self.jobs, attempt, run=launch, resume_capacity=True)
        return origin, route, resume

    def _die(self, attempt):
        import dispatch_contract as contract
        pid = int(self.row(attempt)[1]["pid"])
        os.killpg(pid, 9)
        try:
            os.waitpid(pid, 0)
        except ChildProcessError:
            pass
        self.assertTrue(contract.close_attempt_row(self.jobs, attempt, "dead-exact-pid"))

    def _continuation(self, route, *, env=None):
        """The route the official continuation command makes from ``route``'s first node on."""
        path, record = route
        done = subprocess.run(
            [sys.executable, str(ROOT / "utilities/capability-route.py"), "continuation",
             "--source-route", str(path), "--resume-from-node", record["nodes"][0]["id"],
             "--requested-boundary", record["nodes"][-1]["id"], "--reason", "fixture continuation"],
            cwd=self.worktree, env=env or self.env, text=True, capture_output=True)
        self.assertEqual(done.returncode, 0, done.stderr)
        made = next(line.split("=", 1)[1] for line in done.stderr.splitlines() if line.startswith("route_file="))
        return Path(made), json.loads(Path(made).read_text())

    def _sealed_permissions(self, attempt):
        import dispatch_replacement as replacement
        return replacement.launch_input(self.jobs, attempt, self.row(attempt)[1])["applied_permissions"]

    def _turn_publications(self, adapter, attempt, route):
        """The publication rules this attempt's next supervised turn runs with."""
        from types import SimpleNamespace
        import dispatch_replacement as replacement
        supervisor = load_module("moved_branch_session_supervisor",
                                 ROOT / "utilities/claude-session-supervisor.py")
        turn = SimpleNamespace(runtime_harness=adapter, parent_attempt_id=attempt,
                               worktree=str(self.worktree), allowed_tool=[], permission_mode="")
        env = dict(self.env, AGENT_OWNER_ROUTE_FILE=str(route[0]), AGENT_OWNER_RUNTIME_PERMISSION_CONTEXT=(
            self.root / (attempt + ".started.ctx")).read_text())
        with mock.patch.dict(os.environ, env, clear=True):
            supervisor.refresh_owner_runtime_permissions(turn)
            if adapter == "claude":
                return self._publications({"claude": {"allowed_tools": turn.allowed_tool}})
            return self._publications(replacement._applied_permissions(SimpleNamespace(
                opencode_config_content=os.environ["OPENCODE_CONFIG_CONTENT"], worktree=str(self.worktree))))

    @staticmethod
    def _publications(applied):
        rules = [rule[len("Bash("):-1] for rule in (applied.get("claude") or {}).get("allowed_tools", ())]
        rules += list(((applied.get("opencode_permission") or {}).get("bash")) or {})
        return sorted(rule for rule in rules if rule.startswith(("git push", "gh pr")))

    def test_a_dead_owner_is_replaced_after_its_worktree_moved_to_another_branch(self):
        import dispatch_replacement as replacement
        for adapter in ("claude", "codex", "opencode"):
            with self.subTest(adapter=adapter):
                origin, route, resume = self._dead_owner_on_a_moved_branch(adapter)
                refused = []
                if adapter != "codex":  # a Codex seal is a sandbox grant and names no branch
                    # A launcher that reads only the checked-out branch is refused, every time.
                    with mock.patch.object(replacement, "sealed_publish_branch", return_value=None):
                        resume(origin, refused)
                    self.assertNotEqual(refused[0][1], 0, refused)
                    self.assertIn("replacement-input-tuple-mismatch", refused[0][2])
                    self.assertIn("axis=adapter-permission", refused[0][2])
                launches = []
                result = resume(origin, launches)
                self.assertEqual([status for _, status, _ in launches], [0], (result, launches))
                replaced = result["attempt_id"]
                # The refused candidate is resealed and started, not replayed or doubled.
                self.assertEqual({attempt for attempt, *_ in refused + launches}, {replaced})
                before, after = map(self._sealed_permissions, (origin, replaced))
                for key in ("claude", "opencode_permission", "commit_policy", "nested_headless_network"):
                    self.assertEqual(after.get(key), before.get(key), key)
                if adapter == "codex":
                    continue
                published = self._publications(after)
                self.assertIn("git push origin HEAD:refs/heads/task-route", published)
                self.assertFalse([rule for rule in published if "task-moved" in rule])
                # Each later turn of the replacement keeps the same rules.
                self.assertEqual(self._turn_publications(adapter, replaced, route), published)

    def test_a_replacement_owner_gains_no_publication_its_predecessor_never_had(self):
        for adapter in ("claude", "opencode"):
            with self.subTest(adapter=adapter):
                origin, route, resume = self._dead_owner_on_a_moved_branch(adapter, start="main")
                self.assertEqual(self._publications(self._sealed_permissions(origin)), [])
                launches = []
                result = resume(origin, launches)
                self.assertEqual([status for _, status, _ in launches], [0], (result, launches))
                self.assertEqual(self._publications(self._sealed_permissions(result["attempt_id"])), [])
                self.assertEqual(self._turn_publications(adapter, result["attempt_id"], route), [])

    def test_naming_another_routes_dead_owner_gives_no_publication_to_its_branch(self):
        # `--automatic-retry-of` is an ordinary launcher argument, so an owner of another route
        # can name any dead owner. Its rules stay on its own branch.
        first = self.worktree
        for adapter in ("claude", "opencode"):
            with self.subTest(adapter=adapter):
                self.worktree = first
                origin, _route, _resume = self._dead_owner_on_a_moved_branch(adapter, start="other-task")
                self.assertIn("git push origin HEAD:refs/heads/other-task",
                              self._publications(self._sealed_permissions(origin)))
                self.worktree = self.root / (adapter + "-second-worktree")
                subprocess.run(["git", "-C", str(first), "worktree", "add", "-q", "-B", "my-task-" + adapter,
                                str(self.worktree)], check=True)
                route = self.route(adapter)
                forged = unique_attempt_id("att-" + hashlib.sha256(("forged-" + adapter).encode()).hexdigest()[:32])
                status, output = self.start(adapter, forged, self.request(forged), route=route,
                                            automatic_retry_of=origin, capture_native=True)
                self.assertEqual(status, 0, output)
                published = self._publications(self._sealed_permissions(forged))
                self.assertIn("git push origin HEAD:refs/heads/my-task-" + adapter, published)
                self.assertFalse([rule for rule in published if "other-task" in rule])
                self.assertEqual(self._turn_publications(adapter, forged, route), published)

    def test_a_continuation_route_its_dead_owner_never_moved_to_gives_no_publication(self):
        # Anyone in the worktree can compile a continuation of another owner's route. That route
        # names the dead owner's route as its ancestor, but the owner never worked on it.
        for adapter in ("claude", "opencode"):
            with self.subTest(adapter=adapter):
                origin, route, _resume = self._dead_owner_on_a_moved_branch(adapter, start="other-task")
                claimed = self._continuation(route)
                self.assertEqual(claimed[1]["source_route_id"], route[1]["route_id"])
                current, _status = current_owner_route(self.jobs, owner_attempt_id=origin)
                self.assertEqual(current.route_id, route[1]["route_id"])
                forged = unique_attempt_id("att-" + hashlib.sha256(("claimed-" + adapter).encode()).hexdigest()[:32])
                status, output = self.start(adapter, forged, self.request(forged), route=claimed,
                                            automatic_retry_of=origin, capture_native=True)
                self.assertEqual(status, 0, output)
                published = self._publications(self._sealed_permissions(forged))
                self.assertIn("git push origin HEAD:refs/heads/task-moved", published)
                self.assertFalse([rule for rule in published if "other-task" in rule])
                self.assertEqual(self._turn_publications(adapter, forged, claimed), published)

    def test_an_owner_that_moved_to_a_continuation_route_is_replaced_with_its_branch(self):
        for adapter in ("claude", "opencode"):
            with self.subTest(adapter=adapter):
                origin, route, resume = self._dead_owner_on_a_moved_branch(adapter, moves_route=True)
                self.assertNotEqual(self.row(origin)[1]["owner_route_id"], route[1]["route_id"])
                launches = []
                result = resume(origin, launches)
                self.assertEqual([status for _, status, _ in launches], [0], (result, launches))
                replaced = result["attempt_id"]
                self.assertEqual(self.row(replaced)[1]["owner_route_id"], route[1]["route_id"])
                before, after = map(self._sealed_permissions, (origin, replaced))
                for key in ("claude", "opencode_permission"):
                    self.assertEqual(after.get(key), before.get(key), key)
                published = self._publications(after)
                self.assertIn("git push origin HEAD:refs/heads/task-route", published)
                self.assertEqual(self._turn_publications(adapter, replaced, route), published)

    def test_naming_another_routes_dead_claude_owner_carries_none_of_its_allow_list(self):
        # The release moved since that owner was sealed, which is when a list is carried at all.
        fixture = self._release_move_lineage(dies=True)
        first, origin = self.worktree, fixture["origin"]
        self.worktree = self.root / "second-worktree"
        subprocess.run(["git", "-C", str(first), "worktree", "add", "-q", "-b", "my-task",
                        str(self.worktree)], check=True)
        self.env["AGENT_HOME"] = str(fixture["vb"])
        forged = unique_attempt_id("att-" + hashlib.sha256(b"carried-foreign").hexdigest()[:32])
        with fixture["on_release"](fixture["vb"]):
            status, output = self.start("claude", forged, self.request(forged), route=self.route("claude"),
                                        automatic_retry_of=origin, capture_native=True)
        self.assertEqual(status, 0, output)
        rules = self._sealed_permissions(forged)["claude"]["allowed_tools"]
        self.assertEqual([rule for rule in rules if str(first) + "/" in rule], [])
        self.assertTrue([rule for rule in rules if rule.startswith("Edit(") and str(self.worktree) in rule], rules)
        self.assertIn("Bash(git push origin HEAD:refs/heads/my-task)", rules)
        context = json.loads((self.root / (forged + ".started.ctx")).read_text())
        self.assertNotIn("carried_allowed_tools", context)

    def test_each_owner_tree_runs_on_the_release_its_launch_resolved(self):
        # Launched through a moving pointer (`<share>/hearting/current`), the owner gets the
        # release the pointer named at launch, as the row records it (OPERATIONS §5.9a), so a
        # later install moves neither. Before, the child inherited the pointer itself.
        pointer = self.root / "current"
        pointer.symlink_to(ROOT)
        self.env["AGENT_HOME"] = str(pointer)
        self.worker.write_text(
            "import os,pathlib,sys,time\n"
            "pathlib.Path(sys.argv[1] + '.home').write_text(os.environ.get('AGENT_HOME', ''))\n"
            "pathlib.Path(sys.argv[1]).write_text(str(os.getpid()))\n"
            "while not pathlib.Path(sys.argv[2]).exists(): time.sleep(.01)\n")
        wrapper_common = self.wrappers["claude"].WRAPPER_COMMON
        with mock.patch.object(
            wrapper_common, "select_execution_root",
            wraps=wrapper_common.select_execution_root,
        ) as reexec:
            for adapter in ("claude", "codex", "opencode"):
                with self.subTest(adapter=adapter):
                    attempt = unique_attempt_id("att-" + hashlib.sha256(("pin-" + adapter).encode()).hexdigest()[:32])
                    result, output = self.start(adapter, attempt, None, route=self.route(adapter))
                    self.assertEqual(0, result, output)
                    _, row = self.row(attempt)
                    self.assertEqual(str(ROOT.resolve()), row["launch_home"])
                    self.assertEqual(str(ROOT.resolve()), (self.root / (attempt + ".started.home")).read_text())
        self.assertEqual(reexec.call_count, 3)
        self.assertEqual([call.args[2] for call in reexec.call_args_list],
                         ["claude", "codex", "opencode"])
        self.assertTrue(all(Path(call.args[0]).resolve() == ROOT.resolve()
                            and Path(call.args[1]).resolve() == ROOT.resolve()
                            and call.args[3][0] == "--start"
                            for call in reexec.call_args_list))

    def test_sibling_release_reexec_keeps_one_registration_and_pins_child_home(self):
        releases = self.root / "managed" / "releases"
        releases.mkdir(parents=True)
        release_a, release_b = releases / "vA", releases / "vB"
        self.make_release_fixture(release_a)
        self.make_release_fixture(release_b)
        self.worker.write_text(
            "import os,pathlib,sys,time\n"
            "pathlib.Path(sys.argv[1] + '.home').write_text(os.environ.get('AGENT_HOME', ''))\n"
            "pathlib.Path(sys.argv[1]).write_text(str(os.getpid()))\n"
            "while not pathlib.Path(sys.argv[2]).exists(): time.sleep(.01)\n")
        self.env["AGENT_HOME"] = str(ROOT)

        for adapter in ("claude", "codex", "opencode"):
            for source, sealed in ((release_a, release_b), (release_b, release_a)):
                with self.subTest(adapter=adapter, source=source.name, sealed=sealed.name):
                    route = self.route(adapter)
                    self.env["AGENT_HOME"] = str(sealed)
                    attempt = "att-" + hashlib.sha256(
                        (adapter + source.name + sealed.name).encode()).hexdigest()[:32]
                    result, output = self.start(
                        adapter, attempt, None, route=route,
                        release_pair=(source, sealed),
                    )
                    self.assertEqual(result, 0, output)
                    self.assertIn("started=1", output)
                    _fields, row = self.row(attempt)
                    self.assertEqual(row["launch_home"], str(sealed.resolve()))
                    self.assertEqual((self.root / (attempt + ".started.home")).read_text(),
                                     str(sealed.resolve()))
                    self.assertEqual(len(self.last_exec_calls), 1)
                    executable, vector = self.last_exec_calls[0]
                    self.assertEqual(executable, sys.executable)
                    self.assertEqual(Path(vector[1]).resolve(),
                                     (sealed / "adapters" / adapter / "bin" /
                                      "dispatch-headless.py").resolve())
                    registered = [line for line in self.jobs.read_text(encoding="utf-8").splitlines()
                                  if f"attempt_id={attempt}" in line]
                    self.assertEqual(len(registered), 1)

    def test_installed_release_is_the_one_root_of_guard_row_and_child_when_the_tree_inherited_an_older_home(self):
        # T4: the wrapper runs the installed release B, the tree inherited A. Without any
        # re-exec, the row's launch_home and the child's AGENT_HOME are B, the root that ran admission.
        import peer_obligations
        releases = self.root / "managed" / "releases"
        releases.mkdir(parents=True)
        release_a, release_b = releases / "vA", releases / "vB"
        self.make_release_fixture(release_a)
        self.make_release_fixture(release_b)
        self.worker.write_text(
            "import os,pathlib,sys,time\n"
            "pathlib.Path(sys.argv[1] + '.home').write_text(os.environ.get('AGENT_HOME', ''))\n"
            "pathlib.Path(sys.argv[1]).write_text(str(os.getpid()))\n"
            "while not pathlib.Path(sys.argv[2]).exists(): time.sleep(.01)\n")
        for adapter in ("claude", "codex", "opencode"):
            with self.subTest(adapter=adapter):
                self.env["AGENT_HOME"] = str(release_a)
                attempt = unique_attempt_id("att-" + hashlib.sha256(("installed-" + adapter).encode()).hexdigest()[:32])
                with mock.patch.object(peer_obligations, "installed_release",
                                       return_value=release_b.resolve()):
                    result, output = self.start(adapter, attempt, None, route=self.route(adapter),
                                                release_pair=(release_b, release_a))
                self.assertEqual(result, 0, output)
                self.assertEqual(self.last_exec_calls, [])
                _fields, row = self.row(attempt)
                self.assertEqual(row["launch_home"], str(release_b.resolve()))
                self.assertEqual((self.root / (attempt + ".started.home")).read_text(),
                                 str(release_b.resolve()))


if __name__ == "__main__":
    unittest.main()
