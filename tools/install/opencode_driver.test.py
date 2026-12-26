#!/usr/bin/env python3
"""The OpenCode bootstrap must reach a session exactly once.

OpenCode auto-loads `AGENTS.md` from the global config home *and* reads
`instructions[]`, and it dedupes instruction sources by resolved path — so the
same bootstrap behind two absolute paths is injected twice instead of deduped
(`core/ADAPTATION.md` §6.1). These tests pin the carrier arithmetic: exactly one
carrier passes, zero and two both fail, and the merge never touches user entries.
"""
from __future__ import annotations
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])

import importlib
from contextlib import contextmanager
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock


HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
SOURCE_ROOT = HERE.parent.parent

import fixture_env  # noqa: E402


def _load_driver():
    """Re-import the driver so it re-reads XDG_CONFIG_HOME."""
    for name in ("paths", "projector", "drivers.opencode"):
        sys.modules.pop(name, None)
    return importlib.import_module("drivers.opencode")


class MergeConfigTest(unittest.TestCase):
    def setUp(self):
        self.driver = _load_driver()
        self.bootstrap = self.driver._instructions_path()
        self.skills = self.driver._skills_path()

    def test_auto_loaded_bootstrap_drops_the_duplicate_entry(self):
        existing = {
            "permission": "allow",
            "instructions": [self.bootstrap],
            "skills": {"paths": [self.skills]},
        }
        merged, changed, blocked, _ = self.driver._merge_config(
            existing, None, self.skills
        )
        self.assertTrue(changed)
        self.assertFalse(blocked)
        self.assertNotIn("instructions", merged)
        self.assertEqual(merged["permission"], "allow")

    def test_user_instruction_entries_survive_the_drop(self):
        existing = {"instructions": ["/home/me/mine.md", self.bootstrap]}
        merged, changed, _, _ = self.driver._merge_config(existing, None, self.skills)
        self.assertTrue(changed)
        self.assertEqual(merged["instructions"], ["/home/me/mine.md"])

    def test_dropping_is_idempotent(self):
        existing = {"instructions": ["/home/me/mine.md"], "skills": {"paths": [self.skills]}}
        _, changed, _, detail = self.driver._merge_config(existing, None, self.skills)
        self.assertFalse(changed)
        self.assertEqual(detail, "unchanged")

    def test_absent_auto_load_still_installs_the_entry(self):
        merged, changed, _, _ = self.driver._merge_config({}, self.bootstrap, self.skills)
        self.assertTrue(changed)
        self.assertEqual(merged["instructions"], [self.bootstrap])

    def test_non_list_instructions_still_blocks(self):
        existing = {"instructions": "AGENTS.md"}
        _, changed, blocked, _ = self.driver._merge_config(
            existing, self.bootstrap, self.skills
        )
        self.assertFalse(changed)
        self.assertTrue(blocked)

    def test_v2_skills_use_native_list_and_preserve_existing_paths(self):
        existing = {"skills": {"paths": ["/home/me/team-skills"]}}
        merged, changed, blocked, _ = self.driver._merge_config(
            existing, None, self.skills, v2=True)
        self.assertTrue(changed)
        self.assertFalse(blocked)
        self.assertEqual(merged["skills"], ["/home/me/team-skills", self.skills])

    def test_v2_skills_conflict_is_reported_without_overwrite(self):
        existing = {"skills": "user-choice"}
        merged, changed, blocked, detail = self.driver._merge_config(
            existing, None, self.skills, v2=True)
        self.assertFalse(changed)
        self.assertTrue(blocked)
        self.assertEqual(merged, existing)
        self.assertIn("incompatible V2 type", detail)


class BootstrapLoadPathCheckTest(unittest.TestCase):
    """Drive the verify check through each carrier count."""

    def _check(self, populate):
        with tempfile.TemporaryDirectory() as tmp:
            config_home = Path(tmp) / ".config"
            (config_home / "opencode").mkdir(parents=True)
            populate(config_home / "opencode")
            previous = os.environ.get("XDG_CONFIG_HOME")
            os.environ["XDG_CONFIG_HOME"] = str(config_home)
            try:
                driver = _load_driver()
                # Run only this check; the siblings shell out to generate.py and
                # preflight.sh, which would dominate the fixture's runtime.
                check = next(
                    c
                    for c in driver.checks("global")
                    if getattr(c, "__name__", "") == "_bootstrap_load_path"
                )
                result = check()
            finally:
                if previous is None:
                    os.environ.pop("XDG_CONFIG_HOME", None)
                else:
                    os.environ["XDG_CONFIG_HOME"] = previous
        self.assertEqual(result["id"], "opencode.bootstrap-load-path")
        return result

    @staticmethod
    def _link(directory):
        (directory / "AGENTS.md").symlink_to(
            SOURCE_ROOT / "adapters" / "opencode" / "AGENTS.md"
        )

    @staticmethod
    def _entry(directory):
        (directory / "opencode.json").write_text(
            json.dumps(
                {"instructions": [str(SOURCE_ROOT / "opencode_setting" / "AGENTS.md")]}
            ),
            encoding="utf-8",
        )

    def test_auto_load_link_alone_passes(self):
        result = self._check(self._link)
        self.assertTrue(result["ok"], result["detail"])
        self.assertIn("exactly once", result["detail"])

    def test_instructions_entry_alone_passes(self):
        result = self._check(self._entry)
        self.assertTrue(result["ok"], result["detail"])
        self.assertIn("exactly once", result["detail"])

    def test_both_carriers_fail_as_double_loading(self):
        def both(directory):
            self._link(directory)
            self._entry(directory)

        result = self._check(both)
        self.assertFalse(result["ok"])
        self.assertIn("2 times", result["detail"])

    def test_rendered_bootstrap_led_by_user_rules_is_one_carrier(self):
        def rendered(directory):
            bootstrap = (SOURCE_ROOT / "adapters" / "opencode" / "AGENTS.md").read_bytes()
            (directory / "AGENTS.md").write_bytes(
                b"<!-- hearting:user-rules begin (fixture) -->\nrule\n"
                b"<!-- hearting:user-rules end -->\n\n" + bootstrap)

        result = self._check(rendered)
        self.assertTrue(result["ok"], result["detail"])
        self.assertIn("exactly once", result["detail"])

    def test_no_carrier_fails(self):
        result = self._check(lambda directory: None)
        self.assertFalse(result["ok"])
        self.assertIn("no bootstrap load path", result["detail"])


class OpenCodeNativeLeafPreservationTest(unittest.TestCase):
    """Per-leaf agent/command projections keep user entries; real projector."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="opencode-native-leaf-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.env = fixture_env.build_environment(self.root, SOURCE_ROOT)
        fixture_env.prepare_environment(self.env)
        config = Path(self.env["XDG_CONFIG_HOME"]) / "opencode"
        self.agents, self.commands = config / "agent", config / "command"
        self.agents.mkdir(parents=True)
        self.commands.mkdir(parents=True)
        agent_names = sorted(
            p.name for p in (SOURCE_ROOT / "opencode_setting/opencode-agents").glob("*/*.md"))
        command_names = sorted(
            p.name for p in (SOURCE_ROOT / "opencode_setting/opencode-commands").glob("*.md"))
        # Three shipped agents (the depth names OpenCode ships a file for; `deep` is off);
        # a user's own link is the command's case.
        self.real_agent, self.dangling_agent, self.owned_agent = agent_names
        self.real_command_dir, self.foreign_command = command_names[:2]
        (self.agents / self.real_agent).write_bytes(b"REAL AGENT\n")
        (self.agents / self.dangling_agent).symlink_to(self.root / "gone" / "agent.md")
        stale = next((SOURCE_ROOT / "opencode_setting/opencode-agents").glob(
            f"*/{self.owned_agent}"))
        (self.agents / self.owned_agent).symlink_to(stale)
        (self.commands / self.real_command_dir).mkdir()
        (self.commands / self.real_command_dir / "mine.txt").write_bytes(b"MY COMMAND\n")
        self.user_command = self.root / "user-command.md"
        self.user_command.write_bytes(b"USER COMMAND\n")
        (self.commands / self.foreign_command).symlink_to(self.user_command)

    def _cli(self, *flags):
        proc = subprocess.run(
            ["sh", str(SOURCE_ROOT / "tools/install/harness.sh"), "install", "opencode",
             "--json", "--yes", *flags],
            env=self.env, capture_output=True, text=True, timeout=300)
        return proc.returncode, json.loads(proc.stdout)

    def _assert_user_entries_untouched(self):
        self.assertFalse((self.agents / self.real_agent).is_symlink())
        self.assertEqual((self.agents / self.real_agent).read_bytes(), b"REAL AGENT\n")
        self.assertFalse((self.commands / self.real_command_dir).is_symlink())
        self.assertEqual(os.listdir(self.commands / self.real_command_dir), ["mine.txt"])
        self.assertEqual(os.readlink(self.commands / self.foreign_command), str(self.user_command))
        self.assertEqual(self.user_command.read_bytes(), b"USER COMMAND\n")

    def test_public_install_preserves_user_entries_and_refreshes_ours(self):
        code, report = self._cli()
        self.assertEqual(code, 0, report["lines"])
        self._assert_user_entries_untouched()
        def linked(name):
            link = self.agents / name
            self.assertTrue(link.is_symlink() and link.exists(), name)
            self.assertTrue(
                os.readlink(link).startswith(str(SOURCE_ROOT / "opencode_setting")), name)
        linked(self.dangling_agent)
        linked(self.owned_agent)
        checks = {c["id"]: c for c in report["checks"]}
        for leaf in (self.real_agent, self.real_command_dir, self.foreign_command):
            check = checks[f"opencode.symlink.{leaf}"]
            self.assertTrue(check["ok"], check)
            self.assertIn("preserved", check["detail"])
        # An agent with nothing at its place gets its link.
        # destructive-ok: reason=remove one installed link to check it is made again; boundary=agent leaf this test's install made under its TemporaryDirectory root
        (self.agents / self.owned_agent).unlink()
        code, report = self._cli()
        self.assertEqual(code, 0, report["lines"])
        linked(self.owned_agent)
        self._assert_user_entries_untouched()

    def test_public_dry_run_reports_the_same_preservation_without_writing(self):
        def leaves():
            return sorted((p.relative_to(self.root), p.is_symlink())
                          for d in (self.agents, self.commands) for p in d.rglob("*"))
        before = leaves()
        code, dry = self._cli("--dry-run")
        self.assertEqual(code, 0, dry["lines"])
        self.assertEqual(before, leaves())
        code, applied = self._cli()
        self.assertEqual(code, 0)
        dry_checks = {c["id"]: c for c in dry["checks"]}
        applied_checks = {c["id"]: c for c in applied["checks"]}
        for leaf in (self.real_agent, self.real_command_dir, self.foreign_command):
            key = f"opencode.symlink.{leaf}"
            self.assertEqual(dry_checks[key]["detail"], applied_checks[key]["detail"])
        for leaf in (self.dangling_agent, self.owned_agent):
            self.assertNotIn("preserved", dry_checks[f"opencode.symlink.{leaf}"]["detail"])

    def test_driver_install_matches_dry_run_and_never_blocks_on_user_entries(self):
        with mock.patch.dict(os.environ, self.env, clear=True):
            driver = _load_driver()
            dry = driver.install(dry_run=True, plugin=False)
            applied = driver.install(dry_run=False, plugin=False)
        for result in (dry, applied):
            self.assertFalse(result["blocked"])
            by_dest = {a["dest"]: a for a in result["actions"] if a.get("dest")}
            for path in (self.agents / self.real_agent,
                         self.commands / self.real_command_dir,
                         self.commands / self.foreign_command):
                self.assertEqual(by_dest[str(path)]["status"], "preserved", path)
        self._assert_user_entries_untouched()


class OpenCodeGuardProjectionTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="opencode-guard-driver-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.source = self.root / "source"
        files = {
            "core/CORE.md": "# core\n", "capabilities/README.md": "# capabilities\n",
            "roles/README.md": "# roles\n", "adapters/opencode/AGENTS.md": "# instructions\n",
            "adapters/opencode/skills/demo/SKILL.md": "# demo\n",
            "adapters/opencode/agents/memory-scout/memory-scout.md": "# scout\n",
            "adapters/opencode/plugins/hearting-guards.js": 'export default { id: "hearting-guards" }\n',
        }
        for relative in ("adapters/opencode/plugins/hearting-guards/index.ts",
                         "adapters/opencode/config/models.conf",
                         "adapters/opencode/plugins/herdr-agent-state.js",
                         "adapters/opencode/tui/herdr-tui-session.js",
                         "adapters/opencode/tui/herdr-opencode/tui.js"):
            files[relative] = (SOURCE_ROOT / relative).read_text()
        for relative, content in files.items():
            path = self.source / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content)
        self.env = fixture_env.build_environment(self.root / "fixture", self.source)
        self.env.update(OPENCODE_RUNTIME_VERSION="2.0.32", OPENCODE_BIN=str(self.root / "no-opencode"),
                        HARNESS_NO_NODE_INSTALL="1")
        fixture_env.prepare_environment(self.env)
        environment = mock.patch.dict(os.environ, self.env, clear=True)
        environment.start()
        self.addCleanup(environment.stop)
        self.driver = _load_driver()
        self.home = self.driver.paths.runtime_home("opencode")
        self.package = self.home / "plugins/hearting-guards/index.ts"
        self.js = self.home / "plugins/hearting-guards.js"

    def manifest(self):
        return json.loads((self.home / ".harness/manifest.json").read_text())

    def uninstall(self):
        proc = subprocess.run(["sh", str(SOURCE_ROOT / "tools/install/harness.sh"),
                               "uninstall", "opencode", "--yes", "--json"],
                              env=dict(os.environ), text=True, capture_output=True, timeout=60)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        return json.loads(proc.stdout)

    def seed_skill_paths(self, text):
        """The user's config with this text; OLD and GONE are the two entries an older install wrote."""
        checkout = self.root / "checkout"
        checkout.mkdir(exist_ok=True)
        (checkout / "harness-manifest.json").write_text("{}")
        data = Path(self.driver.paths.xdg_data_home()) / "hearting"
        self.old = str(checkout / "opencode_setting/opencode-skills")
        self.gone = str(data / "releases/v3.20.21/opencode_setting/opencode-skills")
        config = self.home / "opencode.json"
        config.parent.mkdir(parents=True, exist_ok=True)
        config.write_text(text.replace("OLD", self.old).replace("GONE", self.gone), encoding="utf-8")
        return config

    # Uneven spacing, a user path on each side, and other keys: all of it must come through as it was.
    SKILL_PATHS = ('{ "permission":  {"bash": "ask"},\n  "skills": {"note": "한글", "paths": [ "/home/me/team-skills",'
                   ' "OLD", "GONE", "/x/opencode_setting/opencode-skills" ] },\n\t"instructions": []}\n')

    def test_activation_takes_out_only_the_two_skill_paths_an_older_install_wrote(self):
        import runtime_activation
        config = self.seed_skill_paths(self.SKILL_PATHS)
        config.chmod(0o640)
        report = runtime_activation.activate("opencode", "packaged", str(self.source))
        self.assertIn(f"OpenCode config: removed 2 skill path(s): {self.old}, {self.gone}", report["report_lines"])
        after = config.read_text(encoding="utf-8")
        self.assertEqual(json.loads(after)["skills"]["paths"],
                         ["/home/me/team-skills", "/x/opencode_setting/opencode-skills"])
        # Everything but the two entries (and the comma and space each stood with) is the same text.
        squeeze = lambda text: text.replace(" ", "")  # noqa: E731
        expected = (self.SKILL_PATHS.replace(' "OLD",', "").replace(' "GONE",', ""))
        self.assertEqual(squeeze(after), squeeze(expected))
        for kept in ('{ "permission":  {"bash": "ask"},\n', '"note": "한글"', '\n\t"instructions": []}\n'):
            self.assertIn(kept, after)
        self.assertEqual(config.stat().st_mode & 0o777, 0o640)
        stamp = config.stat().st_mtime_ns
        again = runtime_activation.refresh("opencode")
        self.assertFalse(any("skill path(s)" in line for line in again["report_lines"]))
        self.assertEqual((config.read_text(encoding="utf-8"), config.stat().st_mtime_ns), (after, stamp))

    def test_a_failed_activation_puts_the_config_back(self):
        import runtime_activation
        config = self.seed_skill_paths(self.SKILL_PATHS)
        before, retire, seen = config.read_bytes(), runtime_activation.herdr_integration.retire_opencode_skill_paths, []

        def retire_then_fail(home, **kwargs):
            seen.append(retire(home, **kwargs)["status"])
            raise runtime_activation.ActivationError("stopped after the edit")

        with mock.patch.object(runtime_activation.herdr_integration, "retire_opencode_skill_paths", retire_then_fail):
            with self.assertRaises(runtime_activation.ActivationError):
                runtime_activation.activate("opencode", "packaged", str(self.source))
        self.assertEqual((seen, config.read_bytes()), (["updated"], before))

    def test_undoing_the_whole_command_puts_the_config_back_too(self):
        # `runtime activate` captures first and restores when a later step of the same command fails.
        import runtime_activation
        config = self.seed_skill_paths(self.SKILL_PATHS)
        before = config.read_bytes()
        snapshot = runtime_activation.capture_runtime_state("opencode", str(self.source))
        runtime_activation.activate("opencode", "packaged", str(self.source), transaction_snapshot=snapshot)
        self.assertNotEqual(config.read_bytes(), before)
        runtime_activation.seal_runtime_state(snapshot)
        runtime_activation.restore_runtime_state(snapshot)
        runtime_activation.discard_runtime_state(snapshot)
        self.assertEqual(config.read_bytes(), before)
        self.assertFalse((self.home / "AGENTS.md").exists())

    def test_a_config_without_the_old_skill_paths_is_not_touched(self):
        import herdr_integration
        for text in ('{"skills": {"paths": ["/home/me/team-skills", "relative/opencode_setting/opencode-skills",'
                     ' "/gone-checkout/opencode_setting/opencode-skills"]}}', '{"skills": "mine"}', '{"skills": ["/a"]}',
                     '{"skills": {}}', '{}', '[]', 'not json'):
            with self.subTest(text=text):
                config = self.seed_skill_paths(text)
                report = herdr_integration.retire_opencode_skill_paths(self.home)
                self.assertEqual(report["removed"], [])
                self.assertEqual(config.read_text(encoding="utf-8"), text)
        config = self.seed_skill_paths('{"skills": {"paths": ["OLD"]}}')
        target = self.root / "dotfiles.json"
        config.rename(target)
        config.symlink_to(target)
        before = target.read_bytes()
        self.assertEqual(herdr_integration.retire_opencode_skill_paths(self.home)["status"], "unchanged")
        self.assertEqual((config.is_symlink(), target.read_bytes()), (True, before))

    def test_the_copy_install_takes_them_out_in_both_config_shapes(self):
        for text in ('{"skills": {"paths": ["OLD", "/home/me/team-skills", "GONE"]}, "snapshots": false}',
                     '{"skills": ["GONE", "OLD", "/home/me/team-skills"], "snapshots": false}'):
            with self.subTest(text=text):
                config = self.seed_skill_paths(text)
                before = config.read_bytes()
                planned = [row for row in self.driver.install(dry_run=True)["actions"]
                           if row.get("action") == "retire-skill-paths"]
                self.assertEqual([row["status"] for row in planned], ["planned"])
                self.assertEqual(config.read_bytes(), before)
                self.assertFalse(self.driver.install()["blocked"])
                data = json.loads(config.read_text())
                paths = data["skills"]["paths"] if isinstance(data["skills"], dict) else data["skills"]
                self.assertEqual(paths, ["/home/me/team-skills", self.driver._skills_path()])
                self.assertIs(data["snapshots"], False)

    def test_legacy_v2_dry_run_render_update_noop_and_manifest_uninstall(self):
        self.assertFalse(self.driver.install(dry_run=True)["blocked"])
        self.assertFalse(self.package.exists())
        self.assertFalse((self.home / ".harness/manifest.json").exists())
        report = self.driver.install()
        self.assertFalse(report["blocked"], report)
        self.assertFalse(self.js.exists())
        self.assertTrue(self.package.is_file() and not self.package.is_symlink())
        self.assertIn(str(self.source / "adapters/opencode/plugins/hearting-guards.js"), self.package.read_text())
        before = self.package.stat().st_mtime_ns
        self.assertFalse(self.driver.install()["blocked"])
        self.assertEqual(self.package.stat().st_mtime_ns, before)
        relative = "plugins/hearting-guards/index.ts"
        self.assertEqual(self.manifest()["files"][relative], hashlib.sha256(self.package.read_bytes()).hexdigest())
        self.assertEqual((self.home / ".harness/pristine" / relative).read_bytes(), self.package.read_bytes())
        template = self.source / "adapters/opencode/plugins/hearting-guards/index.ts"
        template.write_text(template.read_text() + "// updated entry\n")
        self.assertFalse(self.driver.install()["blocked"])
        self.assertIn("updated entry", self.package.read_text())
        self.assertTrue(self.driver._guard_check("global")["ok"])
        self.uninstall()
        self.assertFalse(self.package.exists())

    def test_guard_render_from_a_symlinked_bundle_root_passes_the_same_root_check(self):
        # 2026-10-30: the installer renders the import from the bundle's
        # symlinked `source` root; preflight resolved that root first and
        # rejected identical bytes, so every OpenCode headless launch exited 69.
        projector = self.driver.projector
        bundle = self.root / "bundle/source"
        bundle.parent.mkdir(parents=True)
        bundle.symlink_to(self.source)
        layout = projector.opencode_guard_layout(bundle, self.home)
        for entry in layout["entries"]:
            if entry["action"] == "render":
                Path(entry["dest"]).parent.mkdir(parents=True, exist_ok=True)
                Path(entry["dest"]).write_text(entry["content"])
        self.assertIn(str(bundle), self.package.read_text())
        self.assertEqual(projector.opencode_guard_health(layout), [])
        resolved = projector.opencode_guard_layout(bundle.resolve(), self.home)
        self.assertTrue(projector.opencode_guard_health(resolved))
        preflight = (SOURCE_ROOT / "adapters/opencode/bin/preflight.sh").read_text()
        # Only a record-less source home is resolved; a recorded bundle root keeps its spelling.
        self.assertIn('root = pathlib.Path(state.get("active_root") or pathlib.Path(sys.argv[2]).resolve())\n', preflight)
        self.package.write_text(self.package.read_text() + "// foreign\n")
        self.assertTrue(projector.opencode_guard_health(layout))

    def test_user_edited_render_is_preserved_and_never_reregistered(self):
        self.assertFalse(self.driver.install()["blocked"])
        recorded = self.manifest()["files"].copy()
        self.package.write_text(self.package.read_text() + "// user bytes\n")
        before = (self.package.read_bytes(), self.package.stat().st_mtime_ns)
        for dry in (True, False):
            report = self.driver.install(dry_run=dry)
            self.assertTrue(report["blocked"], report)
            self.assertEqual((self.package.read_bytes(), self.package.stat().st_mtime_ns), before)
            self.assertEqual(self.manifest()["files"], recorded)
        # The existing reapply consumer reports missing canonical render input,
        # rather than treating a source template as rendered runtime bytes.
        reapply = self.driver.manifest.reapply(["opencode"], sources={"opencode": {}}, dry_run=True)
        self.assertTrue(reapply["verify_failed"], reapply)
        self.assertEqual((self.package.read_bytes(), self.package.stat().st_mtime_ns), before)
        self.uninstall()
        self.assertEqual(self.package.read_bytes(), before[0])

    def test_foreign_manifest_identity_cannot_authorize_render_replacement(self):
        self.assertFalse(self.driver.install()["blocked"])
        manifest_path = self.home / ".harness/manifest.json"
        record = self.manifest()
        record["runtime"] = "claude"
        manifest_path.write_text(json.dumps(record))
        before = self.package.stat().st_mtime_ns
        report = self.driver.install(dry_run=True)
        self.assertTrue(report["blocked"], report)
        self.assertEqual(self.package.stat().st_mtime_ns, before)

    def test_manifest_failure_rolls_back_render_and_receipt_for_normal_retry(self):
        original = self.driver.manifest.record

        def fail_after_record(*args, **kwargs):
            original(*args, **kwargs)
            raise OSError("guard-manifest-publication-failure")

        with mock.patch.object(self.driver.manifest, "record", side_effect=fail_after_record):
            report = self.driver.install()
        self.assertTrue(report["blocked"], report)
        self.assertFalse(self.package.exists())
        self.assertFalse((self.home / ".harness/manifest.json").exists())
        self.assertFalse((self.home / ".harness/pristine/plugins/hearting-guards/index.ts").exists())
        self.assertFalse(self.driver.install()["blocked"])
        self.assertTrue(self.package.is_file())

    def test_other_install_conflict_does_not_leave_the_render_without_a_receipt(self):
        self.home.mkdir(parents=True)
        (self.home / "opencode.json").write_text('{"skills":"user-conflict"}')
        report = self.driver.install()
        self.assertTrue(report["blocked"], report)
        self.assertTrue(self.package.is_file())
        self.assertEqual(self.manifest()["files"]["plugins/hearting-guards/index.ts"],
                         hashlib.sha256(self.package.read_bytes()).hexdigest())
        (self.home / "opencode.json").write_text('{}')
        self.assertFalse(self.driver.install()["blocked"])

    @contextmanager
    def receipt_scenario(self, phase):
        case = OpenCodeGuardProjectionTest()
        case.setUp()
        try:
            if phase != "first":
                self.assertFalse(case.driver.install()["blocked"])
            if phase == "update":
                template = case.source / "adapters/opencode/plugins/hearting-guards/index.ts"
                template.write_text(template.read_text() + "// next render\n")
            yield case
        finally:
            case.doCleanups()

    def receipt_paths(self):
        return {"entry": self.package, "manifest": self.home / ".harness/manifest.json",
                "pristine": self.home / ".harness/pristine/plugins/hearting-guards/index.ts"}

    def write_successor(self, target):
        path = self.receipt_paths()[target]
        payload = (json.dumps({"schema": 1, "runtime": "opencode", "scope": "global",
                               "files": {"user.txt": "a" * 64}, "user": "successor"}).encode()
                   if target == "manifest" else b"// user successor\n")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(payload)
        return payload

    def assert_successor(self, target, payload):
        self.assertEqual(self.receipt_paths()[target].read_bytes(), payload)
        if target == "entry":
            manifest_path = self.receipt_paths()["manifest"]
            if manifest_path.exists():
                self.assertNotEqual(self.manifest()["files"].get("plugins/hearting-guards/index.ts"),
                                    hashlib.sha256(payload).hexdigest())
            pristine = self.receipt_paths()["pristine"]
            if pristine.exists():
                self.assertNotEqual(pristine.read_bytes(), payload)

    def test_render_receipt_preserves_successors_before_publication_and_retry(self):
        for phase in ("first", "update", "unchanged"):
            for target in ("entry", "manifest", "pristine"):
                for fail in (False, True):
                    with self.subTest(phase=phase, target=target, fail=fail), self.receipt_scenario(phase) as case:
                        original = case.driver.manifest.record
                        successors = []

                        def interleave(*args, **kwargs):
                            if args[1]:
                                successors.append(case.write_successor(target))
                                if fail:
                                    raise OSError("injected receipt failure")
                            return original(*args, **kwargs)

                        with mock.patch.object(case.driver.manifest, "record", side_effect=interleave):
                            result = case.driver.install()
                        self.assertTrue(result["blocked"], result)
                        self.assertEqual(len(successors), 1)
                        case.assert_successor(target, successors[0])
                        # A normal retry cannot turn a user package into an
                        # installer render by registering its bytes.
                        retry = case.driver.install()
                        if target == "entry":
                            self.assertTrue(retry["blocked"], retry)
                        case.assert_successor(target, successors[0])

    def test_partial_render_receipt_preserves_all_successor_leaves(self):
        for phase in ("first", "update", "unchanged"):
            for boundary in ("pristine", "manifest"):
                for target in ("entry", "manifest", "pristine"):
                    with self.subTest(phase=phase, boundary=boundary, target=target), self.receipt_scenario(phase) as case:
                        if boundary == "pristine" and case.receipt_paths()["pristine"].exists():
                            # destructive-ok: reason=exercise a partial pristine publication on an existing render; boundary=exact fixture pristine leaf
                            case.receipt_paths()["pristine"].unlink()
                        transaction_type = case.driver.safe_fs.Transaction
                        original = transaction_type.write_bytes
                        successors = []

                        def interleave(transaction, name, payload, mode):
                            result = original(transaction, name, payload, mode)
                            if name == boundary:
                                successors.append(case.write_successor(target))
                                raise OSError("injected partial receipt failure")
                            return result

                        with mock.patch.object(transaction_type, "write_bytes", new=interleave):
                            result = case.driver.install()
                        self.assertTrue(result["blocked"], result)
                        self.assertEqual(len(successors), 1)
                        case.assert_successor(target, successors[0])
                        retry = case.driver.install()
                        if target == "entry":
                            self.assertTrue(retry["blocked"], retry)
                        case.assert_successor(target, successors[0])

    def test_partial_receipt_failures_restore_exact_bytes_for_normal_retry(self):
        for phase in ("first", "update", "unchanged"):
            for boundary in ("pristine", "manifest"):
                with self.subTest(phase=phase, boundary=boundary), self.receipt_scenario(phase) as case:
                    if boundary == "pristine" and case.receipt_paths()["pristine"].exists():
                        # destructive-ok: reason=exercise missing pristine repair rollback; boundary=exact fixture pristine leaf
                        case.receipt_paths()["pristine"].unlink()
                    before = {key: path.read_bytes() if path.exists() else None
                              for key, path in case.receipt_paths().items()}
                    transaction_type = case.driver.safe_fs.Transaction
                    original = transaction_type.write_bytes

                    def fail(transaction, name, payload, mode):
                        result = original(transaction, name, payload, mode)
                        if name == boundary:
                            raise OSError("injected partial receipt failure")
                        return result

                    with mock.patch.object(transaction_type, "write_bytes", new=fail):
                        self.assertTrue(case.driver.install()["blocked"])
                    self.assertEqual({key: path.read_bytes() if path.exists() else None
                                      for key, path in case.receipt_paths().items()}, before)
                    self.assertFalse(case.driver.install()["blocked"])
                    self.assertTrue(case.driver._guard_check("global")["ok"])

    def test_legacy_handover_refresh_repeat_update_and_deactivate(self):
        import installer
        import runtime_activation
        relative = "plugins/hearting-guards/index.ts"
        for mode in ("linked", "packaged"):
            with self.subTest(mode=mode), self.receipt_scenario("unchanged") as case:
                manifest_path = case.receipt_paths()["manifest"]
                data = case.manifest()
                unrelated = case.home / "user.txt"
                unrelated.write_bytes(b"user copy\n")
                data["files"]["user.txt"] = hashlib.sha256(unrelated.read_bytes()).hexdigest()
                data["custom"] = {"keep": True}
                manifest_path.write_text(json.dumps(data))
                pristine = case.receipt_paths()["pristine"].read_bytes()
                active = runtime_activation.activate("opencode", mode, str(case.source))
                self.assertEqual(active["freshness"], "fresh", active)
                del data["files"][relative]
                self.assertEqual(case.manifest(), data)
                self.assertEqual(case.receipt_paths()["pristine"].read_bytes(), pristine)
                args = installer.build_parser().parse_args(["update", "--runtime", "opencode", "--dry-run", "--json"])
                self.assertEqual(installer.cmd_update(args)["exit"], 0)
                self.assertFalse(case.driver.manifest.reapply(["opencode"], sources={"opencode": {}}, dry_run=True)["verify_failed"])
                self.assertFalse(case.driver.install()["blocked"])
                module = case.source / "adapters/opencode/plugins/hearting-guards.js"
                module.write_text(module.read_text() + "// new bundle\n")
                updated = runtime_activation.refresh("opencode")
                self.assertEqual(updated["freshness"], "fresh", updated)
                self.assertIn(updated["active_root"], case.package.read_text())
                self.assertFalse(case.driver.install()["blocked"])
                self.assertNotIn(relative, case.manifest()["files"])
                self.assertEqual(installer.cmd_update(args)["exit"], 0)
                next_source = case.root / "new-source"
                shutil.copytree(case.source, next_source)
                switched = runtime_activation.activate("opencode", mode, str(next_source))
                self.assertEqual(switched["freshness"], "fresh", switched)
                self.assertIn(switched["active_root"], case.package.read_text())
                self.assertFalse(case.driver.install()["blocked"])
                self.assertNotIn(relative, case.manifest()["files"])
                case.package.write_text(case.package.read_text() + "// real user drift\n")
                before = case.package.read_bytes()
                self.assertIn(str(case.package), runtime_activation.status("opencode")["user_changed"])
                self.assertTrue(case.driver.install()["blocked"])
                self.assertIn(str(case.package), runtime_activation.deactivate("opencode")["preserved"])
                self.assertEqual(case.package.read_bytes(), before)
                case.uninstall()
                self.assertEqual(case.package.read_bytes(), before)

    def test_guard_receipt_does_not_authorize_other_links(self):
        import runtime_activation
        for kind in ("repointed", "outside-plan", "other-root", "no-receipt"):
            with self.subTest(kind=kind), self.receipt_scenario("unchanged") as case:
                pointer = case.home / "hearting"
                if kind == "repointed":
                    # A different target under the very same source is still a user change.
                    pointer.rename(case.root / "prior-pointer")
                    pointer.symlink_to(case.source / "core")
                elif kind == "outside-plan":
                    # Even an exact activation target is not a legacy projection.
                    pointer = case.home / "AGENTS.md"
                    pointer.symlink_to(case.source / "adapters/opencode/AGENTS.md")
                elif kind == "other-root":
                    # The guard and its receipt still agree, but belong to the old root.
                    other = case.root / "other"
                    shutil.copytree(case.source, other)
                    os.environ["AGENT_HOME"] = str(other)
                    pointer.rename(case.root / "prior-pointer")
                    pointer.symlink_to(other)
                else:
                    case.receipt_paths()["manifest"].rename(case.root / "old-manifest")
                    case.package.rename(case.root / "old-package")
                before = (os.readlink(pointer), pointer.lstat().st_ino)
                with self.assertRaisesRegex(runtime_activation.ActivationError, "unrecorded destination symlink"):
                    runtime_activation.activate("opencode", "packaged", str(case.source))
                self.assertEqual((os.readlink(pointer), pointer.lstat().st_ino), before)
                self.assertFalse(runtime_activation._state_path("opencode").exists())

    def test_repeat_legacy_install_keeps_active_and_user_repointed_links(self):
        import runtime_activation
        active = runtime_activation.activate("opencode", "packaged", str(self.source))
        pointer = self.home / "hearting"
        self.assertEqual(os.readlink(pointer), active["active_root"])
        self.assertFalse(self.driver.install()["blocked"])
        self.assertEqual(os.readlink(pointer), active["active_root"])
        target = str(self.root / "user-choice")
        pointer.rename(self.root / "prior-pointer")
        pointer.symlink_to(target)
        self.assertFalse(self.driver.install()["blocked"])
        self.assertEqual(os.readlink(pointer), target)
        self.assertIn(str(pointer), runtime_activation.deactivate("opencode")["preserved"])
        self.assertEqual(os.readlink(pointer), target)

    def test_handover_state_failure_restores_legacy_hash_and_invocation_snapshot(self):
        import runtime_activation
        for mode in ("linked", "packaged"):
            with self.subTest(mode=mode), self.receipt_scenario("unchanged") as case:
                before = {key: path.read_bytes() for key, path in case.receipt_paths().items()}
                original = runtime_activation._atomic_json

                def fail_state(path, data):
                    if path == runtime_activation._state_path("opencode"):
                        raise OSError("handover state publication failure")
                    return original(path, data)

                with mock.patch.object(runtime_activation, "_atomic_json", side_effect=fail_state):
                    with self.assertRaisesRegex(OSError, "handover state publication failure"):
                        runtime_activation.activate("opencode", mode, str(case.source))
                self.assertEqual({key: path.read_bytes() for key, path in case.receipt_paths().items()}, before)
                snapshot = runtime_activation.capture_runtime_state("opencode", str(case.source))
                try:
                    runtime_activation.activate("opencode", mode, str(case.source),
                                                transaction_snapshot=snapshot)
                    runtime_activation.seal_runtime_state(snapshot)
                    runtime_activation.restore_runtime_state(snapshot)
                    self.assertEqual({key: path.read_bytes() for key, path in case.receipt_paths().items()}, before)
                finally:
                    runtime_activation.discard_runtime_state(snapshot)
                self.assertFalse(case.driver.install()["blocked"])

    def test_handover_rollback_preserves_a_manifest_successor(self):
        import runtime_activation
        self.assertFalse(self.driver.install()["blocked"])
        manifest_path = self.receipt_paths()["manifest"]
        old_files = self.manifest()["files"].copy()
        original = runtime_activation._atomic_json
        successor = []

        def fail_state(path, data):
            if path == runtime_activation._state_path("opencode"):
                # Handover has already removed only the guard's old hash.
                self.assertNotIn("plugins/hearting-guards/index.ts", self.manifest()["files"])
                successor.append(self.write_successor("manifest"))
                raise OSError("state failure after user manifest successor")
            return original(path, data)

        with mock.patch.object(runtime_activation, "_atomic_json", side_effect=fail_state):
            with self.assertRaisesRegex(runtime_activation.ActivationError, "concurrent-successor"):
                runtime_activation.activate("opencode", "packaged", str(self.source))
        self.assertEqual(manifest_path.read_bytes(), successor[0])
        self.assertNotEqual(self.manifest()["files"], old_files)

    def public_runtime_args(self, command, mode):
        import installer
        argv = ["runtime", command, "--runtime", "opencode", "--json"]
        if command == "activate":
            argv.extend(["--mode", mode, "--source", str(self.source)])
        return installer.build_parser().parse_args(argv)

    def prepare_public_handover(self, command, mode):
        import runtime_activation
        self.assertFalse(self.driver.install()["blocked"])
        if command == "refresh":
            runtime_activation.activate("opencode", mode, str(self.source))
            # An exact legacy receipt alongside an existing activation: refresh
            # must retire this authority in the same transaction as activate.
            data = self.manifest()
            data["files"]["plugins/hearting-guards/index.ts"] = hashlib.sha256(
                self.package.read_bytes()).hexdigest()
            self.receipt_paths()["manifest"].write_text(json.dumps(data))

    def test_public_handover_failure_preserves_manifest_successors(self):
        import installer
        import runtime_activation
        for command, mode, boundary in (
            (command, mode, boundary)
            for command in ("activate", "refresh")
            for mode in ("linked", "packaged")
            for boundary in ("captured-snapshot", "state-write", "restored-file")
        ):
            with self.subTest(command=command, mode=mode, boundary=boundary), self.receipt_scenario("first") as case:
                case.prepare_public_handover(command, mode)
                manifest_path = case.receipt_paths()["manifest"]
                original = runtime_activation._atomic_json
                write = runtime_activation.safe_fs.atomic_write_bytes
                successors = []
                captured = []
                capture = runtime_activation.capture_runtime_state

                def capture_snapshot(*args, **kwargs):
                    snapshot = capture(*args, **kwargs)
                    captured.append(snapshot)
                    if boundary == "captured-snapshot":
                        successors.append(case.write_successor("manifest"))
                    return snapshot

                def fail_state(path, data):
                    if path == runtime_activation._state_path("opencode"):
                        self.assertNotIn("plugins/hearting-guards/index.ts", case.manifest()["files"])
                        if boundary == "state-write":
                            successors.append(case.write_successor("manifest"))
                        raise OSError("state failure after user manifest successor")
                    return original(path, data)

                def write_then_successor(auth, *args, **kwargs):
                    postimage = write(auth, *args, **kwargs)
                    if (boundary == "restored-file" and auth.target == manifest_path
                            and auth.owner == "runtime-activation:journal-file-restore"):
                        successors.append(case.write_successor("manifest"))
                    return postimage

                with mock.patch.object(runtime_activation, "_atomic_json", side_effect=fail_state), \
                     mock.patch.object(runtime_activation, "capture_runtime_state", side_effect=capture_snapshot), \
                     mock.patch.object(runtime_activation.safe_fs, "atomic_write_bytes", side_effect=write_then_successor):
                    result = installer.cmd_runtime(case.public_runtime_args(command, mode))
                self.assertEqual(result["exit"], installer.EXIT_BLOCKED, result)
                self.assertEqual(len(successors), 1)
                self.assertEqual(manifest_path.read_bytes(), successors[0])
                self.assertIn("concurrent-successor", "\n".join(result["lines"]))
                self.assertTrue(captured)
                for snapshot in captured:
                    self.assertIsNone(snapshot["_locks"])
                    self.assertFalse(Path(snapshot["root"]).exists())
                self.assertFalse(list((case.home / ".harness/transactions").glob("*")))
                if command == "refresh":
                    with mock.patch.object(runtime_activation, "reconnect_peer_obligations"), \
                         mock.patch.object(runtime_activation, "reconnect_resource_observers"), \
                         mock.patch.object(installer.bootstrap, "restore_memory", return_value={"action": "skipped", "detail": "fixture"}):
                        retry = installer.cmd_runtime(case.public_runtime_args(command, mode))
                    self.assertEqual(retry["exit"], 0, retry)
                    self.assertEqual(manifest_path.read_bytes(), successors[0])

    def test_public_handover_state_failure_restores_receipts_and_retries(self):
        import installer
        import runtime_activation
        for command in ("activate", "refresh"):
            for mode in ("linked", "packaged"):
                with self.subTest(command=command, mode=mode), self.receipt_scenario("first") as case:
                    case.prepare_public_handover(command, mode)
                    before = {key: path.read_bytes() for key, path in case.receipt_paths().items()}
                    state_path = runtime_activation._state_path("opencode")
                    old_state = state_path.read_bytes() if state_path.exists() else None
                    original = runtime_activation._atomic_json
                    captured = []
                    capture = runtime_activation.capture_runtime_state

                    def capture_snapshot(*args, **kwargs):
                        snapshot = capture(*args, **kwargs)
                        captured.append(snapshot)
                        return snapshot

                    def fail_state(path, data):
                        if path == state_path:
                            raise OSError("public handover state failure")
                        return original(path, data)

                    with mock.patch.object(runtime_activation, "_atomic_json", side_effect=fail_state), \
                         mock.patch.object(runtime_activation, "capture_runtime_state", side_effect=capture_snapshot):
                        with self.assertRaisesRegex(OSError, "public handover state failure"):
                            installer.cmd_runtime(case.public_runtime_args(command, mode))
                    self.assertEqual({key: path.read_bytes() for key, path in case.receipt_paths().items()}, before)
                    self.assertEqual(state_path.read_bytes() if state_path.exists() else None, old_state)
                    self.assertFalse(list((case.home / ".harness/transactions").glob("*")))
                    for snapshot in captured:
                        self.assertIsNone(snapshot["_locks"])
                        self.assertFalse(Path(snapshot["root"]).exists())
                    # All projection and post-activation work use the real public
                    # path; reconnect/memory are independent best-effort duties.
                    with mock.patch.object(runtime_activation, "reconnect_peer_obligations"), \
                         mock.patch.object(runtime_activation, "reconnect_resource_observers"), \
                         mock.patch.object(installer.bootstrap, "restore_memory", return_value={"action": "skipped", "detail": "fixture"}):
                        retry = installer.cmd_runtime(case.public_runtime_args(command, mode))
                    self.assertEqual(retry["exit"], 0, retry)
                    self.assertNotIn("plugins/hearting-guards/index.ts", case.manifest()["files"])
                    self.assertFalse(case.js.exists())

    def test_public_multi_runtime_failure_restores_completed_handover(self):
        import installer
        import runtime_activation
        for mode in ("linked", "packaged"):
            with self.subTest(mode=mode), self.receipt_scenario("unchanged") as case:
                before = {key: path.read_bytes() for key, path in case.receipt_paths().items()}
                args = case.public_runtime_args("activate", mode)
                # This source intentionally has no Claude adapter. The public
                # invocation commits OpenCode, then fails the second runtime.
                args.runtime.append("claude")
                result = installer.cmd_runtime(args)
                self.assertEqual(result["exit"], installer.EXIT_BLOCKED, result)
                self.assertEqual(result["runtimes"][0]["runtime"], "opencode")
                self.assertTrue(result["runtimes"][0]["rolled_back"])
                self.assertFalse(any("rollback errors:" in line for line in result["lines"]), result)
                self.assertEqual({key: path.read_bytes() for key, path in case.receipt_paths().items()}, before)
                for runtime in ("opencode", "claude"):
                    self.assertFalse(runtime_activation._state_path(runtime).exists())
                    transactions = runtime_activation.paths.harness_state_dir(runtime) / "transactions"
                    self.assertFalse(list(transactions.glob("*")))

    def test_legacy_handover_clean_deactivate_and_uninstall(self):
        import runtime_activation
        for mode in ("linked", "packaged"):
            for operation in ("deactivate", "uninstall"):
                with self.subTest(mode=mode, operation=operation), self.receipt_scenario("unchanged") as case:
                    self.assertEqual(runtime_activation.activate("opencode", mode, str(case.source))["freshness"], "fresh")
                    self.assertNotIn("plugins/hearting-guards/index.ts", case.manifest()["files"])
                    if operation == "deactivate":
                        runtime_activation.deactivate("opencode")
                    else:
                        case.uninstall()
                    self.assertFalse(case.package.exists())
                    self.assertFalse(case.js.exists())

    def test_handover_rejects_modified_or_foreign_identity_and_accepts_an_exact_unknown_receipt(self):
        import runtime_activation
        for kind in ("modified", "foreign", "unknown"):
            with self.subTest(kind=kind), self.receipt_scenario("unchanged") as case:
                manifest_path = case.receipt_paths()["manifest"]
                if kind == "modified":
                    case.package.write_text(case.package.read_text() + "// user edit\n")
                elif kind == "foreign":
                    data = case.manifest()
                    data["runtime"] = "claude"
                    manifest_path.write_text(json.dumps(data))
                else:
                    os.environ["OPENCODE_RUNTIME_VERSION"] = "invalid"
                    # destructive-ok: reason=exercise single legacy receipt recovery before handover; boundary=exact fixture package leaf
                    case.package.unlink()
                    self.assertFalse(case.driver.install()["blocked"])
                before = (case.package.read_bytes(), manifest_path.read_bytes())
                if kind != "unknown":
                    with self.assertRaisesRegex(runtime_activation.ActivationError, "foreign guard"):
                        runtime_activation.activate("opencode", "packaged", str(case.source))
                else:
                    result = runtime_activation.activate("opencode", "packaged", str(case.source))
                    self.assertEqual(result["freshness"], "fresh", result)
                    self.assertIn(case.guard_module(result), case.package.read_text())
                    self.assertNotIn("plugins/hearting-guards/index.ts", case.manifest()["files"])
                    os.environ["OPENCODE_RUNTIME_VERSION"] = "2.0.32"
                    self.assertEqual(runtime_activation.refresh("opencode")["freshness"], "fresh")
                    continue
                self.assertEqual((case.package.read_bytes(), manifest_path.read_bytes()), before)

    def test_foreign_file_and_symlink_never_become_owned(self):
        self.package.parent.mkdir(parents=True)
        self.package.write_bytes(b"// foreign package\n")
        for kind in ("file", "symlink"):
            if kind == "symlink":
                # destructive-ok: reason=replace a test-created foreign file with a foreign link; boundary=package leaf in this test's TemporaryDirectory
                self.package.unlink()
                self.package.symlink_to(self.source / "adapters/opencode/plugins/hearting-guards/index.ts")
            before = self.package.lstat().st_mtime_ns
            for dry in (True, False):
                report = self.driver.install(dry_run=dry)
                self.assertTrue(report["blocked"], report)
                self.assertEqual(self.package.lstat().st_mtime_ns, before)
                self.assertEqual(self.package.is_symlink(), kind == "symlink")
            self.assertFalse((self.home / ".harness/manifest.json").exists())

    def test_active_bundle_binding_and_old_js_migration_use_activation_transaction(self):
        import runtime_activation
        initial = runtime_activation.activate("opencode", "packaged", str(self.source))
        self.assertFalse(self.driver.install()["blocked"])
        self.assertIn(initial["active_root"], self.package.read_text())
        self.js.symlink_to(Path(initial["active_root"]) / "adapters/opencode/plugins/hearting-guards.js")
        state_path = runtime_activation._state_path("opencode")
        state = json.loads(state_path.read_text())
        state["owned_paths"].append(runtime_activation._entry(
            Path(os.readlink(self.js)), self.js, "hook_config"))
        runtime_activation._atomic_json(state_path, state)
        self.assertFalse(self.driver.install(dry_run=True)["blocked"])
        self.assertTrue(self.js.is_symlink())
        applied = self.driver.install()
        self.assertFalse(applied["blocked"], applied)
        self.assertFalse(self.js.exists())
        self.assertIn(initial["active_root"], self.package.read_text())
        self.assertNotIn("plugins/hearting-guards/index.ts", self.manifest()["files"])

    def test_disabled_unknown_and_v1_layouts_keep_explicit_intent(self):
        self.js.parent.mkdir(parents=True)
        disabled = self.js.with_name("hearting-guards.js.dup-disabled-20261029")
        disabled.symlink_to(self.root / "gone.js")
        before = (os.readlink(disabled), disabled.lstat().st_mtime_ns)
        for version in ("invalid", "1.4.0", "2.0.32"):
            os.environ["OPENCODE_RUNTIME_VERSION"] = version
            report = self.driver.install()
            self.assertFalse(report["blocked"], report)
            self.assertFalse(self.js.exists() or self.js.is_symlink())
            self.assertEqual((os.readlink(disabled), disabled.lstat().st_mtime_ns), before)
        self.assertTrue(self.package.is_file())

    def test_unknown_restores_the_single_legacy_carrier_from_the_current_source(self):
        self.assertFalse(self.driver.install()["blocked"])
        # destructive-ok: reason=exercise missing legacy package recovery; boundary=exact package in this test's private runtime home
        self.package.unlink()
        os.environ["OPENCODE_RUNTIME_VERSION"] = "invalid"
        report = self.driver.install()
        self.assertFalse(report["blocked"], report)
        self.assertTrue(self.package.is_file())
        self.assertFalse(self.js.exists())
        # The receipt names the carrier only; a newer template is simply the current render.
        # destructive-ok: reason=exercise missing legacy package recovery after an update; boundary=exact package in this test's private runtime home
        self.package.unlink()
        template = self.source / "adapters/opencode/plugins/hearting-guards/index.ts"
        template.write_text(template.read_text() + "// different template\n")
        self.assertFalse(self.driver.install()["blocked"])
        self.assertIn("// different template", self.package.read_text())
        self.assertFalse(self.js.exists())
        self.assertTrue(self.driver._guard_check("global")["ok"])

    def release(self, name):
        """A release source of its own; the guard module and template differ per release."""
        root = self.root / name
        shutil.copytree(self.source, root)
        # A real manifest, with the sources it names, makes this a recognized Hearting tree.
        for path in (SOURCE_ROOT / "harness-manifest.json", *(SOURCE_ROOT / "capabilities").glob("*.md"),
                     *(SOURCE_ROOT / "roles/units").glob("*/*.md"),
                     *(SOURCE_ROOT / "adapters/opencode/agents").glob("*/*.md")):
            copy = root / path.relative_to(SOURCE_ROOT)
            copy.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(path, copy)
        for leaf in ("hearting-guards.js", "hearting-guards/index.ts"):
            path = root / "adapters/opencode/plugins" / leaf
            path.write_text(path.read_text() + f"// {name}\n")
        return root

    def without_opencode(self):
        """No installed OpenCode: the real resolver finds no binary to ask."""
        import opencode_runtime
        os.environ.pop("OPENCODE_RUNTIME_VERSION", None)
        opencode_runtime.runtime_version.cache_clear()
        self.assertEqual(self.driver.projector.opencode_generation(), "unknown")

    @staticmethod
    def guard_module(report):
        return str(Path(report["active_root"]) / "adapters/opencode/plugins/hearting-guards.js")

    @staticmethod
    def retire(release, report):
        """What release pruning leaves behind: neither the release nor its bundle."""
        # destructive-ok: reason=retire a superseded release and its bundle; boundary=both trees live inside this test's TemporaryDirectory
        shutil.rmtree(release)
        # destructive-ok: reason=retire a superseded release and its bundle; boundary=both trees live inside this test's TemporaryDirectory
        shutil.rmtree(Path(report["active_root"]).parent)

    def assert_guard_check_passes(self):
        import runtime_activation
        status = runtime_activation.status("opencode")
        self.assertEqual((status["freshness"], status["duplicate_sources"]), ("fresh", []), status)
        self.assertTrue(self.driver._guard_check("global")["ok"], self.driver._guard_check("global"))

    def test_update_without_opencode_moves_the_guard_link_to_the_new_release(self):
        import runtime_activation
        self.without_opencode()
        old, new = self.release("release-a"), self.release("release-b")
        first = runtime_activation.activate("opencode", "packaged", str(old))
        self.assertEqual(os.readlink(self.js), self.guard_module(first))
        second = runtime_activation.activate("opencode", "packaged", str(new))
        self.assertEqual(os.readlink(self.js), self.guard_module(second))
        self.assertFalse(self.package.exists())
        self.retire(old, first)
        self.assert_guard_check_passes()

    def test_update_while_opencode_does_not_answer_moves_the_guard_package(self):
        import runtime_activation
        old, new = self.release("release-a"), self.release("release-b")
        first = runtime_activation.activate("opencode", "packaged", str(old))  # V2 answers here
        self.assertIn(self.guard_module(first), self.package.read_text())
        self.without_opencode()
        second = runtime_activation.activate("opencode", "packaged", str(new))
        self.assertIn(self.guard_module(second), self.package.read_text())
        self.assertIn("// release-b", self.package.read_text())
        self.assertFalse(self.js.exists() or self.js.is_symlink())
        self.retire(old, first)
        self.assert_guard_check_passes()

    def test_guard_left_on_a_retired_release_heals_in_one_activation(self):
        import runtime_activation
        for state, action in ((state, action) for state in ("dangling", "removed")
                              for action in ("activate", "refresh", "install", "update")):
            with self.subTest(state=state, action=action), self.receipt_scenario("first") as case:
                case.without_opencode()
                old, new = case.release("release-a"), case.release("release-b")
                first = runtime_activation.activate("opencode", "packaged", str(old))
                runtime_activation.activate("opencode", "packaged", str(new))
                # The state earlier versions left: link and receipt agree on the retired bundle.
                # destructive-ok: reason=rebuild the stale carrier; boundary=exact guard leaf in this test's private runtime home
                case.js.unlink()
                if state == "dangling":
                    case.js.symlink_to(case.guard_module(first))
                state_path = runtime_activation._state_path("opencode")
                record = json.loads(state_path.read_text())
                receipt = next(item for item in record["owned_paths"] if item["dest"] == str(case.js))
                receipt["source"] = case.guard_module(first)
                runtime_activation._atomic_json(state_path, record)
                case.retire(old, first)
                self.assertNotEqual(runtime_activation.status("opencode")["freshness"], "fresh")
                if action == "activate":  # the command `runtime status` prints for this device
                    runtime_activation.activate("opencode", "packaged", str(new))
                elif action == "refresh":
                    runtime_activation.refresh("opencode")
                elif action == "install":
                    self.assertFalse(case.driver.install()["blocked"])
                else:
                    runtime_activation.activate("opencode", "packaged", str(case.release("release-c")))
                self.assertEqual(os.readlink(case.js),
                                 case.guard_module(runtime_activation.status("opencode")))
                case.assert_guard_check_passes()

    def test_update_without_opencode_leaves_user_guards_and_disabled_copies_alone(self):
        import runtime_activation
        for kind in ("foreign-link", "other-release-link", "dangling-link", "own-file",
                     "edited-package", "disabled"):
            with self.subTest(kind=kind), self.receipt_scenario("first") as case:
                old, new = case.release("release-a"), case.release("release-b")
                leaf = case.js
                if kind == "edited-package":
                    leaf = case.package
                    runtime_activation.activate("opencode", "packaged", str(old))
                    leaf.write_text(leaf.read_text() + "// user edit\n")
                    case.without_opencode()
                else:
                    case.without_opencode()
                    runtime_activation.activate("opencode", "packaged", str(old))
                    if kind == "disabled":
                        leaf = case.js.with_name("hearting-guards.js.disabled-mine")
                        case.js.rename(leaf)
                    else:
                        # destructive-ok: reason=stand in for a user's own guard; boundary=exact guard leaf in this test's private runtime home
                        leaf.unlink()
                        if kind == "own-file":
                            leaf.write_bytes(b"// my plugin\n")
                        else:
                            own = case.root / "mine.js"
                            own.write_bytes(b"// my plugin\n")
                            leaf.symlink_to({
                                "foreign-link": own, "dangling-link": case.root / "gone.js",
                                "other-release-link": old / "adapters/opencode/plugins/hearting-guards.js",
                            }[kind])

                def observe():
                    stat = leaf.lstat()
                    return (stat.st_ino, stat.st_mtime_ns,
                            os.readlink(leaf) if leaf.is_symlink() else leaf.read_bytes())

                before = observe()
                runtime_activation.activate("opencode", "packaged", str(new))
                runtime_activation.refresh("opencode")
                case.driver.install()
                self.assertEqual(observe(), before)
                if kind == "disabled":
                    self.assertFalse(case.js.exists() or case.js.is_symlink())
                    case.assert_guard_check_passes()

    def test_public_install_v2_and_manifest_based_uninstall(self):
        env = dict(os.environ, AGENT_HOME=str(SOURCE_ROOT))
        proc = subprocess.run(["sh", str(SOURCE_ROOT / "tools/install/harness.sh"),
                               "install", "opencode", "--yes", "--json"],
                              env=env, text=True, capture_output=True, timeout=120)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertTrue(self.package.is_file() and not self.package.is_symlink())
        self.assertFalse(self.js.exists())
        self.assertIn(str(SOURCE_ROOT / "adapters/opencode/plugins/hearting-guards.js"), self.package.read_text())
        with mock.patch.dict(os.environ, env, clear=True):
            self.uninstall()
        self.assertFalse(self.package.exists())


if __name__ == "__main__":
    unittest.main()
