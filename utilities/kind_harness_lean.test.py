#!/usr/bin/env python3
"""The kind lean (core/OPERATIONS.md §5.10): a debug unit leans to Codex, a team route's owner
to Claude. Compose seals it as `dispatch_allocation.kind_lean`, only in a `depth_affinity` cell
the user left empty; the selector reads it only there. Code's folded `debug` mode is no kind.

Real compose, real registry, the real selector and the real receipts.
"""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
import copy
import importlib.util
import json
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent / "tools"))


def _load(name, filename):
    spec = importlib.util.spec_from_file_location(name, HERE / filename)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


F = _load("framed_route_for_kind", "framed_route.test.py")
T, R = F.T, F.R
CAPACITY = _load("harness_capacity_for_kind", "harness-capacity.py")
OWNER = _load("dispatch_owner_for_kind", "dispatch-owner.py")
import capability_topology as CT  # noqa: E402
import dispatch_allocation as DA  # noqa: E402
import dispatch_allocation_receipt as RECEIPT  # noqa: E402

SHIPPED_AFFINITY = "  depth_affinity:\n    owner: claude\n    worker: codex\n  depth_affinity_weight: 0.85\n"
DEBUG = {"kind": "debug", "owner": "codex", "worker": "codex"}
EMPTY_CELLS = "  depth_affinity: {}\n"   # the user's own config: both cells empty (the shipped file fills them)


class KindTableTest(unittest.TestCase):
    def registry(self):
        return copy.deepcopy(CT.load_registry())

    def test_the_shipped_table_and_its_check(self):
        table = self.registry()["kind_harness_lean"]
        self.assertEqual(table["weight"], 0.85)
        self.assertEqual(table["kinds"]["debug"], {"lean": "codex", "units": ["qa/ml-debug", "qa/root-cause"]})
        self.assertEqual(table["kinds"]["supervise"], {"lean": "claude", "owner_of": "team"})
        cases = (
            ("table missing", lambda t: t.pop("kind_harness_lean")),
            ("unknown harness", lambda t: t["kind_harness_lean"]["kinds"]["debug"].update(lean="gemini")),
            ("a mode cell", lambda t: t["kind_harness_lean"]["kinds"]["debug"].update(modes=["autopilot-code:dev"])),
            ("unknown unit", lambda t: t["kind_harness_lean"]["kinds"]["debug"].update(units=["qa/nope"])),
            ("a kind named like a cell", lambda t: t["kind_harness_lean"]["kinds"].update(owner={"lean": "codex"})),
            ("neutral weight", lambda t: t["kind_harness_lean"].update(weight=0.5)),
        )
        for label, mutate in cases:
            registry = self.registry()
            mutate(registry)
            with self.subTest(label), self.assertRaisesRegex(CT.TopologyError, "kind_harness_lean"):
                CT.validate_registry(registry)

    def test_editing_the_table_does_not_make_a_sealed_route_stale(self):
        registry = self.registry()
        before = CT.capability_registry_digest(registry, "autopilot-code")
        registry["kind_harness_lean"]["weight"] = 0.9
        self.assertEqual(CT.capability_registry_digest(registry, "autopilot-code"), before)

    def test_the_root_cause_unit_is_a_read_only_catalog_unit(self):
        self.assertIn("qa/root-cause", CT.unit_names())
        head = CT._unit_frontmatter("qa/root-cause")
        self.assertEqual((head["worker_type"], head["role"]), ("review", "deep reviewer"))
        text = (HERE.parent / "roles/units/qa/root-cause.md").read_text(encoding="utf-8")
        self.assertIn("read_only: true", text.split("\n---\n", 1)[0])
        self.assertIn("never apply it", text)


class KindComposeTest(F.FramedBase):
    def config(self, block=None):
        text = (R.ROOT / "profiles" / "dispatch-defaults.yaml").read_text(encoding="utf-8")
        self.assertIn(SHIPPED_AFFINITY, text)
        path = self.root / "dispatch-defaults.yaml"
        path.write_text(text if block is None else text.replace(SHIPPED_AFFINITY, block), encoding="utf-8")
        os.environ["DISPATCH_DEFAULTS_CONFIG"] = str(path)

    def compose(self, **kw):
        arguments = dict(capability="autopilot-code", capability_mode="dev", shape="solo", graph=None,
                         slug="kind-fixture", cwd=R.ROOT, artifact_root=self.root, spec_read="fixture",
                         campaign_key="kind-key", registered_headless_evidence=T.registered_headless())
        arguments.update(kw)
        route = R.compose_route(**arguments)
        R.verify_route(json.loads(json.dumps(route)), R.ROOT)
        return route

    def team(self, mode):
        return self.compose(capability_mode=mode, shape="staged", registered_headless_evidence=None,
                            dispatch_evidence={"tuples": [T.nested("claude", "claude"), T.nested("claude", "codex")]})

    def unit(self, unit):
        return self.compose(capability=None, capability_mode=None, shape=None, unit=unit)

    def test_a_code_route_seals_no_lean_even_from_the_old_debug_mode(self):
        self.config(EMPTY_CELLS)
        old = self.compose(capability_mode="debug")
        self.assertEqual(old["capability_mode"], "dev")
        self.assertNotIn("kind_lean", old["dispatch_allocation"])
        self.config()
        dev = self.compose()["dispatch_allocation"]
        self.assertNotIn("kind_lean", dev)
        # the dev route's allocation is exactly what the config gives (bytes as before the key existed)
        cfg = R.DEFAULTS.load_validated(R.DEFAULTS.default_config_path(), R.DEFAULTS.default_topology_path())[0]
        self.assertEqual({k: v for k, v in dev.items() if k != "field_weights"},
                         DA.with_light_history(R.DEFAULTS.query_allocation(cfg)))

    def test_a_debug_unit_leans_and_a_lookup_unit_does_not(self):
        self.config(EMPTY_CELLS)
        self.assertEqual(self.unit("qa/root-cause")["dispatch_allocation"]["kind_lean"], DEBUG)
        self.assertEqual(self.unit("qa/ml-debug")["dispatch_allocation"]["kind_lean"], DEBUG)
        self.assertNotIn("kind_lean", self.unit("general/explore")["dispatch_allocation"])

    def test_a_team_route_owner_leans_to_claude_and_an_old_team_debug_route_is_the_same(self):
        self.config(EMPTY_CELLS)
        for mode in ("dev", "debug"):
            self.assertEqual(self.team(mode)["dispatch_allocation"]["kind_lean"],
                             {"kind": "supervise", "owner": "claude"}, mode)

    def test_a_route_with_frame_legs_leans_its_workers_only(self):
        # frame legs read the owner cell: the frame pair stays neutral
        self.config(EMPTY_CELLS)
        nodes = [{"id": leg, "worker_type": "frame", "dispatch_depth": 1, "launch_authority": "depth-0",
                  "model_profile": "top"} for leg in ("frame", "frame-alternative")]
        _digest, allocation, _policy = R._seal_dispatch_defaults(
            nodes, "autopilot-code", kinds=["debug", "supervise"],
            kind_table=CT.load_registry()["kind_harness_lean"])
        self.assertEqual(allocation["kind_lean"], {"kind": "debug", "worker": "codex"})

    def test_the_frame_route_of_its_own_seals_no_lean(self):
        # A frame runs in its own `framed` route (compose's default), which is no kind of work.
        self.config(EMPTY_CELLS)
        frame = F.FramedBase.compose(self)
        self.assertEqual(frame["capability"], "route-frame")
        self.assertNotIn("kind_lean", frame["dispatch_allocation"])

    def test_the_user_changes_or_drops_a_kind_and_the_sealed_affinity_keeps_two_cells(self):
        self.config("  depth_affinity:\n    debug: none\n")
        allocation = self.unit("qa/root-cause")["dispatch_allocation"]
        self.assertNotIn("kind_lean", allocation)
        self.assertEqual(allocation["depth_affinity"], {})
        self.config("  depth_affinity:\n    worker: codex\n    debug: claude\n    supervise: none\n")
        allocation = self.unit("qa/root-cause")["dispatch_allocation"]
        self.assertEqual(allocation["kind_lean"], {"kind": "debug", "owner": "claude"})   # worker is the user's
        self.assertEqual(allocation["depth_affinity"], {"worker": "codex"})

    def test_the_table_weight_is_sealed_only_when_the_user_wrote_none(self):
        self.config(EMPTY_CELLS)
        self.assertEqual(self.unit("qa/root-cause")["dispatch_allocation"]["depth_affinity_weight"], 0.85)
        self.assertEqual(self.compose()["dispatch_allocation"]["depth_affinity_weight"], 0.5)
        self.config("  depth_affinity: {}\n  depth_affinity_weight: 0.6\n")
        self.assertEqual(self.unit("qa/root-cause")["dispatch_allocation"]["depth_affinity_weight"], 0.6)

    def test_cells_the_user_wrote_get_neither_the_lean_nor_its_weight(self):
        # #2125 review 1: a weightless `{owner: claude, worker: claude}` must not turn into a 0.85 lean the other way
        self.config("  depth_affinity:\n    owner: claude\n    worker: claude\n")
        allocation = self.unit("qa/root-cause")["dispatch_allocation"]
        self.assertNotIn("kind_lean", allocation)
        self.assertEqual(allocation["depth_affinity_weight"], 0.5)
        self.config()   # the shipped file fills both cells: nothing to lean, so the receipt names no kind
        self.assertNotIn("kind_lean", self.unit("qa/root-cause")["dispatch_allocation"])

    def test_a_disabled_lean_harness_writes_no_cell(self):
        self.config(EMPTY_CELLS)
        self.assertEqual(self.unit("qa/root-cause")["dispatch_allocation"]["kind_lean"], DEBUG)
        path = Path(os.environ["DISPATCH_DEFAULTS_CONFIG"])
        text = path.read_text(encoding="utf-8")
        self.assertIn("  enabled: [claude, codex, opencode]", text)
        path.write_text(text.replace("  enabled: [claude, codex, opencode]", "  enabled: [claude, opencode]"),
                        encoding="utf-8")
        self.assertNotIn("kind_lean", self.unit("qa/root-cause")["dispatch_allocation"])

    def test_verify_accepts_the_key_and_refuses_a_wrong_cell_or_value(self):
        self.config(EMPTY_CELLS)
        route = self.unit("qa/root-cause")
        for value in ({}, {"kind": "debug"}, {"kind": "", "owner": "codex"}, {"kind": "debug", "frame": "codex"},
                      {"kind": "debug", "owner": "gemini"}, {"kind": "debug", "owner": ["codex"]}, "codex"):
            bad = json.loads(json.dumps(route))
            bad["dispatch_allocation"]["kind_lean"] = value
            bad["route_hash"] = R.route_hash(bad)
            bad["route_id"] = "rt-" + bad["route_hash"].split(":", 1)[1][:16]
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "invalid dispatch_allocation kind lean"):
                R.verify_route(bad, R.ROOT)


class KindSelectionTest(unittest.TestCase):
    BASE = {"strategy": "balanced", "window": 30, "usage_gate_used_percent": 85, "depth_affinity": {},
            "depth_affinity_weight": 0.85, "usage_headroom_exponent": 2, "harness_order": ["claude", "codex"],
            "split_light_history": True, "kind_lean": DEBUG}

    def first(self, allocation, depth, scores, profile="deep"):
        applied = DA.allocation_for_profile(allocation, profile)
        policy = {"primary": ["claude", "codex"], "relief": [], "last_resort": [], "promote_relief_below": 0}
        return CAPACITY.select(policy, {"claude": "ok", "codex": "ok"}, {"claude": 0, "codex": 0},
                               applied["harness_order"], scores, strategy=applied["strategy"],
                               usage_gate_used_percent=applied["usage_gate_used_percent"],
                               preferred=CAPACITY.preferred_for_depth(applied, depth),
                               affinity_weight=applied["depth_affinity_weight"],
                               headroom_exponent=applied["usage_headroom_exponent"],
                               harness_weights=DA.effective_harness_weights(applied))[0]

    def test_codex_first_on_the_owner_and_stage_paths_until_it_passes_the_gate(self):
        both = {"claude": 60.0, "codex": 60.0}
        self.assertEqual([self.first(self.BASE, depth, both) for depth in (1, 2)], ["codex", "codex"])
        gated = {"claude": 60.0, "codex": 10.0}
        self.assertEqual([self.first(self.BASE, depth, gated) for depth in (1, 2)], ["claude", "claude"])
        # without the key the same allocation does not prefer codex on the owner path
        self.assertEqual(self.first({k: v for k, v in self.BASE.items() if k != "kind_lean"}, 1, both), "claude")

    def test_the_users_own_cell_wins_that_cell(self):
        allocation = {**self.BASE, "depth_affinity": {"owner": "claude"}}
        self.assertEqual(CAPACITY.preferred_for_depth(allocation, 1), "claude")
        self.assertEqual(CAPACITY.preferred_for_depth(allocation, 2), "codex")
        self.assertEqual(self.first(allocation, 1, {"claude": 60.0, "codex": 60.0}), "claude")

    def test_the_light_band_does_not_read_it(self):
        applied = DA.allocation_for_profile(self.BASE, "light")
        self.assertNotIn("kind_lean", applied)
        self.assertIsNone(CAPACITY.preferred_for_depth(applied, 2))
        self.assertEqual(DA.inert_allocation_keys(self.BASE), {})


class KindReceiptTest(unittest.TestCase):
    ALLOCATION = {**KindSelectionTest.BASE, "kind_lean": {"kind": "debug+supervise", "owner": "claude",
                                                           "worker": "codex"}}

    def test_the_owner_start_receipt_names_the_kind(self):
        lines = OWNER._audit("ok", "claude", "configured-balanced", ["claude", "codex"], None,
                             {"claude": "ok", "codex": "ok"}, allocation=self.ALLOCATION)
        self.assertIn("kind_lean=debug+supervise owner:claude worker:codex", lines)
        bare = {k: v for k, v in self.ALLOCATION.items() if k != "kind_lean"}
        self.assertIn("kind_lean=none", OWNER._audit("ok", "claude", "configured-balanced", ["claude"], None,
                                                     {"claude": "ok"}, allocation=bare))

    def test_the_stage_receipt_row_and_line_carry_the_kind(self):
        fields = RECEIPT._policy_fields(self.ALLOCATION)
        self.assertEqual(fields["kind_lean"], self.ALLOCATION["kind_lean"])
        self.assertNotIn("kind_lean", RECEIPT._policy_fields({**self.ALLOCATION, "kind_lean": None}))
        row = {"ts": 0, "writer": "stage-dispatch-fallback.py", "child_harness": "codex", "dispatch_depth": 2,
               **fields}
        self.assertIn(" kind=debug+supervise lean=owner:claude|worker:codex", RECEIPT.format_row(row))
        self.assertNotIn(" kind=", RECEIPT.format_row({k: v for k, v in row.items() if k != "kind_lean"}))


if __name__ == "__main__":
    unittest.main()
