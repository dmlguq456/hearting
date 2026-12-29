#!/usr/bin/env python3
"""In-place, validated edits of the user-owned dispatch allocation keys."""
from __future__ import annotations
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])

import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path.insert(0, str(HERE))
import dispatch_settings as settings
import fixture_env

USER = """# my notes stay
schema_version: 3
harnesses:
  enabled: [claude, codex, opencode]
profiles:
""" + "".join(f"""  {name}:
    primary: [codex, claude]
    relief: []
    last_resort: []
    promote_relief_below: 0
""" for name in ("deep", "balanced-deep", "balanced", "light", "mini")) + """allocation:
  strategy: balanced
  window: 30
  usage_gate_used_percent: 85   # keep this comment
  depth_affinity:
    worker: codex
  depth_affinity_weight: 0.85
  usage_headroom_exponent: 2
  # lower opencode
  harness_weights:
    opencode: 0.4
capabilities:
"""


class DispatchSettingsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="dispatch-settings-test-")
        self.addCleanup(self.tmp.cleanup)
        env = fixture_env.build_environment(Path(self.tmp.name), ROOT)
        env.pop("DISPATCH_DEFAULTS_CONFIG", None)
        fixture_env.prepare_environment(env)
        patch = mock.patch.dict(os.environ, env, clear=True)
        patch.start()
        self.addCleanup(patch.stop)
        self.path = Path(env["XDG_CONFIG_HOME"]) / "hearting" / "dispatch-defaults.yaml"

    def write(self, text=USER):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(text, encoding="utf-8")

    def test_one_key_changes_one_line_and_keeps_comments_with_a_backup(self):
        self.write()
        planned = settings.set_allocation({"usage_gate_used_percent": 80}, dry_run=True)
        self.assertEqual(planned["status"], "planned")
        self.assertEqual(self.path.read_text(), USER)
        changed = settings.set_allocation({"usage_gate_used_percent": 80})
        self.assertEqual(changed["status"], "changed")
        self.assertEqual(changed["changes"], ["usage_gate_used_percent: 85 -> 80"])
        after = self.path.read_text().splitlines()
        before = USER.splitlines()
        gate = next(index for index, line in enumerate(before) if "usage_gate_used_percent" in line)
        self.assertEqual([index for index, (a, b) in enumerate(zip(before, after)) if a != b], [gate])
        self.assertEqual(len(before), len(after))
        self.assertEqual(after[gate], "  usage_gate_used_percent: 80   # keep this comment")
        self.assertEqual(Path(changed["backup"]).read_text(), USER)
        self.assertEqual(settings.set_allocation({"usage_gate_used_percent": 80})["status"], "unchanged")

    def test_nested_keys_insert_update_and_remove(self):
        self.write()
        settings.set_allocation({"harness_weights.codex": 0.7, "harness_weights.opencode": 0.3,
                                 "depth_affinity.owner": "claude", "strategy": "capacity-aware"})
        text = self.path.read_text()
        self.assertIn("  harness_weights:\n    opencode: 0.3\n    codex: 0.7\n", text)
        self.assertIn("  depth_affinity:\n    worker: codex\n    owner: claude\n", text)
        self.assertIn("  strategy: capacity-aware\n", text)
        settings.set_allocation({"depth_affinity.owner": None, "depth_affinity.worker": None})
        self.assertNotIn("depth_affinity:", self.path.read_text())

    def test_a_kind_key_in_depth_affinity_survives_an_owner_or_worker_edit(self):
        # A kind name (`kind_harness_lean`) lives in the same block; the editor touches only its own lines.
        self.write(USER.replace("    worker: codex\n", "    worker: codex\n    debug: claude\n    supervise: none\n"))
        settings.set_allocation({"depth_affinity.owner": "claude"})
        self.assertIn("    worker: codex\n    debug: claude\n    supervise: none\n    owner: claude\n",
                      self.path.read_text())
        settings.set_allocation({"depth_affinity.owner": None, "depth_affinity.worker": None})
        self.assertIn("  depth_affinity:\n    debug: claude\n    supervise: none\n", self.path.read_text())

    def test_an_empty_flow_mapping_opens_as_a_block_for_a_nested_key(self):
        # A hand-cleared `depth_affinity: {}` reads as an empty mapping, so the
        # editor opens it as a block instead of refusing it as a scalar.
        cleared = USER.replace("  depth_affinity:\n    worker: codex\n", "  depth_affinity: {}   # cleared\n")
        self.write(cleared)
        self.assertEqual(settings.set_allocation({"depth_affinity.owner": None})["status"], "unchanged")
        self.assertEqual(self.path.read_text(), cleared)
        settings.set_allocation({"depth_affinity.worker": "claude"})
        self.assertIn("  depth_affinity: # cleared\n    worker: claude\n  depth_affinity_weight: 0.85\n",
                      self.path.read_text())
        self.write(USER.replace("  depth_affinity:\n    worker: codex\n", "  depth_affinity: {owner: claude}\n"))
        with self.assertRaises(settings.DispatchSettingsError):
            settings.set_allocation({"depth_affinity.worker": "claude"})

    def test_a_tab_inside_empty_braces_is_the_same_empty_mapping_as_for_the_parser(self):
        cleared = USER.replace("  depth_affinity:\n    worker: codex\n", "  depth_affinity: { \t}\n")
        self.assertEqual(settings._defaults_module().parse_yaml_subset(cleared)["allocation"]["depth_affinity"], {})
        self.write(cleared)
        settings.set_allocation({"depth_affinity.owner": "claude"})
        self.assertIn("  depth_affinity:\n    owner: claude\n", self.path.read_text())

    def test_a_block_missing_a_required_key_gets_the_existing_diagnostic(self):
        # `allocation: {}` is an empty mapping now; computing the old values
        # must not raise KeyError('strategy') before the editor's own check.
        empty = USER[:USER.index("allocation:\n")] + "allocation: {}\ncapabilities:\n"
        self.write(empty)
        with self.assertRaisesRegex(settings.DispatchSettingsError, "allocation must be a block mapping to be edited"):
            settings.set_allocation({"window": 40})
        self.assertEqual(self.path.read_text(), empty)
        # A scalar cell holding `{}` is named by the validator, not a TypeError.
        self.write(USER.replace("  strategy: balanced\n", "  strategy: {}\n"))
        with self.assertRaisesRegex(settings.DispatchSettingsUsageError, "allocation.strategy must be one of"):
            settings.set_allocation({"window": 40})

    def test_an_unhashable_schema_version_gets_the_validator_error_not_a_type_error(self):
        # The editor computes the previous applied values before the
        # validator; `schema_version: {}` must not TypeError there.
        for bad, shown in (("{}", "{}"), ("[]", "[]")):
            with self.subTest(schema_version=bad):
                text = USER.replace("schema_version: 3\n", f"schema_version: {bad}\n")
                self.write(text)
                with self.assertRaises(settings.DispatchSettingsUsageError) as caught:
                    settings.set_allocation({"window": 40})
                self.assertIn("schema_version must be an integer, got " + shown, str(caught.exception))
                self.assertEqual(self.path.read_text(), text)

    def test_a_scalar_owner_order_gets_the_validator_error_not_a_type_error(self):
        # Dispatch reads drop a wrong `owner_order`; the editor stays strict and
        # names it instead of failing on the previous values with TypeError.
        text = USER.replace("capabilities:\n", "  owner_order: 123\ncapabilities:\n")
        self.write(text)
        with self.assertRaisesRegex(settings.DispatchSettingsUsageError,
                                    "allocation.owner_order must be a list of distinct known harnesses"):
            settings.set_allocation({"window": 40})
        self.assertEqual(self.path.read_text(), text)

    def test_invalid_values_and_unknown_keys_leave_the_file_unchanged(self):
        self.write()
        for updates in ({"usage_gate_used_percent": 101}, {"harness_weights.codex": 0.0},
                        {"usage_headroom_exponent": 5}, {"strategy": "fastest"}):
            with self.assertRaises(settings.DispatchSettingsUsageError):
                settings.set_allocation(updates)
        with self.assertRaises(settings.DispatchSettingsUsageError):
            settings.set_allocation({"owner_order": "claude"})
        self.assertEqual(self.path.read_text(), USER)
        self.assertFalse(self.path.with_name(self.path.name + ".bak").exists())

    def test_missing_user_file_is_seeded_from_the_shipped_policy(self):
        result = settings.set_allocation({"window": 60})
        self.assertEqual((result["status"], result["source_reason"]), ("changed", "user-missing; shipped seed"))
        self.assertIsNone(result["backup"])
        self.assertIn("  window: 60\n", self.path.read_text())
        shipped = (ROOT / "profiles" / "dispatch-defaults.yaml").read_text()
        self.assertNotIn("  window: 60\n", shipped)

    def test_override_path_is_the_file_dispatch_reads(self):
        other = Path(self.tmp.name) / "other.yaml"
        other.write_text(USER, encoding="utf-8")
        with mock.patch.dict(os.environ, {"DISPATCH_DEFAULTS_CONFIG": str(other)}):
            settings.set_allocation({"window": 20})
        self.assertIn("  window: 20\n", other.read_text())
        self.assertFalse(self.path.exists())

    def test_steward_keys_change_their_lines_and_out_of_range_values_are_refused(self):
        text = USER.replace("schema_version: 3", "schema_version: 4") + (
            "steward:\n  child_permission_mode: bypass\n  check_interval_seconds: 3600   # hourly\n")
        self.write(text)
        result = settings.set_allocation({"check_interval_seconds": 1800, "max_supervisors_per_repo": 3},
                                         section="steward")
        self.assertEqual(result["status"], "changed")
        self.assertEqual(result["lines"][0], "steward: set check_interval_seconds: 3600 -> 1800; "
                                             "max_supervisors_per_repo: · -> 3")
        changed = self.path.read_text()
        self.assertIn("  check_interval_seconds: 1800   # hourly\n", changed)
        self.assertIn("  max_supervisors_per_repo: 3\n", changed)
        self.assertEqual(self.path.with_name(self.path.name + ".bak").read_text(), text)
        for updates in ({"check_interval_seconds": 599}, {"check_interval_seconds": 86401},
                        {"max_supervisors_per_repo": 0}, {"max_supervisors_per_repo": 9},
                        {"child_permission_mode": "inherit"}, {"window": 60}):
            with self.assertRaises(settings.DispatchSettingsUsageError):
                settings.set_allocation(updates, section="steward")
        self.assertEqual(self.path.read_text(), changed)

    def test_policy_section_rewrites_only_its_inside_and_reads_back_the_same(self):
        sys.path.insert(0, str(ROOT / "utilities"))
        import allocation_policy as policy_text
        section = "# 배분 방침 시작\n# 옛 문장이다.\n#\n# 배분 방침 끝\n"
        self.write(section + USER)
        result = settings.set_policy_text(["첫 문장이다.", "1. 둘째 문장이다.", "", "  셋째 문장이다.  "])
        self.assertEqual(result["status"], "changed")
        text = self.path.read_text()
        self.assertTrue(text.startswith("# 배분 방침 시작\n# 첫 문장이다.\n# 둘째 문장이다.\n"
                                        "# 셋째 문장이다.\n# 배분 방침 끝\n"))
        self.assertTrue(text.endswith(USER))          # every other line, comments included, untouched
        self.assertEqual(policy_text.sentences(text), ["첫 문장이다.", "둘째 문장이다.", "셋째 문장이다."])
        self.assertEqual(Path(result["backup"]).read_text(), section + USER)
        self.assertEqual(settings.set_policy_text(["첫 문장이다.", "둘째 문장이다.", "셋째 문장이다."])["status"],
                         "unchanged")

    def test_policy_section_is_made_at_the_head_and_removed_when_cleared(self):
        sys.path.insert(0, str(ROOT / "utilities"))
        import allocation_policy as policy_text
        self.write()
        settings.set_policy_text(["하나의 문장이다."])
        text = self.path.read_text()
        self.assertTrue(text.startswith("# 배분 방침 시작\n# 하나의 문장이다.\n# 배분 방침 끝\n# my notes stay\n"))
        self.assertEqual(policy_text.sentences(text), ["하나의 문장이다."])
        settings.set_policy_text([])
        self.assertEqual(self.path.read_text(), USER)
        self.assertIsNone(policy_text.sentences(self.path.read_text()))

    def test_policy_write_stops_when_the_file_changed_during_the_update(self):
        section = "# 배분 방침 시작\n# 옛 문장이다.\n# 배분 방침 끝\n"
        self.write(section + USER)
        successor = (section + USER).replace("  window: 30\n", "  window: 31\n")
        calls = []

        _validated = settings._validated

        def sneak(module, text):    # the second call is inside the lock, after that read
            calls.append(text)
            if len(calls) == 2:
                self.path.write_text(successor)
            return _validated(module, text)

        with mock.patch.object(settings, "_validated", side_effect=sneak):
            with self.assertRaisesRegex(settings.DispatchSettingsError, "changed during update"):
                settings.set_policy_text(["새 문장이다."])
        self.assertEqual(self.path.read_text(), successor)

    def test_policy_write_seeds_a_missing_user_file(self):
        result = settings.set_policy_text(["처음 문장이다."])
        self.assertEqual((result["status"], result["source_reason"]), ("changed", "user-missing; shipped seed"))
        text = self.path.read_text()
        self.assertTrue(text.startswith("# 배분 방침 시작\n# 처음 문장이다.\n# 배분 방침 끝\n"))

    def test_profile_bands_change_only_that_tiers_lines_and_read_back_the_same(self):
        text = USER.replace("    primary: [codex, claude]\n", "    primary: [codex, claude]   # peers\n")
        text = text.replace("    last_resort: []\n", "    last_resort: []   # none yet\n")
        self.write(text)
        planned = settings.set_allocation(
            {"light.primary": ["opencode", "claude"], "light.relief": ["codex"],
             "light.last_resort": [], "light.promote_relief_below": 20},
            section="profiles", dry_run=True)
        self.assertEqual(planned["status"], "planned")
        self.assertEqual(self.path.read_text(), text)
        changed = settings.set_allocation(
            {"light.primary": ["opencode", "claude"], "light.relief": ["codex"],
             "light.last_resort": [], "light.promote_relief_below": 20},
            section="profiles")
        self.assertEqual(changed["status"], "changed")
        self.assertEqual(Path(changed["backup"]).read_text(), text)
        after = self.path.read_text().splitlines()
        before = text.splitlines()
        self.assertEqual(len(before), len(after))
        light = before.index("  light:")
        # Only light's four lines move; every comment and every other tier stays put.
        self.assertEqual([i for i, (a, b) in enumerate(zip(before, after)) if a != b],
                         [light + 1, light + 2, light + 4])
        self.assertEqual(after[light + 1], "    primary: [opencode, claude] # peers")
        self.assertEqual(after[light + 2], "    relief: [codex]")
        self.assertEqual(after[light + 3], "    last_resort: []   # none yet")
        self.assertEqual(after[light + 4], "    promote_relief_below: 20")
        module = settings._defaults_module()
        config = module.parse_yaml_subset(self.path.read_text())
        self.assertEqual(module.query_profile_policy(config, "light"),
                         {"primary": ["opencode", "claude"], "relief": ["codex"],
                          "last_resort": [], "promote_relief_below": 20})
        self.assertEqual(module.query_profile_policy(config, "deep"),
                         {"primary": ["codex", "claude"], "relief": [],
                          "last_resort": [], "promote_relief_below": 0})
        self.assertEqual(settings.set_allocation(
            {"light.primary": ["opencode", "claude"], "light.relief": ["codex"],
             "light.last_resort": [], "light.promote_relief_below": 20},
            section="profiles")["status"], "unchanged")

    def test_profile_writes_refuse_values_the_validator_rejects(self):
        self.write()
        for updates in ({"light.primary": ["gemini"]}, {"light.promote_relief_below": 101},
                        {"light.promote_relief_below": -1}, {"top.primary": ["claude"]},
                        {"light.first": ["claude"]}, {"light.primary": "claude"}):
            with self.subTest(updates=updates), self.assertRaises(settings.DispatchSettingsUsageError):
                settings.set_allocation(updates, section="profiles")
        self.assertEqual(self.path.read_text(), USER)
        self.assertFalse(self.path.with_name(self.path.name + ".bak").exists())

    def test_a_missing_balanced_block_is_written_whole(self):
        # `balanced` may be absent (it derives from light at read time); writing the
        # tier makes the block the panel read, at the end of the profiles section.
        block = ("  balanced:\n    primary: [codex, claude]\n    relief: []\n"
                 "    last_resort: []\n    promote_relief_below: 0\n")
        text = USER.replace(block, "")
        self.write(text)
        module = settings._defaults_module()
        derived = module.query_profile_policy(module.parse_yaml_subset(text), "balanced")
        settings.set_allocation(
            {"balanced.primary": ["opencode"], "balanced.relief": derived["primary"],
             "balanced.last_resort": [], "balanced.promote_relief_below": 15},
            section="profiles")
        written = self.path.read_text()
        self.assertIn("  balanced:\n    primary: [opencode]\n    relief: [codex, claude]\n"
                      "    last_resort: []\n    promote_relief_below: 15\nallocation:\n", written)
        self.assertEqual(module.query_profile_policy(module.parse_yaml_subset(written), "balanced"),
                         {"primary": ["opencode"], "relief": ["codex", "claude"],
                          "last_resort": [], "promote_relief_below": 15})
        self.assertEqual(module.query_profile_policy(module.parse_yaml_subset(written), "light"),
                         derived)

    def test_profile_write_stops_when_the_file_changed_during_the_update(self):
        self.write()
        successor = USER.replace("  window: 30\n", "  window: 31\n")
        calls = []
        _validated = settings._validated

        def sneak(module, text):    # the second call is inside the lock, after that read
            calls.append(text)
            if len(calls) == 2:
                self.path.write_text(successor)
            return _validated(module, text)

        with mock.patch.object(settings, "_validated", side_effect=sneak):
            with self.assertRaisesRegex(settings.DispatchSettingsError, "changed during update"):
                settings.set_allocation({"light.promote_relief_below": 10}, section="profiles")
        self.assertEqual(self.path.read_text(), successor)

    def test_steward_write_failure_leaves_the_file(self):
        text = USER.replace("schema_version: 3", "schema_version: 4") + (
            "steward:\n  child_permission_mode: bypass\n")
        self.write(text)
        self.path.parent.chmod(0o500)
        self.addCleanup(self.path.parent.chmod, 0o700)
        with self.assertRaises(Exception):
            settings.set_allocation({"max_supervisors_per_repo": 1}, section="steward")
        self.assertEqual(self.path.read_text(), text)


if __name__ == "__main__":
    unittest.main()
