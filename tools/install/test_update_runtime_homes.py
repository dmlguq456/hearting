#!/usr/bin/env python3
"""Managed update reads the user's runtime homes and lets a skipped runtime catch up.

A registered worker masks its own config home (`CLAUDE_CONFIG_DIR`/`CODEX_HOME`)
with a private home its builder marks with `worker-home.json`. An update run
there used to read that private home, skip Claude as `missing`, and leave the
user's Claude on the old release, labelled `foreign` by every later update.
"""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])

import hashlib
import json
import shutil
import tarfile
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import distribution  # noqa: E402

# The release's activation records, per runtime, the home this environment
# resolves and whether it still ran as a worker.
ACTIVATE = r"""#!/bin/sh
set -eu
shift 2
runtimes=""
source=""
while [ $# -gt 0 ]; do
  case "$1" in
    --runtime) runtimes="$runtimes $2"; shift 2 ;;
    --source) source="$2"; shift 2 ;;
    *) shift ;;
  esac
done
for runtime in $runtimes; do
  case "$runtime" in
    claude) home="${CLAUDE_CONFIG_DIR:-$HOME/.claude}" ;;
    codex) home="${CODEX_HOME:-$HOME/.codex}" ;;
    *) home="${XDG_CONFIG_HOME:-$HOME/.config}/opencode" ;;
  esac
  mkdir -p "$home/.harness"
  printf '{"mode": "packaged", "source_root": "%s", "worker": "%s", "pin": "%s"}\n' \
    "$source" "${HEARTING_WORKER_HOME:-}" "${HEARTING_MODEL_CONFIG_HOME:-}" \
    > "$home/.harness/activation.json"
done
printf '{"runtimes": []}\n'
"""


class UpdateRuntimeHomesTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.home = self.root / "home"
        self.data_root = self.root / "xdg-data/hearting"
        self.releases = self.data_root / "releases"
        self.env = {
            "HOME": str(self.home),
            "XDG_DATA_HOME": str(self.root / "xdg-data"),
            "XDG_STATE_HOME": str(self.root / "xdg-state"),
            "XDG_CONFIG_HOME": str(self.root / "xdg-config"),
            "HARNESS_BIN_DIR": str(self.home / ".local/bin"),
            "HEARTING_FIXTURE_ROOT": str(self.root),
        }
        for name in ("CLAUDE_CONFIG_DIR", "CODEX_HOME", "HEARTING_WORKER_HOME",
                     "HEARTING_MODEL_CONFIG_HOME", "HARNESS_DATA_ROOT", "HARNESS_STATE_ROOT"):
            self.env[name] = ""
        self.claude = self.home / ".claude"
        self.codex = self.home / ".codex"
        self.opencode = self.root / "xdg-config/opencode"
        self.archives = {}

    # -- fixture ---------------------------------------------------------
    def release(self, version):
        """Publish `version` as an archive; an installed one is also unpacked."""
        package = self.root / "packages" / version / "hearting"
        for relative in distribution.REQUIRED_RELEASE_FILES:
            path = package / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(f"{version}\n" if relative == "RELEASE_VERSION" else "# fixture\n")
        (package / "tools/install/harness.sh").write_text(ACTIVATE)
        archive = self.root / "packages" / f"{version}.tar.gz"
        with tarfile.open(archive, "w:gz") as bundle:
            bundle.add(package, arcname="hearting")
        self.archives[version] = (archive, hashlib.sha256(archive.read_bytes()).hexdigest())
        return package

    def install(self, version):
        """A managed install at `version`, as an earlier update leaves it."""
        package = self.release(version)
        root = self.releases / version
        root.parent.mkdir(parents=True, exist_ok=True)
        shutil.copytree(package, root)
        (root / ".hearting-release.json").write_text(json.dumps(
            {"schema": 1, "version": version, "archive_sha256": self.archives[version][1]}))
        current = self.data_root / "current"
        if current.is_symlink():
            current.unlink()
        current.symlink_to(root)
        bin_dir = self.home / ".local/bin"
        bin_dir.mkdir(parents=True, exist_ok=True)
        for name in ("hearting", "harness"):
            link = bin_dir / name
            if not link.is_symlink():
                link.symlink_to(current / "tools/install/harness.sh")
        for name, relative in distribution.TOOL_LAUNCHERS:
            link = bin_dir / name
            if not link.is_symlink():
                link.symlink_to(current / relative)
        state = self.root / "xdg-state/hearting/distribution.json"
        state.parent.mkdir(parents=True, exist_ok=True)
        state.write_text(json.dumps({
            "schema": distribution.STATE_SCHEMA,
            "repository": distribution.DEFAULT_REPOSITORY,
            "version": version,
            "archive_sha256": self.archives[version][1],
            "release_root": str(root),
            "runtimes": list(distribution.RUNTIMES),
            "channel": "stable",
        }))
        return root

    def activate(self, home, source, mode="packaged"):
        path = Path(home) / ".harness/activation.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"mode": mode, "source_root": str(source)}))

    def activation(self, home):
        path = Path(home) / ".harness/activation.json"
        return json.loads(path.read_text()) if path.is_file() else None

    def worker_home(self, name, replaced, harness="claude"):
        """A worker's private config home, as the worker home builder leaves it."""
        home = self.root / "state/dispatch/homes/workers" / name
        home.mkdir(parents=True)
        key = "codex_config_home" if harness == "codex" else "model_config_home"
        (home / "worker-home.json").write_text(json.dumps(
            {"harness": harness, "schema": 2, key: str(replaced)}))
        return home

    def update(self, version, **env):
        archive, digest = self.archives[version]
        release = {
            "version": version,
            "assets": {distribution.ARCHIVE_NAME: "https://fixture.invalid/a.tar.gz",
                       distribution.CHECKSUM_NAME: "https://fixture.invalid/a.sha256"},
            "metadata_url": "https://fixture.invalid/releases/" + version,
        }
        values = {**self.env, **env}
        with ExitStack() as stack:
            stack.enter_context(mock.patch.dict(os.environ, values))
            for name, value in values.items():
                if value == "":
                    os.environ.pop(name)
            for name, result in (("_release_metadata", release), ("_expected_checksum", digest),
                                 ("_migration_m0_preflight", {}), ("_succeed_dispatch_state", True),
                                 ("_list_refresh_begin", None), ("_model_follow_pass", ([], [])),
                                 ("_reconcile_codex_launcher", {})):
                stack.enter_context(mock.patch.object(distribution, name, return_value=result))
            for name in ("_cleanup_releases", "_cleanup_orphan_source_pycache",
                         "run_dispatch_state_migration"):
                stack.enter_context(mock.patch.object(distribution, name))
            stack.enter_context(mock.patch.object(
                distribution, "_download_archive",
                side_effect=lambda _url, destination, _digest: shutil.copyfile(archive, destination)))
            before = dict(os.environ)
            result = distribution.update(version=version if version != "latest" else None)
            self.assertEqual(dict(os.environ), before, "update leaves its caller's environment as it was")
            return result

    # -- normal, user-chosen and worker-masked config homes ----------------
    def test_a_normal_home_is_updated(self):
        old = self.install("v1.0.0")
        for home in (self.claude, self.codex, self.opencode):
            self.activate(home, old)
        self.release("v2.0.0")
        result = self.update("v2.0.0")
        self.assertEqual((result["status"], result["runtimes"], result["skipped"]),
                         ("updated", ["claude", "codex", "opencode"], {}))
        self.assertEqual(self.activation(self.claude)["source_root"], str(self.releases / "v2.0.0"))

    def test_a_worker_masked_claude_home_updates_the_users_claude(self):
        old = self.install("v1.0.0")
        for home in (self.claude, self.codex, self.opencode):
            self.activate(home, old)
        worker = self.worker_home("claude-owner", self.claude)
        self.release("v2.0.0")
        result = self.update("v2.0.0", CLAUDE_CONFIG_DIR=str(worker), HEARTING_WORKER_HOME=str(worker),
                             HEARTING_MODEL_CONFIG_HOME=str(self.claude))
        self.assertEqual((result["runtimes"], result["skipped"]),
                         (["claude", "codex", "opencode"], {}))
        recorded = self.activation(self.claude)
        self.assertEqual(recorded["source_root"], str(self.releases / "v2.0.0"))
        # The activation ran as the user: no worker marker, no one-harness model pin.
        self.assertEqual((recorded["worker"], recorded["pin"]), ("", ""))
        self.assertEqual(self.activation(self.codex)["pin"], "")
        self.assertFalse((worker / ".harness").exists(), "the worker's own home is not written")

    def test_a_worker_masked_codex_home_inside_a_claude_worker_follows_each_manifest(self):
        claude_custom = self.root / "configs/claude"
        codex_custom = self.root / "configs/codex"
        old = self.install("v1.0.0")
        for home in (claude_custom, codex_custom, self.opencode):
            self.activate(home, old)
        outer = self.worker_home("claude-owner", claude_custom)
        nested = self.worker_home("claude-stage", outer)  # built under the owner's home
        codex_worker = self.worker_home("codex-stage", codex_custom, harness="codex")
        self.release("v2.0.0")
        result = self.update("v2.0.0", CLAUDE_CONFIG_DIR=str(nested), CODEX_HOME=str(codex_worker),
                             HEARTING_WORKER_HOME=str(codex_worker),
                             HEARTING_MODEL_CONFIG_HOME=str(codex_custom))
        self.assertEqual((result["runtimes"], result["skipped"]),
                         (["claude", "codex", "opencode"], {}))
        for home in (claude_custom, codex_custom):
            self.assertEqual(self.activation(home)["source_root"], str(self.releases / "v2.0.0"))
        for home in (outer, nested, codex_worker, self.claude, self.codex):
            self.assertFalse((home / ".harness").exists(), home)

    def test_a_config_dir_the_user_chose_is_kept_isolated(self):
        managed = self.root / "managed-claude"
        isolated = self.root / "isolated-claude"
        old = self.install("v1.0.0")
        for home in (managed, self.claude, self.codex, self.opencode):
            self.activate(home, old)
        self.release("v2.0.0")
        result = self.update("v2.0.0", CLAUDE_CONFIG_DIR=str(managed))
        self.assertEqual(result["skipped"], {})
        self.assertEqual(self.activation(managed)["source_root"], str(self.releases / "v2.0.0"))
        self.assertEqual(self.activation(self.claude)["source_root"], str(old),
                         "an update for another config dir leaves ~/.claude alone")
        # An isolated dir without an activation stays isolated: skipped, nothing escapes.
        self.release("v3.0.0")
        result = self.update("v3.0.0", CLAUDE_CONFIG_DIR=str(isolated))
        self.assertEqual(result["skipped"], {"claude": "missing"})
        self.assertFalse(isolated.exists())
        self.assertEqual(self.activation(self.claude)["source_root"], str(old))

    # -- a runtime left behind catches up -----------------------------------
    def test_the_next_normal_update_catches_up_a_skipped_runtime(self):
        old = self.install("v1.0.0")
        for home in (self.claude, self.codex, self.opencode):
            self.activate(home, old)
        isolated = self.root / "isolated-claude"
        self.release("v2.0.0")
        first = self.update("v2.0.0", CLAUDE_CONFIG_DIR=str(isolated))
        self.assertEqual(first["skipped"], {"claude": "missing"})
        self.assertEqual(self.activation(self.claude)["source_root"], str(old))

        # Same release: the next normal update activates only the runtime left behind.
        again = self.update("v2.0.0")
        self.assertEqual((again["status"], again["runtimes"]), ("repaired", ["claude"]))
        self.assertEqual(self.activation(self.claude)["source_root"], str(self.releases / "v2.0.0"))
        self.assertEqual(self.update("v2.0.0")["status"], "up-to-date")

    def test_a_new_release_takes_a_runtime_from_an_earlier_release_along(self):
        old = self.install("v1.0.0")
        self.install("v1.1.0")
        current = self.releases / "v1.1.0"
        self.activate(self.claude, old)
        self.activate(self.codex, current)
        self.activate(self.opencode, current)
        self.release("v2.0.0")
        result = self.update("v2.0.0")
        self.assertEqual((result["runtimes"], result["skipped"]),
                         (["claude", "codex", "opencode"], {}))
        self.assertEqual(self.activation(self.claude)["source_root"], str(self.releases / "v2.0.0"))

    def test_foreign_and_linked_sources_stay_skipped(self):
        old = self.install("v1.0.0")
        elsewhere = self.root / "elsewhere/hearting"
        self.activate(self.claude, elsewhere)
        self.activate(self.codex, self.root / "checkout", mode="linked")
        self.activate(self.opencode, old)
        self.release("v2.0.0")
        result = self.update("v2.0.0")
        self.assertEqual((result["runtimes"], result["skipped"]),
                         (["opencode"], {"claude": "foreign", "codex": "linked"}))
        self.assertEqual(self.activation(self.claude)["source_root"], str(elsewhere))
        again = self.update("v2.0.0")
        self.assertEqual((again["status"], again["runtimes"]), ("up-to-date", []))

    def test_the_scheduler_bakes_the_users_homes_not_a_workers(self):
        custom = self.root / "configs/codex"
        worker = self.worker_home("claude-owner", self.claude)
        codex_worker = self.worker_home("codex-owner", custom, harness="codex")
        values = {**self.env, "CLAUDE_CONFIG_DIR": str(worker), "CODEX_HOME": str(codex_worker),
                  "HEARTING_WORKER_HOME": str(worker)}
        with mock.patch.dict(os.environ, {k: v for k, v in values.items() if v}, clear=True):
            baked = distribution._scheduler_environment()
        self.assertNotIn("CLAUDE_CONFIG_DIR", baked)
        self.assertEqual(baked["CODEX_HOME"], str(custom))


if __name__ == "__main__":
    unittest.main()
