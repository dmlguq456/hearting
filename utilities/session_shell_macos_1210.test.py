"""The macOS session shell, second pass (12-10).

Claude Code's own ``procStart`` on macOS, one ``ps`` per request, the same input as the rule
for a session's reporter, process_row's edges, and Linux answering as it did before #2235.
The macOS samples are the values measured on the person's Mac (MACOS-FACTS-1209, 12-10).
"""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
import importlib.util
import json
from pathlib import Path
import struct
import subprocess
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "utilities"), str(ROOT / "utilities/session-shell"), str(ROOT / "tools")]
_spec = importlib.util.spec_from_file_location("process_row_samples_1210", ROOT / "utilities/process_row.test.py")
samples = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(samples)
import claude_process_identity
import pane_ownership
import process_row
import pty_owner
import session_shell
from fleet.collectors import claude as fleet_claude

# Claude Code's procStart on the Mac and the kernel's start second for the same process (12-10).
MAC_RECORD, MAC_START = "Wed Dec  9 08:51:41 2026", "1796806301"
TWO_DIGIT_DAY = ("Thu Dec 10 01:16:05 2026", "1796865365")
OTHER_FORMS = ("", "1796806301000", "2026-12-09T08:51:41Z", "Wed Dec  9 08:51:41 2026 UTC",
               "Thu Dec  9 08:51:41 2026", "Wed Dec 32 08:51:41 2026", "wed dec  9 08:51:41 2026",
               "Wed Dec  9 8:51:41 2026", "Wed Dec 09 08:51:41 26")
# (recorded, start, the same start on macOS?)
CASES = ((MAC_RECORD, MAC_START, True), (*TWO_DIGIT_DAY, True), (MAC_RECORD, "1796806302", False),
         (MAC_RECORD, "1796806300", False), (MAC_START, MAC_START, True),
         *((form, MAC_START, False) for form in OTHER_FORMS))
SID = "00000000-0000-4000-8000-0000000000a1"


def darwin():
    return mock.patch.object(process_row.sys, "platform", "darwin")


def linux():
    return mock.patch.object(process_row.sys, "platform", "linux")


def private(path: Path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value))
    path.chmod(0o600)


class StartJudgmentTest(unittest.TestCase):
    """(1) One judgment: Claude Code's macOS procStart names the same second as the start token."""

    def test_on_macos_the_lstart_text_names_the_same_second(self):
        with darwin():
            for recorded, start, same in CASES:
                with self.subTest(recorded=recorded, start=start):
                    self.assertIs(process_row.same_start(recorded, start), same)
                    self.assertIs(process_row.same_start(start, recorded), same)
        self.assertEqual(process_row.lstart_seconds(MAC_RECORD), MAC_START)
        self.assertEqual(process_row.lstart_seconds(TWO_DIGIT_DAY[0]), TWO_DIGIT_DAY[1])

    def test_on_linux_only_the_same_value_is_the_same_start(self):
        with linux():
            for recorded, start, _same in CASES:
                self.assertIs(process_row.same_start(recorded, start), recorded == start)
            for value in (None, 0, "0", "", "123", 123):
                self.assertIs(process_row.same_start(value, value), True)
            self.assertIs(process_row.same_start(123, "123"), False)

    @unittest.skipUnless(samples.NODE, "the session shell host's Node")
    def test_the_host_judges_as_python_does(self):
        script = ("const cases=JSON.parse(process.argv[2]);console.log(JSON.stringify(cases.map(([r,s])=>"
                  "[m.sameStart(r,s,'darwin'),m.sameStart(r,s,'linux')])))")
        answers = samples.node(script, json.dumps([[r, s] for r, s, _ in CASES]))
        for (recorded, start, same), (on_mac, on_linux) in zip(CASES, answers):
            self.assertEqual((on_mac, on_linux), (same, recorded == start), (recorded, start))


class FourPlacesTest(unittest.TestCase):
    """(1) The four known places read Claude Code's own record the same way."""

    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix="claude-home-", dir="/tmp")
        self.addCleanup(directory.cleanup)
        self.home = Path(directory.name)

    def judged(self, place):
        """Each case on macOS and on Linux: (macOS answer, Linux answer)."""
        answers = []
        for recorded, start, _same in CASES:
            with darwin():
                on_mac = place(recorded, start)
            with linux():
                on_linux = place(recorded, start)
            answers.append((on_mac, on_linux))
        return answers

    def expect(self, answers):
        self.assertEqual(answers, [(same, recorded == start) for recorded, start, same in CASES])

    def test_claude_process_identity_session_record(self):
        # utilities/claude_process_identity.py `_native_session_observation`
        def place(recorded, start):
            private(self.home / "sessions" / "82651.json", {"pid": 82651, "procStart": recorded, "sessionId": SID})
            sid, valid = claude_process_identity._native_session_observation(self.home, "82651", start)
            return sid == SID and valid is True
        self.expect(self.judged(place))

    def test_claude_process_identity_supervisor_lock(self):
        # utilities/claude_process_identity.py `_supervisor_lock_names` (Claude Code's daemon.lock)
        def place(recorded, start):
            private(self.home / "daemon.lock", {"pid": 82651, "procStart": recorded})
            return claude_process_identity._supervisor_lock_names(self.home, "82651", start)
        self.expect(self.judged(place))

    def test_fleet_claude_registry_claim(self):
        # tools/fleet/collectors/claude.py `_current_identity`: the record's session is claimed
        # and it is this process's current one only for the same start.
        def place(recorded, start):
            sess = SimpleNamespace(pid=82651, proc_start=start, session_id=None, cwd=None)
            record = {"pid": 82651, "procStart": recorded, "sessionId": SID, "cwd": None}
            sid, evidence = fleet_claude._current_identity(sess, str(self.home), record)
            claimed = evidence["claims"].get("registry") == SID
            self.assertEqual(sid == SID, claimed)
            return claimed
        self.expect(self.judged(place))

    def test_the_hosts_turn_record_reads_through_the_judgment(self):
        # utilities/session-shell/host.cjs `readTurnRecord`: Node's sameStart (judged alike above);
        # session_shell_pty.test.py runs it for real on the macOS path with Claude's lstart record.
        text = (ROOT / "utilities/session-shell/host.cjs").read_text()
        self.assertIn("!processRows.sameStart(String(value.procStart??''),String(native.start))", text)
        self.assertNotIn("String(value.procStart??'')!==String(native.start)", text)


@unittest.skipUnless(samples.NODE, "the session shell host's Node")
class OneReadingTest(unittest.TestCase):
    """(2) A reading asks `ps` once for the pids asked together, and never outlives its request."""

    def test_a_request_asks_ps_once(self):
        out = samples.node(
            "const calls=[];const line=(pid,start)=>pid+'   501 82650 S+   16/3 Wed Dec  9 07:30:'+start+' 2026';"
            "const ps=pids=>{calls.push(pids);return pids.map(pid=>line(pid,String(pid%60).padStart(2,'0'))).join('\\n');};"
            "const rows=m.reading({platform:'darwin',ps,uid:501});"
            "rows.prefetch([82651,82652,82651,1,0,null]);"
            "const first=[rows.row(82651),rows.row(82652),rows.row(82651)].map(r=>r&&r.start);"
            "const later=rows.row(82653)&&rows.row(82653).start;rows.row(82653);"
            "const fresh=m.reading({platform:'darwin',ps,uid:501});fresh.row(82651);"
            "console.log(JSON.stringify({calls,first,later}))")
        self.assertEqual(out["calls"], [[82651, 82652], [82653], [82651]])
        self.assertEqual(out["first"], ["1796801431", "1796801432", "1796801431"])  # 07:30:31, :32
        self.assertEqual(out["later"], "1796801433")

    def test_linux_reads_proc_at_every_question(self):
        # No reading is kept on Linux: the same answer as a fresh /proc read, as before.
        out = samples.node(
            "const rows=m.reading();const a=rows.row(process.pid),b=rows.row(process.pid);"
            "console.log(JSON.stringify([a,b,m.processRow(process.pid)]))")
        self.assertEqual(out[0], out[1])
        self.assertEqual(out[0], out[2])


@unittest.skipUnless(samples.NODE, "the session shell host's Node")
class SameInputTest(unittest.TestCase):
    """(3) A reporter and the session's root read the same input device, as on Linux."""

    LSOF = {"same": "p10\nf0\ntCHR\nn/dev/ttys003\np20\nf0\ntCHR\nn/dev/ttys003\n",
            "other terminal": "p10\nf0\ntCHR\nn/dev/ttys003\np20\nf0\ntCHR\nn/dev/ttys004\n",
            "pipe": "p10\nf0\ntPIPE\nn->0x5f1c\np20\nf0\ntCHR\nn/dev/ttys003\n",
            "null device": "p10\nf0\ntCHR\nn/dev/null\np20\nf0\ntCHR\nn/dev/ttys003\n",
            "one unread": "p20\nf0\ntCHR\nn/dev/ttys003\n",
            "nothing": ""}

    def test_macos_compares_fd_0_with_one_lsof(self):
        script = ("const outputs=JSON.parse(process.argv[2]),answers={};let calls=[];"
                  "for(const [name,text] of Object.entries(outputs)){"
                  " const rows=m.reading({platform:'darwin',uid:501,lsof:pids=>{calls.push(pids);return text;}});"
                  " answers[name]=rows.sameTerminal(10,20);}"
                  "const failing=m.reading({platform:'darwin',uid:501,lsof:()=>{throw Error('lsof: exit 1');}});"
                  "answers.failed=failing.sameTerminal(10,20);"
                  "console.log(JSON.stringify({answers,calls}))")
        out = samples.node(script, json.dumps(self.LSOF))
        self.assertEqual(out["answers"], {"same": True, "other terminal": False, "pipe": False, "null device": False,
                                          "one unread": False, "nothing": False, "failed": False})
        self.assertEqual(out["calls"], [[10, 20]] * len(self.LSOF))

    @unittest.skipUnless(sys.platform.startswith("linux"), "Linux /proc")
    def test_linux_keeps_its_fd_0_rule(self):
        children = [subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"], stdin=stdin)
                    for stdin in (subprocess.DEVNULL, subprocess.PIPE)]
        for child in children:
            self.addCleanup(child.wait)
            self.addCleanup(child.kill)
        self.addCleanup(children[1].stdin.close)
        pids = [os.getpid(), *(c.pid for c in children), 4199999]

        def old(pid, root):  # host.cjs sameTerminal before #2235, in Python
            try:
                a, b = os.stat(f"/proc/{pid}/fd/0"), os.stat(f"/proc/{root}/fd/0")
            except OSError:
                return False
            import stat as st
            return st.S_ISCHR(a.st_mode) and st.S_ISCHR(b.st_mode) and a.st_rdev == b.st_rdev
        out = samples.node("const p=JSON.parse(process.argv[2]),r=m.reading();"
                           "console.log(JSON.stringify(p.map(a=>p.map(b=>r.sameTerminal(a,b)))))", json.dumps(pids))
        self.assertEqual(out, [[old(a, b) for b in pids] for a in pids])


# The macOS tools as measured on the Mac (12-10), standing in for `child_process` in a Node script:
# `ps -p` prints nothing at all when one pid is 100000 or more; `lsof` without `-b` stats every mount
# first, so with a network mount stalled it gets nothing in its time. Each call is recorded.
MAC_TOOLS = r"""
const cp=require('node:child_process'),calls=[],stalled=process.argv[2]==='stalled';
const rows={82651:'82651   501 82650 S+   16/0 Wed Dec  9 18:32:23 2026',82650:'82650   501 82649 Ss   16/0 Wed Dec  9 18:32:20 2026'};
function answer(file,args){
  calls.push([file,...args]);
  if(file==='/bin/ps'){
    const pids=args[args.indexOf('-p')+1].split(',').map(Number);
    if(pids.some(pid=>pid>=100000))throw Object.assign(Error('ps: process id too large: 100000'),{stdout:'',status:1});
    return pids.map(pid=>rows[pid]).filter(Boolean).join('\n')+'\n';
  }
  if(file==='/usr/sbin/lsof'){
    if(stalled&&!args.includes('-b'))throw Object.assign(Error('spawnSync /usr/sbin/lsof ETIMEDOUT'),{stdout:'',code:'ETIMEDOUT'});
    const pids=args[args.indexOf('-p')+1].split(',');
    return pids.map(pid=>'p'+pid+'\nf0\ntCHR\nn/dev/ttys000').join('\n')+'\n';
  }
  throw Error('unexpected tool '+file);
}
cp.execFileSync=(file,args)=>answer(file,args);
cp.execFile=(file,args,options,callback)=>{let out='',error=null;try{out=answer(file,args);}catch(e){error=e;out=e.stdout||'';}
  setTimeout(()=>callback(error,out,''),5);return {kill(){}};};
"""


@unittest.skipUnless(samples.NODE, "the session shell host's Node")
class MacToolsTest(unittest.TestCase):
    """12-10 on the Mac: a stalled network mount must not stop `lsof`; a pid past macOS's must not cost the others."""

    def run_mac(self, body, mode="normal"):
        return samples.node(MAC_TOOLS + body, mode)

    def test_lsof_reads_fd_0_without_statting_mounts(self):
        # Without `-b` the stalled mount takes the whole time and the same terminal reads as "no".
        out = self.run_mac("const r=m.reading({platform:'darwin',uid:501});"
                           "console.log(JSON.stringify({same:r.sameTerminal(82651,82650),"
                           "lsof:calls.filter(c=>c[0]==='/usr/sbin/lsof')}))", "stalled")
        self.assertIs(out["same"], True)
        self.assertEqual(out["lsof"], [["/usr/sbin/lsof", "-b", "-w", "-a", "-p", "82651,82650", "-d", "0", "-F", "ptn"]])

    def test_a_pid_past_macos_pids_does_not_cost_the_others(self):
        out = self.run_mac("const r=m.reading({platform:'darwin',uid:501});r.prefetch([82651,100000,82650]);"
                           "console.log(JSON.stringify({rows:[r.row(82651),r.row(100000),r.row(82650)],"
                           "ps:calls.filter(c=>c[0]==='/bin/ps').map(c=>c[c.indexOf('-p')+1])}))")
        self.assertEqual(out["rows"], [{"pid": 82651, "start": "1796841143", "parent": 82650}, None,
                                       {"pid": 82650, "start": "1796841140", "parent": 82649}])
        self.assertEqual(out["ps"], ["82651,82650"])

    def test_reading_ahead_asks_the_same_tools_the_same_way(self):
        # `ready` (a request's read ahead) runs the same `ps` and `lsof -b -w` without holding the loop.
        out = self.run_mac("const r=m.reading({platform:'darwin',uid:501});"
                           "(async()=>{await r.ready([82651,2147483647,82650],[82651,82650]);const before=calls.length;"
                           "console.log(JSON.stringify({rows:[r.row(82651),r.row(2147483647)],same:r.sameTerminal(82651,82650),"
                           "calls,after:calls.length-before}));})()", "stalled")
        self.assertEqual(out["rows"], [{"pid": 82651, "start": "1796841143", "parent": 82650}, None])
        self.assertIs(out["same"], True)
        self.assertEqual(sorted(out["calls"]), [
            ["/bin/ps", "-o", "pid=,uid=,ppid=,stat=,tdev=,lstart=", "-p", "82651,82650"],
            ["/usr/sbin/lsof", "-b", "-w", "-a", "-p", "82651,82650", "-d", "0", "-F", "ptn"]])
        self.assertEqual(out["after"], 0)

    def test_reading_ahead_leaves_the_event_loop_free_and_asks_nothing_again(self):
        # A tool that takes 300 ms: timers keep running meanwhile, and the request's own questions
        # afterwards are answered from what was read ahead.
        out = samples.node(
            "let ticks=0,sync=0;const timer=setInterval(()=>ticks++,10);"
            "const slow=text=>new Promise(r=>setTimeout(()=>r(text),300));"
            "const r=m.reading({platform:'darwin',uid:501,ps:()=>{sync++;return '';},lsof:()=>{sync++;return '';},"
            "psLater:p=>slow(p.map(pid=>pid+'   501 82650 S+   16/0 Wed Dec  9 18:32:23 2026').join('\\n')),"
            "lsofLater:p=>slow(p.map(pid=>'p'+pid+'\\nf0\\ntCHR\\nn/dev/ttys000').join('\\n'))});"
            "(async()=>{await r.ready([82651,82652],[82651,82652]);clearInterval(timer);"
            "console.log(JSON.stringify({ticks,rows:[r.row(82651)&&r.row(82651).start,r.row(82652)&&r.row(82652).start],"
            "same:r.sameTerminal(82651,82652),sync}));})()")
        self.assertGreaterEqual(out["ticks"], 15)
        self.assertEqual(out["rows"], ["1796841143", "1796841143"])
        self.assertEqual((out["same"], out["sync"]), (True, 0))

    def test_a_tool_that_ignores_sigterm_frees_its_request_and_is_killed(self):
        # A wait the kernel does not interrupt (a stalled mount) can outlast SIGTERM: half a second past
        # the 2 s the request goes on without it, and the tool is sent SIGKILL.
        with tempfile.TemporaryDirectory(prefix="tool-", dir="/tmp") as directory:
            pidfile = os.path.join(directory, "pid")
            code = ("import os,signal,sys,time;signal.signal(signal.SIGTERM,signal.SIG_IGN);"
                    "open(sys.argv[1],'w').write(str(os.getpid()));time.sleep(20)")
            out = samples.node("const t=Date.now();m.toolOutputLater(process.argv[2],['-c',process.argv[3],process.argv[4]])"
                               ".then(text=>console.log(JSON.stringify({text,ms:Date.now()-t})))",
                               sys.executable, code, pidfile)
            self.assertEqual(out["text"], "")
            self.assertGreaterEqual(out["ms"], 2000)
            self.assertLess(out["ms"], 3500)
            pid = int(Path(pidfile).read_text())
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                try:
                    os.kill(pid, 0)
                except ProcessLookupError:
                    break
                time.sleep(0.05)
            else:
                os.kill(pid, 9)
                self.fail("the tool was left running past its time")

    def test_linux_reads_nothing_ahead(self):
        out = samples.node("const cp=require('node:child_process');let calls=0;const run=cp.execFile;"
                           "cp.execFile=(...a)=>{calls++;return run(...a);};const r=m.reading({platform:'linux'});"
                           "(async()=>{await r.ready([process.pid],[process.pid,process.ppid]);"
                           "console.log(JSON.stringify({calls,row:r.row(process.pid)}));})()")
        self.assertEqual(out["calls"], 0)
        self.assertEqual(out["row"]["pid"] > 1, True)


def procargs_raw(path: bytes, words, env=(b"HOME=/Users/u",)):
    """KERN_PROCARGS2 with the executable path padded to the 8-byte boundary, as XNU lays it out."""
    padding = -(len(path) + 1) % 8
    return (struct.pack("=i", len(words)) + path + b"\0" + b"\0" * padding
            + b"".join(word + b"\0" for word in words) + b"".join(entry + b"\0" for entry in env)
            + b"\0" + b"executable_path=" + path + b"\0")


class EdgesTest(unittest.TestCase):
    """(4) process_row at its edges (review 🟡4 · 5)."""

    def test_an_empty_first_argument_stays_the_first_word(self):
        for length in range(1, 18):
            path = b"/" + b"p" * (length - 1)
            for words in ([b"", b"x"], [b"python3", b"", b"y"], [b"claude"]):
                with self.subTest(length=length, words=words):
                    self.assertEqual(process_row.procargs_parts(procargs_raw(path, words)),
                                     (words, [b"HOME=/Users/u"]))

    def test_a_pid_past_pid_t_is_unread_not_cut_to_another(self):
        # ctypes would cut 2**32+123 to 123, another process; such a pid is None before any call.
        fake = samples.FakeDarwin(rows={123: samples.bsdinfo(pid=123)},
                                  arguments={123: samples.procargs([b"other"], [b"SECRET=1"])},
                                  children={123: [124]})
        calls = []
        for name in ("proc_pidinfo", "sysctl", "proc_listchildpids"):
            original = getattr(fake, name)
            setattr(fake, name, lambda *args, original=original, name=name: calls.append(name) or original(*args))
        with fake.installed():
            for pid in (2**31, 2**32 + 123, 2**63):
                with self.subTest(pid=pid):
                    for read in (process_row.row, process_row.argv, process_row.environ, process_row.children):
                        self.assertIsNone(read(pid))
            self.assertEqual(process_row.argv(123), [b"other"])
        self.assertEqual(calls, ["sysctl", "sysctl"])

    def test_a_child_list_that_failed_or_names_no_process_is_unread(self):
        fake = samples.FakeDarwin(rows={82651: samples.bsdinfo()}, children={82651: "fail", 82652: [], 82653: [82654]})
        with fake.installed():
            self.assertIsNone(process_row.children(82651))       # 0 with errno set
            self.assertIsNone(process_row.children(82699))       # no such process (0, errno 0)
            self.assertEqual(process_row.children(82652), set())  # a process with no children
            self.assertEqual(process_row.children(82653), {82654})


# The readers before #2235 (main a45e65a63), for the Linux answers that must not change.
def old_session_process(pid):
    if type(pid) is not int or pid <= 1:
        return None
    try:
        directory = Path("/proc") / str(pid)
        info = directory.stat()
        body = (directory / "stat").read_text().rsplit(") ", 1)[1].split()
        if body[0] in ("Z", "X") or info.st_uid != os.getuid():
            return None
        return {"pid": pid, "start": body[19], "parent": int(body[1]), "uid": info.st_uid}
    except (OSError, ValueError, IndexError):
        return None


def old_pane_process(pid):
    try:
        pid = int(pid)
        path = Path(f"/proc/{pid}")
        fields = (path / "stat").read_text().rsplit(")", 1)[1].split()
        if fields[0] in {"Z", "X"} or path.stat().st_uid != os.getuid():
            return None
        return (pid, int(fields[1]), int(fields[2]), int(fields[4]), int(fields[5]), fields[19])
    except (OSError, ValueError, IndexError, TypeError):
        return None


def old_registered_worker(pid):
    try:
        raw = Path(f"/proc/{int(pid)}/environ").read_bytes()
    except (OSError, ValueError, TypeError):
        return True
    env = {}
    for item in raw.split(b"\0"):
        key, sep, value = item.partition(b"=")
        if sep:
            env[key.decode("utf-8", "replace")] = value.decode("utf-8", "replace")
    return env.get("AGENT_SESSION_ROLE") == "worker" or any(env.get(name) for name in pane_ownership._WORKER_ENV)


def old_cmdline(pid):
    try:
        return Path(f"/proc/{pid}/cmdline").read_bytes().split(b"\0")
    except OSError:
        return None


def old_birth(pid):
    if type(pid) is not int or pid <= 1:
        raise ValueError("unsafe child pid")
    with open(f"/proc/{pid}/stat") as handle:
        return handle.read().rsplit(") ", 1)[1].split()[19]


def outcome(call, pid):
    try:
        return ("value", call(pid))
    except ValueError:
        return ("ValueError",)
    except OSError:  # FileNotFoundError before, ProcessLookupError now: both an unread process
        return ("OSError",)


OLD_NODE_ROW = r"""function old(pid){if(!Number.isSafeInteger(pid)||pid<=1)return null;try{
const st=fs.statSync(`/proc/${pid}`),text=fs.readFileSync(`/proc/${pid}/stat`,'utf8');
const fields=text.slice(text.lastIndexOf(') ')+2).trim().split(/\s+/);
if(st.uid!==process.getuid()||['Z','X'].includes(fields[0]))return null;
return {pid,start:fields[19],parent:Number(fields[1])};}catch{return null;}}"""


@unittest.skipUnless(sys.platform.startswith("linux"), "Linux /proc")
class LinuxUnchangedTest(unittest.TestCase):
    """(5) Linux answers as before #2235: self, parent, a zombie, an ended pid, another user's, pid 1 …"""

    @classmethod
    def setUpClass(cls):
        cls.live = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"],
                                    env=dict(os.environ, AGENT_DISPATCH_CHILD="1"))
        cls.zombie = subprocess.Popen([sys.executable, "-c", "pass"])
        ended = subprocess.Popen([sys.executable, "-c", "pass"])
        ended.wait()
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            try:
                if Path(f"/proc/{cls.zombie.pid}/stat").read_text().rsplit(")", 1)[1].split()[0] == "Z":
                    break
            except OSError:
                break
            time.sleep(0.02)
        other = next((int(name) for name in sorted(os.listdir("/proc"), key=lambda n: (len(n), n))
                      if name.isdigit() and int(name) > 2 and os.stat(f"/proc/{name}").st_uid != os.getuid()), None)
        cls.pids = {"self": os.getpid(), "parent": os.getppid(), "worker env": cls.live.pid,
                    "zombie": cls.zombie.pid, "ended": ended.pid, "pid 1": 1, "pid 2": 2,
                    **({"other user": other} if other else {}),
                    "0": 0, "-1": -1, "past pid_t": 2**31, "far past": 2**32 + 5, "text": "12", "none": None,
                    "bool": True}

    @classmethod
    def tearDownClass(cls):
        cls.live.kill()
        cls.live.wait()
        cls.zombie.wait()

    def test_the_zombie_is_one(self):
        self.assertEqual(process_row.row(self.zombie.pid)["state"], "Z")

    def test_each_reader_answers_as_before(self):
        for label, pid in self.pids.items():
            with self.subTest(label, pid=pid):
                self.assertEqual(session_shell.process(pid), old_session_process(pid))
                self.assertEqual(pane_ownership._process(pid), old_pane_process(pid))
                self.assertEqual(pane_ownership._registered_worker(pid), old_registered_worker(pid))
                self.assertEqual(outcome(pty_owner.birth, pid), outcome(old_birth, pid))
                if type(pid) is int:
                    self.assertEqual(process_row.argv(pid), old_cmdline(pid))

    @unittest.skipUnless(samples.NODE, "the session shell host's Node")
    def test_the_host_answers_as_before(self):
        pids = [pid for pid in self.pids.values() if type(pid) is int]
        out = samples.node("const fs=require('fs');" + OLD_NODE_ROW + "const p=JSON.parse(process.argv[2]);"
                           "console.log(JSON.stringify(p.map(pid=>[m.processRow(pid),old(pid)])))", json.dumps(pids))
        for pid, (new, old) in zip(pids, out):
            self.assertEqual(new, old, pid)


if __name__ == "__main__":
    unittest.main()
