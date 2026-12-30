#!/usr/bin/env python3
"""A worktree Hearting made goes once nothing uses it, merged or not; its commits and results stay."""
from __future__ import annotations
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])

import contextlib
import errno
import hashlib
import importlib.util
import io
import json
from pathlib import Path
import shutil
import subprocess
import time
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "utilities"))
_spec = importlib.util.spec_from_file_location("worktree_cleanup_tests", ROOT / "utilities/worktree-cleanup.test.py")
BASE = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(BASE)
CLEANUP, run = BASE.CLEANUP, BASE.run
import worktree_results as RESULTS  # noqa: E402


def sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def everything(*roots):
    """Path, kind, size, times and inode of all that is there: any write shows."""
    seen = {}
    for root in roots:
        for base, folders, files in os.walk(root):
            for path in [base, *(os.path.join(base, name) for name in folders + files)]:
                info = os.lstat(path)
                seen[path] = (info.st_mode, info.st_size, info.st_mtime_ns, info.st_ctime_ns, info.st_ino)
    return seen


class Case(unittest.TestCase):
    """One repository, its worktrees and a raw data folder, all in one temporary folder."""

    RAW = True

    def setUp(self):
        self.fx = BASE.CleanupFixture()
        self.addCleanup(self.fx.close)
        root = self.root = self.fx.root
        self.raw = root / "raw"
        env = {key: value for key, value in os.environ.items()
               if not key.startswith(("AGENT_", "HERDR_", "CLAUDE_", "CODEX_", "OPENCODE_"))}
        env.update(XDG_STATE_HOME=str(root / "state-home"), HOME=str(root / "home"),
                   COMPUTE_HOSTS_CONFIG=str(root / "compute-hosts.yaml"))
        patch = mock.patch.dict(os.environ, env, clear=True)
        patch.start()
        self.addCleanup(patch.stop)
        if self.RAW:
            self.raw.mkdir()
            self.configure()
        import dispatch_contract
        self.state = dispatch_contract.stable_state_root(os.environ).resolve()
        self.assertIn(root.resolve(), self.state.parents)  # never the real state folder
        self.state.mkdir(parents=True)
        self.jobs = self.fx.jobs = self.state / "jobs.log"
        self.jobs.write_text("")
        self.fx.audit = self.state / "worktree-cleanup.jsonl"
        (self.fx.repo / ".gitignore").write_text(
            "__pycache__/\nlog/\n*.pth\nnode_modules\n*.env\n"
            "links/\nempty/\n*.tsbuildinfo\n*.egg-info/\n.next/\n.agent_runtime/\nenv\nenv.*\n"
            "build/\nout/\ndist/\n")
        run(["git", "-C", str(self.fx.repo), "add", ".gitignore"])
        run(["git", "-C", str(self.fx.repo), "commit", "-qm", "ignore"])
        run(["git", "-C", str(self.fx.repo), "push", "-q", "origin", "main"])

    def configure(self, runs=None):
        text = f"schema_version: 1\nraw_data_root: {self.raw}\n"
        if runs:
            text += f"run_root: {runs}\nhosts:\n  far:\n    ssh_host: far.invalid\n"
        else:
            text += "hosts:\n"
        Path(os.environ["COMPUTE_HOSTS_CONFIG"]).write_text(text)

    def place(self, name):
        return self.raw / "project" / "worktrees" / name

    def tree(self, name, *, results=True, merged=False, named=True, days=4):
        path = self.fx.add_worktree(name, with_commit=True)
        if merged:
            self.fx.merge_and_push(name)
        if results:
            (path / "model" / "log" / "run1").mkdir(parents=True)
            (path / "model" / "log" / "run1" / "best.pth").write_bytes(os.urandom(70_000))
            (path / "model" / "log" / "run1" / "epochs.jsonl").write_text('{"epoch": 1}\n')
            (path / "top.pth").write_bytes(b"top " + name.encode())
            self.age_results(path, days)
        if named:
            with self.jobs.open("a") as jobs:
                jobs.write(BASE.DailySweepTests.row(self, path) + "\n")
        self.age(path, days)
        return path

    def age_results(self, path, days=4):
        then = time.time() - days * 86400
        for item in [path / "top.pth", *(path / "model").rglob("*")]:
            os.utime(item, (then, then), follow_symlinks=False)

    def age(self, path, days=4):
        then = time.time() - days * 86400
        gitdir = Path((path / ".git").read_text().split("gitdir: ", 1)[1].strip())
        for item in (path, gitdir / "HEAD", gitdir / "index"):
            os.utime(item, (then, then))

    def sweep(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            CLEANUP.sweep(self.jobs)
        return out.getvalue()

    def preview(self):
        done = run([str(BASE.SCRIPT), "--check", "--daily", "--jobs", str(self.jobs)], cwd=self.root)
        return [line.split("\t") for line in done.stdout.splitlines()]

    def hashes(self, folder):
        return {str(path.relative_to(folder)): sha(path) for path in sorted(folder.rglob("*"))
                if path.is_file() and not path.is_symlink() and path.name not in (".git", RESULTS.RECORD)
                and (path.suffix == ".pth" or "log" in path.parts)}

    def assert_kept(self, path, before, reason=None, *, out=""):
        self.assertTrue((path / ".git").exists())
        self.assertEqual(self.hashes(path), before)
        self.assertFalse(self.place(path.name).exists())
        if reason:
            self.assertIn(reason, out)


class Goes(Case):
    def test_an_unmerged_worktree_with_weights_goes_and_loses_nothing(self):
        path = self.tree("exp")
        (path / "model" / "log" / "latest").symlink_to("run1")
        self.age_results(path)
        self.age(path)
        before, head = self.hashes(path), run(["git", "-C", str(path), "rev-parse", "HEAD"]).stdout.strip()
        remote = run(["git", "--git-dir", str(self.fx.remote), "for-each-ref"]).stdout

        out = self.sweep()

        self.assertFalse(path.exists(), out)
        self.assertEqual(run(["git", "-C", str(self.fx.repo), "rev-parse", "refs/heads/exp"]).stdout.strip(), head)
        self.assertEqual(run(["git", "--git-dir", str(self.fx.remote), "for-each-ref"]).stdout, remote)
        place = self.place("exp")
        self.assertEqual(self.hashes(place), before)
        self.assertEqual(os.readlink(place / "model" / "log" / "latest"), "run1")
        record = json.loads((place / RESULTS.RECORD).read_text())
        self.assertEqual((record["state"], record["worktree"], record["branch"], record["head"], record["method"]),
                         ("removed", str(path), "exp", head, "rename"))
        self.assertEqual(sorted(row["path"] for row in record["files"]),
                         ["model/log/latest", "model/log/run1/best.pth", "model/log/run1/epochs.jsonl", "top.pth"])
        audit = json.loads(self.fx.audit.read_text())
        self.assertEqual((audit["merged"], audit["results_to"], audit["results_files"]), (False, str(place), 4))
        # The printed command makes the folder again, on its branch; a second pass leaves both alone.
        self.assertEqual(run(["sh", "-c", record["recreate"]], check=False).returncode, 0)
        self.assertEqual(run(["git", "-C", str(path), "rev-parse", "HEAD"]).stdout.strip(), head)
        self.sweep()
        self.assertEqual((path.exists(), self.hashes(place)), (True, before))

    def test_a_folder_no_job_names_goes_from_the_usual_place_only(self):
        path, outside = self.tree("by-command", named=False), self.root / "elsewhere" / "by-command-2"
        run(["git", "-C", str(self.fx.repo), "worktree", "add", "-q", "-b", "by-command-2", str(outside), "main"])
        self.age(outside)
        self.sweep()
        self.assertTrue(path.exists())  # no job of this host ever ran in this repository
        with self.jobs.open("a") as jobs:
            jobs.write(BASE.DailySweepTests.row(self, self.fx.repo) + "\n")
        before = self.hashes(path)
        self.assertEqual([row[:2] for row in self.preview()[:-1]], [["remove", str(path)]])
        self.sweep()
        self.assertEqual((path.exists(), outside.exists()), (False, True))
        self.assertEqual(self.hashes(self.place("by-command")), before)

    def test_a_merged_worktree_with_weights_goes_the_same_way(self):
        path = self.tree("merged", merged=True)
        before = self.hashes(path)
        self.sweep()
        self.assertEqual((path.exists(), self.hashes(self.place("merged"))), (False, before))

    def test_local_main_ahead_does_not_hold_a_merged_folder_in_the_usual_place(self):
        path = self.tree("merged", merged=True, results=False)
        by_apply = self.tree("by-apply", merged=True, results=False)
        explicit = self.tree("explicit", merged=True, results=False)
        outside = self.root / "elsewhere" / "outside"
        run(["git", "-C", str(self.fx.repo), "worktree", "add", "-q", "-b", "outside", str(outside), "main"])
        run(["git", "-C", str(self.fx.repo), "commit", "--allow-empty", "-qm", "local only"])
        for folder in (path, by_apply, explicit, outside):
            self.age(folder)

        self.assertIn(["remove", str(path), "merged"], self.preview())
        self.assertIn("reasons=integration-not-pushed\n", self.fx.cleanup(outside, apply=True).stdout)
        self.assertIn("reasons=integration-not-pushed\n",
                      self.fx.cleanup(explicit, apply=True, integration_ref="main").stdout)
        self.assertIn("status=removed\n", self.fx.cleanup(by_apply, apply=True).stdout)
        self.sweep()
        self.assertEqual((path.exists(), by_apply.exists(), outside.exists()), (False, False, True))

    def test_disposable_entries_go_without_creating_a_raw_data_place(self):
        path = self.tree("disposable", results=False)
        external = self.root / "external"
        external.mkdir()
        (external / "still-here").write_bytes(b"outside")
        (path / "node_modules").symlink_to(external)
        (path / "links").mkdir()
        (path / "links" / "existing").symlink_to(external / "still-here")
        (path / "links" / "dangling").symlink_to("../../../external/missing")
        byte_target = os.fsdecode(b"../../../external/\xff-missing")
        (path / "links" / "byte-target").symlink_to(byte_target)
        for directory in ("empty/nested", "demo.egg-info", ".next", ".agent_runtime"):
            (path / directory).mkdir(parents=True)
        for rel in ("build.tsbuildinfo", "demo.egg-info/PKG-INFO", ".next/bundle.js", ".agent_runtime/.gitignore"):
            (path / rel).write_text("generated\n")
        (path / "package.json").write_text("{}\n")
        run(["git", "-C", str(path), "add", "package.json"])
        run(["git", "-C", str(path), "commit", "-qm", "track the package manifest"])
        for entry in path.rglob("*"):
            if entry.name != ".git":
                os.utime(entry, (0, 0), follow_symlinks=False)
        self.age(path)

        roots = (self.fx.repo, self.fx.wt_root, self.fx.remote, self.raw, external)
        before = everything(*roots)
        self.assertIn(["remove", str(path), "unmerged"], self.preview())
        self.assertEqual(everything(*roots), before)
        self.sweep()

        self.assertFalse(path.exists())
        self.assertEqual(list(self.raw.iterdir()), [])
        self.assertEqual((external / "still-here").read_bytes(), b"outside")
        self.assertFalse((external / "missing").exists())
        audit = json.loads(self.fx.audit.read_text())
        self.assertEqual({row["path"]: row["link"] for row in audit["discarded_links"]}, {
            "node_modules": str(external), "links/existing": str(external / "still-here"),
            "links/dangling": "../../../external/missing", "links/byte-target": byte_target})
        self.assertNotIn("results_to", audit)

    def test_a_mixed_result_directory_and_internal_links_are_moved_intact(self):
        path = self.tree("mixed")
        external = self.root / "missing"
        log = path / "model" / "log"
        (log / "outside").symlink_to(external)
        (log / "empty").mkdir()
        (path / "inside.tsbuildinfo").symlink_to("top.pth")
        (path / "links").mkdir()
        (path / "links" / "outside").symlink_to(external)
        (path / ".next").mkdir()  # without a tracked package manifest, it counts as results
        (path / ".next" / "run.bin").write_bytes(b"run")
        (path / ".agent_runtime").mkdir()
        (path / ".agent_runtime" / ".gitignore").touch()
        (path / ".agent_runtime" / "run.bin").write_bytes(b"run")
        for directory in ("build", "out", "dist"):
            (path / directory).mkdir()
            (path / directory / "run.bin").write_bytes(b"run")
        for entry in path.rglob("*"):
            if entry.name != ".git":
                os.utime(entry, (0, 0), follow_symlinks=False)
        self.age(path)
        before = self.hashes(path)

        self.sweep()

        place = self.place(path.name)
        self.assertEqual(self.hashes(place), before)
        self.assertTrue((place / "model" / "log" / "empty").is_dir())
        self.assertEqual(os.readlink(place / "model" / "log" / "outside"), str(external))
        self.assertEqual(os.readlink(place / "inside.tsbuildinfo"), "top.pth")
        for directory in (".next", ".agent_runtime", "build", "out", "dist"):
            self.assertEqual((place / directory / "run.bin").read_bytes(), b"run")
        self.assertFalse((place / "links").exists())
        audit = json.loads(self.fx.audit.read_text())
        self.assertEqual(audit["discarded_links"], [{"path": "links/outside", "link": str(external)}])

    def test_a_repository_without_a_remote_and_a_local_main_ahead_do_not_hold_an_unmerged_folder(self):
        ahead = self.tree("ahead")
        (self.fx.repo / "local.txt").write_text("not pushed\n")
        run(["git", "-C", str(self.fx.repo), "add", "local.txt"])
        run(["git", "-C", str(self.fx.repo), "commit", "-qm", "local only"])
        self.sweep()
        self.assertFalse(ahead.exists())
        alone = self.tree("alone")
        run(["git", "-C", str(self.fx.repo), "remote", "remove", "origin"])
        self.sweep()
        self.assertFalse(alone.exists())
        run(["git", "-C", str(self.fx.repo), "show-ref", "--verify", "refs/heads/alone"])

    def test_installed_packages_go_with_the_folder_only_beside_their_tracked_lock_file(self):
        with_lock, without = self.tree("locked", results=False), self.tree("loose", results=False)
        for path in (with_lock, without):
            (path / "node_modules" / "pkg").mkdir(parents=True)
            (path / "node_modules" / "pkg" / "index.js").write_text("x\n")
            (path / "node_modules" / ".package-lock.json").write_text("{}\n")
            for item in (path / "node_modules").rglob("*"):
                os.utime(item, (0, 0))
        (with_lock / "package-lock.json").write_text("{}\n")
        run(["git", "-C", str(with_lock), "add", "package-lock.json"])
        run(["git", "-C", str(with_lock), "commit", "-qm", "lock"])
        self.age(with_lock)
        self.age(without)
        self.sweep()
        self.assertEqual((with_lock.exists(), without.exists()), (False, False))
        self.assertFalse(self.place("locked").exists())
        self.assertTrue((self.place("loose") / "node_modules/pkg/index.js").is_file())

    def test_a_detached_folder_goes_only_when_a_branch_holds_its_commit(self):
        held, loose = self.tree("held"), self.tree("loose")
        for path in (held, loose):
            run(["git", "-C", str(path), "checkout", "-q", "--detach"])
        (loose / "more.txt").write_text("more\n")
        run(["git", "-C", str(loose), "add", "more.txt"])
        run(["git", "-C", str(loose), "commit", "-qm", "on no branch"])
        self.age(held)
        self.age(loose)
        before = self.hashes(loose)
        out = self.sweep()
        self.assertFalse(held.exists())
        self.assert_kept(loose, before, "reasons=commit-without-branch", out=out)


class Stays(Case):
    def test_what_is_in_use_unfinished_or_changed_stays_with_its_results(self):
        runs = self.root / "runs"
        runs.mkdir()
        self.configure(runs)
        names = ("busy", "running", "open-route", "dirty", "recent")
        trees = {name: self.tree(name, days=1 if name == "recent" else 4) for name in names}
        actor = subprocess.Popen(["sleep", "300"], cwd=trees["busy"])
        self.addCleanup(actor.wait)
        self.addCleanup(actor.kill)
        (runs / "far-run").mkdir()
        (runs / "far-run" / "meta.json").write_text(json.dumps({"cwd": str(trees["running"]), "command": ["python"]}))
        (trees["dirty"] / "source.txt").write_text("edited\n")
        before = {name: self.hashes(path) for name, path in trees.items()}
        import worker_home_retention
        real = worker_home_retention._route_evidence

        def evidence(jobs, meta):
            return ("open", 0, "") if meta.get("attempt_id") == "att-open-route" else real(jobs, meta)

        with mock.patch.object(worker_home_retention, "_route_evidence", side_effect=evidence):
            out = self.sweep()
        for name, reason in (("busy", "active-process"), ("running", "active-run"),
                             ("open-route", "retained-work"), ("dirty", "dirty"), ("recent", None)):
            with self.subTest(name):
                self.assert_kept(trees[name], before[name], reason and f"reasons={reason}\n", out=out)
        # By hand, the same rule: an unmerged folder changed lately is refused.
        self.assertIn("reasons=ignored-files,unmerged\n", self.fx.cleanup(trees["recent"], apply=True).stdout)

    def far_gpu(self, *processes):
        """An `ssh` that answers the real probe of the configured server with these GPU processes."""
        payload = {"hostname": "far", "observed_at": time.time(), "unmatched_processes": [], "gpus": [
            {"index": 0, "uuid": "GPU-1", "name": "GPU", "processes": list(processes)}]}
        (self.root / "bin").mkdir()
        ssh = self.root / "bin" / "ssh"
        ssh.write_text(f"#!/bin/sh\ncat > /dev/null\necho asked >> {self.root}/asked\n"
                       f"cat {self.root}/payload\n")
        ssh.chmod(0o755)
        (self.root / "payload").write_text(json.dumps(payload) + "\n")
        os.environ["PATH"] = str(ssh.parent) + os.pathsep + os.environ["PATH"]

    def test_what_another_server_still_uses_stays_and_the_preview_says_which(self):
        """The folder, HEAD and index are four days old in each, and no job of this host names a run there."""
        runs = self.root / "runs"
        runs.mkdir()
        self.configure(runs)
        pairs = {name: (self.tree(name), self.tree(name + "-longer")) for name in ("written", "route", "record", "gpu", "gpu-arg")}
        os.utime(pairs["written"][0] / "model" / "log" / "run1" / "best.pth")
        records = self.fx.repo / ".agent_reports"
        (records / ".runtime" / "routes").mkdir(parents=True)
        (records / "resource-runs").mkdir()
        with (self.fx.repo / ".git" / "info" / "exclude").open("a") as handle:
            handle.write(".agent_reports/\n")

        def route(route_id, cwd, *, ended):
            (records / ".runtime" / "routes" / f"{route_id}.json").write_text(json.dumps({"cwd": str(cwd)}))
            if ended:
                (records / ".runtime" / "routes" / f"{route_id}.outcome.json").write_text("{}")

        route("rt-aa", pairs["route"][0], ended=False)
        route("rt-bb", pairs["written"][1], ended=True)
        for run_id, tree, status in (("run-a", pairs["record"][0], "working"), ("run-b", pairs["gpu"][1], "finished")):
            (records / "resource-runs" / f"{run_id}.json").write_text(json.dumps(
                {"run_id": run_id, "status": status, "output_dir": str(tree / "model" / "log")}))
        self.far_gpu({"pid": 41, "cwd": str(pairs["gpu"][0] / "model"), "command": "python train.py"},
                     {"pid": 42, "cwd": "/", "command": f"python {pairs['gpu-arg'][0]}/train.py --epochs 3"})
        why = {"written": "ignored-files (written-lately: model/log/run1/best.pth)", "route": "open-project-route (rt-aa)",
               "record": "unfinished-run-record (run-a)", "gpu": "active-gpu-process (far pid 41)",
               "gpu-arg": "active-gpu-process (far pid 42)"}

        said = {Path(row[1]).name: row for row in self.preview()[:-1]}
        self.assertEqual({name: said[name][:1] + said[name][2:] for name in why},
                         {name: ["keep", reason] for name, reason in why.items()})
        self.assertEqual({said[name + "-longer"][0] for name in why}, {"remove"})
        self.assertEqual((self.root / "asked").read_text().split(), ["asked"])  # once for all ten folders
        before = {name: self.hashes(pairs[name][0]) for name in why}
        self.sweep()
        self.assertEqual({name: self.hashes(pairs[name][0]) for name in why}, before)
        self.assertEqual([name for name in why if pairs[name][1].exists()], [])

    def test_records_that_cannot_be_read_keep_the_folder_and_a_silent_server_does_not(self):
        runs = self.root / "runs"
        runs.mkdir()
        self.configure(runs)
        self.far_gpu()
        (self.root / "payload").unlink()  # the server answers nothing
        path = self.tree("exp")
        routes = self.fx.repo / ".agent_reports" / ".runtime" / "routes"
        routes.mkdir(parents=True)
        (routes / "rt-cc.json").write_text('{"cwd": ')
        before = self.hashes(path)
        out = self.sweep()
        self.assert_kept(path, before, "reasons=run-scan-unavailable\n", out=out)
        self.assertIn(f"stays={routes / 'rt-cc.json'}: ", out)
        (routes / "rt-cc.outcome.json").write_text("{}")
        self.sweep()
        self.assertFalse(path.exists())

    def test_a_taken_place_and_a_file_that_looks_secret_keep_the_folder(self):
        taken, secret, nested = self.tree("taken"), self.tree("secret"), self.tree("nested")
        (self.place("taken")).mkdir(parents=True)
        (self.place("taken") / "mine.txt").write_text("someone's\n")
        (secret / "model" / "log" / "hf_token.txt").write_text("not a real one\n")
        run(["git", "init", "-q", str(nested / "model" / "log" / "clone")])
        before = {path: self.hashes(path) for path in (taken, secret, nested)}
        out = self.sweep()
        self.assertEqual([path.exists() for path in before], [True] * 3)
        self.assertEqual({path: self.hashes(path) for path in before}, before)
        self.assertEqual([item.name for item in self.place("taken").iterdir()], ["mine.txt"])
        for why in ("place-taken: ", "secret-looking-file: model/log/hf_token.txt",
                    "nested-repository: model/log/clone/.git"):
            self.assertIn(f"stays={why}", out)

    def test_names_that_look_secret(self):
        for name in (".env", ".env.local", "env", "env.production", "prod.env", "id_rsa", "server.pem", "api_key.json", "token",
                     "access_token.txt", "credentials.json", ".netrc", "auth.json"):
            self.assertTrue(RESULTS.looks_secret(name), name)
        for name in ("best.pth", "tokenizer.json", "speaker_token.pth", "epochs.jsonl", "keys.npy"):
            self.assertFalse(RESULTS.looks_secret(name), name)
        self.assertFalse(RESULTS.looks_secret("log_speaker_token", folder=True))

    def test_env_names_keep_the_worktree(self):
        trees = {}
        for name, rel in (("plain-env", "env"), ("dotted-env", "log/env.production"),
                          ("env-in-cache", "demo.egg-info/env")):
            path = self.tree(name, results=False)
            secret = path / rel
            secret.parent.mkdir(parents=True, exist_ok=True)
            secret.write_text("fixture only\n")
            os.utime(secret, (0, 0))
            self.age(path)
            trees[path] = rel

        rows = self.preview()
        out = self.sweep()

        for path, rel in trees.items():
            self.assertIn(["keep", str(path), f"ignored-files (secret-looking-file: {rel})"], rows)
            self.assertTrue((path / rel).is_file(), out)
        self.assertEqual(list(self.raw.iterdir()), [])

    def test_too_many_files_are_not_moved(self):
        path = self.tree("many")
        before = self.hashes(path)
        with mock.patch.object(RESULTS, "FILE_LIMIT", 2):
            out = self.sweep()
        self.assert_kept(path, before, "stays=more-than-2-files", out=out)

    def test_a_failure_while_moving_puts_everything_back(self):
        path = self.tree("exp")
        before, whole = self.hashes(path), everything(path)
        rename = os.rename

        def failing(source, target):
            if str(source) == str(path / "top.pth"):
                raise PermissionError(errno.EACCES, "refused")
            return rename(source, target)

        with mock.patch.object(RESULTS.os, "rename", side_effect=failing):
            out = self.sweep()
        self.assert_kept(path, before, "reasons=fresh-evidence-or-remove-error", out=out)
        # The folder's own times are back too, so tomorrow's pass does not take it for a used one.
        self.assertEqual(os.stat(path).st_mtime_ns, whole[str(path)][2])
        self.sweep()
        self.assertEqual((path.exists(), self.hashes(self.place("exp"))), (False, before))

    def test_a_removal_that_git_refuses_puts_everything_back(self):
        path = self.tree("exp")
        before, real = self.hashes(path), CLEANUP.run

        def refusing(argv, **kwargs):
            if argv[3:5] == ["worktree", "remove"]:
                self.assertEqual(self.hashes(self.place("exp")), before)
                return subprocess.CompletedProcess(argv, 1, "", "refused")
            return real(argv, **kwargs)

        with mock.patch.object(CLEANUP, "run", side_effect=refusing):
            out = self.sweep()
        self.assert_kept(path, before, "reasons=remove-failed", out=out)

    def test_a_process_that_arrives_during_the_move_keeps_the_folder(self):
        path = self.tree("exp")
        before, move, actors = self.hashes(path), RESULTS.move, []

        def moving(*args, **kwargs):
            done = move(*args, **kwargs)
            actors.append(subprocess.Popen(["sleep", "300"], cwd=path))
            return done

        with mock.patch.object(RESULTS, "move", side_effect=moving):
            out = self.sweep()
        for actor in actors:
            actor.kill()
            actor.wait()
        self.assertEqual(len(actors), 1)
        self.assert_kept(path, before, "reasons=active-process", out=out)


class WithoutRawDataFolder(Case):
    RAW = False

    def test_results_stay_where_there_is_no_raw_data_folder(self):
        path, bare = self.tree("exp"), self.tree("bare", results=False)
        generated = bare / "build.tsbuildinfo"
        generated.write_text("cache")
        self.age(bare)
        before = self.hashes(path)
        out = self.sweep()
        self.assert_kept(path, before, "stays=raw-data-root-not-configured", out=out)
        self.assertFalse(bare.exists())  # nothing to move, nothing to wait for
        self.configure()  # named, but not there
        self.assertIn("stays=raw-data-root-root-unusable", self.sweep())
        self.assert_kept(path, before)


class OtherFileSystem(Case):
    """`os.rename` answers EXDEV, as between two disks; the copy, the comparison and the removal are the real ones."""

    def setUp(self):
        super().setUp()
        rename = os.rename

        def across(source, target):
            if str(source).startswith(str(self.fx.wt_root)) != str(target).startswith(str(self.fx.wt_root)):
                raise OSError(errno.EXDEV, "Invalid cross-device link")
            return rename(source, target)

        patch = mock.patch.object(RESULTS.os, "rename", side_effect=across)
        patch.start()
        self.addCleanup(patch.stop)

    def test_results_are_copied_and_compared_before_the_originals_go(self):
        path = self.tree("exp")
        (path / "model" / "log" / "latest").symlink_to("run1")
        outside = path / "node_modules"
        outside.symlink_to(self.root / "external")
        os.utime(outside, (0, 0), follow_symlinks=False)
        self.age_results(path)
        self.age(path)
        before, mtime = self.hashes(path), os.stat(path / "top.pth").st_mtime_ns
        out = self.sweep()
        self.assertFalse(path.exists(), out)
        place = self.place("exp")
        self.assertEqual(self.hashes(place), before)
        self.assertEqual(os.stat(place / "top.pth").st_mtime_ns, mtime)
        self.assertTrue((place / "model" / "log" / "latest").is_symlink())
        record = json.loads((place / RESULTS.RECORD).read_text())
        self.assertEqual(record["method"], "copy")
        self.assertEqual({row["path"]: row["sha256"] for row in record["files"] if "link" not in row}, before)
        audit = json.loads(self.fx.audit.read_text())
        self.assertEqual(audit["discarded_links"], [{"path": "node_modules", "link": str(self.root / "external")}])

    def test_a_copy_that_does_not_match_keeps_the_original(self):
        path = self.tree("exp")
        before = self.hashes(path)
        with mock.patch.object(RESULTS, "_digest", return_value="0" * 64):
            out = self.sweep()
        self.assert_kept(path, before, "the copy does not match the original", out=out)

    def test_a_result_that_changes_after_its_copy_keeps_the_folder(self):
        path, move = self.tree("exp"), RESULTS.move

        def moving(*args, **kwargs):
            done = move(*args, **kwargs)
            (path / "top.pth").write_bytes(b"trained on")
            return done

        with mock.patch.object(RESULTS, "move", side_effect=moving):
            out = self.sweep()
        self.assertEqual((path / "top.pth").read_bytes(), b"trained on")
        self.assertFalse(self.place("exp").exists())
        self.assertIn("stays=changed-while-moving", out)

    def test_a_full_disk_is_not_filled(self):
        path = self.tree("exp")
        before = self.hashes(path)
        with mock.patch.object(RESULTS, "FREE_SPACE_LEFT", 1 << 62):
            out = self.sweep()
        self.assert_kept(path, before, "not-enough-space", out=out)


class CutOff(Case):
    """The pass ends without any cleanup of its own (power, SIGKILL) and another one runs later."""

    CHILD = """
import importlib.util, os, sys
sys.path.insert(0, {utilities!r})
spec = importlib.util.spec_from_file_location("cleanup", {script!r})
cleanup = importlib.util.module_from_spec(spec); spec.loader.exec_module(cleanup)
import worktree_results as results
rename, copystat, copy = os.rename, results.shutil.copystat, {copy}
def stop(source, target):
    if copy and str(source).startswith({trees!r}) != str(target).startswith({trees!r}):
        raise OSError(18, "Invalid cross-device link")
    rename(source, target)
    if not copy and str(source).startswith({trees!r}):
        os._exit(9)
def stop_copy(source, target, **kwargs):
    copystat(source, target, **kwargs)
    os._exit(9)
results.os.rename = stop
if copy:
    results.shutil.copystat = stop_copy
cleanup.sweep(cleanup.Path({jobs!r}))
"""

    def cut_off(self, *, copy):
        code = self.CHILD.format(utilities=str(ROOT / "utilities"), script=str(BASE.SCRIPT), copy=copy,
                                 trees=str(self.fx.wt_root), jobs=str(self.jobs))
        self.assertEqual(run([sys.executable, "-c", code], check=False).returncode, 9)

    def test_the_next_pass_puts_a_half_done_move_back_and_goes_on(self):
        for name, copy in (("renamed", False), ("copied", True)):
            with self.subTest(name):
                path = self.tree(name)
                before, place = self.hashes(path), self.place(name)
                self.cut_off(copy=copy)
                self.assertTrue(path.exists())
                self.assertEqual({**self.hashes(place), **self.hashes(path)}, before)  # each in one place at least
                self.assertEqual(json.loads((place / RESULTS.RECORD).read_text())["state"], "moving")
                self.assertEqual({RESULTS.moved_path(str(path / rel)) for rel in before},
                                 {str((path if (path / rel).exists() else place) / rel) for rel in before})
                self.sweep()
                self.assertEqual((path.exists(), self.hashes(place)), (False, before))

    def test_a_cut_off_move_goes_back_also_when_the_folder_now_has_to_stay(self):
        path = self.tree("exp")
        before = self.hashes(path)
        self.cut_off(copy=False)
        (path / "source.txt").write_text("edited\n")
        self.assert_kept(path, before, "reasons=dirty", out=self.sweep())

    def test_a_move_another_server_or_a_live_process_is_making_is_left_alone(self):
        path = self.tree("exp")
        self.cut_off(copy=False)
        record = self.place("exp") / RESULTS.RECORD
        row = json.loads(record.read_text())
        for mover in ({"host": "another-server", "pid": 1, "start": "1"}, RESULTS._mover()):
            record.write_text(json.dumps({**row, "mover": mover}))
            now = everything(path, self.place("exp"))
            self.sweep()
            self.assertEqual(everything(path, self.place("exp")), now)


class RunRecords(Case):
    def setUp(self):
        super().setUp()
        import artifact_admission as admission
        import experiment_catalog
        import resource_progress
        self.catalog, self.progress = experiment_catalog, resource_progress
        self.artifacts = self.fx.repo / ".agent_reports"
        self.artifacts.mkdir()
        admission.ensure_root_identity(self.artifacts)
        with (self.fx.repo / ".git" / "info" / "exclude").open("a") as handle:
            handle.write(".agent_reports/\n")

    def shown(self):
        return [run([sys.executable, str(ROOT / "utilities/experiment_catalog.py"), *command,
                     "--artifact-root", str(self.artifacts)]).stdout
                for command in (("status",), ("status", "--json"), ("leaderboard",))]

    def test_records_that_point_into_the_worktree_read_the_same_after_it_is_gone(self):
        path = self.tree("exp")
        log = path / "model" / "log" / "run1"
        rp, now = self.progress, time.time()
        for number in (1, 2):
            samples = [{"split": "validation", "epoch": 3, "metrics": {"wer": 20.0 + number}, "path": str(log / "epochs.jsonl")}]
            record = rp.public_run_record(
                {"run_id": f"run-{number}", "status": "completed", "decision_metric": "wer", "output_dir": str(log)},
                status="completed", started_at=now - 9 * 86400, ended_at=now - 8 * 86400,
                metrics=[{"format": "epochs-jsonl", "path": str(log / "epochs.jsonl"), "keys": ["wer"]}],
                observation={"reached": 3, "total": 3, "unit": "epoch", "at": now - 8 * 86400,
                             "summary": rp.metric_summary(samples, decision_metric="wer", direction="min")})
            self.assertIsNotNone(rp.write_public_run_record(self.artifacts, f"run-{number}", record))
        self.catalog.run_write(self.artifacts, lambda ctx: self.catalog.op_register(ctx, {
            "groups": [{"display_name": "group", "metric": {"key": "wer", "direction": "min"}}],
            "conditions": [{"display_name": f"condition {number}", "group": "group",
                            "refs": {"runs": [{"run_id": f"run-{number}"}], "output_dirs": [str(log)]}}
                           for number in (1, 2)]}))
        files = sorted((self.artifacts / "resource-runs").glob("*.json"))
        written = [(item.read_bytes(), item.stat().st_mtime_ns) for item in files]
        first = rp.read_public_run_record(self.artifacts, "run-1")
        self.assertEqual(first["output_dir"], str(log))
        status, data, board = self.shown()
        self.assertIn("21", board)
        self.assertIn("condition 1", board)

        self.sweep()

        self.assertFalse(path.exists())
        after_status, after_data, after_board = self.shown()
        self.assertEqual((after_status, after_board), (status, board))
        self.assertEqual(self.steady(after_data), self.steady(data))
        self.assertEqual([(item.read_bytes(), item.stat().st_mtime_ns) for item in files], written)
        second = rp.read_public_run_record(self.artifacts, "run-1")
        there = self.place("exp") / "model" / "log" / "run1"
        self.assertEqual((second["output_dir"], second["metrics"][0]["path"]), (str(there), str(there / "epochs.jsonl")))
        self.assertTrue(Path(second["metrics"][0]["path"]).is_file())
        self.assertEqual({key: value for key, value in second.items() if key not in ("output_dir", "metrics", "metric_summary")},
                         {key: value for key, value in first.items() if key not in ("output_dir", "metrics", "metric_summary")})

    @staticmethod
    def steady(text):
        """Without the lines the clock alone changes between two reads."""
        return [line for line in json.dumps(json.loads(text), indent=1, sort_keys=True).splitlines()
                if "age_seconds" not in line and "generated_at" not in line]

    def test_only_a_missing_path_with_its_own_record_is_answered_from_the_new_place(self):
        path = self.tree("exp")
        weight = str(path / "top.pth")
        self.assertEqual(RESULTS.moved_path(weight), weight)
        self.sweep()
        self.assertEqual(RESULTS.moved_path(weight), str(self.place("exp") / "top.pth"))
        for other in (str(path / "never.pth"), str(self.fx.wt_root / "else" / "top.pth"), "relative-wt/a/b",
                      str(self.root / "other-wt" / "exp" / "top.pth")):
            self.assertEqual(RESULTS.moved_path(other), other)

    def test_a_later_request_is_told_the_branch_and_the_results(self):
        import work_start
        path, bare = self.tree("exp"), self.tree("bare", results=False)
        self.assertEqual(work_start.work_folder_gone(str(path), self.jobs), work_start.WORK_FOLDER_GONE)
        self.sweep()
        said = work_start.work_folder_gone(str(path), self.jobs)
        command = f"git -C {self.fx.repo} worktree add {path} exp"
        self.assertTrue(said.startswith(work_start.WORK_FOLDER_GONE))
        self.assertIn(f"`{command}`", said)
        self.assertIn(f"Its results are in {self.place('exp')}.", said)
        self.assertNotIn("results are in", work_start.work_folder_gone(str(bare), self.jobs))
        self.fx.audit.unlink()  # removed by another server: the record beside the results still says it
        self.assertEqual(work_start.work_folder_gone(str(path), self.jobs), said)


class Preview(Case):
    def test_the_preview_names_what_the_pass_then_does_and_writes_nothing(self):
        trees = {name: self.tree(name, merged=name == "merged") for name in ("exp", "merged", "secret", "dirty")}
        trees["recent"] = self.tree("recent", days=1)
        trees["bare"] = self.tree("bare", results=False)
        (trees["secret"] / "model" / "log" / ".env").write_text("X=1\n")
        (trees["dirty"] / "notes.txt").write_text("unfinished\n")
        self.age(trees["dirty"])
        # The remote's main moved since this repository last looked.
        self.fx.merge_and_push_from_clone("exp")
        run(["git", "--git-dir", str(self.fx.remote), "branch", "-D", "exp"])
        roots = (self.fx.repo, self.fx.wt_root, self.fx.remote, self.raw)
        before = everything(*roots)

        rows = self.preview()
        one = self.fx.cleanup(trees["merged"]).stdout

        self.assertEqual(everything(*roots), before)
        self.assertIn("status=eligible\n", one)
        self.assertIn("results_files=3\nresults_bytes=", one)
        self.assertIn(f"results_to={self.place('merged')}\n", one)
        total = rows.pop()
        self.assertEqual(total[:1] + total[1].split(",")[:2], ["total", "remove 3", " keep 3"])
        self.assertIn("move 6 files", total[1])
        said = {Path(row[1]).name: row for row in rows}
        self.assertEqual({name: row[0] for name, row in said.items()},
                         {"exp": "remove", "merged": "remove", "bare": "remove",
                          "secret": "keep", "dirty": "keep", "recent": "keep"})
        self.assertEqual(said["exp"][2], "merged")
        self.assertRegex(said["merged"][3], rf"^3 files, 70\.\d KB -> {self.place('merged')}$")
        self.assertEqual((said["dirty"][2], said["recent"][2]), ("dirty", "recently-changed"))
        self.assertEqual(said["secret"][2], "ignored-files (secret-looking-file: model/log/.env)")

        self.sweep()
        self.assertEqual({name: "keep" if path.exists() else "remove" for name, path in trees.items()},
                         {name: row[0] for name, row in said.items()})

    def test_the_daily_list_only_checks(self):
        done = run([str(BASE.SCRIPT), "--apply", "--daily", "--jobs", str(self.jobs)], cwd=self.root, check=False)
        self.assertEqual(done.returncode, 2)
        self.assertIn("--daily only checks", done.stderr)


if __name__ == "__main__":
    unittest.main()
