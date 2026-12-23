#!/usr/bin/env python3
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "utilities"))
import dispatch_contract as D
from split_module_fixture import patch_split
sys.path.insert(0, str(ROOT / "tools"))
from fixture_processes import unique_attempt_id  # noqa: E402

WATCH = ROOT / "utilities" / "dispatch-reap-watch.py"
CURRENT = (
    "attempt_schema_version=2,dispatch_depth=2,transport=headless,"
    "execution_surface=registered-headless,registered_worker=1,"
    "fallback_hop=same-harness-headless,worker_type=stage"
)
OWNER = (
    "attempt_schema_version=2,dispatch_depth=1,transport=headless,"
    "execution_surface=registered-headless,registered_worker=1,"
    "fallback_hop=same-harness-headless,worker_type=owner"
)


def _row(status, repo, worktree, slug, meta_str):
    return f"2026-08-13T00:00:00Z\t{status}\t{repo}\t{worktree}\t{slug}\t{meta_str}"


def _registry_with_parent_and_leg(
    base, parent_proc, leg_proc, *, parent_open=True, foreign=None
):
    """Write a two-row registry sharing worktree/repo/slug and parent linkage.

    `foreign` selects one deliberately-broken parent axis for the
    not-a-completion-window fixtures: "worktree", "pid_start", or None
    (leaves ``parent_open`` alone to model a plain terminal parent row).
    """

    parent_identity = D.process_launch_identity(parent_proc.pid)
    leg_identity = D.process_launch_identity(leg_proc.pid)
    repo, worktree, slug = "/repo", "/wt", "owner"

    parent_meta = dict(parent_identity)
    parent_meta["attempt_id"] = unique_attempt_id("att-parent")
    parent_meta["launch_lifecycle"] = "registered"
    if foreign == "pid_start":
        parent_meta["pid_start"] = "1"

    leg_meta = dict(leg_identity)
    leg_meta["attempt_id"] = unique_attempt_id("att-leg")
    leg_meta["launch_lifecycle"] = "detached"
    leg_meta["parent"] = slug
    leg_meta["parent_attempt_id"] = unique_attempt_id("att-parent")
    leg_meta["log_file"] = str(base / "missing.jsonl")

    parent_worktree = "/wt-foreign" if foreign == "worktree" else worktree
    parent_status = "open" if parent_open else "done"

    jobs = base / "jobs.log"
    jobs.write_text(
        _row(
            parent_status,
            repo,
            parent_worktree,
            slug,
            OWNER + "," + ",".join(f"{k}={v}" for k, v in parent_meta.items()),
        )
        + "\n"
        + _row(
            "open",
            repo,
            worktree,
            "leg",
            CURRENT + "," + ",".join(f"{k}={v}" for k, v in leg_meta.items()),
        )
        + "\n",
        encoding="utf-8",
    )
    return jobs


def unreadable_late_process(test):
    """One same-UID process the drain scan cannot read (non-dumpable) and carrying no attempt tag:
    the unrelated kind (a setgid helper such as `ssh-agent`) that held ended attempts on 2026-12-02."""
    env = {key: value for key, value in os.environ.items() if key != D.ATTEMPT_DESCENDANT_ENV}
    blocker = subprocess.Popen(
        [sys.executable, "-c", "import ctypes, time\nctypes.CDLL(None).prctl(4, 0, 0, 0, 0)\n"
                               "print('ready', flush=True)\ntime.sleep(120)"],
        env=env, start_new_session=True, stdout=subprocess.PIPE)
    test.addCleanup(lambda: (blocker.kill(), blocker.wait(5), blocker.stdout.close()))
    test.assertEqual(blocker.stdout.readline(), b"ready\n")
    try:
        Path(f"/proc/{blocker.pid}/environ").read_bytes()
    except PermissionError:
        return blocker
    test.skipTest("this host reads a non-dumpable same-UID environment (root or CAP_SYS_PTRACE)")


import dispatch_completion_join as JOIN_FOR_WATCH  # noqa: E402


class DispatchReapWatchTest(unittest.TestCase):
    def setUp(self):
        self.fixture = tempfile.TemporaryDirectory(prefix="dispatch-reap-watch-")
        self.addCleanup(self.fixture.cleanup)
        root = Path(self.fixture.name)
        home = root / "home"
        for path in (home, root / "state", root / "config", root / "data",
                     root / "harness-state", root / "artifacts", root / "peer-ledger"):
            path.mkdir(parents=True, exist_ok=True)
        jobs = root / "jobs.log"
        jobs.touch()
        fixture_env = dict(os.environ)
        for key in tuple(fixture_env):
            if (key.startswith("AGENT_DISPATCH_")
                    or key.startswith("AGENT_ARTIFACT_")
                    or key in {"AGENT_HOME", "CLAUDE_HOME", "AGENT_RUNTIME_ROOT",
                               "AGENT_SESSION_ROLE", "HERDR_SOCKET_PATH",
                               "AGENT_HERDR_SESSION", "HERDR_SESSION",
                               "SERVICE_CURRENT", "HEARTING_SERVICE_CURRENT",
                               "AGENT_SERVICE_CURRENT", "AGENT_INSTALL_CURRENT",
                               "AGENT_INSTALL_ROOT"}):
                fixture_env.pop(key, None)
        fixture_env.update({
            "HOME": str(home), "XDG_STATE_HOME": str(root / "state"),
            "XDG_CONFIG_HOME": str(root / "config"), "XDG_DATA_HOME": str(root / "data"),
            "HARNESS_STATE_ROOT": str(root / "harness-state"),
            "HARNESS_DATA_ROOT": str(root / "data"),
            "AGENT_HOME": str(root / "agent-home"),
            "CLAUDE_HOME": str(root / "claude-home"),
            "AGENT_RUNTIME_ROOT": str(root / "runtime"),
            "AGENT_ARTIFACT_ROOT": str(root / "artifacts"),
            "AGENT_ARTIFACT_OUTPUT_DIR": str(root / "artifacts" / "output"),
            "AGENT_PEER_LEDGER_ROOT": str(root / "peer-ledger"),
            "AGENT_DISPATCH_JOBS": str(jobs),
            "CODEX_HOME": str(home / ".codex"),
            "CLAUDE_CONFIG_DIR": str(home / ".claude"),
            "OPENCODE_CONFIG_DIR": str(home / ".config" / "opencode"),
        })
        patcher = mock.patch.dict(os.environ, fixture_env, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_launcher_strips_attempt_tag_from_observer_environment(self):
        fake = mock.Mock(pid=37)
        with mock.patch.dict(os.environ, {
            D.ATTEMPT_DESCENDANT_ENV: "att-observer-self", "HEARTING_FIXTURE_KEEP": "1",
        }), mock.patch.object(D.subprocess, "Popen", return_value=fake) as spawn:
            self.assertEqual(os.environ.get(D.ATTEMPT_DESCENDANT_ENV), "att-observer-self")
            self.assertEqual(
                D.launch_reap_watch(
                    Path("/tmp/jobs.log"), "att-observer-self", 19, "200", 19
                ),
                37,
            )
            self.assertEqual(os.environ.get(D.ATTEMPT_DESCENDANT_ENV), "att-observer-self")
        self.assertNotIn(D.ATTEMPT_DESCENDANT_ENV, spawn.call_args.kwargs["env"])
        self.assertEqual(spawn.call_args.kwargs["env"]["HEARTING_FIXTURE_KEEP"], "1")

    def test_governance_environment_copies_parent_or_service_environment(self):
        with mock.patch.dict(os.environ, {
            D.ATTEMPT_DESCENDANT_ENV: unique_attempt_id("att-parent"), "HEARTING_FIXTURE_KEEP": "parent",
        }, clear=True):
            parent_before = dict(os.environ)
            parent_env = D.governance_environment()
            self.assertEqual(parent_env, {"HEARTING_FIXTURE_KEEP": "parent"})
            self.assertEqual(dict(os.environ), parent_before)

        self.assertEqual(D.governance_environment({}), {})
        service = {
            D.ATTEMPT_DESCENDANT_ENV: "att-service",
            "AGENT_HOME": "/fixture/releases/B",
            "HEARTING_FIXTURE_KEEP": "service",
        }
        service_before = dict(service)
        self.assertEqual(D.governance_environment(service), {
            "AGENT_HOME": "/fixture/releases/B", "HEARTING_FIXTURE_KEEP": "service",
        })
        self.assertEqual(service, service_before)

    def test_foreground_launch_requires_the_locked_seal_and_rejects_stale_digest(self):
        with tempfile.TemporaryDirectory() as td:
            jobs = Path(td) / "jobs.log"
            jobs.write_text(
                _row(
                    "open", "/repo", "/wt", "review",
                    "attempt_schema_version=2,dispatch_depth=1,transport=headless,"
                    "execution_surface=registered-headless,registered_worker=1,"
                    "fallback_hop=same-harness-headless,worker_type=review,"
                    "launch_lifecycle=foreground-scoped,attempt_id=att-fence,"
                    "pid=123,pid_start=456,pgid=123,pid_ns=pid:[1],"
                    "pid_observer_ns=pid:[1]",
                ) + "\n",
                encoding="utf-8",
            )
            with self.assertRaises(D.DispatchContractError) as missing:
                D.launch_reap_watch(jobs, "att-fence", 123, "456", 123)
            self.assertEqual(missing.exception.reason, "reap-watch-foreground-seal-required")
            seal = D.seal_foreground_result(
                jobs, "att-fence", 123, "456", 123,
                exit_code=7, failure="exit-7", group_empty=True,
            )
            stale = D.SealedForegroundOutcome(seal.values, "0" * 64)
            with self.assertRaises(D.DispatchContractError) as invalid:
                D.launch_reap_watch(
                    jobs, "att-fence", 123, "456", 123,
                    foreground_seal=stale,
                )
            self.assertEqual(invalid.exception.reason, "reap-watch-foreground-seal-invalid")
            with mock.patch.object(D.subprocess, "Popen", return_value=mock.Mock(pid=41)):
                self.assertEqual(
                    D.launch_reap_watch(
                        jobs, "att-fence", 123, "456", 123,
                        foreground_seal=seal,
                    ),
                    41,
                )

    def test_detached_watcher_waits_for_escaped_tagged_child_and_seals_receipt(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            jobs = base / "jobs.log"
            attempt = unique_attempt_id("att-detached-reap-watch")
            identity = self._tagged_residue_worker(attempt, hold=True)
            metadata = ",".join(
                f"{key}={value}"
                for key, value in {
                    **identity,
                    "attempt_id": attempt,
                    "launch_lifecycle": "detached",
                }.items()
            )
            jobs.write_text(
                "2026-08-09T00:00:00Z\tdone\t/repo\t/wt\tworker\t"
                f"{CURRENT},{metadata},note=completed-marker\n",
                encoding="utf-8",
            )
            watcher = subprocess.Popen(
                [
                    sys.executable,
                    str(WATCH),
                    "--jobs", str(jobs),
                    "--attempt-id", attempt,
                    "--pid", identity["pid"],
                    "--pid-start", identity["pid_start"],
                    "--pgid", identity["pgid"],
                    "--interval", "0.02",
                ]
            )
            self.addCleanup(lambda: watcher.poll() is None and (watcher.kill(), watcher.wait(5)))
            time.sleep(0.3)
            self.assertIsNone(watcher.poll(), "watcher ignored escaped descendant")
            self._release_residue()
            self.assertEqual(watcher.wait(timeout=60), 0)
            row = jobs.read_text(encoding="utf-8")
            self.assertIn("launch_outcome=governed-process-group-drained", row)
            self.assertIn(f"group_reap_proof={D.GROUP_REAP_PROOF}", row)
            self.assertIn(f"group_reap_pgid={identity['pgid']}", row)
            self.assertIn(
                f"attempt_descendant_proof={D.ATTEMPT_DESCENDANT_PROOF}", row
            )
            self.assertIn(
                f"attempt_descendant_observer_ns={identity['pid_observer_ns']}", row
            )
            self.assertFalse((base / "degradations").exists())

    def test_a_late_unreadable_process_outliving_the_grace_delays_the_receipt_not_drops_it(self):
        """2026-12-02: one unrelated same-UID process the scan cannot read, born after the attempt,
        outlived the drain grace; the watcher exited 69 without a receipt and nothing closed the
        route afterwards. The watcher now keeps looking and seals the receipt once it is gone."""
        with tempfile.TemporaryDirectory() as td:
            jobs = Path(td) / "jobs.log"
            attempt = unique_attempt_id("att-late-unreadable")
            worker = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(0.3)"],
                                      env=dict(os.environ, **{D.ATTEMPT_DESCENDANT_ENV: attempt}),
                                      start_new_session=True)
            identity = D.process_launch_identity(worker.pid)
            blocker = unreadable_late_process(self)
            metadata = {**identity, "attempt_id": attempt, "launch_lifecycle": "detached"}
            jobs.write_text("2026-12-02T00:00:00Z\tdone\t/repo\t/wt\tworker\t" + CURRENT + ","
                            + ",".join(f"{k}={v}" for k, v in metadata.items()) + ",note=completed-marker\n",
                            encoding="utf-8")
            watcher = subprocess.Popen([sys.executable, str(WATCH), "--jobs", str(jobs), "--attempt-id", attempt,
                                        "--pid", str(worker.pid), "--pid-start", identity["pid_start"],
                                        "--pgid", identity["pgid"], "--interval", "0.02", "--residue-grace", "0.3"])
            self.addCleanup(lambda: watcher.poll() is None and (watcher.kill(), watcher.wait(5)))
            worker.wait(timeout=5)
            self.assertEqual(D.attempt_tagged_descendants(metadata).state, "unverifiable")
            time.sleep(1.5)   # several times the grace
            code, row = watcher.poll(), jobs.read_text(encoding="utf-8")
            sealed = "launch_outcome=governed-process-group-drained" in row
            self.assertEqual((code, sealed), (None, False), "the watcher left the attempt without a receipt")
            blocker.kill()
            blocker.wait(timeout=5)
            self.assertEqual(watcher.wait(timeout=60), 0)
            row = jobs.read_text(encoding="utf-8")
            self.assertIn("launch_outcome=governed-process-group-drained", row)
            self.assertIn(f"group_reap_proof={D.GROUP_REAP_PROOF}", row)
            self.assertIn(f"attempt_descendant_proof={D.ATTEMPT_DESCENDANT_PROOF}", row)

    def _tagged_residue_worker(self, attempt, residue_seconds="30", *, resource=False, ignore_term=False, hold=False):
        """Spawn a worker that leaves one tagged, re-setsid'd survivor behind.

        ``hold=True`` makes the survivor a ``cat`` on the worker's stdin pipe: it
        lives until the test calls ``_release_residue`` (or the test ends), with
        no wall-clock assumption about how long the watcher takes to start."""

        script = (
            "import os,subprocess,sys,time\n"
            "env=dict(os.environ,AGENT_DISPATCH_ATTEMPT_ID=sys.argv[1])\n"
            "subprocess.Popen(['cat'] if sys.argv[3]=='hold' else ['sleep',sys.argv[2]],env=env,start_new_session=True)\n"
            "time.sleep(0.04)\n"
        )
        if ignore_term:
            payload = "import signal,time;signal.signal(signal.SIGTERM,signal.SIG_IGN);print('ready',flush=True);time.sleep(30)"
            script = ("import os,subprocess,sys\n"
                      f"p=subprocess.Popen([sys.executable,'-c',{payload!r}],env=os.environ,start_new_session=True,stdout=subprocess.PIPE)\n"
                      "assert p.stdout.readline()==b'ready\\n'\n"
                      "p.stdout.close()\n")
        worker = subprocess.Popen(
            [sys.executable, "-c", script, attempt, residue_seconds, "hold" if hold else "timed"],
            env=dict(os.environ, AGENT_DISPATCH_ATTEMPT_ID=attempt,
                     **({'HEARTING_RESOURCE_RUN_ID': 'preserved-training'} if resource else {})),
            start_new_session=True,
            stdin=subprocess.PIPE if hold else None,
        )
        identity = D.process_launch_identity(worker.pid)
        worker.wait(timeout=5)
        if hold:
            self._residue_hold = worker.stdin
            self.addCleanup(self._release_residue)

        def reap_residue():
            probe = D.attempt_tagged_descendants({"attempt_id": attempt, **identity})
            for pid, _start, _state in probe.members:
                try:
                    os.kill(pid, 9)
                except OSError:
                    pass

        self.addCleanup(reap_residue)
        return identity

    def _release_residue(self):
        """Close the pipe a ``hold=True`` survivor reads, letting it exit."""

        hold = getattr(self, "_residue_hold", None)
        if hold is not None and not hold.closed:
            hold.close()

    def test_terminal_tagged_residue_is_reaped_and_cleanup_settles(self):
        """H7 (rt-8561efa2 / att-e72e08e0): a worker-spawned background process
        that inherited the attempt tag outlived the worker. The sidecar rescanned
        /proc every 0.2 s for 95 minutes and the row could never drain."""

        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            jobs = base / "jobs.log"
            attempt = unique_attempt_id("att-tagged-residue-terminal")
            identity = self._tagged_residue_worker(attempt, ignore_term=True)
            metadata = ",".join(
                f"{key}={value}"
                for key, value in {
                    **identity,
                    "attempt_id": attempt,
                    "launch_lifecycle": "detached",
                    "pid_scope": "namespace-local",
                }.items()
            )
            jobs.write_text(
                "2026-08-09T00:00:00Z\tdone\t/repo\t/wt\tworker\t"
                f"{CURRENT},{metadata},note=completed-marker\n",
                encoding="utf-8",
            )
            started = time.monotonic()
            watcher = subprocess.Popen(
                [
                    sys.executable, str(WATCH),
                    "--jobs", str(jobs),
                    "--attempt-id", attempt,
                    "--pid", identity["pid"],
                    "--pid-start", identity["pid_start"],
                    "--pgid", identity["pgid"],
                    "--interval", "0.02",
                    "--residue-grace", "0.3",
                ]
            )
            self.assertEqual(watcher.wait(timeout=10), 0)
            self.assertLess(time.monotonic() - started, 8.0)
            row = jobs.read_text(encoding="utf-8")
            meta = D.parse_registry_metadata(row.strip().split("\t")[5])
            self.assertEqual(meta["launch_outcome"], "governed-process-group-drained")
            self.assertEqual(meta["attempt_descendant_proof"], D.ATTEMPT_DESCENDANT_PROOF)
            live = D.attempt_tagged_descendants(meta)
            self.assertEqual(live.state, "empty", "terminal residue must be gone")
            self.assertFalse(D.tagged_residue_receipt(meta))
            self.assertEqual(D.post_exit_receipt_reason(meta), "governed-process-group-drained")
            verdict = D.attempt_process_quiescence(meta, terminal_receipt=True)
            self.assertEqual(verdict.state, "quiescent", verdict.reason)
            before=jobs.read_bytes()
            self.assertTrue(D.resolve_attempt_cleanup(jobs,attempt,apply=True)["settled"])
            self.assertEqual(jobs.read_bytes(),before)

    def test_a_reaped_residue_with_a_late_unreadable_process_waits_for_it_then_seals(self):
        """A worker's leftover background process together with an unrelated same-UID process the
        scan cannot read, born after the attempt: the watcher reaped the leftover, its rescan read
        unverifiable and it exited 69 at once, and nothing sealed the receipt after the unreadable
        process ended. The real reap is now followed by the same wait as the clean drain."""
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            jobs = base / "jobs.log"
            attempt = unique_attempt_id("att-residue-late-unreadable")
            identity = self._tagged_residue_worker(attempt)
            blocker = unreadable_late_process(self)
            metadata = {**identity, "attempt_id": attempt, "launch_lifecycle": "detached",
                        "pid_scope": "namespace-local"}
            jobs.write_text("2026-12-02T00:00:00Z\tdone\t/repo\t/wt\tworker\t" + CURRENT + ","
                            + ",".join(f"{k}={v}" for k, v in metadata.items()) + ",note=completed-marker\n",
                            encoding="utf-8")
            before, files = jobs.read_bytes(), sorted(base.rglob("*"))
            self.assertEqual(D.attempt_tagged_descendants(metadata).state, "populated")
            watcher = subprocess.Popen([sys.executable, str(WATCH), "--jobs", str(jobs), "--attempt-id", attempt,
                                        "--pid", identity["pid"], "--pid-start", identity["pid_start"],
                                        "--pgid", identity["pgid"], "--interval", "0.02", "--residue-grace", "0.3"])
            self.addCleanup(lambda: watcher.poll() is None and (watcher.kill(), watcher.wait(5)))
            deadline = time.monotonic() + 30
            while D.attempt_tagged_descendants(metadata).state == "populated":
                self.assertLess(time.monotonic(), deadline, "the watcher never reaped the leftover")
                time.sleep(0.05)
            time.sleep(1.0)   # many rescans after the reap
            sealed = "launch_outcome=governed-process-group-drained" in jobs.read_text(encoding="utf-8")
            self.assertEqual((watcher.poll(), sealed), (None, False), "the watcher left the attempt without a receipt")
            # While the unreadable process lives nothing is written: no receipt, no close, no marker.
            self.assertEqual((jobs.read_bytes(), sorted(base.rglob("*"))), (before, files))
            blocker.kill()
            blocker.wait(timeout=5)
            self.assertEqual(watcher.wait(timeout=60), 0)
            meta = self._row_metadata(jobs)
            self.assertEqual(meta["launch_outcome"], "governed-process-group-drained")
            self.assertEqual(meta["group_reap_proof"], D.GROUP_REAP_PROOF)
            self.assertEqual(meta["attempt_descendant_proof"], D.ATTEMPT_DESCENDANT_PROOF)
            self.assertEqual(D.attempt_tagged_descendants(meta).state, "empty")

    def _open_residue_row(self, base, attempt, residue_seconds):
        """Open row whose worker finished (terminal envelope) leaving a tagged
        survivor; run the reap watcher until it seals the residue proof."""

        jobs = base / "jobs.log"
        log = base / f"{attempt}.claude.jsonl"
        log.write_text('{"type":"result","subtype":"success"}\n', encoding="utf-8")
        # Legacy residue recovery remains necessary for preserved resources.
        identity = self._tagged_residue_worker(attempt, residue_seconds, resource=True)
        metadata = ",".join(
            f"{key}={value}"
            for key, value in {
                **identity,
                "attempt_id": attempt,
                "launch_lifecycle": "detached",
                "pid_scope": "namespace-local",
                "log_file": str(log),
            }.items()
        )
        jobs.write_text(
            "2026-08-09T00:00:00Z\topen\t/repo\t/wt\tworker\t"
            f"{CURRENT},{metadata}\n",
            encoding="utf-8",
        )
        watcher = subprocess.Popen(
            [
                sys.executable, str(WATCH),
                "--jobs", str(jobs),
                "--attempt-id", attempt,
                "--pid", identity["pid"],
                "--pid-start", identity["pid_start"],
                "--pgid", identity["pgid"],
                "--interval", "0.02",
                "--residue-grace", "0.3",
            ]
        )
        self.assertEqual(watcher.wait(timeout=10), 0)
        return jobs

    @staticmethod
    def _row_metadata(jobs):
        return D.parse_registry_metadata(
            jobs.read_text(encoding="utf-8").strip().split("\t")[5]
        )

    def test_applied_terminal_cleanup_reaps_old_residue_preserves_result_and_other_attempt(self):
        with tempfile.TemporaryDirectory() as td:
            jobs = Path(td) / 'jobs.log'
            attempt = unique_attempt_id('att-snapshot-cleanup')
            identity = self._tagged_residue_worker(attempt)
            other = self._tagged_residue_worker(unique_attempt_id('att-unrelated-cleanup'))
            metadata = ','.join(f'{key}={value}' for key, value in {
                **identity, 'attempt_id': attempt, 'launch_lifecycle': 'detached',
                'pid_scope': 'namespace-local', 'note': 'completed-supervisor',
                'failure_class': 'pass',
            }.items())
            jobs.write_text(f'2026-10-09T00:00:00Z\tdone\t/repo\t/wt\tworker\t{CURRENT},{metadata}\n')
            before = jobs.read_bytes()
            self.assertEqual(D.resolve_attempt_cleanup(jobs, attempt)['reason'], 'attempt-descendant-live')
            self.assertEqual(jobs.read_bytes(), before)
            self.assertTrue(D.resolve_attempt_cleanup(jobs, attempt, apply=True)['settled'])
            self.assertEqual(D.attempt_tagged_descendants(self._row_metadata(jobs)).state, 'empty')
            self.assertEqual(D.attempt_tagged_descendants({'attempt_id': unique_attempt_id('att-unrelated-cleanup'), **other}).state, 'populated')
            self.assertEqual(self._row_metadata(jobs)['failure_class'], 'pass')
            self.assertEqual(self._row_metadata(jobs)['note'], 'completed-supervisor')

    def test_pidless_never_launched_cleanup_reaps_tagged_residue_preserves_running_worker(self):
        # SHELL rt-03e90752 / att-3a69: the pre-launch OpenCode inspection
        # timed out, so the launcher closed the row never-launched with no
        # pid recorded, while the probe's setsid `opencode serve --stdio`
        # child (tagged with the attempt id, TERM-ignoring) survived. The
        # terminal cleanup must drain that exact residue boundedly, and must
        # not touch a different attempt's still-running worker.
        with tempfile.TemporaryDirectory() as td:
            jobs = Path(td) / 'jobs.log'
            attempt = unique_attempt_id('att-pidless-probe-residue')
            self._tagged_residue_worker(attempt, ignore_term=True)
            running_attempt = unique_attempt_id('att-still-running')
            running = subprocess.Popen(
                ['sleep', '30'], start_new_session=True,
                env=dict(os.environ, AGENT_DISPATCH_ATTEMPT_ID=running_attempt))
            self.addCleanup(
                lambda: (running.kill(), running.wait()) if running.poll() is None else None)
            metadata = ','.join(f'{key}={value}' for key, value in {
                'attempt_id': attempt, 'launch_claimed': '0',
                'launch_outcome': 'never-launched',
                'note': 'dead-opencode-runtime-inspection-failed',
            }.items())
            jobs.write_text(
                f'2026-12-10T00:00:00Z\tdone\t/repo\t/wt\tworker\t{CURRENT},{metadata}\n')
            before = jobs.read_bytes()
            self.assertEqual(
                D.resolve_attempt_cleanup(jobs, attempt)['reason'],
                'attempt-descendant-live')
            self.assertEqual(jobs.read_bytes(), before)
            started = time.monotonic()
            result = D.resolve_attempt_cleanup(jobs, attempt, apply=True)
            self.assertLess(time.monotonic() - started, 8.0)
            self.assertTrue(result['settled'], result)
            self.assertEqual(
                D.attempt_tagged_descendants(self._row_metadata(jobs)).state, 'empty')
            self.assertIsNone(running.poll(), 'running worker was signalled')
            self.assertEqual(
                D.attempt_tagged_descendants({'attempt_id': running_attempt}).state,
                'populated')
            meta = self._row_metadata(jobs)
            self.assertEqual(meta['note'], 'dead-opencode-runtime-inspection-failed')
            self.assertEqual(meta['launch_claimed'], '0')
            self.assertNotIn('pid', meta)

    def test_leader_gone_open_row_reaps_tagged_setsid_survivor(self):
        # The leader process is gone (its helper already exited) and the row is
        # still open with no terminal envelope: the tagged setsid survivor is
        # residue of a dead writer, so the reap must collect it instead of
        # waiting forever for a terminal basis that will never arrive.
        import route_parent_close as CLOSE
        with tempfile.TemporaryDirectory() as td:
            jobs = Path(td) / 'jobs.log'
            attempt = unique_attempt_id('att-leader-gone-residue')
            identity = self._tagged_residue_worker(attempt, ignore_term=True)
            self.assertEqual(
                D.attempt_tagged_descendants({'attempt_id': attempt, **identity}).state,
                'populated')
            metadata = ','.join(f'{key}={value}' for key, value in {
                **identity, 'attempt_id': attempt, 'launch_lifecycle': 'detached',
                'pid_scope': 'namespace-local',
            }.items())
            fields = ['2026-10-09T00:00:00Z', 'running', '/repo', '/wt', 'worker',
                      f'{CURRENT},{metadata}']
            jobs.write_text('\t'.join(fields) + '\n')
            CLOSE.reap_terminal_descendants(jobs, fields)
            self.assertEqual(
                D.attempt_tagged_descendants({'attempt_id': attempt, **identity}).state,
                'empty')

    def test_pidless_cleanup_preserves_resource_tagged_residue_unsettled(self):
        # The pid-less branch keeps the resource policy: a survivor carrying
        # a resource-run tag is not agent residue, so cleanup stays unsettled
        # and nothing is signalled.
        with tempfile.TemporaryDirectory() as td:
            jobs = Path(td) / 'jobs.log'
            attempt = unique_attempt_id('att-pidless-resource-residue')
            self._tagged_residue_worker(attempt, resource=True)
            metadata = ','.join(f'{key}={value}' for key, value in {
                'attempt_id': attempt, 'launch_claimed': '0',
                'launch_outcome': 'never-launched',
                'note': 'dead-opencode-runtime-inspection-failed',
            }.items())
            jobs.write_text(
                f'2026-12-10T00:00:00Z\tdone\t/repo\t/wt\tworker\t{CURRENT},{metadata}\n')
            result = D.resolve_attempt_cleanup(jobs, attempt, apply=True)
            self.assertFalse(result['settled'], result)
            self.assertEqual(
                D.attempt_tagged_descendants({'attempt_id': attempt}).state, 'populated')

    def test_terminal_cleanup_never_signals_live_leader_or_foreign_namespace(self):
        from unittest import mock
        with tempfile.TemporaryDirectory() as td:
            jobs = Path(td) / 'jobs.log'
            proc = subprocess.Popen(['sleep', '30'], start_new_session=True,
                                    env=dict(os.environ, AGENT_DISPATCH_ATTEMPT_ID=unique_attempt_id('att-live-owner')))
            self.addCleanup(lambda: (proc.kill(), proc.wait()) if proc.poll() is None else None)
            identity = D.process_launch_identity(proc.pid)
            metadata = ','.join(f'{key}={value}' for key, value in {
                **identity, 'attempt_id': unique_attempt_id('att-live-owner'), 'launch_lifecycle': 'detached',
                'pid_scope': 'namespace-local',
            }.items())
            fields = ['2026-10-09T00:00:00Z', 'done', '/repo', '/wt', 'worker', f'{CURRENT},{metadata}']
            jobs.write_text('\t'.join(fields) + '\n')
            import route_parent_close as CLOSE
            with mock.patch.object(CLOSE, '_signal') as send:
                CLOSE.reap_terminal_descendants(jobs, fields)
                send.assert_not_called()
                with patch_split(D, 'attempt_scan_namespace_authority', return_value=False):
                    CLOSE.reap_terminal_descendants(jobs, fields)
                send.assert_not_called()
            self.assertIsNone(proc.poll())

    def test_residue_that_later_exits_is_released_by_the_runtime_not_left_draining(self):
        """stale-residue-1002 (BC [32], att-execute-e2584831102a-c3): the
        watcher sealed `attempt-tagged-residue-v1`, the survivor later exited,
        and nothing re-observed: the row stayed `post-exit-receipt-incomplete`
        for 2.5 h until the watcher was rerun by hand."""

        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            attempt = unique_attempt_id("att-residue-later-exits")
            # Leave a wide observation window after the watcher starts. A
            # short-lived survivor can exit during procfs scanning and turn
            # the intended residue fixture into a first-observation-empty
            # fixture before the residue receipt is sealed.
            jobs = self._open_residue_row(base, attempt, "5")
            meta = self._row_metadata(jobs)
            self.assertEqual(
                meta["attempt_descendant_proof"], D.ATTEMPT_DESCENDANT_RESIDUE_PROOF
            )
            self.assertEqual(meta["attempt_descendant_residue_basis"], "terminal-envelope")
            deadline = time.monotonic() + 12
            while D.attempt_tagged_descendants(meta).state != "empty":
                self.assertLess(time.monotonic(), deadline, "residue never exited")
                time.sleep(0.05)

            # Today's stall: the residue is gone, yet the receipt gate still
            # answers incomplete because only the empty proof releases it.
            verdict = D.attempt_process_quiescence(meta, terminal_receipt=True)
            self.assertEqual(
                (verdict.state, verdict.reason),
                ("unverifiable", "post-exit-receipt-incomplete"),
            )
            self.assertEqual(
                D.observed_attempt_liveness("open", meta, terminal_envelope=True).state,
                "unverifiable",
            )

            # The fix: the runtime repeats the watcher's own observation.
            before = jobs.read_bytes()
            dry = D.resolve_residue_drain(jobs, attempt)
            self.assertEqual((dry["state"], dry["changed"]), ("drained", False))
            self.assertEqual(jobs.read_bytes(), before)
            applied = D.resolve_residue_drain(jobs, attempt, apply=True)
            self.assertEqual((applied["state"], applied["changed"]), ("drained", True))
            fresh = self._row_metadata(jobs)
            self.assertEqual(fresh["attempt_descendant_proof"], D.ATTEMPT_DESCENDANT_PROOF)
            self.assertEqual(
                fresh["attempt_descendant_observer_ns"], meta["pid_observer_ns"]
            )
            for key in (
                "attempt_descendant_residue",
                "attempt_descendant_residue_count",
                "attempt_descendant_residue_basis",
                "attempt_descendant_residue_at",
            ):
                self.assertEqual(fresh[key], meta[key], key)
            verdict = D.attempt_process_quiescence(fresh, terminal_receipt=True)
            self.assertEqual(verdict.state, "quiescent", verdict.reason)
            self.assertEqual(
                D.observed_attempt_liveness("open", fresh, terminal_envelope=True).state,
                "reconcile-needed",
            )
            again = D.resolve_residue_drain(jobs, attempt, apply=True)
            self.assertEqual((again["changed"], again["reason"]),
                             (False, "residue-receipt-absent"))

    def test_live_residue_is_reported_not_upgraded(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            attempt = unique_attempt_id("att-residue-still-live")
            jobs = self._open_residue_row(base, attempt, "30")
            meta = self._row_metadata(jobs)
            live = D.attempt_tagged_descendants(meta)
            self.assertEqual(live.state, "populated")
            expected = [pid for pid, _s, _st in live.members]
            before = jobs.read_bytes()
            outcome = D.resolve_residue_drain(jobs, attempt, apply=True)
            self.assertEqual((outcome["state"], outcome["changed"]), ("residue-live", False))
            self.assertEqual(outcome["live_pids"], expected)
            self.assertEqual(jobs.read_bytes(), before)
            self.assertEqual(list(D.residue_live_pids(meta)), expected)

    def test_terminal_residue_inside_the_governed_group_is_reaped(self):
        """review finding 11: `nohup cmd &` without setsid keeps the governed
        pgid; when every live group member carries the tag it is residue."""
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            jobs = base / "jobs.log"
            attempt = unique_attempt_id("att-tagged-residue-ingroup")
            script = (
                "import os,subprocess,sys,time\n"
                "env=dict(os.environ,AGENT_DISPATCH_ATTEMPT_ID=sys.argv[1])\n"
                "subprocess.Popen(['sleep','30'],env=env)\n"   # same session and group
                "time.sleep(0.04)\n"
            )
            worker = subprocess.Popen(
                [sys.executable, "-c", script, attempt],
                env=dict(os.environ, AGENT_DISPATCH_ATTEMPT_ID=attempt),
                start_new_session=True,
            )
            identity = D.process_launch_identity(worker.pid)
            worker.wait(timeout=5)

            def reap_residue():
                for pid, _s, _st in D.attempt_tagged_descendants({"attempt_id": attempt, **identity}).members:
                    try:
                        os.kill(pid, 9)
                    except OSError:
                        pass

            self.addCleanup(reap_residue)
            metadata = ",".join(
                f"{key}={value}"
                for key, value in {**identity, "attempt_id": attempt, "launch_lifecycle": "detached"}.items()
            )
            jobs.write_text(
                "2026-08-09T00:00:00Z\tdone\t/repo\t/wt\tworker\t"
                f"{CURRENT},{metadata},note=completed-marker\n",
                encoding="utf-8",
            )
            self.assertEqual(D.process_group_observation(int(identity["pgid"])).state, "populated")
            watcher = subprocess.Popen(
                [
                    sys.executable, str(WATCH),
                    "--jobs", str(jobs),
                    "--attempt-id", attempt,
                    "--pid", identity["pid"],
                    "--pid-start", identity["pid_start"],
                    "--pgid", identity["pgid"],
                    "--interval", "0.02",
                    "--residue-grace", "0.3",
                ]
            )
            self.assertEqual(watcher.wait(timeout=10), 0)
            meta = D.parse_registry_metadata(jobs.read_text(encoding="utf-8").strip().split("\t")[5])
            self.assertEqual(meta["attempt_descendant_proof"], D.ATTEMPT_DESCENDANT_PROOF)
            self.assertFalse(D.tagged_residue_receipt(meta))

    def test_sd_open_47_tagged_residue_without_terminal_evidence_keeps_the_veto(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            jobs = base / "jobs.log"
            attempt = unique_attempt_id("att-tagged-residue-open")
            # The survivor carries a resource tag, so the leader-gone reap
            # preserves it (route_parent_close._non_resource_targets): a plain
            # cat is legitimately reaped once the leader is gone (a75c7c106)
            # and the watcher exits inside any fixed poll window, which is
            # what flaked this assertion in CI. With the survivor preserved,
            # the veto is the remaining rule: no terminal basis, no residue
            # seal, the watcher keeps looking until the survivor exits.
            identity = self._tagged_residue_worker(attempt, hold=True, resource=True)
            metadata = ",".join(
                f"{key}={value}"
                for key, value in {
                    **identity,
                    "attempt_id": attempt,
                    "launch_lifecycle": "detached",
                    "log_file": str(base / "missing.jsonl"),
                }.items()
            )
            jobs.write_text(
                "2026-08-09T00:00:00Z\topen\t/repo\t/wt\tworker\t"
                f"{CURRENT},{metadata}\n",
                encoding="utf-8",
            )
            watcher = subprocess.Popen(
                [
                    sys.executable, str(WATCH),
                    "--jobs", str(jobs),
                    "--attempt-id", attempt,
                    "--pid", identity["pid"],
                    "--pid-start", identity["pid_start"],
                    "--pgid", identity["pgid"],
                    "--interval", "0.02",
                    "--residue-grace", "0.1",
                ]
            )
            self.addCleanup(lambda: watcher.poll() is None and (watcher.kill(), watcher.wait(5)))
            # The survivor stays alive until released below, so this holds on any
            # runner speed: a watcher that exits now has given up on a live tag.
            time.sleep(0.6)
            self.assertIsNone(
                watcher.poll(), "open row without terminal evidence must keep waiting"
            )
            self._release_residue()
            self.assertEqual(watcher.wait(timeout=60), 0)
            row = jobs.read_text(encoding="utf-8")
            self.assertIn(f"attempt_descendant_proof={D.ATTEMPT_DESCENDANT_PROOF}", row)
            self.assertNotIn("attempt_descendant_residue=", row)

    def test_open_missing_result_is_closed_after_exact_group_drain(self):
        for provider_kind in ("", "cyberPolicy"):
            with self.subTest(provider_kind=provider_kind):
                self._assert_missing_result_close(provider_kind)

    def _assert_missing_result_close(self, provider_kind):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            jobs = base / "jobs.log"
            attempt = unique_attempt_id("att-detached-missing-result")
            log = base / "attempt.jsonl"
            if provider_kind:
                log.write_text(json.dumps({"type": "dispatch.supervisor.turn.failed",
                                           "codex_error_info": provider_kind,
                                           "message": "private-fixture-output"}) + "\n")
            worker = subprocess.Popen(
                ["sleep", "0.08"],
                env={**os.environ, D.ATTEMPT_DESCENDANT_ENV: attempt},
                start_new_session=True,
            )
            identity = D.process_launch_identity(worker.pid)
            metadata = ",".join(
                f"{key}={value}"
                for key, value in {
                    **identity,
                    "attempt_id": attempt,
                    "launch_lifecycle": "detached",
                    "log_file": str(log),
                    "route_id": "rt-reap-leg",
                    "route_hash": "sha256:reap-leg",
                    "route_node": "impl-review-alternative",
                    "fallback_ordinal": "1",
                    "parallel_group": "impl-review",
                    "batch_declared_size": "2",
                    "batch_parallel_leg_index": "1",
                    "harness": "codex",
                    "leg_class": "peer",
                }.items()
            )
            jobs.write_text(
                "2026-08-09T00:00:00Z\topen\t/repo\t/wt\tworker\t"
                f"{CURRENT},{metadata}\n",
                encoding="utf-8",
            )
            watcher = subprocess.Popen(
                [
                    sys.executable,
                    str(WATCH),
                    "--jobs", str(jobs),
                    "--attempt-id", attempt,
                    "--pid", str(worker.pid),
                    "--pid-start", identity["pid_start"],
                    "--pgid", identity["pgid"],
                    "--interval", "0.02",
                ],
            )
            worker.wait(timeout=5)
            self.assertEqual(watcher.wait(timeout=5), 0)
            row = jobs.read_text(encoding="utf-8")
            self.assertIn("\tdone\t", row)
            self.assertIn("note=dead-missing-result", row)
            self.assertIn("terminal_event=dispatch-reap-missing-result", row)
            metadata = D.parse_registry_metadata(row.rstrip("\n").split("\t")[5])
            self.assertEqual(metadata.get("provider_failure_kind", ""), provider_kind)
            self.assertNotIn("private-fixture-output", row)
            ledger = base / "degradations" / "rt-reap-leg.jsonl"
            with ledger.open(encoding="utf-8") as stream:
                events = [json.loads(line) for line in stream]
            self.assertEqual(len(events), 1)
            self.assertEqual(events[0]["writer"], "dispatch-reap-watch.py")
            self.assertEqual(events[0]["kind"], "leg-failure")
            self.assertEqual(events[0]["route_id"], "rt-reap-leg")
            self.assertEqual(events[0]["route_hash"], "sha256:reap-leg")
            self.assertEqual(events[0]["route_node"], "impl-review-alternative")
            self.assertEqual(events[0]["parallel_group"], "impl-review")
            self.assertEqual(events[0]["parallel_leg_index"], "1")
            self.assertEqual(events[0]["parallel_leg_count"], "2")
            self.assertEqual(events[0]["attempt_id"], attempt)
            self.assertEqual(events[0]["reason"], "dead-missing-result")

            replay = subprocess.run(
                [
                    sys.executable,
                    str(WATCH),
                    "--jobs", str(jobs),
                    "--attempt-id", attempt,
                    "--pid", str(worker.pid),
                    "--pid-start", identity["pid_start"],
                    "--pgid", identity["pgid"],
                    "--interval", "0.02",
                ],
                check=False,
            )
            self.assertEqual(replay.returncode, 0)
            with ledger.open(encoding="utf-8") as stream:
                replayed_events = [json.loads(line) for line in stream]
            self.assertEqual(replayed_events, events)

    def test_opencode_usage_limit_death_closes_capacity(self):
        # plan.md item 5: an OpenCode attempt that leaves no result envelope
        # closes as dead-capacity (not the generic dead-missing-result) when
        # its exact session binds to one ERROR line in the OpenCode server
        # log naming a usage-limit death.
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            jobs = base / "jobs.log"
            attempt = unique_attempt_id("att-opencode-capacity")
            attempt_log = base / f"{attempt}.opencode.jsonl"
            attempt_log.write_text(
                json.dumps({"type": "step_start", "sessionID": "ses_cap111"}) + "\n",
                encoding="utf-8",
            )
            server_log_dir = (
                base / ".dispatch" / "opencode-runtime" / attempt
                / "data" / "opencode" / "log"
            )
            server_log_dir.mkdir(parents=True)
            server_log = server_log_dir / "opencode.log"
            server_log.write_text(
                json.dumps({
                    "level": "ERROR", "time": "2026-08-09T00:00:05Z",
                    "session": {"id": "ses_cap111"},
                    "error": {"error": "Monthly usage limit reached. Resets in 13 days"},
                }) + "\n",
                encoding="utf-8",
            )
            worker = subprocess.Popen(
                ["sleep", "0.08"],
                env={**os.environ, D.ATTEMPT_DESCENDANT_ENV: attempt},
                start_new_session=True,
            )
            identity = D.process_launch_identity(worker.pid)
            metadata = ",".join(
                f"{key}={value}"
                for key, value in {
                    **identity,
                    "attempt_id": attempt,
                    "launch_lifecycle": "detached",
                    "log_file": str(attempt_log),
                    "harness": "opencode",
                }.items()
            )
            jobs.write_text(
                f"2026-08-09T00:00:00Z\topen\t{base}\t{base}\tworker\t"
                f"{CURRENT},{metadata}\n",
                encoding="utf-8",
            )
            watcher = subprocess.Popen(
                [
                    sys.executable,
                    str(WATCH),
                    "--jobs", str(jobs),
                    "--attempt-id", attempt,
                    "--pid", str(worker.pid),
                    "--pid-start", identity["pid_start"],
                    "--pgid", identity["pgid"],
                    "--interval", "0.02",
                ],
            )
            worker.wait(timeout=5)
            self.assertEqual(watcher.wait(timeout=5), 0)
            row = jobs.read_text(encoding="utf-8")
            self.assertIn("\tdone\t", row)
            self.assertIn("note=dead-capacity", row)
            self.assertIn("failure_class=capacity", row)
            self.assertIn(f"capacity_log={server_log}", row)

    def test_an_already_closed_owner_is_left_to_its_waiting_carrier_after_the_group_drains(self):
        # 2026-09-17: the supervisor closed its owner row (completed-supervisor)
        # while alive, so the in-process settlement deferred and no delivery
        # record existed. This watcher no longer retries it: the carrier that
        # waits for that execution makes the record (`ensure_completion_record`).
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            jobs = base / "jobs.log"
            attempt = unique_attempt_id("att-closed-owner")
            worker = subprocess.Popen(
                ["sleep", "0.08"],
                env={**os.environ, D.ATTEMPT_DESCENDANT_ENV: attempt},
                start_new_session=True,
            )
            identity = D.process_launch_identity(worker.pid)
            metadata = ",".join(
                f"{key}={value}"
                for key, value in {
                    **identity,
                    "attempt_id": attempt,
                    "launch_lifecycle": "detached",
                    "log_file": str(base / "owner.jsonl"),
                    "parent_attempt_id": "-",
                    "parent_completion_delivery": "claude-parent-runtime",
                    "parent_sid": "sess-closed-owner",
                    "owner_route_id": "rt-closed-owner",
                    "harness": "claude",
                }.items()
            )
            jobs.write_text(
                "2026-09-17T00:00:00Z\topen\t/repo\t/wt\towner\t"
                f"{OWNER},{metadata}\n",
                encoding="utf-8",
            )
            self.assertTrue(D.close_attempt_row(jobs, attempt, "completed-supervisor"))
            records = base / "pending-delivery"
            self.assertFalse(any(records.rglob("*.json")) if records.exists() else False)
            watcher = subprocess.Popen(
                [
                    sys.executable,
                    str(WATCH),
                    "--jobs", str(jobs),
                    "--attempt-id", attempt,
                    "--pid", str(worker.pid),
                    "--pid-start", identity["pid_start"],
                    "--pgid", identity["pgid"],
                    "--interval", "0.02",
                ],
            )
            worker.wait(timeout=5)
            self.assertEqual(watcher.wait(timeout=10), 0)
            self.assertFalse(any(records.rglob("*.json")) if records.exists() else False)
            # The carrier's own call, once the process is gone, makes the one record.
            made = JOIN_FOR_WATCH.ensure_completion_record(jobs, attempt, {}, now=0.0)
            self.assertIsNotNone(made.path, made)
            record = json.loads(made.path.read_text(encoding="utf-8"))
            self.assertEqual(record["route_id"], "rt-closed-owner")
            self.assertEqual(record["state"], "pending")

    def test_ledger_failure_does_not_change_missing_result_close(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            jobs = base / "jobs.log"
            attempt = unique_attempt_id("att-degradation-write-failure")
            worker = subprocess.Popen(
                ["sleep", "0.08"],
                env={**os.environ, D.ATTEMPT_DESCENDANT_ENV: attempt},
                start_new_session=True,
            )
            identity = D.process_launch_identity(worker.pid)
            metadata = ",".join(
                f"{key}={value}"
                for key, value in {
                    **identity,
                    "attempt_id": attempt,
                    "launch_lifecycle": "detached",
                    "log_file": str(base / "missing.jsonl"),
                    "route_id": "rt-ledger-failure",
                    "route_hash": "sha256:ledger-failure",
                    "route_node": "test-alternative",
                    "parallel_group": "test",
                    "batch_declared_size": "2",
                    "batch_parallel_leg_index": "1",
                }.items()
            )
            jobs.write_text(
                "2026-08-09T00:00:00Z\topen\t/repo\t/wt\tworker\t"
                f"{CURRENT},{metadata}\n",
                encoding="utf-8",
            )
            (base / "degradations").write_text("not-a-directory", encoding="utf-8")
            watcher = subprocess.Popen(
                [
                    sys.executable,
                    str(WATCH),
                    "--jobs", str(jobs),
                    "--attempt-id", attempt,
                    "--pid", str(worker.pid),
                    "--pid-start", identity["pid_start"],
                    "--pgid", identity["pgid"],
                    "--interval", "0.02",
                ]
            )
            worker.wait(timeout=5)
            self.assertEqual(watcher.wait(timeout=5), 0)
            row = jobs.read_text(encoding="utf-8")
            self.assertIn("\tdone\t", row)
            self.assertIn("note=dead-missing-result", row)
            self.assertIn("terminal_event=dispatch-reap-missing-result", row)
            self.assertEqual(
                (base / "degradations").read_text(encoding="utf-8"),
                "not-a-directory",
            )

    def test_live_parent_defers_missing_result_close(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            parent = subprocess.Popen(["sleep", "5"])
            leg = subprocess.Popen(
                ["sleep", "0.08"],
                env={**os.environ, D.ATTEMPT_DESCENDANT_ENV: unique_attempt_id("att-leg")},
                start_new_session=True,
            )
            try:
                jobs = _registry_with_parent_and_leg(base, parent, leg)
                leg_identity = D.process_launch_identity(leg.pid)
                watcher = subprocess.Popen(
                    [
                        sys.executable,
                        str(WATCH),
                        "--jobs", str(jobs),
                        "--attempt-id", unique_attempt_id("att-leg"),
                        "--pid", str(leg.pid),
                        "--pid-start", leg_identity["pid_start"],
                        "--pgid", leg_identity["pgid"],
                        "--interval", "0.02",
                        "--parent-recheck-interval", "0.05",
                    ]
                )
                leg.wait(timeout=5)
                deadline = time.time() + 3
                row = ""
                while time.time() < deadline:
                    row = jobs.read_text(encoding="utf-8")
                    if "reap_close_deferred=parent-live:process" in row:
                        break
                    time.sleep(0.05)
                self.assertIn("reap_close_deferred=parent-live:process", row)
                self.assertIn(unique_attempt_id("att-leg"), row.splitlines()[1])
                self.assertEqual(row.splitlines()[1].split("\t")[1], "open")

                self.assertTrue(
                    D.close_attempt_row(jobs, unique_attempt_id("att-leg"), "completed-marker")
                )
                self.assertEqual(watcher.wait(timeout=5), 0)
                row = jobs.read_text(encoding="utf-8")
                leg_row = next(
                    line for line in row.splitlines() if unique_attempt_id("att-leg") in line
                )
                self.assertEqual(leg_row.split("\t")[1], "done")
                self.assertIn("note=completed-marker", leg_row)
                self.assertNotIn("dead-missing-result", leg_row)
            finally:
                parent.kill()
                parent.wait(timeout=5)

    def test_dead_parent_closes_leg_as_missing_result(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            parent = subprocess.Popen(["sleep", "5"])
            leg = subprocess.Popen(
                ["sleep", "0.08"],
                env={**os.environ, D.ATTEMPT_DESCENDANT_ENV: unique_attempt_id("att-leg")},
                start_new_session=True,
            )
            jobs = _registry_with_parent_and_leg(base, parent, leg)
            leg_identity = D.process_launch_identity(leg.pid)
            leg.wait(timeout=5)
            parent.kill()
            parent.wait(timeout=5)
            watcher = subprocess.Popen(
                [
                    sys.executable,
                    str(WATCH),
                    "--jobs", str(jobs),
                    "--attempt-id", unique_attempt_id("att-leg"),
                    "--pid", str(leg.pid),
                    "--pid-start", leg_identity["pid_start"],
                    "--pgid", leg_identity["pgid"],
                    "--interval", "0.02",
                    "--parent-recheck-interval", "0.05",
                ]
            )
            self.assertEqual(watcher.wait(timeout=5), 0)
            row = jobs.read_text(encoding="utf-8")
            leg_row = next(line for line in row.splitlines() if unique_attempt_id("att-leg") in line)
            self.assertEqual(leg_row.split("\t")[1], "done")
            self.assertIn("note=dead-missing-result", leg_row)
            self.assertIn("terminal_event=dispatch-reap-missing-result", leg_row)

    def test_foreign_or_terminal_parent_row_is_not_a_completion_window(self):
        cases = {
            "terminal-parent": dict(parent_open=False),
            "foreign-worktree": dict(foreign="worktree"),
            "foreign-pid-start": dict(foreign="pid_start"),
        }
        for name, kwargs in cases.items():
            with self.subTest(name):
                with tempfile.TemporaryDirectory() as td:
                    base = Path(td)
                    parent = subprocess.Popen(["sleep", "5"])
                    leg = subprocess.Popen(
                        ["sleep", "0.08"],
                        env={**os.environ, D.ATTEMPT_DESCENDANT_ENV: unique_attempt_id("att-leg")},
                        start_new_session=True,
                    )
                    try:
                        jobs = _registry_with_parent_and_leg(base, parent, leg, **kwargs)
                        leg_identity = D.process_launch_identity(leg.pid)
                        watcher = subprocess.Popen(
                            [
                                sys.executable,
                                str(WATCH),
                                "--jobs", str(jobs),
                                "--attempt-id", unique_attempt_id("att-leg"),
                                "--pid", str(leg.pid),
                                "--pid-start", leg_identity["pid_start"],
                                "--pgid", leg_identity["pgid"],
                                "--interval", "0.02",
                                "--parent-recheck-interval", "0.05",
                            ]
                        )
                        leg.wait(timeout=5)
                        self.assertEqual(watcher.wait(timeout=5), 0)
                        row = jobs.read_text(encoding="utf-8")
                        leg_row = next(
                            line for line in row.splitlines() if unique_attempt_id("att-leg") in line
                        )
                        self.assertEqual(leg_row.split("\t")[1], "done")
                        self.assertIn("note=dead-missing-result", leg_row)
                        self.assertNotIn("reap_close_deferred=parent-live", leg_row)
                    finally:
                        parent.kill()
                        parent.wait(timeout=5)


class DrainScanRetryTest(unittest.TestCase):
    """An unverifiable drain scan (a process exiting mid-walk, or an unrelated one this user
    cannot read) is looked at again, backing off to the close-intent backstop, until it settles."""

    def setUp(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location("dispatch_reap_watch_module", WATCH)
        self.watcher = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.watcher)

    def watch(self, scans, grace, metadata=None, *, status="open", on_sleep=None, extra=None):
        from contextlib import ExitStack
        from types import SimpleNamespace
        metadata = metadata or {"attempt_id": "att-drain-retry", "pid_observer_ns": "pid:[1]"}
        annotated, self.sleeps = [], []

        def sleep(seconds):
            self.sleeps.append(seconds)
            if len(self.sleeps) > 64:
                raise AssertionError("the drain kept looking after the scan settled")
            if on_sleep is not None:
                on_sleep(len(self.sleeps))
        patches = {
            "attempt_record": lambda jobs, aid: (["now", status, "/r", "/w", "s", ""], metadata),
            "exact_binding": lambda *args: True,
            "process_namespace_identity": lambda *args: metadata.get("pid_observer_ns", "pid:[1]"),
            "attempt_scan_namespace_authority": lambda meta: True,
            "launched_attempt_identity": lambda fields: "identity",
            "process_start_ticks": lambda pid: "gone",
            "process_group_observation": lambda pgid: D.ProcessGroupObservation("empty"),
            "attempt_tagged_descendants": (mock.Mock(side_effect=scans) if scans is not None
                                           else D.attempt_tagged_descendants),
            # Stop right after the receipt write: the rest of the watcher is not under test.
            "annotate_attempt_row_if": lambda jobs, aid, values, predicate, **kwargs: annotated.append(values) and False,
            **(extra or {}),
        }
        args = SimpleNamespace(jobs=Path("/nonexistent/jobs.log"), attempt_id="att-drain-retry", pid=1,
                               pid_start="1", pgid=1, interval=0.01, drain_interval_max=0.02,
                               residue_grace=grace, parent_recheck_interval=1.0)
        with ExitStack() as stack:
            for name, value in patches.items():
                stack.enter_context(mock.patch.object(self.watcher, name, value))
            stack.enter_context(mock.patch.object(self.watcher.time, "sleep", sleep))
            return self.watcher.watch(args), annotated

    def ended_attempt(self, name):
        """The identity of an attempt leader that has already exited (pgid = its own pid)."""
        ended = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"], start_new_session=True)
        metadata = dict(D.process_launch_identity(ended.pid), pgid=str(ended.pid),
                        attempt_id=unique_attempt_id(name), launch_lifecycle="detached")
        ended.terminate()
        ended.wait(timeout=5)
        return metadata

    def test_a_transient_unverifiable_scan_still_seals_the_drain_receipt(self):
        denied = D.ProcessGroupObservation("unverifiable", reason="procfs-environ:4242:same-uid-unobservable")
        code, annotated = self.watch([denied, D.ProcessGroupObservation("empty")], grace=30.0)
        self.assertEqual(code, 65)   # the stubbed receipt write reports no change
        self.assertEqual(len(annotated), 1)
        self.assertEqual(annotated[0]["attempt_descendant_proof"], D.ATTEMPT_DESCENDANT_PROOF)
        self.assertEqual(annotated[0]["launch_outcome"], "governed-process-group-drained")
        self.assertEqual(self.sleeps, [0.01])

    def test_a_lasting_unverifiable_scan_is_looked_at_again_past_the_grace_and_seals_once_it_clears(self):
        denied = D.ProcessGroupObservation("unverifiable", reason="procfs-environ:4242:same-uid-unobservable")
        code, annotated = self.watch([denied] * 5 + [D.ProcessGroupObservation("empty")], grace=0.0)
        self.assertEqual(code, 65)   # the stubbed receipt write reports no change
        self.assertEqual([values["attempt_descendant_proof"] for values in annotated], [D.ATTEMPT_DESCENDANT_PROOF])
        self.assertEqual(len(self.sleeps), 5)

    def test_without_an_unreadable_process_the_drain_keeps_its_timing_and_result(self):
        member = D.ProcessGroupObservation("populated", ((4242, "1", "S"),))
        code, annotated = self.watch([member] * 3 + [D.ProcessGroupObservation("empty")], grace=30.0)
        self.assertEqual((code, self.sleeps), (65, [0.01, 0.02, 0.02]))
        self.assertEqual(annotated[0]["attempt_descendant_proof"], D.ATTEMPT_DESCENDANT_PROOF)
        metadata = self.ended_attempt("att-drain-plain")   # a real scan, nothing left behind
        code, annotated = self.watch(None, grace=30.0, metadata=metadata)
        self.assertEqual((code, self.sleeps), (65, []))
        self.assertEqual(annotated[0]["launch_outcome"], "governed-process-group-drained")

    def test_a_unit_leg_closes_once_the_unreadable_process_ends_and_rescans_back_off_to_the_backstop(self):
        """The scenes of 2026-12-02 in one watcher: a unit leg's leader has ended, an unrelated
        unreadable process born after it lives on past the grace, then ends."""
        from route_parent_close import CLOSE_INTENT_BACKSTOP_SECONDS
        metadata = dict(self.ended_attempt("att-drain-unit"), route_file="/r/route.json", route_node="one-shot")
        blocker = unreadable_late_process(self)
        self.assertEqual(D.attempt_tagged_descendants(metadata).state, "unverifiable")
        closed, written, row = [], [], object()

        def blocker_ends(sleeps):
            if sleeps == 16:   # far past the grace, and past the backoff reaching its ceiling
                blocker.kill()
                blocker.wait()   # blocks in waitpid: `time.sleep` is the stub here
        code, _stubbed = self.watch(None, grace=0.0, metadata=metadata, on_sleep=blocker_ends, extra={
            "annotate_attempt_row_if": lambda jobs, aid, values, predicate, **kwargs: written.append(values) or True,
            "exact_attempt_row": lambda jobs, aid: row,
            "_route_free_support_row": lambda current: False,
            "_route_free_review_row": lambda current: False,
            "terminal_envelope_observed": lambda log_file: True,
            "close_reaped_child": lambda current, **kwargs: closed.append((current, kwargs)) or "",
        })
        self.assertEqual(code, 0)
        self.assertEqual([values["launch_outcome"] for values in written], ["governed-process-group-drained"])
        self.assertEqual(written[0]["attempt_descendant_proof"], D.ATTEMPT_DESCENDANT_PROOF)
        # The unit's completion marker is written by this close (`close_reaped_child`; its marker
        # write is covered in dispatch_completion_join.test.py).
        self.assertEqual(closed, [(row, {"jobs": Path("/nonexistent/jobs.log")})])
        # While it lived, each look waited at least as long as the last, never past the backstop,
        # and stayed at the backstop once there instead of spinning back down.
        self.assertEqual(len(self.sleeps), 16)
        self.assertEqual(self.sleeps, sorted(self.sleeps))
        self.assertEqual(self.sleeps[0], 0.01)
        self.assertEqual(max(self.sleeps), CLOSE_INTENT_BACKSTOP_SECONDS)
        self.assertEqual(self.sleeps[self.sleeps.index(CLOSE_INTENT_BACKSTOP_SECONDS):],
                         [CLOSE_INTENT_BACKSTOP_SECONDS] * (16 - self.sleeps.index(CLOSE_INTENT_BACKSTOP_SECONDS)))

    def tagged_residue(self, metadata):
        """One live process carrying the attempt tag, and a stand-in reap that really ends it."""
        residue = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"],
                                   env=dict(os.environ, **{D.ATTEMPT_DESCENDANT_ENV: metadata["attempt_id"]}),
                                   start_new_session=True)
        self.addCleanup(lambda: (residue.kill(), residue.wait(5)))
        # `wait()` without a timeout blocks in waitpid: `time.sleep` is the stub inside `watch`.
        return residue, lambda jobs, fields: (residue.kill(), residue.wait()) and None

    def test_a_tagged_descendant_the_reap_leaves_running_is_sealed_as_residue_while_an_unreadable_process_lives(self):
        """The reap is stubbed to leave the tagged descendant running: a readable survivor still takes
        the residue path with an unreadable process alive. A reap that ends it is followed by the wait
        (`test_a_reaped_residue_waits_out_an_unreadable_process_and_writes_nothing_until_then`)."""
        metadata = self.ended_attempt("att-drain-residue")
        residue, _reap = self.tagged_residue(metadata)
        unreadable_late_process(self)
        reaped = []
        with mock.patch("route_parent_close.reap_terminal_descendants", lambda jobs, fields: reaped.append(fields)):
            code, annotated = self.watch(None, grace=0.0, metadata=metadata, status="done")
        self.assertEqual((code, len(reaped), self.sleeps), (65, 1, []))
        self.assertEqual(annotated[0]["attempt_descendant_proof"], D.ATTEMPT_DESCENDANT_RESIDUE_PROOF)
        self.assertIn(f"{residue.pid}:", annotated[0]["attempt_descendant_residue"])

    def test_a_reaped_residue_is_not_sealed_while_the_group_rescan_is_unverifiable(self):
        """An unverifiable group rescan carries no live member, so it would pass as residue-only:
        it is looked at again, and the receipt follows only once the group reads empty."""
        tagged = D.ProcessGroupObservation("populated", ((4242, "1", "S"),))
        unread = D.ProcessGroupObservation("unverifiable", reason="procfs-member:9:13")
        groups = iter([D.ProcessGroupObservation("empty"), unread, unread, D.ProcessGroupObservation("empty")])
        with mock.patch("route_parent_close.reap_terminal_descendants", lambda jobs, fields: None):
            code, annotated = self.watch([tagged] * 3 + [D.ProcessGroupObservation("empty")], grace=0.0,
                                         status="done", extra={"process_group_observation": lambda pgid: next(groups)})
        self.assertEqual(code, 65)   # the stubbed receipt write reports no change
        self.assertEqual([values["attempt_descendant_proof"] for values in annotated], [D.ATTEMPT_DESCENDANT_PROOF])

    def test_a_reaped_residue_without_an_unreadable_process_seals_at_once(self):
        metadata = self.ended_attempt("att-drain-reaped")
        _residue, reap = self.tagged_residue(metadata)
        with mock.patch("route_parent_close.reap_terminal_descendants", reap):
            code, annotated = self.watch(None, grace=0.0, metadata=metadata, status="done")
        self.assertEqual((code, self.sleeps), (65, []))   # no added wait
        self.assertEqual([values["attempt_descendant_proof"] for values in annotated], [D.ATTEMPT_DESCENDANT_PROOF])

    def test_a_reaped_residue_waits_out_an_unreadable_process_and_writes_nothing_until_then(self):
        """A unit leg whose leftover is reaped while an unrelated unreadable process lives on: the
        rescans take the clean drain's wait, and receipt and close follow only after it ends."""
        from route_parent_close import CLOSE_INTENT_BACKSTOP_SECONDS
        metadata = dict(self.ended_attempt("att-drain-reaped-unit"), route_file="/r/route.json", route_node="one-shot")
        _residue, reap = self.tagged_residue(metadata)
        blocker = unreadable_late_process(self)
        closed, written, row = [], [], object()

        def blocker_ends(sleeps):
            self.assertEqual((written, closed), ([], []), "written while the scan was unverifiable")
            if sleeps == 16:
                blocker.kill()
                blocker.wait()   # blocks in waitpid: `time.sleep` is the stub here
        with mock.patch("route_parent_close.reap_terminal_descendants", reap):
            code, _stubbed = self.watch(None, grace=0.0, metadata=metadata, on_sleep=blocker_ends, extra={
                "annotate_attempt_row_if": lambda jobs, aid, values, predicate, **kwargs: written.append(values) or True,
                "exact_attempt_row": lambda jobs, aid: row,
                "_route_free_support_row": lambda current: False,
                "_route_free_review_row": lambda current: False,
                "terminal_envelope_observed": lambda log_file: True,
                "close_reaped_child": lambda current, **kwargs: closed.append((current, kwargs)) or "",
            })
        self.assertEqual(code, 0)
        self.assertEqual([values["attempt_descendant_proof"] for values in written], [D.ATTEMPT_DESCENDANT_PROOF])
        self.assertEqual(closed, [(row, {"jobs": Path("/nonexistent/jobs.log")})])
        self.assertEqual(len(self.sleeps), 16)
        self.assertEqual(self.sleeps, sorted(self.sleeps))
        self.assertEqual(max(self.sleeps), CLOSE_INTENT_BACKSTOP_SECONDS)
        self.assertEqual(self.sleeps[-3:], [CLOSE_INTENT_BACKSTOP_SECONDS] * 3)

    def test_an_unreadable_session_across_a_uid_boundary_lets_the_drain_seal(self):
        """A process the attempt cannot have made (forked by a live parent under another UID, e.g.
        root's `sshd [priv]` for a VS Code Remote-SSH session) does not hold an ended attempt open."""
        import errno
        import os
        import subprocess
        import sys
        ended = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"], start_new_session=True)
        metadata = dict(D.process_launch_identity(ended.pid), pgid=str(ended.pid),
                        attempt_id="att-foreign-session", launch_lifecycle="detached")
        ended.terminate()
        ended.wait(timeout=5)
        late = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
        self.addCleanup(late.wait, 5)
        self.addCleanup(late.terminate)
        read_bytes, read_text = Path.read_bytes, Path.read_text

        def denied(path):
            if str(path) == f"/proc/{late.pid}/environ":
                raise PermissionError(errno.EACCES, "denied")
            return read_bytes(path)

        def parent_as(uid):
            def text(path, *args, **kwargs):
                value = read_text(path, *args, **kwargs)
                if str(path) == f"/proc/{os.getpid()}/status":
                    value = "".join(f"Uid:\t{uid}\t{uid}\t{uid}\t{uid}\n" if line.startswith("Uid:") else line + "\n"
                                    for line in value.splitlines())
                return value
            return text
        with mock.patch.object(Path, "read_bytes", denied), mock.patch.object(Path, "read_text", parent_as(0)):
            code, annotated = self.watch(None, grace=0.0, metadata=metadata)
        self.assertEqual(code, 65)   # the stubbed receipt write reports no change
        self.assertEqual(annotated[0]["launch_outcome"], "governed-process-group-drained")
        def late_ends(sleeps):
            if sleeps == 3:
                late.kill()
                late.wait()   # blocks in waitpid: `time.sleep` is the stub here
        with mock.patch.object(Path, "read_bytes", denied), \
                mock.patch.object(Path, "read_text", parent_as(os.getuid())):
            code, annotated = self.watch(None, grace=0.0, metadata=metadata, on_sleep=late_ends)
        # It could be the attempt's own, so the receipt waits until it has ended.
        self.assertEqual((code, len(self.sleeps), len(annotated)), (65, 3, 1))


class WorkerHomeRetentionCarrierTest(unittest.TestCase):
    """The post-exit reaper retires expired homes; no user step is involved."""

    def seed_expired_home(self, base, attempt):
        from worker_runtime_home import _builder
        key = _builder.worker_home_key(str(ROOT), "claude", "stage", attempt)
        home = base / "homes" / "workers" / key
        home.mkdir(parents=True)
        (home / "worker-home.json").write_text(json.dumps({
            "harness": "claude", "worker_type": "stage", "source": str(ROOT), "profile": None,
            "schema": 2, "identity": attempt, "key": key, "destination": False}))
        (home / "projects").mkdir()
        (home / "projects" / "t.jsonl").write_text("x")
        old = time.time() - 30 * 86400
        for path in (home / "projects" / "t.jsonl", home / "projects", home / "worker-home.json", home):
            os.utime(path, (old, old))
        # An earlier pass proved it eligible long ago.
        state = base / "homes" / "worker-retention"
        state.mkdir(parents=True)
        (state / "state.json").write_text(json.dumps({
            "schema": 1, "last_pass_ns": 0, "cursor": "",
            "eligible_since": {key: time.time_ns() - 20 * 86400 * 10**9}}))
        return home, key

    def test_a_reaper_exit_retires_an_expired_home_and_keeps_the_rest(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td).resolve()
            jobs = base / "jobs.log"
            attempt = unique_attempt_id("att-reaper-carrier")
            worker = subprocess.Popen(
                ["sleep", "0.05"], env={**os.environ, D.ATTEMPT_DESCENDANT_ENV: attempt},
                start_new_session=True)
            identity = D.process_launch_identity(worker.pid)
            metadata = ",".join(f"{k}={v}" for k, v in {
                **identity, "attempt_id": attempt, "launch_lifecycle": "detached",
                "log_file": str(base / "missing.jsonl")}.items())
            expired, key = self.seed_expired_home(base, "att-long-gone")
            from worker_runtime_home import _builder
            live_key = _builder.worker_home_key(str(ROOT), "claude", "stage", attempt)
            live_home = base / "homes" / "workers" / live_key
            live_home.mkdir(parents=True)
            (live_home / "worker-home.json").write_text(json.dumps({
                "harness": "claude", "worker_type": "stage", "source": str(ROOT), "profile": None,
                "schema": 2, "identity": attempt, "key": live_key, "destination": False}))
            jobs.write_text(
                "2026-10-01T00:00:00Z\topen\t/repo\t/wt\tworker\t"
                f"{CURRENT},{metadata},runtime_home={live_home}\n"
                "2026-09-01T00:00:00Z\tdone\t/repo\t/wt\told\t"
                f"{CURRENT},attempt_id=att-long-gone,harness=claude,runtime_home={expired},"
                "launch_outcome=never-launched\n", encoding="utf-8")
            watcher = subprocess.Popen([
                sys.executable, str(WATCH), "--jobs", str(jobs), "--attempt-id", attempt,
                "--pid", str(worker.pid), "--pid-start", identity["pid_start"],
                "--pgid", identity["pgid"], "--interval", "0.02"])
            worker.wait(timeout=5)
            self.assertEqual(watcher.wait(timeout=30), 0)
            self.assertFalse(expired.exists())
            self.assertTrue(live_home.is_dir())
            self.assertIn("\tdone\t", jobs.read_text(encoding="utf-8").splitlines()[0])
            record = json.loads((base / "homes/worker-retention/state.json").read_text())
            self.assertEqual(record["last_result"]["removed"], 1)
            # The attempt this reaper just closed carries a real post-exit receipt, so
            # its own home is proven quiet and starts its window instead of being
            # held as unverifiable for ever.
            self.assertEqual(record["last_result"]["kept"], {"within-window": 1})
            self.assertEqual(record["last_result"]["unknown"], {})

    def test_a_failing_sweep_does_not_change_the_watcher_result(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location("dispatch_reap_watch_main", WATCH)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        import worker_home_retention
        with mock.patch.object(module, "watch", return_value=65), \
                mock.patch.object(worker_home_retention, "sweep", side_effect=RuntimeError("boom")):
            code = module.main(["--jobs", "/nonexistent/jobs.log", "--attempt-id", "att-x",
                                "--pid", "1", "--pid-start", "1", "--pgid", "1"])
        self.assertEqual(code, 65)
        with mock.patch.object(module, "watch", return_value=0), \
                mock.patch.object(worker_home_retention, "sweep") as sweep:
            self.assertEqual(module.main(["--jobs", "/nonexistent/jobs.log", "--attempt-id", "att-x",
                                          "--pid", "1", "--pid-start", "1", "--pgid", "1"]), 0)
        sweep.assert_called_once()


class DeliveryPruneCarrierTest(unittest.TestCase):
    """The reaper's home pass carries the one bounded seven-day terminal prune."""

    def record(self, base, suffix, state, age_days):
        import dispatch_pending_delivery as P
        receipt = {"schema_version": 2, "state": "delivered", "kind": "fixture",
                   "parent_attempt_id": "att-" + "a" * 32, "job_registry": str(base / "jobs.log"),
                   "children": [], "delivery_classification": "attention"}
        delivery_id = "delivery-" + suffix * 32
        P.create(base, recipient_kind="claude-parent-runtime", recipient_key="sess-reaper",
                 delivery_id=delivery_id, session_generation="", session_generation_supported="0",
                 attempt_ids=["att-" + suffix * 32], parent_attempt_id="att-" + "a" * 32,
                 route_id="rt-reaper", route_node="execute", receipt=receipt,
                 receipt_digest=P._canonical_receipt_digest(receipt),
                 row_revisions={"att-" + suffix * 32: "deadbeef"})
        if state == "acked":
            P.claim(base, "sess-reaper", delivery_id, claim_owner="fixture", lease_seconds=60)
            P.ack(base, "sess-reaper", delivery_id, acked_by="fixture")
        path = P.record_path(base, "sess-reaper", delivery_id)
        old = time.time() - age_days * 86400
        os.utime(path, (old, old))
        return path

    def test_a_reaper_exit_prunes_week_old_terminal_deliveries(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td).resolve()
            jobs = base / "jobs.log"
            attempt = unique_attempt_id("att-reaper-prune")
            (base / "homes" / "workers").mkdir(parents=True, mode=0o700)
            old = self.record(base, "1", "acked", 8)
            recent = self.record(base, "2", "acked", 1)
            opened = self.record(base, "3", "pending", 30)
            worker = subprocess.Popen(
                ["sleep", "0.05"], env={**os.environ, D.ATTEMPT_DESCENDANT_ENV: attempt},
                start_new_session=True)
            identity = D.process_launch_identity(worker.pid)
            metadata = ",".join(f"{k}={v}" for k, v in {
                **identity, "attempt_id": attempt, "launch_lifecycle": "detached",
                "log_file": str(base / "missing.jsonl")}.items())
            jobs.write_text("2026-10-01T00:00:00Z\topen\t/repo\t/wt\tworker\t"
                            f"{CURRENT},{metadata}\n", encoding="utf-8")
            watcher = subprocess.Popen([
                sys.executable, str(WATCH), "--jobs", str(jobs), "--attempt-id", attempt,
                "--pid", str(worker.pid), "--pid-start", identity["pid_start"],
                "--pgid", identity["pgid"], "--interval", "0.02"])
            worker.wait(timeout=5)
            self.assertEqual(watcher.wait(timeout=60), 0)
            self.assertFalse(old.exists())
            self.assertTrue(Path(str(old) + ".pruned").is_file())
            self.assertTrue(recent.is_file())
            self.assertTrue(opened.is_file())

    def watch_main(self, jobs):
        import importlib.util
        spec = importlib.util.spec_from_file_location("dispatch_reap_watch_prune", WATCH)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        import dispatch_pending_delivery as P
        real_bounded = P.prune_bounded
        with mock.patch.object(module, "watch", return_value=65), \
                mock.patch.object(P, "PRUNE_RECORD_LIMIT", 1), \
                mock.patch.object(P, "prune_bounded", side_effect=real_bounded) as bounded, \
                mock.patch.object(P, "prune", side_effect=AssertionError("unbounded prune")) as unbounded:
            code = module.main(["--jobs", str(jobs), "--attempt-id", "att-x",
                                "--pid", "1", "--pid-start", "1", "--pgid", "1"])
        return code, bounded, unbounded

    def test_one_reaper_exit_prunes_once_within_the_bound(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td).resolve()
            jobs = base / "jobs.log"
            jobs.write_text("", encoding="utf-8")
            (base / "homes" / "workers").mkdir(parents=True, mode=0o700)
            olds = [self.record(base, "1", "acked", 9), self.record(base, "2", "acked", 8)]
            code, bounded, unbounded = self.watch_main(jobs)
            self.assertEqual(code, 65)
            # One prune per pass, the bounded one, under its record limit.
            bounded.assert_called_once()
            unbounded.assert_not_called()
            self.assertEqual([p.exists() for p in olds], [False, True])
            # The next exit inside the pass interval is not due: no prune at all.
            code, bounded, unbounded = self.watch_main(jobs)
            self.assertEqual(code, 65)
            bounded.assert_not_called()
            unbounded.assert_not_called()
            self.assertTrue(olds[1].exists())

    def test_a_failing_prune_does_not_change_the_watcher_result(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location("dispatch_reap_watch_prune_fail", WATCH)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        import dispatch_pending_delivery as P
        with tempfile.TemporaryDirectory() as td:
            base = Path(td).resolve()
            jobs = base / "jobs.log"
            jobs.write_text("", encoding="utf-8")
            (base / "homes" / "workers").mkdir(parents=True, mode=0o700)
            with mock.patch.object(module, "watch", return_value=65), \
                    mock.patch.object(P, "prune_bounded", side_effect=RuntimeError("boom")) as bounded:
                code = module.main(["--jobs", str(jobs), "--attempt-id", "att-x",
                                    "--pid", "1", "--pid-start", "1", "--pgid", "1"])
            self.assertEqual(code, 65)
            bounded.assert_called_once()


class AttemptRecordIndexTest(unittest.TestCase):
    """attempt_record reads the one row through the shared view, with the
    same last-match answer as the old whole-file text scan."""

    def setUp(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location("dispatch_reap_watch_record", WATCH)
        self.watcher = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.watcher)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.jobs = Path(self.tmp.name) / "jobs.log"

    @staticmethod
    def _line(status, aid, note):
        return f"t\t{status}\t/repo\t/wt\towner\tattempt_id={aid},note={note}"

    def _check(self, raw, aid, expect_note):
        self.jobs.write_bytes(raw)
        found = self.watcher.attempt_record(self.jobs, aid)
        text = self.watcher._attempt_record_from_text(self.jobs, aid)
        self.assertEqual(found, text)
        if expect_note is None:
            self.assertIsNone(found)
        else:
            self.assertEqual(found[1]["note"], expect_note)

    def test_last_row_wins_including_a_partial_tail_row(self):
        rows = "\n".join([self._line("open", "att-a", "first"), self._line("open", "att-b", "other"),
                          self._line("done", "att-a", "second")])
        self._check((rows + "\n").encode(), "att-a", "second")
        self._check(rows.encode(), "att-a", "second")
        self._check((rows + "\n" + self._line("done", "att-a", "tail")).encode(), "att-a", "tail")
        self._check(rows.encode(), "att-missing", None)

    def test_missing_registry_and_noncanonical_separators(self):
        self.assertIsNone(self.watcher.attempt_record(self.jobs, "att-a"))
        raw = (self._line("open", "att-a", "one") + "\r\n" + self._line("done", "att-a", "two")
               + "\n").encode()
        self._check(raw, "att-a", "two")


class IdleRegistryReleaseTest(unittest.TestCase):
    """A watcher that waits only on its worker's process holds no registry view meanwhile, and
    judges the ended worker on the registry as it is then. One that also watches for a parent
    close (a depth-1 frame or unit leg) keeps its view."""

    def setUp(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location("dispatch_reap_watch_idle", WATCH)
        self.watcher = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.watcher)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.jobs = Path(self.tmp.name) / "jobs.log"

    def watch(self, *, meta=CURRENT, while_waiting=lambda attempt: None):
        """Watch one real worker; `while_waiting` runs at the first look, before the worker ends.

        Returns (exit code, views held at that look, releases made, the attempt's last row)."""
        from types import SimpleNamespace
        import dispatch_registry_cache
        import peer_obligations
        attempt = unique_attempt_id("att-idle-release")
        worker = subprocess.Popen(["sleep", "60"], start_new_session=True,
                                  env={**os.environ, D.ATTEMPT_DESCENDANT_ENV: attempt})
        self.addCleanup(lambda: worker.poll() is None and (worker.kill(), worker.wait(5)))
        identity = D.process_launch_identity(worker.pid)
        row = {**identity, "attempt_id": attempt, "launch_lifecycle": "detached",
               "log_file": str(self.jobs.with_name("missing.jsonl"))}
        self.jobs.write_text(_row("open", "/repo", "/wt", "leg", meta + "," + ",".join(
            f"{key}={value}" for key, value in row.items())) + "\n", encoding="utf-8")
        dispatch_registry_cache.clear_cache()
        held, releases, ticks = [], [], self.watcher.process_start_ticks

        def look(pid):
            if not held:
                held.append(dispatch_registry_cache.metrics_snapshot()["cache_entries"])
                while_waiting(attempt)
                worker.terminate()
                worker.wait(timeout=5)
            return ticks(pid)
        args = SimpleNamespace(jobs=self.jobs, attempt_id=attempt, pid=worker.pid, pid_start=identity["pid_start"],
                               pgid=int(identity["pgid"]), interval=0.01, drain_interval_max=0.02,
                               residue_grace=30.0, parent_recheck_interval=0.01)
        with mock.patch.object(self.watcher, "process_start_ticks", look), \
                mock.patch.object(peer_obligations, "release_freed_memory", lambda **kw: releases.append(kw)):
            code = self.watcher.watch(args)
        rows = [line.split("\t") for line in self.jobs.read_text(encoding="utf-8").splitlines()]
        last = [fields for fields in rows if D.parse_registry_metadata(fields[5]).get("attempt_id") == attempt][-1]
        return code, held[0], len(releases), (last[1], D.parse_registry_metadata(last[5]))

    def test_the_wait_holds_no_view_and_an_unanswered_worker_still_closes(self):
        code, held, releases, (status, metadata) = self.watch()
        self.assertEqual((code, held, releases), (0, 0, 1))
        self.assertNotIn(status, {"open", "running"})
        self.assertEqual(metadata["note"], "dead-missing-result")
        self.assertEqual(metadata["group_reap_proof"], D.GROUP_REAP_PROOF)

    def test_a_row_changed_during_the_wait_is_judged_as_it_is_now(self):
        def closed_elsewhere(attempt):
            with self.jobs.open("a", encoding="utf-8") as handle:
                handle.write(_row("open", "/repo", "/wt", "other", CURRENT + ",attempt_id=att-other") + "\n")
            self.assertTrue(D.close_attempt_row(self.jobs, attempt, "completed-marker"))
        code, held, _releases, (status, metadata) = self.watch(while_waiting=closed_elsewhere)
        self.assertEqual((code, held), (0, 0))
        self.assertEqual((status, metadata["note"]), ("done", "completed-marker"))   # not closed again as missing
        self.assertEqual(metadata["launch_outcome"], "governed-process-group-drained")

    def test_a_leg_that_watches_for_a_parent_close_keeps_its_view(self):
        leg = OWNER.replace("worker_type=owner", "worker_type=frame")
        code, held, releases, (status, metadata) = self.watch(meta=leg)
        self.assertEqual((code, held, releases), (0, 1, 0))
        self.assertNotIn(status, {"open", "running"})
        self.assertEqual(metadata["note"], "dead-missing-result")


class LegCloseObservationCostTest(unittest.TestCase):
    """RV-PR1881 🟡4: a frame or unit leg's watcher reads a busy registry only when
    its route ledger changes, and judges the close whenever that ledger changes."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.jobs = Path(self.tmp.name) / "jobs.log"
        self.jobs.write_text("")
        self.journal = Path(self.tmp.name) / "ledger" / "journal.jsonl"

    def test_a_busy_registry_alone_does_not_reread_the_leg_row(self):
        import route_parent_close as CLOSE
        reads = []
        observer = CLOSE.RegistryObservation(self.jobs, "att-leg", lambda jobs, aid: reads.append(aid) or (None, {}),
                                             watched=self.journal)
        with mock.patch.object(CLOSE, "row_requested", return_value=False):
            observer.refresh()
            for n in range(3):
                with self.jobs.open("a") as handle:
                    handle.write(f"t\tdone\t/r\t/w\tother\tattempt_id=att-other-{n}\n")
                observer.refresh()
            self.assertEqual(len(reads), 1)
            self.journal.parent.mkdir()
            self.journal.write_text('{"evidence": {}}\n')
            observer.refresh()
            observer.refresh()
        self.assertEqual(len(reads), 2)

    def test_a_ledger_change_is_judged_even_when_the_row_reads_the_same(self):
        # RV-PR1881 2nd 🔴2: a close records its intent in the ledger before it marks any row,
        # so the row can read the same when the ledger change is seen.
        import route_parent_close as CLOSE
        judged = []
        observer = CLOSE.RegistryObservation(self.jobs, "att-leg", lambda jobs, aid: ("open", {"attempt_id": aid}),
                                             watched=self.journal)
        with mock.patch.object(CLOSE, "row_requested", side_effect=lambda meta, jobs: judged.append(1) or len(judged) > 1):
            self.assertFalse(observer.refresh()[2])
            self.assertFalse(observer.refresh()[2])   # nothing changed: nothing judged again
            self.journal.parent.mkdir()
            self.journal.write_text('{"evidence": {"parent_close": {}}}\n')
            self.assertTrue(observer.refresh()[2])
        self.assertEqual(len(judged), 2)


if __name__ == "__main__":
    unittest.main()
