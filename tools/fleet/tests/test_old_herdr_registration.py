"""A conversation id reaches a Herdr whose API protocol has no pane observation Fleet can read.

Real processes only: a fake Herdr server on a private socket, the pane it opens on its own pty, a process
named ``claude`` in that pane's foreground with Claude's own session record, and the real SessionStart hook.
"""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../../run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
import json
import signal
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
SID = "11111111-1111-4111-8111-111111111111"
PANE = "w1:p1"

# Named ``herdr`` so the pane's process lineage is Herdr's, as on a real host.
SERVER = r'''
import json, os, pty, socket, sys, threading
root, version, protocol, claude, native = sys.argv[1:]
protocol = int(protocol)
listener = socket.socket(socket.AF_UNIX); listener.bind(root + "/s"); listener.listen(16)

def answer(request):
    method, ident = request["method"], request["id"]
    if method == "ping":
        return {"id": ident, "result": {"type": "pong", "version": version, "protocol": protocol}}
    if protocol >= 14 and method == "events.subscribe":
        return {"id": ident, "result": {"type": "subscription_started"}}
    if protocol >= 14 and method == "session.snapshot":
        if protocol == 22:   # the readable protocol, failing for now
            return {"id": ident, "error": {"code": "internal_error", "message": "busy"}}
        return {"id": ident, "result": {"type": "session_snapshot", "snapshot": {
            "version": version, "protocol": protocol, "panes": [], "agents": []}}}
    if protocol >= 14 and method == "pane.report_agent_session":
        with open(root + "/reports", "a") as out:
            out.write(json.dumps(request["params"]) + "\n")
        return {"id": ident, "result": {"type": "ok"}}
    return {"id": "", "error": {"code": "invalid_request", "message": "unknown variant"}}   # as 0.6.6 answers

def serve(client):
    try:
        data = b""
        while b"\n" not in data:
            chunk = client.recv(65536)
            if not chunk:
                return
            data += chunk
        client.sendall((json.dumps(answer(json.loads(data.split(b"\n")[0]))) + "\n").encode())
        while client.recv(65536):
            pass
    except OSError:
        pass
    finally:
        client.close()

def accept():
    while True:
        client, _ = listener.accept()
        threading.Thread(target=serve, args=(client,), daemon=True).start()

pid, master = pty.fork()
if pid == 0:
    os.execv(claude, ["claude", native])
with open(root + "/process.tmp", "w") as out:
    json.dump({"result": {"process_info": {
        "pane_id": os.environ["HERDR_PANE_ID"], "shell_pid": pid, "foreground_process_group_id": pid,
        "foreground_processes": [{"pid": pid, "name": "claude"}]}}}, out)
os.rename(root + "/process.tmp", root + "/process")
threading.Thread(target=accept, daemon=True).start()
try:
    while os.read(master, 65536):
        pass
except OSError:
    pass
os.waitpid(pid, 0)
'''
NATIVE = r'''
import json, os, subprocess, time
root, sid = os.environ["FIXTURE_ROOT"], os.environ["FIXTURE_SID"]
stat = open("/proc/self/stat").read()
start = os.environ.get("FIXTURE_START") or stat[stat.rindex(")") + 1:].split()[19]
while not os.path.exists(root + "/process"):
    time.sleep(0.01)
home = os.environ["CLAUDE_CONFIG_DIR"] + "/sessions"
os.makedirs(home)
with open("%s/%d.json" % (home, os.getpid()), "w") as out:
    json.dump({"pid": os.getpid(), "procStart": start, "sessionId": sid, "cwd": os.getcwd()}, out)
done = subprocess.run(["sh", os.environ["FIXTURE_HOOK"], "session"], text=True, capture_output=True, input=json.dumps(
    {"hook_event_name": "SessionStart", "source": "startup", "session_id": sid}))
with open(root + "/hook.tmp", "w") as out:
    out.write("%d %s" % (done.returncode, done.stderr))
os.rename(root + "/hook.tmp", root + "/hook")
'''
# ``pane process-info`` came with Herdr 0.7.0 (protocol 14).
CLI = r'''#!/bin/sh
[ "$FIXTURE_PROTOCOL" -ge 14 ] && [ "$1 $2" = "pane process-info" ] && exec cat "$FIXTURE_ROOT/process"
exit 2
'''


@unittest.skipUnless(sys.platform.startswith("linux"), "the fixture proves its process through /proc")
class OldHerdrRegistrationTest(unittest.TestCase):
    def reports(self, version, protocol, **extra):
        """What the SessionStart hook of one Claude pane told a Herdr of this version."""
        with tempfile.TemporaryDirectory(prefix="ohr-", dir="/tmp") as root:
            bindir = Path(root, "bin")
            bindir.mkdir()
            (bindir / "herdr").write_text(CLI)
            (bindir / "herdr").chmod(0o755)
            os.symlink(sys.executable, bindir / "claude")
            os.symlink(sys.executable, Path(root, "herdr"))
            Path(root, "native.py").write_text(NATIVE)
            env = {key: value for key, value in os.environ.items()
                   if not key.startswith(("HERDR_", "AGENT_", "CLAUDE", "FLEET_", "OPENCODE_", "MEM_", "TMUX"))}
            env.update({"PATH": f"{bindir}{os.pathsep}{env['PATH']}", "HOME": root, "AGENT_HOME": str(ROOT),
                        "CLAUDE_CONFIG_DIR": f"{root}/claude", "XDG_STATE_HOME": f"{root}/state",
                        "HERDR_ENV": "1", "HERDR_PANE_ID": PANE, "HERDR_SOCKET_PATH": f"{root}/s",
                        "HERDR_SESSION": "default", "PYTHONDONTWRITEBYTECODE": "1", "FIXTURE_ROOT": root,
                        "FIXTURE_SID": SID, "FIXTURE_PROTOCOL": str(protocol),
                        "FIXTURE_HOOK": str(ROOT / "hooks" / "herdr-agent-state.sh"), **extra})
            server = subprocess.Popen(
                [f"{root}/herdr", "-c", SERVER, root, version, str(protocol), str(bindir / "claude"), f"{root}/native.py"],
                env=env, cwd=root, stdin=subprocess.DEVNULL, start_new_session=True)
            try:
                deadline = time.monotonic() + 60
                while not Path(root, "hook").exists() and server.poll() is None and time.monotonic() < deadline:
                    time.sleep(0.02)
                self.assertEqual(Path(root, "hook").read_text(), "0 ")
                sent = Path(root, "reports")
                return [json.loads(line) for line in sent.read_text().splitlines()] if sent.exists() else []
            finally:
                try:
                    server.wait(10)
                except subprocess.TimeoutExpired:
                    os.killpg(server.pid, signal.SIGKILL)
                    server.wait()

    def test_an_older_protocol_gets_the_id_that_claudes_own_record_proves(self):
        sent = self.reports("0.8.2", 20)
        self.assertEqual([(row["pane_id"], row["agent"], row["agent_session_id"]) for row in sent],
                         [(PANE, "claude", SID)])

    def test_another_process_start_in_the_record_proves_nothing(self):
        self.assertEqual(self.reports("0.8.2", 20, FIXTURE_START="1"), [])

    def test_a_readable_protocol_that_fails_now_stays_unknown(self):
        self.assertEqual(self.reports("0.9.5", 22), [])

    def test_a_herdr_that_cannot_name_a_panes_process_gets_no_id(self):
        self.assertEqual(self.reports("0.6.6", 12), [])


if __name__ == "__main__":
    unittest.main()
