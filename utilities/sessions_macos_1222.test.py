#!/usr/bin/env python3
"""Hearting sessions on macOS find each other and a message reaches them, as on Linux.

Real processes seen as a Mac shows them (``fixtures/macos_host.py``: no ``/proc``, libproc from the
real table). What has to hold:

1. a live session in a plain terminal is ``present`` and is found by its name and its window; a
   process table that did not answer says ``unknown``, never ``absent`` (``FindTest``);
2. a new window's first input is sealed with its native's proof and bound by its receipt, and
   another process in that place is still refused (``FirstInputTest``: the Linux suite, run there);
3. OpenCode's plugins, which run inside OpenCode, name their own process there (``PluginTest``).
"""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
import importlib.util
import json
from pathlib import Path
import re
import shutil
import subprocess
from types import SimpleNamespace
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "utilities"), str(ROOT / "tools")]
import process_row  # noqa: E402
from fleet.collectors import codex  # noqa: E402

_spec = importlib.util.spec_from_file_location("dispatch_macos_1222", ROOT / "utilities/dispatch_macos_1222.test.py")
dispatch = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(dispatch)
setUpModule = dispatch.setUpModule

ALPHA, BETA = "11111111-2222-4333-8444-555555555555", "21111111-2222-4333-8444-555555555555"
# A session as its terminal shows it: a process named for its CLI that keeps Claude Code's own record
# (its start as `ps -o lstart=` text, as on the Mac) and runs what its tools run.
SESSION = '''
import json, os, subprocess, sys, time
import process_row
sid, name = sys.argv[1:3]
start = time.strftime("%a %b %e %H:%M:%S %Y", time.gmtime(int(process_row.row(os.getpid())["start"])))
record = os.path.expanduser("~/.claude/sessions/%d.json" % os.getpid())
os.makedirs(os.path.dirname(record), exist_ok=True)
with open(record, "w") as handle:
    json.dump({"pid": os.getpid(), "sessionId": sid, "name": name, "procStart": start, "cwd": os.getcwd()}, handle)
print("ready", flush=True)
for line in sys.stdin:
    done = subprocess.run(json.loads(line), capture_output=True, text=True)
    print(json.dumps([done.returncode, done.stdout, done.stderr[-900:]]), flush=True)
'''
ASK = '''
import json, sys
import peer_address, process_row
harness, sid, unread = sys.argv[1:4]
if unread == "list": process_row.own_pids = lambda: None
if unread == "process":
    read = process_row.live
    def live(pid):
        process = read(pid)
        if process and process["name"] == harness: raise OSError("there and unread")
        return process
    process_row.live = live
print(json.dumps([peer_address.resolve(target) for target in sys.argv[4:]] or peer_address.presence(harness, sid)))
'''


class FindTest(dispatch.MacTest):
    """(1) Sessions of plain terminals, with no session shell around them."""

    def setUp(self):
        super().setUp()
        self.env = {key: value for key, value in self.env.items() if not key.startswith(("HERDR", "TMUX"))}
        self.env.update(HOME=str(self.root), XDG_STATE_HOME=str(self.root / "state"), AGENT_HOME=str(ROOT),
                        XDG_CONFIG_HOME=str(self.root / "config"))

    def session(self, harness, sid, name, pane):
        command = self.root / "bin" / harness
        command.parent.mkdir(exist_ok=True)
        if not command.exists():
            command.symlink_to(os.path.realpath(sys.executable))
        child = self.start(str(command), "-c", SESSION, sid, name, cwd=self.root, stdin=subprocess.PIPE,
                           stdout=subprocess.PIPE, text=True,
                           env={"HERDR_PANE_ID": pane, "CLAUDE_CODE_SESSION_ID": sid, "CLAUDECODE": "1"})
        self.addCleanup(child.stdin.close)
        self.assertEqual(child.stdout.readline(), "ready\n")
        return child

    def run_in(self, child, script, *arguments):
        child.stdin.write(json.dumps([sys.executable, str(ROOT / "utilities" / script), *arguments]) + "\n")
        child.stdin.flush()
        return json.loads(child.stdout.readline())

    def test_a_live_session_is_present_and_an_unread_table_says_unknown(self):
        self.session("claude", ALPHA, "alpha", "w1:p1")
        self.assertEqual(self.ask(ASK, "claude", ALPHA, ""), "present")
        self.assertEqual(self.ask(ASK, "claude", BETA, ""), "absent")
        for unread in ("list", "process"):
            with self.subTest(unread=unread):
                self.assertEqual(self.ask(ASK, "claude", ALPHA, unread), "unknown")

    def test_a_name_or_a_window_nobody_was_seen_under_is_not_called_absent_by_an_unread_table(self):
        self.session("claude", ALPHA, "alpha", "w1:p1")
        found = [[{"harness": "claude", "session_id": ALPHA, **pane}, None] for pane in ({}, {"pane": "w1:p1"})]
        self.assertEqual(self.ask(ASK, "claude", "", "", "alpha", "w1:p1", "beta", "w1:p2"),
                         [*found, [None, "target-name-not-found"], [None, "target-pane-unresolved"]])
        for unread in ("list", "process"):
            with self.subTest(unread=unread):
                self.assertEqual(self.ask(ASK, "claude", "", unread, "alpha", "w1:p1"),
                                 [[None, "target-observation-unavailable"]] * 2)

    def test_a_codex_whose_listener_cannot_be_read_leaves_its_thread_unknown(self):
        # No lsof answers on the fixture's Mac: the thread this window shows cannot be told.
        self.assertEqual(self.ask(ASK, "codex", BETA, ""), "absent")
        self.session("codex", ALPHA, "alpha", "w1:p1")
        self.assertEqual(self.ask(ASK, "codex", BETA, ""), "unknown")
        self.assertEqual(self.ask(ASK, "claude", BETA, ""), "absent")

    def test_a_message_reaches_the_session_its_name_or_its_window_names(self):
        alpha, beta = self.session("claude", ALPHA, "alpha", "w1:p1"), self.session("claude", BETA, "beta", "w1:p2")
        for target in ("beta", "w1:p2"):
            with self.subTest(target=target):
                code, line, error = self.run_in(alpha, "peer-steward.py", "prompt", target, f"hello by {target}")
                self.assertEqual((code, line.split()[0]), (0, "prompted=queued"), line + error)
                ref = re.search(r"\bref=([0-9a-f]{32})", line)[1]
                # A receiving tool stops claiming 1 s after its start; on a busy machine the next one takes it.
                told = dispatch.wait_for(lambda: self.run_in(beta, "peer-message.py", "context", "--to-harness", "claude",
                                                             "--to-session-id", BETA)[1], 60)
                self.assertIn(f"hello by {target}", told)
                self.assertIn(f"alpha ; ref={ref})", told)

    def test_a_reopened_window_finds_its_session_while_its_process_lives(self):
        window = self.session("claude", ALPHA, "alpha", "w1:p1")
        found = ("import json, sys, session_route_resume as R\n"
                 "print(json.dumps([R._launch_key(int(sys.argv[1]))['start'], R._wait_sid('claude', int(sys.argv[1]), 5)]))")
        self.assertEqual(self.ask(found, window.pid), [self.identity(window.pid)["pid_start"], ALPHA])
        window.kill()
        window.wait(10)
        self.assertEqual(self.ask(found, window.pid), [None, None])


class FirstInputTest(dispatch.MacTest):
    """(2) The first input of a new window: the Linux suite, its processes on the fixture's Mac."""

    def test_the_window_suite_holds_on_macos(self):
        # Among them: a prompt seals the seat's birth, the receipt binds the session that native made,
        # and another birth or another session in the same window binds nothing.
        done = subprocess.run([sys.executable, str(ROOT / "utilities/peer_opencode_home_first_input_1214.test.py"),
                               "AdmissionTest", "ServiceReceiptTest", "FirstInputGuardsTest"],
                              env={**self.env, "HEARTING_TEST_ISOLATED": "1"}, capture_output=True, text=True, timeout=120)
        self.assertEqual(done.returncode, 0, done.stderr[-3000:])
        self.assertGreaterEqual(int(re.search(r"^Ran (\d+) tests", done.stderr, re.M)[1]), 11)


class ListenerTest(unittest.TestCase):
    """A Codex window's thread is told by the loopback listener its process holds; macOS asks ``lsof``."""

    ANSWER = "p410\nf21\nd0x9c1f2a6b1d3e5f70\nn127.0.0.1:41301\nf22\nd0x9c1f2a6b1d3e5f99\nn*:8080\np77\nf5\nd0x1\nn127.0.0.1:41302\n"

    def read(self, code=0, out="", err=""):
        done = SimpleNamespace(returncode=code, stdout=out.encode(), stderr=err.encode())
        with mock.patch.object(process_row.subprocess, "run", return_value=done):
            return process_row.tcp_listeners()

    def test_a_socket_and_its_process_are_told_by_port_and_no_answer_is_no_table(self):
        self.assertEqual(self.read(out=self.ANSWER), {
            41301: (frozenset({"0x9c1f2a6b1d3e5f70"}), frozenset({410})),
            8080: (frozenset({"0x9c1f2a6b1d3e5f99"}), frozenset({410})), 41302: (frozenset({"0x1"}), frozenset({77}))})
        self.assertEqual(self.read(code=1), {})
        self.assertIsNone(self.read(code=1, err="lsof: illegal option"))
        with mock.patch.object(process_row.subprocess, "run", side_effect=subprocess.TimeoutExpired("lsof", 2)):
            self.assertIsNone(process_row.tcp_listeners())

    def test_one_observation_asks_once_and_an_unread_table_proves_nothing(self):
        table = process_row.listener_table(self.ANSWER)
        with mock.patch.object(codex.sys, "platform", "darwin"), \
             mock.patch.object(process_row, "tcp_listeners", side_effect=[table, None]) as asked:
            scan = {}
            self.assertEqual(codex._tcp_listener_snapshot(41302, scan), (frozenset({"0x1"}), frozenset({77})))
            self.assertEqual(codex._tcp_listener_snapshot(9, scan), (frozenset(), frozenset()))
            self.assertEqual(asked.call_count, 1)
            self.assertIsNone(codex._tcp_listener_snapshot(41302))


@unittest.skipUnless(shutil.which("node"), "node unavailable")
class PluginTest(dispatch.MacTest):
    """(3) The start an OpenCode plugin reports for its own process is the one Python reads."""

    PROBE = '''
const fs=require('node:fs'),path=require('node:path'),{pathToFileURL}=require('node:url');
const [root,scratch,mode]=process.argv.slice(1);
const real=fs.readFileSync;
fs.readFileSync=(file,...rest)=>{if(String(file).startsWith('/proc/'))throw Object.assign(Error('ENOENT'),{code:'ENOENT'});return real(file,...rest);};
require('node:module').syncBuiltinESMExports();
Object.defineProperty(process,'platform',{value:'darwin'});
const sent=[];
require('node:net').connect=()=>{const on={};return {on(name,call){on[name]=call;if(name==='connect')queueMicrotask(call);return this;},
  write(raw){sent.push(JSON.parse(raw));on.data?.('{}');},destroy(){}};};
require('node:module').syncBuiltinESMExports();
(async()=>{
  if(mode==='shell'){
    const plugin=(await import(pathToFileURL(path.join(scratch,'shell.mjs')))).default;
    const stop=plugin.setup({ui:{router:{current:()=>({type:'session',sessionID:'ses_a'})},slot:()=>()=>{}},
      data:{session:{status:()=>'idle',get:()=>({})},listen:()=>()=>{}}});
    await new Promise(done=>setTimeout(done,50));stop?.();
    console.log(JSON.stringify([...new Set(sent.map(row=>row.pid===process.pid&&row.start))]));
  }else{
    const text=real(path.join(root,'adapters/opencode',mode==='identity'?'tui/hearting-tui-identity.ts':'plugins/hearting-guards.js'),'utf8');
    const name=mode==='identity'?'ownLifecycle':'pendingPeerProcessIdentity';
    fs.writeFileSync(path.join(scratch,mode+'.mjs'),text+`\\nexport {${name} as own};\\n`);
    const {own}=await import(pathToFileURL(path.join(scratch,mode+'.mjs')));
    console.log(JSON.stringify([own()?.pid===process.pid&&own()?.start]));
  }
})().catch(error=>{console.error(error.stack);process.exitCode=1;});
'''

    def report(self, mode, **env):
        done = subprocess.run([shutil.which("node"), "-e", self.PROBE, str(self.tree), str(self.root), mode],
                              env={**self.env, "HOME": str(self.root), "AGENT_HOME": str(self.tree), **env},
                              capture_output=True, text=True, timeout=30)
        self.assertEqual(done.returncode, 0, done.stderr)
        return json.loads(done.stdout.splitlines()[-1])

    def setUp(self):
        super().setUp()
        # The installed tree, with a reader that answers as `ps` does there: this machine's differs.
        self.tree = self.root / "tree"
        for part in ("adapters", "core", "capabilities", "roles", "hooks", "tools"):
            (self.tree / part).parent.mkdir(exist_ok=True)
            (self.tree / part).symlink_to(ROOT / part)
        self.reader = self.tree / "utilities/session-shell/process-row.cjs"
        self.reader.parent.mkdir(parents=True)
        self.reader.write_text("exports.processRow=pid=>pid===process.pid?{pid,start:'1796806301',parent:1}:null;\n")
        shutil.copy(ROOT / "adapters/opencode/tui/hearting-session-shell.js", self.root / "shell.mjs")

    def test_each_plugin_names_its_own_process(self):
        for mode in ("shell", "identity", "guards"):
            with self.subTest(plugin=mode):
                self.assertEqual(self.report(mode, HEARTING_SHELL_SOCKET=str(self.root / "s"), HEARTING_SHELL_TOKEN="t",
                                             HEARTING_SHELL_PROCESS_ROW=str(self.reader)), ["1796806301"])

    def test_the_shells_plugin_without_a_reader_reports_nothing_and_opencode_goes_on(self):
        self.assertEqual(self.report("shell", HEARTING_SHELL_SOCKET=str(self.root / "s"), HEARTING_SHELL_TOKEN="t"), [])


if __name__ == "__main__":
    unittest.main()
