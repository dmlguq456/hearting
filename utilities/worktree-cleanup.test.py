#!/usr/bin/env python3
from __future__ import annotations
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])

import contextlib
import io
import os
import importlib.util
from pathlib import Path
import shlex
import shutil
import subprocess
import tempfile
import time
import unittest
import json
import sys
import signal
import textwrap
import types
from unittest import mock


ROOT = Path(__file__).resolve().parents[1]
CACHE_TAG = "Signature: 8a477f597d28d172789f06886806bc55\n"
SCRIPT = ROOT / "utilities" / "worktree-cleanup.py"
_CLEANUP_SPEC = importlib.util.spec_from_file_location("worktree_cleanup_for_test", SCRIPT)
CLEANUP = importlib.util.module_from_spec(_CLEANUP_SPEC)
_CLEANUP_SPEC.loader.exec_module(CLEANUP)


# Repository fixtures model their own spawned actors, not the host's complete
# same-UID process namespace. Read real procfs for those actors, including
# permission errors. RawProcessTests below deliberately bypass this model.
# Actors are Popen children and Python descendants recorded by the private
# hook; this is not isolation from external actors or a shell-grandchild census.
# The private startup hook keeps the actual CLI and all three shell adapters;
# neither the production observer nor the verification lease has a test flag.
FIXTURE_PROCESS_VIEW = '''
import os
from pathlib import Path
import subprocess

def fixture_process_view(actors):
    original_entries = Path.iterdir
    original_start = subprocess.Popen.__init__
    def record(pid):
        fd = os.open(actors, os.O_WRONLY | os.O_APPEND)
        try:
            os.write(fd, (str(pid) + '\\n').encode())
        finally:
            os.close(fd)
    def start(process, *args, **kwargs):
        original_start(process, *args, **kwargs)
        record(process.pid)
    def entries(path):
        if path == Path('/proc'):
            return iter(Path('/proc') / pid for pid in
                        sorted(set(Path(actors).read_text().splitlines())))
        return original_entries(path)
    record(os.getpid())
    Path.iterdir = entries
    subprocess.Popen.__init__ = start
    def restore():
        Path.iterdir = original_entries
        subprocess.Popen.__init__ = original_start
    return restore
'''


def run(
    argv: list[str],
    cwd: Path | None = None,
    check: bool = True,
    env: dict[str, str] | None = None,
):
    result = subprocess.run(
        argv,
        cwd=str(cwd) if cwd else None,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=False,
        env=env,
    )
    if check and result.returncode != 0:
        raise AssertionError(f"{argv}: {result.stdout}\n{result.stderr}")
    return result


class CleanupFixture:
    def __init__(self, *, process_view=True):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.remote = self.root / "remote.git"
        self.repo = self.root / "project"
        self.wt_root = self.root / "project-wt"
        self.jobs = self.root / "jobs.log"
        self.audit = self.root / "cleanup.jsonl"
        self.closed = False
        run(["git", "init", "--bare", "-q", str(self.remote)])
        run(["git", "clone", "-q", str(self.remote), str(self.repo)])
        run(["git", "-C", str(self.repo), "config", "user.name", "test"])
        run(["git", "-C", str(self.repo), "config", "user.email", "test@example.com"])
        (self.repo / "source.txt").write_text("base\n", encoding="utf-8")
        run(["git", "-C", str(self.repo), "add", "source.txt"])
        run(["git", "-C", str(self.repo), "commit", "-qm", "base"])
        run(["git", "-C", str(self.repo), "branch", "-M", "main"])
        run(["git", "-C", str(self.repo), "push", "-qu", "origin", "main"])
        run(["git", "--git-dir", str(self.remote), "symbolic-ref", "HEAD", "refs/heads/main"])
        run(["git", "-C", str(self.repo), "remote", "set-head", "origin", "--auto"])
        self.restore_process_view = None
        self.process_environment = None
        if process_view:
            self.actors = self.root / "process-actors"
            self.actors.touch()
            startup = self.root / "python-startup"
            startup.mkdir()
            (startup / "sitecustomize.py").write_text(
                FIXTURE_PROCESS_VIEW + f"\nfixture_process_view({str(self.actors)!r})\n")
            namespace = {}
            exec(FIXTURE_PROCESS_VIEW, namespace)
            self.restore_process_view = namespace["fixture_process_view"](str(self.actors))
            # Keep the runner's usercustomize stderr hook and all other imports.
            self.process_environment = mock.patch.dict(os.environ, {
                "PYTHONPATH": str(startup) + os.pathsep + os.environ.get("PYTHONPATH", "")})
            self.process_environment.start()

    def close(self):
        if self.closed:
            return
        self.closed = True
        if self.restore_process_view is not None:
            self.restore_process_view()
            self.restore_process_view = None
            self.process_environment.stop()
            # Only this fixture's observed actors can retain its private files.
            # The command's lease remains responsible for any live descendants.
            for pid in set(self.actors.read_text().splitlines()) - {str(os.getpid())}:
                if not CLEANUP.proc_is_gone(Path('/proc') / pid):
                    self.temp._finalizer.detach()
                    print(f"cleanup fixture retained: live/unknown actor={pid} root={self.root}", file=sys.stderr)
                    return
        self.temp.cleanup()

    def add_worktree(self, name: str, with_commit: bool = False) -> Path:
        path = self.wt_root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        run(["git", "-C", str(self.repo), "worktree", "add", "-q", "-b", name, str(path), "main"])
        if with_commit:
            (path / f"{name}.txt").write_text(f"{name}\n", encoding="utf-8")
            run(["git", "-C", str(path), "add", "."])
            run(["git", "-C", str(path), "commit", "-qm", name])
        return path

    def merge_and_push(self, name: str):
        run(["git", "-C", str(self.repo), "merge", "--no-ff", "-qm", f"merge {name}", name])
        run(["git", "-C", str(self.repo), "push", "-q", "origin", "main"])

    def merge_and_push_from_clone(self, name: str):
        run(["git", "-C", str(self.repo), "push", "-q", "origin", name])
        clone = self.root / "merge-clone"
        run(["git", "clone", "-q", str(self.remote), str(clone)])
        run(["git", "-C", str(clone), "config", "user.name", "test"])
        run(["git", "-C", str(clone), "config", "user.email", "test@example.com"])
        run(
            [
                "git", "-C", str(clone), "merge", "--no-ff", "-qm",
                f"merge {name}", f"origin/{name}",
            ]
        )
        run(["git", "-C", str(clone), "push", "-q", "origin", "HEAD:main"])

    def cleanup(
        self,
        path: Path,
        apply: bool = False,
        integration_ref: str | None = None,
        repository_mode: str | None = None,
    ):
        action = "--apply" if apply else "--check"
        argv = [str(SCRIPT), action, "--worktree", str(path)]
        if integration_ref is not None:
            argv.extend(["--integration-ref", integration_ref])
        if repository_mode is not None:
            argv.extend(["--repository-mode", repository_mode])
        argv.extend(["--jobs", str(self.jobs), "--audit", str(self.audit)])
        return run(argv, cwd=self.root, check=False)

    def cleanup_via(self, entrypoint: Path, path: Path, extra_env: dict[str, str] | None = None):
        if entrypoint.name == "preflight.sh":
            argv = [str(entrypoint), "worktree-cleanup"]
        else:
            argv = [str(entrypoint)]
        argv.extend(["--check", "--worktree", str(path), "--jobs", str(self.jobs), "--audit", str(self.audit)])
        env = {**os.environ, "AGENT_HOME": str(ROOT)}
        if extra_env:
            env.update(extra_env)
        return run(argv, cwd=self.root, check=False, env=env)

    def fail_git_fetch(self) -> dict[str, str]:
        shim_dir = self.root / "git-shim"
        shim_dir.mkdir()
        shim = shim_dir / "git"
        real_git = shutil.which("git")
        if not real_git:
            raise AssertionError("git executable is not available")
        shim.write_text(
            "#!/bin/sh\n"
            "for arg do\n"
            "  if [ \"$arg\" = fetch ]; then\n"
            "    echo 'injected fetch failure' >&2\n"
            "    exit 128\n"
            "  fi\n"
            "done\n"
            f"exec {shlex.quote(real_git)} \"$@\"\n",
            encoding="utf-8",
        )
        shim.chmod(0o755)
        return {"PATH": f"{shim_dir}:{os.environ.get('PATH', '')}"}

    def cleanup_all(self, apply: bool = False):
        action = "--apply" if apply else "--check"
        return run(
            [
                str(SCRIPT),
                action,
                "--all-eligible",
                "--repo",
                str(self.repo),
                "--jobs",
                str(self.jobs),
                "--audit",
                str(self.audit),
            ],
            cwd=self.root,
            check=False,
        )


class WorktreeCleanupTests(unittest.TestCase):
    def setUp(self):
        self.fx = CleanupFixture()

    def tearDown(self):
        self.fx.close()

    def test_read_only_status_passes_optional_lock_setting(self):
        path = self.fx.add_worktree("readonly-status")
        real_git = shutil.which("git")
        bindir = self.fx.root / "optional-lock-bin"
        bindir.mkdir()
        log = self.fx.root / "optional-lock-env"
        shim = bindir / "git"
        shim.write_text("#!/bin/sh\n"
                        'for arg do if [ "$arg" = status ]; then\n'
                        'printf "%s\\n" "$GIT_OPTIONAL_LOCKS" >> ' + shlex.quote(str(log)) + '\n'
                        'fi; done\nexec ' + shlex.quote(real_git) + ' "$@"\n')
        shim.chmod(0o755)
        with mock.patch.dict(os.environ, {"PATH": str(bindir) + os.pathsep + os.environ["PATH"]}):
            CLEANUP.evaluate(path, self.fx.jobs, None)
        self.assertEqual(log.read_text().splitlines(), ["0"])

    def test_private_process_view_counts_real_unreadable_actor_without_blocking(self):
        path = self.fx.add_worktree('fixture-unreadable')
        with RawProcessTests.actor(self, path, unreadable=True) as process:
            self.assertIn(str(process.pid), self.fx.actors.read_text().splitlines())
            self.assertFalse(CLEANUP.proc_is_gone(Path('/proc') / str(process.pid)))
            kind, rows, unreadable = CLEANUP.process_snapshot()
            self.assertEqual((kind, unreadable), ('procfs', 1))
            self.assertNotIn(process.pid, [pid for pid, _start, _cwd in rows])
            result = self.fx.cleanup(path)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn('process_scan=procfs\n', result.stdout)
            self.assertIn('unreadable_pids=1', result.stdout)
            self.assertNotIn('process-scan-unavailable', result.stdout)
            self.assertIsNone(process.poll())

    def test_fixture_close_retains_live_actor_diagnostics_on_repeat(self):
        root = self.fx.root
        with RawProcessTests.actor(self, root) as process:
            self.fx.close()
            self.fx.close()
            self.assertIsNone(process.poll())
            self.assertTrue((root / 'process-actors').is_file())
        # Only our retained scratch, after its exact actor has settled.
        self.assertEqual(process.returncode, 0)
        shutil.rmtree(root)

    def test_default_remote_accepts_merge_from_separate_clone_with_stale_main(self):
        path = self.fx.add_worktree("remote-merged", with_commit=True)
        target_head = run(["git", "-C", str(path), "rev-parse", "HEAD"]).stdout.strip()
        local_main = run(["git", "-C", str(self.fx.repo), "rev-parse", "main"]).stdout.strip()
        self.fx.merge_and_push_from_clone("remote-merged")
        run(["git", "-C", str(self.fx.repo), "checkout", "-qb", "operator-work"])

        result = self.fx.cleanup(path)

        remote_main = run(
            ["git", "--git-dir", str(self.fx.remote), "rev-parse", "refs/heads/main"]
        ).stdout.strip()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("status=eligible", result.stdout)
        self.assertIn("integration_ref=origin/main", result.stdout)
        self.assertIn(f"integration_commit={remote_main}", result.stdout)
        self.assertEqual(
            run(["git", "-C", str(self.fx.repo), "rev-parse", "main"]).stdout.strip(),
            local_main,
        )
        self.assertEqual(
            run(["git", "-C", str(self.fx.repo), "branch", "--show-current"]).stdout.strip(),
            "operator-work",
        )
        # The check judged by the remote's own main, and brought nothing of it into the repository.
        for commit, there in ((target_head, 0), (remote_main, 1)):
            known = run(["git", "-C", str(self.fx.repo), "cat-file", "-e", commit], check=False)
            self.assertEqual(min(known.returncode, 1), there)

    def test_default_remote_works_without_a_local_default_branch(self):
        path = self.fx.add_worktree("without-local-main")
        run(["git", "-C", str(self.fx.repo), "checkout", "-qb", "operator-work"])
        run(["git", "-C", str(self.fx.repo), "branch", "-D", "main"])

        result = self.fx.cleanup(path)

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("integration_ref=origin/main", result.stdout)

    def test_default_remote_uses_advertised_branch_name(self):
        path = self.fx.add_worktree("alternate-default")
        run(["git", "-C", str(self.fx.repo), "push", "-q", "origin", "main:trunk"])
        run(["git", "--git-dir", str(self.fx.remote), "symbolic-ref", "HEAD", "refs/heads/trunk"])

        result = self.fx.cleanup(path)

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("integration_ref=origin/trunk", result.stdout)

    def test_remote_fetch_failure_does_not_use_cached_remote_ref(self):
        path = self.fx.add_worktree("fetch-failure", with_commit=True)
        self.fx.merge_and_push("fetch-failure")
        run(["git", "-C", str(self.fx.repo), "fetch", "-q", "origin", "main"])
        original_run = CLEANUP.run

        def fail_fetch(argv, **kwargs):
            if "fetch" in argv:
                return subprocess.CompletedProcess(argv, 128, "", "network unavailable")
            return original_run(argv, **kwargs)

        with mock.patch.object(CLEANUP, "run", side_effect=fail_fetch):
            with self.assertRaisesRegex(RuntimeError, "cannot fetch origin/main"):
                CLEANUP.evaluate(path, self.fx.jobs, None)

    def test_remote_graph_and_ahead_count_errors_fail_closed(self):
        path = self.fx.add_worktree("invalid-git-evidence")
        original_run = CLEANUP.run

        def fail_merge_base(argv, **kwargs):
            if "merge-base" in argv:
                return subprocess.CompletedProcess(argv, 2, "", "invalid graph")
            return original_run(argv, **kwargs)

        with mock.patch.object(CLEANUP, "run", side_effect=fail_merge_base):
            with self.assertRaisesRegex(RuntimeError, "cannot verify worktree HEAD"):
                CLEANUP.evaluate(path, self.fx.jobs, None)

        def invalid_rev_list(argv, **kwargs):
            if "rev-list" in argv:
                return subprocess.CompletedProcess(argv, 0, "bad 0\n", "")
            return original_run(argv, **kwargs)

        with mock.patch.object(CLEANUP, "run", side_effect=invalid_rev_list):
            with self.assertRaisesRegex(RuntimeError, "invalid integration ahead/behind counts"):
                CLEANUP.evaluate(path, self.fx.jobs, None)

    def test_default_remote_query_failure_is_evidence_error(self):
        path = self.fx.add_worktree("remote-query-failure")
        run(["git", "-C", str(self.fx.repo), "remote", "set-url", "origin", str(self.fx.root / "missing.git")])

        result = self.fx.cleanup(path)

        self.assertEqual(result.returncode, 3)
        self.assertIn("reasons=evidence-error", result.stdout)

    def test_explicit_local_ref_requires_selected_local_tip_to_include_target(self):
        path = self.fx.add_worktree("explicit-local", with_commit=True)
        self.fx.merge_and_push_from_clone("explicit-local")

        result = self.fx.cleanup(path, integration_ref="main")

        self.assertEqual(result.returncode, 3)
        self.assertIn("unmerged", result.stdout)

    def test_explicit_local_full_ref_uses_local_and_fresh_upstream_tips(self):
        path = self.fx.add_worktree("explicit-local-full", with_commit=True)
        self.fx.merge_and_push("explicit-local-full")

        result = self.fx.cleanup(path, integration_ref="refs/heads/main")

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("status=eligible", result.stdout)

    def test_diverged_local_integration_is_blocked_when_remote_contains_target(self):
        path = self.fx.add_worktree("diverged-main", with_commit=True)
        self.fx.merge_and_push_from_clone("diverged-main")
        run(["git", "-C", str(self.fx.repo), "commit", "--allow-empty", "-qm", "local main ahead"])

        result = self.fx.cleanup(path)

        self.assertEqual(result.returncode, 3)
        self.assertIn("integration-not-pushed", result.stdout)

    def test_explicit_remote_short_and_full_refs_use_fresh_remote(self):
        for ref in ("origin/main", "refs/remotes/origin/main"):
            with self.subTest(ref=ref):
                fx = CleanupFixture()
                try:
                    path = fx.add_worktree("explicit-remote", with_commit=True)
                    fx.merge_and_push_from_clone("explicit-remote")
                    result = fx.cleanup(path, integration_ref=ref)
                    self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                    self.assertIn("status=eligible", result.stdout)
                finally:
                    fx.close()

    def test_default_remote_ignores_missing_or_stale_origin_head_cache(self):
        path = self.fx.add_worktree("origin-head-cache")
        run(["git", "-C", str(self.fx.repo), "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/old-default"])

        result = self.fx.cleanup(path)

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("integration_ref=origin/main", result.stdout)

    def test_default_remote_works_when_origin_head_cache_is_missing(self):
        path = self.fx.add_worktree("missing-origin-head")
        run(["git", "-C", str(self.fx.repo), "symbolic-ref", "--delete", "refs/remotes/origin/HEAD"])

        result = self.fx.cleanup(path)

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("integration_ref=origin/main", result.stdout)

    def test_explicit_local_only_skips_remote_fetch(self):
        path = self.fx.add_worktree("local-only-no-network")
        run(["git", "-C", str(self.fx.repo), "remote", "set-url", "origin", str(self.fx.root / "missing-remote.git")])

        result = self.fx.cleanup(path, integration_ref="main", repository_mode="local-only")

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("integration_upstream=local-only", result.stdout)

    def test_remote_evidence_failure_blocks_apply_without_removing_worktree(self):
        path = self.fx.add_worktree("fetch-failure-apply")
        original_run = CLEANUP.run

        def fail_fetch(argv, **kwargs):
            if "fetch" in argv:
                return subprocess.CompletedProcess(argv, 128, "", "network unavailable")
            return original_run(argv, **kwargs)

        output = io.StringIO()
        with mock.patch.object(CLEANUP, "run", side_effect=fail_fetch):
            with contextlib.redirect_stdout(output):
                result = CLEANUP.main(
                    [
                        str(SCRIPT), "--apply", "--worktree", str(path),
                        "--jobs", str(self.fx.jobs), "--audit", str(self.fx.audit),
                    ]
                )

        self.assertEqual(result, 3)
        self.assertIn("reasons=evidence-error", output.getvalue())
        self.assertTrue(path.exists())

    def test_eligible_removes_worktree_preserves_branch_and_reconciles(self):
        path = self.fx.add_worktree("eligible", with_commit=True)
        self.fx.merge_and_push("eligible")
        self.fx.jobs.write_text(
            f"2026-07-14T00:00:00Z\topen\t{path}\t{path}\teligible\t"
            "attempt_schema_version=2,attempt_id=att-cleanup-current,"
            "dispatch_depth=1,transport=headless,execution_surface=registered-headless,"
            "registered_worker=1,fallback_hop=same-harness-headless,"
            "capability=autopilot-code,harness=codex\n"
            f"2026-07-14T00:00:01Z\topen\t{path}\t{path}\teligible-legacy\t"
            "capability=autopilot-code,harness=codex,depth=1\n",
            encoding="utf-8",
        )
        checked = self.fx.cleanup(path)
        self.assertEqual(checked.returncode, 0, checked.stdout + checked.stderr)
        self.assertIn("status=eligible", checked.stdout)
        applied = self.fx.cleanup(path, apply=True)
        self.assertEqual(applied.returncode, 0, applied.stdout + applied.stderr)
        self.assertIn("status=removed", applied.stdout)
        self.assertFalse(path.exists())
        branch = run(
            ["git", "-C", str(self.fx.repo), "show-ref", "--verify", "refs/heads/eligible"],
            check=False,
        )
        self.assertEqual(branch.returncode, 0)
        registry = self.fx.jobs.read_text(encoding="utf-8")
        current = next(line for line in registry.splitlines() if "att-cleanup-current" in line)
        legacy = next(line for line in registry.splitlines() if "eligible-legacy" in line)
        self.assertIn("\tdone\t", current)
        self.assertIn("note=cleanup-merged", current)
        self.assertIn("\topen\t", legacy)
        self.assertNotIn("note=cleanup-merged", legacy)
        self.assertIn('"artifact_harvest_required": false', self.fx.audit.read_text())

    def test_dirty_is_blocked(self):
        path = self.fx.add_worktree("dirty")
        (path / "untracked.txt").write_text("dirty\n", encoding="utf-8")
        result = self.fx.cleanup(path)
        self.assertEqual(result.returncode, 3)
        self.assertIn("dirty", result.stdout)
        self.assertTrue(path.exists())

    def ignore(self, *patterns):
        """Ignore through the shared info/exclude: no tracked file, no dirt."""
        exclude = self.fx.repo / ".git" / "info" / "exclude"
        exclude.parent.mkdir(exist_ok=True)
        with exclude.open("a", encoding="utf-8") as handle:
            handle.write("\n".join(patterns) + "\n")

    def test_ignored_result_blocks_cleanup_and_reports_it(self):
        self.ignore("out/", "*.ckpt")
        path = self.fx.add_worktree("ignored-result")
        (path / "out").mkdir()
        (path / "out" / "model.bin").write_bytes(b"m" * 3000)
        (path / "out" / "log.txt").write_bytes(b"l" * 10)
        (path / "weights.ckpt").write_bytes(b"w" * 500)
        status = run(["git", "-C", str(path), "status", "--porcelain=v1"]).stdout
        self.assertEqual(status, "", "the fixture must look clean to a plain status")
        for apply in (False, True):
            result = self.fx.cleanup(path, apply=apply)
            self.assertEqual(result.returncode, 3, result.stdout + result.stderr)
            self.assertIn("status=blocked", result.stdout)
            self.assertIn("reasons=ignored-files", result.stdout)
            self.assertIn("artifact_harvest_required=1", result.stdout)
            self.assertIn("ignored_files=3\n", result.stdout)
            self.assertIn("ignored_bytes=3510\n", result.stdout)
            # largest first; a wholly ignored folder is one entry
            self.assertLess(result.stdout.index("ignored_path=3010 out/"),
                            result.stdout.index("ignored_path=500 weights.ckpt"))
            self.assertTrue((path / "out" / "model.bin").is_file())
            self.assertTrue((path / "weights.ckpt").is_file())
        self.assertFalse(self.fx.audit.exists())

    def test_moving_the_ignored_result_away_reopens_the_normal_path(self):
        self.ignore("out/")
        path = self.fx.add_worktree("ignored-moved")
        (path / "out").mkdir()
        (path / "out" / "model.bin").write_bytes(b"m")
        self.assertIn("ignored-files", self.fx.cleanup(path).stdout)
        shutil.move(str(path / "out"), str(self.fx.root / "harvested"))
        result = self.fx.cleanup(path, apply=True)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("status=removed", result.stdout)
        self.assertIn("artifact_harvest_required=0", result.stdout)
        self.assertFalse(path.exists())

    def test_only_rebuildable_caches_are_removed_with_the_worktree(self):
        self.ignore("__pycache__/", "*.pyc", ".pytest_cache/", ".mypy_cache/", ".ruff_cache/")
        path = self.fx.add_worktree("cache-only")
        for rel in ("pkg/__pycache__/m.cpython-312.pyc", ".pytest_cache/v/cache/x", ".mypy_cache/3.12/m.json",
                    ".ruff_cache/0.1/z", "loose.pyc"):
            (path / rel).parent.mkdir(parents=True, exist_ok=True)
            (path / rel).write_bytes(b"c")
        for tool in (".pytest_cache", ".mypy_cache", ".ruff_cache"):
            (path / tool / "CACHEDIR.TAG").write_text(CACHE_TAG)
        checked = self.fx.cleanup(path)
        self.assertEqual(checked.returncode, 0, checked.stdout + checked.stderr)
        self.assertIn("status=eligible", checked.stdout)
        self.assertIn("artifact_harvest_required=0", checked.stdout)
        applied = self.fx.cleanup(path, apply=True)
        self.assertEqual(applied.returncode, 0, applied.stdout + applied.stderr)
        self.assertFalse(path.exists())

    def make_tool_cache(self, path, name, *, tag=True, inner=("v/data",)):
        """What pytest, mypy and ruff leave: a folder with its own `.gitignore`
        of `*` (so git lists the contents), CACHEDIR.TAG and some entries."""
        (path / name).mkdir()
        (path / name / ".gitignore").write_text("*\n")
        if tag:
            (path / name / "CACHEDIR.TAG").write_text(CACHE_TAG)
        for rel in inner:
            (path / name / rel).parent.mkdir(parents=True, exist_ok=True)
            (path / name / rel).write_bytes(b"c")

    def test_tool_caches_with_their_own_gitignore_and_tag_do_not_block(self):
        # No ignore pattern of ours: git lists the entries inside each folder.
        path = self.fx.add_worktree("tool-caches")
        for name in (".pytest_cache", ".mypy_cache", ".ruff_cache"):
            self.make_tool_cache(path, name)
        status = run(["git", "-C", str(path), "status", "--porcelain=v1", "-z", "--untracked-files=all",
                      "--ignored=matching"]).stdout
        self.assertIn("!! .pytest_cache/CACHEDIR.TAG\0", status)
        self.assertNotIn("!! .pytest_cache/\0", status)
        result = self.fx.cleanup(path)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertNotIn("ignored-files", result.stdout)
        self.assertEqual(self.fx.cleanup(path, apply=True).returncode, 0)
        self.assertFalse(path.exists())

    def test_tool_cache_names_without_the_tag_still_block(self):
        for name in (".pytest_cache", ".mypy_cache", ".ruff_cache"):
            with self.subTest(name=name, pattern=False):
                path = self.fx.add_worktree("untagged" + name.strip("."))
                self.make_tool_cache(path, name, tag=False)
                result = self.fx.cleanup(path)
                self.assertEqual(result.returncode, 3, result.stdout)
                self.assertIn("ignored-files", result.stdout)
            with self.subTest(name=name, pattern=True):
                self.ignore(name + "/")
                path = self.fx.add_worktree("untagged-p" + name.strip("."))
                (path / name).mkdir()
                (path / name / "model.ckpt").write_bytes(b"w")
                result = self.fx.cleanup(path)
                self.assertEqual(result.returncode, 3, result.stdout)
                self.assertIn(f"ignored_path=1 {name}/", result.stdout)

    def test_a_tag_must_be_a_plain_file_and_a_tag_elsewhere_does_not_count(self):
        path = self.fx.add_worktree("tag-link")
        self.make_tool_cache(path, ".mypy_cache", tag=False)
        (path / ".mypy_cache" / "CACHEDIR.TAG").symlink_to(path / "source.txt")
        self.assertIn("ignored-files", self.fx.cleanup(path).stdout)
        other = self.fx.add_worktree("tag-elsewhere")
        self.make_tool_cache(other, ".mypy_cache", tag=False)
        (other / "data").mkdir()
        (other / "data" / "CACHEDIR.TAG").write_text(CACHE_TAG)
        (other / "data" / ".gitignore").write_text("*\n")  # an ignored folder with a tag, not a cache name
        self.assertIn("ignored-files", self.fx.cleanup(other).stdout)

    def test_pycache_folder_is_a_cache_only_when_it_holds_just_pyc_files(self):
        self.ignore("__pycache__/", "**/__pycache__")
        cases = {
            "pyc-only": ({"__pycache__/m.cpython-312.pyc": b"c", "pkg/__pycache__/n.pyc": b"c"}, False),
            "result-inside": ({"__pycache__/model.ckpt": b"w"}, True),
            "pyc-and-result": ({"__pycache__/m.pyc": b"c", "__pycache__/model.ckpt": b"w"}, True),
            "nested-folder": ({"x/__pycache__/deep/model.ckpt": b"w"}, True),
            "nested-pyc-folder": ({"__pycache__/sub/m.pyc": b"c"}, True),
        }
        for name, (files, blocked) in cases.items():
            with self.subTest(case=name):
                path = self.fx.add_worktree("pyc-" + name)
                for rel, data in files.items():
                    (path / rel).parent.mkdir(parents=True, exist_ok=True)
                    (path / rel).write_bytes(data)
                result = self.fx.cleanup(path)
                self.assertEqual(result.returncode, 3 if blocked else 0, result.stdout)
                self.assertEqual("ignored-files" in result.stdout, blocked)

    def test_a_cut_off_pyc_write_counts_as_cache_only_inside_pycache(self):
        path = self.fx.add_worktree("torn")
        cache = path / "pkg" / "__pycache__"
        cache.mkdir(parents=True)
        (cache / "mod.cpython-312.pyc").write_bytes(b"x")
        (cache / "mod.cpython-312.pyc.133066049110832").write_bytes(b"x")
        self.assertTrue(CLEANUP.is_rebuildable_cache("pkg/__pycache__/", path))
        self.assertTrue(CLEANUP.is_rebuildable_cache(
            "pkg/__pycache__/mod.cpython-312.pyc.133066049110832", path))
        for name in ("mod.pyc.1330", "pkg/mod.pyc.1330", "pkg/__pycache__/mod.pyc.bak"):
            self.assertFalse(CLEANUP.is_rebuildable_cache(name, path), name)
        (cache / "notes.pyc.bak").write_bytes(b"x")
        self.assertFalse(CLEANUP.is_rebuildable_cache("pkg/__pycache__/", path))

    def test_pycache_with_a_nested_repository_or_a_pyc_link_is_not_a_cache(self):
        self.ignore("__pycache__/")
        path = self.fx.add_worktree("pyc-nested-repo")
        (path / "__pycache__").mkdir()
        run(["git", "init", "-q", str(path / "__pycache__" / "inner")])
        self.assertIn("ignored-files", self.fx.cleanup(path).stdout)
        other = self.fx.add_worktree("pyc-link")
        (other / "__pycache__").mkdir()
        (other / "__pycache__" / "m.pyc").symlink_to(self.fx.root)
        self.assertIn("ignored-files", self.fx.cleanup(other).stdout)

    def test_marked_tracked_files_count_as_dirty(self):
        for flag, code in (("--skip-worktree", "S"), ("--assume-unchanged", "h")):
            with self.subTest(flag=flag):
                path = self.fx.add_worktree("marked" + code, with_commit=True)
                self.fx.merge_and_push("marked" + code)
                clean = self.fx.cleanup(path)
                self.assertEqual(clean.returncode, 0, clean.stdout + clean.stderr)
                run(["git", "-C", str(path), "update-index", flag, "source.txt"])
                (path / "source.txt").write_text("edited and hidden\n")
                self.assertEqual(run(["git", "-C", str(path), "status", "--porcelain=v1"]).stdout, "")
                for apply in (False, True):
                    result = self.fx.cleanup(path, apply=apply)
                    self.assertEqual(result.returncode, 3, result.stdout + result.stderr)
                    self.assertIn("reasons=dirty\n", result.stdout)
                self.assertEqual((path / "source.txt").read_text(), "edited and hidden\n")

    def test_a_marked_file_that_is_absent_is_not_dirt(self):
        # Sparse checkouts mark what they leave out; nothing there can hold edits.
        path = self.fx.add_worktree("marked-absent", with_commit=True)
        self.fx.merge_and_push("marked-absent")
        run(["git", "-C", str(path), "update-index", "--skip-worktree", "source.txt"])
        (path / "source.txt").unlink()
        result = self.fx.cleanup(path)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_control_characters_in_an_ignored_name_do_not_split_the_output(self):
        self.ignore("*.ckpt")
        path = self.fx.add_worktree("odd-name")
        for name in ("a\nb.ckpt", "c\x1b[31md.ckpt"):
            (path / name).write_bytes(b"w")
        result = self.fx.cleanup(path)
        self.assertEqual(result.returncode, 3, result.stdout)
        self.assertIn("ignored_path=1 a\\nb.ckpt\n", result.stdout)
        self.assertIn("ignored_path=1 c\\x1b[31md.ckpt\n", result.stdout)
        self.assertNotIn("\x1b", result.stdout)
        self.assertEqual(CLEANUP.printable("plain ünï.txt \u2028\x7f"), "plain ünï.txt \\u2028\\x7f")

    def test_names_that_can_hold_results_are_not_treated_as_caches(self):
        self.ignore("build/", "dist/", "node_modules/", ".venv/", "*.ckpt")
        for name in ("build/a", "dist/a", "node_modules/a/b", ".venv/bin/python", "data/__pycache__/m.ckpt",
                     "pkg/not-pyc.pyc.bak.ckpt"):
            with self.subTest(entry=name):
                path = self.fx.add_worktree("keep-" + str(abs(hash(name)) % 10**8))
                (path / name).parent.mkdir(parents=True, exist_ok=True)
                (path / name).write_bytes(b"x")
                result = self.fx.cleanup(path)
                self.assertEqual(result.returncode, 3, result.stdout)
                self.assertIn("ignored-files", result.stdout)

    def test_cache_beside_a_result_still_blocks_and_lists_only_the_result(self):
        self.ignore("out/", "__pycache__/")
        path = self.fx.add_worktree("cache-and-result")
        (path / "__pycache__").mkdir()
        (path / "__pycache__" / "m.pyc").write_bytes(b"c" * 9999)
        (path / "out").mkdir()
        (path / "out" / "r").write_bytes(b"r" * 7)
        result = self.fx.cleanup(path)
        self.assertEqual(result.returncode, 3)
        self.assertIn("ignored_files=1\n", result.stdout)
        self.assertIn("ignored_path=7 out/", result.stdout)
        self.assertNotIn("__pycache__", result.stdout)

    def test_dirt_and_ignored_results_are_both_reported(self):
        self.ignore("out/")
        path = self.fx.add_worktree("dirty-and-ignored")
        (path / "out").mkdir()
        (path / "out" / "r").write_bytes(b"r")
        (path / "untracked.txt").write_text("x\n", encoding="utf-8")
        result = self.fx.cleanup(path)
        self.assertIn("reasons=dirty,ignored-files", result.stdout)

    def test_many_ignored_files_count_as_one_folder_and_measure_with_a_bound(self):
        self.ignore("out/")
        path = self.fx.add_worktree("many-ignored")
        (path / "out").mkdir()
        for i in range(3000):
            (path / "out" / f"f{i}").write_bytes(b"x")
        status = run(["git", "-C", str(path), "status", "--porcelain=v1", "-z", "--untracked-files=all",
                      "--ignored=matching"]).stdout
        self.assertEqual(status, "!! out/\0")
        result = self.fx.cleanup(path)
        self.assertIn("ignored_files=3000\n", result.stdout)
        self.assertIn("ignored_bytes=3000\n", result.stdout)
        with mock.patch.object(CLEANUP, "MEASURE_FILE_LIMIT", 10):
            verdict = CLEANUP.evaluate(path, self.fx.jobs, None)
        self.assertIn("ignored-files", verdict.reasons)
        self.assertEqual((verdict.ignored_files, verdict.ignored_truncated), (10, True))
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            CLEANUP.emit(verdict, "blocked")
        self.assertIn("ignored_files=10+\n", output.getvalue())

    def test_ignored_result_made_after_the_check_blocks_the_final_recheck(self):
        self.ignore("out/")
        path = self.fx.add_worktree("ignored-late")
        context = CLEANUP.CleanupPass(path, self.fx.jobs)
        verdict = CLEANUP.evaluate(path, self.fx.jobs, None, context=context)
        self.assertTrue(verdict.eligible, verdict.reasons)
        (path / "out").mkdir()
        (path / "out" / "r").write_bytes(b"r")
        checked = context.before_remove(path, self.fx.jobs, None, "remote", verdict)
        self.assertFalse(checked.eligible)
        self.assertIn("ignored-files", checked.reasons)

    def test_ignored_cache_only_worktree_like_hearting_own_is_cleaned(self):
        # Hearting's own working copies hold nothing ignored but __pycache__.
        (self.fx.repo / ".gitignore").write_text("__pycache__/\n", encoding="utf-8")
        run(["git", "-C", str(self.fx.repo), "add", ".gitignore"])
        run(["git", "-C", str(self.fx.repo), "commit", "-qm", "ignore"])
        run(["git", "-C", str(self.fx.repo), "push", "-q", "origin", "main"])
        path = self.fx.add_worktree("hearting-like", with_commit=True)
        self.fx.merge_and_push("hearting-like")
        for i in range(150):
            (path / f"pkg{i}" / "__pycache__").mkdir(parents=True)
            (path / f"pkg{i}" / "__pycache__" / "m.cpython-312.pyc").write_bytes(b"c")
        applied = self.fx.cleanup(path, apply=True)
        self.assertEqual(applied.returncode, 0, applied.stdout + applied.stderr)
        self.assertIn("status=removed", applied.stdout)
        self.assertFalse(path.exists())

    def test_worktree_owner_known_only_for_self_or_the_shared_git_owner(self):
        path = self.fx.add_worktree("owner-cases")
        common = CLEANUP.common_git_dir(path)
        mine = os.geteuid()
        self.assertTrue(CLEANUP.owner_is_known(path, common))  # own checkout

        class Common:
            def __init__(self, uid):
                self.uid = uid

            def stat(self):
                return types.SimpleNamespace(st_uid=self.uid)

        # A mount that shows every file under one foreign uid: the checkout and
        # the shared git directory agree, and this user can write the latter.
        with mock.patch.object(CLEANUP.os, "geteuid", return_value=mine + 1):
            self.assertTrue(CLEANUP.owner_is_known(path, common))
            verdict = CLEANUP.evaluate(path, self.fx.jobs, None)
            self.assertNotIn("worktree-owner-unknown", verdict.reasons)
            # Same owner as the git directory, but this user cannot write it.
            with mock.patch.object(CLEANUP.os, "access", return_value=False):
                self.assertFalse(CLEANUP.owner_is_known(path, common))
                verdict = CLEANUP.evaluate(path, self.fx.jobs, None)
                self.assertIn("worktree-owner-unknown", verdict.reasons)
            # Someone else's checkout: owner differs from the git directory's.
            self.assertFalse(CLEANUP.owner_is_known(path, Common(mine + 5)))
            # An unreadable git directory proves nothing.
            self.assertFalse(CLEANUP.owner_is_known(path, self.fx.root / "missing"))
        # Root can write anywhere, so the second form proves nothing for root.
        if mine != 0:
            with mock.patch.object(CLEANUP.os, "geteuid", return_value=0):
                self.assertFalse(CLEANUP.owner_is_known(path, common))
                verdict = CLEANUP.evaluate(path, self.fx.jobs, None)
                self.assertIn("worktree-owner-unknown", verdict.reasons)

    def test_unmerged_is_blocked(self):
        path = self.fx.add_worktree("unmerged", with_commit=True)
        result = self.fx.cleanup(path)
        self.assertEqual(result.returncode, 3)
        self.assertIn("unmerged", result.stdout)

    def test_commit_after_remote_merge_is_still_unmerged(self):
        path = self.fx.add_worktree("post-merge-commit", with_commit=True)
        self.fx.merge_and_push("post-merge-commit")
        (path / "after-merge.txt").write_text("not pushed\n", encoding="utf-8")
        run(["git", "-C", str(path), "add", "after-merge.txt"])
        run(["git", "-C", str(path), "commit", "-qm", "commit after remote merge"])

        result = self.fx.cleanup(path)

        self.assertEqual(result.returncode, 3)
        self.assertIn("unmerged", result.stdout)

    def test_locked_is_blocked(self):
        path = self.fx.add_worktree("locked")
        run(["git", "-C", str(self.fx.repo), "worktree", "lock", str(path)])
        result = self.fx.cleanup(path)
        self.assertEqual(result.returncode, 3)
        self.assertIn("locked", result.stdout)

    def test_active_process_is_blocked(self):
        path = self.fx.add_worktree("active")
        proc = subprocess.Popen(["sh", "-c", "while :; do sleep 1; done"], cwd=path)
        try:
            time.sleep(0.1)
            result = self.fx.cleanup(path)
            self.assertEqual(result.returncode, 3)
            self.assertIn("active-process", result.stdout)
        finally:
            proc.terminate()
            proc.wait(timeout=5)

    def test_integration_not_pushed_is_blocked(self):
        path = self.fx.add_worktree("push-pending")
        run(["git", "-C", str(self.fx.repo), "commit", "--allow-empty", "-qm", "local main"])
        result = self.fx.cleanup(path)
        self.assertEqual(result.returncode, 3)
        self.assertIn("integration-not-pushed", result.stdout)

    def test_explicit_local_integration_ref_still_requires_upstream(self):
        path = self.fx.add_worktree("no-upstream")
        run(["git", "-C", str(self.fx.repo), "branch", "--unset-upstream", "main"])
        result = self.fx.cleanup(path, integration_ref="main")
        self.assertEqual(result.returncode, 3)
        self.assertIn("no-upstream-configured", result.stdout)

    def test_default_remote_does_not_require_local_upstream_configuration(self):
        path = self.fx.add_worktree("default-no-upstream")
        run(["git", "-C", str(self.fx.repo), "branch", "--unset-upstream", "main"])
        result = self.fx.cleanup(path)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("status=eligible", result.stdout)

    def test_git_operation_is_still_blocked(self):
        path = self.fx.add_worktree("in-progress-operation")
        for operation in ("merge", "rebase", "cherry-pick"):
            with self.subTest(operation=operation):
                with mock.patch.object(CLEANUP, "git_operation", return_value=operation):
                    verdict = CLEANUP.evaluate(path, self.fx.jobs, None)
                self.assertFalse(verdict.eligible)
                self.assertIn(f"git-operation-{operation}", verdict.reasons)

    def test_jobs_must_be_absolute_is_a_usage_error_not_a_traceback(self):
        path = self.fx.add_worktree("relative-jobs")
        result = run([str(SCRIPT), "--check", "--worktree", str(path), "--jobs", "4"],
                     cwd=self.fx.root, check=False)
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertNotIn("Traceback", result.stderr)
        self.assertEqual(len([line for line in result.stderr.splitlines() if "error:" in line]), 1)
        self.assertIn("--jobs: jobs-must-be-absolute (4)", result.stderr.splitlines()[-1])
        self.assertTrue(path.is_dir())
        helped = run([str(SCRIPT), "--help"], check=False)
        self.assertIn("jobs.log", " ".join(helped.stdout.split()))

    def test_unavailable_process_scan_is_still_blocked(self):
        path = self.fx.add_worktree("no-process-scan")
        with mock.patch.object(CLEANUP, "process_cwds", return_value=("unavailable", [], 0)):
            verdict = CLEANUP.evaluate(path, self.fx.jobs, None)
        self.assertFalse(verdict.eligible)
        self.assertIn("process-scan-unavailable", verdict.reasons)

    def test_all_adapters_accept_fresh_remote_merge_with_stale_tracking_ref(self):
        entrypoints = (
            ROOT / "adapters" / "claude" / "bin" / "worktree-cleanup.sh",
            ROOT / "adapters" / "codex" / "bin" / "preflight.sh",
            ROOT / "adapters" / "opencode" / "bin" / "preflight.sh",
        )
        signatures = []
        path = self.fx.add_worktree("adapter-positive", with_commit=True)
        self.fx.merge_and_push_from_clone("adapter-positive")
        local_main = run(
            ["git", "-C", str(self.fx.repo), "rev-parse", "refs/remotes/origin/main"]
        ).stdout.strip()
        remote_main = run(
            ["git", "--git-dir", str(self.fx.remote), "rev-parse", "refs/heads/main"]
        ).stdout.strip()
        self.assertNotEqual(local_main, remote_main)
        run(["git", "-C", str(self.fx.repo), "checkout", "-qb", "operator-work"])

        for entrypoint in entrypoints:
            with self.subTest(entrypoint=entrypoint):
                run(["git", "-C", str(self.fx.repo), "update-ref", "refs/remotes/origin/main", local_main])
                result = self.fx.cleanup_via(entrypoint, path)

                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIn("status=eligible", result.stdout)
                fields = dict(
                    line.split("=", 1)
                    for line in result.stdout.splitlines()
                    if "=" in line
                )
                signatures.append(
                    (result.returncode,)
                    + tuple(fields.get(key) for key in (
                        "status", "reasons", "head", "integration_ref",
                        "integration_commit", "repository_mode",
                    ))
                )
        self.assertEqual(len(set(signatures)), 1)

    def test_all_adapters_share_unmerged_and_local_ahead_denials(self):
        entrypoints = (
            ROOT / "adapters" / "claude" / "bin" / "worktree-cleanup.sh",
            ROOT / "adapters" / "codex" / "bin" / "preflight.sh",
            ROOT / "adapters" / "opencode" / "bin" / "preflight.sh",
        )
        for entrypoint in entrypoints:
            for case in ("unmerged", "local-ahead"):
                with self.subTest(entrypoint=entrypoint, case=case):
                    fx = CleanupFixture()
                    try:
                        path = fx.add_worktree(f"adapter-{case}", with_commit=case == "unmerged")
                        if case == "local-ahead":
                            run(["git", "-C", str(fx.repo), "commit", "--allow-empty", "-qm", "local main"])
                        result = fx.cleanup_via(entrypoint, path)
                        self.assertEqual(result.returncode, 3, result.stdout + result.stderr)
                        expected = "unmerged" if case == "unmerged" else "integration-not-pushed"
                        self.assertIn(expected, result.stdout)
                    finally:
                        fx.close()

    def test_all_adapters_block_when_fetch_fails_despite_cached_inclusion(self):
        entrypoints = (
            ROOT / "adapters" / "claude" / "bin" / "worktree-cleanup.sh",
            ROOT / "adapters" / "codex" / "bin" / "preflight.sh",
            ROOT / "adapters" / "opencode" / "bin" / "preflight.sh",
        )
        for entrypoint in entrypoints:
            with self.subTest(entrypoint=entrypoint):
                fx = CleanupFixture()
                try:
                    path = fx.add_worktree("adapter-fetch-failure", with_commit=True)
                    fx.merge_and_push("adapter-fetch-failure")
                    run(["git", "-C", str(fx.repo), "fetch", "-q", "origin", "main"])
                    result = fx.cleanup_via(entrypoint, path, fx.fail_git_fetch())
                    self.assertEqual(result.returncode, 3, result.stdout + result.stderr)
                    self.assertIn("reasons=evidence-error", result.stdout)
                    self.assertIn("injected fetch failure", result.stdout + result.stderr)
                    self.assertTrue(path.exists())
                finally:
                    fx.close()

    def test_explicit_local_only_skips_only_push_sync_gate(self):
        path = self.fx.add_worktree("local-only")
        run(["git", "-C", str(self.fx.repo), "branch", "--unset-upstream", "main"])
        result = run(
            [
                str(SCRIPT), "--check", "--worktree", str(path),
                "--integration-ref", "main", "--repository-mode", "local-only",
                "--jobs", str(self.fx.jobs), "--audit", str(self.fx.audit),
            ],
            cwd=self.fx.root,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("repository_mode=local-only", result.stdout)
        self.assertIn("integration_upstream=local-only", result.stdout)

    def test_primary_is_blocked(self):
        result = self.fx.cleanup(self.fx.repo)
        self.assertEqual(result.returncode, 3)
        self.assertIn("primary-worktree", result.stdout)

    def test_all_eligible_only_considers_job_registry_worktrees(self):
        registered = self.fx.add_worktree("registered")
        unrelated = self.fx.add_worktree("unrelated")
        self.fx.jobs.write_text(
            f"2026-07-14T00:00:00Z\tdone\t{self.fx.repo}\t{registered}\t"
            "registered\tattempt_schema_version=2,attempt_id=att-cleanup-all,"
            "dispatch_depth=1,transport=headless,"
            "execution_surface=registered-headless,registered_worker=1,"
            "fallback_hop=same-harness-headless,"
            "capability=autopilot-code,harness=codex\n",
            encoding="utf-8",
        )
        result = self.fx.cleanup_all(apply=True)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertFalse(registered.exists())
        self.assertTrue(unrelated.exists())

    def test_all_eligible_legacy_row_cannot_authorize_removal(self):
        registered = self.fx.add_worktree("legacy-only")
        self.fx.jobs.write_text(
            f"2026-07-14T00:00:00Z\tdone\t{self.fx.repo}\t{registered}\t"
            "legacy-only\tcapability=autopilot-code,harness=codex,depth=1\n",
            encoding="utf-8",
        )
        result = self.fx.cleanup_all(apply=True)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("status=no-candidates", result.stdout)
        self.assertTrue(registered.exists())

    def test_recycled_pid_row_is_stale_not_active(self):
        # pid 1 is always live but its /proc starttime can never equal the recorded
        # pid_start=1 — a bare-pid probe would call this row active; identity must not.
        path = self.fx.add_worktree("recycled", with_commit=True)
        self.fx.merge_and_push("recycled")
        self.fx.jobs.write_text(
            f"2026-07-14T00:00:00Z\topen\t{path}\t{path}\trecycled\t"
            "capability=autopilot-code,harness=codex,depth=1,pid=1,pid_start=1\n",
            encoding="utf-8",
        )
        result = self.fx.cleanup(path)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("status=eligible", result.stdout)
        self.assertIn("stale_registry_rows=1", result.stdout)

    def test_matching_pid_identity_row_is_active(self):
        path = self.fx.add_worktree("identity", with_commit=True)
        self.fx.merge_and_push("identity")
        proc = subprocess.Popen(["sleep", "60"], cwd=self.fx.root)
        try:
            with open(f"/proc/{proc.pid}/stat") as f:
                data = f.read()
            start = data[data.rindex(")") + 1:].split()[19]
            self.fx.jobs.write_text(
                f"2026-07-14T00:00:00Z\topen\t{path}\t{path}\tidentity\t"
                f"capability=autopilot-code,harness=codex,depth=1,"
                f"pid={proc.pid},pid_start={start}\n",
                encoding="utf-8",
            )
            result = self.fx.cleanup(path)
            self.assertEqual(result.returncode, 3)
            self.assertIn("active-process", result.stdout)
        finally:
            proc.terminate()
            proc.wait(timeout=5)

    def test_all_eligible_current_axes_without_attempt_cannot_authorize_removal(self):
        registered = self.fx.add_worktree("attemptless")
        self.fx.jobs.write_text(
            f"2026-07-14T00:00:00Z\tdone\t{self.fx.repo}\t{registered}\t"
            "attemptless\tattempt_schema_version=2,dispatch_depth=1,"
            "transport=headless,execution_surface=registered-headless,"
            "registered_worker=1,fallback_hop=same-harness-headless\n",
            encoding="utf-8",
        )
        result = self.fx.cleanup_all(apply=True)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("status=no-candidates", result.stdout)
        self.assertTrue(registered.exists())


class BatchCleanupTests(unittest.TestCase):
    def setUp(self):
        self.fx = CleanupFixture()
        self.addCleanup(self.fx.close)

    def register(self, paths):
        self.fx.jobs.write_text("".join(
            f"now\tdone\t{self.fx.repo}\t{p}\t{p.name}\t"
            f"attempt_schema_version=2,attempt_id=att-{p.name},dispatch_depth=1,"
            "transport=headless,execution_surface=registered-headless,registered_worker=1,"
            "fallback_hop=same-harness-headless,capability=autopilot-code,harness=codex\n"
            for p in paths))

    def apply(self, *, check=False):
        argv = [str(SCRIPT), "--check" if check else "--apply", "--all-eligible",
                "--repo", str(self.fx.repo), "--jobs", str(self.fx.jobs), "--audit", str(self.fx.audit)]
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            result = CLEANUP.main(argv)
        return result, output.getvalue()

    def test_three_removals_share_stable_census_fetch_registry_and_keep_branches(self):
        paths = [self.fx.add_worktree(f"batch-{i}") for i in range(3)]
        unrelated = self.fx.add_worktree("unregistered-keep")
        self.register(paths)
        import dispatch_registry_cache as registry
        registry.clear_cache()
        registry.reset_metrics()
        with mock.patch.object(CLEANUP, "worktree_entries", wraps=CLEANUP.worktree_entries) as census, \
                mock.patch.object(CLEANUP, "fetch_remote_commit", wraps=CLEANUP.fetch_remote_commit) as fetch, \
                mock.patch.object(CLEANUP, "process_snapshot", wraps=CLEANUP.process_snapshot) as proc, \
                mock.patch.object(CLEANUP, "run", wraps=CLEANUP.run) as commands:
            code, output = self.apply()
        self.assertEqual(code, 0, output)
        self.assertEqual((census.call_count, fetch.call_count, proc.call_count), (1, 1, 4))
        self.assertEqual(registry.metrics_snapshot()["content_reads"], 1)
        self.assertEqual(sum("merge-base" in c.args[0] for c in commands.call_args_list), 1)
        self.assertEqual(sum("rev-list" in c.args[0] for c in commands.call_args_list), 1)
        self.assertEqual(output.count("status=removed"), 3)
        self.assertEqual(len(self.fx.audit.read_text().splitlines()), 3)
        self.assertTrue(unrelated.exists())
        for path in paths:
            self.assertFalse(path.exists())
            run(["git", "-C", str(self.fx.repo), "show-ref", "--verify", f"refs/heads/{path.name}"])
        print("cleanup-batch-counts=" + json.dumps({"K": 3, "census": 1, "fetch": 1,
              "registry_content_reads": 1, "stable_proc": 1, "mutable_proc_rechecks": 3,
              "private_worktrees_removed": 3, "branches_removed": 0}))

    def test_a_folder_this_host_cannot_see_keeps_its_registration(self):
        # Another server made it under its own path to the same drive.
        here, elsewhere = self.fx.add_worktree("batch-here"), self.fx.add_worktree("another-servers")
        away = self.fx.root / "seen-only-there"
        elsewhere.rename(away)
        self.register([here])
        code, output = self.apply()
        self.assertEqual(code, 0, output)
        self.assertFalse(here.exists())
        away.rename(elsewhere)
        run(["git", "-C", str(elsewhere), "status"])

    def test_mid_pass_mutable_changes_preserve_target(self):
        for change in ("dirty", "untracked", "head", "branch", "index-lock", "operation",
                       "registry", "paused", "retained", "tracking", "local-ref", "remote-url", "new-cwd", "unknown-proc"):
            with self.subTest(change=change):
                path = self.fx.add_worktree("mutable-" + change)
                self.register([path])
                owned = []
                original = CLEANUP.CleanupPass.before_remove
                gitdir = Path(run(["git", "-C", str(path), "rev-parse", "--absolute-git-dir"]).stdout.strip())

                def mutate(context, target, *args):
                    if change == "dirty":
                        (path / "source.txt").write_text("changed\n")
                    elif change == "untracked":
                        (path / "new.txt").write_text("new\n")
                    elif change == "head":
                        run(["git", "-C", str(path), "commit", "--allow-empty", "-qm", "new head"])
                    elif change == "branch":
                        run(["git", "-C", str(path), "checkout", "-qb", "changed-branch"])
                    elif change == "index-lock":
                        (gitdir / "index.lock").write_text("preserve\n")
                    elif change == "operation":
                        (gitdir / "MERGE_HEAD").write_text(run(["git", "-C", str(path), "rev-parse", "HEAD"]).stdout)
                    elif change == "registry":
                        with self.fx.jobs.open("a") as stream:
                            stream.write(f"now\topen\t{path}\t{path}\tnew\tpid={os.getpid()}\n")
                    elif change == "paused":
                        with self.fx.jobs.open("a") as stream:
                            stream.write(f"now\tdone\t{path}\t{path}\tpaused\tnote=dead-worker-blocked,failure_class=blocked\n")
                    elif change == "retained":
                        import dispatch_owner_input as owner_input
                        state = owner_input._path(self.fx.jobs, "att-" + path.name)
                        state.parent.mkdir(parents=True, exist_ok=True)
                        state.write_text(json.dumps({"schema_version": 1, "attempt_id": "att-" + path.name,
                                                    "requests": [{"state": "retained"}]}))
                    elif change == "tracking":
                        run(["git", "-C", str(self.fx.repo), "update-ref", "-d", "refs/remotes/origin/main"])
                    elif change == "local-ref":
                        run(["git", "-C", str(self.fx.repo), "commit", "--allow-empty", "-qm", "unpushed"])
                    elif change == "remote-url":
                        run(["git", "-C", str(self.fx.repo), "remote", "set-url", "origin", str(self.fx.root / "unknown-remote")])
                    elif change == "new-cwd":
                        owned.append(subprocess.Popen(["sleep", "30"], cwd=path))
                    if change == "unknown-proc":
                        with mock.patch.object(CLEANUP, "process_cwds", return_value=("procfs-unknown", [], 0)):
                            return original(context, target, *args)
                    return original(context, target, *args)

                try:
                    with mock.patch.object(CLEANUP.CleanupPass, "before_remove", mutate):
                        code, output = self.apply()
                    self.assertEqual(code, 3, output)
                    self.assertTrue(path.exists(), output)
                    self.assertNotIn("status=removed", output)
                    self.assertFalse(self.fx.audit.exists())
                finally:
                    for child in owned:
                        child.terminate()
                        child.wait(timeout=5)
                # Each subtest owns a new independent fixture, including refs.
                self.fx.close()
                self.fx = CleanupFixture()
                self.addCleanup(self.fx.close)

    def test_changes_during_final_evaluation_keep_worktree_and_branches(self):
        for change in ("status-head", "head", "branch", "local-integration", "tracking",
                       "registration", "backlink", "registry", "remote-url", "unknown-head"):
            with self.subTest(change=change):
                path = self.fx.add_worktree("final-" + change)
                self.register([path])
                gitdir = Path(run(["git", "-C", str(path), "rev-parse", "--absolute-git-dir"]).stdout.strip())
                original_before = CLEANUP.CleanupPass.before_remove
                original_run = CLEANUP.run
                original_proc = CLEANUP.process_cwds
                in_final, changed = [], []
                def mutate():
                    if changed:
                        return
                    changed.append(change)
                    if change in ("status-head", "head"):
                        run(["git", "-C", str(path), "commit", "--allow-empty", "-qm", "unmerged during final evaluate"])
                    elif change == "branch":
                        run(["git", "-C", str(path), "switch", "-qc", "switched-during-final"])
                    elif change == "local-integration":
                        run(["git", "-C", str(self.fx.repo), "commit", "--allow-empty", "-qm", "new unpushed integration"])
                    elif change == "tracking":
                        run(["git", "-C", str(self.fx.repo), "update-ref", "-d", "refs/remotes/origin/main"])
                    elif change == "registration":
                        replacement = path / ".replacement"
                        replacement.write_bytes((path / ".git").read_bytes())
                        replacement.replace(path / ".git")
                    elif change == "backlink":
                        (gitdir / "gitdir").write_text(str(path / "other") + "\n")
                    elif change == "registry":
                        with self.fx.jobs.open("a") as stream:
                            stream.write(f"now\topen\t{path}\t{path}\tnew\tpid={os.getpid()}\n")
                    elif change == "remote-url":
                        run(["git", "-C", str(self.fx.repo), "remote", "set-url", "origin", str(self.fx.root / "other")])
                def final(context, *args):
                    in_final.append(True)
                    try:
                        return original_before(context, *args)
                    finally:
                        in_final.pop()
                def command(argv, **kwargs):
                    if in_final and change == "status-head" and "status" in argv:
                        mutate()
                    if changed and change == "unknown-head" and "HEAD^{commit}" in argv and str(path) in argv:
                        raise RuntimeError("fixture final HEAD unreadable")
                    return original_run(argv, **kwargs)
                def processes(target, **kwargs):
                    result = original_proc(target, **kwargs)
                    if in_final and not kwargs and change != "status-head":
                        mutate()
                    return result
                with mock.patch.object(CLEANUP.CleanupPass, "before_remove", final), \
                        mock.patch.object(CLEANUP, "run", side_effect=command), \
                        mock.patch.object(CLEANUP, "process_cwds", side_effect=processes):
                    code, output = self.apply()
                self.assertEqual(code, 3, output)
                self.assertEqual(changed, [change])
                self.assertTrue(path.exists(), output)
                self.assertNotIn("status=removed", output)
                self.assertFalse(self.fx.audit.exists(), "a kept target must not receive a removal audit")
                run(["git", "-C", str(self.fx.repo), "show-ref", "--verify", "refs/heads/" + path.name])
                if change == "branch":
                    run(["git", "-C", str(self.fx.repo), "show-ref", "--verify", "refs/heads/switched-during-final"])
                if change in ("status-head", "head"):
                    head = run(["git", "-C", str(path), "rev-parse", "HEAD"]).stdout.strip()
                    self.assertEqual(run(["git", "-C", str(self.fx.repo), "merge-base", "--is-ancestor",
                                          head, "origin/main"], check=False).returncode, 1)
                    self.assertIn("head=" + head, output)
                print(f"cleanup-final-evaluate change={change} removed=false branch-retained=true audit=none")
                self.fx.close()
                self.fx = CleanupFixture()
                self.addCleanup(self.fx.close)

    def test_pass_interrupt_after_first_remove_audits_it_alone(self):
        paths = [self.fx.add_worktree(f"interrupt-{i}") for i in range(3)]
        self.register(paths)
        original = CLEANUP.CleanupPass.before_remove
        calls = []
        def interrupt(context, target, *args):
            calls.append(target)
            if len(calls) == 2:
                raise KeyboardInterrupt("fixture pass cancelled")
            return original(context, target, *args)
        with mock.patch.object(CLEANUP.CleanupPass, "before_remove", interrupt), \
                self.assertRaises(KeyboardInterrupt):
            self.apply()
        self.assertFalse(paths[0].exists())
        self.assertTrue(all(p.exists() for p in paths[1:]))
        self.assertEqual(len(self.fx.audit.read_text().splitlines()), 1)

    def test_observation_timeout_drains_detached_owned_child(self):
        pidfile = self.fx.root / "probe.pid"
        program = ("import subprocess,sys,time; "
                   "p=subprocess.Popen([sys.executable,'-c','import time;time.sleep(30)'],"
                   "start_new_session=True,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL); "
                   "open(sys.argv[1],'w').write(str(p.pid)); time.sleep(30)")
        with mock.patch.object(CLEANUP, "OBSERVATION_TIMEOUT", 0.1), self.assertRaisesRegex(RuntimeError, "timed out"):
            CLEANUP.run([sys.executable, "-c", program, str(pidfile)])
        self.assertFalse(Path("/proc", pidfile.read_text()).exists())

    def test_observation_cancel_drains_owned_child_and_restores_handler(self):
        pidfile = self.fx.root / "cancel.pid"
        program = ("import os,sys,signal,time; open(sys.argv[1],'w').write(str(os.getpid())); "
                   "time.sleep(.1); os.kill(os.getppid(),signal.SIGTERM); time.sleep(30)")
        before = signal.getsignal(signal.SIGTERM)
        # The immediate parent is the private observer. Its cancellation
        # becomes an unavailable result after exact descendant teardown.
        with self.assertRaisesRegex(RuntimeError, "observation unavailable"):
            CLEANUP.run([sys.executable, "-c", program, str(pidfile)])
        self.assertEqual(signal.getsignal(signal.SIGTERM), before)
        self.assertFalse(Path("/proc", pidfile.read_text()).exists())

    def test_observation_does_not_claim_callers_other_children(self):
        sibling = subprocess.Popen(["sleep", "30"], cwd=self.fx.root)
        try:
            CLEANUP.run([sys.executable, "-c", "pass"])
            self.assertIsNone(sibling.poll())
            self.assertEqual(os.readlink(f"/proc/{sibling.pid}/cwd"), str(self.fx.root))
        finally:
            sibling.terminate()
            sibling.wait(timeout=5)

    def test_unsettled_observation_stops_later_removals_and_retains_partial_audit(self):
        paths = [self.fx.add_worktree(f"unsettled-{i}") for i in range(3)]
        self.register(paths)
        original = CLEANUP.run
        def unknown(argv, **kwargs):
            if "status" in argv and str(paths[1]) in argv:
                raise CLEANUP.UnsettledObservation("fixture unreadable owned descendant")
            return original(argv, **kwargs)
        with mock.patch.object(CLEANUP, "run", side_effect=unknown):
            code, output = self.apply()
        self.assertEqual(code, 3, output)
        self.assertIn("observation-descendants-unresolved", output)
        self.assertFalse(paths[0].exists())
        self.assertTrue(all(p.exists() for p in paths[1:]))
        self.assertEqual(len(self.fx.audit.read_text().splitlines()), 1)

    def test_owner_input_unknown_or_unfinished_state_is_not_deletion_authority(self):
        import dispatch_owner_input as owner_input
        path = self.fx.add_worktree("input-guard")
        self.register([path])
        rows = CLEANUP.registry_rows(self.fx.jobs)
        state = owner_input._path(self.fx.jobs, "att-" + path.name)
        state.parent.mkdir(parents=True, exist_ok=True)
        for requests, protected in ((None, True), ([{}], True), ([{"state": "future-unknown"}], True),
                ([{"state": "accepted"}], True), ([{"state": "sending"}], True),
                ([{"state": "delivery-unknown"}], True), ([{"state": "retained"}], True),
                ([{"state": "turn-completed"}], False)):
            with self.subTest(requests=requests):
                state.write_text(json.dumps({"schema_version": 1, "attempt_id": "att-" + path.name,
                                             "requests": requests}))
                self.assertEqual(CLEANUP.registry_duty(self.fx.jobs, path, rows), protected)

    def test_proc_cwd_map_is_lexical_and_refused_cwd_is_counted_not_unknown(self):
        entry = self.fx.root / "123456"
        entry.mkdir()
        native_iterdir = Path.iterdir
        def entries(path):
            return iter([entry]) if path == Path("/proc") else native_iterdir(path)
        with mock.patch.object(Path, "iterdir", entries), \
                mock.patch.object(CLEANUP, "read_proc_start", return_value="100"), \
                mock.patch.object(CLEANUP.os, "readlink", return_value=str(self.fx.repo / "sub")), \
                mock.patch.object(CLEANUP, "normalize", side_effect=AssertionError("no NAS resolve")):
            kind, rows, unreadable = CLEANUP.process_snapshot()
            self.assertEqual((kind, rows[0][2], unreadable), ("procfs", self.fx.repo / "sub", 0))
        (entry / "status").write_text(self.status_text())
        with mock.patch.object(Path, "iterdir", entries), \
                mock.patch.object(CLEANUP, "read_proc_start", return_value="100"), \
                mock.patch.object(CLEANUP.os, "readlink", side_effect=PermissionError("refused")):
            self.assertEqual(CLEANUP.process_snapshot(), ("procfs", (), 1))

    @staticmethod
    def status_text(uid=None, gid=None):
        """A /proc/<pid>/status body; `uid`/`gid` are (real, effective, saved)."""
        uid = uid or (os.geteuid(),) * 3
        gid = gid or (os.getegid(),) * 3
        return ("Name:\tfixture\nUid:\t%d\t%d\t%d\t%d\nGid:\t%d\t%d\t%d\t%d\n"
                % (*uid, uid[1], *gid, gid[1]))

    def test_refused_cwd_is_counted_only_when_every_uid_and_gid_matches(self):
        entry = self.fx.root / "123458"
        entry.mkdir()
        native_iterdir = Path.iterdir
        def entries(path):
            return iter([entry]) if path == Path("/proc") else native_iterdir(path)
        me, group = os.geteuid(), os.getegid()
        cases = {
            "same": (None, None, ("procfs", 1)),
            "real-gid-differs": (None, (group + 1, group, group), ("procfs-unknown", 0)),
            "effective-gid-differs": (None, (group, group + 1, group), ("procfs-unknown", 0)),
            "saved-gid-differs": (None, (group, group, group + 1), ("procfs-unknown", 0)),
            "all-gids-differ": (None, (group + 1,) * 3, ("procfs-unknown", 0)),
            "real-uid-differs": ((me + 1, me, me), None, ("procfs-unknown", 0)),
            "saved-uid-differs": ((me, me, me + 1), None, ("procfs-unknown", 0)),
        }
        for name, (uid, gid, expected) in cases.items():
            with self.subTest(case=name):
                (entry / "status").write_text(self.status_text(uid, gid))
                with mock.patch.object(Path, "iterdir", entries), \
                        mock.patch.object(CLEANUP, "read_proc_start", return_value="100"), \
                        mock.patch.object(CLEANUP, "proc_is_gone", return_value=False), \
                        mock.patch.object(CLEANUP.os, "readlink", side_effect=PermissionError("refused")):
                    kind, rows, unreadable = CLEANUP.process_snapshot()
                self.assertEqual((kind, unreadable), expected)

    def test_unreadable_status_after_a_refused_cwd_follows_gone_or_unknown(self):
        entry = self.fx.root / "123459"
        entry.mkdir()
        native_iterdir = Path.iterdir
        def entries(path):
            return iter([entry]) if path == Path("/proc") else native_iterdir(path)
        for gone, expected in ((True, "procfs"), (False, "procfs-unknown")):
            with self.subTest(gone=gone):
                with mock.patch.object(Path, "iterdir", entries), \
                        mock.patch.object(CLEANUP, "read_proc_start", return_value="100"), \
                        mock.patch.object(CLEANUP, "proc_is_gone", return_value=gone), \
                        mock.patch.object(CLEANUP.os, "readlink", side_effect=PermissionError("refused")):
                    # no status file in the entry: reading it fails
                    self.assertEqual(CLEANUP.process_snapshot(), (expected, (), 0))

    def test_cli_blocks_when_a_refused_process_has_another_gid(self):
        path = self.fx.add_worktree("other-gid-mock", with_commit=True)
        self.fx.merge_and_push("other-gid-mock")
        entry = self.fx.root / "123460"
        entry.mkdir()
        (entry / "status").write_text(self.status_text(gid=(os.getegid() + 1,) * 3))
        native_iterdir = Path.iterdir
        def entries(value):
            return iter([entry]) if value == Path("/proc") else native_iterdir(value)
        with mock.patch.object(Path, "iterdir", entries), \
                mock.patch.object(CLEANUP, "read_proc_start", return_value="100"), \
                mock.patch.object(CLEANUP, "proc_is_gone", return_value=False), \
                mock.patch.object(CLEANUP.os, "readlink", side_effect=PermissionError("refused")):
            verdict = CLEANUP.evaluate(path, self.fx.jobs, None)
        self.assertEqual(verdict.process_scan, "procfs-unknown")
        self.assertIn("process-scan-unavailable", verdict.reasons)

    def test_other_cwd_failures_are_still_unknown(self):
        entry = self.fx.root / "123457"
        entry.mkdir()
        native_iterdir = Path.iterdir
        def entries(path):
            return iter([entry]) if path == Path("/proc") else native_iterdir(path)
        cases = {
            "io-error": dict(read_proc_start=["100", "100"], readlink=OSError(5, "io")),
            "start-time-changed": dict(read_proc_start=["100", "101"], readlink=str(self.fx.repo)),
            "no-start-time": dict(read_proc_start=[None], readlink=str(self.fx.repo)),
            "vanishing-cwd": dict(read_proc_start=["100", "100"], readlink=FileNotFoundError("gone")),
        }
        for name, case in cases.items():
            with self.subTest(case=name):
                readlink = ({"side_effect": case["readlink"]} if isinstance(case["readlink"], Exception)
                            else {"return_value": case["readlink"]})
                with mock.patch.object(Path, "iterdir", entries), \
                        mock.patch.object(CLEANUP, "read_proc_start", side_effect=case["read_proc_start"]), \
                        mock.patch.object(CLEANUP, "proc_is_gone", return_value=False), \
                        mock.patch.object(CLEANUP.os, "readlink", **readlink):
                    kind, rows, unreadable = CLEANUP.process_snapshot()
                self.assertEqual((kind, unreadable), ("procfs-unknown", 0))

    def test_unreadable_count_does_not_hide_a_readable_holder(self):
        path = self.fx.add_worktree("readable-beside-unreadable")
        with RawProcessTests.actor(self, path, unreadable=True):
            holder = subprocess.Popen(["sleep", "30"], cwd=path)
            try:
                time.sleep(0.1)
                result = self.fx.cleanup(path)
            finally:
                holder.terminate()
                holder.wait(timeout=5)
        self.assertEqual(result.returncode, 3, result.stdout + result.stderr)
        self.assertIn("active-process", result.stdout)
        self.assertIn("unreadable_pids=1", result.stdout)
        self.assertNotIn("process-scan-unavailable", result.stdout)


class RetainedWorkRuleTests(unittest.TestCase):
    """`registry_duty` after the two release rules: a closed route frees its
    unfinished owner input, and a zero-byte legacy tombstone reads as a finished
    delivery. Everything else that held a worktree still holds it."""

    def setUp(self):
        self.fx = CleanupFixture(process_view=False)
        self.addCleanup(self.fx.close)
        self.path = self.fx.add_worktree("duty")
        self.attempt = "att-duty"
        self.digest = "a" * 64
        self.delivery = "delivery-" + "b" * 32

    def row(self, **meta):
        fields = {"attempt_schema_version": "2", "attempt_id": self.attempt, "dispatch_depth": "1",
                  "worker_type": "review", "harness": "codex", **meta}
        self.fx.jobs.write_text(
            f"now\tdone\t{self.fx.repo}\t{self.path}\t{self.path.name}\t"
            + ",".join(f"{key}={value}" for key, value in fields.items()) + "\n")
        return CLEANUP.registry_rows(self.fx.jobs)

    def duty(self, **meta):
        return CLEANUP.registry_duty(self.fx.jobs, self.path, self.row(**meta))

    def route(self, *, closed):
        from route_identity import route_hash
        record = {"schema_version": 1, "capability": "autopilot-code", "nodes": []}
        record["route_hash"] = route_hash(record)
        record["route_id"] = "rt-duty"
        file = self.fx.root / "rt-duty.json"
        file.write_text(json.dumps(record))
        if closed:
            (self.fx.root / "rt-duty.outcome.json").write_text(
                json.dumps({"route_id": "rt-duty", "route_hash": record["route_hash"]}))
        return {"route_file": str(file), "route_id": "rt-duty", "route_hash": record["route_hash"],
                "route_node": "stage"}

    def owner_input(self, requests, *, raw=None):
        import dispatch_owner_input as owner_input
        state = owner_input._path(self.fx.jobs, self.attempt)
        state.parent.mkdir(parents=True, exist_ok=True)
        text = raw if raw is not None else json.dumps(
            {"schema_version": 1, "attempt_id": self.attempt, "requests": requests})
        state.write_text(text)
        return state, text

    # -- C: an unfinished owner input does not hold a closed route's worktree

    def test_unfinished_owner_input_is_released_by_a_closed_route_and_kept_on_disk(self):
        route = self.route(closed=True)
        for state in ("retained", "queued", "sending", "delivery-unknown", "undelivered", "accepted"):
            with self.subTest(state=state):
                file, text = self.owner_input([{"state": state}])
                self.assertFalse(self.duty(**route))
                self.assertEqual(file.read_text(), text)

    def test_unfinished_owner_input_still_holds_an_open_or_unbound_route(self):
        self.owner_input([{"state": "retained"}])
        self.assertTrue(self.duty(**self.route(closed=False)))
        self.assertTrue(self.duty())  # no route bound at all: not "closed"
        self.assertTrue(self.duty(**{**self.route(closed=True), "route_hash": "0" * 64}))

    def test_a_closed_route_does_not_excuse_unreadable_or_malformed_owner_input(self):
        route = self.route(closed=True)
        for requests, raw in ((None, "{not json"), ([1], None), ([{"state": "retained"}, "x"], None),
                              ("retained", None), (None, json.dumps({"schema_version": 2}))):
            with self.subTest(requests=requests, raw=raw):
                self.owner_input(requests, raw=raw)
                self.assertTrue(self.duty(**route))

    def test_finished_owner_input_never_holds_even_an_open_route_by_itself(self):
        self.owner_input([{"state": "turn-completed"}])
        # The open route is what holds it; closing it frees the rest. One of reviews alone holds nothing.
        self.assertTrue(self.duty(worker_type="owner", **self.route(closed=False)))
        self.assertFalse(self.duty(**self.route(closed=False)))
        self.assertFalse(self.duty(**self.route(closed=True)))

    # -- A: a zero-byte legacy tombstone reads as a finished delivery

    def delivery_meta(self):
        return {"delivery_intent": "1", "delivery_id": self.delivery,
                "delivery_recipient_digest": self.digest}

    def record_dir(self):
        directory = self.fx.root / "pending-delivery" / self.digest
        directory.mkdir(parents=True, exist_ok=True)
        return directory

    def test_zero_byte_legacy_tombstone_reads_as_a_finished_delivery(self):
        meta = self.delivery_meta()
        self.assertTrue(self.duty(**meta), "no record and no tombstone is still an unmade delivery")
        tomb = self.record_dir() / f"{self.delivery}.json.pruned"
        tomb.write_text("")
        self.assertFalse(self.duty(**meta))
        self.assertEqual(tomb.read_text(), "")

    def test_tombstone_that_is_not_an_empty_regular_file_still_holds(self):
        meta = self.delivery_meta()
        tomb = self.record_dir() / f"{self.delivery}.json.pruned"
        for name, make in {
            "one-byte": lambda: tomb.write_text(" "),
            "foreign-json": lambda: tomb.write_text(json.dumps({"schema": "x"})),
            "symlinked-empty": lambda: (self.fx.root / "empty").write_text("") or tomb.symlink_to(self.fx.root / "empty"),
        }.items():
            with self.subTest(case=name):
                if tomb.is_symlink() or tomb.exists():
                    tomb.unlink()
                make()
                self.assertTrue(self.duty(**meta))

    def test_an_open_delivery_still_holds_beside_a_legacy_tombstone(self):
        import dispatch_pending_delivery as pending
        receipt = {"schema_version": 1, "kind": "x", "state": "attention"}
        recipient = "live-recipient"
        digest = pending.recipient_digest(recipient)
        delivery = "delivery-" + "c" * 32
        pending.create(self.fx.root, recipient_kind=sorted(pending.RECIPIENT_KINDS)[0],
                       recipient_key=recipient, delivery_id=delivery, session_generation="",
                       session_generation_supported="0", attempt_ids=[self.attempt],
                       parent_attempt_id="-", route_id="review:" + self.attempt, route_node="_review",
                       receipt=receipt, receipt_digest=pending._canonical_receipt_digest(receipt),
                       row_revisions={self.attempt: "rev"})
        meta = {"delivery_intent": "1", "delivery_id": delivery, "delivery_recipient_digest": digest}
        record = pending.record_path(self.fx.root, recipient, delivery)
        self.assertEqual(pending.read(self.fx.root, recipient, delivery)["state"], "pending")
        self.assertTrue(self.duty(**meta))
        Path(str(record) + ".pruned").write_text("")  # the record decides, not the tombstone
        self.assertTrue(self.duty(**meta))
        self.assertEqual(record.name, delivery + ".json")


class ProcStatTests(unittest.TestCase):
    def test_terminal_state_requires_valid_thread_count(self):
        # Synthetic malformed observations must retain the snapshot's unknown
        # veto. This does not claim that the kernel emits negative counts.
        with tempfile.TemporaryDirectory() as private:
            entry = Path(private) / '999999999'
            entry.mkdir()
            native_open, native_entries = open, Path.iterdir

            def opened(path, *args, **kwargs):
                if str(path) == '/proc/999999999/stat':
                    return io.StringIO(raw)
                return native_open(path, *args, **kwargs)

            def entries(path):
                return iter([entry]) if path == Path('/proc') else native_entries(path)

            cases = []
            for state in ('Z', 'X'):
                for count in ('0', '1', '2', '-1', '-2', 'bad', '1.5'):
                    fields = [state] + ['0'] * 49
                    fields[17], fields[19] = count, '123456'
                    raw = '999999999 (test comm (with parens)) ' + ' '.join(fields)
                    terminal = count in ('0', '1')
                    start = '123456' if count == '2' else None
                    cases.append((raw, start, terminal, 'procfs' if terminal else 'procfs-unknown'))
            cases.extend((raw, None, False, 'procfs-unknown') for raw in
                         ('malformed stat', '999999999 (short) Z'))
            for raw, start, gone, kind in cases:
                with self.subTest(stat=raw):
                    (entry / 'stat').write_text(raw)
                    with mock.patch('builtins.open', side_effect=opened), \
                            mock.patch.object(Path, 'iterdir', entries):
                        self.assertEqual(CLEANUP.read_proc_start(999999999), start)
                        self.assertEqual(CLEANUP.proc_is_gone(entry), gone)
                        self.assertEqual(CLEANUP.process_snapshot(), (kind, (), 0))


class RawProcessTests(unittest.TestCase):
    """Actual kernel observations and unmodified CLI, outside the actor model."""

    def setUp(self):
        self.fx = CleanupFixture(process_view=False)
        self.addCleanup(self.fx.close)

    @contextlib.contextmanager
    def actor(self, path, *, unreadable=False, leader_exit=False):
        program = "import ctypes,os,sys,threading\n"
        if unreadable:
            program += "assert ctypes.CDLL(None).prctl(4,0,0,0,0)==0\n"
        if leader_exit:
            program += ("def worker():\n"
                        "    sys.stdin.buffer.read()\n"
                        "    os._exit(0)\n"
                        "threading.Thread(target=worker).start()\n"
                        "ctypes.CDLL(None).pthread_exit(None)\n")
        else:
            program += "print('ready',flush=True)\nsys.stdin.buffer.read()\n"
        process = subprocess.Popen([sys.executable, "-c", program], cwd=path,
                                   stdin=subprocess.PIPE, stdout=subprocess.PIPE)
        try:
            if leader_exit:
                deadline = time.monotonic() + 3
                while True:
                    fields = (Path('/proc') / str(process.pid) / 'stat').read_text().rsplit(')', 1)[1].split()
                    if fields[0] == 'Z' and int(fields[17]) > 1:
                        break
                    if time.monotonic() >= deadline:
                        self.fail('owned leader did not exit while its worker remained alive')
                    time.sleep(.005)
            else:
                self.assertEqual(process.stdout.readline(), b'ready\n')
            yield process
        finally:
            if not process.stdin.closed:
                process.stdin.close()
            process.wait(timeout=5)
            process.stdout.close()

    def assert_kept(self, path, *, reason):
        head = run(['git', '-C', str(path), 'rev-parse', 'HEAD']).stdout
        result = self.fx.cleanup(path, apply=True)
        self.assertEqual(result.returncode, 3, result.stdout + result.stderr)
        self.assertIn(reason, result.stdout)
        self.assertTrue(path.is_dir())
        self.assertEqual(run(['git', '-C', str(self.fx.repo), 'rev-parse', path.name]).stdout, head)

    def test_raw_cli_keeps_real_live_cwd_holder(self):
        path = self.fx.add_worktree('raw-live')
        with self.actor(path) as process:
            kind, rows, _unreadable = CLEANUP.process_snapshot()
            self.assertIn((process.pid, CLEANUP.read_proc_start(process.pid), path), rows)
            self.assert_kept(path, reason='active-process')
            self.assertIsNone(process.poll())

    def test_real_unreadable_holder_is_counted_by_the_kernels_own_refusal(self):
        path = self.fx.add_worktree('raw-unreadable')
        with self.actor(path, unreadable=True) as process:
            entry = Path('/proc') / str(process.pid)
            with self.assertRaises(PermissionError):
                os.readlink(entry / 'cwd')
            self.assertFalse(CLEANUP.proc_is_gone(entry))
            native_entries = Path.iterdir
            def entries(value):
                return iter([entry]) if value == Path('/proc') else native_entries(value)
            with mock.patch.object(Path, 'iterdir', entries):
                self.assertEqual(CLEANUP.process_snapshot(), ('procfs', (), 1))
            self.assertIsNone(process.poll())

    @staticmethod
    def other_group():
        import grp
        for gid in os.getgroups():
            if gid != os.getegid():
                try:
                    return grp.getgrgid(gid).gr_name
                except KeyError:
                    continue
        return None

    @contextlib.contextmanager
    def group_shell(self, group, command, cwd):
        """A real process of our uid but another gid (`sg`), in its own session."""
        process = subprocess.Popen(["sg", group, "-c", command], cwd=cwd, start_new_session=True,
                                   stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
        try:
            self.assertEqual(process.stdout.readline(), "ready\n")
            yield process
        finally:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(process.pid, signal.SIGTERM)  # only the group we started
            process.wait(timeout=5)
            process.stdout.close()

    def group_members(self, process):
        members = []
        for entry in Path("/proc").iterdir():
            if entry.name.isdigit():
                try:
                    stat = (entry / "stat").read_text()
                    if int(stat[stat.rindex(")") + 1:].split()[2]) == process.pid:
                        members.append(entry)
                except (OSError, ValueError, IndexError):
                    continue
        return members

    def test_real_other_gid_process_in_the_worktree_is_unknown_not_unreadable(self):
        group = self.other_group()
        if group is None or not shutil.which("sg"):
            self.skipTest("needs a supplementary group and sg")
        path = self.fx.add_worktree("raw-other-gid", with_commit=True)
        self.fx.merge_and_push("raw-other-gid")
        with self.group_shell(group, "echo ready; exec sleep 60", path) as process:
            refused = []
            for entry in self.group_members(process):
                try:
                    os.readlink(entry / "cwd")
                except PermissionError:
                    refused.append(entry)
                except OSError:
                    pass
            if not refused:
                self.skipTest("sg did not change the process gid on this host")
            self.assertFalse(CLEANUP.same_credentials(refused[0]))
            native_entries = Path.iterdir
            def entries(value):
                return iter(refused) if value == Path("/proc") else native_entries(value)
            with mock.patch.object(Path, "iterdir", entries):
                kind, rows, unreadable = CLEANUP.process_snapshot()
            self.assertEqual((kind, unreadable), ("procfs-unknown", 0))
            for flag in ("--check", "--apply"):
                result = run([str(SCRIPT), flag, "--worktree", str(path), "--jobs", str(self.fx.jobs),
                              "--audit", str(self.fx.audit)], cwd=self.fx.root, check=False)
                self.assertEqual(result.returncode, 3, result.stdout + result.stderr)
                self.assertIn("process-scan-unavailable", result.stdout)
                self.assertTrue(path.is_dir())

    def test_real_tool_run_under_another_gid_does_not_call_every_process_unreadable(self):
        group = self.other_group()
        if group is None or not shutil.which("sg"):
            self.skipTest("needs a supplementary group and sg")
        path = self.fx.add_worktree("raw-tool-gid", with_commit=True)
        self.fx.merge_and_push("raw-tool-gid")
        argv = [str(SCRIPT), "--check", "--worktree", str(path), "--jobs", str(self.fx.jobs),
                "--audit", str(self.fx.audit)]
        command = shlex.join(argv)
        probe = run(["sg", group, "-c", "id -g"], check=False)
        if probe.returncode != 0 or probe.stdout.strip() == str(os.getegid()):
            self.skipTest("sg did not change the gid on this host")
        with self.actor(path):
            plain = run(argv, cwd=self.fx.root, check=False)
            self.assertIn("active-process", plain.stdout)
            result = run(["sg", group, "-c", command], cwd=self.fx.root, check=False)
        self.assertEqual(result.returncode, 3, result.stdout + result.stderr)
        self.assertNotIn("status=eligible", result.stdout)
        self.assertIn("process_scan=procfs-unknown", result.stdout)
        self.assertIn("process-scan-unavailable", result.stdout)

    def test_raw_cli_keeps_live_thread_after_main_thread_exit(self):
        path = self.fx.add_worktree('raw-thread')
        with self.actor(path, leader_exit=True) as process:
            entry = Path('/proc') / str(process.pid)
            with self.assertRaises(FileNotFoundError):
                os.readlink(entry / 'cwd')
            self.assertIsNotNone(CLEANUP.read_proc_start(process.pid))
            self.assertFalse(CLEANUP.proc_is_gone(entry))
            self.assertEqual(CLEANUP.process_snapshot()[0], 'procfs-unknown')
            self.assert_kept(path, reason='process-scan-unavailable')
            self.assertIsNone(process.poll())

    def test_real_exit_between_cwd_and_identity_read_is_positive_disappearance(self):
        path = self.fx.add_worktree('raw-exit')
        with self.actor(path) as process:
            entry = Path('/proc') / str(process.pid)
            native_readlink, native_entries = os.readlink, Path.iterdir
            seen = []
            def readlink(value, *args, **kwargs):
                result = native_readlink(value, *args, **kwargs)
                if value == entry / 'cwd':
                    seen.append(result)
                    process.stdin.close()
                    process.wait(timeout=5)
                return result
            # A declared one-actor view tests a real, coordinated exit, not a
            # fabricated empty universe or an assumption about ambient PIDs.
            def entries(value):
                return iter([entry]) if value == Path('/proc') else native_entries(value)
            with mock.patch.object(Path, 'iterdir', entries), mock.patch.object(os, 'readlink', readlink):
                self.assertEqual(CLEANUP.process_snapshot(), ('procfs', (), 0))
            self.assertEqual(seen, [str(path)])
            self.assertTrue(CLEANUP.proc_is_gone(entry))

    def test_real_single_thread_zombie_is_positive_terminal_evidence(self):
        with self.actor(self.fx.root) as process:
            process.stdin.close()
            entry = Path('/proc') / str(process.pid)
            deadline = time.monotonic() + 3
            while True:
                fields = (entry / 'stat').read_text().rsplit(')', 1)[1].split()
                if fields[0] == 'Z':
                    break
                if time.monotonic() >= deadline:
                    self.fail('owned actor did not exit')
                time.sleep(.005)
            self.assertEqual(int(fields[17]), 1)
            self.assertIsNone(CLEANUP.read_proc_start(process.pid))
            self.assertTrue(CLEANUP.proc_is_gone(entry))
            native_entries = Path.iterdir
            def entries(value):
                return iter([entry]) if value == Path('/proc') else native_entries(value)
            with mock.patch.object(Path, 'iterdir', entries):
                self.assertEqual(CLEANUP.process_snapshot(), ('procfs', (), 0))


class ObservationBoundaryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="cleanup-boundary-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def driver(self, body, mode, *, env=None, stdin=None):
        code = textwrap.dedent("""
            import importlib.util,json,os,sys,threading
            from pathlib import Path
            spec=importlib.util.spec_from_file_location('boundary_cleanup',sys.argv[1])
            C=importlib.util.module_from_spec(spec);spec.loader.exec_module(C)
            event=threading.Event()
            if sys.argv[2]=='exec':
                thread=threading.Thread(target=event.wait);thread.start()
            try:
        """) + textwrap.indent(textwrap.dedent(body), "    ") + textwrap.dedent("""
            finally:
                event.set()
                if sys.argv[2]=='exec': thread.join(5)
        """)
        return subprocess.run([sys.executable, "-c", code, str(SCRIPT), mode, str(self.root)],
                              text=True, capture_output=True, input=stdin,
                              env={**os.environ, **(env or {})}, timeout=25)

    def test_empty_children_skip_underlying_proc_census_in_fork_and_exec(self):
        # sitecustomize observes the actual OS/Path operations in the driver,
        # fork observer, exec fallback and payload, not just lifecycle wrappers.
        (self.root / "sitecustomize.py").write_text(textwrap.dedent("""
            import os,re
            from pathlib import Path
            def record(kind,path):
                value=str(path)
                if value=='/proc' or re.fullmatch(r'/proc/[0-9]+/stat',value):
                    with open(os.environ['CENSUS_LOG'],'a') as out: out.write(kind+' '+value+'\\n')
            original_listdir=os.listdir
            def listdir(path='.'):
                record('listdir',path);return original_listdir(path)
            os.listdir=listdir
            original_stat=os.stat
            def stat(path,*args,**kwargs):
                record('stat',path);return original_stat(path,*args,**kwargs)
            os.stat=stat
            original_bytes=Path.read_bytes
            def read_bytes(path,*args,**kwargs):
                record('read-stat',path);return original_bytes(path,*args,**kwargs)
            Path.read_bytes=read_bytes
            original_text=Path.read_text
            def read_text(path,*args,**kwargs):
                record('read-stat',path);return original_text(path,*args,**kwargs)
            Path.read_text=read_text
        """))
        for mode in ("fork", "exec"):
            with self.subTest(mode=mode):
                log = self.root / (mode + ".census")
                result = self.driver("""
                    for _ in range(3):
                        result=C.run([sys.executable,'-c','pass'])
                        assert result.returncode==0,result
                    print('commands=3')
                """, mode, env={"PYTHONPATH": str(self.root), "CENSUS_LOG": str(log)})
                self.assertEqual(result.returncode, 0, result.stderr)
                rows = log.read_text().splitlines() if log.exists() else []
                self.assertEqual(rows, [], rows)
                print(f"cleanup-no-child mode={mode} commands=3 proc-listdir=0 proc-stat=0")

    def test_stdin_is_eof_and_caller_fixture_bytes_are_unread(self):
        for mode in ("fork", "exec"):
            with self.subTest(mode=mode):
                result = self.driver("""
                    probe=C.run([sys.executable,'-c','import sys; print(repr(sys.stdin.read()))'])
                    print(json.dumps({'probe':probe.stdout.strip(),'remaining':sys.stdin.read()}))
                """, mode, stdin="fixture-" + mode + "-private-input")
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(json.loads(result.stdout), {
                    "probe": "''", "remaining": "fixture-" + mode + "-private-input"})

    def test_closed_fd_setsid_descendants_are_settled_in_both_branches(self):
        for mode in ("fork", "exec"):
            with self.subTest(mode=mode):
                result = self.driver('''
                    root=Path(sys.argv[3]);pidfile=root/'detached.pid'
                    descendant="import os,time; os.close(0); os.close(1); os.close(2); time.sleep(30)"
                    payload="import subprocess,sys; from pathlib import Path; p=subprocess.Popen([sys.executable,'-c',sys.argv[2]],start_new_session=True); Path(sys.argv[1]).write_text(str(p.pid))"
                    C.run([sys.executable,'-c',payload,str(pidfile),descendant])
                    assert not Path('/proc',pidfile.read_text()).exists()
                    print('setsid-closed-fds-descendant=settled')
                ''', mode)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn("setsid-closed-fds-descendant=settled", result.stdout)

    def test_unreadable_children_retain_diagnostics_in_both_branches(self):
        (self.root / "sitecustomize.py").write_text(textwrap.dedent("""
            from pathlib import Path
            original=Path.read_text
            def read_text(path,*args,**kwargs):
                if str(path).startswith('/proc/self/task/') and path.name=='children':
                    raise PermissionError('fixture children unreadable')
                return original(path,*args,**kwargs)
            Path.read_text=read_text
        """))
        for mode in ("fork", "exec"):
            with self.subTest(mode=mode):
                result = self.driver("""
                    try:
                        C.run([sys.executable,'-c','pass'])
                    except C.UnsettledObservation as error:
                        diagnostics=Path(str(error).split('diagnostics=',1)[1])
                        assert diagnostics.is_dir()
                        assert 'observation descendants unresolved' in (diagnostics/'stderr').read_text()
                        print('unknown-children=kept; diagnostics=retained')
                    else:
                        raise AssertionError('unreadable children became an empty success')
                """, mode, env={"PYTHONPATH": str(self.root), "TMPDIR": str(self.root)})
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn("unknown-children=kept; diagnostics=retained", result.stdout)

    def test_observer_and_descendant_do_not_extend_fixture_fd0_flock(self):
        for mode in ("fork", "exec"):
            with self.subTest(mode=mode):
                # Only the driver opens/locks this file description. Its own
                # handler closes fd0 after the observer and payload are live.
                result = self.driver('''
                    import fcntl,signal
                    root=Path(sys.argv[3]);locked=root/'fixture.lock';pidfile=root/'payload.pid'
                    fd=os.open(locked,os.O_CREAT|os.O_RDWR,0o600)
                    os.dup2(fd,0);os.close(fd);fcntl.flock(0,fcntl.LOCK_EX)
                    def close_input(_sig,_frame):
                        os.close(0)
                        os.kill(int(pidfile.read_text()),signal.SIGUSR2)
                    signal.signal(signal.SIGUSR1,close_input)
                    descendant="import fcntl,sys; f=open(sys.argv[1],'r+'); fcntl.flock(f,fcntl.LOCK_EX|fcntl.LOCK_NB); print(repr(sys.stdin.read()))"
                    payload="import os,signal,subprocess,sys; from pathlib import Path; signal.pthread_sigmask(signal.SIG_BLOCK,{signal.SIGUSR2}); Path(sys.argv[2]).write_text(str(os.getpid())); os.kill(int(sys.argv[1]),signal.SIGUSR1); signal.sigwait({signal.SIGUSR2}); result=subprocess.run([sys.executable,'-c',sys.argv[4],sys.argv[3]],start_new_session=True,capture_output=True,text=True); print(result.stdout.strip()); print(result.stderr,file=sys.stderr); raise SystemExit(result.returncode)"
                    probe=C.run([sys.executable,'-c',payload,str(os.getpid()),str(pidfile),str(locked),descendant])
                    assert probe.stdout.strip()=="''",probe
                    print('fd0-flock-released; descendant-stdin-eof')
                ''', mode)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn("fd0-flock-released; descendant-stdin-eof", result.stdout)


class DailySweepTests(unittest.TestCase):
    """The runtime's maintenance pass removes the worktrees Hearting made that nothing uses any more."""

    FOUR_DAYS = 4 * 86400

    def setUp(self):
        self.fx = CleanupFixture()
        self.addCleanup(self.fx.close)
        env = {key: value for key, value in os.environ.items()
               if not key.startswith(("AGENT_", "HERDR_", "CLAUDE_", "CODEX_", "OPENCODE_"))}
        env.update(XDG_STATE_HOME=str(self.fx.root / "state-home"), HOME=str(self.fx.root / "home"))
        patch = mock.patch.dict(os.environ, env, clear=True)
        patch.start()
        self.addCleanup(patch.stop)
        sys.path.insert(0, str(ROOT / "utilities"))
        self.addCleanup(sys.path.remove, str(ROOT / "utilities"))
        import dispatch_contract
        import peer_obligations
        spec = importlib.util.spec_from_file_location("peer_steward_for_sweep", ROOT / "utilities/peer-steward.py")
        self.steward = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.steward)
        self.obligations = peer_obligations
        self.state = dispatch_contract.stable_state_root(os.environ).resolve()
        self.assertIn(self.fx.root.resolve(), self.state.parents)  # never the real state folder
        self.state.mkdir(parents=True)
        self.jobs = self.state / "jobs.log"
        self.store = peer_obligations.ObligationStore(self.state)
        self.assertTrue(self.store.ensure_directory())
        (self.fx.repo / ".gitignore").write_text("__pycache__/\nresults/\n")
        run(["git", "-C", str(self.fx.repo), "add", ".gitignore"])
        run(["git", "-C", str(self.fx.repo), "commit", "-qm", "ignore"])
        run(["git", "-C", str(self.fx.repo), "push", "-q", "origin", "main"])

    def tree(self, name, *, merged=True):
        path = self.fx.add_worktree(name, with_commit=True)
        if merged:
            self.fx.merge_and_push(name)
        return path

    def age(self, *paths):
        then = time.time() - self.FOUR_DAYS
        for path in paths:
            gitdir = Path((path / ".git").read_text().split("gitdir: ", 1)[1].strip())
            for item in (path, gitdir / "HEAD", gitdir / "index"):
                os.utime(item, (then, then))

    def row(self, path):
        return (f"2026-12-01T00:00:00Z\tdone\t{path}\t{path}\t{path.name}\t"
                f"attempt_schema_version=2,attempt_id=att-{path.name},dispatch_depth=1,transport=headless,"
                "execution_surface=registered-headless,registered_worker=1,"
                "fallback_hop=same-harness-headless,capability=autopilot-code,harness=codex")

    def maintain(self):
        """One maintenance pass, then wait for the processes it detached."""
        result = self.steward._runner_maintenance_pass(self.store)
        deadline = time.monotonic() + 180
        for duty in ("retention", "worktrees"):
            if duty in result:
                while self.group_running(result[duty]["started"]):
                    self.assertLess(time.monotonic(), deadline, duty)
                    time.sleep(0.1)
        return result

    @staticmethod
    def group_running(pgid):
        """Read the real process table: the fixture's process view does not list detached children."""
        for name in os.listdir("/proc"):
            if name.isdigit():
                try:
                    fields = Path("/proc", name, "stat").read_text().rsplit(")", 1)[1].split()
                except OSError:
                    continue
                if int(fields[2]) == pgid and fields[0] != "Z":
                    return True
        return False

    def second_repository(self):
        remote, repo = self.fx.root / "other.git", self.fx.root / "other"
        run(["git", "clone", "-q", "--bare", str(self.fx.remote), str(remote)])
        run(["git", "clone", "-q", str(remote), str(repo)])
        path = self.fx.root / "other-wt" / "elsewhere-done"
        run(["git", "-C", str(repo), "worktree", "add", "-q", "-b", path.name, str(path), "main"])
        return repo, path

    def run_root(self):
        """A temporary shared run root that this host's compute-hosts inventory names."""
        root = self.fx.root / "compute-runs"
        root.mkdir()
        config = self.fx.root / "compute-hosts.yaml"
        config.write_text(f"schema_version: 1\nrun_root: {root}\nhosts:\n  far:\n    ssh_host: far.invalid\n")
        os.environ["COMPUTE_HOSTS_CONFIG"] = str(config)  # restored with the patched environment
        return root

    def compute_run(self, root, run_id, *, cwd=None, command=("python", "train.py"), ended_days=None):
        folder = root / run_id
        folder.mkdir()
        (folder / "meta.json").write_text(json.dumps({"cwd": str(cwd or self.fx.repo), "command": list(command)}))
        if ended_days is not None:
            then = time.time() - ended_days * 86400
            (folder / "exit_code").write_text("0\n")
            os.utime(folder / "exit_code", (then, then))
        return folder

    def test_a_folder_that_a_run_on_any_server_uses_stays(self):
        root = self.run_root()
        at_cwd, in_command = self.tree("at-cwd"), self.tree("in-command")
        two_days, four_days = self.tree("ended-two-days-ago"), self.tree("ended-four-days-ago")
        short, long = self.tree("run"), self.tree("run-long")
        self.compute_run(root, "open-cwd", cwd=at_cwd)
        self.compute_run(root, "open-command", command=["bash", "-c", f"cd {in_command} && python train.py"])
        self.compute_run(root, "two-days", cwd=two_days, ended_days=2)
        self.compute_run(root, "four-days", cwd=four_days, ended_days=4)
        self.compute_run(root, "longer-name", command=["python", f"{long}/train.py"])
        trees = [at_cwd, in_command, two_days, four_days, short, long]
        self.age(*trees)
        self.jobs.write_text("".join(self.row(path) + "\n" for path in trees))

        by_hand = self.fx.cleanup(in_command, apply=True)
        self.assertIn("reasons=active-run\n", by_hand.stdout)
        self.maintain()

        self.assertEqual([path.name for path in trees if not path.exists()], [four_days.name, short.name])

    def test_a_run_root_that_cannot_be_read_removes_nothing(self):
        root = self.run_root()
        done = self.tree("done")
        self.age(done)
        self.jobs.write_text(self.row(done) + "\n")
        broken = self.compute_run(root, "half-written")
        (broken / "meta.json").write_text('{"cwd": ')

        self.maintain()
        self.assertTrue(done.exists())
        self.assertIn("reasons=run-scan-unavailable\n", self.fx.cleanup(done, apply=True).stdout)
        shutil.rmtree(root)  # the inventory still names it, as with a mount that is gone
        self.assertIn("reasons=run-scan-unavailable\n", self.fx.cleanup(done, apply=True).stdout)
        self.assertTrue(done.exists())
        # A host whose inventory is still the seeded template uses no run root.
        Path(os.environ["COMPUTE_HOSTS_CONFIG"]).write_text("schema_version: 1\nhosts:\n")
        self.assertIn("status=removed\n", self.fx.cleanup(done, apply=True).stdout)

    def test_a_run_started_after_the_first_look_stops_the_removal(self):
        root = self.run_root()
        done = self.tree("done")
        old = self.compute_run(root, "elsewhere")
        context = CLEANUP.CleanupPass(done, self.jobs)
        first = CLEANUP.evaluate(done, self.jobs, None, context=context)
        self.assertEqual(first.reasons, [])
        (old / "meta.json").write_text("not read again")
        self.compute_run(root, "late", cwd=done)

        checked = context.before_remove(done, self.jobs, None, "remote", first)

        self.assertIn("active-run", checked.reasons)
        self.assertFalse(checked.eligible)

    def test_unmerged_folders_cost_one_remote_look_per_repository(self):
        trees = [self.tree(name, merged=False) for name in ("one", "two", "three")]
        (trees[0] / "notes.txt").write_text("unfinished\n")
        self.age(*trees)
        self.jobs.write_text("".join(self.row(path) + "\n" for path in trees))
        bindir, log, real_git = self.fx.root / "count-bin", self.fx.root / "remote-calls", shutil.which("git")
        bindir.mkdir()
        (bindir / "git").write_text("#!/bin/sh\n"
                                    'for arg do case "$arg" in ls-remote|fetch) '
                                    'echo "$arg" >> ' + shlex.quote(str(log)) + ";; esac; done\n"
                                    "exec " + shlex.quote(real_git) + ' "$@"\n')
        (bindir / "git").chmod(0o755)
        os.environ["PATH"] = str(bindir) + os.pathsep + os.environ["PATH"]

        self.maintain()

        self.assertEqual(log.read_text().split(), ["ls-remote", "fetch"])
        self.assertEqual([path.name for path in trees if not path.exists()], ["two", "three"])

    def test_the_daily_pass_does_not_read_through_what_a_kept_folder_holds(self):
        results = self.tree("results")
        (results / "results").mkdir()
        (results / "results" / "run.json").write_text("{}\n")
        self.age(results)
        self.jobs.write_text(self.row(results) + "\n")

        with mock.patch.object(CLEANUP, "measure_ignored", side_effect=AssertionError("read through")):
            CLEANUP.sweep(self.jobs)

        self.assertTrue(results.exists())
        self.assertIn("ignored_files=1\n", self.fx.cleanup(results).stdout)  # a person still sees how much it is

    def test_only_unused_worktrees_hearting_made_are_removed_once_a_day(self):
        done, torn, archived = self.tree("done"), self.tree("torn-cache"), self.tree("archived-row")
        other_repo, other = self.second_repository()
        recent, unmerged = self.tree("recent"), self.tree("unmerged", merged=False)  # merged or not, both rules hold
        dirty, results = self.tree("dirty"), self.tree("results")
        busy, unnamed, unseen = self.tree("busy"), self.tree("by-hand"), self.tree("unseen")
        outside = self.fx.root / "picked-place" / "outside"
        run(["git", "-C", str(self.fx.repo), "worktree", "add", "-q", "-b", "outside", str(outside), "main"])
        cache = torn / "pkg" / "__pycache__"
        cache.mkdir(parents=True)
        (cache / "mod.cpython-312.pyc.133066049110832").write_bytes(b"x")
        (dirty / "notes.txt").write_text("unfinished\n")
        (results / "results").mkdir()
        (results / "results" / "run.json").write_text("{}\n")
        removed = [done, torn, archived, other, unmerged, unnamed]
        kept = [recent, dirty, results, busy, outside]
        self.age(*[path for path in removed + kept + [unseen] if path != recent])
        # A folder this host cannot see keeps its registration.
        unseen.rename(self.fx.root / "moved-away")
        named = [done, torn, other, recent, unmerged, dirty, results, busy, outside, unseen]
        self.jobs.write_text("".join(self.row(path) + "\n" for path in named))
        segment = self.state / "archive" / "registry-2026-12"
        segment.mkdir(parents=True)
        (segment / "rows.jsonl").write_text(json.dumps({"raw": self.row(archived)}) + "\n")
        actor = subprocess.Popen(["sleep", "300"], cwd=busy)
        self.addCleanup(actor.wait)
        self.addCleanup(actor.kill)

        first = self.maintain()

        self.assertIn("worktrees", first)
        self.assertEqual([path.name for path in removed if path.exists()], [])
        self.assertEqual([path.name for path in kept if not path.exists()], [])
        audit = [json.loads(line) for line in (self.state / "worktree-cleanup.jsonl").read_text().splitlines()]
        self.assertEqual(sorted(record["worktree"] for record in audit), sorted(map(str, removed)))
        for path in (done, torn, archived, unmerged):
            run(["git", "-C", str(self.fx.repo), "show-ref", "--verify", f"refs/heads/{path.name}"])
        run(["git", "-C", str(other_repo), "show-ref", "--verify", f"refs/heads/{other.name}"])
        self.assertIn(str(unseen), run(["git", "-C", str(self.fx.repo), "worktree", "list"]).stdout)

        # Once a day: the next pass starts nothing, and a day later the freed folder goes too
        # (checking it did not count as a change to it).
        actor.kill()
        actor.wait()
        self.assertNotIn("worktrees", self.maintain())
        self.assertTrue(busy.exists())
        self.obligations.write_runner_duty_state(
            self.state, "worktrees", {"last_pass_ns": time.time_ns() - 86400 * 1_000_000_000})
        self.assertIn("worktrees", self.maintain())
        self.assertFalse(busy.exists())
        self.assertEqual([path.name for path in kept if path != busy and not path.exists()], [])


if __name__ == "__main__":
    unittest.main()
