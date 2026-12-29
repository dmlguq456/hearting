"""12-14: a provider error that ends an OpenCode turn is not blocked.

Drives the real server plugin and both TUI setup paths against a fake Herdr
socket: an error mid-turn reports working, an error after the turn reports
idle, permission/question waits still report blocked, and the next busy
status clears the error record. Error ends the turn; it asks for no input.
"""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
import json
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

SCRIPT = r"""
import net from "node:net";
const sockPath = process.argv[3];
const serverPluginPath = process.argv[4];
const tuiPath = process.argv[5];
const reports = [];
const server = net.createServer(sock => {
  let buf = "";
  sock.on("data", d => {
    buf += d;
    let i;
    while ((i = buf.indexOf("\n")) >= 0) {
      const line = buf.slice(0, i); buf = buf.slice(i + 1);
      if (!line.trim()) continue;
      try { const req = JSON.parse(line); if (req.method === "pane.report_agent") reports.push(req.params.state); } catch {}
      sock.write("{}\n");
    }
  });
});
await new Promise(r => server.listen(sockPath, r));
process.env.HERDR_ENV = "1";
process.env.HERDR_SOCKET_PATH = sockPath;
process.env.HERDR_PANE_ID = "w1";
const wait = () => new Promise(r => setTimeout(r, 40));

// --- server plugin ---
const serverMod = await import(serverPluginPath);
const hooks = await serverMod.HerdrAgentStatePlugin();
const ev = async (type, properties) => { await hooks.event({event: {type, properties}}); await wait(); };
await ev("session.status", {sessionID: "s1", status: {type: "busy"}});
await ev("session.error", {sessionID: "s1", error: {name: "ProviderError"}});
await ev("session.status", {sessionID: "s1", status: {type: "idle"}});
await ev("session.error", {sessionID: "s1", error: {name: "ProviderError"}});
await ev("permission.asked", {sessionID: "s1", id: "p1"});
await ev("permission.replied", {sessionID: "s1", requestID: "p1"});
console.log("SERVER " + JSON.stringify(reports));
reports.length = 0;

// --- TUI: the execution-event setup ---
const tuiMod = await import(tuiPath);
let listener;
const apiV2 = {
  ui: {router: {current: () => ({type: "session", sessionID: "s1"})}},
  data: {
    session: {get: id => ({id}), status: () => "idle", family: id => [id],
      permission: {list: () => []}, form: {list: () => []}},
    listen: fn => { listener = fn; return () => {}; },
  },
  event: {on: () => () => {}},
  lifecycle: {onDispose: () => {}},
};
tuiMod.default.setup(apiV2);
await wait();
const fire = async (type, data) => { listener({details: {type, data}}); await wait(); };
await fire("session.execution.started", {sessionID: "s1"});
await fire("session.execution.failed", {sessionID: "s1"});
await fire("permission.asked", {sessionID: "s1", id: "p1"});
await fire("permission.replied", {sessionID: "s1", requestID: "p1"});
await fire("session.execution.started", {sessionID: "s1"});
console.log("TUI2 " + JSON.stringify(reports));
reports.length = 0;

// --- TUI: the status-event (v1) setup ---
const handlers = {};
const apiV1 = {
  route: {current: {name: "session", params: {sessionID: "s1"}}},
  state: {session: {get: id => ({id})}},
  client: {
    session: {
      status: async () => ({data: {}}),
      message: async () => ({data: {parts: []}}),
    },
    permission: {list: async () => ({data: []})},
    question: {list: async () => ({data: []})},
  },
  event: {on: (type, fn) => { handlers[type] = fn; return () => {}; }},
  lifecycle: {onDispose: () => {}},
};
await tuiMod.default.tui(apiV1);
await wait(); await wait();
const fire1 = async (type, properties) => { await handlers[type]?.({type, properties}); await wait(); };
await fire1("session.error", {sessionID: "s1", error: {name: "ProviderError"}});
await fire1("session.status", {sessionID: "s1", status: {type: "busy"}});
await fire1("session.error", {sessionID: "s1", error: {name: "ProviderError"}});
await fire1("session.status", {sessionID: "s1", status: {type: "idle"}});
await fire1("permission.asked", {sessionID: "s1", id: "p1"});
console.log("TUI1 " + JSON.stringify(reports));
server.close();
process.exit(0);   // the plugins' poll/retry timers would otherwise hold the loop
"""


class OpencodeHerdrErrorTests(unittest.TestCase):
    def run_probe(self):
        node = shutil.which("node")
        if not node:
            self.skipTest("node unavailable")
        with tempfile.TemporaryDirectory(prefix="oc-herdr-error-") as root:
            script = Path(root) / "probe.mjs"
            script.write_text(SCRIPT)
            proc = subprocess.run(
                [node, str(script), "run", str(Path(root) / "s.sock"),
                 str(ROOT / "adapters/opencode/plugins/herdr-agent-state.js"),
                 str(ROOT / "adapters/opencode/tui/herdr-tui-session.js")],
                capture_output=True, text=True, timeout=120)
        self.assertEqual(proc.returncode, 0, proc.stderr[:3000])
        out = {}
        for line in proc.stdout.splitlines():
            if " " in line:
                key, payload = line.split(" ", 1)
                out[key] = json.loads(payload)
        return out

    def test_error_ends_turn_without_blocking_any_reporter(self):
        out = self.run_probe()
        # Server plugin: busy error stays working, ended error reads idle,
        # a permission wait still blocks, its reply resumes working.
        self.assertEqual(out["SERVER"], ["working", "working", "idle", "idle", "blocked", "working"])
        # TUI execution path: started working, failed execution idle (never
        # blocked), permission blocked, reply working again.
        self.assertNotIn("blocked", out["TUI2"][:2])
        self.assertIn("blocked", out["TUI2"])
        self.assertEqual(out["TUI2"][-1], "working")
        # TUI status path: error after idle is idle, error mid-busy stays
        # working (the next busy cleared the error), permission still blocks.
        self.assertNotIn("blocked", out["TUI1"][:-1])
        self.assertEqual(out["TUI1"][-1], "blocked")


if __name__ == "__main__":
    unittest.main()
