#!/usr/bin/env python3
"""A recorded read root whose folder moved and left its name as a link.

The work goes on while the approved name still leads to a folder, unless the link lies where
the work itself can write. The first class launches real, isolated wrappers with the shared
owner-grant fixture; the second judges the recorded files directly.
"""
from __future__ import annotations
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])

import hashlib
import importlib.util
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest import mock

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(ROOT / "tools"))
from fixture_processes import unique_attempt_id  # noqa: E402

import dispatch_contract as DC  # noqa: E402
import execution_access as EA  # noqa: E402
import route_authority as RA  # noqa: E402


def load_module(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


FIXTURE = load_module("moved_read_root_start_fixture", HERE / "execution_access_owner_start.test.py")


def outside_temporary_folders(case):
    """The fixture stands in a temporary folder, where a link is never followed. Name another
    one so that the folders under ``case.root`` count as ordinary places."""
    patcher = mock.patch.object(EA, "_temporary_areas", return_value=(str(case.root / "temporary"),))
    patcher.start()
    case.addCleanup(patcher.stop)


def read_folder(root, shape, tag):
    """`(name, move)`: an outside folder, and what moves it away leaving its old name working."""
    if shape == "folder":
        name = root / f"outside-{tag}" / "records"
        old, new, link = name, root / f"archive-{tag}" / "records", None
    else:   # the link stands two levels above the granted folder, relative as people write it
        name = root / f"outside-{tag}" / "project" / "records" / "checks"
        old, new = name.parent.parent, root / f"archive-{tag}" / "project"
        link = os.path.join("..", new.parent.name, new.name)
    name.mkdir(parents=True)
    (name / "README.md").write_text("evidence\n")

    def move():
        new.parent.mkdir()
        old.rename(new)
        old.symlink_to(link or new)
        return Path(os.path.realpath(name))
    return name, move


class MovedReadRootStartTest(FIXTURE.OwnerGrantStartFixture):
    """One owner per adapter reads two folders; both move, one linked itself and one linked two
    levels above. It still starts its child, and its parent's correction still replaces it."""

    def setUp(self):
        super().setUp()
        outside_temporary_folders(self)

    def _effective(self, attempt):
        return json.loads(Path(self.row(attempt)[1]["execution_access_effective_file"]).read_text())

    def _projected(self, adapter, attempt, names, places):
        """What the launch handed its runtime: the folders' real places, not the old names."""
        self.assertEqual(self._effective(attempt)["read_roots"], sorted(map(str, places)))
        self.assertEqual(sorted(self.access_grants[attempt].read_roots), sorted(places))
        native = self.native_settings[attempt]
        for name, place in zip(names, places):
            if adapter == "claude":
                self.assertIn(str(place), native["command"])
                self.assertNotIn(str(name), native["command"])
            elif adapter == "opencode":
                rules = native["opencode_permission"]
                self.assertEqual(rules["external_directory"][f"{place}/**"], "allow")
                self.assertEqual(rules["edit"][f"{place}/**"], "deny")
                self.assertNotIn(str(name), rules["external_directory"])

    def _start_child_then_correct(self, adapter):
        import dispatch_replacement as replacement
        self.env["CLAUDE_SESSION_ID"] = "fixture-parent-session"
        route = self.route(adapter, child_adapter=adapter)
        names, moves = zip(*(read_folder(self.root, shape, shape) for shape in ("folder", "ancestor")))
        request = self.request("moved-read-roots", read_roots=names)
        owner, child = (unique_attempt_id("att-" + hashlib.sha256((adapter + part).encode()).hexdigest()[:32])
                        for part in ("moved-owner", "moved-child"))
        status, output = self.start(adapter, owner, request, route=route, capture_native=True)
        self.assertEqual(status, 0, output)
        self.assertEqual(self._effective(owner)["read_roots"], sorted(map(str, names)))
        recorded = Path(self.row(owner)[1]["execution_access_effective_file"])
        kept = recorded.read_bytes()

        places = [move() for move in moves]
        status, output = self.start(adapter, child, request, route=route, owner=owner,
                                    parent_adapter=adapter, capture_native=True)
        self.assertEqual(status, 0, output)
        self.assertIn("started=1", output)
        self._projected(adapter, child, names, places)

        (self.root / (child + ".release")).touch()
        os.waitpid(int(self.row(child)[1]["pid"]), 0)
        self.assertTrue(DC.close_attempt_row(self.jobs, child, "dead-worker-blocked",
                                             evidence={"failure_class": "blocked"}))
        self._end_blocked_and_correct(adapter, owner, "approved: go on", "answer-owner")
        parent_env, outputs = dict(self.env), []

        def launch(command, *, env=None, **_kwargs):
            def option(flag):
                return command[command.index(flag) + 1]
            status, output = self.start(
                adapter, option("--attempt-id"), request, route=route,
                automatic_retry_of=option("--automatic-retry-of"), prompt_file=Path(option("--prompt-file")),
                runtime_env=env, slug=option("--slug"), capture_native=True)
            outputs.append(output)
            return subprocess.CompletedProcess(command, status, output, "")

        with mock.patch.dict(os.environ, parent_env, clear=True), \
                mock.patch("dispatch_capacity_evidence.harness_hold", return_value=None), \
                mock.patch.object(replacement, "_reuse_snapshot", return_value={
                    "completed": [], "cycle_id": "cyc-fixture",
                    "producer_id": "prod-fixture", "gate_releases": []}):
            result = replacement.advance(self.jobs, owner, run=launch, resume_capacity=True)
        self.assertEqual(len(outputs), 1, result)
        self.assertIn("started=1", outputs[0])
        self.assertEqual(self.row(result["attempt_id"])[1]["automatic_retry_of"], owner)
        self._projected(adapter, result["attempt_id"], names, places)
        self.assertEqual(recorded.read_bytes(), kept)

    def test_codex_goes_on(self):
        self._start_child_then_correct("codex")

    def test_claude_goes_on(self):
        self._start_child_then_correct("claude")

    def test_opencode_goes_on(self):
        self._start_child_then_correct("opencode")


class MovedReadRootJudgmentTest(unittest.TestCase):
    """The recorded files of one owner, judged the way its child start and its correction do."""

    OWNER, ROUTE, HASH = "att-moved-owner", "rt-moved", "sha256:" + "b" * 64

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.worktree, self.artifact = self.root / "worktree", self.root / "artifact"
        self.state, self.home = self.root / "state/dispatch", self.root / "home"
        self.runtime, self.output = self.root / "runtime", self.root / "output"
        for path in (self.worktree, self.artifact, self.state, self.home, self.runtime, self.output):
            path.mkdir(parents=True)
        patcher = mock.patch.dict(os.environ, {
            "HOME": str(self.home), "CODEX_HOME": str(self.home / ".codex"),
            "CLAUDE_CONFIG_DIR": str(self.home / ".claude"), "XDG_CONFIG_HOME": str(self.home / ".config")})
        patcher.start()
        self.addCleanup(patcher.stop)
        os.environ.pop("AGENT_DISPATCH_EXECUTION_ACCESS_FILE", None)
        self.context = EA.AccessContext.build(worktree=self.worktree, artifact_root=self.artifact,
                                              dispatch_state_root=self.state, agent_home=self.root / "install")
        self.jobs, self.request = self.state / "jobs.log", self.root / "request.json"
        self.temporary_areas = EA._temporary_areas
        outside_temporary_folders(self)

    def record(self, name, *, writes=(), runtime="codex-exec"):
        """Record an owner whose request names ``name``; returns its sealed launch input."""
        self.request.write_text(json.dumps({
            "schema_version": 1, "writable_roots": [str(path) for path in writes], "read_roots": [str(name)],
            "network": {"required": False}, "justification": {str(name): "evidence"}}))
        sealed = self.launch_input(self.OWNER)
        defaults = (self.worktree, self.artifact, self.runtime)
        path, digest = EA.publish_effective_grant(
            jobs=self.jobs, attempt_id=self.OWNER, route_id=self.ROUTE, route_hash=self.HASH,
            runtime=runtime, sandbox="workspace-write", grant=self.grant(),
            default_writable_roots=defaults, network_allowed=False)
        self.effective = path
        self.metadata = metadata = {"attempt_id": self.OWNER, "route_id": self.ROUTE, "route_hash": self.HASH, "pid": "1",
                                    "runtime_sandbox": "workspace-write", "execution_access_effective_file": str(path),
                                    "execution_access_effective_sha256": digest}
        self.jobs.write_text("now\topen\t/r\t/w\towner\t"
                             + ",".join(f"{key}={value}" for key, value in metadata.items()) + "\n")
        return sealed

    def grant(self):
        return EA.build_grant(EA.load_request(self.request, context=self.context), runtime="codex-exec",
                              default_writable_roots=(self.worktree, self.artifact, self.runtime))

    def launch_input(self, attempt):
        from dataclasses import asdict
        return {"harness": "codex", "attempt_id": attempt, "jobs": str(self.jobs), "worktree": str(self.worktree),
                "launch_home": str(self.root / "install"), "route_id": self.ROUTE, "argv": [], "resolved": {},
                "applied_permissions": {"execution_access": json.loads(json.dumps(asdict(self.grant()), default=str)),
                                        "runtime_sandbox": "workspace-write"}}

    def child_reads(self):
        return EA.load_parent_effective_grant(jobs=self.jobs, parent_attempt_id=self.OWNER,
                                              context=self.context).read_roots

    def correct(self, sealed, **kwargs):
        RA.require_recovery_work(self.launch_input("att-next"), sealed, worker_type="owner", **kwargs)

    def refused(self, sealed, *texts):
        """Both the child start and the correction refuse, and both say what the name leads to."""
        with self.assertRaises(EA.ExecutionAccessError) as child:
            self.child_reads()
        self.assertEqual(child.exception.reason, "execution-access-parent-record-invalid")
        with self.assertRaises((DC.DispatchContractError, EA.ExecutionAccessError)) as correction:
            self.correct(sealed)
        for text in texts:
            self.assertIn(text, child.exception.detail)
            self.assertIn(text, str(correction.exception.reason) + str(correction.exception.detail))
        return child.exception.detail, correction.exception.detail

    def test_the_moved_folder_is_accepted_by_both_and_nothing_is_rewritten(self):
        for shape in ("folder", "ancestor"):
            with self.subTest(shape=shape):
                name, move = read_folder(self.root, shape, shape)
                sealed = self.record(name)
                kept = (self.effective.read_bytes(), self.request.read_bytes(), json.dumps(sealed))
                place = move()
                self.assertEqual(self.child_reads(), (place,))
                self.correct(sealed)
                self.assertEqual(kept, (self.effective.read_bytes(), self.request.read_bytes(), json.dumps(sealed)))
                self.effective.unlink()

    def test_the_name_may_lead_to_another_folder_unless_the_work_could_have_made_the_link(self):
        other = self.root / "other"
        other.mkdir()
        name = self.root / "outside"
        name.mkdir()
        sealed = self.record(name)
        name.rmdir()
        name.symlink_to(other)
        self.assertEqual(self.child_reads(), (other,))
        self.correct(sealed)
        self.effective.unlink()
        # The runtime folder is writable only by the attempt's own effective record.
        for area in (self.worktree, self.artifact, self.runtime, self.output, self.state):
            with self.subTest(area=area.name):
                name = area / "inner"
                name.mkdir()
                sealed = self.record(name, writes=(self.output,))
                name.rmdir()
                name.symlink_to(other)
                # Inside a requested writable root the request's own check refuses the correction first.
                texts = (str(name),) if area is self.output else (str(other), "lies where this work can write")
                child, _correction = self.refused(sealed, *texts)
                self.assertIn(f"{name} now leads to {other}: its link {name} lies where", child)
                name.unlink()
                self.effective.unlink()

    def test_a_link_the_work_could_write_anywhere_on_the_way_is_refused(self):
        name, secret = self.root / "outside", self.root / "private"
        name.mkdir()
        secret.mkdir()
        sealed = self.record(name)
        name.rmdir()
        (self.runtime / "hop").symlink_to(secret)
        name.symlink_to(self.runtime / "hop")
        self.refused(sealed, str(name), str(secret), str(self.runtime / "hop"))

    def test_a_link_in_a_temporary_folder_is_refused_though_no_record_names_that_folder(self):
        # A sandboxed worker writes /tmp and its TMPDIR; its effective record lists neither.
        other, session = self.root / "other", self.root / "session-tmp"
        other.mkdir()
        session.mkdir()
        shared = tempfile.TemporaryDirectory(dir="/tmp")
        self.addCleanup(shared.cleanup)
        with mock.patch.object(EA, "_temporary_areas", self.temporary_areas), \
                mock.patch.dict(os.environ, {"TMPDIR": str(session)}):
            for area in (Path(shared.name).resolve(), session):
                with self.subTest(area=str(area)):
                    name = area / "records"
                    name.mkdir()
                    sealed = self.record(name)
                    self.assertFalse(any(name.is_relative_to(root) for root in
                                         json.loads(self.effective.read_text())["writable_roots"]))
                    name.rename(area / "kept")
                    name.symlink_to(other)
                    self.refused(sealed, str(name), str(other), "lies where this work can write")
                    self.effective.unlink()

    def test_a_name_that_leads_to_no_folder_is_refused_with_the_reason(self):
        def gone(name):
            name.symlink_to(self.root / "nowhere")

        def file(name):
            (self.root / "a-file").write_text("x")
            name.symlink_to(self.root / "a-file")

        def loop(name):
            (self.root / "hop").symlink_to(name)
            name.symlink_to(self.root / "hop")

        for change, why in ((gone, "nothing is there"), (file, "it is not a folder"), (loop, "loop")):
            with self.subTest(change=change.__name__):
                name = self.root / "outside"
                name.mkdir()
                sealed = self.record(name)
                name.rmdir()
                change(name)
                self.refused(sealed, why)
                name.unlink()
                self.effective.unlink()

    def test_a_folder_missing_from_the_moved_parent_is_refused_with_the_reason(self):
        name, move = read_folder(self.root, "ancestor", "gone")
        sealed = self.record(name)
        place = move()
        (place / "README.md").unlink()
        place.rmdir()
        self.refused(sealed, str(name), str(place), "nothing is there")

    def test_a_sensitive_or_too_broad_place_is_refused(self):
        name = self.root / "outside"
        (self.home / ".ssh").mkdir()
        for place, why in ((self.home / ".ssh", "a sensitive place its name did not have"),
                           (self.home, "it is too broad a place")):
            with self.subTest(place=place.name):
                name.mkdir()
                sealed = self.record(name)
                name.rmdir()
                name.symlink_to(place)
                child, _correction = self.refused(sealed, str(name), str(place))
                self.assertIn(why, child)
                name.unlink()
                self.effective.unlink()

    def test_a_moved_writable_root_is_refused_and_both_places_are_named(self):
        name = self.root / "outside"
        name.mkdir()
        sealed = self.record(name, writes=(self.output,), runtime="codex-app-server")
        moved = self.root / "moved-output"
        self.output.rename(moved)
        self.output.symlink_to(moved)
        self.refused(sealed, str(self.output), str(moved))
        codex = load_module("moved_read_root_codex", ROOT / "adapters/codex/bin/dispatch-headless.py")
        with self.assertRaises(DC.DispatchContractError) as respawn:
            codex._recorded_effective_grant(self.jobs, self.OWNER, self.metadata, self.ROUTE, self.HASH)
        self.assertEqual(respawn.exception.detail, f"execution_access_writable_roots:{self.output}->{moved}")

    def test_a_request_that_changed_besides_the_move_is_refused(self):
        name, move = read_folder(self.root, "folder", "changed")
        sealed = self.record(name)
        move()
        data = json.loads(self.request.read_text())
        self.request.write_text(json.dumps({**data, "writable_roots": [str(self.output)]}))
        with self.assertRaises(EA.ExecutionAccessError) as child:
            self.child_reads()
        self.assertEqual(child.exception.reason, "execution-access-parent-request-changed")
        with self.assertRaises(DC.DispatchContractError):
            self.correct(sealed)

    def test_an_attempt_that_ran_without_a_record_of_its_writes_follows_no_link(self):
        name, move = read_folder(self.root, "folder", "unrecorded")
        sealed = self.record(name)
        move()
        self.jobs.write_text(self.jobs.read_text() + "now\tdone\t/r\t/w\tearlier\t"
                             f"attempt_id=att-earlier,route_id={self.ROUTE},pid=2\n")
        self.refused(sealed, "what att-earlier could write is not recorded")
        # One that never ran could write nothing.
        self.jobs.write_text(self.jobs.read_text().replace(",pid=2", ""))
        self.child_reads()
        self.correct(sealed)

    def test_an_unmoved_root_is_judged_and_worded_exactly_as_before(self):
        present, absent = self.root / "outside", self.root / "removed"
        present.mkdir()
        absent.mkdir()
        for name in (present, absent):
            with self.subTest(name=name.name):
                sealed = self.record(name)
                if name is absent:
                    name.rmdir()   # a finished worktree cleaned up: its name leads nowhere else
                self.assertIs(RA._sealed_permissions_now(sealed)[0], sealed["applied_permissions"])
                with mock.patch.object(EA, "_written_roots", side_effect=AssertionError("not consulted")):
                    self.assertEqual(self.child_reads(), (name,))
                    self.correct(sealed)
                candidate = self.launch_input("att-next")
                candidate["applied_permissions"]["execution_access"]["read_enforcement"] = "none"
                self.assertRegex(
                    RA.permission_mismatch_detail(sealed, candidate),
                    r"^axis=read field=execution_access\.read_enforcement predecessor='os-sandbox' "
                    r"candidate='none' evidence=effective=\S+ child_spawned=0$")
                self.effective.unlink()

    def test_a_prepared_request_is_reused_after_its_folder_moved(self):
        name, move = read_folder(self.root, "ancestor", "prepared")
        route = {"route_id": self.ROUTE, "route_hash": self.HASH, "cwd": str(self.worktree),
                 "artifact_root": str(self.artifact), "capability": "autopilot-code", "nodes": [],
                 "work_request": {"text": f"read {name}/README.md"}}
        self.jobs.write_text("")
        prepared = EA.prepare_task_request(route, self.jobs)
        kept = {path: path.read_bytes() for path in prepared.parent.iterdir()}
        self.assertEqual(EA.request_read_names(prepared), [str(name)])
        place = move()
        self.assertEqual(EA.prepare_task_request(route, self.jobs), prepared)
        self.assertEqual(kept, {path: path.read_bytes() for path in prepared.parent.iterdir()})
        self.assertEqual(EA.load_request(prepared, context=self.context).read_roots, (place,))
        # An attempt of this route that could write the link's place could also have made it.
        self.record(self.output)
        record = json.loads(self.effective.read_text())
        record["writable_roots"].append(str(name.parent.parent.parent))
        self.effective.write_text(json.dumps(record))
        with self.assertRaises(EA.ExecutionAccessError) as caught:
            EA.prepare_task_request(route, self.jobs)
        self.assertEqual(caught.exception.reason, "execution-access-cache-conflict")
        self.assertIn("lies where this work can write", caught.exception.detail)
        self.assertIn(f"{name} now leads to {place}", caught.exception.detail)

    def test_a_handed_request_moved_between_its_claim_and_the_launch_still_stands(self):
        name, move = read_folder(self.root, "folder", "handed")
        sealed = self.record(name)
        access = {"request_path": str(self.request),
                  "request_sha256": EA.load_request(self.request, context=self.context).request_sha256}
        route = {"route_id": self.ROUTE, "cwd": str(self.worktree), "artifact_root": str(self.artifact),
                 "work_request": {"text": ""}}
        move()
        self.correct(sealed, access=access)
        RA.require_recovery_grant_addresses(self.launch_input("att-next"), sealed, route=route, access=access)
        RA.require_recovery_grant_addresses(self.launch_input("att-next"), sealed, route=route)
        with self.assertRaises(DC.DispatchContractError):
            self.correct(sealed, access={**access, "request_sha256": "0" * 64})

    def test_the_owner_s_receipt_says_where_the_root_leads(self):
        fallback = load_module("moved_read_root_fallback", HERE / "stage-dispatch-fallback.py")
        rows, failures = fallback.CandidateOutcomes(), []
        said = "invalid read_roots: /old now leads to /new: nothing is there"
        fallback._failed_attempt(rows, failures, 1, "codex/headless", "att-child", 64,
                                 "execution-access-parent-record-invalid", said)
        self.assertEqual(fallback._parent_access_refusal(failures), "execution-access-parent-record-invalid: " + said)
        self.assertEqual((rows[0]["detail"], failures[0]["detail"]), ("[detail omitted]",) * 2)
        fallback._failed_attempt(rows, failures, 1, "codex/headless", "att-child", 64, "worker-exit", said)
        self.assertEqual(fallback._parent_access_refusal(failures), "")


if __name__ == "__main__":
    unittest.main()
