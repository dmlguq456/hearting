#!/usr/bin/env python3
"""Code's `debug` and `audit` modes are folded into `dev` (2026-12-02).

An old command that names one is sealed as `dev`, never refused. A route sealed with one before
the fold is read as it was sealed: it verifies, its cycle finalizes, its worker passes the launch
check and it closes, its bytes untouched. The kind list names one mode, and the start receipt names
a kind only for the cause unit (design `DESIGN-ROUTING-REMAINDER-1202.md` §7).

Real compose, real registry, real close.
"""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
import importlib.util
import json
import subprocess
import unittest
from pathlib import Path
from types import SimpleNamespace

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent / "tools"))


def _load(name, filename):
    spec = importlib.util.spec_from_file_location(name, HERE / filename)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


F = _load("framed_route_for_fold", "framed_route.test.py")
T, R = F.T, F.R
OWNER = _load("dispatch_owner_for_fold", "dispatch-owner.py")
import capability_topology as CT  # noqa: E402
import dispatch_mode_contract as MODES  # noqa: E402
import dispatch_terminal_commit as TERMINAL  # noqa: E402

SHIPPED_AFFINITY = "  depth_affinity:\n    owner: claude\n    worker: codex\n  depth_affinity_weight: 0.85\n"
EMPTY_CELLS = "  depth_affinity: {}\n"   # both cells left to the kind lean


class FoldedModeTest(F.FramedBase):
    def setUp(self):
        super().setUp()
        text = (R.ROOT / "profiles" / "dispatch-defaults.yaml").read_text(encoding="utf-8")
        self.assertIn(SHIPPED_AFFINITY, text)
        path = self.root / "dispatch-defaults.yaml"
        path.write_text(text.replace(SHIPPED_AFFINITY, EMPTY_CELLS), encoding="utf-8")
        os.environ["DISPATCH_DEFAULTS_CONFIG"] = str(path)

    def compose(self, **kw):
        arguments = dict(capability="autopilot-code", capability_mode="dev", shape="solo", graph=None,
                         slug="fold-fixture", cwd=R.ROOT, artifact_root=self.root, spec_read="fixture",
                         campaign_key="fold-key", registered_headless_evidence=T.registered_headless())
        arguments.update(kw)
        route = R.compose_route(**arguments)
        R.verify_route(json.loads(json.dumps(route)), R.ROOT)
        return route

    def test_an_old_mode_is_sealed_as_dev_without_a_refusal(self):
        dev = self.compose()
        self.assertEqual((dev["capability_mode"], dev["owner_model_profile"]), ("dev", "balanced"))
        for old in ("debug", "audit"):
            with self.subTest(mode=old):
                route = self.compose(capability_mode=old)
                self.assertEqual(route["capability_mode"], "dev")
                for key in ("owner_model_profile", "capability_registry_digest", "field", "dispatch_allocation"):
                    self.assertEqual(route[key], dev[key], key)
                self.assertEqual([n["id"] for n in route["nodes"]], [n["id"] for n in dev["nodes"]])
                # the default slug starts with the field, as a `dev` route's does
                named = SimpleNamespace(field=None, unit=None, capability="autopilot-code", capability_mode=old)
                self.assertEqual(R._compose_slug_field(named, "solo"), "code")

    def test_an_old_route_sealed_with_a_mode_verifies_finalizes_launches_and_closes(self):
        for old in ("debug", "audit"):
            with self.subTest(mode=old):
                route = self.compose(slug=f"sealed-{old}")
                route["capability_mode"] = old          # the record as it was sealed before the fold
                route["route_hash"] = R.route_hash(route)
                route["route_id"] = R.ROUTE_IDENTITY.route_id_from_hash(route["route_hash"])
                verified = R.verify_route(json.loads(json.dumps(route)), R.ROOT)
                self.assertEqual(verified["capability_mode"], old)   # read, never rewritten
                self.assertTrue(TERMINAL.producer_lifecycle_applies(route))
                MODES.validate_manifest_mode_axes(R.ROOT, "autopilot-code", old, None)
                MODES.validate_capability_mode("autopilot-code", old, "capability_modes=dev\n")
                path = Path(F.L.admit_runtime_route(self.root, route).route_file)
                sealed = path.read_bytes()
                closure, written = R.close_route(R.verify_route(json.loads(sealed), allow_stale_registry=True), path,
                                                 summary="closed as sealed")
                self.assertTrue(written)
                self.assertEqual(closure["route_id"], route["route_id"])
                self.assertEqual(path.read_bytes(), sealed)

    def test_a_mode_that_was_never_code_is_still_refused(self):
        with self.assertRaisesRegex(ValueError, r"compose-mode-unknown:fix \(modes: dev\)"):
            self.compose(capability_mode="fix")
        with self.assertRaises(MODES.DispatchModeContractError):
            MODES.validate_capability_mode("autopilot-code", "fix", "capability_modes=dev\n")

    def test_the_start_receipt_names_a_kind_only_for_the_cause_unit(self):
        code = self.compose(capability_mode="debug")["dispatch_allocation"]
        cause = self.compose(capability=None, capability_mode=None, shape=None,
                             unit="qa/root-cause")["dispatch_allocation"]
        receipt = lambda allocation: OWNER._audit("ok", "codex", "configured-balanced", ["claude", "codex"], None,
                                                  {"claude": "ok", "codex": "ok"}, allocation=allocation)
        self.assertIn("kind_lean=none", receipt(code))
        self.assertIn("kind_lean=debug owner:codex worker:codex", receipt(cause))


class KindListTest(unittest.TestCase):
    def test_the_code_kind_lists_one_mode(self):
        shown = subprocess.run([sys.executable, str(HERE / "capability-route.py"), "stages", "--capability",
                                "autopilot-code"], text=True, capture_output=True, check=False)
        self.assertEqual(shown.returncode, 0, shown.stderr)
        first = shown.stdout.splitlines()[0]
        self.assertTrue(first.startswith("capability=autopilot-code field=code modes=dev topology=staged"), first)
        self.assertEqual(CT.resolve_recipe(CT.load_registry(), "autopilot-code", "debug")["modes"], ["dev"])


if __name__ == "__main__":
    unittest.main()
