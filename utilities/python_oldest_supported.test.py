#!/usr/bin/env python3
"""The oldest Python Hearting supports (3.11) can read every file and load every utility.

CI and the servers run 3.12, so a line only 3.12 accepts passes everywhere until someone's
machine has 3.11: on 2026-12-23 a dataclass default stopped every dispatch on a Mac.
"""
import os
import sys

if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])

import json
import pwd
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
PROBE = r"""
import importlib.util, json, os, pathlib, sys, warnings
warnings.simplefilter("ignore")
root, packages, mode = pathlib.Path(sys.argv[1]), sys.argv[2], sys.argv[3]
sys.argv, broken, seen = ["probe"], {}, 0
if mode == "compile":
    for top in ("utilities", "tools", "hooks", "adapters", "loops"):
        # os.walk stays out of linked folders, so an adapter's view of tools/ is not read again.
        for path in (pathlib.Path(folder, name) for folder, _, names in os.walk(root / top)
                     for name in names if name.endswith(".py")):
            if path.is_symlink() or "node_modules" in path.parts:
                continue
            source = path.read_bytes()
            if source.startswith(b"#!") and b"python" not in source.split(b"\n", 1)[0]:
                continue  # a shell launcher that keeps the .py name
            seen += 1
            try:
                compile(source, str(path), "exec", dont_inherit=True)
            except (SyntaxError, ValueError) as error:
                broken[str(path.relative_to(root))] = f"{type(error).__name__}: {error}"
else:
    sys.path[:0] = [str(root / "utilities"), str(root)]
    sys.path.append(packages)
    for number, path in enumerate(sorted((root / "utilities").glob("*.py"))):
        if ".test." in path.name:
            continue
        seen += 1
        name = path.stem if path.stem.isidentifier() else f"probe_{number}"
        if name in sys.modules:
            continue
        spec = importlib.util.spec_from_file_location(name, path)
        sys.modules[name] = module = importlib.util.module_from_spec(spec)
        try:
            spec.loader.exec_module(module)
        except BaseException as error:
            sys.modules.pop(name, None)
            missing = getattr(error, "name", None) if isinstance(error, ModuleNotFoundError) else None
            if missing and not (root / "utilities" / f"{missing}.py").exists():
                continue  # an optional package this machine does not have
            broken[path.name] = f"{type(error).__name__}: {error}"
print(json.dumps({"seen": seen, "broken": broken}))
"""


def python_311():
    if sys.version_info[:2] == (3, 11):
        return sys.executable
    found = shutil.which("python3.11")
    if found:
        return found
    home = Path(pwd.getpwuid(os.getuid()).pw_dir)  # the test's own HOME is a scratch folder
    for folder, pattern in ((Path("/opt/hostedtoolcache/Python"), "3.11.*/x64/bin/python3.11"),
                            (home / ".local/share/uv/python", "cpython-3.11*/bin/python3.11")):
        for path in sorted(folder.glob(pattern)):
            if os.access(path, os.X_OK):
                return str(path)
    return None


class OldestSupportedPython(unittest.TestCase):
    def setUp(self):
        self.python = python_311()
        if not self.python:
            self.skipTest("no Python 3.11 on this machine")

    def probe(self, mode):
        packages = str(Path(yaml.__file__).resolve().parents[1])
        with tempfile.TemporaryDirectory() as cwd:
            done = subprocess.run([self.python, "-B", "-c", PROBE, str(ROOT), packages, mode], cwd=cwd,
                                  stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=240)
        self.assertEqual(done.returncode, 0, done.stderr[-2000:])
        result = json.loads(done.stdout.splitlines()[-1])
        self.assertGreater(result["seen"], 300)
        self.assertEqual(result["broken"], {})

    def test_every_file_is_valid_syntax(self):
        self.probe("compile")

    def test_every_utility_loads(self):
        self.probe("load")


if __name__ == "__main__":
    unittest.main()
