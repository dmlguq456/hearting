"""A folder whose path cannot be read still starts the native in the shell (12-11).

On a macOS network mount ``getcwd()`` answers EPERM, and a removed folder answers ENOENT. The native
child set ``PWD=os.getcwd()`` before its exec and ended with 127, so the person had no CLI at all; the
host's ``process.cwd()`` throws there as well and would drop the panel. A native child that fails before
its exec now hands the window to the original CLI. Private real PTYs, isolated state, no model.
"""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
from pathlib import Path
import fcntl
import importlib.util
import json
import pty
import select
import struct
import subprocess
import tempfile
import termios
import time
import unittest

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('unreadable_cwd_fixture', ROOT/'utilities/session_shell_pty.test.py')
fixture = importlib.util.module_from_spec(spec); sys.modules[spec.name] = fixture; spec.loader.exec_module(fixture)

# Every Python process of the window (the owner, its native child, the backends, the native) loads this.
SITE = r"""
import errno, os
if os.environ.get('UNREADABLE_PY') == '1':
    def _unreadable(*_):
        raise PermissionError(errno.EPERM, 'Operation not permitted')
    os.getcwd = os.getcwdb = _unreadable
if os.environ.get('UNREADABLE_EXEC') == '1':
    _owner, _execvpe = os.getpid(), os.execvpe
    def _forked_execvpe(file, args, env):
        if os.getpid() != _owner:
            raise PermissionError(errno.EACCES, 'injected: the native child cannot exec')
        return _execvpe(file, args, env)
    os.execvpe = _forked_execvpe
if os.environ.get('UNREADABLE_DIRS'):
    import tempfile
    _mkdtemp = tempfile.mkdtemp
    def _recorded(*args, **kwargs):
        made = _mkdtemp(*args, **kwargs)
        if os.path.basename(made).startswith('hearting-shell-'):
            with open(os.environ['UNREADABLE_DIRS'], 'a') as out: out.write(made + '\n')
        return made
    tempfile.mkdtemp = _recorded
"""

# The host's failures and the folder its status read names.
PRELOAD = r"""
const fs=require('node:fs');
if(process.argv.some(a=>a.endsWith('/session-shell/host.cjs'))){
  const note=value=>fs.appendFileSync(process.env.UNREADABLE_LOG,JSON.stringify(value)+'\n');
  if(process.env.UNREADABLE_NODE==='1')process.cwd=()=>{const e=new Error('EPERM: operation not permitted, uv_cwd');e.code='EPERM';e.syscall='uv_cwd';throw e;};
  for(const event of ['uncaughtException','unhandledRejection'])process.on(event,e=>note({failure:String(e&&e.stack||e)}));
  const cp=require('node:child_process'),spawn=cp.spawn;
  cp.spawn=function(...args){
    const child=spawn.apply(this,args),end=child.stdin&&child.stdin.end;
    if(end)child.stdin.end=function(chunk,...rest){
      try{const asked=JSON.parse(String(chunk));if(asked.op==='status')note({status:asked.cwd});}catch{}
      return end.call(this,chunk,...rest);};
    return child;};
}
"""

# A native that says where it ran and, inside the shell, reports its session as Claude's start callback does.
NATIVE = r"""
import json,os,socket,sys,termios,time,tty
from pathlib import Path
sid=sys.argv[1];shell=os.environ.get('HEARTING_SHELL_SOCKET')
with open(os.environ['UNREADABLE_RECORD'],'a') as out:
    out.write(json.dumps({'pid':os.getpid(),'in_shell':bool(shell),'pwd':os.environ.get('PWD')})+'\n')
tty.setraw(0,when=termios.TCSANOW)
if shell:
    start=open('/proc/self/stat').read().rsplit(') ',1)[1].split()[19]
    registry=Path(os.environ['CLAUDE_CONFIG_DIR'])/'sessions'/(str(os.getpid())+'.json')
    registry.parent.mkdir(parents=True,exist_ok=True)
    registry.write_text(json.dumps({'pid':os.getpid(),'procStart':start,'sessionId':sid,'status':'idle'}))
    with socket.socket(socket.AF_UNIX) as channel:
        channel.settimeout(5);channel.connect(shell)
        channel.sendall((json.dumps({'op':'event','event':'start','harness':'claude','sid':sid,'pid':os.getpid(),'start':start,
            'token':os.environ['HEARTING_SHELL_TOKEN'],'seq':time.monotonic_ns()//1000})+'\n').encode());channel.recv(8192)
os.write(1,b'NATIVE_READY\r\n')
data=b''
while b'\r' not in data:
    chunk=os.read(0,65536)
    if not chunk:break
    data+=chunk
os.write(1,b'NATIVE_DONE\r\n')
"""


class UnreadableFolderTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        fixture.SessionShellPTYTest.setUpClass.__func__(cls)
        cls.site = cls.root/'site'; cls.site.mkdir()
        (cls.site/'sitecustomize.py').write_text(SITE)
        cls.preload = cls.root/'unreadable.cjs'; cls.preload.write_text(PRELOAD)
        cls.native = cls.root/'unreadable-native.py'; cls.native.write_text(NATIVE)

    def start(self, *, folder=None, pwd=None, removed=False, python=False, node=False, exec_fails=False, executable=None):
        """Run entry.py in a private PTY; returns (exit code, native rows, host log rows, session directories)."""
        case = self.root/self._testMethodName; case.mkdir(mode=0o700)
        record, log, dirs = case/'native.jsonl', case/'host.jsonl', case/'dirs'
        folder = case/'gone' if removed else (folder or self.project)
        if removed: folder.mkdir()
        sid = 'unreadable-'+self._testMethodName
        now = time.time(); key = 'claude\0'+sid
        cache = Path(self.env['XDG_STATE_HOME'])/'hearting/human-waits'; cache.mkdir(mode=0o700, parents=True, exist_ok=True)
        (cache/'projection.json').write_text(json.dumps({'schema_version':3,'observed_at':now,'items':[],'by_session':{},'total':0,
            'older':0,'complete':True,'route_panels':{key:[]},'route_status':{key:''},'route_sessions':{key:now}}))
        (cache/'projection.json').chmod(0o600)
        env = dict(self.env, TERM='xterm-256color', PWD=str(pwd or folder), NODE_OPTIONS='--require='+str(self.preload),
                   PYTHONPATH=os.pathsep.join(filter(None, [str(self.site), self.env.get('PYTHONPATH')])),
                   UNREADABLE_RECORD=str(record), UNREADABLE_LOG=str(log), UNREADABLE_DIRS=str(dirs),
                   UNREADABLE_PY='1' if python else '', UNREADABLE_NODE='1' if node else '',
                   UNREADABLE_EXEC='1' if exec_fails else '')
        native = [str(executable)] if executable else [sys.executable, str(self.native), sid]
        command = [sys.executable, str(ROOT/'utilities/session-shell/entry.py'), 'claude', *native]
        if removed:  # The shell runs the launcher from a folder removed under it (getcwd: ENOENT, for Python and Node alike).
            command = ['/bin/sh', '-c', 'rmdir -- "$0" && exec "$@"', str(folder), *command]
        master, slave = pty.openpty()
        fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack('HHHH', 30, 130, 0, 0))
        child = None; raw = bytearray()
        def rows(path):
            return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []
        def drain(until, ready):
            while time.monotonic() < until and not ready():
                if select.select([master], [], [], .05)[0]:
                    try: data = os.read(master, 65536)
                    except OSError: return
                    if not data: return
                    raw.extend(data)
                if child.poll() is not None: return
        try:
            child = subprocess.Popen(command, env=env, cwd=folder, stdin=slave, stdout=slave, stderr=slave,
                                     start_new_session=True, preexec_fn=lambda: fcntl.ioctl(0, termios.TIOCSCTTY, 0))
            os.close(slave); slave = None
            drain(time.monotonic()+20, lambda: b'NATIVE_READY' in raw)
            # Inside the shell: wait for the host's status read (after the session is bound) or its failure.
            if any(row['in_shell'] for row in rows(record)):
                drain(time.monotonic()+20, lambda: any('status' in row or 'failure' in row for row in rows(log)))
            if child.poll() is None: os.write(master, b'done\r')
            drain(time.monotonic()+15, lambda: False)
            child.wait(timeout=10)
            return child.returncode, rows(record), rows(log), dirs.read_text().split() if dirs.exists() else []
        finally:
            if child is not None and child.poll() is None:
                from fixture_processes import reap
                reap(str(case)); child.wait(timeout=5)
            os.close(master)
            if slave is not None: os.close(slave)
            self.output = raw.decode(errors='replace')

    def assert_in_shell(self, result, *, pwd, status):
        code, natives, log, dirs = result
        self.assertEqual(code, 0, self.output[-2000:])
        self.assertEqual([(row['in_shell'], row['pwd']) for row in natives], [(True, pwd)], self.output[-2000:])
        self.assertEqual([row for row in log if 'failure' in row], [])
        self.assertEqual([row['status'] for row in log if 'status' in row][:1], [status], log)
        self.assertEqual([path for path in dirs if os.path.exists(path)], [])

    def test_a_readable_folder_starts_as_before(self):
        self.assert_in_shell(self.start(), pwd=str(self.project), status=str(self.project))

    def test_a_removed_folder_starts_the_native_in_the_shell(self):
        # PWD still names the removed folder: nothing is the same folder, so the host's reads have none.
        result = self.start(removed=True)
        self.assert_in_shell(result, pwd=str(self.root/self._testMethodName/'gone'), status='')

    def test_an_unreadable_folder_starts_the_native_and_reads_with_its_pwd(self):
        # The macOS network mount: getcwd answers EPERM in every Python and Node process of the window.
        self.assert_in_shell(self.start(python=True, node=True), pwd=str(self.project), status=str(self.project))

    def test_the_host_alone_failing_to_read_its_folder_keeps_the_panel(self):
        self.assert_in_shell(self.start(node=True), pwd=str(self.project), status=str(self.project))

    def test_a_pwd_naming_another_folder_is_not_taken_for_this_one(self):
        # The native gets the PWD it would get without the shell; the host's reads have no folder.
        result = self.start(python=True, node=True, pwd=self.root)
        self.assert_in_shell(result, pwd=str(self.root), status='')

    def test_a_native_child_that_cannot_exec_hands_the_window_to_the_original_cli(self):
        code, natives, log, dirs = self.start(exec_fails=True)
        self.assertEqual(code, 0, self.output[-2000:])
        # The original CLI ran once, outside the shell, in the launcher's own process (exec in place).
        self.assertEqual([(row['in_shell'], row['pwd']) for row in natives], [(False, str(self.project))], self.output[-2000:])
        self.assertNotIn('injected', self.output)
        self.assertEqual(len(dirs), 1, dirs)
        self.assertFalse(os.path.exists(dirs[0]), 'the session directory outlived the hand-over')

    def test_an_original_cli_that_cannot_run_says_so_in_one_line_and_ends_with_127(self):
        # The CLI file itself cannot run (here not executable; an update can also remove it): the native child
        # fails before its exec, and the original CLI it hands over to fails the same way (review 🟡1).
        cli = self.root/'not-executable-cli'; cli.write_text('#!/bin/sh\necho never\n'); cli.chmod(0o644)
        code, natives, log, dirs = self.start(executable=cli)
        self.assertEqual(code, 127, self.output[-2000:])
        self.assertIn(f'hearting: cannot run {cli}: Permission denied', self.output)
        self.assertNotIn('Traceback', self.output)
        self.assertEqual([path for path in dirs if os.path.exists(path)], [])


# A hook with no folder in its payload, run where no folder can be named (review 🟡2).
HOOK = r"""
import json, sys
sys.path.insert(0, sys.argv[1]); import session_tidy
answers = []
for event in ("start", "prompt"):
    try:
        answers.append(session_tidy.run_hook("claude", event, sys.argv[2], cwd="", prompt_text="unnamed", emit=lambda text: None))
    except OSError as exc:
        answers.append(type(exc).__name__)
print(json.dumps(answers))
"""


class FolderUnnamedTest(unittest.TestCase):
    def test_where_no_folder_can_be_named_no_seat_file_every_session_shares_is_written(self):
        with tempfile.TemporaryDirectory(prefix='unnamed-seat-', dir='/tmp') as scratch:
            gone, state = Path(scratch)/'gone', Path(scratch)/'state'; gone.mkdir()
            # The folder is removed under the hook, and PWD names another folder: nothing names this one.
            env = dict(os.environ, XDG_STATE_HOME=str(state), PWD=scratch)
            env.pop('HEARTING_SHELL_SOCKET', None)
            result = subprocess.run(['/bin/sh', '-c', 'rmdir -- "$0" && exec "$@"', str(gone), sys.executable, '-c', HOOK,
                                     str(ROOT/'utilities'), 'unnamed-seat-hook'], cwd=gone, env=env,
                                    capture_output=True, text=True, timeout=120)
            self.assertEqual(result.returncode, 0, result.stderr[-2000:])
            tidy = state/'hearting'/'session-tidy'
            unnamed = sorted(str(path.relative_to(tidy)) for path in tidy.rglob('.*') if path.is_file()) if tidy.exists() else []
            self.assertEqual(unnamed, [])  # before: sessions/.jsonl, one ledger for every such session
            # No project seat is made: the hook fails as os.getcwd() made it fail here before (an OSError).
            self.assertEqual(json.loads(result.stdout), ['FolderUnnamed', 'FolderUnnamed'])


if __name__ == '__main__': unittest.main()
