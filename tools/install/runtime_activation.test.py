#!/usr/bin/env python3
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
import os
from contextlib import chdir
import hashlib
import json
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import runtime_activation as activation  # noqa: E402
import projector  # noqa: E402
import installer  # noqa: E402
import fixture_env  # noqa: E402
import codex_hook_trust  # noqa: E402
import user_rules  # noqa: E402
sys.path.append(str(Path(__file__).resolve().parents[2] / "utilities"))
import opencode_enabled_fixture  # noqa: E402


class OpenCodeGuardDiscoveryTest(unittest.TestCase):
    """Private runtime homes exercise the public activation transaction."""

    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="opencode-guard-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.source = self.root / "source"
        files = {
            "core/CORE.md": "# core\n", "capabilities/README.md": "# capabilities\n",
            "roles/README.md": "# roles\n", "adapters/opencode/AGENTS.md": "# bootstrap\n",
            "adapters/opencode/skills/demo/SKILL.md": "# demo\n",
            "adapters/opencode/agents/memory-scout/memory-scout.md": "# scout\n",
            "adapters/opencode/commands/demo.md": "# command\n",
            "adapters/opencode/plugins/hearting-guards.js": 'export default { id: "hearting-guards" }\n',
            "adapters/opencode/tui/hearting-tui-identity.ts": 'export default {}\n',
        }
        repo = Path(__file__).resolve().parents[2]
        for rel in ("adapters/opencode/plugins/hearting-guards/index.ts",
                    "adapters/opencode/config/models.conf"):
            files[rel] = (repo / rel).read_text()
        for rel, content in files.items():
            path = self.source / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content)
        environment = fixture_env.patched_environment(self.root / "fixture", self.source)
        environment.__enter__()
        self.addCleanup(environment.__exit__, None, None, None)
        versions = mock.patch.dict(os.environ, {"OPENCODE_RUNTIME_VERSION": "2.0.32",
                                               "OPENCODE_BIN": str(self.root / "no-opencode")})
        versions.start()
        self.addCleanup(versions.stop)
        self.home = activation.paths.runtime_home("opencode")
        self.js = self.home / "plugins/hearting-guards.js"
        self.package = self.home / "plugins/hearting-guards/index.ts"
        self.module = self.source / "adapters/opencode/plugins/hearting-guards.js"

    def run_activation(self, mode="linked"):
        return activation.activate("opencode", mode, str(self.source))

    def state(self):
        return activation._load_json(activation._state_path("opencode"))

    @staticmethod
    def remove(path):
        # destructive-ok: reason=exercise absent guard leaves; boundary=exact leaf created inside this test's TemporaryDirectory
        path.unlink()

    @staticmethod
    def snapshot(path):
        stat = path.lstat()
        return (stat.st_mode, stat.st_mtime_ns, os.readlink(path) if path.is_symlink() else path.read_bytes())

    def old_dual_receipt(self):
        report = self.run_activation()
        self.js.symlink_to(self.module)
        state = self.state()
        state["owned_paths"].append(activation._entry(self.module, self.js, "hook_config"))
        activation._atomic_json(activation._state_path("opencode"), state)
        return report

    RULE = "# 외부 소통은 읽기 전용\n- 메일은 읽기만 한다.\n".encode()

    def seed_rule(self):
        rules = Path(os.environ["CLAUDE_CONFIG_DIR"]) / "rules"
        rules.mkdir(parents=True, exist_ok=True)
        rule_file = rules / "external-communications-read-only.md"
        rule_file.write_bytes(self.RULE)
        return rule_file

    def expected_render(self):
        bootstrap = (self.source / "adapters/opencode/AGENTS.md").read_bytes()
        return user_rules.block(Path(os.environ["CLAUDE_CONFIG_DIR"])) + bootstrap

    def test_user_rules_ride_in_front_of_the_bootstrap_and_leave_with_it(self):
        rule_file = self.seed_rule()
        agents = self.home / "AGENTS.md"
        for mode in ("linked", "packaged"):
            with self.subTest(mode=mode):
                report = self.run_activation(mode)
                self.assertEqual(report["freshness"], "fresh", report)
                data = agents.read_bytes()
                self.assertFalse(agents.is_symlink())
                self.assertEqual(data, self.expected_render())
                self.assertEqual(data.count(self.RULE), 1)
                self.assertEqual(agents.stat().st_mode & 0o777, 0o600)
                self.assertEqual(activation.refresh("opencode")["freshness"], "fresh")
                self.assertEqual(agents.read_bytes(), data)

        rule_file.write_bytes(self.RULE + b"- added later\n")
        activation.refresh("opencode")
        self.assertIn(b"- added later\n", agents.read_bytes())
        self.remove(rule_file)
        activation.refresh("opencode")
        self.assertTrue(agents.is_symlink())

        rule_file.write_bytes(self.RULE)
        self.run_activation()
        self.assertFalse(agents.is_symlink())
        result = activation.deactivate("opencode")
        self.assertIn(str(agents), result["removed"])
        self.assertFalse(agents.exists() or agents.is_symlink())
        self.assertEqual(rule_file.read_bytes(), self.RULE)

    def test_a_rule_file_that_is_not_utf8_is_skipped_and_reported(self):
        rule_file = self.seed_rule()
        (rule_file.parent / "legacy-cp949.md").write_bytes("한글 규칙\n".encode("cp949"))
        agents = self.home / "AGENTS.md"
        report = self.run_activation()
        self.assertEqual(report["freshness"], "fresh", report)
        self.assertEqual(agents.read_bytes(), self.expected_render())
        self.assertIn("OpenCode user rules: skipped legacy-cp949.md is not UTF-8 text",
                      report["report_lines"])
        self.assertIn("OpenCode user rules: skipped legacy-cp949.md is not UTF-8 text",
                      report["notices"])
        self.assertEqual(activation.refresh("opencode")["freshness"], "fresh")

    def test_an_edited_render_is_kept_aside_and_rewritten_without_a_collision(self):
        rule_file = self.seed_rule()
        agents = self.home / "AGENTS.md"
        self.run_activation()
        edited = agents.read_bytes() + b"\n- my own line\n"
        agents.write_bytes(edited)
        # Same rules: the edit is kept aside and the file is Hearting's render again.
        report = activation.refresh("opencode")
        self.assertEqual(report["freshness"], "fresh", report)
        self.assertEqual(agents.read_bytes(), self.expected_render())
        kept = sorted(self.home.glob("AGENTS.md.edited-*"))
        self.assertEqual([path.read_bytes() for path in kept], [edited])
        self.assertEqual(kept[0].stat().st_mode & 0o777, 0o600)
        self.assertTrue(any(str(kept[0]) in line for line in report["report_lines"]))
        self.assertTrue(any(str(kept[0]) in line for line in report["notices"]))

        # Rules gone after an edit: no collision, the link returns, the edit is kept.
        second = agents.read_bytes() + b"\n- another edit\n"
        agents.write_bytes(second)
        self.remove(rule_file)
        report = activation.refresh("opencode")
        self.assertEqual(report["freshness"], "fresh", report)
        self.assertTrue(agents.is_symlink())
        self.assertEqual(sorted(path.read_bytes() for path in self.home.glob("AGENTS.md.edited-*")),
                         sorted([edited, second]))

    def test_a_user_link_in_place_of_the_render_is_preserved_when_rules_go(self):
        rule_file = self.seed_rule()
        agents = self.home / "AGENTS.md"
        self.run_activation()
        own = self.root / "my-agents.md"
        own.write_bytes(b"# my own global rules\n")
        self.remove(agents)
        agents.symlink_to(own)
        self.remove(rule_file)
        report = activation.refresh("opencode")
        self.assertIn(str(agents), report["preserved"])
        self.assertTrue(agents.is_symlink())
        self.assertEqual(os.readlink(agents), str(own))
        self.assertEqual(own.read_bytes(), b"# my own global rules\n")

    def test_an_edit_made_while_the_last_edit_is_kept_aside_is_put_back(self):
        self.seed_rule()
        agents = self.home / "AGENTS.md"
        self.run_activation()
        edited = agents.read_bytes() + b"\n- my own line\n"
        agents.write_bytes(edited)
        newer = edited + b"- and one more, typed meanwhile\n"
        real_move = activation.shutil.move

        def edit_then_move(source, target):
            if source == str(agents):
                Path(source).write_bytes(newer)
            return real_move(source, target)

        with mock.patch.object(activation.shutil, "move", side_effect=edit_then_move):
            with self.assertRaisesRegex(activation.ActivationError, "concurrent-successor"):
                activation.refresh("opencode")
        # Rollback puts the newer edit back; the earlier one stays kept aside.
        self.assertEqual(agents.read_bytes(), newer)
        self.assertEqual([path.read_bytes() for path in self.home.glob("AGENTS.md.edited-*")], [edited])
        # The next refresh keeps the newer edit too and rewrites the file.
        report = activation.refresh("opencode")
        self.assertEqual(report["freshness"], "fresh", report)
        self.assertEqual(agents.read_bytes(), self.expected_render())
        self.assertEqual(sorted(path.read_bytes() for path in self.home.glob("AGENTS.md.edited-*")),
                         sorted([edited, newer]))

    def set_carry(self, value):
        """Write the user's dispatch-defaults with `user_rules.opencode`, or remove the section."""
        user_file = activation.paths.hearting_config_dir() / "dispatch-defaults.yaml"
        user_file.parent.mkdir(parents=True, exist_ok=True)
        shipped = (Path(__file__).resolve().parents[2] / "profiles/dispatch-defaults.yaml").read_text()
        user_file.write_text(shipped + (f"\nuser_rules:\n  opencode: {value}\n" if value else ""))

    def test_switch_off_returns_the_link_and_keeps_every_user_byte(self):
        rule_file = self.seed_rule()
        agents = self.home / "AGENTS.md"
        config = self.home / "opencode.json"
        user_config = b'{"instructions": ["/home/someone/my-rules.md"]}\n'
        config.parent.mkdir(parents=True, exist_ok=True)
        config.write_bytes(user_config)

        report = self.run_activation()  # no switch written: on by default
        self.assertEqual(agents.read_bytes(), self.expected_render())
        self.assertTrue(any("now starts with your Claude user rules" in line
                            and "`opencode: off`" in line and "`user_rules:`" in line
                            for line in report["notices"]))

        self.set_carry("off")
        report = activation.refresh("opencode")
        self.assertEqual(report["freshness"], "fresh", report)
        self.assertTrue(agents.is_symlink())
        self.assertEqual(os.readlink(agents), str(Path(report["active_root"]) / "adapters/opencode/AGENTS.md"))
        self.assertTrue(any("no longer carries" in line for line in report["notices"]))
        self.assertEqual(list(self.home.glob("AGENTS.md.edited-*")), [])
        again = activation.refresh("opencode")  # idempotent: nothing to say, nothing changes
        self.assertEqual(again["freshness"], "fresh", again)
        self.assertEqual(again["notices"], [])
        self.assertTrue(agents.is_symlink())
        self.assertEqual(activation.status("opencode")["freshness"], "fresh")

        self.set_carry("carry")
        self.assertEqual(activation.refresh("opencode")["freshness"], "fresh")
        self.assertEqual(agents.read_bytes(), self.expected_render())
        self.set_carry(None)
        self.assertEqual(activation.refresh("opencode")["notices"], [])
        self.assertEqual(agents.read_bytes(), self.expected_render())

        # Off after a user edit: the edit is kept aside, then the link returns.
        edited = agents.read_bytes() + b"\n- mine\n"
        agents.write_bytes(edited)
        self.set_carry("off")
        activation.refresh("opencode")
        self.assertTrue(agents.is_symlink())
        self.assertEqual([path.read_bytes() for path in self.home.glob("AGENTS.md.edited-*")], [edited])
        self.assertEqual(rule_file.read_bytes(), self.RULE)
        self.assertEqual(config.read_bytes(), user_config)

    def test_notices_name_the_override_path_and_a_skipped_file_once(self):
        rule_file = self.seed_rule()
        (rule_file.parent / "legacy.md").write_bytes("한글 규칙\n".encode("cp949"))
        switch = self.root / "custom-defaults.yaml"  # absent file: still on
        with mock.patch.dict(os.environ, {"DISPATCH_DEFAULTS_CONFIG": str(switch)}):
            report = self.run_activation()
            start = [line for line in report["notices"] if "now starts" in line]
            self.assertEqual(len(start), 1, report["notices"])
            self.assertIn(str(switch), start[0])
            self.assertEqual(sum("skipped legacy.md" in line for line in report["notices"]), 1)
            again = activation.refresh("opencode")
            self.assertEqual(again["notices"], [])

    def test_a_user_link_never_reads_as_carried(self):
        self.seed_rule()
        self.set_carry("off")
        self.run_activation()
        agents = self.home / "AGENTS.md"
        own = self.root / "mine.md"
        own.write_text("# my own global rules\n")
        self.remove(agents)
        agents.symlink_to(own)
        self.set_carry("carry")
        report = activation.refresh("opencode")
        self.assertFalse(any("now starts" in line for line in report["notices"]), report["notices"])
        self.assertEqual(os.readlink(agents), str(own))

    def test_no_stop_notice_while_the_switch_is_on(self):
        rule_file = self.seed_rule()
        agents = self.home / "AGENTS.md"
        self.run_activation()
        # The user removes their only rule while the carry is on: the link returns quietly.
        self.remove(rule_file)
        report = activation.refresh("opencode")
        self.assertTrue(agents.is_symlink())
        self.assertFalse(any("no longer carries" in line for line in report["notices"]),
                         report["notices"])
        # The user puts their own link where the render goes while on: quiet on every refresh.
        rule_file.write_bytes(self.RULE)
        activation.refresh("opencode")
        self.assertFalse(agents.is_symlink())
        own = self.root / "mine.md"
        own.write_text("# my own global rules\n")
        self.remove(agents)
        agents.symlink_to(own)
        for _ in range(2):
            report = activation.refresh("opencode")
            self.assertEqual(report["notices"], [])
            self.assertEqual(os.readlink(agents), str(own))

    def test_the_old_one_line_form_turns_the_carry_off(self):
        self.seed_rule()
        self.run_activation()
        user_file = activation.paths.hearting_config_dir() / "dispatch-defaults.yaml"
        user_file.parent.mkdir(parents=True, exist_ok=True)
        user_file.write_text((Path(__file__).resolve().parents[2] / "profiles/dispatch-defaults.yaml")
                             .read_text() + "user_rules: opencode: off\n")
        report = activation.refresh("opencode")
        self.assertTrue((self.home / "AGENTS.md").is_symlink())
        self.assertTrue(any("no longer carries" in line for line in report["notices"]))

    def test_render_bytes_do_not_depend_on_the_claude_config_path(self):
        self.seed_rule()
        report = self.run_activation()
        self.assertEqual(report["freshness"], "fresh", report)
        other = self.root / "other-claude-home"
        (other / "rules").mkdir(parents=True)
        (other / "rules/external-communications-read-only.md").write_bytes(self.RULE)
        with mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(other)}):
            self.assertEqual(activation.status("opencode")["freshness"], "fresh")

    def test_v2_linked_packaged_update_and_repeat_keep_one_direct_bundle_import(self):
        for mode in ("linked", "packaged"):
            with self.subTest(mode=mode):
                report = self.run_activation(mode)
                self.assertEqual(report["freshness"], "fresh", report)
                self.assertFalse(self.js.exists() or self.js.is_symlink())
                self.assertFalse(self.package.is_symlink())
                active_module = Path(report["active_root"]) / "adapters/opencode/plugins/hearting-guards.js"
                self.assertIn(f'from {json.dumps(str(active_module))}', self.package.read_text())
                self.module.write_text(self.module.read_text() + "// next release\n")
                updated = activation.refresh("opencode")
                self.assertEqual(updated["freshness"], "fresh", updated)
                self.assertFalse(self.js.exists())
                self.assertIn(str(Path(updated["active_root"]) / "adapters/opencode/plugins/hearting-guards.js"),
                              self.package.read_text())
                self.assertEqual(activation.refresh("opencode")["freshness"], "fresh")

    def test_v1_compatibility_and_exact_owned_generation_changes(self):
        os.environ["OPENCODE_RUNTIME_VERSION"] = "1.4.0"
        self.assertEqual(self.run_activation()["freshness"], "fresh")
        self.assertTrue(self.js.is_symlink())
        self.assertFalse(self.package.exists())
        os.environ["OPENCODE_RUNTIME_VERSION"] = "2.0.32"
        self.assertEqual(activation.refresh("opencode")["freshness"], "fresh")
        self.assertFalse(self.js.exists())
        self.assertTrue(self.package.is_file())
        os.environ["OPENCODE_RUNTIME_VERSION"] = "1.4.0"
        self.assertEqual(activation.refresh("opencode")["freshness"], "fresh")
        self.assertTrue(self.js.is_symlink())
        self.assertFalse(self.package.exists())

    def test_disabled_dated_and_dangling_siblings_never_revive_or_change(self):
        self.js.parent.mkdir(parents=True)
        disabled = [self.js.with_name(self.js.name + suffix) for suffix in
                    (".v1-disabled-20261026", ".dup-disabled-20261029", ".disabled")]
        disabled[0].symlink_to(self.root / "old-missing-bundle.js")
        disabled[1].symlink_to(self.module)
        disabled[2].write_bytes(b"disabled user bytes\n")
        before = [self.snapshot(path) for path in disabled]
        for version in ("1.4.0", "invalid", "2.0.32"):
            os.environ["OPENCODE_RUNTIME_VERSION"] = version
            report = self.run_activation()
            self.assertEqual(report["freshness"], "fresh", report)
            self.assertFalse(self.js.exists() or self.js.is_symlink())
            self.assertEqual([self.snapshot(path) for path in disabled], before)
        self.assertTrue(self.package.is_file())  # a disabled JS does not disable V2
        inert = self.package.with_name("index.ts.disabled-20261029")
        self.package.rename(inert)
        before_package = self.snapshot(inert)
        report = activation.refresh("opencode")
        self.assertEqual(report["freshness"], "fresh", report)
        self.assertFalse(self.package.exists())
        self.assertFalse(self.js.exists())
        self.assertEqual(self.snapshot(inert), before_package)

    def test_unknown_keeps_the_single_recorded_carrier_and_recovers_it_when_missing(self):
        for version, carrier in (("1.4.0", self.js), ("2.0.32", self.package)):
            os.environ["OPENCODE_RUNTIME_VERSION"] = version
            self.run_activation()
            before = self.snapshot(carrier)[2]
            os.environ["OPENCODE_RUNTIME_VERSION"] = "invalid"
            report = activation.refresh("opencode")
            self.assertEqual(report["freshness"], "fresh", report)
            self.assertEqual(self.snapshot(carrier)[2], before)
            self.assertIn("unknown", " ".join(report["report_lines"]))
            self.remove(carrier)
            self.assertEqual(activation.refresh("opencode")["freshness"], "fresh")
            self.assertTrue(carrier.is_file())

    def test_fresh_unknown_fallback_is_explicit_and_uses_the_bounded_resolver(self):
        os.environ["OPENCODE_RUNTIME_VERSION"] = "invalid"
        report = self.run_activation()
        self.assertTrue(self.js.is_symlink())
        self.assertFalse(self.package.exists())
        self.assertIn("unknown; legacy JS compatibility fallback", " ".join(report["report_lines"]))
        import opencode_runtime
        os.environ.pop("OPENCODE_RUNTIME_VERSION")
        with mock.patch.object(opencode_runtime, "runtime_version", return_value=None):
            self.assertEqual(activation.projector.opencode_generation(), "unknown")

    def test_failed_absent_and_malformed_version_probes_remain_unknown(self):
        import opencode_runtime
        os.environ.pop("OPENCODE_RUNTIME_VERSION")
        binary = self.root / "bin/opencode"
        binary.parent.mkdir()
        for content in ("#!/bin/sh\nexit 1\n", "#!/bin/sh\nprintf 'not-a-version'\n"):
            binary.write_text(content)
            binary.chmod(0o755)
            os.environ["OPENCODE_BIN"] = str(binary)
            opencode_runtime.runtime_version.cache_clear()
            self.assertEqual(activation.projector.opencode_generation(), "unknown")
        os.environ["OPENCODE_BIN"] = str(self.root / "absent/opencode")
        opencode_runtime.runtime_version.cache_clear()
        self.assertEqual(activation.projector.opencode_generation(), "unknown")

    def test_package_directory_disable_and_unrelated_backup_names(self):
        self.js.parent.mkdir(parents=True)
        self.js.with_name("hearting-guards.js.bak").write_text("backup\n")
        self.js.with_name("other-guards.js.disabled").write_text("unrelated\n")
        inert = self.package.parent.with_name("hearting-guards.disabled")
        inert.symlink_to(self.root / "missing-package")
        before = self.snapshot(inert)
        report = self.run_activation()
        self.assertEqual(report["freshness"], "fresh", report)
        self.assertFalse(self.package.exists())
        self.assertEqual(self.snapshot(inert), before)
        os.environ["OPENCODE_RUNTIME_VERSION"] = "1.4.0"
        self.run_activation()
        self.assertTrue(self.js.is_symlink())  # neither .bak nor another ID disables this leaf

    def test_unknown_unowned_valid_package_is_preserved_without_adoption(self):
        self.package.parent.mkdir(parents=True)
        content = activation.projector.render_opencode_plugin(
            self.source / "adapters/opencode/plugins/hearting-guards/index.ts", self.module)
        self.package.write_text(content)
        before = self.snapshot(self.package)
        os.environ["OPENCODE_RUNTIME_VERSION"] = "invalid"
        report = self.run_activation()
        self.assertEqual(report["freshness"], "fresh", report)
        self.assertEqual(self.snapshot(self.package), before)
        self.assertNotIn(str(self.package), [entry["dest"] for entry in self.state()["owned_paths"]])
        self.assertTrue(activation._native_present("opencode"))

    def test_unknown_dual_layout_is_preserved_and_diagnosed(self):
        self.old_dual_receipt()
        before = (self.snapshot(self.js), self.snapshot(self.package))
        os.environ["OPENCODE_RUNTIME_VERSION"] = "invalid"
        report = activation.refresh("opencode")
        self.assertEqual(report["freshness"], "duplicate", report)
        self.assertIn("observed-local-file+package:generation-unknown", report["duplicate_sources"])
        self.assertEqual((self.snapshot(self.js), self.snapshot(self.package)), before)
        self.assertEqual(len([e for e in self.state()["owned_paths"] if e.get("guard") or
                             activation.projector.opencode_guard_leaf(Path(e["dest"]), self.home)]), 2)
        self.js.rename(self.js.with_name("hearting-guards.js.disabled"))
        self.remove(self.package)
        report = activation.refresh("opencode")
        self.assertEqual(report["freshness"], "missing", report)
        self.assertFalse(self.js.exists())
        self.assertFalse(self.package.exists())

    def test_exact_dual_receipt_retires_only_js_and_rollback_restores_both(self):
        self.old_dual_receipt()
        before = (self.snapshot(self.js), self.package.read_bytes(), activation._state_path("opencode").read_bytes())
        with mock.patch.dict(os.environ, {"HARNESS_RUNTIME_FAIL_AFTER": "1"}):
            with self.assertRaisesRegex(activation.ActivationError, "injected failure"):
                activation.refresh("opencode")
        self.assertEqual(os.readlink(self.js), before[0][2])
        self.assertEqual(self.package.read_bytes(), before[1])
        self.assertEqual(activation._state_path("opencode").read_bytes(), before[2])
        self.assertEqual(activation.refresh("opencode")["freshness"], "fresh")
        self.assertFalse(self.js.exists())
        self.assertNotIn(str(self.js), self.state()["discovery_paths"])

    def test_state_publication_failure_restores_retirement_and_render_with_canaries(self):
        self.old_dual_receipt()
        template = self.source / "adapters/opencode/plugins/hearting-guards/index.ts"
        template.write_text(template.read_text() + "// new render\n")
        inert = self.js.with_name("hearting-guards.js.disabled-rollback")
        inert.symlink_to(self.module)
        foreign = self.home / "plugins/user-plugin.js"
        foreign.write_bytes(b"// user plugin canary\n")
        before = (os.readlink(self.js), self.package.read_bytes(), activation._state_path("opencode").read_bytes(),
                  self.snapshot(inert), self.snapshot(foreign))
        original = activation._atomic_json

        def fail_state(path, data):
            if path == activation._state_path("opencode"):
                raise OSError("guard-state-publication-failure")
            return original(path, data)

        with mock.patch.object(activation, "_atomic_json", side_effect=fail_state):
            with self.assertRaisesRegex(OSError, "guard-state-publication-failure"):
                activation.refresh("opencode")
        self.assertEqual((os.readlink(self.js), self.package.read_bytes(), activation._state_path("opencode").read_bytes(),
                          self.snapshot(inert), self.snapshot(foreign)), before)

    def test_same_root_repoint_and_foreign_unowned_js_are_preserved(self):
        self.old_dual_receipt()
        other = self.source / "adapters/opencode/plugins/other.js"
        other.write_text("// user repoint\n")
        self.remove(self.js)
        self.js.symlink_to(other)
        before = self.snapshot(self.js)
        report = activation.refresh("opencode")
        self.assertEqual(report["freshness"], "duplicate", report)
        self.assertIn(str(self.js), report["user_changed"])
        self.assertEqual(self.snapshot(self.js), before)
        self.assertIn(str(self.js), activation.deactivate("opencode")["preserved"])
        self.assertEqual(self.snapshot(self.js), before)

    def test_foreign_files_and_edited_package_are_never_overwritten(self):
        self.run_activation()
        self.package.write_text(self.package.read_text() + "// user edit\n")
        before = self.snapshot(self.package)
        report = activation.refresh("opencode")
        self.assertEqual(report["freshness"], "duplicate", report)
        self.assertEqual(self.snapshot(self.package), before)
        self.js.write_text("// foreign plugin\n")
        before_js = self.snapshot(self.js)
        report = activation.refresh("opencode")
        self.assertEqual(report["freshness"], "duplicate", report)
        self.assertEqual(self.snapshot(self.js), before_js)
        self.package.write_bytes(b"\xff\xfe foreign bytes")
        report = activation.status("opencode")
        self.assertEqual(report["freshness"], "duplicate", report)
        self.assertEqual(self.package.read_bytes(), b"\xff\xfe foreign bytes")

    def test_missing_template_or_module_and_stale_binding_fail_health(self):
        self.run_activation()
        original = self.module.read_bytes()
        self.remove(self.module)
        self.assertEqual(activation.status("opencode")["freshness"], "missing")
        with self.assertRaisesRegex(activation.ActivationError, "module missing"):
            activation.refresh("opencode")
        self.module.write_bytes(original)
        self.package.write_text(self.package.read_text().replace(str(self.module), "/missing/guard.js"))
        self.assertFalse(activation.projector.opencode_guard_health(
            activation.projector.opencode_guard_layout(self.source, self.home)) == [])
        self.remove(self.source / "adapters/opencode/plugins/hearting-guards/index.ts")
        with self.assertRaises(activation.ActivationError):
            activation.refresh("opencode")

    def test_js_module_content_affects_linked_digest_without_flat_discovery(self):
        first = self.run_activation()["projection_digest"]
        self.module.write_text(self.module.read_text() + "// changed module\n")
        report = activation.status("opencode")
        self.assertNotEqual(first, report["projection_digest"])
        self.assertEqual(report["freshness"], "session-reload-needed")
        self.assertNotIn(str(self.js), report["discovery_paths"])

    def test_duplicate_file_package_npm_and_v1_loader_boundaries(self):
        self.run_activation()
        self.assertEqual(activation.duplicate_sources("opencode"), [])
        (self.home / "opencode.json").write_text('{"plugin":["hearting-opencode@1.0.0"]}')
        self.assertEqual(activation.duplicate_sources("opencode"), ["local+npm"])
        self.js.symlink_to(self.module)
        self.assertIn("local-file+package", activation.duplicate_sources("opencode"))
        os.environ["OPENCODE_RUNTIME_VERSION"] = "1.4.0"
        self.assertEqual(activation.duplicate_sources("opencode"), ["local+npm"])
        self.remove(self.js)
        self.assertEqual(activation.duplicate_sources("opencode"), [])

    def test_packaged_uninstall_leaves_an_unrecorded_link_named_not_removed(self):
        # An older installer's link into an earlier packaged bundle, with no activation record:
        # refresh names it and leaves it; uninstall still leaves it (stale-leftovers
        # review 🔴4) — deletion authority is the exact record match only, even
        # though the bundles directory itself is retired with the activation.
        report = self.run_activation("packaged")
        older = Path(report["active_root"]).parent.parent / "older" / "source"
        target = older / "adapters/opencode/agents/handmade/handmade.md"
        target.parent.mkdir(parents=True)
        target.write_text("# handmade\n")
        (older / "harness-manifest.json").write_text("{}\n")
        left = self.home / "agents/handmade.md"
        left.symlink_to(target)
        self.assertIn("unmanaged-extra:agents/handmade.md", activation.refresh("opencode")["duplicate_sources"])
        self.assertTrue(left.is_symlink() and left.exists())
        self.assertNotIn(str(left), activation.deactivate("opencode")["removed"])
        self.assertFalse(older.exists())
        self.assertTrue(left.is_symlink(), left)


class ManagedCopyProjectionHealthTest(unittest.TestCase):
    def test_copy_health_requires_matching_regular_file_bytes_and_mode(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "source.sh"
            dest = root / "projected.sh"
            source.write_bytes(b"#!/bin/sh\necho managed\n")
            source.chmod(0o755)
            entry = {"source": str(source), "dest": str(dest), "kind": "copy"}

            dest.write_bytes(source.read_bytes())
            dest.chmod(0o755)
            self.assertEqual(activation._entries_healthy([entry]), (False, False))

            dest.write_bytes(b"changed bytes\n")
            dest.chmod(0o755)
            self.assertEqual(activation._entries_healthy([entry]), (False, True))

            dest.write_bytes(source.read_bytes())
            dest.chmod(0o644)
            self.assertEqual(activation._entries_healthy([entry]), (False, True))

            # destructive-ok: reason=exercise the missing projected-copy state; boundary=dest leaf under this test's TemporaryDirectory root
            dest.unlink()
            self.assertEqual(activation._entries_healthy([entry]), (True, False))

            # Even a symlink to the expected source is the wrong managed kind.
            dest.symlink_to(source)
            self.assertEqual(activation._entries_healthy([entry]), (False, True))
            self.assertTrue(dest.is_symlink())
            self.assertEqual(dest.resolve(), source.resolve())

            foreign = root / "foreign.sh"
            foreign.write_bytes(source.read_bytes())
            foreign.chmod(0o755)
            # destructive-ok: reason=replace this test's expected-source symlink with a foreign symlink; boundary=dest leaf under this test's TemporaryDirectory root
            dest.unlink()
            dest.symlink_to(foreign)
            self.assertEqual(activation._entries_healthy([entry]), (False, True))
            self.assertTrue(dest.is_symlink())
            self.assertEqual(dest.resolve(), foreign.resolve())

            # destructive-ok: reason=replace this test's foreign symlink with a directory; boundary=dest leaf under this test's TemporaryDirectory root
            dest.unlink()
            dest.mkdir()
            self.assertEqual(activation._entries_healthy([entry]), (False, True))


class ModelFollowOrderTest(unittest.TestCase):
    """A refresh settles the user's model table before the agent definitions are drawn."""

    def test_refresh_follows_the_table_first_and_the_definitions_see_the_new_table(self):
        sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "utilities"))
        import model_follow
        source = Path(__file__).resolve().parents[2]
        rows = tuple({"id": name, "family": "gpt", "version": version, "visible": True,
                      "deprecated": False, "efforts": None, "cost": None, "upgrade": None,
                      "min_cli": None}
                     for name, version in (("gpt-6.2-sol", (6, 2)), ("gpt-6-luna", (6,)),
                                           ("gpt-6.3-sol", (6, 3))))
        catalog = SimpleNamespace(state="available", rows=rows, client_version=None)
        with tempfile.TemporaryDirectory() as temporary:
            with fixture_env.patched_environment(Path(temporary) / "fixture", source):
                activation.activate("codex", "linked", str(source))
                conf = activation.paths.runtime_home("codex") / "agent-config" / "models.conf"
                shipped = conf.read_bytes()
                seen = []
                real = activation._native_agent_entries

                def spy(*args, **kwargs):
                    seen.append(conf.read_bytes())
                    return real(*args, **kwargs)

                with mock.patch.object(model_follow, "_catalog", return_value=catalog), \
                        mock.patch.object(model_follow, "installed_cli", return_value=(None, None)), \
                        mock.patch.object(activation, "_native_agent_entries", side_effect=spy):
                    report = activation.refresh("codex")
                    again = activation.refresh("codex")
                self.assertIn(b"CFG_TIER_DEEP_MODEL=gpt-6.2-sol", shipped)
                self.assertTrue(seen)
                # every drawing of the definitions (the first refresh's included) saw the new table
                self.assertTrue(all(b"CFG_TIER_DEEP_MODEL='gpt-6.3-sol'" in text for text in seen))
                self.assertTrue(any(line.startswith("model follow: codex tier/deep gpt-6.2-sol -> gpt-6.3-sol")
                                    for line in report["model_follow_lines"]), report["model_follow_lines"])
                self.assertTrue(list(conf.parent.glob("models.conf.bak*")))
                self.assertEqual(again["model_follow_lines"], [])  # the second run changes nothing
                self.assertEqual(again["freshness"], "fresh")


class CodexHookTrustTest(unittest.TestCase):
    def test_codex_projection_binds_the_herdr_home_consumer_path(self):
        with tempfile.TemporaryDirectory() as temporary:
            home = Path(temporary) / "codex"
            with mock.patch.object(activation.paths, "runtime_home", return_value=home):
                entries = activation._linked_entries("codex", REPO_ROOT, "global")
        integration = [entry for entry in entries
                       if Path(entry["dest"]).name == "herdr-agent-state.sh"]
        self.assertEqual(len(integration), 1, integration)
        self.assertEqual(Path(integration[0]["source"]),
                         REPO_ROOT / "adapters/codex/hooks/herdr-agent-state.sh")
        self.assertEqual(Path(integration[0]["dest"]), home / "herdr-agent-state.sh")

    def test_activation_publishes_the_receipt_and_deactivation_restores_its_hash(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = Path(__file__).resolve().parents[2]
            calls = []

            def record(home, hooks_file, previous, **_kwargs):
                calls.append((home, hooks_file, previous))
                self.assertTrue((home / "hooks.json").is_symlink())
                config = home / "config.toml"
                with config.open("a", encoding="utf-8") as handle:
                    handle.write('\n[hooks.state."fixture-key"]\ntrusted_hash = "sha256:fixture"\n')
                return {"record": {"schema": 1, "hooks": {"fixture-key": {
                    "source": str(hooks_file), "written_hash": "sha256:fixture",
                    "baseline_present": False, "baseline_value": None}}},
                    "status": "recorded", "report_lines": []}

            with fixture_env.patched_environment(root / "fixture", source), \
                    mock.patch.object(codex_hook_trust, "record_managed_trust", side_effect=record):
                activation.activate("codex", "linked", str(source))
                state = activation._load_json(activation._state_path("codex"))
                self.assertEqual(state["managed_config"]["codex_hook_trust"]["hooks"]["fixture-key"][
                    "written_hash"], "sha256:fixture")
                self.assertEqual(len(calls), 1)
                activation.deactivate("codex")
                config = activation.paths.runtime_home("codex") / "config.toml"
                self.assertFalse(config.exists())

    def test_state_publication_failure_rolls_back_the_native_trust_write(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = Path(__file__).resolve().parents[2]
            original_atomic_json = activation._atomic_json

            def record(home, hooks_file, previous, **_kwargs):
                with (home / "config.toml").open("a", encoding="utf-8") as handle:
                    handle.write('\n[hooks.state."fixture-key"]\ntrusted_hash = "sha256:fixture"\n')
                return {"record": {"schema": 1, "hooks": {"fixture-key": {
                    "source": str(hooks_file), "written_hash": "sha256:fixture",
                    "baseline_present": False, "baseline_value": None}}},
                    "status": "recorded", "report_lines": []}

            def fail_state(path, payload):
                if Path(path) == activation._state_path("codex"):
                    raise OSError("fixture-state-publication-failed")
                return original_atomic_json(path, payload)

            with fixture_env.patched_environment(root / "fixture", source), \
                    mock.patch.object(codex_hook_trust, "record_managed_trust", side_effect=record), \
                    mock.patch.object(activation, "_atomic_json", side_effect=fail_state):
                with self.assertRaisesRegex(OSError, "fixture-state-publication-failed"):
                    activation.activate("codex", "linked", str(source))
                home = activation.paths.runtime_home("codex")
                self.assertFalse((home / "config.toml").exists())
                self.assertFalse((home / "hooks.json").exists())
                self.assertFalse(activation._state_path("codex").exists())

    def test_native_hash_upsert_uses_resolved_config_and_preserves_disabled_sibling(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            home = root / "codex-home"
            home.mkdir()
            active = root / "active"
            active.mkdir()
            hooks = active / "hooks.json"
            hooks.write_text('{"hooks":{"Stop":[{"hooks":[{"type":"command","command":"true"}]}]}}')
            (home / "hooks.json").symlink_to(hooks)
            target = root / "external-config.toml"
            target.write_text('[hooks.state."stable-key"]\nenabled = false\n')
            target.chmod(0o640)
            config = home / "config.toml"
            config.symlink_to(os.path.relpath(target, home))
            observed = {}

            class Server:
                def __init__(self, command, cwd, *, env=None):
                    observed.update(command=command, cwd=cwd, env=env)
                def request(self, method, params, *, timeout=5):
                    observed.setdefault("calls", []).append((method, params, timeout))
                    if method == "hooks/list":
                        return {"data": [{"cwd": str(Path(os.environ.get("TMPDIR") or "/tmp").resolve()),
                                          "hooks": [{"sourcePath": str(hooks), "key": "stable-key",
                                                     "currentHash": "sha256:new", "trustStatus": "untrusted",
                                                     "enabled": False}]}]}
                    if method == "config/batchWrite":
                        self.params = params
                        target.write_text('[hooks.state."stable-key"]\nenabled = false\ntrusted_hash = "sha256:new"\n')
                        return {}
                    return {}
                def notify(self, method):
                    observed.setdefault("notifications", []).append(method)
                def close(self):
                    observed["closed"] = True

            fake_client = type("Client", (), {
                "AppServer": Server,
                "same_source": staticmethod(lambda raw, expected: Path(raw).samefile(expected)),
            })
            with mock.patch.object(codex_hook_trust, "_status_client", return_value=fake_client):
                result = codex_hook_trust.record_managed_trust(home, hooks, None, command=["fixture"])
            self.assertEqual(result["status"], "recorded")
            self.assertEqual(result["record"]["hooks"]["stable-key"]["written_hash"], "sha256:new")
            self.assertTrue(config.is_symlink())
            self.assertEqual(target.stat().st_mode & 0o777, 0o640)
            self.assertIn("enabled = false", target.read_text())
            write = next(params for method, params, _ in observed["calls"] if method == "config/batchWrite")
            self.assertEqual(write["filePath"], str(target))
            self.assertTrue(write["reloadUserConfig"])
            self.assertNotIn("enabled", json.dumps(write))
            self.assertEqual(write["edits"][0]["keyPath"], "hooks.state")
            self.assertEqual(observed["env"]["CODEX_HOME"], str(home))

    def test_restorer_only_changes_its_owned_trusted_hash_leaf(self):
        original = ('[hooks.state."key"]\nenabled = false\ntrusted_hash = "sha256:owned"\n'
                    '\n[other]\nvalue = 1\n')
        record = {"hooks": {"key": {"written_hash": "sha256:owned", "baseline_present": False}}}
        restored, reports = codex_hook_trust.restore_trust_text(original, record)
        self.assertEqual(reports, [])
        self.assertIn("enabled = false", restored)
        self.assertNotIn("trusted_hash", restored)
        self.assertIn("[other]", restored)
        import tomllib
        self.assertEqual(tomllib.loads(restored)["hooks"]["state"]["key"]["enabled"], False)

    def test_restorer_removes_an_empty_owned_table_before_an_unrelated_table(self):
        original = ('[hooks.state."key"]\ntrusted_hash = "sha256:owned"\n'
                    '\n[projects."/mine"]\ntrust_level = "trusted"\n')
        record = {"hooks": {"key": {"written_hash": "sha256:owned", "baseline_present": False}}}
        restored, reports = codex_hook_trust.restore_trust_text(original, record)
        self.assertEqual(reports, [])
        self.assertNotIn("[hooks.state.", restored)
        import tomllib
        self.assertEqual(tomllib.loads(restored)["projects"]["/mine"]["trust_level"], "trusted")

    def test_restorer_removes_one_separator_with_an_empty_owned_table(self):
        original = ('[hooks.state."key"]\ntrusted_hash = "sha256:owned"\n'
                    '\n[projects."/mine"]\ntrust_level = "trusted"\n')
        record = {"hooks": {"key": {"written_hash": "sha256:owned", "baseline_present": False}}}
        restored, reports = codex_hook_trust.restore_trust_text(original, record)
        self.assertEqual(reports, [])
        self.assertEqual(restored, '[projects."/mine"]\ntrust_level = "trusted"\n')
        import tomllib
        self.assertEqual(tomllib.loads(restored)["projects"]["/mine"]["trust_level"], "trusted")


class RuntimeSnapshotTest(unittest.TestCase):
    # destructive-ok: reason=exercise added and deleted source fingerprints; boundary=entry.py and new_entry.py under this test TemporaryDirectory
    def test_launch_revision_tracks_source_but_not_unversioned_work_outputs(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            def git(*args):
                subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True)
            git("init", "-q")
            (root / "utilities").mkdir()
            source = root / "utilities" / "entry.py"
            source.write_text("original\n")
            git("add", ".")
            git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.org", "commit", "-qm", "base")
            initial = activation.source_revision(root, runtime_launch=True)
            (root / "final_report.md").write_text("work output\n")
            self.assertEqual(activation.source_revision(root, runtime_launch=True), initial)
            # Both modes now share one root-level filter (`_release_content_skip`):
            # an untracked top-level work output is not release content in either
            # mode, so the default call agrees with the launch call here too.
            self.assertEqual(activation.source_revision(root), initial)
            addition = root / "utilities" / "new_entry.py"
            addition.write_text("new runtime code\n")
            self.assertNotEqual(activation.source_revision(root, runtime_launch=True), initial)
            addition.unlink()
            source.write_text("changed\n")
            self.assertNotEqual(activation.source_revision(root, runtime_launch=True), initial)
            source.unlink()
            self.assertNotEqual(activation.source_revision(root, runtime_launch=True), initial)
    def test_release_revision_ignores_runtime_grounding_markers(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "RELEASE_VERSION").write_text("v1.2.3\n", encoding="utf-8")
            (root / "core").mkdir()
            (root / "core" / "CORE.md").write_text("stable\n", encoding="utf-8")
            expected = activation.source_revision(root)

            for marker in (
                ".capability-grounding",
                ".route-grounding",
                ".core-grounding",
                ".spec-grounding",
            ):
                marker_root = root / marker
                marker_root.mkdir()
                (marker_root / "session.json").write_text("{}\n", encoding="utf-8")
                self.assertEqual(activation.source_revision(root), expected, marker)

            (root / "core" / "CORE.md").write_text("changed\n", encoding="utf-8")
            self.assertNotEqual(activation.source_revision(root), expected)

    def test_runtime_activate_defaults_to_packaged_snapshot(self):
        args = installer.build_parser().parse_args(
            ["runtime", "activate", "--runtime", "codex"]
        )
        self.assertEqual(args.mode, "packaged")

    def test_snapshot_and_restore_preserve_live_managed_session_sockets(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            state = root / ".harness"
            managed = state / "managed-sessions" / "live"
            managed.mkdir(parents=True)
            current = state / "activation.json"
            current.write_text("before\n", encoding="utf-8")
            socket_path = managed / "app-server.sock"
            listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            # Bind the same real socket without spending AF_UNIX's path budget
            # on the runner's potentially long temporary-directory prefix.
            with chdir(root):
                listener.bind(str(socket_path.relative_to(root)))
            try:
                record = activation._copy_snapshot(
                    state, root / "backup", 0,
                    preserve_names=("managed-sessions",),
                )
                self.assertFalse(
                    (Path(record["backup"]) / "managed-sessions").exists())
                current.write_text("after\n", encoding="utf-8")
                (state / "new-projection").write_text("remove me\n", encoding="utf-8")
                record["postimage"] = activation.safe_fs.capture_state(
                    state, exclude_names=("managed-sessions",)
                ).public()
                activation._restore([record])
                self.assertEqual(current.read_text(encoding="utf-8"), "before\n")
                self.assertFalse((state / "new-projection").exists())
                self.assertTrue(socket_path.is_socket())
            finally:
                listener.close()

    def test_preserved_runtime_directory_rejects_symlink(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            state = root / ".harness"
            state.mkdir()
            outside = root / "outside"
            outside.mkdir()
            (state / "managed-sessions").symlink_to(outside, target_is_directory=True)
            with self.assertRaises(activation.ActivationError):
                activation._copy_snapshot(
                    state, root / "backup", 0,
                    preserve_names=("managed-sessions",),
                )


class ReleaseContentSkipTest(unittest.TestCase):
    """`_release_content_skip` is the one filter cleanliness, copy, and the
    bundle key share: a root-level untracked item (e.g. an unversioned
    `dist/` build output) is not release content anywhere."""

    def _git_checkout(self, root: Path) -> Path:
        checkout = root / "checkout"
        checkout.mkdir()

        def git(*args):
            subprocess.run(["git", "-C", str(checkout), *args], check=True, capture_output=True)

        git("init", "-q")
        (checkout / "utilities").mkdir()
        (checkout / "utilities" / "tool.py").write_text("print(1)\n", encoding="utf-8")
        git("add", ".")
        git(
            "-c", "user.name=Fixture", "-c", "user.email=fixture@example.org",
            "commit", "-qm", "base",
        )
        return checkout

    def test_packaged_ignores_root_untracked_release_output(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            checkout = self._git_checkout(root)
            dist = checkout / "dist"
            dist.mkdir()
            (dist / "a.tgz").write_bytes(b"binary")

            revision = activation.source_revision(checkout)
            self.assertNotIn("+dirty:", revision)

            state_home = root / "codex-home"
            previous = os.environ.get("CODEX_HOME")
            os.environ["CODEX_HOME"] = str(state_home)
            try:
                bundle_source = activation._build_bundle("codex", checkout, revision, "global")
            finally:
                if previous is None:
                    os.environ.pop("CODEX_HOME", None)
                else:
                    os.environ["CODEX_HOME"] = previous

            self.assertFalse((bundle_source / "dist").exists())
            self.assertTrue((bundle_source / "utilities" / "tool.py").is_file())

    def test_source_dir_untracked_file_stays_dirty_in_both_modes(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            checkout = self._git_checkout(root)
            baseline_launch = activation.source_revision(checkout, runtime_launch=True)
            baseline_default = activation.source_revision(checkout)
            (checkout / "utilities" / "new.py").write_text("print(2)\n", encoding="utf-8")
            self.assertNotEqual(
                activation.source_revision(checkout, runtime_launch=True), baseline_launch
            )
            self.assertNotEqual(activation.source_revision(checkout), baseline_default)


class SurfaceSkewTest(unittest.TestCase):
    """The four install surfaces are updated by two different commands and drift apart.

    Regression bar for 2026-08-19: a runtime activation advanced ~/.claude while the
    managed release tree stayed behind, so `fleet` — which resolves through
    ~/.local/share/hearting/current — kept running the old code while every existing
    check reported success. The release surface appeared in no diagnostic at all.
    """

    def _surface(self, root: Path, subtree_body: str, marker: str = None) -> Path:
        (root / "tools").mkdir(parents=True)
        (root / "tools" / "fleet.py").write_text(subtree_body, encoding="utf-8")
        for name in ("adapters", "capabilities", "core", "hooks", "roles", "utilities"):
            (root / name).mkdir()
            (root / name / "shared.md").write_text("same everywhere\n", encoding="utf-8")
        if marker is not None:
            (root / ".hearting-release.json").write_text(
                '{"version": "%s"}\n' % marker, encoding="utf-8"
            )
        return root

    def test_identical_content_across_surface_kinds_is_not_skew(self):
        with tempfile.TemporaryDirectory() as temporary:
            # Same code, different surface kind: only the release carries the release
            # marker, exactly as on disk. A whole-tree digest calls that a difference and
            # would report permanent false skew — which is why subtrees are compared.
            release = self._surface(Path(temporary) / "release", "same\n", marker="v1.0.0")
            bundle = self._surface(Path(temporary) / "bundle", "same\n")
            self.assertNotEqual(
                activation._tree_digest(release), activation._tree_digest(bundle),
                "whole-tree digests differ across kinds — the reason subtrees are used",
            )
            self.assertEqual(
                activation._surface_digests(release), activation._surface_digests(bundle)
            )

    def test_release_behind_a_runtime_is_reported_and_names_the_subtree(self):
        with tempfile.TemporaryDirectory() as temporary:
            release = self._surface(Path(temporary) / "release", "old\n", marker="v1.0.0")
            current = self._surface(Path(temporary) / "runtime", "new\n")
            original = activation._load_json

            def fake_load(path):
                if path.name == "activation.json":
                    return {"active_root": str(current), "active_revision": "abc123"}
                return original(path)

            activation._load_json = fake_load
            try:
                report = activation.surface_skew(release)
            finally:
                activation._load_json = original

            self.assertFalse(report["ok"])
            self.assertEqual([entry["subtree"] for entry in report["skewed"]], ["tools"])
            groups = report["skewed"][0]["groups"]
            self.assertIn(["release"], groups)
            self.assertIn(sorted(activation.RUNTIMES), groups)
            self.assertIn("release", report["compared"])

    def test_loop_runtime_logs_do_not_read_as_skew(self):
        """A bundle copied from a checkout carries git-ignored loop logs; a release never
        does. Digesting them reported permanent `adapters` skew with identical code."""
        with tempfile.TemporaryDirectory() as temporary:
            release = self._surface(Path(temporary) / "release", "same\n", marker="v1.0.0")
            bundle = self._surface(Path(temporary) / "bundle", "same\n")
            # `loops/` itself is tracked (README, .gitignore, drill cases), so it exists in
            # BOTH trees; only the run output inside it is ephemeral and bundle-only.
            for root in (release, bundle):
                (root / "adapters" / "loops").mkdir(parents=True)
                (root / "adapters" / "loops" / "README.md").write_text(
                    "tracked\n", encoding="utf-8"
                )
            (bundle / "adapters" / "loops" / "oncall.log").write_text(
                "run output\n", encoding="utf-8"
            )
            self.assertEqual(
                activation._surface_digests(release)["adapters"],
                activation._surface_digests(bundle)["adapters"],
            )
            # A tracked `.log` fixture is source and must still count.
            fixture = bundle / "adapters" / "tests" / "fixtures"
            fixture.mkdir(parents=True)
            (fixture / "jobs_route.log").write_text("fixture\n", encoding="utf-8")
            self.assertNotEqual(
                activation._surface_digests(release)["adapters"],
                activation._surface_digests(bundle)["adapters"],
            )

    def test_default_tree_digest_is_unchanged_by_the_skip_hook(self):
        """`_bundle_checksum` persists this value in bundle metadata; adding the optional
        filter must not move it for callers that pass no filter."""
        with tempfile.TemporaryDirectory() as temporary:
            root = self._surface(Path(temporary) / "tree", "body\n")
            loops = root / "adapters" / "loops"
            loops.mkdir(parents=True)
            (loops / "oncall.log").write_text("run output\n", encoding="utf-8")
            with_log = activation._tree_digest(root)
            (loops / "oncall.log").write_text("different\n", encoding="utf-8")
            self.assertNotEqual(with_log, activation._tree_digest(root))

    def test_absent_surface_is_not_skew(self):
        with tempfile.TemporaryDirectory() as temporary:
            missing = Path(temporary) / "never-installed"
            original = activation._load_json
            activation._load_json = lambda path: None
            try:
                report = activation.surface_skew(missing)
            finally:
                activation._load_json = original
            self.assertTrue(report["ok"])
            self.assertEqual(report["compared"], [])
            self.assertTrue(all(not s["present"] for s in report["surfaces"]))


class BundleRuntimeStateTest(unittest.TestCase):
    """A release bundle is immutable; runtime state written inside it is a finding."""

    def _bundle(self, root: Path) -> Path:
        source = root / "runtime-home" / ".harness" / "bundles" / "release-v1-aaa" / "source"
        (source / "utilities").mkdir(parents=True)
        return source

    def test_reports_state_written_inside_the_active_bundle(self):
        with tempfile.TemporaryDirectory() as temporary:
            source = self._bundle(Path(temporary))
            governor = ".runtime/model-worker-governor"
            (source / ".agent_reports" / governor).mkdir(parents=True)
            (source / "utilities" / ".agent_reports" / governor).mkdir(parents=True)
            found = activation.bundle_runtime_state(source)
            self.assertEqual(
                found,
                sorted(
                    [
                        str(source / ".agent_reports"),
                        str(source / "utilities" / ".agent_reports"),
                    ]
                ),
            )

    def test_clean_bundle_reports_nothing(self):
        with tempfile.TemporaryDirectory() as temporary:
            source = self._bundle(Path(temporary))
            self.assertEqual(activation.bundle_runtime_state(source), [])

    def test_a_linked_checkout_is_never_scanned(self):
        with tempfile.TemporaryDirectory() as temporary:
            checkout = Path(temporary) / "checkout"
            (checkout / ".agent_reports").mkdir(parents=True)
            self.assertEqual(activation.bundle_runtime_state(checkout), [])

    def test_nested_state_is_not_double_reported(self):
        with tempfile.TemporaryDirectory() as temporary:
            source = self._bundle(Path(temporary))
            nested = source / ".agent_reports" / "inner" / ".claude_reports"
            nested.mkdir(parents=True)
            self.assertEqual(
                activation.bundle_runtime_state(source),
                [str(source / ".agent_reports")],
            )


class LinkedReleaseBundleTest(unittest.TestCase):
    """Defect Q: a packaged bundle copied from an immutable managed release gave
    one content two paths, and `resolve_agent_home()` ranks the runtime's own
    bundle pointer above the managed `current` pointer -- so codex/opencode
    resolved AGENT_HOME to the bundle while the registry sealed the release, and
    every launch without an explicit AGENT_HOME failed launch-runtime-root-mismatch."""

    def _release(self, root: Path, version: str = "v9.9.9") -> Path:
        release = root / "releases" / version
        (release / "core").mkdir(parents=True)
        (release / "core" / "CORE.md").write_text("release core\n", encoding="utf-8")
        (release / "utilities").mkdir()
        (release / "utilities" / "tool.py").write_text("print(1)\n", encoding="utf-8")
        (release / "RELEASE_VERSION").write_text(version + "\n", encoding="utf-8")
        return release

    def _checkout(self, root: Path) -> Path:
        checkout = root / "checkout"
        (checkout / "core").mkdir(parents=True)
        (checkout / "core" / "CORE.md").write_text("dev core\n", encoding="utf-8")
        return checkout

    def _build(self, source: Path, state_home: Path, runtime: str = "codex"):
        import os
        previous = os.environ.get("CODEX_HOME")
        os.environ["CODEX_HOME"] = str(state_home)
        try:
            revision = activation.source_revision(source)
            return activation._build_bundle(runtime, source, revision, "global"), revision
        finally:
            if previous is None:
                os.environ.pop("CODEX_HOME", None)
            else:
                os.environ["CODEX_HOME"] = previous

    def test_a_managed_release_is_linked_not_copied(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            release = self._release(root)
            bundle_source, revision = self._build(release, root / "codex-home")
            self.assertTrue(revision.startswith("release:"), revision)
            self.assertTrue(bundle_source.is_symlink())
            self.assertEqual(
                Path(os.path.realpath(bundle_source)), Path(os.path.realpath(release))
            )
            # The link is the whole bundle payload: nothing was duplicated.
            self.assertFalse((bundle_source.parent / "source" / "utilities").is_symlink())
            self.assertTrue((bundle_source / "utilities" / "tool.py").is_file())

    def test_the_bundle_pointer_and_the_release_are_one_object(self):
        # The exact condition defect Q needed: two paths, one content. After the
        # fix the two candidate AGENT_HOME values name one filesystem object, so
        # every consumer that resolves a path (launch tuple, runtime-root guard)
        # reaches the same identity and the mismatch cannot be constructed.
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            release = self._release(root)
            bundle_source, _ = self._build(release, root / "codex-home")
            self.assertNotEqual(str(bundle_source), str(release))
            self.assertTrue(activation._same_tree(bundle_source, release))
            self.assertEqual(
                (bundle_source / "core" / "CORE.md").read_text(encoding="utf-8"),
                (release / "core" / "CORE.md").read_text(encoding="utf-8"),
            )

    def test_a_dev_checkout_is_still_copied(self):
        # A checkout is mutable, so the bundle must still freeze it.
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            checkout = self._checkout(root)
            bundle_source, revision = self._build(checkout, root / "codex-home")
            self.assertFalse(revision.startswith("release:"), revision)
            self.assertFalse(bundle_source.is_symlink())
            self.assertTrue((bundle_source / "core" / "CORE.md").is_file())
            checkout_core = checkout / "core" / "CORE.md"
            checkout_core.write_text("mutated\n", encoding="utf-8")
            self.assertEqual(
                (bundle_source / "core" / "CORE.md").read_text(encoding="utf-8"),
                "dev core\n",
            )

    def test_rebuilding_reuses_the_link_and_repairs_a_repointed_one(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            release = self._release(root)
            bundle_source, _ = self._build(release, root / "codex-home")
            again, _ = self._build(release, root / "codex-home")
            self.assertEqual(bundle_source, again)
            elsewhere = self._release(root, "v8.8.8")
            # destructive-ok: reason=repoint the bundle link so the repair path has something stale to fix; boundary=the one symlink this test just created under its own temporary codex home
            bundle_source.unlink()
            os.symlink(elsewhere, bundle_source, target_is_directory=True)
            repaired, _ = self._build(release, root / "codex-home")
            self.assertTrue(activation._same_tree(repaired, release))

    def test_rebuilding_retires_only_linked_bundles_whose_release_is_gone(self):
        import shutil
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            home = root / "codex-home"
            old = self._release(root, "v1.0.0")
            active = self._release(root, "v1.0.1")
            live = self._release(root, "v1.0.2")
            old_bundle, _ = self._build(old, home)
            active_bundle, _ = self._build(active, home)
            live_bundle, _ = self._build(live, home)
            copy_bundle, _ = self._build(self._checkout(root), home)
            (home / ".harness").mkdir(exist_ok=True)
            (home / ".harness" / "activation.json").write_text(
                json.dumps({"active_root": str(active_bundle)}), encoding="utf-8"
            )
            bundles = old_bundle.parent.parent
            dangling = root / "gone"
            staging = bundles / ".staging-left"
            staging.mkdir()
            os.symlink(dangling, staging / "source", target_is_directory=True)
            (staging / "bundle.json").write_text('{"source_link": true}', encoding="utf-8")
            unmarked = bundles / "unmarked"
            unmarked.mkdir()
            os.symlink(dangling, unmarked / "source", target_is_directory=True)
            foreign = bundles / "foreign"
            os.symlink(live_bundle.parent, foreign, target_is_directory=True)
            # destructive-ok: reason=make two linked bundles dangle by removing release trees this test created; boundary=v1.0.0 release dir inside this test's own temporary directory
            shutil.rmtree(old)
            # destructive-ok: reason=make the recorded active bundle dangle too; boundary=v1.0.1 release dir inside this test's own temporary directory
            shutil.rmtree(active)

            self._build(self._release(root, "v1.1.0"), home)

            self.assertFalse(os.path.lexists(old_bundle.parent))
            for survivor in (
                active_bundle.parent, live_bundle.parent, copy_bundle.parent,
                staging, unmarked, foreign,
            ):
                self.assertTrue(os.path.lexists(survivor), survivor)
            self.assertTrue(live.is_dir())


    def test_prune_preserves_unexpected_content_in_dangling_marked_bundle(self):
        import json
        import os
        import shutil
        from unittest import mock
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            home = root / "codex-home"
            release = self._release(root, "v1.0.0")
            source, _ = self._build(release, home)
            bundle = source.parent
            # Retire the release, then add content that activation did not create.
            # destructive-ok: reason=make the linked source dangling for the ownership fixture; boundary=the release created inside this test's temporary directory
            shutil.rmtree(release)
            foreign = bundle / "operator-data"
            foreign.write_text("keep\n", encoding="utf-8")
            self._build(self._release(root, "v1.1.0"), home)
            self.assertTrue(foreign.exists())

    def test_prune_does_not_treat_stat_error_as_dangling(self):
        import os
        from unittest import mock
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            home = root / "codex-home"
            release = self._release(root, "v2.0.0")
            source, _ = self._build(release, home)
            bundle = source.parent
            real_stat = os.stat
            target_stat_denials = []
            def denied(path, *args, **kwargs):
                if Path(path) == source and kwargs.get("follow_symlinks", True):
                    target_stat_denials.append(Path(path))
                    raise PermissionError("fixture stat denied")
                return real_stat(path, *args, **kwargs)
            with mock.patch.object(activation.os, "stat", side_effect=denied):
                self._build(self._release(root, "v2.1.0"), home)
            self.assertTrue(target_stat_denials, "fixture must reach the followed source target")
            self.assertTrue(bundle.exists())

    def test_discarding_a_linked_bundle_never_removes_the_release(self):
        import shutil
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            release = self._release(root)
            bundle_source, _ = self._build(release, root / "codex-home")
            bundles = bundle_source.parent.parent
            # destructive-ok: reason=prove the linked release survives losing its bundle store; boundary=the bundle root inside this test's own temporary directory
            shutil.rmtree(bundles)
            self.assertFalse(bundles.exists())
            self.assertTrue(release.is_dir())
            self.assertTrue((release / "utilities" / "tool.py").is_file())

    def test_a_linked_bundle_is_not_scanned_as_bundle_residue(self):
        # bundle_runtime_state walks the active bundle to find runtime state
        # written inside an immutable tree. A linked bundle owns no tree, so
        # walking it would descend into the release and report the release's own
        # contents as this bundle's residue.
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            release = self._release(root)
            (release / ".agent_reports").mkdir()
            bundle_source, _ = self._build(release, root / "codex-home")
            self.assertEqual(activation.bundle_runtime_state(bundle_source), [])
            # A copied bundle keeps reporting exactly as before. The residue has
            # to be written after the build: `_bundle_ignore` never copies it in.
            checkout = self._checkout(root)
            copied, _ = self._build(checkout, root / "codex-home-2")
            (copied / ".agent_reports").mkdir()
            self.assertEqual(
                activation.bundle_runtime_state(copied), [str(copied / ".agent_reports")]
            )

    def test_linked_bundle_checksum_still_asserts_content(self):
        # Review S1: verifying only the link made `bundle_stale` unfalsifiable —
        # status compares this value against the one it came from — so a release
        # replaced in place under the same version tag would have read as fresh.
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            release = self._release(root)
            bundle_source, _ = self._build(release, root / "codex-home")
            self.assertIsInstance(activation._bundle_checksum(bundle_source), str)
            (release / "utilities" / "tool.py").write_text("print(2)\n", encoding="utf-8")
            self.assertIsNone(activation._bundle_checksum(bundle_source))

    def test_linked_bundle_checksum_tracks_the_link_not_a_tree_walk(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            release = self._release(root)
            bundle_source, _ = self._build(release, root / "codex-home")
            checksum = activation._bundle_checksum(bundle_source)
            self.assertIsInstance(checksum, str)
            (release / "utilities" / "__pycache__").mkdir()
            (release / "utilities" / "__pycache__" / "tool.pyc").write_bytes(b"\x00")
            self.assertEqual(activation._bundle_checksum(bundle_source), checksum)
            elsewhere = self._release(root, "v7.7.7")
            # destructive-ok: reason=repoint the bundle link to make the checksum stale; boundary=the one symlink this test just created under its own temporary codex home
            bundle_source.unlink()
            os.symlink(elsewhere, bundle_source, target_is_directory=True)
            self.assertIsNone(activation._bundle_checksum(bundle_source))


class RuntimeActivationOwnershipTest(unittest.TestCase):
    def test_status_reports_tampered_owned_destination_as_missing(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = Path(__file__).resolve().parents[2]
            with fixture_env.patched_environment(root / "fixture", source):
                activation.activate("codex", "linked", str(source))
                state_path = activation._state_path("codex")
                state = activation._load_json(state_path)
                state["owned_paths"][0]["dest"] = str(root / "outside-runtime-home")
                activation._atomic_json(state_path, state)

                report = activation.status("codex")

                self.assertEqual(report["freshness"], "missing")
                self.assertEqual(report["user_changed"], [])

    def test_prior_owned_drift_is_preservable_before_same_id_adoption(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            home = root / "runtime-home"
            source_root = root / "harness"
            source_root.mkdir()

            herdr_source = source_root / "integration.js"
            herdr_source.write_text(
                "// installed by herdr\n// HERDR_INTEGRATION_ID=opencode\n"
                "// HERDR_INTEGRATION_VERSION=13\n",
                encoding="utf-8",
            )
            herdr_dest = home / "plugins/integration.js"
            herdr_dest.parent.mkdir(parents=True)
            herdr_dest.write_text(
                "// installed by herdr\n// HERDR_INTEGRATION_ID=opencode\n"
                "// HERDR_INTEGRATION_VERSION=9\n",
                encoding="utf-8",
            )

            link_dest = home / "skills/adopted-link"
            link_dest.parent.mkdir(parents=True)
            link_target = source_root / "alternate-target"
            link_target.write_text("harness target\n", encoding="utf-8")
            link_dest.symlink_to(link_target)

            plugin_source = source_root / "plugin-source"
            plugin_source.mkdir()
            plugin_dest = home / "plugins/plugin-dir"
            (plugin_dest / ".codex-plugin").mkdir(parents=True)

            state = {"source_root": str(source_root), "active_root": str(source_root)}
            cases = (
                (
                    {"dest": str(herdr_dest), "kind": "copy", "source": str(herdr_source)},
                    {"dest": str(herdr_dest), "kind": "copy", "source": str(herdr_source)},
                ),
                (
                    {"dest": str(link_dest), "kind": "symlink", "source": str(source_root / "expected")},
                    {"dest": str(link_dest), "kind": "symlink", "source": str(source_root / "expected")},
                ),
                (
                    {"dest": str(plugin_dest), "kind": "copytree", "source": str(plugin_source)},
                    {"dest": str(plugin_dest), "kind": "copytree", "source": str(plugin_source)},
                ),
            )
            for prior, desired in cases:
                with self.subTest(kind=prior["kind"]):
                    self.assertEqual(
                        activation._preservable_user_changes(
                            state, [desired], {prior["dest"]: prior}
                        ),
                        {prior["dest"]: prior},
                    )

    def test_same_id_user_copy_survives_repeated_refresh_and_removal_reports(self):
        source_root = Path(__file__).resolve().parents[2]
        old_bytes = (
            b"// installed by herdr\n// HERDR_INTEGRATION_ID=opencode\n"
            b"// HERDR_INTEGRATION_VERSION=12\n// old release\n"
        )
        user_bytes = (
            b"// installed by herdr\n// HERDR_INTEGRATION_ID=opencode\n"
            b"// HERDR_INTEGRATION_VERSION=9\n// user customization\n"
        )

        for removal in ("deactivate", "uninstall"):
            with self.subTest(removal=removal), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                with fixture_env.patched_environment(root / "fixture", source_root):
                    home = activation.paths.runtime_home("opencode")
                    dest = home / "plugins/herdr-agent-state.js"
                    releases = []
                    for version in (12, 13, 14):
                        release = root / f"release-{version}" / "herdr-agent-state.js"
                        release.parent.mkdir(parents=True, exist_ok=True)
                        release.write_bytes(
                            b"// installed by herdr\n// HERDR_INTEGRATION_ID=opencode\n"
                            + f"// HERDR_INTEGRATION_VERSION={version}\n".encode()
                            + f"// release {version}\n".encode()
                        )
                        releases.append(release)
                    current = {"entry": None, "revision": "fixture-v12"}

                    def desired(*_args, **_kwargs):
                        return [current["entry"]]

                    patches = (
                        mock.patch.object(activation, "_desired_entries", side_effect=desired),
                        mock.patch.object(activation, "_linked_entries", side_effect=desired),
                        mock.patch.object(activation, "_discovered_harness_links", return_value=[]),
                        mock.patch.object(activation, "_unexpected_harness_links", return_value=[]),
                        mock.patch.object(activation, "duplicate_sources", return_value=[]),
                        mock.patch.object(activation, "source_revision",
                                          side_effect=lambda *_args: current["revision"]),
                        mock.patch.object(activation, "_capture_replaced_installer_targets",
                                          return_value={}),
                        mock.patch.object(activation, "_activation_protected_paths", return_value=[]),
                        mock.patch.object(activation, "_validate_source_symlinks"),
                        mock.patch.object(activation, "_prepare_runtime_config", return_value=[]),
                        mock.patch.object(activation.user_model_config, "seed_model_config",
                                          return_value={}),
                        mock.patch.object(activation.retired_memory_state, "retire"),
                        mock.patch.object(activation.model_config, "resolve_config",
                                          return_value=(None, SimpleNamespace(
                                              source="fixture", reason="fixture"))),
                    )
                    with patches[0], patches[1], patches[2], patches[3], patches[4], \
                         patches[5], patches[6], patches[7], patches[8], patches[9], \
                         patches[10], patches[11], patches[12]:
                        current["entry"] = {
                            "dest": str(dest), "source": str(releases[0]), "kind": "copy",
                            "surface": "herdr-fixture", "mode": 0o644,
                        }
                        activation.activate("opencode", "linked", str(source_root))
                        state_path = activation._state_path("opencode")
                        original_record = next(
                            item for item in activation._load_json(state_path)["owned_paths"]
                            if item["dest"] == str(dest)
                        )
                        dest.write_bytes(user_bytes)

                        before = activation.status("opencode")
                        self.assertEqual(before["user_changed"], [str(dest)])
                        self.assertEqual(before["preserved"], [str(dest)])
                        self.assertIn(f"preserved user-changed: {dest}", before["report_lines"])

                        for version, release in zip((13, 14), releases[1:]):
                            current["entry"] = {
                                "dest": str(dest), "source": str(release), "kind": "copy",
                                "surface": "herdr-fixture", "mode": 0o644,
                            }
                            current["revision"] = f"fixture-v{version}"
                            refreshed = activation.refresh("opencode")
                            self.assertEqual(dest.read_bytes(), user_bytes)
                            self.assertIn(str(dest), refreshed["user_changed"])
                            self.assertIn(str(dest), refreshed["preserved"])
                            self.assertIn(f"preserved user-changed: {dest}", refreshed["report_lines"])
                            carried = next(
                                item for item in activation._load_json(state_path)["owned_paths"]
                                if item["dest"] == str(dest)
                            )
                            self.assertEqual(carried, original_record)

                        if removal == "deactivate":
                            result = activation.deactivate("opencode")
                            report_lines = result["report_lines"]
                        else:
                            args = installer.build_parser().parse_args(["uninstall", "opencode"])
                            with mock.patch.object(
                                installer.manifest, "load_ownership_manifest",
                                return_value=(None, None),
                            ):
                                result = installer.cmd_uninstall(args)
                            report_lines = result["lines"]
                        preserved = result.get("preserved", [])
                        preserved_paths = [
                            item if isinstance(item, str) else item.get("path")
                            for item in preserved
                        ]
                        self.assertIn(str(dest), preserved_paths)
                        self.assertIn(f"preserved user-changed: {dest}", report_lines)
                        self.assertEqual(dest.read_bytes(), user_bytes)

    def test_fresh_same_id_adoption_keeps_snapshot_rollback_and_clean_updates(self):
        source_root = Path(__file__).resolve().parents[2]
        prefix = b"// installed by herdr\n// HERDR_INTEGRATION_ID=opencode\n"
        old_bytes = prefix + b"// HERDR_INTEGRATION_VERSION=8\n// old Herdr copy\n"

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            with fixture_env.patched_environment(root / "fixture", source_root):
                home = activation.paths.runtime_home("opencode")
                dest = home / "plugins/herdr-agent-state.js"
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(old_bytes)
                releases = []
                for version in (13, 14):
                    release = root / f"release-{version}" / "herdr-agent-state.js"
                    release.parent.mkdir(parents=True, exist_ok=True)
                    release.write_bytes(prefix + f"// HERDR_INTEGRATION_VERSION={version}\n".encode()
                                        + f"// release {version}\n".encode())
                    releases.append(release)
                current = {"entry": None, "revision": "fixture-v13"}

                def desired(*_args, **_kwargs):
                    return [current["entry"]]

                patches = (
                    mock.patch.object(activation, "_desired_entries", side_effect=desired),
                    mock.patch.object(activation, "_linked_entries", side_effect=desired),
                    mock.patch.object(activation, "_discovered_harness_links", return_value=[]),
                    mock.patch.object(activation, "_unexpected_harness_links", return_value=[]),
                    mock.patch.object(activation, "duplicate_sources", return_value=[]),
                    mock.patch.object(activation, "source_revision",
                                      side_effect=lambda *_args: current["revision"]),
                    mock.patch.object(activation, "_capture_replaced_installer_targets",
                                      return_value={}),
                    mock.patch.object(activation, "_activation_protected_paths", return_value=[]),
                    mock.patch.object(activation, "_validate_source_symlinks"),
                    mock.patch.object(activation, "_prepare_runtime_config", return_value=[]),
                    mock.patch.object(activation.user_model_config, "seed_model_config",
                                      return_value={}),
                    mock.patch.object(activation.retired_memory_state, "retire"),
                    mock.patch.object(activation.model_config, "resolve_config",
                                      return_value=(None, SimpleNamespace(
                                          source="fixture", reason="fixture"))),
                )
                with patches[0], patches[1], patches[2], patches[3], patches[4], \
                     patches[5], patches[6], patches[7], patches[8], patches[9], \
                     patches[10], patches[11], patches[12]:
                    current["entry"] = {
                        "dest": str(dest), "source": str(releases[0]), "kind": "copy",
                        "surface": "herdr-fixture", "mode": 0o644,
                    }
                    with mock.patch.dict(os.environ, {"HARNESS_RUNTIME_FAIL_AFTER": "1"}):
                        with self.assertRaisesRegex(activation.ActivationError,
                                                    "injected failure after operation 1"):
                            activation.activate("opencode", "linked", str(source_root))
                    self.assertEqual(dest.read_bytes(), old_bytes)
                    self.assertFalse(activation._state_path("opencode").exists())

                    adopted = activation.activate("opencode", "linked", str(source_root))
                    self.assertEqual(dest.read_bytes(), releases[0].read_bytes())
                    self.assertEqual(adopted["preserved"], [])

                    current["entry"] = {
                        "dest": str(dest), "source": str(releases[1]), "kind": "copy",
                        "surface": "herdr-fixture", "mode": 0o644,
                    }
                    current["revision"] = "fixture-v14"
                    refreshed = activation.refresh("opencode")
                    self.assertEqual(dest.read_bytes(), releases[1].read_bytes())
                    self.assertEqual(refreshed["preserved"], [])
                    owned = next(item for item in activation._load_json(
                        activation._state_path("opencode"))["owned_paths"]
                                 if item["dest"] == str(dest))
                    self.assertEqual(owned["source"], str(releases[1]))
                    self.assertEqual(owned["digest"], hashlib.sha256(releases[1].read_bytes()).hexdigest())

    def test_shared_prior_owned_adoption_guard_covers_all_runtime_surfaces(self):
        source_root = Path(__file__).resolve().parents[2]
        markers = {"claude": "claude", "codex": "codex", "opencode": "opencode"}
        for runtime, integration_id in markers.items():
            with self.subTest(runtime=runtime), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                with fixture_env.patched_environment(root / "fixture", source_root):
                    home = activation.paths.runtime_home(runtime)
                    prefix = "//" if runtime == "opencode" else "#"
                    old = (f"{prefix} installed by herdr\n"
                           f"{prefix} HERDR_INTEGRATION_ID={integration_id}\n"
                           f"{prefix} HERDR_INTEGRATION_VERSION=8\nold\n").encode()
                    user = (f"{prefix} installed by herdr\n"
                            f"{prefix} HERDR_INTEGRATION_ID={integration_id}\n"
                            f"{prefix} HERDR_INTEGRATION_VERSION=4\nuser edit\n").encode()
                    source = root / "release" / f"{runtime}.js"
                    source.parent.mkdir(parents=True, exist_ok=True)
                    source.write_bytes((f"{prefix} installed by herdr\n"
                                        f"{prefix} HERDR_INTEGRATION_ID={integration_id}\n"
                                        f"{prefix} HERDR_INTEGRATION_VERSION=9\nnew\n").encode())
                    dest = home / "plugins" / f"{runtime}.js"
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    dest.write_bytes(user)
                    entry = {"dest": str(dest), "source": str(source), "kind": "copy",
                             "surface": "fake-shared-api", "mode": 0o644}
                    prior = {"dest": str(dest), "source": str(source), "kind": "copy",
                             "surface": "fake-shared-api",
                             "digest": hashlib.sha256(old).hexdigest()}
                    state = {"schema": activation.SCHEMA, "runtime": runtime,
                             "mode": "linked", "scope": "global",
                             "source_root": str(root / "release"),
                             "active_root": str(root / "release"),
                             "active_revision": "fixture-v8", "owned_paths": [prior],
                             "managed_config": {}}
                    state_path = activation._state_path(runtime)
                    current = [entry]
                    patches = (
                        mock.patch.object(activation, "_desired_entries", return_value=current),
                        mock.patch.object(activation, "_linked_entries", return_value=current),
                        mock.patch.object(activation, "_discovered_harness_links", return_value=[]),
                        mock.patch.object(activation, "_unexpected_harness_links", return_value=[]),
                        mock.patch.object(activation, "duplicate_sources", return_value=[]),
                        mock.patch.object(activation, "source_revision", return_value="fixture-v9"),
                        mock.patch.object(activation.model_config, "resolve_config",
                                          return_value=(None, SimpleNamespace(
                                              source="fixture", reason="fixture"))),
                        mock.patch.object(activation, "_claude_settings_health",
                                          return_value=(False, [])),
                        mock.patch.object(activation, "_codex_identity_health",
                                          return_value=(False, [])),
                    )
                    with patches[0], patches[1], patches[2], patches[3], patches[4], \
                         patches[5], patches[6], patches[7], patches[8]:
                        activation._atomic_json(state_path, state)
                        before = activation.status(runtime)
                        self.assertEqual(before["user_changed"], [str(dest)])
                        self.assertIn(f"preserved user-changed: {dest}", before["report_lines"])
                        activation._apply_transaction(
                            runtime, current, state, "linked", "global",
                            source_roots=(source.parent,),
                            commit_callback=lambda owned: activation._atomic_json(
                                state_path, {**state, "owned_paths": owned}
                            ),
                        )
                        self.assertEqual(dest.read_bytes(), user)
                        self.assertEqual(activation._load_json(state_path)["owned_paths"], [prior])

    def test_status_does_not_mark_carried_user_changed_stale_link_missing(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = Path(__file__).resolve().parents[2]
            with fixture_env.patched_environment(root / "fixture", source):
                activation.activate("codex", "linked", str(source))
                state_path = activation._state_path("codex")
                state = activation._load_json(state_path)
                dest = activation.paths.runtime_home("codex") / "skills/obsolete-skill"
                dest.parent.mkdir(parents=True, exist_ok=True)
                outside = root / "user-owned-target"
                outside.write_text("user target\n", encoding="utf-8")
                dest.symlink_to(outside)
                state["owned_paths"].append({
                    "dest": str(dest),
                    "kind": "symlink",
                    "source": str(Path(state["active_root"]) / "obsolete-skill"),
                })
                activation._atomic_json(state_path, state)

                report = activation.status("codex")

                self.assertEqual(report["freshness"], "duplicate")
                self.assertIn(str(dest), report["user_changed"])
                self.assertTrue(dest.is_symlink())
                self.assertEqual(os.readlink(dest), str(outside))

    def test_refresh_carries_user_replaced_projection_through_deactivate(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = Path(__file__).resolve().parents[2]
            with fixture_env.patched_environment(root / "fixture", source):
                activation.activate("codex", "linked", str(source))
                state_path = activation._state_path("codex")
                state = activation._load_json(state_path)
                owned = next(item for item in state["owned_paths"]
                             if item.get("kind") == "symlink")
                dest = Path(owned["dest"])
                original_source = owned["source"]
                # destructive-ok: reason=simulate a user replacing an activated link; boundary=dest leaf in this TemporaryDirectory's fixture HOME
                dest.unlink()
                user_bytes = b"user-owned replacement\n"
                dest.write_bytes(user_bytes)

                for _ in range(2):
                    refreshed = activation.refresh("codex")
                    self.assertEqual(dest.read_bytes(), user_bytes)
                    self.assertIn(str(dest), refreshed["preserved"])
                    self.assertIn(f"preserved user-changed: {dest}", refreshed["report_lines"])
                    self.assertIn(f"user-changed:{dest.relative_to(activation.paths.runtime_home('codex'))}",
                                  refreshed["duplicate_sources"])
                    carried = next(item for item in activation._load_json(state_path)["owned_paths"]
                                   if item["dest"] == str(dest))
                    self.assertEqual(carried["source"], original_source)
                    self.assertEqual(activation.status("codex")["user_changed"], [str(dest)])

                result = activation.deactivate("codex")
                self.assertIn(str(dest), result["preserved"])
                self.assertEqual(dest.read_bytes(), user_bytes)

    def test_refresh_preserves_repointed_and_dangling_owned_links(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = Path(__file__).resolve().parents[2]
            with fixture_env.patched_environment(root / "fixture", source):
                activation.activate("claude", "linked", str(source))
                state = activation._load_json(activation._state_path("claude"))
                owned = next(item for item in state["owned_paths"]
                             if item.get("kind") == "symlink")
                dest = Path(owned["dest"])
                external = root / "outside-user-target"
                external.write_text("user target\n", encoding="utf-8")
                # destructive-ok: reason=repoint this test's activated link; boundary=dest leaf in this TemporaryDirectory's fixture HOME
                dest.unlink()
                dest.symlink_to(external)

                for target in (external, root / "dangling-user-target"):
                    if dest.is_symlink():
                        # destructive-ok: reason=change this test's simulated user link target; boundary=dest leaf in this TemporaryDirectory's fixture HOME
                        dest.unlink()
                    dest.symlink_to(target)
                    raw_target = os.readlink(dest)
                    refreshed = activation.refresh("claude")
                    self.assertTrue(dest.is_symlink())
                    self.assertEqual(os.readlink(dest), raw_target)
                    self.assertIn(str(dest), refreshed["preserved"])

                result = activation.deactivate("claude")
                self.assertIn(str(dest), result["preserved"])
                self.assertTrue(dest.is_symlink())
                self.assertEqual(os.readlink(dest), str(root / "dangling-user-target"))

    def test_modified_copy_is_preserved_with_legacy_record_without_digest(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = Path(__file__).resolve().parents[2]
            with fixture_env.patched_environment(root / "fixture", source):
                activation.activate("codex", "linked", str(source))
                state_path = activation._state_path("codex")
                state = activation._load_json(state_path)
                owned = next(item for item in state["owned_paths"]
                             if item.get("kind") == "copy")
                dest = Path(owned["dest"])
                legacy_item = dict(owned)
                legacy_item.pop("digest", None)
                state["owned_paths"] = [
                    legacy_item if item["dest"] == owned["dest"] else item
                    for item in state["owned_paths"]
                ]
                activation._atomic_json(state_path, state)
                user_bytes = b"modified copied integration\n"
                dest.write_bytes(user_bytes)

                refreshed = activation.refresh("codex")
                self.assertEqual(dest.read_bytes(), user_bytes)
                self.assertIn(str(dest), refreshed["preserved"])
                carried = next(item for item in activation._load_json(state_path)["owned_paths"]
                               if item["dest"] == str(dest))
                self.assertEqual(carried, legacy_item)
                result = activation.deactivate("codex")
                self.assertIn(str(dest), result["preserved"])
                self.assertEqual(dest.read_bytes(), user_bytes)

    def test_clean_refresh_replaces_all_owned_paths_without_preserving(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = Path(__file__).resolve().parents[2]
            with fixture_env.patched_environment(root / "fixture", source):
                first = activation.activate("codex", "linked", str(source))
                before = activation._load_json(activation._state_path("codex"))["owned_paths"]
                refreshed = activation.refresh("codex")
                after = activation._load_json(activation._state_path("codex"))["owned_paths"]
                self.assertEqual(first["preserved"], [])
                self.assertEqual(refreshed["preserved"], [])
                self.assertEqual(len(after), len(before))
                self.assertTrue(all("digest" in item for item in after if item["kind"] == "copy"))
                self.assertTrue(all(Path(item["dest"]).is_symlink()
                                    for item in after if item["kind"] == "symlink"))

    def test_capture_excludes_runtime_local_harness_siblings(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "source"
            source.mkdir()
            with fixture_env.patched_environment(root / "fixture", source):
                state_dir = activation.paths.harness_state_dir("codex")
                local_dispatch = state_dir / "dispatch" / "jobs.log"
                managed = state_dir / "managed-sessions" / "live.json"
                sibling = state_dir / "unknown-sibling" / "value"
                local_dispatch.parent.mkdir(parents=True)
                managed.parent.mkdir(parents=True)
                sibling.parent.mkdir(parents=True)
                local_dispatch.write_text("local row\n", encoding="utf-8")
                managed.write_text("session\n", encoding="utf-8")
                sibling.write_text("unknown\n", encoding="utf-8")
                snapshot = activation.capture_runtime_state("codex")
                self.addCleanup(activation.discard_runtime_state, snapshot)
                destinations = {Path(item["dest"]) for item in snapshot["records"]}
                self.assertNotIn(state_dir, destinations)
                self.assertNotIn(local_dispatch, destinations)
                self.assertNotIn(managed, destinations)
                self.assertNotIn(sibling, destinations)
                self.assertIn(state_dir / "transactions", destinations)

    def test_codex_projection_failure_before_state_commit_restores_native_files(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = Path(__file__).resolve().parents[2]
            with fixture_env.patched_environment(root / "fixture", source):
                runtime_home = activation.paths.runtime_home("codex")
                runtime_home.mkdir(parents=True, exist_ok=True)
                target = root / "fixture" / "shared" / "config.toml"
                target.parent.mkdir()
                original = ('[tui]\nstatus_line = ["project-name", "thread-id", "custom"]\n'
                            'status_line_use_colors = false\n').encode()
                target.write_bytes(original)
                config = runtime_home / "config.toml"
                link_target = os.path.relpath(target, runtime_home)
                config.symlink_to(link_target)
                original_prepare = activation._prepare_runtime_config

                def project_then_fail(*args, **kwargs):
                    original_prepare(*args, **kwargs)
                    self.assertTrue(config.is_symlink())
                    self.assertEqual(os.readlink(config), link_target)
                    projected = target.read_text(encoding="utf-8")
                    self.assertIn('status_line = ["thread-id", "project-name", "custom"]', projected)
                    self.assertIn(activation.CODEX_IDENTITY_BEGIN, projected)
                    self.assertIn('status_line_use_colors = false', projected)
                    self.assertEqual(backup.read_bytes(), original)
                    raise activation.ActivationError("injected after native projection")

                backup = config.with_name(activation.CODEX_IDENTITY_BACKUP)
                activation._prepare_runtime_config = project_then_fail
                try:
                    with self.assertRaisesRegex(activation.ActivationError, "injected"):
                        activation.activate("codex", "linked", str(source))
                finally:
                    activation._prepare_runtime_config = original_prepare
                self.assertTrue(config.is_symlink())
                self.assertEqual(os.readlink(config), link_target)
                self.assertEqual(target.read_bytes(), original)
                self.assertFalse(backup.exists())
                self.assertFalse(activation._state_path("codex").exists())

    def test_runtime_snapshot_restores_codex_symlink_target(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = Path(__file__).resolve().parents[2]
            with fixture_env.patched_environment(root / "fixture", source):
                runtime_home = activation.paths.runtime_home("codex")
                runtime_home.mkdir(parents=True, exist_ok=True)
                target = root / "fixture" / "shared" / "config.toml"
                target.parent.mkdir()
                original = b'[tui]\nstatus_line = ["custom"]\n'
                target.write_bytes(original)
                config = runtime_home / "config.toml"
                link_target = os.path.relpath(target, runtime_home)
                config.symlink_to(link_target)

                snapshot = activation.capture_runtime_state("codex", str(source))
                self.addCleanup(activation.discard_runtime_state, snapshot)
                destinations = {Path(record["dest"]) for record in snapshot["records"]}
                self.assertIn(target.resolve(), destinations)
                target.write_bytes(b'[tui]\nstatus_line = ["activation-postimage"]\n')
                activation.seal_runtime_state(snapshot)

                activation.restore_runtime_state(snapshot)
                self.assertTrue(config.is_symlink())
                self.assertEqual(os.readlink(config), link_target)
                self.assertEqual(target.read_bytes(), original)


class CodexOverrideActivationTest(unittest.TestCase):
    """A user AGENTS.override.md hides AGENTS.md from Codex, so it carries the bootstrap block."""

    ORIGINAL = "# 외부 소통은 읽기 전용\n- 메일은 읽기만 한다.".encode()

    def _seed(self, root: Path) -> Path:
        home = activation.paths.runtime_home("codex")
        home.mkdir(parents=True, exist_ok=True)
        override = home / "AGENTS.override.md"
        override.write_bytes(self.ORIGINAL)
        override.chmod(0o600)
        return override

    def test_activate_refresh_deactivate_round_trip_keeps_user_bytes(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = Path(__file__).resolve().parents[2]
            with fixture_env.patched_environment(root / "fixture", source):
                override = self._seed(root)
                report = activation.activate("codex", "linked", str(source))
                data = override.read_bytes()
                self.assertTrue(data.startswith(self.ORIGINAL))
                self.assertIn((source / "adapters/codex/AGENTS.md").read_bytes(), data)
                self.assertTrue(any("AGENTS.override.md" in line for line in report["report_lines"]))
                self.assertTrue((override.parent / "AGENTS.md").is_symlink())

                activation.refresh("codex")
                self.assertEqual(override.read_bytes(), data)

                result = activation.deactivate("codex")
                self.assertIn(str(override), result["restored_configs"])
                self.assertEqual(override.read_bytes(), self.ORIGINAL)
                self.assertEqual(override.stat().st_mode & 0o777, 0o600)

    def test_failed_activation_restores_the_override(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = Path(__file__).resolve().parents[2]
            with fixture_env.patched_environment(root / "fixture", source):
                override = self._seed(root)
                original_prepare = activation._prepare_runtime_config

                def project_then_fail(*args, **kwargs):
                    original_prepare(*args, **kwargs)
                    self.assertNotEqual(override.read_bytes(), self.ORIGINAL)
                    raise activation.ActivationError("injected after override block")

                activation._prepare_runtime_config = project_then_fail
                try:
                    with self.assertRaisesRegex(activation.ActivationError, "injected"):
                        activation.activate("codex", "linked", str(source))
                finally:
                    activation._prepare_runtime_config = original_prepare
                self.assertEqual(override.read_bytes(), self.ORIGINAL)

    def test_without_an_override_activation_creates_none(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = Path(__file__).resolve().parents[2]
            with fixture_env.patched_environment(root / "fixture", source):
                activation.activate("codex", "linked", str(source))
                home = activation.paths.runtime_home("codex")
                self.assertTrue((home / "AGENTS.md").is_symlink())
                self.assertFalse((home / "AGENTS.override.md").exists())


class NativeContextLifecycleTest(unittest.TestCase):
    """Activate, refresh, then deactivate: what activation added leaves, what the user had stays."""

    def _lifecycle(self, runtime, seed=None):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = Path(__file__).resolve().parents[2]
            with fixture_env.patched_environment(root / "fixture", source):
                home = activation.paths.runtime_home(runtime)
                name = "settings.json" if runtime == "claude" else "config.toml"
                config = home / name
                if seed is not None:
                    config.parent.mkdir(parents=True, exist_ok=True)
                    config.write_bytes(seed)
                activation.activate(runtime, "linked", str(source))
                activation.activate(runtime, "linked", str(source))
                activation.deactivate(runtime)
                backup = home / activation.CODEX_IDENTITY_BACKUP
                return (config.read_bytes() if config.exists() else None,
                        backup.read_bytes() if backup.exists() else None)

    def test_codex_clean_home_leaves_no_config_or_backup(self):
        config, backup = self._lifecycle("codex")
        self.assertIsNone(config)
        self.assertIsNone(backup)

    def test_codex_manual_window_survives_with_its_bytes(self):
        seed = b"# mine\nmodel_context_window = 800000\nmodel = \"x\"\n"
        config, backup = self._lifecycle("codex", seed)
        self.assertEqual(config, seed)
        self.assertEqual(backup, seed)

    def test_claude_idle_compaction_is_managed_and_its_exact_baseline_is_restored(self):
        for baseline in (None, True, False):
            with self.subTest(baseline=baseline), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                source = Path(__file__).resolve().parents[2]
                with fixture_env.patched_environment(root / "fixture", source):
                    home = activation.paths.runtime_home("claude")
                    home.mkdir(parents=True, exist_ok=True)
                    config = home / "settings.json"
                    original = {"autoCompactEnabled": True, "userOption": "keep"}
                    if baseline is not None:
                        original["idleCompaction"] = baseline
                    config.write_text(json.dumps(original))
                    activation.activate("claude", "linked", str(source))
                    activation.refresh("claude")
                    installed = json.loads(config.read_text())
                    self.assertIs(installed["idleCompaction"], False)
                    self.assertIs(installed["autoCompactEnabled"], True)
                    activation.deactivate("claude")
                    restored = json.loads(config.read_text())
                    self.assertIs(restored["autoCompactEnabled"], True)
                    self.assertEqual(restored["userOption"], "keep")
                    if baseline is None:
                        self.assertNotIn("idleCompaction", restored)
                    else:
                        self.assertIs(restored["idleCompaction"], baseline)

    def test_claude_clean_home_drops_the_added_window(self):
        config, _ = self._lifecycle("claude")
        env = json.loads(config).get("env", {})
        self.assertNotIn("CLAUDE_CODE_AUTO_COMPACT_WINDOW", env)

    def test_codex_refresh_and_uninstall_keep_user_edits_and_symlink(self):
        import tomllib
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = Path(__file__).resolve().parents[2]
            with fixture_env.patched_environment(root / "fixture", source):
                home = activation.paths.runtime_home("codex")
                home.mkdir(parents=True, exist_ok=True)
                target = root / "fixture" / "shared.toml"
                target.write_text('model = "mine"\n[tui]\nstatus_line = ["custom"]\n', encoding="utf-8")
                target.chmod(0o640)
                config = home / "config.toml"
                link_target = os.path.relpath(target, home)
                config.symlink_to(link_target)
                activation.activate("codex", "linked", str(source))
                edited = target.read_text(encoding="utf-8").replace(
                    '["thread-id", "custom"]', '["thread-id", "custom", "later"]')
                edited = edited.replace('status_line_use_colors = true', 'status_line_use_colors = false')
                target.write_text(edited + '\n[projects."/mine"]\ntrust_level = "trusted"\n', encoding="utf-8")
                activation.activate("codex", "linked", str(source))
                before = target.read_bytes()
                args = installer.build_parser().parse_args(["uninstall", "codex", "--dry-run"])
                self.assertEqual(installer.cmd_uninstall(args)["exit"], 0)
                self.assertEqual(target.read_bytes(), before)
                args.dry_run = False
                self.assertEqual(installer.cmd_uninstall(args)["exit"], 0)
                self.assertTrue(config.is_symlink())
                self.assertEqual(os.readlink(config), link_target)
                self.assertEqual(target.stat().st_mode & 0o777, 0o640)
                self.assertEqual(tomllib.loads(target.read_text(encoding="utf-8")), {
                    "model": "mine", "tui": {"status_line": ["custom", "later"],
                                               "status_line_use_colors": False},
                    "projects": {"/mine": {"trust_level": "trusted"}},
                })

    def test_claude_manual_window_survives(self):
        seed = json.dumps({"env": {"CLAUDE_CODE_AUTO_COMPACT_WINDOW": "800000",
                                   "USER_FLAG": "keep"}}).encode()
        config, _ = self._lifecycle("claude", seed)
        self.assertEqual(json.loads(config)["env"],
                         {"CLAUDE_CODE_AUTO_COMPACT_WINDOW": "800000", "USER_FLAG": "keep"})


class ClaudeAttributionDefaultTest(unittest.TestCase):
    """No signature line by default: added when absent, never over a user's own value."""

    OFF = {"commit": "", "pr": "", "sessionUrl": False}

    def _lifecycle(self, seed):
        """Return settings.json after install, after update and after uninstall."""
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            with fixture_env.patched_environment(root / "fixture", REPO_ROOT):
                home = activation.paths.runtime_home("claude")
                home.mkdir(parents=True, exist_ok=True)
                config = home / "settings.json"
                if seed is not None:
                    config.write_text(json.dumps(seed), encoding="utf-8")

                def read():
                    return json.loads(config.read_text(encoding="utf-8"))

                activation.activate("claude", "linked", str(REPO_ROOT))
                installed = read()
                activation.refresh("claude")
                updated = read()
                _, conflicts = activation._claude_settings_health(REPO_ROOT)
                self.assertNotIn("attribution", conflicts)
                activation.deactivate("claude")
                return installed, updated, read()

    def test_install_adds_the_default_and_uninstall_takes_it_back(self):
        for seed in (None, {"userOption": "keep"}):
            with self.subTest(seed=seed):
                installed, updated, removed = self._lifecycle(seed)
                self.assertEqual(installed["attribution"], self.OFF)
                self.assertEqual(updated["attribution"], self.OFF)
                self.assertNotIn("attribution", removed)

    def test_a_user_value_stays_through_install_update_and_uninstall(self):
        for value in ({"commit": "mine", "pr": "mine"}, {"pr": ""}, False, dict(self.OFF)):
            with self.subTest(value=value):
                for settings in self._lifecycle({"attribution": value}):
                    self.assertEqual(settings["attribution"], value)


class RuntimeActivationConflictPreflightTest(unittest.TestCase):
    def test_codex_conflict_refuses_before_capture(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "source"
            source.mkdir()
            with fixture_env.patched_environment(root / "fixture", source):
                config = activation.paths.runtime_home("codex") / "config.toml"
                config.parent.mkdir(parents=True)
                config.write_text(
                    '[plugins."hearting-codex@fixture"]\nenabled = true\n',
                    encoding="utf-8",
                )
                before = config.read_bytes()
                with self.assertRaisesRegex(activation.ActivationError, "hearting-codex"):
                    activation.validate_request(
                        "codex", "activate", mode="linked", source=str(source)
                    )
                self.assertEqual(config.read_bytes(), before)

    def test_refresh_conflict_refuses_before_capture(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "source"
            source.mkdir()
            with fixture_env.patched_environment(root / "fixture", source):
                state_path = activation._state_path("codex")
                state_path.parent.mkdir(parents=True)
                state_path.write_text(
                    json.dumps({"mode": "linked", "source_root": str(source)}),
                    encoding="utf-8",
                )
                config = activation.paths.runtime_home("codex") / "config.toml"
                config.write_text(
                    '[plugins."hearting-codex"]\n', encoding="utf-8"
                )
                with self.assertRaisesRegex(activation.ActivationError, "hearting-codex"):
                    activation.validate_request("codex", "refresh")

class ClaudeHookGroupIdentityTest(unittest.TestCase):
    """A hook group the user tuned is the same group, not a foreign one."""

    PROJECTION = {"type": "command", "command": "python3 \"$HOME/.claude/hooks/projection.py\"", "timeout": 5}
    NUDGE = {"type": "command", "command": "bash \"$HOME/.claude/hooks/nudge.sh\"", "timeout": 10}

    def _release(self, root: Path, name: str, prompt_groups: list) -> Path:
        release = root / name
        (release / "adapters/claude").mkdir(parents=True)
        (release / "adapters/claude/settings.json").write_text(json.dumps({
            "hooks": {"UserPromptSubmit": prompt_groups},
            "statusLine": {"type": "command", "command": activation.CLAUDE_STATUSLINE_COMMAND},
            "autoMemoryEnabled": False,
            "env": {key: "1" for key in activation.CLAUDE_MANAGED_ENV_KEYS},
        }), encoding="utf-8")
        return release

    def _merge(self, config: Path, release: Path, previous_release: Path) -> dict:
        previous = {"managed_config": {"claude_hooks": json.loads(
            (previous_release / "adapters/claude/settings.json").read_text(encoding="utf-8")
        )["hooks"]}}
        return self._merge_data(config, release, previous)

    def _merge_data(self, config: Path, release: Path, previous) -> dict:
        original = activation._config_path
        activation._config_path = lambda *_args, **_kwargs: config
        try:
            return activation._merge_claude_settings(release, previous)
        finally:
            activation._config_path = original

    @staticmethod
    def _with_command(hook: dict, command: str, **fields) -> dict:
        return {**hook, "command": command, **fields}

    def test_old_and_new_root_spellings_merge_as_one_tuned_managed_hook(self):
        old_command = self.PROJECTION["command"]
        new_command = old_command.replace(
            "$HOME/.claude/", "${CLAUDE_CONFIG_DIR:-$HOME/.claude}/"
        )
        source_old = self._with_command(self.PROJECTION, old_command)
        source_new = self._with_command(self.PROJECTION, new_command)

        for spelling in ("old", "new"):
            for prior in ("state", "none", "active-root"):
                with self.subTest(spelling=spelling, prior=prior), tempfile.TemporaryDirectory() as temporary:
                    root = Path(temporary)
                    old_release = self._release(
                        root, "old", [{"matcher": "*", "hooks": [source_old]}]
                    )
                    new_release = self._release(
                        root, "new", [{"matcher": "*", "hooks": [source_new]}]
                    )
                    current_command = old_command if spelling == "old" else new_command
                    tuned = self._with_command(
                        self.PROJECTION, current_command, timeout=123, **{"async": True}
                    )
                    user_hook = {
                        "type": "command", "command": 'bash "$HOME/.claude/my.sh"',
                        "timeout": 9,
                    }
                    extra_arg = self._with_command(
                        self.PROJECTION, current_command + " --user-option", timeout=77
                    )
                    other_matcher = {
                        "matcher": "Bash",
                        "hooks": [self._with_command(self.PROJECTION, current_command)],
                    }
                    mixed = {"matcher": "*", "hooks": [tuned, user_hook]}
                    config = root / "settings.json"
                    config.write_text(json.dumps({"hooks": {"UserPromptSubmit": [
                        mixed,
                        {"matcher": "*", "hooks": [extra_arg]},
                        other_matcher,
                    ]}}), encoding="utf-8")

                    if prior == "state":
                        old_hooks = json.loads(
                            (old_release / "adapters/claude/settings.json").read_text()
                        )["hooks"]
                        previous = {"managed_config": {"claude_hooks": old_hooks}}
                    elif prior == "active-root":
                        previous = {"active_root": str(old_release)}
                    else:
                        previous = None

                    source_bytes = (new_release / "adapters/claude/settings.json").read_bytes()
                    self._merge_data(config, new_release, previous)

                    settings = json.loads(config.read_text(encoding="utf-8"))
                    groups = settings["hooks"]["UserPromptSubmit"]
                    expected_tuned = self._with_command(
                        self.PROJECTION, new_command if prior == "state" and spelling == "old" else current_command,
                        timeout=123, **{"async": True}
                    )
                    self.assertEqual(groups, [
                        {"matcher": "*", "hooks": [expected_tuned, user_hook]},
                        {"matcher": "*", "hooks": [extra_arg]},
                        other_matcher,
                    ])
                    identities = activation._event_hook_keys(groups)
                    self.assertEqual(sum(
                        key in identities for key in activation._hook_keys(
                            {"matcher": "*", "hooks": [source_new]}
                        )
                    ), 1)
                    self.assertEqual((new_release / "adapters/claude/settings.json").read_bytes(), source_bytes)

    def test_root_spelling_does_not_hide_untuned_release_values(self):
        old_command = self.PROJECTION["command"]
        new_command = old_command.replace(
            "$HOME/.claude/", "${CLAUDE_CONFIG_DIR:-$HOME/.claude}/"
        )
        for prior_spelling in ("old", "new"):
            for current_spelling in ("old", "new"):
                with self.subTest(prior=prior_spelling, current=current_spelling), tempfile.TemporaryDirectory() as temporary:
                    root = Path(temporary)
                    prior_command = old_command if prior_spelling == "old" else new_command
                    current_command = old_command if current_spelling == "old" else new_command
                    old = self._release(root, "old", [{"matcher": "*", "hooks": [
                        self._with_command(self.PROJECTION, prior_command)
                    ]}])
                    new_hook = self._with_command(self.PROJECTION, new_command, timeout=12)
                    new = self._release(root, "new", [{"matcher": "*", "hooks": [new_hook]}])
                    config = root / "settings.json"
                    config.write_text(json.dumps({"hooks": {"UserPromptSubmit": [{
                        "matcher": "*", "hooks": [self._with_command(self.PROJECTION, current_command)]
                    }]}}), encoding="utf-8")
                    self._merge_data(config, new, {"managed_config": {"claude_hooks": {
                        "UserPromptSubmit": [{"matcher": "*", "hooks": [
                            self._with_command(self.PROJECTION, prior_command)
                        ]}]
                    }}})
                    expected = (new_hook if prior_spelling == current_spelling
                                else self._with_command(self.PROJECTION, current_command))
                    self.assertEqual(
                        json.loads(config.read_text())["hooks"]["UserPromptSubmit"],
                        [{"matcher": "*", "hooks": [expected]}],
                    )

    def test_unmerge_removes_both_spellings_but_preserves_user_hook(self):
        old_command = self.PROJECTION["command"]
        new_command = old_command.replace(
            "$HOME/.claude/", "${CLAUDE_CONFIG_DIR:-$HOME/.claude}/"
        )
        user_hook = {"type": "command", "command": 'bash "$HOME/.claude/my.sh"'}
        for state_spelling in ("old", "new"):
            for present in (("old",), ("new",), ("old", "new")):
                with self.subTest(state=state_spelling, present=present), tempfile.TemporaryDirectory() as temporary:
                    root = Path(temporary)
                    commands = [old_command if item == "old" else new_command for item in present]
                    config = root / "settings.json"
                    config.write_text(json.dumps({"hooks": {"UserPromptSubmit": [{
                        "matcher": "*",
                        "hooks": [
                            *[self._with_command(self.PROJECTION, command, timeout=123) for command in commands],
                            user_hook,
                        ],
                    }]}}), encoding="utf-8")
                    state_command = old_command if state_spelling == "old" else new_command
                    original = activation._config_path
                    activation._config_path = lambda *_args, **_kwargs: config
                    try:
                        activation._unmerge_claude_settings({"managed_config": {
                            "claude_hooks": {"UserPromptSubmit": [{"matcher": "*", "hooks": [
                                self._with_command(self.PROJECTION, state_command)
                            ]}]}
                        }}, "global")
                    finally:
                        activation._config_path = original
                    self.assertEqual(
                        json.loads(config.read_text())["hooks"]["UserPromptSubmit"],
                        [{"matcher": "*", "hooks": [
                            *[self._with_command(self.PROJECTION, command, timeout=123)
                              for command in commands if command != state_command],
                            user_hook]}],
                    )

    def test_respelled_merge_is_idempotent_and_does_not_mutate_source(self):
        old_command = self.PROJECTION["command"]
        new_command = old_command.replace(
            "$HOME/.claude/", "${CLAUDE_CONFIG_DIR:-$HOME/.claude}/"
        )
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            old = self._release(root, "old", [{"matcher": "*", "hooks": [self.PROJECTION]}])
            new = self._release(root, "new", [{"matcher": "*", "hooks": [
                self._with_command(self.PROJECTION, new_command)
            ]}])
            source_path = new / "adapters/claude/settings.json"
            source_before = source_path.read_bytes()
            config = root / "settings.json"
            config.write_text(json.dumps({"hooks": {"UserPromptSubmit": [{
                "matcher": "*", "hooks": [dict(self.PROJECTION, timeout=123)]
            }]}}), encoding="utf-8")
            old_hooks = json.loads((old / "adapters/claude/settings.json").read_text())["hooks"]
            first = self._merge_data(config, new, {"managed_config": {"claude_hooks": old_hooks}})
            after_first = config.read_bytes()
            second = self._merge_data(config, new, {"managed_config": {
                "claude_hooks": first["managed_hooks"]
            }})
            self.assertEqual(config.read_bytes(), after_first)
            self.assertEqual(second["added"], 0)
            self.assertEqual(source_path.read_bytes(), source_before)

    def test_a_tuned_group_is_kept_once_and_a_retired_one_leaves(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            old = self._release(root, "old", [{"hooks": [self.PROJECTION]}, {"hooks": [self.NUDGE]}])
            new = self._release(root, "new", [{"hooks": [self.PROJECTION]}])
            tuned_projection = {"hooks": [dict(self.PROJECTION, timeout=30, **{"async": True})]}
            tuned_nudge = {"hooks": [dict(self.NUDGE, timeout=30)]}
            user_group = {"hooks": [{"type": "command", "command": "my-own-hook"}]}
            config = root / "settings.json"
            config.write_text(json.dumps({"hooks": {"UserPromptSubmit": [
                tuned_projection, tuned_nudge, user_group,
            ]}}), encoding="utf-8")

            result = self._merge(config, new, old)

            groups = json.loads(config.read_text(encoding="utf-8"))["hooks"]["UserPromptSubmit"]
            # The tuned projection group stays as the user left it and the
            # release copy is not appended beside it.
            self.assertEqual(groups, [tuned_projection, user_group])
            self.assertEqual(result["added"], 0)

            # A second install of the same release changes nothing.
            self._merge(config, new, new)
            self.assertEqual(
                json.loads(config.read_text(encoding="utf-8"))["hooks"]["UserPromptSubmit"],
                [tuned_projection, user_group],
            )

    def test_an_untuned_group_still_takes_the_new_release_values(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            old = self._release(root, "old", [{"hooks": [self.PROJECTION]}])
            changed = {"hooks": [dict(self.PROJECTION, timeout=12)]}
            new = self._release(root, "new", [changed])
            config = root / "settings.json"
            config.write_text(json.dumps({"hooks": {"UserPromptSubmit": [
                {"hooks": [self.PROJECTION]},
            ]}}), encoding="utf-8")

            self._merge(config, new, old)

            self.assertEqual(
                json.loads(config.read_text(encoding="utf-8"))["hooks"]["UserPromptSubmit"],
                [changed],
            )

    def test_a_group_the_user_trimmed_does_not_run_its_remaining_hook_twice(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            pair = {"matcher": "*", "hooks": [self.PROJECTION, self.NUDGE]}
            old = self._release(root, "old", [pair])
            new = self._release(root, "new", [pair])
            trimmed = {"matcher": "*", "hooks": [dict(self.PROJECTION, timeout=30)]}
            config = root / "settings.json"
            config.write_text(json.dumps({"hooks": {"UserPromptSubmit": [trimmed]}}), encoding="utf-8")

            self._merge(config, new, old)

            groups = json.loads(config.read_text(encoding="utf-8"))["hooks"]["UserPromptSubmit"]
            # The kept hook stays tuned and only the missing one comes back.
            self.assertEqual(groups, [trimmed, {"matcher": "*", "hooks": [self.NUDGE]}])

    def test_shipped_stop_projection_runs_in_the_background_and_a_tuned_copy_stays(self):
        # The Stop pane-header projection prints nothing, so Stop never waits on
        # it (HOOK-LATENCY 7-2: 112 Stop cancels at its old 5 s limit). An
        # untuned install takes the new values on upgrade; a tuned one keeps its own.
        shipped_path = Path(__file__).resolve().parents[2] / "adapters/claude/settings.json"
        shipped = json.loads(shipped_path.read_text(encoding="utf-8"))

        def stop_projection(hooks):
            return [{key: hook.get(key) for key in ("timeout", "async")}
                    for group in hooks.get("Stop", []) for hook in group.get("hooks", [])
                    if hook.get("command", "").endswith("python3 herdr-session-projection.py")]

        self.assertEqual(stop_projection(shipped["hooks"]), [{"timeout": 30, "async": True}])
        sync_old = json.loads(json.dumps(shipped))
        for group in sync_old["hooks"]["Stop"]:
            for hook in group["hooks"]:
                if hook["command"].endswith("python3 herdr-session-projection.py"):
                    hook.pop("async")
                    hook["timeout"] = 5
        for tuned_timeout, expected in ((None, {"timeout": 30, "async": True}),
                                        (12, {"timeout": 12, "async": None})):
            with self.subTest(tuned=tuned_timeout), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                releases = {}
                for name, data in (("old", sync_old), ("new", shipped)):
                    (root / name / "adapters/claude").mkdir(parents=True)
                    (root / name / "adapters/claude/settings.json").write_text(
                        json.dumps(data), encoding="utf-8")
                    releases[name] = root / name
                user = json.loads(json.dumps({"hooks": sync_old["hooks"]}))
                if tuned_timeout is not None:
                    for group in user["hooks"]["Stop"]:
                        for hook in group["hooks"]:
                            if hook["command"].endswith("python3 herdr-session-projection.py"):
                                hook["timeout"] = tuned_timeout
                config = root / "settings.json"
                config.write_text(json.dumps(user), encoding="utf-8")

                self._merge(config, releases["new"], releases["old"])

                merged = json.loads(config.read_text(encoding="utf-8"))["hooks"]
                self.assertEqual(stop_projection(merged), [expected])

    def test_uninstall_removes_tuned_and_trimmed_copies_but_not_user_hooks(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            managed = [{"matcher": "*", "hooks": [self.PROJECTION, self.NUDGE]}]
            user_group = {"hooks": [{"type": "command", "command": "my-own-hook"}]}
            mixed = {"matcher": "*", "hooks": [dict(self.NUDGE, timeout=1), {"type": "command", "command": "mine-too"}]}
            config = root / "settings.json"
            config.write_text(json.dumps({"hooks": {"UserPromptSubmit": [
                {"matcher": "*", "hooks": [dict(self.PROJECTION, timeout=30)]}, mixed, user_group,
            ]}}), encoding="utf-8")
            original = activation._config_path
            activation._config_path = lambda *_args, **_kwargs: config
            try:
                activation._unmerge_claude_settings(
                    {"managed_config": {"claude_hooks": {"UserPromptSubmit": managed}}}, "global"
                )
            finally:
                activation._config_path = original

            self.assertEqual(
                json.loads(config.read_text(encoding="utf-8"))["hooks"]["UserPromptSubmit"],
                [{"matcher": "*", "hooks": [{"type": "command", "command": "mine-too"}]}, user_group],
            )


REPO_ROOT = Path(__file__).resolve().parents[2]


def _write_tmp(path: Path, text: str) -> Path:
    path.write_text(text, encoding="utf-8")
    return path


class ClaudeManagedEnvTest(unittest.TestCase):
    """Claude's settings `env` blanks inherited caller names and foreign ids; activation installs it without clobbering."""

    KEYS = ("AGENT_DISPATCH_CALLER_HARNESS", "CODEX_THREAD_ID", "CODEX_SESSION_ID", "OPENCODE_SESSION_ID")

    def _release(self, root: Path) -> Path:
        release = root / "release"
        (release / "adapters/claude").mkdir(parents=True)
        shipped = json.loads((REPO_ROOT / "adapters/claude/settings.json").read_text(encoding="utf-8"))
        (release / "adapters/claude/settings.json").write_text(json.dumps({
            "hooks": {"UserPromptSubmit": [{"hooks": [{"type": "command", "command": "true"}]}]},
            "statusLine": {"type": "command", "command": activation.CLAUDE_STATUSLINE_COMMAND},
            "autoMemoryEnabled": False,
            "env": shipped.get("env", {}),
        }), encoding="utf-8")
        return release

    def _merge(self, config: Path, release: Path, previous=None) -> dict:
        original = activation._config_path
        activation._config_path = lambda *_args, **_kwargs: config
        try:
            return activation._merge_claude_settings(release, previous)
        finally:
            activation._config_path = original

    def test_the_shipped_settings_manage_the_four_identity_keys(self):
        self.assertEqual(set(activation.CLAUDE_MANAGED_ENV_KEYS), set(self.KEYS))

    def test_merge_adds_the_keys_and_keeps_an_unrelated_user_env_key(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            release = self._release(root)
            config = root / "settings.json"
            config.write_text(json.dumps({"env": {"MY_OWN": "keep"}}), encoding="utf-8")
            result = self._merge(config, release)
            env = json.loads(config.read_text(encoding="utf-8"))["env"]
            for key in self.KEYS:
                self.assertEqual(env[key], "", key)
            self.assertEqual(env["MY_OWN"], "keep")
            self.assertEqual(result["conflicts"], [])

    def test_a_user_changed_value_is_a_reported_conflict_not_overwritten(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            release = self._release(root)
            config = root / "settings.json"
            config.write_text(json.dumps({"env": {"AGENT_DISPATCH_CALLER_HARNESS": "mine"}}),
                              encoding="utf-8")
            result = self._merge(config, release)
            self.assertIn("env.AGENT_DISPATCH_CALLER_HARNESS", result["conflicts"])
            self.assertEqual(
                json.loads(config.read_text(encoding="utf-8"))["env"]["AGENT_DISPATCH_CALLER_HARNESS"],
                "mine")


class CodexIdentityConfigTest(unittest.TestCase):
    """Codex clears inherited identity through one delimited block in `$CODEX_HOME/config.toml`."""

    BEGIN = "# >>> hearting harness identity (managed by runtime activation; edit outside this block) >>>"
    END = "# <<< hearting harness identity <<<"
    EXCLUDED = ("AGENT_DISPATCH_CALLER_HARNESS", "CLAUDE_CODE_SESSION_ID", "CLAUDE_SESSION_ID",
                "OPENCODE_SESSION_ID", "CLAUDECODE", "CLAUDE_CODE_CHILD_SESSION")

    def _release(self, root: Path) -> Path:
        release = root / "release"
        fragment = release / "adapters/codex/config"
        fragment.mkdir(parents=True)
        (fragment / "harness-identity.toml").write_bytes(
            (REPO_ROOT / "adapters/codex/config/harness-identity.toml").read_bytes())
        (fragment / "tui-statusline.toml").write_bytes(
            (REPO_ROOT / "adapters/codex/config/tui-statusline.toml").read_bytes())
        return release

    def _call(self, name, config: Path, *args):
        original = activation._config_path
        activation._config_path = lambda *_a, **_k: config
        try:
            return getattr(activation, name)(*args)
        finally:
            activation._config_path = original

    def _merge(self, config, release, previous=None):
        return self._call("_merge_codex_identity_config", config, release, previous, "global")

    def _unmerge(self, config, state, dry_run=False):
        return self._call("_unmerge_codex_identity_config", config, state, "global", dry_run)

    def _effective(self, config: Path):
        import tomllib
        policy = tomllib.loads(config.read_text(encoding="utf-8")).get("shell_environment_policy", {})
        return policy.get("set", {}), policy.get("filters", {})

    def _assert_clears_inherited(self, config: Path):
        values, filters = self._effective(config)
        self.assertNotIn("AGENT_DISPATCH_CALLER_HARNESS", values)
        self.assertNotIn("AGENT_DISPATCH_CURRENT_HARNESS", filters)
        for key in self.EXCLUDED:
            self.assertEqual(filters.get(key), "exclude", key)

    def test_an_absent_config_gets_the_block(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            config = root / "home" / "config.toml"
            result = self._merge(config, self._release(root))
            self.assertEqual(result["kind"], "codex-config-merged")
            self.assertEqual(result["conflicts"], [])
            self.assertIn(self.BEGIN, config.read_text(encoding="utf-8"))
            self._assert_clears_inherited(config)

    def test_runtime_config_preparation_moves_thread_id_first_and_deactivation_restores_it(self):
        import tomllib
        import native_context
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            release = self._release(root)
            config = root / "home" / "config.toml"
            original = ('[tui]\nstatus_line = ["project-name", "thread-id", "custom"]\n'
                        'status_line_use_colors = false\n')
            config.parent.mkdir(parents=True)
            config.write_text(original, encoding="utf-8")
            projection = {"native_context": {"codex": {}}, "report_lines": [],
                          "pre_projection_exists": True,
                          "pre_projection_bytes": original.encode("utf-8")}
            with mock.patch.object(activation, "_config_path", return_value=config), \
                 mock.patch.object(native_context, "project_context_window", return_value=projection):
                changes = activation._prepare_runtime_config("codex", release, None)
            self.assertTrue(changes[0]["tui_status_line_changed"])
            parsed_root = tomllib.loads(config.read_text(encoding="utf-8"))
            self.assertIs(parsed_root["check_for_update_on_startup"], False)
            parsed = parsed_root["tui"]
            self.assertEqual(parsed["status_line"], ["thread-id", "project-name", "custom"])
            self.assertIs(parsed["status_line_use_colors"], False)
            self.assertIn(self.BEGIN, config.read_text(encoding="utf-8"))

            state = {"managed_config": {"codex_identity": changes[0]["managed_config"],
                                        "codex_tui": changes[0]["tui_record"]}}
            with mock.patch.object(activation, "_config_path", return_value=config):
                activation._unmerge_codex_identity_config(state, "global")
            remaining = config.read_text(encoding="utf-8")
            parsed = tomllib.loads(remaining)["tui"]
            self.assertEqual(parsed["status_line"], ["project-name", "thread-id", "custom"])
            self.assertIs(parsed["status_line_use_colors"], False)
            self.assertNotIn(self.BEGIN, remaining)

    def test_runtime_activation_startup_absent_true_false_dry_run_and_receipt_carry(self):
        import native_context
        import stat
        import tomllib
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            release = self._release(root)
            tui = ('[tui]\nstatus_line = ["thread-title", "git-branch", "context-used", '
                   '"model-with-reasoning", "five-hour-limit", "weekly-limit", "thread-id"]\n'
                   'status_line_use_colors = true\n')
            for label, explicit, expected in (("absent", "", False),
                                              ("true", "check_for_update_on_startup = true\n", True),
                                              ("false", "check_for_update_on_startup = false\n", False)):
                with self.subTest(label=label):
                    config = root / label / "config.toml"
                    config.parent.mkdir()
                    original = explicit + tui
                    config.write_text(original, encoding="utf-8")
                    projection = {"native_context": {"codex": {}}, "report_lines": [],
                                  "pre_projection_exists": True,
                                  "pre_projection_bytes": original.encode("utf-8")}
                    with mock.patch.object(activation, "_config_path", return_value=config), \
                         mock.patch.object(native_context, "project_context_window", return_value=projection):
                        first = activation._prepare_runtime_config("codex", release, None)
                    first_state = {"managed_config": {
                        "codex_identity": first[0].get("managed_config"),
                        "codex_tui": first[0].get("tui_record")}}
                    parsed = tomllib.loads(config.read_text(encoding="utf-8"))
                    self.assertIs(parsed["check_for_update_on_startup"], expected)
                    first_receipt = (first[0].get("managed_config") or {}).get("startup_default")
                    self.assertEqual(bool(first_receipt), label == "absent")
                    once = config.read_bytes()

                    with mock.patch.object(activation, "_config_path", return_value=config), \
                         mock.patch.object(native_context, "project_context_window", return_value=projection):
                        second = activation._prepare_runtime_config("codex", release, first_state)
                    second_receipt = (second[0].get("managed_config") or {}).get("startup_default")
                    self.assertEqual(bool(second_receipt), label == "absent")
                    self.assertEqual(config.read_bytes(), once)

                    state = {"managed_config": {
                        "codex_identity": second[0].get("managed_config"),
                        "codex_tui": second[0].get("tui_record")}}
                    before_dry_run = (config.read_bytes(), stat.S_IMODE(config.stat().st_mode),
                                      config.stat().st_mtime_ns)
                    with mock.patch.object(activation, "_config_path", return_value=config):
                        activation._unmerge_codex_identity_config(state, "global", dry_run=True)
                    self.assertEqual((config.read_bytes(), stat.S_IMODE(config.stat().st_mode),
                                      config.stat().st_mtime_ns), before_dry_run)

                    with mock.patch.object(activation, "_config_path", return_value=config):
                        activation._unmerge_codex_identity_config(state, "global")
                    restored = config.read_text(encoding="utf-8")
                    self.assertEqual(restored, original)
                    self.assertEqual((config.parent / activation.CODEX_IDENTITY_BACKUP).read_bytes(),
                                     original.encode("utf-8"))

    def test_runtime_config_preparation_and_deactivation_preserve_symlink(self):
        import native_context
        import tomllib
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            release = self._release(root)
            target = root / "shared" / "codex.toml"
            target.parent.mkdir()
            original = ('[tui]\nstatus_line = ["project-name", "thread-id", "custom"]\n'
                        'status_line_use_colors = false\n').encode()
            target.write_bytes(original)
            config = root / "home" / "config.toml"
            config.parent.mkdir()
            link_target = os.path.relpath(target, config.parent)
            config.symlink_to(link_target)
            projection = {"native_context": {"codex": {}}, "report_lines": [],
                          "pre_projection_exists": True,
                          "pre_projection_bytes": original}
            with mock.patch.object(activation, "_config_path", return_value=config), \
                 mock.patch.object(native_context, "project_context_window", return_value=projection):
                changes = activation._prepare_runtime_config("codex", release, None)
            self.assertTrue(changes[0]["tui_status_line_changed"])
            self.assertTrue(config.is_symlink())
            self.assertEqual(os.readlink(config), link_target)
            applied = target.read_text(encoding="utf-8")
            parsed_root = tomllib.loads(applied)
            self.assertIs(parsed_root["check_for_update_on_startup"], False)
            parsed = parsed_root["tui"]
            self.assertEqual(parsed["status_line"], ["thread-id", "project-name", "custom"])
            self.assertIs(parsed["status_line_use_colors"], False)
            self.assertIn(self.BEGIN, applied)

            state = {"managed_config": {"codex_identity": changes[0]["managed_config"],
                                        "codex_tui": changes[0]["tui_record"]}}
            with mock.patch.object(activation, "_config_path", return_value=config):
                activation._unmerge_codex_identity_config(state, "global")
            remaining = target.read_text(encoding="utf-8")
            parsed = tomllib.loads(remaining)["tui"]
            self.assertEqual(parsed["status_line"], ["project-name", "thread-id", "custom"])
            self.assertIs(parsed["status_line_use_colors"], False)
            self.assertNotIn(self.BEGIN, remaining)
            self.assertTrue(config.is_symlink())
            self.assertEqual(os.readlink(config), link_target)

    def test_native_window_restores_without_identity_record_and_deletes_created_file(self):
        with tempfile.TemporaryDirectory() as temporary:
            config = Path(temporary) / "config.toml"
            config.write_text("model_context_window = 800000\n", encoding="utf-8")
            state = {"managed_config": {"native_context": {"codex": {
                "file_created": True, "keys": {"model_context_window": {
                    "baseline": {"present": False}, "projected": 800000}}}}}}
            self.assertEqual(self._unmerge(config, state), [str(config)])
            self.assertFalse(config.exists())

    def test_native_window_restores_independently_when_identity_block_was_edited(self):
        with tempfile.TemporaryDirectory() as temporary:
            config = Path(temporary) / "config.toml"
            edited = self.BEGIN + "\n[shell_environment_policy.filters]\n# user edit\n" + self.END + "\n"
            config.write_text("model_context_window = 800000\n\n" + edited, encoding="utf-8")
            state = {"managed_config": {
                "codex_identity": {"inserted": self.BEGIN + "\nold block\n" + self.END + "\n"},
                "native_context": {"codex": {"file_created": False, "keys": {
                    "model_context_window": {"baseline": {"present": True, "value": 640000},
                                              "projected": 800000}}}}}}
            self._unmerge(config, state)
            text = config.read_text(encoding="utf-8")
            self.assertIn("model_context_window = 640000", text)
            self.assertIn("# user edit", text)

    def test_empty_original_config_is_retained_after_window_removal(self):
        with tempfile.TemporaryDirectory() as temporary:
            config = Path(temporary) / "config.toml"
            config.write_text("model_context_window = 800000\n", encoding="utf-8")
            state = {"managed_config": {"native_context": {"codex": {
                "file_created": False, "keys": {"model_context_window": {
                    "baseline": {"present": False}, "projected": 800000}}}}}}
            self._unmerge(config, state)
            self.assertTrue(config.is_file())
            self.assertEqual(config.read_text(encoding="utf-8"), "")

    def test_legacy_record_without_identity_block_keeps_user_empty_config(self):
        with tempfile.TemporaryDirectory() as temporary:
            config = Path(temporary) / "config.toml"
            config.write_text("", encoding="utf-8")
            self.assertEqual(self._unmerge(config, {"managed_config": {}}), [])
            self.assertTrue(config.is_file())

    def test_dry_run_leaves_native_config_bytes_mode_and_mtime_unchanged(self):
        with tempfile.TemporaryDirectory() as temporary:
            config = Path(temporary) / "config.toml"
            config.write_bytes(b'model_context_window = 800000 # keep\r\nmodel = "x"\r\n')
            config.chmod(0o640)
            before = (config.read_bytes(), config.stat().st_mode, config.stat().st_mtime_ns)
            state = {"managed_config": {"native_context": {"codex": {
                "file_created": False, "keys": {"model_context_window": {
                    "baseline": {"present": False}, "projected": 800000}}}}}}
            self._unmerge(config, state, dry_run=True)
            self.assertEqual((config.read_bytes(), config.stat().st_mode,
                              config.stat().st_mtime_ns), before)

    def test_the_block_is_appended_after_user_content_and_the_rest_stays_runtime_owned(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            config = root / "config.toml"
            original = 'model = "x"\n\n[projects."/a"]\ntrust_level = "trusted"\n'
            config.write_text(original, encoding="utf-8")
            self._merge(config, self._release(root))
            text = config.read_text(encoding="utf-8")
            self.assertTrue(text.startswith(original))
            self._assert_clears_inherited(config)
            self.assertTrue((root / "config.toml.pre-harness-identity").is_file())
            self.assertEqual((root / "config.toml.pre-harness-identity").read_text(encoding="utf-8"), original)
            import tomllib
            self.assertIs(tomllib.loads(text)["features"]["default_mode_request_user_input"], True)

    def test_a_second_merge_is_byte_identical(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            config = root / "config.toml"
            config.write_text('model = "x"\n', encoding="utf-8")
            release = self._release(root)
            first = self._merge(config, release)
            once = config.read_bytes()
            self._merge(config, release, {"managed_config": {"codex_identity": first["managed_config"]}})
            self.assertEqual(config.read_bytes(), once)

    def test_a_user_policy_with_legacy_arrays_or_a_partial_filters_table_is_a_conflict_and_unchanged(self):
        for label, body in (
            ("exclude", '[shell_environment_policy]\nexclude = ["AWS_*"]\n'),
            ("include_only", '[shell_environment_policy]\ninclude_only = ["PATH"]\n'),
            ("inline filters", '[shell_environment_policy]\nfilters = { "FOO" = "exclude" }\n'),
            ("partial filters", '[shell_environment_policy.filters]\n"FOO" = "exclude"\n'),
        ):
            with self.subTest(label), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                config = root / "config.toml"
                config.write_text(body, encoding="utf-8")
                result = self._merge(config, self._release(root))
                self.assertTrue(result["conflicts"], label)
                self.assertEqual(config.read_text(encoding="utf-8"), body)

    def test_a_user_table_that_already_has_the_effective_values_is_satisfied_without_a_write(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            config = root / "config.toml"
            body = ('[features]\ndefault_mode_request_user_input = true\n\n'
                    '[shell_environment_policy]\ninherit = "core"\n'
                    '[shell_environment_policy.set]\nFOO = "1"\n'
                    '[shell_environment_policy.filters]\n'
                    + "".join('"%s" = "exclude"\n' % key for key in self.EXCLUDED))
            config.write_text(body, encoding="utf-8")
            result = self._merge(config, self._release(root))
            self.assertEqual(result["conflicts"], [])
            self.assertIsNone(result["managed_config"])
            self.assertEqual(config.read_text(encoding="utf-8"), body)

    def test_a_user_set_table_is_not_a_conflict_and_stays_untouched(self):
        # The block defines only `filters`; a user `set` (even one naming a caller on purpose)
        # lives beside it and Codex applies `set` after the exclusions.
        for body in ('[shell_environment_policy]\nset = { FOO = "1" }\n',
                     '[shell_environment_policy.set]\nAGENT_DISPATCH_CALLER_HARNESS = "claude"\n'):
            with self.subTest(body), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                config = root / "config.toml"
                config.write_text(body, encoding="utf-8")
                result = self._merge(config, self._release(root))
                self.assertEqual(result["conflicts"], [])
                self.assertTrue(config.read_text(encoding="utf-8").startswith(body))
                self.assertEqual(self._effective(config)[0], self._effective(
                    _write_tmp(root / "user-only.toml", body))[0])
                _, filters = self._effective(config)
                for key in self.EXCLUDED:
                    self.assertEqual(filters.get(key), "exclude", key)

    def test_a_block_from_the_previous_declaration_is_replaced_not_stacked(self):
        # An earlier build of this block also set the caller name; refresh swaps in the current text.
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            config = root / "config.toml"
            release = self._release(root)
            old_inserted = (
                "\n" + self.BEGIN + '\n[shell_environment_policy.set]\nAGENT_DISPATCH_CALLER_HARNESS = "codex"\n'
                '[shell_environment_policy.filters]\n"CLAUDE_CODE_SESSION_ID" = "exclude"\n' + self.END + "\n")
            config.write_text('model = "x"\n' + old_inserted, encoding="utf-8")
            previous = {"managed_config": {"codex_identity": {"inserted": old_inserted}}}
            result = self._merge(config, release, previous)
            self.assertEqual(result["conflicts"], [])
            text = config.read_text(encoding="utf-8")
            self.assertEqual(text.count(self.BEGIN), 1)
            self.assertNotIn("AGENT_DISPATCH_CALLER_HARNESS = ", text)
            self._assert_clears_inherited(config)

    def test_a_user_policy_table_without_set_or_filters_gets_the_block(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            config = root / "config.toml"
            config.write_text('[shell_environment_policy]\ninherit = "all"\n', encoding="utf-8")
            result = self._merge(config, self._release(root))
            self.assertEqual(result["conflicts"], [])
            self._assert_clears_inherited(config)

    def test_deactivate_removes_only_the_block(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            config = root / "config.toml"
            original = 'model = "x"\n\n[projects."/a"]\ntrust_level = "trusted"\n'
            config.write_text(original, encoding="utf-8")
            result = self._merge(config, self._release(root))
            changed = self._unmerge(config, {"managed_config": {"codex_identity": result["managed_config"]}})
            self.assertEqual(changed, [str(config)])
            self.assertEqual(config.read_text(encoding="utf-8"), original)

    def test_deactivate_removes_a_config_activation_created(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            config = root / "home" / "config.toml"
            result = self._merge(config, self._release(root))
            changed = self._unmerge(config, {"managed_config": {"codex_identity": result["managed_config"]}})
            self.assertEqual(changed, [str(config)])
            self.assertFalse(config.exists())

    def test_deactivate_keeps_an_empty_config_the_user_had(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            config = root / "config.toml"
            config.write_text("", encoding="utf-8")
            result = self._merge(config, self._release(root))
            self._unmerge(config, {"managed_config": {"codex_identity": result["managed_config"]}})
            self.assertTrue(config.is_file())
            self.assertEqual(config.read_text(encoding="utf-8"), "")

    def test_deactivate_leaves_a_block_the_user_edited(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            config = root / "config.toml"
            result = self._merge(config, self._release(root))
            edited = config.read_text(encoding="utf-8").replace('"CLAUDECODE"', '"MINE"')
            config.write_text(edited, encoding="utf-8")
            # Each insertion is unmerged on its own: the edited block stays exactly as the
            # user left it, while the untouched question feature line still goes.
            expected = activation._codex_feature_remove(edited, result["managed_config"]["feature"])
            self.assertNotEqual(expected, edited)
            self.assertIn('"MINE"', expected)
            self.assertEqual(
                self._unmerge(config, {"managed_config": {"codex_identity": result["managed_config"]}}),
                [str(config)])
            self.assertEqual(config.read_text(encoding="utf-8"), expected)

    def test_invalid_toml_takes_the_existing_activation_error_path(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            config = root / "config.toml"
            config.write_text("not = [valid", encoding="utf-8")
            with self.assertRaisesRegex(activation.ActivationError, "invalid Codex config"):
                self._merge(config, self._release(root))
            self.assertEqual(config.read_text(encoding="utf-8"), "not = [valid")

    def test_a_release_without_the_fragment_is_a_no_op(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            config = root / "config.toml"
            empty_release = root / "old-release"
            empty_release.mkdir()
            result = self._merge(config, empty_release)
            self.assertIsNone(result["managed_config"])
            self.assertFalse(config.exists())

    def test_health_reports_missing_then_clean_and_names_conflicts(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            release = self._release(root)
            config = root / "config.toml"
            config.write_text('model = "x"\n', encoding="utf-8")
            self.assertEqual(self._call("_codex_identity_health", config, release, "global"), (True, []))
            self._merge(config, release)
            self.assertEqual(self._call("_codex_identity_health", config, release, "global"), (False, []))
            config.write_text('[shell_environment_policy]\nexclude = ["A"]\n', encoding="utf-8")
            missing, conflicts = self._call("_codex_identity_health", config, release, "global")
            self.assertTrue(conflicts)

    def test_explicit_feature_true_is_respected_and_false_or_non_boolean_is_preserved(self):
        for value, expected_conflict in (("true", False), ("false", True), ('"yes"', True)):
            with self.subTest(value=value), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                config = root / "config.toml"
                original = f'[features]\nother = "kept"\ndefault_mode_request_user_input = {value}\n'
                config.write_text(original, encoding="utf-8")
                result = self._merge(config, self._release(root))
                self.assertEqual(bool(result["conflicts"]), expected_conflict)
                if expected_conflict:
                    self.assertEqual(result["conflicts"], ["features.default_mode_request_user_input"])
                    content = config.read_bytes()
                    self.assertTrue(content.startswith(original.encode("utf-8")))
                    self.assertIn(self.BEGIN.encode("utf-8"), content)
                    import tomllib
                    parsed = tomllib.loads(content.decode("utf-8"))
                    self.assertEqual(parsed["features"]["default_mode_request_user_input"],
                                     tomllib.loads(original)["features"]["default_mode_request_user_input"])
                    self.assertIsNone(result["managed_config"]["feature"])
                else:
                    self.assertIsNone(result["managed_config"]["feature"])
                    import tomllib
                    self.assertIs(tomllib.loads(config.read_text(encoding="utf-8"))
                                  ["features"]["default_mode_request_user_input"], True)

    def test_deactivate_removes_only_the_inserted_feature_line(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            config = root / "config.toml"
            original = '[features]\napps = false\n\n[model]\nname = "x"\n'
            config.write_text(original, encoding="utf-8")
            result = self._merge(config, self._release(root))
            self.assertEqual(result["conflicts"], [])
            self._unmerge(config, {"managed_config": {"codex_identity": result["managed_config"]}})
            self.assertEqual(config.read_text(encoding="utf-8"), original)

    def test_inline_or_dotted_feature_forms_are_respected_when_true_and_conflicts_when_unsafe(self):
        for original, conflict in (
                ('features = { default_mode_request_user_input = true }\n', False),
                ('features.default_mode_request_user_input = true\n', False),
                ('features = { apps = false }\n', True),
                ('features.apps = false\n', True)):
            with self.subTest(original=original), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                config = root / "config.toml"
                config.write_text(original, encoding="utf-8")
                result = self._merge(config, self._release(root))
                if conflict:
                    self.assertEqual(result["conflicts"], ["features.default_mode_request_user_input"])
                    content = config.read_bytes()
                    self.assertTrue(content.startswith(original.encode("utf-8")))
                    self.assertIn(self.BEGIN.encode("utf-8"), content)
                    parsed = self._feature_parsed(config)
                    self.assertIs(parsed["features"]["apps"], False)
                    self.assertIsNone(result["managed_config"]["feature"])
                else:
                    self.assertEqual(result["conflicts"], [])
                    self.assertTrue(config.read_text(encoding="utf-8").startswith(original))
                    self.assertIsNone(result["managed_config"]["feature"])

    def _feature_parsed(self, config):
        import tomllib
        return tomllib.loads(config.read_text(encoding="utf-8"))

    def test_identity_satisfied_but_feature_missing_inserts_and_records_only_the_feature(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            config = root / "config.toml"
            body = ('[shell_environment_policy]\ninherit = "core"\n'
                    '[shell_environment_policy.set]\nFOO = "1"\n'
                    '[shell_environment_policy.filters]\n'
                    + "".join('"%s" = "exclude"\n' % key for key in self.EXCLUDED))
            config.write_text(body, encoding="utf-8")
            result = self._merge(config, self._release(root))
            self.assertEqual(result["conflicts"], [])
            self.assertIsNone(result["managed_config"]["inserted"])
            self.assertTrue(result["managed_config"]["feature"])
            self.assertNotIn(self.BEGIN, config.read_text(encoding="utf-8"))
            self.assertIs(self._feature_parsed(config)["features"]["default_mode_request_user_input"], True)
            self._unmerge(config, {"managed_config": {"codex_identity": result["managed_config"]}})
            self.assertEqual(config.read_text(encoding="utf-8"), body)

    def test_remerge_never_moves_or_deletes_a_user_key_added_under_the_feature_header(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            config = root / "config.toml"
            release = self._release(root)
            config.write_text('model = "x"\n', encoding="utf-8")
            first = self._merge(config, release)
            self.assertTrue(first["managed_config"]["feature"]["header"])
            edited = config.read_text(encoding="utf-8").replace(
                "default_mode_request_user_input = true\n",
                "default_mode_request_user_input = true\nmine = 1\n", 1)
            config.write_text(edited, encoding="utf-8")
            previous = {"managed_config": {"codex_identity": first["managed_config"]}}
            second = self._merge(config, release, previous)
            self.assertEqual(config.read_text(encoding="utf-8"), edited)
            parsed = self._feature_parsed(config)
            self.assertEqual(parsed["features"], {"default_mode_request_user_input": True, "mine": 1})
            self._unmerge(config, {"managed_config": {"codex_identity": second["managed_config"]}})
            parsed = self._feature_parsed(config)
            self.assertEqual(parsed["features"], {"mine": 1})
            self.assertEqual(parsed["model"], "x")
            self.assertNotIn(self.BEGIN, config.read_text(encoding="utf-8"))

    def test_deactivate_removes_an_activation_created_header_once_it_is_empty(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            config = root / "config.toml"
            original = 'model = "x"'
            config.write_text(original, encoding="utf-8")
            result = self._merge(config, self._release(root))
            self._unmerge(config, {"managed_config": {"codex_identity": result["managed_config"]}})
            self.assertEqual(config.read_text(encoding="utf-8"), original)

    def test_feature_header_spellings_lookalikes_and_other_tables_stay_valid(self):
        cases = {
            "spaced header": '[ features ]\napps = false\n',
            "lookalike in multiline string": 'note = """\n[features]\n"""\n',
            "same key under another table": '[profiles.x]\ndefault_mode_request_user_input = false\n',
            "lookalike string then real header": 'note = """\n[features]\n"""\n\n[features]\napps = false\n',
            "quoted header": '["features"]\napps = false\n',
            "subtable only": '[features.sub]\na = 1\n',
        }
        for label, original in cases.items():
            with self.subTest(label), tempfile.TemporaryDirectory() as temporary:
                import tomllib
                root = Path(temporary)
                config = root / "config.toml"
                config.write_text(original, encoding="utf-8")
                result = self._merge(config, self._release(root))
                self.assertEqual(result["conflicts"], [], label)
                before = tomllib.loads(original)
                after = self._feature_parsed(config)
                self.assertIs(after["features"]["default_mode_request_user_input"], True)
                for key, value in before.items():
                    if key == "features":
                        for sub, sub_value in value.items():
                            self.assertEqual(after["features"][sub], sub_value)
                    else:
                        self.assertEqual(after[key], value, label)
                self._unmerge(config, {"managed_config": {"codex_identity": result["managed_config"]}})
                self.assertEqual(config.read_text(encoding="utf-8"), original, label)

    def test_deactivate_leaves_a_feature_the_user_changed_to_false_or_removed(self):
        for label, edit in (("false", lambda text: text.replace(
                "default_mode_request_user_input = true", "default_mode_request_user_input = false")),
                ("removed", lambda text: text.replace(
                    "default_mode_request_user_input = true\n", ""))):
            with self.subTest(label), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                config = root / "config.toml"
                config.write_text('[features]\napps = false\n', encoding="utf-8")
                result = self._merge(config, self._release(root))
                edited = edit(config.read_text(encoding="utf-8"))
                config.write_text(edited, encoding="utf-8")
                record = {"managed_config": {"codex_identity": {**result["managed_config"], "inserted": None}}}
                self.assertEqual(self._unmerge(config, record), [])
                self.assertEqual(config.read_text(encoding="utf-8"), edited)

    def test_a_feature_conflict_after_activation_drops_the_feature_receipt_and_keeps_identity(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            config = root / "config.toml"
            release = self._release(root)
            config.write_text('[features]\napps = false\n', encoding="utf-8")
            first = self._merge(config, release)
            edited = config.read_text(encoding="utf-8").replace(
                "default_mode_request_user_input = true", "default_mode_request_user_input = false")
            config.write_text(edited, encoding="utf-8")
            second = self._merge(config, release, {"managed_config": {"codex_identity": first["managed_config"]}})
            self.assertEqual(second["conflicts"], ["features.default_mode_request_user_input"])
            self.assertEqual(config.read_text(encoding="utf-8"), edited)
            self.assertEqual(second["managed_config"]["inserted"], first["managed_config"]["inserted"])
            self.assertIsNone(second["managed_config"]["feature"])
            self._unmerge(config, {"managed_config": {"codex_identity": second["managed_config"]}})
            self.assertIn("default_mode_request_user_input = false", config.read_text(encoding="utf-8"))
            self.assertNotIn(self.BEGIN, config.read_text(encoding="utf-8"))

    def test_health_names_a_feature_conflict_and_reports_a_missing_feature(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            release = self._release(root)
            config = root / "config.toml"
            config.write_text('model = "x"\n', encoding="utf-8")
            self._merge(config, release)
            self.assertEqual(self._call("_codex_identity_health", config, release, "global"), (False, []))
            text = config.read_text(encoding="utf-8")
            config.write_text(text.replace("default_mode_request_user_input = true\n", ""), encoding="utf-8")
            self.assertEqual(self._call("_codex_identity_health", config, release, "global"), (True, []))
            config.write_text(text.replace("= true", "= false"), encoding="utf-8")
            self.assertEqual(self._call("_codex_identity_health", config, release, "global"),
                             (False, ["features.default_mode_request_user_input"]))


class OpencodeTuiSeedTest(unittest.TestCase):
    """The TUI identity entry registers through an absent-only tui.json seed."""

    def _release(self, root: Path) -> Path:
        release = root / "release"
        template_dir = release / "adapters" / "opencode" / "tui"
        template_dir.mkdir(parents=True)
        (template_dir / "tui.json").write_bytes(
            (REPO_ROOT / "adapters/opencode/tui/tui.json").read_bytes())
        return release

    def _seed(self, home, release, previous=None):
        original = activation.paths.runtime_home
        activation.paths.runtime_home = lambda runtime, scope="global": home
        try:
            return activation._seed_opencode_tui_entry(release, previous, "global")
        finally:
            activation.paths.runtime_home = original

    def _unseed(self, home, state, dry_run=False):
        original = activation.paths.runtime_home
        activation.paths.runtime_home = lambda runtime, scope="global": home
        try:
            return activation._unseed_opencode_tui_entry(state, "global", dry_run=dry_run)
        finally:
            activation.paths.runtime_home = original

    def test_absent_config_gets_the_seed_and_a_second_seed_is_present(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            home = root / "home"
            release = self._release(root)
            first = self._seed(home, release)
            self.assertEqual(first["status"], "seeded")
            target = home / "tui.json"
            self.assertEqual(target.read_bytes(),
                             (REPO_ROOT / "adapters/opencode/tui/tui.json").read_bytes())
            second = self._seed(home, release, {"managed_config": {"opencode_tui": first["managed_config"]}})
            self.assertEqual(second["status"], "present")
            self.assertEqual(target.read_bytes(),
                             (REPO_ROOT / "adapters/opencode/tui/tui.json").read_bytes())

    def test_an_existing_user_file_stays_byte_identical_and_unowned(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            home = root / "home"
            home.mkdir(parents=True)
            target = home / "tui.json"
            body = '{"plugin": ["user-entry.ts"], "theme": "user-theme"}\n'
            target.write_text(body, encoding="utf-8")
            release = self._release(root)
            result = self._seed(home, release)
            self.assertEqual(result["status"], "user-managed")
            self.assertIsNone(result["managed_config"])
            self.assertEqual(target.read_text(encoding="utf-8"), body)

    def test_same_bytes_without_a_prior_record_are_still_unowned(self):
        # F3: byte equality alone never creates ownership, so uninstall
        # must not select the file.
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            home = root / "home"
            home.mkdir(parents=True)
            target = home / "tui.json"
            target.write_bytes((REPO_ROOT / "adapters/opencode/tui/tui.json").read_bytes())
            release = self._release(root)
            result = self._seed(home, release)
            self.assertEqual(result["status"], "user-managed")
            self.assertIsNone(result["managed_config"])
            self.assertEqual(self._unseed(home, {"managed_config": {}}, dry_run=True), [])
            self.assertTrue(target.is_file())

    def test_a_symlink_is_never_claimed_or_removed(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            home = root / "home"
            home.mkdir(parents=True)
            real = root / "real-tui.json"
            real.write_text('{"plugin": []}\n', encoding="utf-8")
            (home / "tui.json").symlink_to(real)
            release = self._release(root)
            result = self._seed(home, release)
            self.assertEqual(result["status"], "user-managed")
            self.assertIsNone(result["managed_config"])
            state = {"managed_config": {"opencode_tui": {"seeded": real.read_text(encoding="utf-8")}}}
            self.assertEqual(self._unseed(home, state), [])
            self.assertTrue((home / "tui.json").is_symlink())

    def test_unseed_removes_only_the_exact_bytes_it_wrote(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            home = root / "home"
            release = self._release(root)
            first = self._seed(home, release)
            state = {"managed_config": {"opencode_tui": first["managed_config"]}}
            self.assertEqual(self._unseed(home, state, dry_run=True), [str(home / "tui.json")])
            self.assertTrue((home / "tui.json").is_file())
            self.assertEqual(self._unseed(home, state), [str(home / "tui.json")])
            self.assertFalse((home / "tui.json").exists())
            again = self._seed(home, release)
            edited = (home / "tui.json").read_text(encoding="utf-8") + "\n"
            (home / "tui.json").write_text(edited, encoding="utf-8")
            kept = {"managed_config": {"opencode_tui": again["managed_config"]}}
            self.assertEqual(self._unseed(home, kept), [])
            self.assertEqual((home / "tui.json").read_text(encoding="utf-8"), edited)



class HerdrIntegrationAdoptionTest(unittest.TestCase):
    def test_official_herdr_assets_are_copied_to_runtime_homes(self):
        with tempfile.TemporaryDirectory() as temporary:
            home = Path(temporary) / "runtime-home"
            with mock.patch.object(activation.paths, "runtime_home", return_value=home):
                expected = {
                    "claude": {"hooks/herdr-agent-state.sh"},
                    "codex": {"herdr-agent-state.sh"},
                    "opencode": {"plugins/herdr-agent-state.js", "herdr-tui-session.js",
                                 "herdr-opencode/tui.js"},
                }
                for runtime, dests in expected.items():
                    entries = activation._linked_entries(runtime, REPO_ROOT, "global")
                    assets = [entry for entry in entries
                              if Path(entry["dest"]).relative_to(home).as_posix() in dests]
                    self.assertEqual({Path(entry["dest"]).relative_to(home).as_posix()
                                      for entry in assets}, dests)
                    self.assertEqual(len(assets), len(dests), assets)
                    self.assertTrue(all(entry["kind"] == "copy" for entry in assets), assets)

    def _write(self, path, *lines):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("\n".join(lines) + "\n")
        return path

    def test_only_herdrs_own_file_for_the_same_integration_is_adopted(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            source = self._write(root / "src/herdr-agent-state.js", "// installed by herdr",
                                 "// HERDR_INTEGRATION_ID=opencode", "// HERDR_INTEGRATION_VERSION=13")
            dest = self._write(root / "home/plugins/herdr-agent-state.js", "// installed by herdr",
                               "// managed by herdr; reinstalling or updating the integration overwrites this file.",
                               "// HERDR_INTEGRATION_ID=opencode", "// HERDR_INTEGRATION_VERSION=9")
            activation._safe_existing_dest(dest, "copy", set(), [], source)
            refused = {
                "other integration": ("// installed by herdr", "// HERDR_INTEGRATION_ID=opencode-tui"),
                "user file": ("// my own plugin", "// HERDR_INTEGRATION_ID=opencode"),
            }
            for name, lines in refused.items():
                with self.subTest(name):
                    self._write(dest, *lines)
                    with self.assertRaisesRegex(activation.ActivationError, "destination collision"):
                        activation._safe_existing_dest(dest, "copy", set(), [], source)
            self._write(dest, "// installed by herdr", "// HERDR_INTEGRATION_ID=opencode")
            plain = self._write(root / "src/plain.js", "// HERDR_INTEGRATION_ID=opencode")
            for name, src in (("source without herdr header", plain), ("no source", None)):
                with self.subTest(name):
                    with self.assertRaisesRegex(activation.ActivationError, "destination collision"):
                        activation._safe_existing_dest(dest, "copy", set(), [], src)

class NativeAgentRenderTest(unittest.TestCase):
    """Activation renders native agents from the runtime home's selected models.conf."""

    DEEP_KEYS = {
        "claude": ("CFG_TIER_DEEP_MODEL", "CFG_TIER_BALANCED_DEEP_MODEL"),
        "codex": ("CFG_TIER_DEEP_MODEL",),
        "opencode": ("CFG_TIER_BALANCED_DEEP_MODEL",),
    }
    EXT = {"claude": ".md", "codex": ".toml", "opencode": ".md"}
    # The shipped profiles mostly name a model. A user copy that puts them on their tiers
    # is what lets an edited tier reach the rendered agents.
    TIER_PROFILES = {
        "claude": {},
        "codex": {"CFG_MODEL_PROFILE_DEEP": "deep:xhigh", "CFG_MODEL_PROFILE_BALANCED": "light:high",
                  "CFG_MODEL_PROFILE_LIGHT": "light:medium"},
        "opencode": {"CFG_MODEL_PROFILE_DEEP": "balanced-deep:xhigh", "CFG_MODEL_PROFILE_BALANCED": "light:max",
                     "CFG_MODEL_PROFILE_LIGHT": "light:max"},
    }
    opencode_deep_on = False
    CATALOG = ("general-purpose", "light", "deep", "balanced")

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        patched = fixture_env.patched_environment(self.root / "fixture", REPO_ROOT)
        patched.__enter__()
        self.addCleanup(patched.__exit__, None, None, None)
        version = mock.patch.dict(os.environ, {"OPENCODE_RUNTIME_VERSION": "2.0.32"})
        version.start()
        self.addCleanup(version.stop)

    # -- helpers -------------------------------------------------------------
    def home(self, runtime):
        return activation.paths.runtime_home(runtime)

    def agent(self, runtime, name):
        return self.home(runtime) / "agents" / f"{name}{self.EXT[runtime]}"

    def shipped_conf(self, runtime):
        if runtime == "opencode" and self.opencode_deep_on:
            return opencode_enabled_fixture.enabled_text()
        return (REPO_ROOT / "adapters" / runtime / "config" / "models.conf").read_text(encoding="utf-8")

    def write_conf(self, runtime, edits=None, text=None):
        text = self.shipped_conf(runtime) if text is None else text
        for key, value in (edits or {}).items():
            line = f'{key}="{value}"' if " " in value else f"{key}={value}"
            pattern = re.compile(rf"^{key}=.*$", re.M)
            text = pattern.sub(lambda _m: line, text, count=1) if pattern.search(text) else text + f"\n{line}\n"
        target = self.home(runtime) / "agent-config" / "models.conf"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")

    def turn_opencode_deep_on(self):
        """For a rule that needs all four agents: OpenCode ships `deep` off, so this test's
        base table turns it on."""
        self.opencode_deep_on = True
        self.write_conf("opencode")

    def write_legacy_conf(self, runtime):
        text = self.shipped_conf(runtime)
        text = re.sub(r"^CFG_MODEL_PROFILE_(?:BALANCED|GRANULARITY_BALANCED)=.*\n", "", text, flags=re.M)
        text = re.sub(r"\s*balanced:balanced(?=\s|\")", "", text)
        self.write_conf(runtime, text=text)

    def model_of(self, path):
        match = re.search(r'^model\s*[=:]\s*"?([^"\n]+?)"?\s*$', path.read_text(encoding="utf-8"), re.M)
        return match.group(1) if match else None

    def shipped_snapshot(self):
        return {
            str(path): path.read_bytes()
            for runtime in ("claude", "codex", "opencode")
            for path in sorted((REPO_ROOT / "adapters" / runtime / "agents").rglob("*")) if path.is_file()
        }

    def user_models(self, runtime, deep="fixture-user-deep", light="fixture-user-light"):
        edits = {key: deep for key in self.DEEP_KEYS[runtime]}
        edits.update(self.TIER_PROFILES[runtime])
        edits["CFG_TIER_LIGHT_MODEL"] = light
        if runtime == "claude":
            edits["CFG_MODEL_PROFILE_LIGHT"] = f"model/{light}:medium"
        return edits

    def shipped_models(self, runtime, tiers=None, *, profiles=None):
        sys.path.insert(0, str(REPO_ROOT / "utilities"))
        import model_profile
        cfg = model_profile.load_config(REPO_ROOT / "adapters" / runtime / "config" / "models.conf")
        if tiers is not None:
            return sorted({cfg[key] for key in tiers})
        if profiles is None:
            profiles = [token.split(":", 1)[1] for token in cfg["CFG_NATIVE_AGENT_CATALOG"].split()]
        return sorted({model_profile.resolve_profile_values(runtime, cfg, profile)["model"]
                       for profile in profiles
                       if cfg.get("CFG_MODEL_PROFILE_" + profile.upper().replace("-", "_")) != "off"})

    def installed_agents(self, runtime):
        directory = self.home(runtime) / "agents"
        return sorted(item.name for item in directory.iterdir()) if directory.is_dir() else []

    def lines(self, report):
        return "\n".join(report.get("report_lines", []))

    def opencode_preflight(self, agent_home=REPO_ROOT, script=REPO_ROOT / "adapters/opencode/bin/preflight.sh"):
        """`preflight.sh headless --check` against this home, with a stand-in `opencode` on PATH."""
        stub = self.root / "bin" / "opencode"
        stub.parent.mkdir(parents=True, exist_ok=True)
        stub.write_text("#!/bin/sh\necho 2.0.32\n", encoding="utf-8")
        stub.chmod(0o755)
        env = {**os.environ, "PATH": f"{stub.parent}{os.pathsep}{os.environ.get('PATH', '')}",
               "AGENT_HOME": str(agent_home)}
        return subprocess.run(["sh", str(script), "headless", "--check",
                               str(REPO_ROOT)], env=env, capture_output=True, text=True, timeout=600)

    # main before memory-scout retired: an older source that still ships its unpinned definition, and whose
    # runtime_activation has no `_agents_withheld_by_policy`.
    OLDER_SOURCE = "0ea6458b3"

    def older_source(self):
        """A copy of that main, made once per class from the checkout's history."""
        cls = type(self)
        if getattr(cls, "_older_source", None) is None:
            archive = subprocess.run(["git", "-C", str(REPO_ROOT), "archive", self.OLDER_SOURCE], capture_output=True)
            if archive.returncode != 0:
                self.skipTest(f"needs commit {self.OLDER_SOURCE} in the checkout's history")
            temporary = tempfile.TemporaryDirectory()
            cls.addClassCleanup(temporary.cleanup)
            subprocess.run(["tar", "-x", "-C", temporary.name], input=archive.stdout, check=True)
            cls._older_source = Path(temporary.name)
        return cls._older_source

    def source_install(self, source, *, v2=False):
        """The source installer from `source` (it records no activation); returns its agent/ links."""
        import drivers.opencode as source_installer
        version = mock.patch.dict(os.environ, {} if v2 else {"OPENCODE_RUNTIME_VERSION": "1.19.0"})  # v1 guard file
        version.start()
        self.addCleanup(version.stop)
        with mock.patch.dict(os.environ, {"AGENT_HOME": str(source)}):
            self.assertFalse(source_installer.install()["blocked"])
        home = self.home("opencode")
        self.assertFalse((home / ".harness/activation.json").exists())
        installed = sorted((home / "agent").glob("*.md"))
        self.assertTrue(installed)
        return installed

    # -- T1 / T6: the verify condition ---------------------------------------
    def test_all_three_adapters_follow_the_user_models_and_never_touch_shipped_files(self):
        before = self.shipped_snapshot()
        for runtime in ("claude", "codex", "opencode"):
            with self.subTest(runtime):
                self.write_conf(runtime, self.user_models(runtime))
                report = activation.activate(runtime, "linked", str(REPO_ROOT))
                self.assertEqual(report["model_config_source"], "user")
                self.assertEqual(report["freshness"], "fresh", report)
                models = {}
                for name in self.CATALOG:
                    path = self.agent(runtime, name)
                    self.assertTrue(path.is_file() and not path.is_symlink(), path)
                    models[name] = self.model_of(path)
                self.assertEqual(models["deep"], "fixture-user-deep")
                self.assertEqual(models["light"], "fixture-user-light")
                self.assertEqual(models["balanced"], "fixture-user-light")
                self.assertEqual(models["general-purpose"], "fixture-user-light")
                self.assertEqual(sorted(self.installed_agents(runtime)),
                                 sorted(f"{name}{self.EXT[runtime]}" for name in self.CATALOG))
        self.assertEqual(self.shipped_snapshot(), before)

    # -- T2: a copy equal to the shipped file projects the shipped files ------
    def test_a_user_copy_equal_to_shipped_keeps_shipped_links_and_the_old_digest(self):
        for runtime in ("claude", "codex", "opencode"):
            with self.subTest(runtime):
                report = activation.activate(runtime, "linked", str(REPO_ROOT))
                self.assertEqual(report["model_config_source"], "user")
                general = self.agent(runtime, "general-purpose")
                self.assertEqual(self.model_of(general), self.model_of(self.agent(runtime, "balanced")))
                if runtime == "claude":
                    self.assertRegex(general.read_text(encoding="utf-8"), r"(?m)^effort: high$")
                desired = activation._desired_entries(runtime, "linked", REPO_ROOT, REPO_ROOT, "x", "global")
                # No agent is rendered; OpenCode's V2 server and TUI plugin entries always are.
                # Codex agents are files with the shipped bytes: Codex refuses a linked role file.
                renders = [e for e in desired if e["kind"] == "render"]
                agents = [e for e in desired if Path(e["dest"]).parent == self.home(runtime) / "agents"]
                self.assertEqual(sorted(Path(e["dest"]).relative_to(self.home(runtime)).as_posix() for e in renders),
                                 ["plugins/hearting-guards/index.ts", "plugins/hearting-tui-identity/tui.ts"]
                                 if runtime == "opencode" else
                                 sorted(Path(e["dest"]).relative_to(self.home(runtime)).as_posix() for e in agents)
                                 if runtime == "codex" else [])
                # OpenCode ships `deep` off and so has no `deep` agent.
                self.assertEqual(len(agents), 3 if runtime == "opencode" else 4)
                self.assertEqual(self.agent(runtime, "deep").exists(), runtime != "opencode")
                for entry in agents:
                    dest = Path(entry["dest"])
                    if runtime == "codex":
                        self.assertFalse(dest.is_symlink(), dest)
                        self.assertEqual(dest.read_bytes(), Path(entry["source"]).read_bytes())
                        continue
                    self.assertTrue(dest.is_symlink(), dest)
                    self.assertEqual(dest.resolve(), Path(entry["source"]).resolve())
                self.assertEqual(report["projection_digest"], activation._projection_digest(desired))
                if runtime == "claude":
                    self.assertEqual(report["projection_digest"],
                                     activation._digest_paths(Path(e["source"]) for e in desired))

    def test_refresh_preserves_an_existing_general_purpose_catalog(self):
        for runtime in ("claude", "codex", "opencode"):
            with self.subTest(runtime):
                self.write_conf(runtime, {"CFG_NATIVE_AGENT_CATALOG":
                    "general-purpose:balanced-deep light:light deep:deep balanced:balanced"})
                config = self.home(runtime) / "agent-config" / "models.conf"
                prior = config.read_bytes()
                activation.activate(runtime, "linked", str(REPO_ROOT))
                report = activation.refresh(runtime)
                self.assertEqual(config.read_bytes(), prior)
                self.assertEqual(report["model_config_source"], "user")
                self.assertEqual(self.model_of(self.agent(runtime, "general-purpose")),
                                 self.shipped_models(runtime, profiles=("balanced-deep",))[0])

    def test_legacy_user_copy_keeps_balanced_on_activate_and_refresh(self):
        for runtime in ("claude", "codex", "opencode"):
            with self.subTest(runtime):
                self.write_legacy_conf(runtime)
                activation.activate(runtime, "linked", str(REPO_ROOT))
                report = activation.refresh(runtime)
                balanced = self.agent(runtime, "balanced")
                self.assertTrue(balanced.is_file(), balanced)
                shipped = next((path for path in (REPO_ROOT / "adapters" / runtime / "agents").rglob(balanced.name)
                                if path.is_file()), None)
                if shipped is not None and balanced.read_bytes() == shipped.read_bytes() \
                        and runtime != "codex":  # Codex agents are always files
                    self.assertTrue(balanced.is_symlink(), balanced)
                    self.assertEqual(balanced.resolve(), shipped.resolve())
                else:
                    self.assertFalse(balanced.is_symlink(), balanced)
                self.assertFalse(any("balanced not-in-selected-catalog" in line
                                     for line in report.get("report_lines", [])))

    def test_refresh_failure_after_render_restores_the_prior_shipped_activation(self):
        runtime = "opencode"
        source = REPO_ROOT / "adapters" / runtime / "agents" / "balanced" / f"balanced{self.EXT[runtime]}"
        source_bytes = source.read_bytes()
        activation.activate(runtime, "linked", str(REPO_ROOT))
        destination = self.agent(runtime, "balanced")
        self.assertTrue(destination.is_symlink())
        shipped_target = os.readlink(destination)
        state_path = activation._state_path(runtime)
        prior_state = state_path.read_bytes()

        self.write_conf(runtime, self.user_models(runtime))
        desired = activation._desired_entries(
            runtime, "linked", REPO_ROOT, REPO_ROOT, activation.source_revision(REPO_ROOT), "global"
        )
        first_render_index = next(
            index for index, item in enumerate(desired, start=1)
            if item["kind"] == "render" and item["surface"] == "agent"
        )
        with mock.patch.dict(os.environ, {"HARNESS_RUNTIME_FAIL_AFTER": str(first_render_index)}):
            with self.assertRaisesRegex(activation.ActivationError, "injected failure"):
                activation.refresh(runtime)

        self.assertTrue(destination.is_symlink())
        self.assertEqual(os.readlink(destination), shipped_target)
        self.assertEqual(source.read_bytes(), source_bytes)
        self.assertEqual(state_path.read_bytes(), prior_state)
        self.write_conf(runtime)
        self.assertEqual(activation.status(runtime)["freshness"], "fresh")
        for item in desired:
            if item["kind"] == "render" and item["surface"] == "agent":
                destination = Path(item["dest"])
                if destination.name == "deep.md":  # shipped `deep` is off: the failed refresh left none
                    self.assertFalse(destination.exists() or destination.is_symlink(), destination)
                    continue
                self.assertTrue(destination.is_symlink(), destination)
                self.assertEqual(destination.resolve(), Path(item["source"]).resolve())

    # -- T3: known defect 1 --------------------------------------------------
    def test_every_model_main_session_only_projects_no_agents_and_never_falls_back_to_shipped(self):
        self.turn_opencode_deep_on()
        for runtime in ("codex", "claude", "opencode"):
            with self.subTest(runtime):
                activation.activate(runtime, "linked", str(REPO_ROOT))
                before = self.installed_agents(runtime)
                self.assertIn(f"deep{self.EXT[runtime]}", before)
                self.write_conf(runtime, {"CFG_MAIN_SESSION_ONLY_MODELS": " ".join(self.shipped_models(runtime))})
                report = activation.refresh(runtime)
                self.assertEqual(self.installed_agents(runtime), [])
                text = self.lines(report)
                for name in self.CATALOG:
                    self.assertIn(f"native agent {name} withheld", text)
                self.assertEqual(report["freshness"], "fresh", report)
                if runtime == "codex":  # the mode files are still applied beside no agent file
                    self.assertTrue((self.home("codex") / "agent-modes/plan/frame.md").is_symlink())
                if runtime == "opencode":
                    check = self.opencode_preflight()
                    self.assertIn("check=ok", check.stdout, check.stdout + check.stderr)

    def test_a_blank_or_broken_catalog_is_not_an_empty_surface_by_policy(self):
        # No valid name, or a malformed entry, withholds nothing (review R2 🔴2): refresh fails and keeps
        # the definitions it had and its record. A malformed entry beside a valid name whose model is
        # withheld does not count either (review R3 🟡2).
        self.turn_opencode_deep_on()
        for runtime in ("codex", "claude", "opencode"):
            activation.activate(runtime, "linked", str(REPO_ROOT))
            directory = self.home(runtime) / "agents"
            before = {path.name: path.read_bytes() for path in directory.iterdir()}
            record = activation._state_path(runtime).read_bytes()
            self.assertIn(f"deep{self.EXT[runtime]}", before)
            light = " ".join(self.shipped_models(runtime, profiles=("light",)))
            for edits in ({"CFG_NATIVE_AGENT_CATALOG": " "}, {"CFG_NATIVE_AGENT_CATALOG": "broken-token"},
                          {"CFG_NATIVE_AGENT_CATALOG": "light:light broken-token",
                           "CFG_MAIN_SESSION_ONLY_MODELS": light}):
                with self.subTest(runtime=runtime, **edits):
                    self.write_conf(runtime, edits)
                    with self.assertRaisesRegex(activation.ActivationError, "activation surfaces: agent"):
                        activation.refresh(runtime)
                    self.assertEqual({path.name: path.read_bytes() for path in directory.iterdir()}, before)
                    self.assertEqual(activation._state_path(runtime).read_bytes(), record)

    # -- T3a: an empty agent surface is not the policy's unless the plan says so (review 🔴2) ------
    def test_a_plan_that_lost_its_rows_or_a_home_that_lost_its_files_is_not_fresh(self):
        self.turn_opencode_deep_on()
        real_run = subprocess.run

        def empty_plan(argv, *args, **kwargs):  # a renderer answering with a valid but empty envelope
            if any(str(part).endswith("sync-native-agents.py") for part in argv[:2]):
                return subprocess.CompletedProcess(argv, 0, json.dumps(
                    {"schema": "hearting.native-agents/v1", "agents": [], "static_names": []}), "")
            return real_run(argv, *args, **kwargs)
        for runtime in ("codex", "claude", "opencode"):
            with self.subTest(runtime):
                activation.activate(runtime, "linked", str(REPO_ROOT))
                activation._NATIVE_AGENT_PLANS.clear()
                with mock.patch.object(activation.subprocess, "run", side_effect=empty_plan):
                    with self.assertRaisesRegex(activation.ActivationError, "activation surfaces: agent"):
                        activation.refresh(runtime)     # Codex: its mode files do not stand in
                    self.assertEqual(activation.status(runtime)["freshness"], "missing")
                activation._NATIVE_AGENT_PLANS.clear()
                self.assertTrue((self.home(runtime) / "agents" / f"deep{self.EXT[runtime]}").exists())
                for name in self.CATALOG:               # the plan is whole; the home lost its files
                    # destructive-ok: reason=simulate a home that lost its projected agent files; boundary=agent leaves this test's activation wrote in its private runtime home
                    self.agent(runtime, name).unlink()
                self.assertEqual(activation.status(runtime)["freshness"], "missing")
                if runtime == "opencode":
                    check = self.opencode_preflight()
                    self.assertEqual(check.returncode, 69, check.stdout)
                    self.assertIn("reason=opencode-native-agents-missing", check.stdout)
                    for name in self.CATALOG:           # every expected link now points at nothing (R2 🔴3)
                        self.agent(runtime, name).symlink_to(self.root / "gone" / f"{name}.md")
                    check = self.opencode_preflight()
                    self.assertEqual(check.returncode, 69, check.stdout)
                    self.assertIn("reason=opencode-native-agents-missing", check.stdout)
                    for name in self.CATALOG:
                        # destructive-ok: reason=drop the broken links this test made; boundary=agent leaves this test linked in its private runtime home
                        self.agent(runtime, name).unlink()
                self.assertEqual(activation.refresh(runtime)["freshness"], "fresh")

    def test_a_source_install_with_no_activation_record_needs_its_agent_definitions(self):
        # The v1 source installer records no activation (review R2 🔴3): the preflight still needs a
        # readable definition where it links them, unless the selected models.conf withholds every agent.
        installed = self.source_install(REPO_ROOT)
        check = self.opencode_preflight()
        self.assertEqual(check.returncode, 0, check.stdout + check.stderr)
        for path in installed:
            # destructive-ok: reason=simulate a source install that lost its agent links; boundary=agent leaves the fixture's installer linked in its private runtime home
            path.unlink()
        check = self.opencode_preflight()
        self.assertEqual(check.returncode, 69, check.stdout)
        self.assertIn("reason=opencode-native-agents-missing", check.stdout)
        self.write_conf("opencode", {"CFG_MAIN_SESSION_ONLY_MODELS": " ".join(self.shipped_models("opencode"))})
        check = self.opencode_preflight()
        self.assertEqual(check.returncode, 0, check.stdout + check.stderr)

    def test_a_v2_source_install_without_a_record_passes_the_guard_check(self):
        self.source_install(REPO_ROOT, v2=True)
        check = self.opencode_preflight()
        self.assertEqual(check.returncode, 0, check.stdout + check.stderr)

    def test_an_older_source_whose_renderer_still_projects_a_definition_needs_it(self):
        # Beside the case above: the policy excuses a lost definition only when the renderer projects none
        # (review R3 🔴2). main's renderer still projects the unpinned memory-scout no models.conf withholds,
        # so with every catalog model withheld the home that lost it fails as it did on main, whichever of
        # the two sources the caller's AGENT_HOME names.
        older = self.older_source()
        installed = self.source_install(older)
        self.assertIn("memory-scout.md", [path.name for path in installed])
        for path in installed:
            # destructive-ok: reason=simulate an older source install that lost its agent links; boundary=agent leaves the fixture's installer linked in its private runtime home
            path.unlink()
        self.write_conf("opencode", {"CFG_MAIN_SESSION_ONLY_MODELS": " ".join(self.shipped_models("opencode"))})
        for agent_home in (REPO_ROOT, older):
            with self.subTest(agent_home=str(agent_home)):
                check = self.opencode_preflight(agent_home=agent_home)
                self.assertEqual(check.returncode, 69, check.stdout + check.stderr)
                self.assertIn("reason=opencode-native-agents-missing", check.stdout)

    def test_the_check_runs_its_own_code_whatever_source_the_caller_names(self):
        # The checking code ships with the script (review R3 🔴3); the home's source is only its data. A caller
        # whose AGENT_HOME names main, whose runtime_activation predates the policy helper, still gets the
        # judgment and its reason, through the script or the installer's link into this source.
        installed = self.source_install(REPO_ROOT)
        for path in installed:
            # destructive-ok: reason=simulate a source install whose models.conf withholds every agent; boundary=agent leaves the fixture's installer linked in its private runtime home
            path.unlink()
        older = self.older_source()
        entry = self.home("opencode") / "hearting/adapters/opencode/bin/preflight.sh"
        self.assertTrue(entry.is_file())
        for script in (REPO_ROOT / "adapters/opencode/bin/preflight.sh", entry):
            with self.subTest(script=str(script)):
                self.write_conf("opencode", {"CFG_MAIN_SESSION_ONLY_MODELS": " ".join(self.shipped_models("opencode"))})
                check = self.opencode_preflight(agent_home=older, script=script)
                self.assertEqual(check.returncode, 0, check.stdout + check.stderr)
                self.assertIn("check=ok", check.stdout)
                self.write_conf("opencode")
                check = self.opencode_preflight(agent_home=older, script=script)
                self.assertEqual(check.returncode, 69, check.stdout + check.stderr)
                self.assertIn("reason=opencode-native-agents-missing", check.stdout)
                self.assertNotIn("Traceback", check.stderr)

    def nested_definition_only(self, source, leaf):
        # main's preflight also took agents/<stem>/<leaf> (review R3 🔴1): a live definition there alone passes.
        installed = self.source_install(source)
        home = self.home("opencode")
        kept = home / "agent" / leaf
        self.assertIn(kept, installed)
        nested = home / "agents" / kept.stem / leaf
        nested.parent.mkdir(parents=True)
        nested.symlink_to(kept.resolve())
        for path in installed:
            # destructive-ok: reason=leave only the nested definition of a source install; boundary=agent leaves the fixture's installer linked in its private runtime home
            path.unlink()
        self.assertTrue(nested.is_file())
        check = self.opencode_preflight()
        self.assertEqual(check.returncode, 0, check.stdout + check.stderr)

    def test_an_older_source_install_keeps_its_definition_in_the_per_agent_folder(self):
        self.nested_definition_only(self.older_source(), "memory-scout.md")

    def test_a_source_install_keeps_its_definition_in_the_per_agent_folder(self):
        self.nested_definition_only(REPO_ROOT, "light.md")

    # -- T3b: catalog entries removed from the selected config ---------------
    def test_catalog_entries_missing_from_the_selected_config_leave_no_definition(self):
        activation.activate("codex", "linked", str(REPO_ROOT))
        general = self.agent("codex", "general-purpose")
        self.assertTrue(general.is_file() and not general.is_symlink())
        self.write_conf("codex", {"CFG_NATIVE_AGENT_CATALOG": "deep:deep light:light"})
        report = activation.refresh("codex")
        self.assertEqual(self.installed_agents("codex"), ["deep.toml", "light.toml"])
        text = self.lines(report)
        for name in ("general-purpose", "balanced"):
            self.assertIn(f"native agent {name} not-in-selected-catalog", text)
        self.assertEqual(report["freshness"], "fresh", report)

    # -- T4: known defect 2 --------------------------------------------------
    def reinstall_withholding_deep(self, how):
        """Activate with deep rendered or shipped, then withhold the deep model on refresh."""
        if how == "rendered":
            edits, withheld = self.user_models("codex"), "fixture-user-deep"
        else:
            edits, withheld = {}, self.shipped_models("codex", ("CFG_TIER_DEEP_MODEL",))[0]
        self.write_conf("codex", edits)
        activation.activate("codex", "linked", str(REPO_ROOT))
        deep = self.agent("codex", "deep")
        self.assertTrue(deep.is_file() and not deep.is_symlink())  # Codex agents are files
        if how == "shipped-link":
            self.assertEqual(deep.read_bytes(), (REPO_ROOT / "adapters/codex/agents/deep.toml").read_bytes())
        others = {name: self.model_of(self.agent("codex", name)) for name in ("light", "balanced", "general-purpose")}
        self.assertNotEqual(others["light"], withheld)
        mine = self.agent("codex", "mine")
        mine.write_text('name = "mine"\n', encoding="utf-8")
        outside = self.root / "outside"
        outside.mkdir()
        theirs = self.agent("codex", "theirs")
        theirs.symlink_to(outside)
        self.write_conf("codex", {**edits, "CFG_MAIN_SESSION_ONLY_MODELS": withheld})
        report = activation.refresh("codex")
        self.assertFalse(deep.exists() or deep.is_symlink(), deep)
        self.assertIn("native agent deep withheld", self.lines(report))
        for name, model in others.items():  # another agent goes only where it runs the withheld model too
            self.assertEqual(self.agent("codex", name).exists(), model != withheld, name)
        self.assertEqual(mine.read_text(encoding="utf-8"), 'name = "mine"\n')
        self.assertTrue(theirs.is_symlink() and Path(os.readlink(theirs)) == outside)
        activation.deactivate("codex")
        self.assertEqual(self.installed_agents("codex"), ["mine.toml", "theirs.toml"])

    def test_reinstall_that_newly_withholds_a_rendered_agent_removes_it(self):
        self.reinstall_withholding_deep("rendered")

    def test_reinstall_that_newly_withholds_a_shipped_link_removes_it(self):
        self.reinstall_withholding_deep("shipped-link")

    def edited_render_scenario(self):
        self.write_conf("codex", self.user_models("codex"))
        activation.activate("codex", "linked", str(REPO_ROOT))
        deep = self.agent("codex", "deep")
        deep.write_text(deep.read_text(encoding="utf-8") + "# my edit\n", encoding="utf-8")
        return deep, deep.read_bytes()

    def test_a_user_edited_rendered_file_is_kept_and_reported_when_its_model_is_withheld(self):
        deep, edited = self.edited_render_scenario()
        self.write_conf("codex", {**self.user_models("codex"), "CFG_MAIN_SESSION_ONLY_MODELS": "fixture-user-deep"})
        report = activation.refresh("codex")
        self.assertEqual(deep.read_bytes(), edited)
        self.assertIn("deep.toml was edited after it was rendered", self.lines(report))
        self.assertEqual(self.model_of(self.agent("codex", "general-purpose")), "fixture-user-light")

    def test_a_user_edited_rendered_file_is_never_overwritten_by_the_shipped_render(self):
        deep, edited = self.edited_render_scenario()
        # The user config is back to the shipped one: Codex still gets a file (it refuses
        # a linked role file), now with the shipped bytes; the user's edit must survive.
        self.write_conf("codex")
        try:
            activation.refresh("codex")
        except activation.ActivationError as exc:
            self.assertIn("destination collision", str(exc))
        self.assertEqual(deep.read_bytes(), edited)
        self.assertFalse(deep.is_symlink())

    def test_refresh_preserves_a_user_edited_render_when_the_selected_model_changes(self):
        deep, edited = self.edited_render_scenario()
        self.write_conf("codex", {**self.user_models("codex"),
                                  "CFG_TIER_DEEP_MODEL": "fixture-user-deep-2"})
        report = activation.refresh("codex")
        self.assertEqual(deep.read_bytes(), edited)
        self.assertIn(str(deep), report["preserved"])

    # -- a definition this source no longer ships (memory-scout) -------------
    def test_reactivation_removes_a_retired_definition_only_on_its_exact_record(self):
        self.turn_opencode_deep_on()
        old_source = self.root / "older-release"
        (old_source / "harness-manifest.json").parent.mkdir(parents=True, exist_ok=True)
        (old_source / "harness-manifest.json").write_text("{}\n", encoding="utf-8")
        for runtime in ("claude", "codex", "opencode"):
            with self.subTest(runtime):
                activation.activate(runtime, "linked", str(REPO_ROOT))
                # What an older release's activation left: a link to its file (Claude,
                # OpenCode) or an activation-owned file (Codex), recorded as owned.
                # The user then edited one, pointed one at another file of the activated
                # source, and linked one more to an older release's file with no record.
                state = activation._load_json(activation._state_path(runtime))
                for name in ("memory-scout", "old-helper", "relinked", "handmade"):
                    left = self.agent(runtime, name)
                    self.assertFalse(left.exists() or left.is_symlink(), f"this source projects {name}")
                    shipped = old_source / "adapters" / runtime / "agents" / left.name
                    shipped.parent.mkdir(parents=True, exist_ok=True)
                    shipped.write_text(f"old {name}\n", encoding="utf-8")
                    if runtime == "codex" and name in ("memory-scout", "old-helper"):
                        left.write_text(f"old {name}\n", encoding="utf-8")
                        record = activation._entry(shipped, left, "agent", kind="render")
                        record["content_sha256"] = hashlib.sha256(left.read_bytes()).hexdigest()
                    else:
                        left.symlink_to(shipped)
                        record = activation._entry(shipped, left, "agent")
                    if name != "handmade":
                        state["owned_paths"].append(record)
                activation._atomic_json(activation._state_path(runtime), state)
                edited, relinked, handmade = (self.agent(runtime, name)
                                              for name in ("old-helper", "relinked", "handmade"))
                # destructive-ok: reason=replace the fixture's own planted leaves with the user's changes; boundary=two agent leaves this test created in its private runtime home
                for leaf in (edited, relinked):
                    leaf.unlink()
                edited.write_text("my own helper\n", encoding="utf-8")
                relinked.symlink_to(REPO_ROOT / "README.md")
                report = activation.refresh(runtime)
                scout = self.agent(runtime, "memory-scout")
                self.assertFalse(scout.exists() or scout.is_symlink(), scout)
                self.assertEqual(edited.read_text(encoding="utf-8"), "my own helper\n")
                self.assertEqual(Path(os.readlink(relinked)), REPO_ROOT / "README.md")
                self.assertTrue(handmade.is_symlink())
                self.assertEqual(sorted(report["preserved"]), sorted([str(edited), str(relinked)]))
                self.assertEqual(report["freshness"], "duplicate", report)
                self.assertIn(f"unmanaged-extra:agents/{handmade.name}", report["duplicate_sources"])
                self.assertIn(f"user-changed:agents/{relinked.name}", report["duplicate_sources"])
                status = activation.status(runtime)
                self.assertEqual((status["freshness"], status["preserved"]),
                                 ("duplicate", report["preserved"]))
                # destructive-ok: reason=the user removes the kept leaves before deactivating; boundary=three agent leaves this test created in its private runtime home
                for leaf in (edited, relinked, handmade):
                    leaf.unlink()
                self.assertEqual(activation.status(runtime)["freshness"], "fresh")
                self.assertEqual(sorted(self.installed_agents(runtime)),
                                 sorted(f"{name}{self.EXT[runtime]}" for name in self.CATALOG))
                activation.deactivate(runtime)

    def test_a_link_no_activation_recorded_stays_on_refresh_and_uninstall(self):
        # An older installer's links (review R2 🔴1, stale-leftovers review 🔴4):
        # refresh and uninstall both name them and leave them — installer-made
        # and user-made links to the same target cannot be told apart, so only
        # a recorded link whose readlink still matches its record is removed.
        # A recorded link the user pointed at another shipped file stays theirs.
        old_source = self.root / "older-release"
        old_source.mkdir()
        (old_source / "harness-manifest.json").write_text("{}\n", encoding="utf-8")
        for runtime in ("claude", "codex", "opencode"):
            with self.subTest(runtime):
                activation.activate(runtime, "linked", str(REPO_ROOT))
                bundle = activation.paths.harness_state_dir(runtime) / "bundles" / "older" / "source"
                links = {}
                for name, root in (("handmade", old_source), ("bundled", bundle), ("relinked", old_source)):
                    target = root / "adapters" / runtime / "agents" / f"{name}{self.EXT[runtime]}"
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_text(f"old {name}\n", encoding="utf-8")
                    (root / "harness-manifest.json").write_text("{}\n", encoding="utf-8")
                    links[name] = self.agent(runtime, name)
                    links[name].symlink_to(target)
                state = activation._load_json(activation._state_path(runtime))
                state["owned_paths"].append(activation._entry(
                    Path(os.readlink(links["relinked"])), links["relinked"], "agent"))
                activation._atomic_json(activation._state_path(runtime), state)
                # destructive-ok: reason=the user repoints the fixture's own recorded link; boundary=one agent leaf this test created in its private runtime home
                links["relinked"].unlink()
                links["relinked"].symlink_to(next((REPO_ROOT / "adapters" / runtime / "agents")
                                                  .rglob(f"light{self.EXT[runtime]}")))
                status = activation.status(runtime)
                self.assertEqual(status["freshness"], "duplicate")
                for name in ("handmade", "bundled"):
                    self.assertIn(f"unmanaged-extra:agents/{links[name].name}", status["duplicate_sources"])
                shaped = self.home(runtime) / "skills" / f"mine-{runtime}"
                shaped.symlink_to(f"/my-app/adapters/{runtime}/skills/gone")
                report = activation.refresh(runtime)
                self.assertTrue(all(link.is_symlink() and link.exists() for link in links.values()), links)
                self.assertTrue(shaped.is_symlink(), shaped)
                self.assertEqual(report["preserved"], [str(links["relinked"])])
                result = activation.deactivate(runtime)
                for name in ("handmade", "bundled"):
                    self.assertTrue(links[name].is_symlink(), links[name])
                    self.assertNotIn(str(links[name]), result["removed"])
                self.assertTrue(shaped.is_symlink(), shaped)
                self.assertNotIn(str(shaped), result["removed"])
                self.assertFalse(bundle.exists())
                self.assertEqual(result["preserved"], [str(links["relinked"])])
                self.assertTrue(links["relinked"].is_symlink() and links["relinked"].exists())
                # destructive-ok: reason=the user removes the kept links before the next runtime; boundary=the agent leaves this test created in its private runtime home
                links["relinked"].unlink()
                shaped.unlink()

    def test_stale_opencode_links_in_singular_trees_are_named_and_recorded_ones_removed(self):
        # An older installer's OpenCode links sit in the singular agent/ and
        # command/ trees the discovery patterns used to miss, so status read
        # fresh over them. They are named now; the recorded one is removed by
        # refresh even after its root is gone, unrecorded ones stay (named,
        # on refresh and uninstall alike), and the user's own link is never
        # touched.
        activation.activate("opencode", "linked", str(REPO_ROOT))
        home = self.home("opencode")
        old_source = self.root / "older-release"
        targets = {}
        for rel in ("adapters/opencode/agents/stale-one.md",
                    "adapters/opencode/commands/stale-cmd.md",
                    "adapters/opencode/agents/recorded-one.md"):
            target = old_source / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(f"old {target.name}\n", encoding="utf-8")
            targets[target.name] = target
        (old_source / "harness-manifest.json").write_text("{}\n", encoding="utf-8")

        def plant(relative, target):
            dest = home / relative
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.symlink_to(target)
            return dest

        stale_agent = plant("agent/stale-one.md", targets["stale-one.md"])
        stale_command = plant("command/stale-cmd.md", targets["stale-cmd.md"])
        recorded = plant("agent/recorded-one.md", targets["recorded-one.md"])
        mine_file = self.root / "mine.md"
        mine_file.write_text("mine\n", encoding="utf-8")
        mine = plant("agent/mine.md", mine_file)
        state = activation._load_json(activation._state_path("opencode"))
        state["owned_paths"].append(activation._entry(
            targets["recorded-one.md"], recorded, "agent"))
        activation._atomic_json(activation._state_path("opencode"), state)
        # destructive-ok: reason=make the old source tree this test created vanish so its links dangle; boundary=old_source inside this test's own temporary directory
        shutil.rmtree(old_source)

        status = activation.status("opencode")
        self.assertEqual(status["freshness"], "duplicate", status)
        self.assertIn("unmanaged-extra:agent/stale-one.md", status["duplicate_sources"])
        self.assertIn("unmanaged-extra:command/stale-cmd.md", status["duplicate_sources"])
        self.assertNotIn("unmanaged-extra:agent/mine.md", status["duplicate_sources"])
        self.assertIn("agent/stale-one.md", status["next_action"], status["next_action"])

        activation.refresh("opencode")
        self.assertFalse(recorded.exists() or recorded.is_symlink(), recorded)
        self.assertTrue(stale_agent.is_symlink(), stale_agent)
        self.assertTrue(stale_command.is_symlink(), stale_command)
        self.assertEqual(Path(os.readlink(mine)), mine_file)
        # destructive-ok: reason=the user removes the fixture's own planted leaves; boundary=three agent leaves this test created in its private runtime home
        for leaf in (stale_agent, stale_command, mine):
            leaf.unlink()
        activation.deactivate("opencode")

    def test_a_link_no_activation_recorded_alone_is_named(self):
        old_source = self.root / "older-release"
        target = old_source / "adapters/codex/agents/handmade.toml"
        target.parent.mkdir(parents=True)
        target.write_text('name = "handmade"\n', encoding="utf-8")
        (old_source / "harness-manifest.json").write_text("{}\n", encoding="utf-8")
        activation.activate("codex", "linked", str(REPO_ROOT))
        self.agent("codex", "handmade").symlink_to(target)
        status = activation.status("codex")
        self.assertEqual(status["freshness"], "duplicate")
        self.assertIn("agents/handmade.toml", status["next_action"])
        self.assertNotIn("runtime activate", status["next_action"])

    # -- T5 ------------------------------------------------------------------
    def test_deactivate_removes_rendered_files_and_keeps_user_files(self):
        for runtime in ("claude", "codex", "opencode"):
            with self.subTest(runtime):
                self.write_conf(runtime, self.user_models(runtime))
                activation.activate(runtime, "linked", str(REPO_ROOT))
                mine = self.home(runtime) / "agents" / "mine.txt"
                mine.write_text("mine", encoding="utf-8")
                activation.deactivate(runtime)
                self.assertEqual(self.installed_agents(runtime), ["mine.txt"])

    # -- T7 ------------------------------------------------------------------
    def test_a_changed_models_conf_reads_stale_until_refresh(self):
        self.write_conf("codex", self.user_models("codex"))
        activation.activate("codex", "linked", str(REPO_ROOT))
        self.assertEqual(activation.status("codex")["freshness"], "fresh")
        self.write_conf("codex", self.user_models("codex", deep="fixture-user-deep-2"))
        stale = activation.status("codex")
        self.assertEqual(stale["freshness"], "cache-stale")
        self.assertIn("harness runtime refresh", stale["next_action"])
        activation.refresh("codex")
        self.assertEqual(activation.status("codex")["freshness"], "fresh")
        self.assertEqual(self.model_of(self.agent("codex", "deep")), "fixture-user-deep-2")

    def test_a_source_without_the_renderer_keeps_the_shipped_links(self):
        source = self.root / "old-source"
        # An older release: adapters only, no utilities/native_agents.py.
        shutil.copytree(REPO_ROOT / "adapters", source / "adapters", symlinks=True)
        entries, lines = activation._native_agent_entries("codex", source, self.home("codex"))
        self.assertEqual(lines, [])
        self.assertEqual(sorted(Path(e["dest"]).name for e in entries),
                         sorted(p.name for p in (source / "adapters/codex/agents").glob("*.toml")))
        self.assertTrue(all(e["kind"] == "symlink" for e in entries))


_TEST_HOME = None
_TEST_ENVIRONMENT = None
_PREVIOUS_TEMP_DIR = None


def setUpModule():
    """Run the complete module against an isolated default runtime home.

    A few tests exercise public installer entry points without installing their
    own fixture environment. Module-level setup keeps those tests safe under
    both direct execution and unittest discovery.
    """
    global _TEST_HOME, _TEST_ENVIRONMENT, _PREVIOUS_TEMP_DIR
    # Every file here is in a folder removed at the end and no test reads what a power loss
    # leaves, so the 59,000 flushes to disk (56-78 s of 304-377 s) are skipped. The descriptor
    # is still checked.
    flush = mock.patch.object(os, "fsync", lambda descriptor: os.fstat(descriptor) and None)
    flush.start()
    unittest.addModuleCleanup(flush.stop)
    _TEST_HOME = tempfile.TemporaryDirectory(prefix="ra-")
    _TEST_ENVIRONMENT = fixture_env.patched_environment(
        Path(_TEST_HOME.name) / "f", REPO_ROOT
    )
    _TEST_ENVIRONMENT.__enter__()
    temporary_root = Path(os.environ["HEARTING_FIXTURE_ROOT"]) / "t"
    temporary_root.mkdir(parents=True, exist_ok=True)
    _PREVIOUS_TEMP_DIR = tempfile.tempdir
    tempfile.tempdir = str(temporary_root)


def tearDownModule():
    global _TEST_HOME, _TEST_ENVIRONMENT, _PREVIOUS_TEMP_DIR
    tempfile.tempdir = _PREVIOUS_TEMP_DIR
    _PREVIOUS_TEMP_DIR = None
    if _TEST_ENVIRONMENT is not None:
        _TEST_ENVIRONMENT.__exit__(None, None, None)
        _TEST_ENVIRONMENT = None
    if _TEST_HOME is not None:
        _TEST_HOME.cleanup()
        _TEST_HOME = None



class ExactLinkOwnershipTest(unittest.TestCase):
    def test_missing_activation_status_names_unrecorded_link(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp); (home / "skills").mkdir()
            dest = home / "skills" / "mine"
            dest.symlink_to("/arbitrary/user/target")
            with mock.patch.object(activation.paths, "runtime_home", return_value=home), \
                 mock.patch.object(activation, "duplicate_sources", return_value=[]):
                status = activation._status_missing("opencode", "global")
            self.assertIn("skills/mine", status["next_action"])
            self.assertIn("not removed automatically", status["next_action"])

    def test_unrecorded_desired_symlink_is_never_adopted(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp); (home / "skills").mkdir()
            dest = home / "skills" / "mine"
            dest.symlink_to("/my-app/adapters/opencode/skills/gone")
            wanted = [{"dest": str(dest), "source": str(home / "new"), "kind": "symlink"}]
            with mock.patch.object(activation.paths, "runtime_home", return_value=home):
                trusted, _ = activation._trusted_owned("opencode", {"owned_paths": []}, wanted, "global")
                self.assertNotIn(str(dest), trusted)
                with self.assertRaises(activation.ActivationError):
                    activation._safe_existing_dest(dest, "symlink", trusted, [], home / "new", strict_unrecorded=True)
                self.assertTrue(dest.is_symlink())


def _pathlib_sha_path(path, digest, label, stack=None, skip=None):
    """The digest's byte stream as it was first written, one `pathlib` call per question."""
    stack = set() if stack is None else stack
    try:
        resolved_key = str(path.resolve(strict=False))
    except RuntimeError:
        digest.update(b"C\0" + label.encode() + b"\0")
        return
    if resolved_key in stack:
        digest.update(b"C\0" + label.encode() + b"\0")
        return
    stack.add(resolved_key)
    if path.is_symlink():
        digest.update(b"L\0" + label.encode() + b"\0" + os.readlink(path).encode())
        try:
            target = path.resolve(strict=False)
        except RuntimeError:
            digest.update(b"C\0" + label.encode() + b"\0")
            stack.remove(resolved_key)
            return
        if target.exists():
            _pathlib_sha_path(target, digest, label + "@target", stack)
        stack.remove(resolved_key)
        return
    if path.is_file():
        digest.update(b"F\0" + label.encode() + b"\0")
        digest.update(path.read_bytes())
        stack.remove(resolved_key)
        return
    if path.is_dir():
        digest.update(b"D\0" + label.encode() + b"\0")
        for child in sorted(path.iterdir(), key=lambda item: item.name):
            if child.name in activation._IGNORE_NAMES or (skip is not None and skip(child)):
                continue
            _pathlib_sha_path(child, digest, f"{label}/{child.name}", stack, skip)
    stack.remove(resolved_key)


class SourceDigestWalkTest(unittest.TestCase):
    """The walk answers kinds and resolved paths from the listing; its bytes must not move."""

    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="digest-walk-")
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name).resolve()
        self.root = self.base / "tree"
        outside = self.base / "outside"
        for path, body in (("tree/a.py", "a\n"), ("tree/a-b", "dash\n"), ("tree/a/inner.txt", "inner\n"),
                           ("tree/.hidden", "hidden\n"), ("tree/.dir/.more", "more\n"),
                           ("tree/deep/er/est.txt", "deep\n"), ("tree/__pycache__/x.pyc", "ignored\n"),
                           ("tree/한글 이름.md", "가\n"), ("tree/big.bin", "x" * 200_000),
                           ("outside/shared/leaf", "leaf\n")):
            target = self.base / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(body, encoding="utf-8")
        (self.root / "empty").mkdir()
        os.mkfifo(self.root / "pipe")
        for name, destination in (("file-link", "a.py"), ("dir-link", "a"), ("broken-link", "nowhere"),
                                  ("self-link", "self-link"), ("loop-a", "loop-b"), ("loop-b", "loop-a"),
                                  ("deep/up-link", "../.."), ("deep/er/parent-link", ".."),
                                  ("out-link", str(outside / "shared")), ("twice", "out-link")):
            (self.root / name).symlink_to(destination)
        (outside / "shared" / "back").symlink_to(self.root / "a")
        (self.base / "alias").symlink_to(self.root)

    def expected(self, root, skip=None):
        digest = hashlib.sha256()
        if root.is_dir():
            for child in sorted(root.iterdir(), key=lambda item: item.name):
                if child.name in activation._IGNORE_NAMES or (skip is not None and skip(child)):
                    continue
                _pathlib_sha_path(child, digest, child.name, None, skip)
        elif root.exists() or root.is_symlink():
            _pathlib_sha_path(root, digest, root.name, None, skip)
        else:
            digest.update(b"M\0" + str(root).encode())
        return digest.hexdigest()

    def test_tree_digest_equals_the_pathlib_walk(self):
        # A plain tree, the same tree reached through a link, a folder with links only, one file,
        # a link itself and a missing folder.
        for root in (self.root, self.base / "alias", self.root / "deep", self.root / "a.py",
                     self.root / "broken-link", self.root / "dir-link", self.base / "absent"):
            with self.subTest(root=str(root)):
                self.assertEqual(activation._tree_digest(root), self.expected(root))

    def test_relative_root_and_skip_filter_equal_the_pathlib_walk(self):
        with chdir(self.base):
            self.assertEqual(activation._tree_digest(Path("tree")), self.expected(Path("tree")))
        seen, expected_seen = [], []

        def skip_hidden(into):
            def skip(path):
                into.append(str(path))
                return path.name.startswith(".")
            return skip

        self.assertEqual(activation._tree_digest(self.root, skip=skip_hidden(seen)),
                         self.expected(self.root, skip=skip_hidden(expected_seen)))
        self.assertEqual(seen, expected_seen)  # the filter is asked about the same paths

    def test_named_paths_equal_the_pathlib_walk(self):
        items = [self.root / "a", self.root / "file-link", self.root / "out-link", self.root / "gone"]
        digest = hashlib.sha256()
        for item in sorted(items, key=str):
            if item.exists() or item.is_symlink():
                _pathlib_sha_path(item, digest, item.name)
            else:
                digest.update(b"M\0" + str(item).encode())
        self.assertEqual(activation._digest_paths(items), digest.hexdigest())

    def test_plain_entries_are_not_resolved_one_by_one(self):
        plain = self.base / "plain"
        for number in range(50):
            path = plain / f"d{number % 5}" / f"f{number}"
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("x\n")
        real, asked = Path.resolve, []

        def resolve(path, *args, **kwargs):
            asked.append(str(path))
            return real(path, *args, **kwargs)

        with mock.patch.object(Path, "resolve", resolve):
            activation._tree_digest(plain)
        self.assertEqual(len(asked), 5, asked)  # the five top folders; their 50 files are not


if __name__ == "__main__":
    unittest.main(verbosity=2)
