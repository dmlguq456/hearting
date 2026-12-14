"""GPU occupancy uses exact session names, never execution labels."""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../../run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
import copy
import importlib.util
import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from fleet import display_snapshot, render
sys.path.append(str(Path(__file__).resolve().parents[3] / "utilities"))  # split_module_fixture
from split_module_fixture import patch_split  # noqa: E402


ROOT = Path(__file__).resolve().parents[3]


def _load(path, name):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _probe_namespace(compute):
    """The probe script's helpers, without running its collection body."""
    source = compute.PROBE_SCRIPT.split("python3 - <<'PY'\n", 1)[1].rsplit("\nPY", 1)[0]
    namespace = {}
    exec(compile(source.split("\npayload = {", 1)[0], "<labels-probe-helpers>", "exec"), namespace)
    return namespace


def owner(harness="codex", sid="sid-one"):
    return {"kind": "session", "harness": harness, "id": sid,
            "label": "run:vacant-shared-epoch99-long-run-id"}


def session(harness="codex", sid="sid-one", name="Study 메인", alias=None,
           session_aliases=None, gpu_aliases=None, tag=None):
    return SimpleNamespace(harness=harness, session_id=sid, runtime_name=name,
                           _herdr_name=alias, title="beta0 noaux epoch99",
                           registry_name="vacant", slug="shared", cwd="/work/Study-wt/epoch99",
                           session_aliases=list(session_aliases or ()),
                           _gpu_session_aliases=list(gpu_aliases or ()), session_tag=tag)


class GPUSessionLabelsTest(unittest.TestCase):
    def setUp(self):
        for name in ("_COMPUTE_HOSTS", "_COMPUTE_HOSTS_SET_AT", "_ROUTE_FOLD"):
            self.addCleanup(setattr, render, name, getattr(render, name))
        render._ROUTE_FOLD = {render._GPU_FOLD_ALL: True}
        self.tags = {("codex", "sid-one"): "a1", ("codex", "sid-two"): "b2",
                     ("claude", "sid-one"): "c3", ("opencode", "sid-one"): "d4"}
        tag = patch_split(render, "_resolve_session_tag",
                                side_effect=lambda h, sid: self.tags.get((h, sid)))
        tag.start()
        self.addCleanup(tag.stop)
        self.process = {"pid": 701, "proc_start": 22, "pgid": 700,
                        "session_owner": owner(),
                        "owner": {"kind": "run", "id": "beta0-vacant-shared-epoch99",
                                  "label": "run:beta0-vacant-shared-epoch99"},
                        "command": "/venv/bin/python /work/train_beta0.py --epochs 99"}
        self.gpu = {"index": 0, "name": "NVIDIA RTX 6000 Ada Generation",
                    "utilization_gpu_pct": 100, "memory_used_mib": 8192,
                    "memory_total_mib": 49152, "processes": [self.process], "reservations": []}
        self.host = {"host": "gpu", "reachable": True, "gpus": [self.gpu]}
        self.snapshot = {"configured": True, "hosts": [self.host]}

    def rows(self, sessions=(), width=200):
        render.set_compute_hosts(self.snapshot)
        return [render._plain(row) for row in render._compute_host_rows(width, sessions)]

    def test_run_named_vacant_keeps_actual_occupation_and_explicit_session_name(self):
        self.gpu["processes"] += [dict(self.process, pid=702), dict(self.process, pid=703)]
        before = json.dumps(self.snapshot, sort_keys=True)
        line = self.rows([session()])[2]
        self.assertIn("working", line)
        self.assertIn("▸ 3", line)
        self.assertEqual(line.count("Study 메인 [a1]"), 1)
        for forbidden in ("vacant", "shared", "epoch99", "beta0", "run:", "×"):
            self.assertNotIn(forbidden, line)
        self.assertEqual(json.dumps(self.snapshot, sort_keys=True), before)

    def test_two_exact_sessions_share_gpu_and_duplicate_processes_do_not_repeat_names(self):
        self.gpu["processes"] += [dict(self.process, pid=702),
                                  dict(self.process, pid=703, session_owner=owner(sid="sid-two"))]
        line = self.rows([session(), session(sid="sid-two", name="평가 담당")])[2]
        self.assertEqual(line.count("Study 메인 [a1]"), 1)
        self.assertEqual(line.count("평가 담당 [b2]"), 1)
        self.assertIn("▸ 3", line)

    @mock.patch.dict("os.environ", {"FLEET_NOW_LANG": "Korean"})   # Korean screen words
    def test_unbound_or_invalid_session_is_unattributed_while_gpu_remains_working(self):
        for claim in (None, owner("unknown"), {"kind": "session", "harness": "codex", "id": ""}):
            with self.subTest(claim=claim):
                self.process["session_owner"] = claim
                line = self.rows([session()])[2]
                self.assertIn("미귀속", line)
                self.assertIn("working", line)
                self.assertNotIn("idle", line)
                self.assertNotIn("Study", line)
                self.assertNotIn("vacant", line)

    def test_exact_session_without_collected_name_uses_tag_without_workload_fallback(self):
        for sessions in ([], [session(name=None)]):
            with self.subTest(sessions=sessions):
                line = self.rows(sessions)[2]
                self.assertIn("Study [a1]" if sessions else "[a1]", line)
                self.assertNotIn("codex", line)
                for forbidden in ("vacant", "shared", "epoch99", "beta0", "sid-one"):
                    self.assertNotIn(forbidden, line)

    def test_verified_alias_is_used_and_explicit_name_has_priority(self):
        self.assertEqual(render._gpu_session_label(owner(), [session(name=None, alias="study-main-cx")]),
                         ("study-main-cx [a1]", "[a1]"))
        self.assertEqual(render._gpu_session_label(owner(), [session(alias="herdr alias")])[0],
                         "Study 메인 [a1]")
        self.assertEqual(render._gpu_session_label(owner(), [session(sid="sid-two", name="foreign")])[0],
                         "[a1]")

    def test_pre_clear_session_aliases_resolve_to_the_current_seat_name(self):
        old_sid = "sid-before-clear"
        cases = (
            session(sid="sid-after-clear", name="Current seat",
                    session_aliases=[old_sid], tag="new-a1"),
            session(sid="sid-after-clear", name="Current GPU seat",
                    gpu_aliases=[old_sid], tag="new-a1"),
        )
        for row, expected in zip(cases, ("Current seat [new-a1]", "Current GPU seat [new-a1]")):
            with self.subTest(expected=expected):
                self.assertEqual(
                    render._gpu_session_label(owner(sid=old_sid), [row]),
                    (expected, "[new-a1]"))

    def test_pre_clear_alias_matching_keeps_harness_and_full_id_exact(self):
        old_sid = "sid-before-clear"
        foreign = session("claude", sid="sid-after-clear", name="Foreign",
                          session_aliases=[old_sid], tag="foreign-tag")
        self.assertEqual(render._gpu_session_label(owner(sid=old_sid), [foreign]),
                         ("sid-befo", "sid-befo"))
        current = session("codex", sid="sid-after-clear", name="Current",
                          session_aliases=[old_sid], tag="new-a1")
        self.assertEqual(render._gpu_session_label(owner(sid=old_sid), [current]),
                         ("Current [new-a1]", "[new-a1]"))

    def test_repo_fallback_uses_exact_harness_identity_and_parent_worktree_repo(self):
        for harness, tag in (("claude", "c3"), ("codex", "a1"), ("opencode", "d4")):
            with self.subTest(harness=harness):
                self.assertEqual(render._gpu_session_label(owner(harness), [
                    session(harness, name=None), session("foreign", name=None)]),
                    ("Study [%s]" % tag, "[%s]" % tag))
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "actual-repo"
            gitdir = repo / ".git" / "worktrees" / "branch"
            gitdir.mkdir(parents=True)
            (gitdir / "commondir").write_text("../..\n")
            worktree = Path(tmp) / "arbitrary-branch-name"
            worktree.mkdir()
            (worktree / ".git").write_text("gitdir: %s\n" % gitdir)
            row = session(name=None)
            row.cwd = str(worktree)
            observations = display_snapshot.build([row])
            with mock.patch("fleet.model.project_of", side_effect=AssertionError("lookup during draw")):
                self.assertEqual(render._gpu_session_label(owner(), [row], observations)[0],
                                 "actual-repo [a1]")

    def test_no_tag_uses_short_id_and_observed_repo_not_harness(self):
        row = session(sid="abcdefgh-one", name=None)
        self.assertEqual(render._gpu_session_label(owner(sid=row.session_id), [row]),
                         ("Study abcdefgh", "abcdefgh"))
        row.cwd = ""
        self.assertEqual(render._gpu_session_label(owner(sid=row.session_id), [row])[0], "abcdefgh")

    def test_full_identity_and_harness_are_preserved_for_all_three_harnesses(self):
        for harness, tag in (("claude", "c3"), ("codex", "a1"), ("opencode", "d4")):
            with self.subTest(harness=harness):
                self.process["session_owner"] = owner(harness)
                line = self.rows([session(harness, name="학습 담당")])[2]
                self.assertIn("학습 담당 [%s]" % tag, line)
                self.assertNotIn("미귀속", line)
        self.tags["codex", "abcdefgh-one"] = "e5"
        self.tags["codex", "abcdefgh-two"] = "f6"
        self.gpu["processes"] = [dict(self.process, session_owner=owner(sid=sid))
                                  for sid in ("abcdefgh-one", "abcdefgh-two")]
        line = self.rows([session(sid="abcdefgh-one", name="첫 세션"),
                          session(sid="abcdefgh-two", name="둘째 세션")])[2]
        self.assertIn("첫 세션 [e5]", line)
        self.assertIn("둘째 세션 [f6]", line)

    def test_narrow_view_keeps_session_tags_and_metric_columns(self):
        before = self.rows(width=80)[2]
        self.gpu["processes"].append(dict(self.process, pid=702, session_owner=owner(sid="sid-two")))
        line = self.rows([session(name="아주 긴 사람이 지정한 이름"),
                          session(sid="sid-two", name="두 번째 아주 긴 이름")], width=80)[2]
        self.assertIn("[a1]", line)
        self.assertIn("[b2]", line)
        for token in ("UTIL", "%", "VRAM", "GB"):
            self.assertEqual(before.index(token), line.index(token))
        self.assertLessEqual(render._dw(line), 79)

    def test_expanded_process_command_keeps_script_and_actual_session_over_reservation_label(self):
        render._ROUTE_FOLD = {render._GPU_FOLD_ALL: False}
        self.gpu["reservations"] = [{"pid": 700, "owner": self.process["owner"],
                                    "run_id": "beta0-vacant-shared-epoch99",
                                    "started_at": 1728000000, "task": "training detail"}]
        before = copy.deepcopy(self.snapshot)
        line = self.rows([session()])[3]
        self.assertIn("Study 메인 [a1]", line)
        self.assertIn("train_beta0.py", line)
        self.assertIn("--epochs 99", line)
        self.assertNotIn("run:", line)
        self.assertNotIn("vacant", line)
        self.assertNotIn("training detail", line)
        self.assertEqual(self.snapshot, before)

    @mock.patch.dict("os.environ", {"FLEET_NOW_LANG": "Korean"})   # Korean screen words
    def test_idle_and_unknown_metrics_do_not_acquire_false_session_owners(self):
        self.gpu["processes"] = []
        line = self.rows([session()])[2]
        self.assertIn("idle", line)
        self.assertNotIn("미귀속", line)
        self.assertNotIn("Study", line)
        self.gpu["processes"] = [dict(self.process, session_owner=None,
                                      gpu_placement="visible-device-access")]
        self.gpu["observation_source"] = "proc-fallback"
        line = self.rows([session()])[2]
        self.assertIn("UTIL/VRAM unknown", line)
        self.assertIn("미귀속", line)
        self.assertNotIn("idle", line)

    def test_unattributed_reads_in_english_without_a_korean_declaration(self):
        self.gpu["processes"] = [dict(self.process, session_owner=None,
                                      gpu_placement="visible-device-access")]
        self.gpu["observation_source"] = "proc-fallback"
        with mock.patch.dict("os.environ", {"FLEET_NOW_LANG": "English"}):
            line = self.rows([session()])[2]
        self.assertIn("unattributed", line)
        self.assertNotIn("미귀속", line)

    def test_long_expanded_alias_keeps_exact_tag_and_observed_script(self):
        render._ROUTE_FOLD = {render._GPU_FOLD_ALL: False}
        self.gpu["reservations"] = [{"pid": 700, "owner": owner(),
                                    "started_at": 1728000000, "task": "training detail"}]
        line = self.rows([session(name="사용자가 지정한 긴 별칭 " * 40)])[3]
        self.assertIn("[a1]", line)
        self.assertIn("train_beta0.py", line)
        self.assertIn("--epochs 99", line)
        self.assertLessEqual(render._dw(line), 199)

    def test_stale_observation_keeps_existing_expiry_and_never_rewrites_snapshot(self):
        before = copy.deepcopy(self.snapshot)
        with mock.patch.object(render.time, "monotonic", return_value=10):
            render.set_compute_hosts(self.snapshot)
            self.assertIn(("codex", "sid-one"), render._gpu_session_resources())
        with mock.patch.object(render.time, "monotonic", return_value=41):
            self.assertEqual(render._gpu_session_resources(), {})
            render._compute_host_rows(200, [session()])
        self.assertEqual(self.snapshot, before)


    def test_lease_free_resource_payload_rows_carry_the_launching_session_tag(self):
        """12-01 RESOURCES report: a registered owner's lease-free run shows its launching session.

        The owner's payload carries the route parent from jobs.log, so its GPU child here
        and the row its live ssh reaches on another host both take that session's tag,
        never the owner's own finished headless session.
        """
        from fleet.explorer import live
        utilities = ROOT / "utilities"
        runner = _load(utilities / "resource-runner.py", "labels_resource_runner")
        compute = _load(utilities / "compute-hosts.py", "labels_compute_hosts")
        parent = "parent-7f-session"
        with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
            base = Path(tmp)
            jobs = base / "dispatch" / "jobs.log"
            jobs.parent.mkdir(parents=True)
            metadata = ",".join(("attempt_id=att-labels-owner", "worker_type=owner",
                                 "dispatch_depth=1", "owner_route_id=rt-labels",
                                 "owner_route_hash=sha256:labels", "parent_sid=" + parent))
            jobs.write_text("\t".join(("2099-01-01T00:00:00Z", "done", "/work", "/work", "owner",
                                       metadata)) + "\n", encoding="utf-8")
            ledger = base / "route-chains" / "claude" / (parent + ".jsonl")
            ledger.parent.mkdir(parents=True)
            ledger.write_text(json.dumps({"event": "compose", "sid": parent}) + "\n", encoding="utf-8")
            worker = {key: "" for key, _harness in compute.SESSION_ENV_KEYS}
            worker.update({"AGENT_DISPATCH_ATTEMPT_ID": "att-labels-owner", "AGENT_DISPATCH_DEPTH": "1",
                           "AGENT_DISPATCH_JOBS": str(jobs), "AGENT_DISPATCH_CALLER_HARNESS": "claude",
                           "CLAUDE_CODE_SESSION_ID": "worker-own-session",
                           "HEARTING_RESOURCE_RUN_ID": "lease-free-run"})
            with mock.patch.dict("os.environ", {"XDG_STATE_HOME": str(base / "state-home"),
                                                "FLEET_ROUTE_CHAIN_DIR": str(ledger.parents[1])}):
                payload = runner.gpu_payload_environment(worker, None, jobs=jobs)

        # The GPU child: the probe reads the payload's inherited identity variables.
        local = _probe_namespace(compute)
        local.update(OWNER_CLAIMS=[], same_euid=lambda pid: True, harness_process=lambda pid: None,
                     proc_stat=lambda pid: {"ppid": 0, "pgid": 700, "start": 22, "state": "S"},
                     identity_env=lambda pid: {key: value for key, value in payload.items()
                                               if key in local["ENV_KEYS"]})
        local_owner, _reason, local_session = local["process_owner"](701, 22)
        # The payload's ssh client bridges its connection; the remote row follows it.
        session_keys = {key for key, _harness in compute.SESSION_ENV_KEYS}
        bridge_owner = compute._unique_session_owner(
            {key: value for key, value in payload.items() if key in session_keys})
        connection = {"client_address": "192.0.2.10", "client_port": 41000,
                      "server_address": "198.51.100.20", "server_port": 22}
        remote = _probe_namespace(compute)
        remote.update(OWNER_CLAIMS=[], same_euid=lambda pid: True, harness_process=lambda pid: None,
                      proc_stat=lambda pid: {"ppid": 0, "pgid": 900, "start": 33, "state": "S"},
                      identity_env=lambda pid: {"SSH_CONNECTION": "192.0.2.10 41000 198.51.100.20 22"},
                      SSH_SESSION_BRIDGES=remote["load_ssh_session_bridges"](
                          [{**connection, "owner": bridge_owner}] if bridge_owner else []))
        remote_owner, _reason, remote_session = remote["process_owner"](901, 33)

        rows = [dict(self.process, pid=701, owner=local_owner, session_owner=local_session),
                dict(self.process, pid=901, owner=remote_owner, session_owner=remote_session)]
        snapshot = {"compute_hosts": {"hosts": [
                        {"host": "here", "gpus": [{"index": 0, "processes": [rows[0]]}]},
                        {"host": "gpu-remote", "gpus": [{"index": 1, "processes": [rows[1]]}]}]},
                    "sessions": [{"harness": "claude", "session_id": parent, "session_tag": "7f"},
                                 {"harness": "claude", "session_id": "worker-own-session"}]}
        processes, _unregistered, _summary, _owner = live._gpu_process_records(snapshot)
        self.assertEqual([(row["host"], row["session_id"], row["session_tag"]) for row in processes],
                         [("here", parent, "7f"), ("gpu-remote", parent, "7f")])

        self.tags["claude", parent] = "7f"
        self.gpu["processes"] = rows
        line = self.rows([session("claude", parent, name=None)])[2]
        self.assertIn("[7f]", line)
        self.assertIn("▸ 2", line)


if __name__ == "__main__":
    unittest.main()
