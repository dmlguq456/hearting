#!/usr/bin/env python3
"""Worker prompt labels open only matching synthetic examples through the ordinary CLI."""
import json
import os
import re
import subprocess
import shlex
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)),
             "../../run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(ROOT / "utilities"))
from test_mem_reading import ReadingCase
import worker_bootstrap as worker


class WorkerOpenLabelsTest(ReadingCase):
    def assemble(self, field=None, unit=None, task="repair frobnicator"):
        route = self.iso.root / "route.json"
        route.write_text(json.dumps({"field": field, "nodes": []}))
        args = SimpleNamespace(worker_type="stage" if unit else "owner", unit=unit,
                               completion_gate=None, worktree=str(self.proj), attempt_id="synthetic",
                               artifact_root=None, route_file=str(route), owner_route_binding=None)
        return worker.unit_bootstrap_prompt(args, task, self.iso.env(), root=ROOT)

    def test_example_topic_arguments_do_not_shadow_the_topics_command(self):
        self.seed("Synthetic notes on the release archive.", "--topic", "release-archive")
        self.assertIn("release-archive", self.ok("topics").stdout)

    def test_assembled_labels_open_and_recheck(self):
        for field, unit, labels in (("code", None, ["field:code"]),
                                     (None, "qa/code-review", ["unit:qa/code-review"]),
                                     ("code", "qa/code-review", ["unit:qa/code-review", "field:code"])):
            with self.subTest(labels=labels):
                rid = self.seed(f"Synthetic violet body for {labels!r}.", "--headline", "Frobnicator repair case",
                                *(arg for label in labels for arg in ("--topic", label)), rtype="personal-example")
                original_run = subprocess.run
                with mock.patch.object(worker.subprocess, "run", wraps=original_run) as calls:
                    prompt = self.assemble(field, unit)
                self.assertEqual(1, calls.call_count)
                self.assertIn(rid, prompt)
                self.assertNotIn("Synthetic violet body", prompt)
                line = re.search(r'`(mem examples "<work context>" .*? --open <id>)`', prompt)
                self.assertIsNotNone(line, prompt)
                cmd = shlex.split(line.group(1).replace('"<work context>"', '"repair frobnicator"').replace('<id>', rid))
                self.assertEqual(labels, [cmd[i + 1] for i, arg in enumerate(cmd) if arg == '--topic'])
                self.assertIn("Synthetic violet body", self.ok(*cmd[1:], "--reader", "worker").stdout)
                self.assertIn("Synthetic violet body", self.ok("examples", "repair frobnicator", "--topic", "field:unrelated", "--open", rid, "--reader", "worker").stdout)
                self.sql("UPDATE records SET topics=? WHERE id=?", (json.dumps(["audience:main"]), rid))
                self.assertEqual("", self.ok(*cmd[1:], "--reader", "worker").stdout)

    def test_budget_and_invalid_labels(self):
        self.seed("Keep the existing preference.", "--topic", "field:code", rtype="preference")
        rid = self.seed("A synthetic private body.", "--headline", "Frobnicator repair case",
                        "--topic", "field:code", rtype="personal-example")
        base = [sys.executable, str(ROOT / "tools/memory/mem.py"), "bootstrap-context", "--cwd", str(self.proj),
                "--topic", "field:code"]
        plain = self.iso.run(base, cwd=self.proj).stdout
        full = self.iso.run([*base, "--examples-stdin"], input="repair frobnicator", cwd=self.proj).stdout
        rules, _, offered = full.partition("\0")
        self.assertEqual(plain.rstrip("\n"), rules)
        self.assertIn(rid, offered)
        complete_size = len(rules.encode()) + 2 + len(offered.rstrip("\n").encode())
        print(f"synthetic byte budgets: {complete_size - 1} (omitted), {complete_size} (included)")
        for budget, expected in ((complete_size - 1, False), (complete_size, True)):
            out = self.iso.run([*base, "--max-bytes", str(budget), "--examples-stdin"],
                               input="repair frobnicator", cwd=self.proj).stdout
            self.assertEqual(expected, rid in out)
            self.assertLessEqual(len(out.replace("\0", "\n\n").encode()), budget + 1)
            self.assertIn("Keep the existing preference.", out)
        invalid = self.iso.run([*base, "--topic", "field:bad;echo", "--examples-stdin"],
                               input="repair frobnicator", cwd=self.proj).stdout
        self.assertNotIn(rid, invalid)
        self.assertNotIn("bad;echo", invalid)

    def test_empty_unrelated_and_preferences(self):
        self.seed("Keep the existing preference.", "--topic", "field:code", rtype="preference")
        before = self.assemble("code")
        self.seed("Other synthetic content", "--headline", "Railway signal report", "--topic", "field:code", rtype="personal-example")
        self.assertEqual(before, self.assemble("code"))
        self.assertNotIn("<work context>", before)
        self.assertIn("Keep the existing preference.", before)

if __name__ == "__main__":
    import unittest
    unittest.main()
