import runpy
import tempfile
import unittest
from pathlib import Path


report = runpy.run_path(str(Path(__file__).with_name("app-server-health.py")))["report"]


class AppServerHealthTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)
        self.proc = self.home / "proc"
        self.proc.mkdir()
        self.state = self.home / "app-server-daemon"
        self.state.mkdir()
        package = self.home / "packages" / "app-server-daemon"
        release = package / "releases" / "0.177.4-x86_64-unknown-linux-musl"
        release.mkdir(parents=True)
        (package / "current").symlink_to(release)
        self.marker = package / "auto-update-version"
        self.marker.write_text(release.name)
        self.data = {
            "status": "running",
            "cliVersion": "0.177.4",
            "managedCodexVersion": "0.177.4",
            "appServerVersion": "0.177.4",
            "managedCodexPath": str(package / "current" / "bin" / "codex"),
        }

    def output(self):
        return report(self.data, self.home, self.proc)

    def test_matching_versions_do_not_hide_a_missing_updater(self):
        (self.state / "daemon-updater.pid").write_text('{"pid":42}')
        self.assertIn("status=warning", self.output())
        self.assertIn("reason=updater-missing", self.output())
        (self.proc / "42").mkdir()
        (self.proc / "42" / "cmdline").write_bytes(b"codex\0app-server\0daemon\0pid-update-loop\0")
        self.assertIn("status=ok", self.output())
        self.assertIn("updater=running", self.output())

    def test_server_drift_shows_all_versions(self):
        self.data["appServerVersion"] = "0.171.0"
        self.assertIn("cli=0.177.4 managed=0.177.4 running=0.171.0", self.output())
        self.assertIn("cli-server-version-mismatch,managed-server-version-mismatch", self.output())

    def test_pinned_packages_and_stopped_servers_do_not_warn(self):
        self.marker.unlink()
        self.assertIn("updater=unconfigured", self.output())
        self.assertIn("status=ok", self.output())
        self.data = {"status": "notRunning", "cliVersion": "0.177.4"}
        self.assertIn("status=stopped", self.output())


if __name__ == "__main__":
    unittest.main()
