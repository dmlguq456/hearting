#!/usr/bin/env python3
"""The compose card's shared-spec line names the shared folder once (12-01, backlog "steward
context cost": about twenty full PRD paths, 3,400 characters, rode every compose card).

Real compose. Every listed path can still be read back from the folded line exactly; the route
record keeps the full list; every other card line, the `[경로]` header first, stays byte-identical.
"""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
import importlib.util
import re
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


F = _load("framed_route_for_spec_notice", "framed_route.test.py")
T, R = F.T, F.R
import capability_route_compose as COMPOSE  # noqa: E402

REVISIONS = "/srv/reports/shared/spec/ref_" + "4" * 32 + "/revisions"
PATHS = sorted([f"{REVISIONS}/rrev_{'1' * 32}/artifact-path-contract/prd.md",
                f"{REVISIONS}/rrev_{'2' * 32}/routing/prd.md",
                *(f"{REVISIONS}/rrev_{'8' * 32}/{name}/prd.md"
                  for name in ("browser-acceptance", "dispatch-profiles", "session-tidy")),
                f"{REVISIONS}/rrev_{'9' * 32}/prd.md"])


def expand(line: str) -> set:
    """Read the folded line back into paths: `<folder>/ + a/{b,c}/f · d/f`."""
    folder, rest = line.split(": ", 1)[1].split("/ + ", 1)
    paths = set()
    for item in rest.split(" · "):
        braced = re.fullmatch(r"(.*?)\{([^}]*)\}(.*)", item)
        names = braced.group(2).split(",") if braced else [""]
        head, tail = (braced.group(1), braced.group(3)) if braced else (item, "")
        paths.update(f"{folder}/{head}{name}{tail}" for name in names)
    return paths


class SharedSpecFoldTest(unittest.TestCase):
    def test_each_path_reads_back_exactly_and_the_line_is_a_quarter_as_long(self):
        listed = ",".join(PATHS)
        folded = COMPOSE._fold_spec_paths(listed)
        self.assertNotIn("\n", folded)
        self.assertEqual(expand("x: " + folded), set(PATHS))
        self.assertLess(len(folded), len(listed) / 2)

    def test_paths_with_no_shared_folder_stay_as_they_were(self):
        for listed in ("", PATHS[0], "/a/prd.md,/b/prd.md", f"{REVISIONS}/prd.md,{REVISIONS}/x/prd.md"):
            with self.subTest(listed=listed):
                self.assertEqual(COMPOSE._fold_spec_paths(listed), listed)


class SharedSpecCardTest(F.FramedBase):
    def card(self, route, source):
        evidence = {**(route.get("tracked_gate_evidence") or {}),
                    "spec_read": {"satisfied": True, "source": source}}
        return R.compose_card({**route, "tracked_gate_evidence": evidence},
                              include_decisions=False).splitlines()

    def test_only_the_spec_line_is_shorter_and_every_other_line_stays(self):
        route = self.compose(capability="autopilot-code", shape="solo", slug="spec-notice-fixture",
                             registered_headless_evidence=T.registered_headless(),
                             work_request={"text": "Rename the helper in utilities/x.py", "owner_harness": None})
        full = COMPOSE.SPEC_READ_SHARED_PREFIX + ",".join(PATHS)
        shared = self.card(route, full)
        plain = self.card(route, "compose-auto: no spec/prd.md under cwd or artifact root")
        added = [line for line in shared if line not in plain]
        self.assertEqual(len(added), 1, added)
        self.assertEqual([line for line in shared if line not in added], plain)
        self.assertRegex(shared[0], r"^\[(경로|Route)\] .*route " + re.escape(route["route_id"]))
        self.assertEqual(expand(added[0]), set(PATHS))
        self.assertLess(len(added[0]), len(",".join(PATHS)) / 2)


if __name__ == "__main__":
    unittest.main()
