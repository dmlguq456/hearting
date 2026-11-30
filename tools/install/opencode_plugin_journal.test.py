#!/usr/bin/env python3
import os, sys
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
import importlib.util
import json
import select
import signal
import unittest
from pathlib import Path

spec = importlib.util.spec_from_file_location("activation_tests", Path(__file__).with_name("runtime_activation.test.py"))
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
activation = module.activation

class InterruptedPluginTest(unittest.TestCase):
    setUp = module.OpenCodeGuardDiscoveryTest.setUp
    run_activation = module.OpenCodeGuardDiscoveryTest.run_activation

    def test_interrupted_plugin_copy_recovers_and_rejects_neighbor(self):
        source = self.source / "adapters/opencode/plugins/herdr-agent-state.js"
        source.write_text("// managed plugin\n")
        self._check_interrupted_activation("// managed plugin\n", source)

    def test_full_source_interrupted_journal_destinations_recover(self):
        self.source = Path(__file__).resolve().parents[2]
        source = self.source / "adapters/opencode/plugins/herdr-agent-state.js"
        self._check_interrupted_activation(source.read_text())

    def _check_interrupted_activation(self, plugin_text, removable_source=None):
        dest = self.home / "plugins/herdr-agent-state.js"
        reader, writer = os.pipe()
        pid = os.fork()
        if pid == 0:
            os.close(reader)
            original = activation._write_journal

            def pause_after_copy(path, runtime, status, records):
                original(path, runtime, status, records)
                if status == "applying" and dest.is_file() and any(
                    record["dest"] == str(dest) and record.get("postimage", {}).get("kind") != "missing"
                    for record in records
                ):
                    os.write(writer, b"1")
                    signal.pause()

            activation._write_journal = pause_after_copy
            try:
                self.run_activation()
            finally:
                os._exit(1)
        os.close(writer)
        try:
            ready, _, _ = select.select([reader], [], [], 120)
            self.assertTrue(ready and os.read(reader, 1) == b"1", "child did not reach plugin application")
            self.assertEqual(dest.read_text(), plugin_text)
        finally:
            os.kill(pid, signal.SIGKILL)
            os.waitpid(pid, 0)
            os.close(reader)
        tx_parent = activation.paths.harness_state_dir("opencode", "global") / "transactions"
        journals = list(tx_parent.glob("*/journal.json"))
        self.assertEqual(len(journals), 1)
        journal = json.loads(journals[0].read_text())
        self.assertEqual(journal["status"], "applying")
        rejected = [r["dest"] for r in journal["records"] if not
                    activation._journal_dest_allowed("opencode", Path(r["dest"]), "global")]
        self.assertEqual(rejected, [])
        for neighbor in ("plugins/neighbor.js", "tui/neighbor.ts",
                         "herdr-opencode/neighbor.js", "plugins/hearting-tui-identity/neighbor.ts"):
            self.assertFalse(activation._journal_dest_allowed("opencode", self.home / neighbor, "global"))
        if removable_source:
            self.assertEqual(removable_source.resolve(), self.root / "source/adapters/opencode/plugins/herdr-agent-state.js")
            # destructive-ok: reason=exercise recovery after the plugin source disappears; boundary=one plugin file in the reduced test TemporaryDirectory
            removable_source.unlink()
        activation._recover_transactions("opencode")
        self.assertFalse(dest.exists())
        self.assertEqual(list(tx_parent.iterdir()), [])
        if removable_source:
            removable_source.write_text(plugin_text)
        self.assertEqual(self.run_activation()["freshness"], "fresh")
        self.assertEqual(dest.read_text(), plugin_text)


if __name__ == "__main__":
    unittest.main()
