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
import fixture_env  # noqa: E402

REPO = Path(__file__).resolve().parents[2]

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
        self.env = fixture_env.build_environment(self.root, REPO)
        fixture_env.prepare_environment(self.env)
        # The normal case is the native default: no config dir variable at all.
        for name in ("CLAUDE_CONFIG_DIR", "CODEX_HOME", "HEARTING_WORKER_HOME",
                     "HEARTING_MODEL_CONFIG_HOME", "HARNESS_DATA_ROOT"):
            self.env.pop(name, None)
        self.home = Path(self.env["HOME"])
        self.data_root = Path(self.env["XDG_DATA_HOME"]) / "hearting"
        self.releases = self.data_root / "releases"
        self.bin_dir = Path(self.env["HARNESS_BIN_DIR"])
        self.state = Path(self.env["HARNESS_STATE_ROOT"]) / "distribution.json"
        self.claude = self.home / ".claude"
        self.codex = self.home / ".codex"
        self.opencode = Path(self.env["XDG_CONFIG_HOME"]) / "opencode"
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

    def install(self, *versions):
        """A managed install of `versions`, the last one current, as earlier updates leave it."""
        for version in versions:
            package = self.release(version)
            root = self.releases / version
            root.parent.mkdir(parents=True, exist_ok=True)
            shutil.copytree(package, root)
            (root / ".hearting-release.json").write_text(json.dumps(
                {"schema": 1, "version": version, "archive_sha256": self.archives[version][1]}))
        current = self.data_root / "current"
        current.symlink_to(root)
        self.bin_dir.mkdir(parents=True, exist_ok=True)
        for name in ("hearting", "harness"):
            (self.bin_dir / name).symlink_to(current / "tools/install/harness.sh")
        for name, relative in distribution.TOOL_LAUNCHERS:
            (self.bin_dir / name).symlink_to(current / relative)
        self.state.parent.mkdir(parents=True, exist_ok=True)
        self.state.write_text(json.dumps({
            "schema": distribution.STATE_SCHEMA,
            "repository": distribution.DEFAULT_REPOSITORY,
            "version": version,
            "archive_sha256": self.archives[version][1],
            "release_root": str(root),
            "runtimes": list(distribution.RUNTIMES),
            "channel": "stable",
        }))
        return [self.releases / version for version in versions]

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

    def broken_worker_home(self, name, harness="claude"):
        home = self.worker_home(name, self.home, harness=harness)
        (home / "worker-home.json").write_text("{not json")
        return home

    def v1_opencode_worker(self, replaced):
        """A v1 OpenCode worker home: XDG dirs masked under runtime/, config/opencode linked home."""
        home = self.root / "state/dispatch/homes/workers/opencode-owner"
        home.mkdir(parents=True)
        (home / "worker-home.json").write_text(json.dumps(
            {"harness": "opencode", "schema": 2, "model_config_home": str(replaced)}))
        runtime = home / "runtime"
        for kind in ("data", "cache", "state", "config"):
            (runtime / kind).mkdir(parents=True)
        (runtime / "config/opencode").symlink_to(home)
        env = {
            "XDG_CONFIG_HOME": str(runtime / "config"),
            "XDG_DATA_HOME": str(runtime / "data"),
            "XDG_STATE_HOME": str(runtime / "state"),
            "OPENCODE_CONFIG_DIR": str(home),
            "HEARTING_WORKER_HOME": str(home),
            "HEARTING_MODEL_CONFIG_HOME": str(replaced),
        }
        return home, env

    def update(self, version, **env):
        archive, digest = self.archives[version]
        release = {
            "version": version,
            "assets": {distribution.ARCHIVE_NAME: "https://fixture.invalid/a.tar.gz",
                       distribution.CHECKSUM_NAME: "https://fixture.invalid/a.sha256"},
            "metadata_url": "https://fixture.invalid/releases/" + version,
        }
        with ExitStack() as stack:
            stack.enter_context(mock.patch.dict(os.environ, {**self.env, **env}, clear=True))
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
        old, = self.install("v1.0.0")
        for home in (self.claude, self.codex, self.opencode):
            self.activate(home, old)
        self.release("v2.0.0")
        result = self.update("v2.0.0")
        self.assertEqual((result["status"], result["runtimes"], result["skipped"]),
                         ("updated", ["claude", "codex", "opencode"], {}))
        self.assertEqual(self.activation(self.claude)["source_root"], str(self.releases / "v2.0.0"))

    def test_a_worker_masked_claude_home_updates_the_users_claude(self):
        old, = self.install("v1.0.0")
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
        self.assertIsNone(self.activation(worker), "the worker's own home is not written")

    def test_a_worker_masked_codex_home_inside_a_claude_worker_follows_each_manifest(self):
        claude_custom = self.root / "configs/claude"
        codex_custom = self.root / "configs/codex"
        old, = self.install("v1.0.0")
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
            self.assertIsNone(self.activation(home), home)

    def test_a_config_dir_the_user_chose_is_kept_isolated(self):
        managed = self.root / "managed-claude"
        isolated = self.root / "isolated-claude"
        old, = self.install("v1.0.0")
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
        old, = self.install("v1.0.0")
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

    def test_the_next_update_of_the_same_release_follows_a_changed_language(self):
        root, = self.install("v1.0.0")
        for home in (self.claude, self.codex, self.opencode):
            self.activate(home, root)
        path = self.claude / ".harness/activation.json"
        line = "Hearting notice — there is news of work this window gave out"
        path.write_text(json.dumps({**json.loads(path.read_text()), "managed_config": {"claude_hooks": {
            "Stop": [{"matcher": "*", "hooks": [{"type": "command", "command": "x", "rewakeSummary": line}]}]}}}))
        self.assertEqual(self.update("v1.0.0", FLEET_NOW_LANG="en")["status"], "up-to-date")
        again = self.update("v1.0.0", FLEET_NOW_LANG="ko")
        self.assertEqual((again["status"], again["runtimes"]), ("repaired", ["claude"]))

    def test_a_new_release_takes_a_runtime_from_an_earlier_release_along(self):
        old, current = self.install("v1.0.0", "v1.1.0")
        self.activate(self.claude, old)
        self.activate(self.codex, current)
        self.activate(self.opencode, current)
        self.release("v2.0.0")
        result = self.update("v2.0.0")
        self.assertEqual((result["runtimes"], result["skipped"]),
                         (["claude", "codex", "opencode"], {}))
        self.assertEqual(self.activation(self.claude)["source_root"], str(self.releases / "v2.0.0"))

    def test_foreign_and_linked_sources_stay_skipped(self):
        old, = self.install("v1.0.0")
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

    # -- a v1 OpenCode worker masks the XDG homes ---------------------------
    def test_a_v1_opencode_worker_updates_the_users_opencode_and_data_root(self):
        old, = self.install("v1.0.0")
        for home in (self.claude, self.codex, self.opencode):
            self.activate(home, old)
        worker, masked = self.v1_opencode_worker(self.opencode)
        self.release("v2.0.0")
        result = self.update("v2.0.0", **masked)
        self.assertEqual((result["runtimes"], result["skipped"]),
                         (["claude", "codex", "opencode"], {}))
        recorded = self.activation(self.opencode)
        self.assertEqual(recorded["source_root"], str(self.releases / "v2.0.0"))
        self.assertEqual((recorded["worker"], recorded["pin"]), ("", ""))
        self.assertIsNone(self.activation(worker), "the worker's own home is not written")
        # The new release is staged under the user's data root, not the worker's.
        self.assertTrue((self.releases / "v2.0.0").is_dir())
        self.assertEqual((self.data_root / "current").resolve(),
                         (self.releases / "v2.0.0").resolve())
        self.assertFalse((worker / "runtime/data/hearting").exists())

    def test_the_scheduler_bakes_the_users_xdg_homes_behind_a_v1_opencode_worker(self):
        worker, masked = self.v1_opencode_worker(self.opencode)
        values = {**self.env, **masked}
        with mock.patch.dict(os.environ, values, clear=True):
            baked = distribution._scheduler_environment()
        self.assertEqual(baked["XDG_CONFIG_HOME"], self.env["XDG_CONFIG_HOME"])
        self.assertEqual(baked["XDG_DATA_HOME"], self.env["XDG_DATA_HOME"])
        self.assertNotIn("OPENCODE_CONFIG_DIR", baked)

    # -- a broken worker manifest must not fall back to the default home ----------
    def test_a_broken_worker_manifest_falls_back_to_the_pin_not_the_default(self):
        custom = self.root / "configs/claude-custom"
        custom.mkdir(parents=True)
        legacy = self.worker_home("legacy-owner", custom)
        (legacy / "worker-home.json").write_text(json.dumps({"harness": "claude", "schema": 1}))
        broken = self.root / "state/dispatch/homes/workers/broken-owner"
        broken.mkdir(parents=True)
        (broken / "worker-home.json").write_text("{not json")
        first = self.root / "state/dispatch/homes/workers/cycle-a"
        second = self.root / "state/dispatch/homes/workers/cycle-b"
        first.mkdir(parents=True)
        second.mkdir(parents=True)
        (first / "worker-home.json").write_text(json.dumps({"model_config_home": str(second)}))
        (second / "worker-home.json").write_text(json.dumps({"model_config_home": str(first)}))
        unmarked = self.root / "state/dispatch/homes/workers/unmarked-owner"
        unmarked.mkdir(parents=True)
        for worker in (legacy, broken, first, unmarked):
            with self.subTest(worker=worker.name):
                env = {**self.env, "CLAUDE_CONFIG_DIR": str(worker),
                       "HEARTING_WORKER_HOME": str(worker),
                       "HEARTING_MODEL_CONFIG_HOME": str(custom)}
                restored = distribution._user_environment(env)
                self.assertEqual(restored.get("CLAUDE_CONFIG_DIR"), str(custom))

    def test_a_broken_worker_manifest_without_a_usable_pin_keeps_the_worker_home(self):
        worker = self.worker_home("legacy-owner", self.claude)
        (worker / "worker-home.json").write_text(json.dumps({"harness": "claude", "schema": 1}))
        for pin in (None, str(worker), str(self.root / "no-such-home")):
            with self.subTest(pin=pin):
                env = {**self.env, "CLAUDE_CONFIG_DIR": str(worker),
                       "HEARTING_WORKER_HOME": str(worker)}
                if pin is not None:
                    env["HEARTING_MODEL_CONFIG_HOME"] = pin
                restored = distribution._user_environment(env)
                self.assertEqual(restored.get("CLAUDE_CONFIG_DIR"), str(worker),
                                 "no usable pin keeps the worker home instead of the default")

    def test_a_broken_manifest_update_writes_the_pinned_home_not_the_default(self):
        custom = self.root / "configs/claude-custom"
        custom.mkdir(parents=True)
        old, = self.install("v1.0.0")
        for home in (custom, self.claude, self.codex, self.opencode):
            self.activate(home, old)
        worker = self.worker_home("legacy-owner", custom)
        (worker / "worker-home.json").write_text(json.dumps({"harness": "claude", "schema": 1}))
        self.release("v2.0.0")
        result = self.update("v2.0.0", CLAUDE_CONFIG_DIR=str(worker),
                             HEARTING_WORKER_HOME=str(worker),
                             HEARTING_MODEL_CONFIG_HOME=str(custom))
        self.assertEqual((result["runtimes"], result["skipped"]),
                         (["claude", "codex", "opencode"], {}))
        self.assertEqual(self.activation(custom)["source_root"], str(self.releases / "v2.0.0"))
        self.assertEqual(self.activation(self.claude)["source_root"], str(old),
                         "the default home is left alone when the pin names another")

    # -- another harness's pin must not be applied to OpenCode ----------------
    def test_another_harnesses_pin_is_not_applied_to_opencode_behind_another_masked_worker(self):
        pin = self.root / "configs/claude-home"
        pin.mkdir(parents=True)
        marked = self.worker_home("claude-owner", pin)
        masked_claude = self.broken_worker_home("broken-claude-owner")
        broken_opencode = self.broken_worker_home("broken-opencode-owner", harness="opencode")
        env = {**self.env, "CLAUDE_CONFIG_DIR": str(masked_claude),
               "OPENCODE_CONFIG_DIR": str(broken_opencode),
               "HEARTING_WORKER_HOME": str(marked),
               "HEARTING_MODEL_CONFIG_HOME": str(pin)}
        restored = distribution._user_environment(env)
        self.assertEqual(restored.get("OPENCODE_CONFIG_DIR"), str(broken_opencode),
                         "a claude pin must not restore the opencode home")
        self.assertEqual(restored.get("XDG_CONFIG_HOME"), self.env["XDG_CONFIG_HOME"])
        self.assertEqual(restored.get("CLAUDE_CONFIG_DIR"), str(masked_claude))

    def test_another_harnesses_pin_is_not_applied_to_opencode_when_masked_homes_are_ambiguous(self):
        pin = self.root / "configs/claude-home"
        pin.mkdir(parents=True)
        masked_claude = self.broken_worker_home("broken-claude-owner")
        masked_codex = self.broken_worker_home("broken-codex-owner", harness="codex")
        broken_opencode = self.broken_worker_home("broken-opencode-owner", harness="opencode")
        env = {**self.env, "CLAUDE_CONFIG_DIR": str(masked_claude),
               "CODEX_HOME": str(masked_codex),
               "OPENCODE_CONFIG_DIR": str(broken_opencode),
               "HEARTING_MODEL_CONFIG_HOME": str(pin)}
        env.pop("HEARTING_WORKER_HOME", None)
        restored = distribution._user_environment(env)
        self.assertEqual(restored.get("OPENCODE_CONFIG_DIR"), str(broken_opencode),
                         "an ambiguous pin must not restore the opencode home")
        self.assertEqual(restored.get("XDG_CONFIG_HOME"), self.env["XDG_CONFIG_HOME"])
        self.assertEqual(restored.get("CLAUDE_CONFIG_DIR"), str(masked_claude))
        self.assertEqual(restored.get("CODEX_HOME"), str(masked_codex))

    def test_a_markerless_opencode_worker_without_other_masked_homes_still_uses_the_pin(self):
        pin = self.root / "configs/opencode-home"
        pin.mkdir(parents=True)
        broken_opencode = self.broken_worker_home("broken-opencode-owner", harness="opencode")
        env = {**self.env, "OPENCODE_CONFIG_DIR": str(broken_opencode),
               "HEARTING_MODEL_CONFIG_HOME": str(pin)}
        env.pop("HEARTING_WORKER_HOME", None)
        restored = distribution._user_environment(env)
        self.assertEqual(restored.get("OPENCODE_CONFIG_DIR"), str(pin))
        self.assertEqual(restored.get("XDG_CONFIG_HOME"), str(pin.parent))

    # -- catch-up only ever moves forward -----------------------------------
    def test_catch_up_does_not_downgrade_a_newer_release(self):
        old, newer = self.install("v1.0.0", "v2.0.0")
        # Rollback residue: state and current name v1, Claude's activation is on v2.
        state = json.loads(self.state.read_text())
        state.update(version="v1.0.0", archive_sha256=self.archives["v1.0.0"][1],
                     release_root=str(old))
        self.state.write_text(json.dumps(state))
        current = self.data_root / "current"
        # destructive-ok: reason=repoint this test's current link at the older release; boundary=the current symlink under this test's temporary data root
        current.unlink()
        current.symlink_to(old)
        self.activate(self.claude, newer)
        self.activate(self.codex, old)
        self.activate(self.opencode, old)
        result = self.update("v1.0.0")
        self.assertEqual((result["status"], result["runtimes"]), ("up-to-date", []))
        self.assertEqual(self.activation(self.claude)["source_root"], str(newer),
                         "a newer release is not downgraded by a same-release rerun")

    def test_catch_up_ignores_a_garbage_release_child(self):
        old, = self.install("v1.0.0")
        garbage = self.releases / "v0.5.0"
        garbage.mkdir(parents=True)
        self.activate(self.claude, garbage)
        self.activate(self.codex, old)
        self.activate(self.opencode, old)
        result = self.update("v1.0.0")
        self.assertEqual((result["status"], result["runtimes"]), ("up-to-date", []))
        self.assertEqual(self.activation(self.claude)["source_root"], str(garbage),
                         "a bare releases/ child is not a managed release to catch up from")

    def test_the_scheduler_bakes_the_users_homes_not_a_workers(self):
        custom = self.root / "configs/codex"
        worker = self.worker_home("claude-owner", self.claude)
        codex_worker = self.worker_home("codex-owner", custom, harness="codex")
        values = {**self.env, "CLAUDE_CONFIG_DIR": str(worker), "CODEX_HOME": str(codex_worker),
                  "HEARTING_WORKER_HOME": str(worker)}
        with mock.patch.dict(os.environ, values, clear=True):
            baked = distribution._scheduler_environment()
        self.assertNotIn("CLAUDE_CONFIG_DIR", baked)
        self.assertEqual(baked["CODEX_HOME"], str(custom))


if __name__ == "__main__":
    unittest.main()
