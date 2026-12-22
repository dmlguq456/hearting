#!/usr/bin/env python3
"""Hearting's OpenCode runs and the person's shared service stay apart: a restarted service never runs a
worker's conversation again, and no Hearting run starts that service from its own configuration.

Runs the installed OpenCode 2 with the real plugin in a private HOME, database and service port;
every model request goes to a local fake provider. Skipped where OpenCode 2 is not installed.
"""
from __future__ import annotations
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import shutil
import signal
import socket
import sqlite3
import subprocess
import tempfile
import threading
import time
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "utilities"), str(ROOT / "tools")]
import fixture_processes  # noqa: E402
import opencode_runtime  # noqa: E402

JOBS = ("HUMAN", "KILLED", "BETWEEN", "BACKGROUND", "CHILD", "LIVE", "TITLE")


class ClaimTest(unittest.TestCase):
    def test_only_the_named_session_is_released(self):
        with tempfile.TemporaryDirectory() as raw:
            db = Path(raw) / "opencode.db"
            missing = opencode_runtime.release_restart_claim("ses_worker", db_path=db)
            self.assertEqual((missing["state"], db.exists()), ("unknown", False))
            with sqlite3.connect(db) as con:
                con.execute("CREATE TABLE session_v2 (id TEXT, time_suspended INTEGER)")
                con.executemany("INSERT INTO session_v2 VALUES (?, 7)", [("ses_worker",), ("ses_main",)])
            states = [opencode_runtime.release_restart_claim(sid, db_path=db)["state"]
                      for sid in ("ses_worker", "ses_worker", "ses_x' OR '1'='1")]
            self.assertEqual(states, ["released", "absent", "unknown"])
            with sqlite3.connect(db) as con:
                self.assertEqual(dict(con.execute("SELECT id, time_suspended FROM session_v2")),
                                 {"ses_worker": None, "ses_main": 7})

    def test_a_failed_release_is_tried_again_at_the_next_model_request(self):
        if not shutil.which("node"):
            self.skipTest("node is unavailable for the plugin module")
        script = """
import { createInterface } from "node:readline"
const plugin = (await import(process.env.PLUGIN)).default
const hooks = new Map()
const hook = (area) => ({ hook: async (name, fn) => hooks.set(area + "." + name, fn) })
const cleanup = await plugin.setup({
  location: { directory: process.cwd(), project: { id: "fixture" } },
  session: { ...hook("session"), context: async () => ({ data: [] }),
    get: async ({ sessionID }) => ({ data: { id: sessionID, title: "hearting-worker-att-fixture", parentID: null } }) },
  tool: hook("tool"), shell: hook("shell"), permission: hook("permission"),
  event: { subscribe: async function* ({ signal }) {
    await new Promise((resolve) => signal.addEventListener("abort", resolve, { once: true }))
  } },
})
for await (const _line of createInterface({ input: process.stdin })) {
  await hooks.get("session.context")({ sessionID: "ses_worker", model: {}, system: [] })
  console.log("requested")
}
await cleanup()
"""
        with tempfile.TemporaryDirectory() as raw:
            root, db = Path(raw), Path(raw) / "data" / "opencode" / "opencode.db"
            db.parent.mkdir(parents=True)
            lock = sqlite3.connect(db, isolation_level=None)
            self.addCleanup(lock.close)
            lock.execute("CREATE TABLE session_v2 (id TEXT, time_suspended INTEGER)")
            lock.execute("INSERT INTO session_v2 VALUES ('ses_worker', 7)")
            env = {"PATH": os.environ.get("PATH", ""), "HOME": raw, "AGENT_HOME": str(ROOT), "PYTHONDONTWRITEBYTECODE": "1",
                   "XDG_DATA_HOME": str(root / "data"), "XDG_STATE_HOME": str(root / "state"),
                   "AGENT_DISPATCH_REGISTERED_WORKER": "1",
                   "PLUGIN": (ROOT / "adapters/opencode/plugins/hearting-guards.js").as_uri()}
            node = subprocess.Popen(["node", "--input-type=module", "-e", script], cwd=raw, env=env, text=True,
                                    stdin=subprocess.PIPE, stdout=subprocess.PIPE)
            self.addCleanup(fixture_processes.reap, raw)

            def model_request():
                node.stdin.write("\n")
                node.stdin.flush()
                self.assertEqual(node.stdout.readline(), "requested\n")
                return lock.execute("SELECT time_suspended FROM session_v2").fetchone()[0]

            lock.execute("BEGIN IMMEDIATE")                       # the write waits two seconds and fails
            self.assertEqual(model_request(), 7)
            lock.execute("COMMIT")
            self.assertIsNone(model_request())
            node.stdin.close()
            node.stdout.close()
            self.assertEqual(node.wait(20), 0)


class LoopRunnerTest(unittest.TestCase):
    """Both loop runners build their OpenCode run where every other Hearting run is built."""

    def test_a_loop_run_is_private_on_v2_and_keeps_the_v1_form(self):
        for version, private in (("2.0.32", True), ("1.19.0", False)):
            with self.subTest(version), tempfile.TemporaryDirectory() as raw:
                root = Path(raw)
                (root / "repo").mkdir()
                (root / "prompt.md").write_text("LOOP-PROMPT")
                fake = root / "opencode"
                fake.write_text(f"#!/bin/sh\n[ \"$1\" = --version ] && {{ echo opencode v{version}; exit 0; }}\n"
                                f"{{ echo \"$PWD\"; echo \"$@\"; cat; echo; }} >> {root}/calls\n")
                fake.chmod(0o755)
                self.assertEqual(run_loops(root, fake, {"OPENCODE_LOOP_MODEL": "fixture/model"}), (0, 0))
                calls = (root / "calls").read_text().splitlines()
                here = str((root / "repo").resolve())
                form = "run --standalone" if private else f"run --dir {here}"
                self.assertEqual(calls, [here, f"{form} --format default", "LOOP-PROMPT",
                                         here, f"{form} --format json --model fixture/model", "LOOP-PROMPT"])


def run_loops(root, binary, extra):
    """The scheduled-loop and the drill runner, each once from the case folder; their exit codes."""
    script = """
cd "$1/repo"; export LOOP_ADAPTER=opencode
( . "$2/loops/lib.sh"; run_claude_retry 40 "$1/prompt.md" ) > "$1/loop.out" 2>&1; first=$?
( . "$2/loops/lib-runner.sh"; _loop_run_opencode "$1/prompt.md" "$1/repo" 40 "" "$1/drill.json" "$1/drill.txt" ) > "$1/drill.out" 2>&1
echo "$first $?"
"""
    env = {"PATH": os.environ.get("PATH", ""), "HOME": str(root), "AGENT_HOME": str(ROOT), "PYTHONDONTWRITEBYTECODE": "1",
           "XDG_STATE_HOME": str(root / "state"), "OPENCODE_BIN": str(binary), **extra}
    done = subprocess.run(["bash", "-c", script, "_", str(root), str(ROOT)], env=env, text=True, capture_output=True,
                          stdin=subprocess.DEVNULL, timeout=120)
    return tuple(map(int, done.stdout.split()))


class RestartTest(unittest.TestCase):
    def setUp(self):
        self.binary = shutil.which("opencode")
        if not self.binary:
            self.skipTest("installed OpenCode CLI is unavailable")
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.addCleanup(fixture_processes.reap, str(self.root))
        self.project, self.go = self.root / "project", self.root / "go"
        config = self.root / "config" / "opencode"
        for directory in (self.project, self.root / "tmp", config / "plugins" / "hearting-guards"):
            directory.mkdir(parents=True)
        self.env = {"PATH": os.environ.get("PATH", ""), "HOME": str(self.root), "AGENT_HOME": str(ROOT),
                    "TMPDIR": str(self.root / "tmp"), "PYTHONDONTWRITEBYTECODE": "1",
                    # OpenCode hangs at start when the account's inotify instances are all in use.
                    "OPENCODE_DISABLE_FILEWATCHER": "1",
                    **{f"XDG_{name}_HOME": str(self.root / name.lower())
                       for name in ("CONFIG", "DATA", "STATE", "CACHE")}}
        version = subprocess.run([self.binary, "--version"], cwd=self.project, env=self.env, text=True,
                                 capture_output=True, timeout=15)
        parsed = opencode_runtime.parse_version(version.stdout + "\n" + version.stderr)
        if not parsed or parsed[0] < 2:
            self.skipTest("OpenCode 2 is not installed")
        provider = self.start_provider()
        (config / "opencode.json").write_text(json.dumps({
            "model": "local/custom", "permissions": [{"action": "*", "resource": "*", "effect": "allow"}],
            "providers": {"local": {
                "package": "@opencode/ai/providers/openai-compatible",
                "settings": {"baseURL": f"http://127.0.0.1:{provider.server_port}/v1"},
                "models": {"custom": {"name": "Fixture", "modelID": "fixture",
                                      "limit": {"context": 164000, "input": 48000, "output": 8192}}}}}}))
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            (config / "service.json").write_text(json.dumps({"port": probe.getsockname()[1]}))
        (config / "plugins" / "hearting-guards" / "index.ts").write_text(
            f'import Plugin from {json.dumps(str(ROOT / "adapters/opencode/plugins/hearting-guards.js"))}\n'
            "export default { id: Plugin.id, setup: Plugin.setup }\n")
        self.db = self.root / "data" / "opencode" / "opencode.db"

    def start_provider(self):
        self.requests, self.hold, test = [], threading.Event(), self
        self.addCleanup(self.hold.set)

        class Provider(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", "0"))))
                delta, finish = test.answer(body)
                rows = [{"delta": {"role": "assistant", **delta}, "finish_reason": None},
                        {"delta": {}, "finish_reason": finish}]
                data = "".join("data: " + json.dumps({
                    "id": "fixture", "object": "chat.completion.chunk", "created": 0, "model": "fixture",
                    "choices": [{"index": 0, **row}]}) + "\n\n" for row in rows) + "data: [DONE]\n\n"
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Content-Length", str(len(data)))
                try:
                    self.end_headers()
                    self.wfile.write(data.encode())
                except OSError:
                    pass                                         # the test killed this client

            def log_message(self, *_args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Provider)
        server.daemon_threads = True
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return server

    def answer(self, body):
        """The first request of a job opens a tool that waits for `go`; later ones finish the turn."""
        messages = body.get("messages") or []
        first = json.dumps(next((row for row in messages if row.get("role") == "user"), ""))
        job = next((name for name in JOBS if "JOB-" + name in first), "")
        if job == "TITLE" or job and body.get("tools"):
            self.requests.append((job, json.dumps(body)))
        if job in ("", "TITLE") or not body.get("tools"):
            return {"content": "title"}, "stop"
        results = sum(row.get("role") == "tool" for row in messages)
        if job == "BETWEEN" and results and not self.go.exists():
            # Its tool has ended and the next request is not answered: no tool is running.
            (self.root / "BETWEEN-TOOLS").touch()
            self.hold.wait(30)
        if results and not (job == "BACKGROUND" and results == 1):
            return {"content": "finished " + job}, "stop"
        name, arguments = "shell", {"description": "wait", "command":
            f"touch {self.root}/{job}; for i in $(seq 200); do [ -e {self.go} ] && break; sleep .1; done; echo TOOL-OUTPUT"
            if job != "BETWEEN" else "true"}
        if job == "BACKGROUND" and not results:
            name, arguments = "subagent", {"agent": "general", "description": "helper", "prompt": "JOB-CHILD",
                                           "background": True}
        return {"tool_calls": [{"index": 0, "id": f"call_{len(self.requests)}", "type": "function",
                                "function": {"name": name, "arguments": json.dumps(arguments)}}]}, "tool_calls"

    def start(self, *argv, worker=False):
        log = open(self.root / "run.log", "ab")
        self.addCleanup(log.close)
        env = {**self.env, "AGENT_DISPATCH_REGISTERED_WORKER": "1"} if worker else self.env
        process = subprocess.Popen([self.binary, *argv], cwd=self.project, env=env, stdin=subprocess.DEVNULL,
                                   stdout=log, stderr=log, start_new_session=True)
        self.addCleanup(self.kill, process)
        return process

    def worker(self, job, *session):
        return self.start("run", "--standalone", "--format", "json", "--agent", "build", "--model", "local/custom",
                          *(session or ("--title", "hearting-worker-att-" + job.lower())), "JOB-" + job, worker=True)

    def service(self):
        process = self.start("serve", "--service")
        registration = self.root / "state" / "opencode" / "service.json"
        self.wait("service", lambda: registration.exists()
                  and json.loads(registration.read_text() or "{}").get("pid") == process.pid)
        return process

    @staticmethod
    def kill(process):
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        process.wait(10)

    def wait(self, what, ready, seconds=25):
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            if ready():
                return
            time.sleep(.05)
        self.fail(f"{what} did not happen; requests={[job for job, _ in self.requests]}\n"
                  + (self.root / "run.log").read_text()[-3000:])

    def query(self, sql, *values):
        con = sqlite3.connect(f"file:{self.db}?mode=ro", uri=True, timeout=5)
        try:
            return con.execute(sql, values).fetchall()
        finally:
            con.close()

    def session(self, job):
        return self.query("SELECT id FROM session_v2 WHERE title=?", "hearting-worker-att-" + job.lower())[0][0]

    def count(self, job):
        return sum(name == job for name, _ in self.requests)

    def test_a_restarted_service_continues_a_person_but_no_worker(self):
        service = self.service()
        person = self.start("run", "--model", "local/custom", "--title", "Main work", "JOB-HUMAN")
        killed, between, background, live = map(self.worker, ("KILLED", "BETWEEN", "BACKGROUND", "LIVE"))
        for job in ("HUMAN", "KILLED", "BETWEEN-TOOLS", "CHILD", "LIVE"):
            self.wait(job + " tool", (self.root / job).exists)
        for process in (person, service, killed, between, background):
            self.kill(process)
        before = {job: self.count(job) for job in JOBS}
        self.service()
        # The person's conversation going on by itself also shows the service did its restart pass.
        self.wait("the person's conversation", lambda: self.count("HUMAN") > before["HUMAN"])
        time.sleep(1.5)
        self.assertEqual({job: self.count(job) for job in JOBS}, {**before, "HUMAN": before["HUMAN"] + 1})

        self.go.touch()
        self.assertEqual(live.wait(20), 0)
        self.assertEqual(self.count("LIVE"), before["LIVE"] + 1)        # its own next step, once
        self.assertIn("TOOL-OUTPUT", self.requests[-1][1])             # with the tool result it waited for
        notices = self.query("SELECT s.title FROM session_message m JOIN session_v2 s ON s.id=m.session_id "
                             "WHERE m.type='synthetic'")
        self.assertEqual(notices, [("Main work",)])

        # Hearting's own next turn still continues the dead worker's conversation.
        self.assertEqual(self.worker("CORRECTION", "--session", self.session("KILLED")).wait(20), 0)
        self.assertIn("JOB-KILLED", self.requests[-1][1])
        self.assertIn("JOB-CORRECTION", self.requests[-1][1])

    def test_hearting_runs_leave_the_persons_service_to_the_person(self):
        """2026-12-19: a title run came first, its service answered the person's windows for three days."""
        (self.root / "config" / "opencode" / "AGENTS.md").write_text("PERSON-INSTRUCTIONS")
        registration = self.root / "state" / "opencode" / "service.json"
        # Were a title run to start a service again, it must not take the real one's default port.
        title_config = self.root / "state" / "hearting" / "fleet-title-workdir" / "config" / "opencode"
        title_config.mkdir(parents=True)
        shutil.copy(self.root / "config" / "opencode" / "service.json", title_config)
        script = """
import importlib.util, json, sys
root = sys.argv[1]
sys.path[:0] = [root + "/utilities", root + "/tools/fleet"]
import refresh_title, unit_continue
spec = importlib.util.spec_from_file_location("eligibility", root + "/utilities/nested-dispatch-eligibility.py")
eligibility = importlib.util.module_from_spec(spec); spec.loader.exec_module(eligibility)
command = refresh_title.provider_command("opencode", "JOB-TITLE", model="local/custom", home=root, explicit_provider=True)
text, _index = refresh_title.run_provider_cascade([command], timeout=30, env=None)
print(json.dumps([text, eligibility.auth_check("opencode", ".")[1], unit_continue.opencode_session_exists("ses_none")]))
"""
        done = subprocess.run([sys.executable, "-c", script, str(ROOT)], cwd=self.project, env=self.env, text=True,
                              capture_output=True, timeout=60)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(json.loads(done.stdout.splitlines()[-1]), ["title", "auth-unavailable", False])
        self.assertEqual(self.count("TITLE"), 1)
        (self.root / "repo").mkdir()
        (self.root / "prompt.md").write_text("JOB-TITLE")
        self.assertEqual(run_loops(self.root, self.binary, {**self.env, "OPENCODE_LOOP_MODEL": "local/custom"}), (0, 0))
        self.assertEqual([(self.root / name).read_text().strip() for name in ("loop.out", "drill.txt")], ["title", "title"])
        self.assertFalse(registration.exists())

        self.go.touch()
        self.assertEqual(self.start("run", "--model", "local/custom", "JOB-HUMAN").wait(25), 0)
        request = json.loads(self.requests[-1][1])
        self.assertIn("PERSON-INSTRUCTIONS", json.dumps(request["messages"]))
        self.assertIn("shell", [tool["function"]["name"] for tool in request["tools"]])
        environ = Path(f"/proc/{json.loads(registration.read_text())['pid']}/environ").read_bytes().split(b"\0")
        self.assertIn(f"XDG_CONFIG_HOME={self.root / 'config'}".encode(), environ)


if __name__ == "__main__":
    unittest.main()
