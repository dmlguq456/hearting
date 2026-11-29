"""The first call of Fleet's route display reads a grown team as `team` through every way the module is loaded.

`route_visibility` is read as a package (`fleet.route_visibility`), by file path, and by Explorer (`tools.fleet`). Each runs in a
fresh process (so the call is the first one) with the search path in the order a checkout has it: `tools/fleet` (holding the
executable `fleet.py`) before `tools` before the root. The display must not change `sys.path` and must not load `palette` under a second name.
"""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../../run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
import json
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
RECORD = {"route_id": "rt-first", "capability": "autopilot-research", "execution_topology": "map-reduce",
          "selection": {"shape": "solo"}, "nodes": [{"id": "retrieval", "completion_gate": "g"}]}
TAIL = '''
record = json.loads(sys.argv[1])
before = list(sys.path)
%s
print(json.dumps({"summary": summary, "path_changed": sys.path != before,
                  "palettes": sorted(n for n in sys.modules if n.endswith("palette"))}))
'''
PACKAGE = "import json, sys\nimport fleet.route_visibility as rv\n" + TAIL % \
    "summary = rv.summary_text(rv.describe(record))"
FILE = "import json, sys, importlib.util\nspec = importlib.util.spec_from_file_location('rv_by_file', sys.argv[2])\nrv = importlib.util.module_from_spec(spec)\nspec.loader.exec_module(rv)\n" + TAIL % \
    "summary = rv.summary_text(rv.describe(record))"
EXPLORER = "import json, sys\nfrom tools.fleet.explorer import live\n" + TAIL % \
    "visibility, _closed = live._route_visibility_of(record, {}, [], None, None)\nsummary = visibility['summary']"


class FirstCallTest(unittest.TestCase):
    def first_call(self, source, path_order):
        with tempfile.TemporaryDirectory() as tmp:
            env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
            env.update(PYTHONPATH=os.pathsep.join(str(ROOT / p) if p else str(ROOT) for p in path_order),
                       PYTHONPYCACHEPREFIX=str(Path(tmp) / "pyc"))
            done = subprocess.run([sys.executable, "-c", source, json.dumps(RECORD), str(ROOT / "tools/fleet/route_visibility.py")],
                                  cwd=tmp, env=env, capture_output=True, text=True, timeout=120)
        self.assertEqual(done.returncode, 0, done.stderr[-600:])
        return json.loads(done.stdout.strip().splitlines()[-1])

    def check(self, source, path_order):
        got = self.first_call(source, path_order)
        self.assertEqual(got["summary"].split("·")[0], "team")
        self.assertFalse(got["path_changed"])
        self.assertNotIn("fleet.palette", got["palettes"])    # one source, never a second name
        return got

    def test_package_entry(self):
        self.check(PACKAGE, ("tools", ""))

    def test_file_path_loader(self):
        self.check(FILE, ("tools/fleet", "tools", ""))

    def test_explorer_entry_with_the_checkout_path_order(self):
        self.check(EXPLORER, ("tools/fleet", "tools", ""))


if __name__ == "__main__":
    unittest.main()
