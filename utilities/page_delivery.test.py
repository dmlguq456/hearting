#!/usr/bin/env python3
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
import hashlib
import http.client
import io
import json
import posixpath
import re
import shlex
import shutil
import signal
import socket
import subprocess
import tarfile
import tempfile
import time
import unittest
import uuid
from pathlib import Path
from unittest import mock
from urllib.parse import quote, unquote

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent / 'tools'))
import fixture_processes  # noqa: E402
import page_delivery as D  # noqa: E402

TOOL = HERE / 'page_delivery.py'
CHROME_WINDOWS = 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36'
HEADLESS = 'Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) HeadlessChrome/131.0.0.0 Safari/537.36'
# Runs the remote command locally with the laptop's HOME. FAKE_SSH_MODE: down (no
# tunnel), hang (the copy never finishes), partial (one file lost on the way),
# flip (one byte of FAKE_SSH_FLIP, default style.css, changed on the way, same
# size), extra (a file that was not sent appears beside the received ones), cut
# (the connection drops in the middle of the member FAKE_SSH_CUT_AT, matched by
# its name or the end of it, or just before it with `<name>@start`), race
# (another hand-over publishes the same version just before this one does),
# index-fail (the list cannot be renamed into place), listing-cut (the laptop
# folder listing never reaches its end), slow-walk (counting a folder from
# outside Hearting takes 25 seconds). FAKE_SSH_SLOW_AT and FAKE_SSH_SLOW: the
# choosing call pauses that many seconds before that text. FAKE_SSH_RECV_FROM and
# FAKE_SSH_RECV_TO: the receiving call has its first FROM replaced with TO (a pause
# at one point of it, to run two hand-overs at once); FAKE_SSH_RECV_FROM2/_TO2 a second one. FAKE_SSH_PAUSE_IN
# (`<member>:<bytes>`) with FAKE_SSH_FLAGS (a folder): the stream stops that far
# into the member, says so with `paused` there, and goes on once `go` appears
# (a send still streaming while another starts). FAKE_SSH_TAR_LOG: a folder
# that keeps every tar stream sent, before any cut. FAKE_SSH_CALLS: a file that gets one line per call.
FAKE_SSH = r'''#!/usr/bin/env python3
import io, os, shlex, subprocess, sys, tarfile, time
try:        # each connection its own session and process group, as sshd starts it
    os.setsid()
except OSError:
    pass
mode = os.environ.get('FAKE_SSH_MODE')
if os.environ.get('FAKE_SSH_CALLS'):
    with open(os.environ['FAKE_SSH_CALLS'], 'a') as handle:
        handle.write('call\n')
if mode == 'down':
    sys.stderr.write('ssh: connect to host localhost port 2222: Connection refused\n')
    sys.exit(255)
args, i = sys.argv[1:], 0
while i < len(args) and args[i].startswith('-'):
    i += 2 if args[i] in ('-o', '-p') else 1
command = ' '.join(args[i + 1:])
if 'tar -xf' in command and mode == 'hang':
    time.sleep(60)
    sys.exit(255)
if mode == 'partial':
    command = command.replace('tar -xf -;', 'tar -xf -; rm -f style.css;')
if mode == 'flip':
    flip = os.environ.get('FAKE_SSH_FLIP', 'style.css')
    command = command.replace('tar -xf -;', 'tar -xf -; printf X | dd of=%s bs=1 count=1 conv=notrunc 2>/dev/null;' % flip)
if mode == 'extra':
    command = command.replace('tar -xf -;', 'tar -xf -; printf x > extra.bin;')
if mode == 'index-fail':
    command = command.replace('elif put "$wk/index.html"', 'elif false && put "$wk/index.html"')
if mode == 'listing-cut':
    command = command.replace('@@end', '@@cut')
if mode == 'slow-walk':
    command = command.replace('du -sk', 'sleep 25; du -sk')
if mode == 'race':
    command = command.replace('&& mv "$rx" "$store/v/$ver"; then',
                              '&& cp -R "$rx" "$store/v/$ver" && mv "$rx" "$store/v/$ver"; then')
if os.environ.get('FAKE_SSH_NFD'):      # the laptop lists names decomposed, and can compose them again
    macbin = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'macbin')
    os.makedirs(macbin, exist_ok=True)
    shim = os.path.join(macbin, 'iconv')
    with open(shim, 'w') as handle:
        handle.write('#!/usr/bin/env python3\nimport sys, unicodedata\n'
                     'if sys.argv[1:] != ["-f", "UTF-8-MAC", "-t", "UTF-8"]: sys.exit(1)\n'
                     'sys.stdout.buffer.write(unicodedata.normalize("NFC", sys.stdin.buffer.read().decode("utf-8")).encode("utf-8"))\n')
    os.chmod(shim, 0o755)
    lister = os.path.join(macbin, 'nfd_list.py')
    with open(lister, 'w') as handle:
        handle.write('import sys, unicodedata\n'
                     'sys.stdout.buffer.write(unicodedata.normalize("NFD", sys.stdin.buffer.read().decode("utf-8")).encode("utf-8"))\n')
    if 'tar -xf' in command:
        for name in ('f', 'o'):
            needle = '> "$ctl/in.%s"' % name
            assert needle in command, needle
            command = command.replace(needle, '| python3 %s > "$ctl/in.%s"' % (shlex.quote(lister), name), 1)
    os.environ['PATH'] = macbin + os.pathsep + os.environ.get('PATH', '')
for suffix in ('', '2'):
    recv_from = os.environ.get('FAKE_SSH_RECV_FROM' + suffix)
    if recv_from and 'tar -xf' in command:
        assert recv_from in command, recv_from
        command = command.replace(recv_from, os.environ['FAKE_SSH_RECV_TO' + suffix], 1)
slow_at = os.environ.get('FAKE_SSH_SLOW_AT')
if slow_at and '@@scan' in command:
    command = command.replace(slow_at, 'sleep %s; %s' % (os.environ.get('FAKE_SSH_SLOW', '5'), slow_at), 1)
os.environ['HOME'] = os.environ['FAKE_LAPTOP_HOME']
pause = os.environ.get('FAKE_SSH_PAUSE_IN')
if pause and 'tar -xf' in command:
    data, flags = sys.stdin.buffer.read(), os.environ['FAKE_SSH_FLAGS']
    name, _, off = pause.rpartition(':')
    with tarfile.open(fileobj=io.BytesIO(data)) as stream:
        member = next((m for m in stream if m.name.endswith('/' + name)), None) or next(m for m in stream if m.name == name)
    at = member.offset_data + int(off)
    shell = subprocess.Popen(['sh', '-c', command], stdin=subprocess.PIPE)
    shell.stdin.write(data[:at]); shell.stdin.flush()
    open(os.path.join(flags, 'pid'), 'w').write(str(os.getpid()))
    time.sleep(0.5)
    open(os.path.join(flags, 'paused'), 'w').close()
    while not os.path.exists(os.path.join(flags, 'go')):
        time.sleep(0.1)
    shell.stdin.write(data[at:]); shell.stdin.close()
    sys.exit(shell.wait())
log = os.environ.get('FAKE_SSH_TAR_LOG')
if 'tar -xf' in command and (log or mode == 'cut'):
    data = sys.stdin.buffer.read()
    if log:
        with open(os.path.join(log, '%03d.tar' % len(os.listdir(log))), 'wb') as handle:
            handle.write(data)
    if mode == 'cut':
        at, _, where = os.environ['FAKE_SSH_CUT_AT'].partition('@')
        with tarfile.open(fileobj=io.BytesIO(data)) as stream:
            # (by the end of its name first, e.g. a control member; the exact-name form stays for readers' checks)
            member = next((m for m in stream if m.name.endswith('/' + at)), None) or next(m for m in stream if m.name == at)
        data = data[:member.offset if where == 'start' else member.offset_data + member.size // 2]
    done = subprocess.run(['sh', '-c', command], input=data)
    sys.exit(255 if mode == 'cut' else done.returncode)
os.execvp('sh', ['sh', '-c', command])
'''


def free_port():
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        return sock.getsockname()[1]


LOOPBACK = r'localhost|127\.0\.0\.1'     # opens only on the machine that printed it


class ShowTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix='hs-')
        self.addCleanup(tmp.cleanup)
        self.marker = 'hs-test-' + uuid.uuid4().hex[:12]
        # Registered after the directory cleanup, so it runs first: every
        # server a test started is gone before its state folder is removed.
        self.addCleanup(fixture_processes.reap, self.marker)
        self.base = Path(tmp.name)
        self.config = self.base / 'config'
        self.state = self.base / 'state'
        self.laptop_home = self.base / 'laptop'
        self.laptop_home.mkdir()
        bin_dir = self.base / 'bin'
        bin_dir.mkdir()
        (bin_dir / 'ssh').write_text(FAKE_SSH)
        (bin_dir / 'ssh').chmod(0o755)
        self.env = {**os.environ, 'XDG_CONFIG_HOME': str(self.config), 'XDG_STATE_HOME': str(self.state),
                    'HOME': str(self.base / 'home'), 'FLEET_NOW_LANG': 'en', 'HS_TEST_MARKER': self.marker,
                    'PATH': f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}",
                    'FAKE_LAPTOP_HOME': str(self.laptop_home)}
        # No test may reach a real ssh: the fake one comes first on the PATH every test uses.
        self.assertEqual(shutil.which('ssh', path=self.env['PATH']), str(bin_dir / 'ssh'))
        self.page = self.make_bundle(self.base / 'work' / 'page')

    # -- fixtures -------------------------------------------------------
    def make_bundle(self, root):
        (root / 'img').mkdir(parents=True)
        (root / '영상').mkdir()
        (root / 'img' / '그림 1.png').write_bytes(b'\x89PNG-fixture')
        (root / 'img' / '배경.png').write_bytes(b'\x89PNG-background')
        self.video = bytes(range(256)) * 16
        (root / '영상' / 'clip.mp4').write_bytes(self.video)
        (root / 'style.css').write_text('body { background: url("img/배경.png") }', encoding='utf-8')
        (root / '.secret').write_text('hidden')
        (root / 'notes.txt').write_text('unrelated work beside the page')
        self.entry_text = ('<!doctype html><meta charset="utf-8"><link rel="stylesheet" href="style.css">'
                           '<img src="img/%EA%B7%B8%EB%A6%BC%201.png">'
                           '<video src="영상/clip.mp4" poster="img/그림 1.png" controls></video>'
                           '<a href="https://example.com/">elsewhere</a>')
        (root / '분석 결과.html').write_text(self.entry_text, encoding='utf-8')
        return root

    def set_config(self, **values):
        (self.config / 'hearting').mkdir(parents=True, exist_ok=True)
        (self.config / 'hearting' / 'show.json').write_text(json.dumps({'schema_version': 1, **values}))

    def read_config(self):
        return json.loads((self.config / 'hearting' / 'show.json').read_text())

    def run_show(self, *args, extra=None):
        return subprocess.run([sys.executable, str(TOOL), *args], cwd=self.base, capture_output=True, text=True,
                              env={**self.env, **(extra or {})}, timeout=120)

    def show_json(self, *args, extra=None):
        done = self.run_show(*args, '--json', extra=extra)
        self.assertIn(done.returncode, (0, 1), done.stderr)
        return json.loads(done.stdout)

    def server(self):
        return json.loads((self.state / 'hearting' / 'show' / 'server.json').read_text())

    def kill_server(self):
        info = self.server()
        os.killpg(info['pid'], signal.SIGTERM)
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            with mock.patch.dict(os.environ, {'XDG_STATE_HOME': str(self.state)}):
                if D.probe(info['port'], timeout=0.3)[0] == 'none':
                    return info
            time.sleep(0.05)
        self.fail('server did not stop')

    def request(self, port, path, *, host=None, agent='test-client', headers=None, method='GET'):
        connection = http.client.HTTPConnection('127.0.0.1', port, timeout=5)
        try:
            connection.request(method, path, headers={'Host': host or f'localhost:{port}', 'User-Agent': agent,
                                                      **(headers or {})})
            response = connection.getresponse()
            return response.status, dict(response.getheaders()), response.read()
        finally:
            connection.close()

    def serve_processes(self):
        needle = str(self.state / 'hearting' / 'show').encode()
        found = []
        for entry in Path('/proc').iterdir():
            if not entry.name.isdigit():
                continue
            try:
                cmdline = (entry / 'cmdline').read_bytes().split(b'\0')
            except OSError:
                continue
            if b'--serve' in cmdline and needle in cmdline:
                found.append(int(entry.name))
        return found

    # -- tests ------------------------------------------------------------
    def test_one_command_serves_page_pictures_and_video_ranges_at_a_fixed_address(self):
        port = free_port()
        self.set_config(port=port)
        done = self.run_show(str(self.page / '분석 결과.html'), '--name', 'analysis')
        self.assertEqual(done.returncode, 0, done.stderr)
        match = re.search(rf'http://localhost:{port}/(analysis-[0-9a-f]{{16}})/(\S+)',
                          self.run_show('--status').stdout)
        self.assertIsNotNone(match)
        segment, entry = match.groups()
        self.assertEqual(entry, '%EB%B6%84%EC%84%9D%20%EA%B2%B0%EA%B3%BC.html')
        self.assertIn('Server self-check: 5/5 files served', done.stdout)
        self.assertNotIn('notes.txt', (self.state / 'hearting' / 'show' / 'bundles.json').read_text())
        self.assertIn('State: handed over, not yet confirmed', done.stdout)
        self.assertEqual(self.read_config()['port'], port)

        status, headers, body = self.request(port, f'/{segment}/{entry}')
        self.assertEqual((status, body.decode('utf-8')), (200, self.entry_text))
        self.assertNotIn('Content-Security-Policy', headers)          # fetch() and modules keep their origin
        self.assertEqual(headers['Referrer-Policy'], 'no-referrer')
        self.assertEqual(self.request(port, f'/{segment}/img/%EA%B7%B8%EB%A6%BC%201.png')[2], b'\x89PNG-fixture')
        status, headers, body = self.request(port, f'/{segment}/%EC%98%81%EC%83%81/clip.mp4',
                                             headers={'Range': 'bytes=100-199'})
        self.assertEqual((status, headers['Content-Range'], body), (206, 'bytes 100-199/4096', self.video[100:200]))
        # A forwarded local port differs from the server port: the name decides.
        other = port + 1 if port < 65535 else port - 1
        self.assertEqual(self.request(port, f'/{segment}/{entry}', host=f'localhost:{other}')[0], 200)
        self.assertEqual(self.request(port, f'/{segment}/{entry}', host=f'127.0.0.1:{other}')[0], 200)
        for host in ('evil.example', f'localhost.evil:{port}', f'user@localhost:{port}'):
            self.assertEqual(self.request(port, f'/{segment}/{entry}', host=host)[0], 400, host)
        # No listing anywhere; hidden files and unknown addresses are absent.
        for path in ('/', f'/{segment}/', f'/{segment}/img/', f'/{segment}/.secret',
                     '/analysis-0000000000000000/', '/' + D.PROBE + '/'):
            self.assertEqual(self.request(port, path)[0], 404, path)
        # A page hands over no folder: without an index.html it uses, no redirect either.
        self.assertEqual(self.request(port, f'/{segment}')[0], 404)
        self.assertEqual(self.request(port, f'/{segment}/img')[0], 404)

    def test_a_page_carries_what_it_references_and_a_folder_carries_everything(self):
        self.set_config(port=free_port())
        page = self.show_json(str(self.page / '분석 결과.html'))
        folder = self.show_json(str(self.page))
        self.assertEqual((page['bundle']['files'], folder['bundle']['files']), (5, 6))
        self.assertEqual(page['self_check'], {'ok': 5, 'failed': [], 'checked': 5})
        port = page['server']['port']
        prefix = lambda report: report['bundle']['url'].split(str(port), 1)[1].rsplit('/', 1)[0]
        self.assertNotEqual(prefix(page), prefix(folder))
        self.assertEqual(self.request(port, prefix(page) + '/notes.txt')[0], 404)
        self.assertEqual(self.request(port, prefix(folder) + '/notes.txt')[0], 200)
        self.assertEqual(self.request(port, prefix(page) + '/style.css')[0], 200)
        # Folder mode: hidden names stay hidden although they sit in the folder,
        # and a sub-folder redirects to its slash form (page mode: 404 above).
        self.assertEqual(self.request(port, prefix(folder) + '/.secret')[0], 404)
        self.assertEqual(self.request(port, prefix(folder) + '/img')[0], 301)
        self.assertEqual(self.request(port, prefix(page) + '/img')[0], 404)

    def test_an_unrelated_pid_in_server_json_is_left_alone_and_the_port_moves(self):
        holder_code = ('import socket, sys, time; s = socket.socket(); s.bind(("127.0.0.1", 0)); s.listen(1); '
                       'print(s.getsockname()[1], flush=True); time.sleep(600)')
        holder = subprocess.Popen([sys.executable, '-c', holder_code], env=self.env, stdout=subprocess.PIPE,
                                  text=True, start_new_session=True)
        self.addCleanup(holder.wait)
        self.addCleanup(holder.stdout.close)
        self.addCleanup(lambda: holder.poll() is None and holder.kill())
        held = int(holder.stdout.readline())
        self.set_config(port=held)
        show_state = self.state / 'hearting' / 'show'
        show_state.mkdir(parents=True)
        (show_state / 'server.json').write_text(json.dumps({'pid': holder.pid, 'port': held}))
        report = self.show_json(str(self.page))
        self.assertNotEqual(report['server']['port'], held)
        self.assertIsNone(holder.poll())              # someone else's listener is never stopped
        self.assertEqual(self.read_config()['port'], report['server']['port'])

    def test_the_server_carries_no_worker_cleanup_tags(self):
        self.set_config(port=free_port())
        tags = {'AGENT_DISPATCH_ATTEMPT_ID': 'att-show-test', 'AGENT_DISPATCH_PARENT_ATTEMPT_ID': 'att-parent',
                'AGENT_CLEANUP_OWNER_ATTEMPT_ID': 'att-show-test', 'HEARTING_VERIFICATION_SCOPE': 'scope-show-test',
                'AGENT_DISPATCH_JOBS': '/nonexistent/jobs.log'}
        done = self.run_show(str(self.page), extra=tags)
        self.assertEqual(done.returncode, 0, done.stderr)
        environ = Path(f"/proc/{self.server()['pid']}/environ").read_bytes().split(b'\0')
        keys = {item.partition(b'=')[0].decode() for item in environ}
        self.assertIn('HS_TEST_MARKER', keys)
        self.assertFalse(keys & set(tags), keys & set(tags))
        self.assertEqual(D.server_environment({**tags, 'HOME': '/h'}), {'HOME': '/h'})

    def test_status_before_any_hand_over_starts_nothing(self):
        done = self.run_show('--status')
        self.assertEqual((done.returncode, done.stdout.strip()), (0, 'No page has been handed over yet.'))
        self.assertFalse((self.state / 'hearting' / 'show' / 'server.json').exists())
        self.assertEqual(self.serve_processes(), [])

    def test_an_unanswering_server_of_ours_is_replaced_on_the_same_port(self):
        port = free_port()
        self.set_config(port=port)
        show_state = self.state / 'hearting' / 'show'
        show_state.mkdir(parents=True)
        code = ('import socket, sys, time; s = socket.socket(); '
                's.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1); '
                's.bind(("127.0.0.1", int(sys.argv[1]))); s.listen(1); time.sleep(600)')
        stuck = subprocess.Popen([sys.executable, '-c', code, str(port), '--serve', str(show_state)],
                                 env=self.env, start_new_session=True)
        self.addCleanup(stuck.wait)
        deadline = time.monotonic() + 10
        while D.probe(port, timeout=0.2)[0] == 'none' and time.monotonic() < deadline:
            time.sleep(0.05)
        (show_state / 'server.json').write_text(json.dumps({'pid': stuck.pid, 'port': port}))
        report = self.show_json(str(self.page))
        self.assertEqual(report['server']['port'], port)
        self.assertNotEqual(report['server']['pid'], stuck.pid)
        self.assertEqual(self.read_config()['port'], port)
        self.assertIsNotNone(stuck.poll())

    def test_browser_request_is_told_apart_from_the_commands_own_checks(self):
        self.set_config(port=free_port())
        report = self.show_json(str(self.page), '--name', 'analysis')
        bundle = report['bundle']
        self.assertEqual((bundle['states'], bundle['browser']), (['pending'], None))
        self.assertGreaterEqual(bundle['checks'], 5)
        port = report['server']['port']
        path = bundle['url'].split(str(port), 1)[1]
        self.request(port, path, agent='curl/8.5.0')
        self.request(port, path, agent=HEADLESS)        # an agent's own browser screenshot
        status = self.show_json('--status', bundle['id'])['bundles'][0]
        self.assertEqual(status['states'], ['pending'])     # a tool's request is not the person's
        self.request(port, path, agent=CHROME_WINDOWS)
        done = self.run_show('--status', bundle['id'])
        self.assertIn('Browser: request from the person confirmed', done.stdout)
        self.assertIn('Windows', done.stdout)
        self.assertIn('State: request from the person confirmed', done.stdout)
        rows = [json.loads(line) for line in
                (self.state / 'hearting' / 'show' / 'access.log').read_text(encoding='utf-8').splitlines()]
        kinds = {row['kind'] for row in rows}
        self.assertEqual(kinds, {'check', 'other', 'browser'})
        self.assertTrue(all(row['ua'] == D.CHECK_AGENT for row in rows if row['kind'] == 'check'))
        self.assertEqual({row['kind'] for row in rows if 'HeadlessChrome' in row['ua']}, {'other'})
        self.assertNotIn(path.split('/')[1], json.dumps(rows))      # the address token is not logged

    def test_a_stopped_server_comes_back_at_the_same_address(self):
        self.set_config(port=free_port())
        first = self.show_json(str(self.page))['bundle']['url']
        before = self.kill_server()
        status = self.show_json('--status')
        self.assertEqual(status['server']['port'], before['port'])
        self.assertNotEqual(status['server']['pid'], before['pid'])
        self.assertEqual(status['bundles'][0]['url'], first)
        port = before['port']
        self.assertEqual(self.request(port, first.split(str(port), 1)[1])[0], 200)
        self.kill_server()
        done = self.run_show(str(self.page))
        self.assertIn('started again on the same port', done.stdout)
        self.assertIn(first, self.run_show('--status').stdout)  # same folder, same address

    def test_sessions_handing_pages_at_once_share_one_server_and_port(self):
        self.set_config(port=free_port())
        second = self.make_bundle(self.base / 'work' / 'second')
        commands = [[sys.executable, str(TOOL), str(folder), '--json'] for folder in (self.page, second)]
        processes = [subprocess.Popen(c, cwd=self.base, env=self.env, stdout=subprocess.PIPE,
                                      stderr=subprocess.PIPE, text=True) for c in commands]
        results = [p.communicate(timeout=120) for p in processes]
        self.assertEqual([p.returncode for p in processes], [0, 0], results)
        ports = {json.loads(out)['server']['port'] for out, _ in results}
        self.assertEqual(ports, {self.read_config()['port']})
        self.assertEqual(len(self.serve_processes()), 1)
        urls = {json.loads(out)['bundle']['url'] for out, _ in results}
        self.assertEqual(len(urls), 2)

    def test_a_held_port_moves_to_the_next_free_number_once_and_stays(self):
        holder = socket.socket()
        holder.bind(('127.0.0.1', 0))
        holder.listen(1)
        held = holder.getsockname()[1]
        try:
            self.set_config(port=held)
            done = self.run_show(str(self.page))
            self.assertEqual(done.returncode, 0, done.stderr)
            moved = self.read_config()['port']
            self.assertNotEqual(moved, held)
            self.assertIn(f'Port {held} is held by another account or program', done.stdout)
            self.assertIn(f'http://localhost:{moved}/', self.run_show('--status').stdout)
        finally:
            holder.close()
        self.kill_server()
        status = self.show_json('--status')
        self.assertEqual((status['server']['port'], self.read_config()['port']), (moved, moved))

    def test_port_candidates_start_at_5501_and_never_take_5500(self):
        self.assertEqual(D._candidates(None)[:2], [5501, 5502])
        self.assertEqual(D._candidates(5598)[:3], [5598, 5599, 5501])
        for start in (None, 5501, 5599, 5450, 5500):
            self.assertNotIn(5500, D._candidates(start), start)

    def test_outside_missing_and_colliding_references_are_caught_before_handing_over(self):
        self.set_config(port=free_port())
        broken = self.base / 'work' / 'broken'
        broken.mkdir(parents=True)
        (self.base / 'work' / 'outside.png').write_bytes(b'x')
        (broken / 'A.png').write_bytes(b'a')
        (broken / 'a.png').write_bytes(b'b')
        (broken / 'index.html').write_text(
            '<img src="../outside.png"><img src="missing.png"><script src="/abs.js"></script>'
            '<a href="../elsewhere.html">nav</a>', encoding='utf-8')
        done = self.run_show(str(broken))
        self.assertEqual(done.returncode, 3)
        for expected in ('"../outside.png" points outside the folder', '"missing.png" is not in the folder',
                         '"/abs.js" is an absolute path', 'become the same name on the laptop'):
            self.assertIn(expected, done.stderr)
        self.assertNotIn('elsewhere.html', done.stderr)         # navigation is reported, not refused
        show = self.state / 'hearting' / 'show'
        self.assertFalse((show / 'bundles.json').exists())
        self.assertFalse((show / 'server.json').exists())
        (broken / 'index.html').write_text(
            '<link rel="icon" href="favicon.ico"><link rel="manifest" href="app.webmanifest">'
            '<link rel="prefetch" href="next.html"><a href="../elsewhere.html">nav</a>', encoding='utf-8')
        (broken / 'a.png').unlink()
        done = self.run_show(str(broken))
        self.assertEqual(done.returncode, 0, done.stderr)       # the page opens without these
        self.assertIn('note: index.html: "../elsewhere.html" points outside the folder', done.stdout)
        for missing in ('favicon.ico', 'app.webmanifest', 'next.html'):
            self.assertIn(f'note: index.html: "{missing}" is not in the folder', done.stdout)

    def test_a_nul_in_an_address_is_said_and_the_page_is_handed_over(self):
        self.set_config(port=free_port())
        folder = self.base / 'work' / 'nul'
        folder.mkdir(parents=True)
        (folder / 'index.html').write_text('<a href="a%00">nav</a><img src="b%00.png">', encoding='utf-8')
        for target in (folder / 'index.html', folder):      # a single page looks each file up, a folder lists them
            with self.subTest(target=target.name):
                done = self.run_show(str(target))
                self.assertEqual((done.returncode, done.stderr), (0, ''))
                for ref in ('a%00', 'b%00.png'):
                    self.assertIn(f'note: index.html: "{ref}" is not in the folder', done.stdout)

    def test_a_missing_preload_image_set_is_said_and_a_missing_image_set_is_refused(self):
        self.set_config(port=free_port())
        folder = self.base / 'work' / 'preload'
        folder.mkdir(parents=True)
        hint = '<link rel="preload" as="image" href="hero.png" imagesrcset="small.png 1x, big.png 2x">'
        (folder / 'index.html').write_text(hint, encoding='utf-8')
        done = self.run_show(str(folder))
        self.assertEqual(done.returncode, 0, done.stderr)
        for missing in ('hero.png', 'small.png', 'big.png'):
            self.assertIn(f'note: index.html: "{missing}" is not in the folder', done.stdout)
        (folder / 'index.html').write_text(hint + '<img srcset="small.png 1x">', encoding='utf-8')
        done = self.run_show(str(folder))
        self.assertEqual(done.returncode, 3)
        self.assertIn('"small.png" is not in the folder', done.stderr)
        self.assertNotIn('big.png', done.stderr)

    def test_a_name_that_is_not_utf8_is_refused_before_anything_starts(self):
        self.set_config(port=free_port())
        folder = self.base / 'work' / 'legacy'
        folder.mkdir(parents=True)
        (folder / 'index.html').write_text('<p>page</p>', encoding='utf-8')
        fd = os.open(os.path.join(os.fsencode(folder), b'\xb1\xd7\xb8\xb2.png'), os.O_WRONLY | os.O_CREAT, 0o600)
        os.close(fd)                                    # a CP949 name
        done = self.run_show(str(folder))
        self.assertEqual(done.returncode, 3, done.stderr)
        self.assertNotIn('Traceback', done.stderr)
        self.assertIn('not UTF-8', done.stderr)
        show = self.state / 'hearting' / 'show'
        self.assertFalse((show / 'bundles.json').exists())
        self.assertFalse((show / 'server.json').exists())

    def blocks(self, out):
        """(what is not for the person, the lines given to them) of one run's output."""
        self.assertTrue(out.startswith('Not for the person (for the agent):\n'), out)
        rest, last = out.split('\nLines for the person', 1)
        return rest, last.splitlines()[1:]

    def test_no_tunnel_says_the_laptop_has_not_received_it(self):
        self.set_config(port=free_port(), laptop={'ssh_host': 'localhost', 'ssh_port': 2222, 'dir': '~/agent_delivery'})
        done = self.run_show(str(self.page), extra={'FAKE_SSH_MODE': 'down'})
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn('  No link to open on the laptop — no connection to the laptop\n', done.stdout)
        self.assertIn('State: handed over, not yet confirmed', done.stdout)
        self.assertNotIn('file://', done.stdout)
        self.assertNotIn('Link (', done.stdout)
        self.assertNotRegex(done.stdout, LOOPBACK)

    def run_show_on(self, platform, *args, extra=None):
        """The real command in its own process, told it runs on `platform`."""
        script = ('import sys; sys.path.insert(0, sys.argv.pop(1)); import page_delivery; sys.platform = sys.argv.pop(1); '
                  'sys.exit(page_delivery.main(sys.argv[1:]))')
        return subprocess.run([sys.executable, '-c', script, str(HERE), platform, *args], cwd=self.base,
                              capture_output=True, text=True, env={**self.env, **(extra or {})}, timeout=120)

    def test_on_the_persons_own_computer_the_preview_address_is_the_link_and_nothing_is_copied(self):
        calls = self.base / 'ssh-calls'
        down = {'FAKE_SSH_MODE': 'down', 'FAKE_SSH_CALLS': str(calls)}
        port = free_port()
        self.set_config(port=port, laptop={'ssh_host': 'localhost', 'dir': '~/agent_delivery'})
        for platform in ('darwin', 'win32'):
            with self.subTest(platform):
                done = self.run_show_on(platform, str(self.page), extra=down)
                self.assertEqual(done.returncode, 0, done.stderr)
                status = self.run_show_on(platform, '--status', extra=down)
                self.assertEqual(status.returncode, 0, status.stderr)
                for out in (done.stdout, status.stdout):
                    rest, person = self.blocks(out)
                    links = [line for line in rest.splitlines() if line.startswith('  Link')]
                    self.assertEqual(len(links), 1, out)
                    self.assertTrue(links[0].startswith(f'  Link: http://localhost:{port}/'), out)
                    self.assertEqual(person, links)
                    self.assertIn('State: ', out)
                    for absent in ('Laptop', 'laptop', 'server screen', 'No link to open'):
                        self.assertNotIn(absent, out)
                data = json.loads(self.run_show_on(platform, str(self.page), '--json', extra=down).stdout)
                self.assertIsNone(data['bundle']['laptop'])
                self.assertEqual(data['bundle']['url'], links[0].split('Link: ', 1)[1])
        self.assertFalse(calls.exists(), 'nothing is sent over ssh on the person\'s own computer')
        # A record an earlier hand-over left with a laptop copy says nothing about it there either.
        self.run_show_on('linux', str(self.page), extra=down)
        self.assertTrue(calls.exists())
        status = self.run_show_on('darwin', '--status', extra=down).stdout
        self.assertIn(f'  Link: http://localhost:{port}/', status)
        self.assertNotIn('laptop', status.lower())

    def test_only_status_names_the_servers_own_address_and_never_as_a_link(self):
        port = free_port()
        self.set_config(port=port)                              # no way from this server to a laptop
        done = self.run_show(str(self.page))
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn('  No link to open on the laptop — there was no way to send it to the laptop from this server\n',
                      done.stdout)
        self.assertNotIn('Link (', done.stdout)
        self.assertNotRegex(done.stdout, LOOPBACK)
        self.assertEqual(self.blocks(done.stdout)[1], ['  No link to open on the laptop — there was no way to send it '
                                                       'to the laptop from this server'])
        status = self.run_show('--status').stdout
        self.assertIn(f'  Opens on the server screen only (not on the laptop): http://localhost:{port}/', status)
        self.assertIn('  No link to open on the laptop — ', status)
        self.assertNotIn('Link (', status)
        url = self.show_json(str(self.page))['bundle']['url']  # programs still read it
        self.assertTrue(url.startswith(f'http://localhost:{port}/'), url)

    def test_an_arrived_copy_is_the_one_link_and_an_unsent_version_says_so(self):
        self.set_config(port=free_port(), laptop={'ssh_host': 'localhost', 'dir': '~/agent_delivery'})
        done = self.run_show(str(self.page))
        self.assertEqual(done.returncode, 0, done.stderr)
        rest, person = self.blocks(done.stdout)
        links = [line for line in rest.splitlines() if line.startswith('  Link')]
        self.assertEqual(len(links), 1, done.stdout)
        self.assertTrue(links[0].startswith('  Link (laptop file): file://'), links)
        self.assertEqual(person, links)             # without Cairn the same link line is what is given
        self.assertNotIn('No link to open', done.stdout)
        self.assertNotRegex(done.stdout, LOOPBACK)
        (self.page / 'style.css').write_text('body { color: red }', encoding='utf-8')
        done = self.run_show(str(self.page), extra={'FAKE_SSH_MODE': 'down'})
        self.assertIn('  No link to open this version on the laptop — no connection to the laptop\n', done.stdout)
        self.assertIn('Laptop: the last verified copy still opens: file://', done.stdout)
        self.assertNotRegex(done.stdout, LOOPBACK)
        person = self.blocks(done.stdout)[1]
        self.assertEqual([line.split(': file://')[0] for line in person],
                         ['  No link to open this version on the laptop — no connection to the laptop',
                          '  Laptop: the last verified copy still opens'])
        listed = self.blocks(self.run_show('--status').stdout)[1]
        self.assertEqual(listed, person)            # one page listed: no line needs its name

    def test_laptop_copy_is_compared_and_leaves_other_folders_alone(self):
        self.set_config(port=free_port(), laptop={'ssh_host': 'localhost', 'ssh_user': 'someone',
                                                  'ssh_port': 2222, 'dir': '~/agent_delivery'})
        foreign = self.laptop_home / 'agent_delivery' / 'analysis'
        foreign.mkdir(parents=True)
        (foreign / 'notes.txt').write_text('the person\'s own file')
        report = self.show_json(str(self.page), '--name', 'analysis')
        laptop = report['bundle']['laptop']
        self.assertEqual((laptop['state'], laptop['matched'], laptop['expected']), ('arrived', 6, 6))
        self.assertEqual(report['bundle']['states'], ['arrived'])
        target = Path(laptop['dir'])
        self.assertEqual(target.parent, (self.laptop_home / 'agent_delivery').resolve())
        self.assertNotEqual(target.name, 'analysis')             # not written into a folder it did not make
        self.assertEqual(sorted(p.name for p in foreign.iterdir()), ['notes.txt'])
        self.assertEqual((target / '영상' / 'clip.mp4').read_bytes(), self.video)
        self.assertEqual(laptop['url'], 'file://' + str(target) + '/%EB%B6%84%EC%84%9D%20%EA%B2%B0%EA%B3%BC.html')
        again = self.show_json(str(self.page))['bundle']['laptop']
        self.assertEqual(again['dir'], laptop['dir'])             # the same hand-over reuses its folder

    def test_every_document_of_a_folder_without_a_page_is_named_and_opens(self):
        self.set_config(port=free_port(), laptop={'ssh_host': 'localhost', 'ssh_port': 2222, 'dir': '~/agent_delivery'})
        books = self.base / 'work' / 'books'
        books.mkdir()
        for name in ('교재.pdf', '슬라이드 1.pdf'):
            (books / name).write_bytes(b'%PDF-1.4 ' + name.encode())
        first = self.show_json(str(books), '--name', 'books')
        opened = {}
        for line in first['for_person']:
            name, _, link = line.partition(' — ')
            opened[name] = Path(unquote(link[link.index('file://') + len('file://'):])).read_bytes()
        self.assertEqual(opened, {p.name: p.read_bytes() for p in books.iterdir()})
        listed = (self.laptop_home / 'agent_delivery' / 'index.html').read_text(encoding='utf-8')
        for name in opened:
            href = re.search(rf'<a href="([^"]+)">{re.escape(name)}</a>', listed).group(1)
            self.assertEqual((self.laptop_home / 'agent_delivery' / unquote(href)).read_bytes(), opened[name])
        # A long folder names the first ten and counts the rest; a page and one file alone read as before.
        for number in range(11):
            (books / f'그림 {number:02}.png').write_bytes(b'x')
        lines = self.show_json(str(books))['for_person']
        self.assertEqual((len(lines), lines[-1]), (11, '3 more files are in the same folder'))
        for path in (self.page, books / '교재.pdf'):
            self.assertEqual(len(self.show_json(str(path))['for_person']), 1, path)

    def test_a_new_hand_over_forgets_the_last_laptop_arrival(self):
        laptop = {'ssh_host': 'localhost', 'ssh_port': 2222, 'dir': '~/agent_delivery'}
        self.set_config(port=free_port(), laptop=laptop)
        first = self.show_json(str(self.page), '--name', 'analysis')['bundle']
        self.assertEqual(first['states'], ['arrived'])

        def status():
            return self.show_json('--status', first['id'])['bundles'][0]

        # Changed content, tunnel down: not arrived, here and in --status.
        (self.page / 'notes.txt').write_text('changed', encoding='utf-8')
        report = self.show_json(str(self.page), extra={'FAKE_SSH_MODE': 'down'})['bundle']
        self.assertEqual((report['states'], report['laptop']['reason']), (['pending'], 'unreachable'))
        self.assertEqual(status()['states'], ['pending'])

        # A copy cut off while it runs (a tool time limit): another session's
        # --status during the copy, and after the cut, says not arrived.
        self.assertEqual(self.show_json(str(self.page))['bundle']['states'], ['arrived'])
        (self.page / 'notes.txt').write_text('changed again', encoding='utf-8')
        before = json.loads((self.state / 'hearting' / 'show' / 'bundles.json').read_text())
        updated = next(iter(before['bundles'].values()))['updated']
        copying = subprocess.Popen([sys.executable, str(TOOL), str(self.page)], cwd=self.base,
                                   env={**self.env, 'FAKE_SSH_MODE': 'hang'}, stdout=subprocess.DEVNULL,
                                   stderr=subprocess.DEVNULL, start_new_session=True)
        self.addCleanup(copying.wait)
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            record = next(iter(json.loads((self.state / 'hearting' / 'show' / 'bundles.json').read_text())['bundles'].values()))
            if record['updated'] > updated:
                break
            time.sleep(0.05)
        during = status()
        self.assertEqual((during['states'], during['laptop']['reason']), (['pending'], 'pending'))
        self.assertNotIn('url', during['laptop'])
        os.killpg(copying.pid, signal.SIGKILL)
        copying.wait()
        self.assertEqual(status()['states'], ['pending'])

        # The laptop entry removed: the next hand-over drops the old arrival.
        self.set_config(port=self.read_config()['port'])
        done = self.run_show(str(self.page))
        self.assertIn('State: handed over, not yet confirmed', done.stdout)
        self.assertNotIn('Laptop', done.stdout)
        self.assertEqual(status()['states'], ['pending'])

    def laptop_list(self):
        return (self.laptop_home / 'agent_delivery' / 'index.html').read_text(encoding='utf-8')

    def test_each_laptop_copy_rewrites_the_one_page_list(self):
        self.set_config(port=free_port(), laptop={'ssh_host': 'localhost', 'ssh_port': 2222, 'dir': '~/agent_delivery'})
        foreign = self.laptop_home / 'agent_delivery' / 'AX_delivery'
        foreign.mkdir(parents=True)
        (foreign / 'deck.pdf').write_bytes(b'%PDF-fixture')
        report = self.show_json(str(self.page), '--name', 'analysis')
        base = (self.laptop_home / 'agent_delivery').resolve()
        self.assertEqual(report['laptop_index'], {'state': 'written', 'url': 'file://' + str(base / 'index.html')})
        self.assertEqual(report['bundle']['states'], ['arrived'])
        page = self.laptop_list()
        self.assertIn('<meta name="generator" content="hearting-show-index">', page)
        self.assertIn('href="AX_delivery/">Open folder</a>', page)        # listed, never touched
        self.assertEqual([p.name for p in foreign.iterdir()], ['deck.pdf'])
        bundle = report['bundle']
        self.assertIn(f'data-id="{bundle["id"]}"', page)                 # wherever the page was made, /tmp included
        record = next(iter(json.loads((self.state / 'hearting' / 'show' / 'bundles.json').read_text())['bundles'].values()))
        self.assertEqual(record['about']['title'], None)                 # the fixture page has no <title>
        self.assertNotIn('index', record['laptop'])
        self.assertEqual(sorted(p.name for p in Path(bundle['laptop']['dir']).iterdir() if p.name.startswith('.')),
                         ['.hearting-show'])                             # the list's temporary member is gone
        done = self.run_show(str(self.page))
        self.assertIn('List (laptop): file://' + str(base / 'index.html'), done.stdout)
        status = self.run_show('--status')
        self.assertNotIn('List (laptop)', status.stdout)                 # --status prints what it printed before

    def test_a_list_that_cannot_be_written_never_fails_the_hand_over(self):
        self.set_config(port=free_port(), laptop={'ssh_host': 'localhost', 'ssh_port': 2222, 'dir': '~/agent_delivery'})
        base = self.laptop_home / 'agent_delivery'
        base.mkdir()
        (base / 'index.html').write_text('<!doctype html><title>my own index</title>')
        cases = ((None, 'an index.html not made by Hearting is there; it is left alone'),
                 ('index-fail', 'writing on the laptop failed'),
                 ('listing-cut', 'the laptop folder could not be read in time'))
        for mode, reason in cases:
            done = self.run_show(str(self.page), extra={'FAKE_SSH_MODE': mode} if mode else None)
            self.assertEqual(done.returncode, 0, done.stderr)
            self.assertIn('Laptop: arrival confirmed', done.stdout, mode)
            self.assertIn(f'List (laptop): not written ({reason}); the page itself was handed over', done.stdout)
            self.assertEqual(done.stdout.count('List (laptop)'), 1)
            if mode is None:
                self.assertEqual((base / 'index.html').read_text(), '<!doctype html><title>my own index</title>')
                (base / 'index.html').unlink()
            self.assertEqual([p.name for p in base.rglob('.hearting-index-*')], [])
        self.assertFalse((base / 'index.html').exists())

    def test_a_slow_folder_walk_never_holds_the_copy(self):
        self.set_config(port=free_port(), laptop={'ssh_host': 'localhost', 'dir': '~/agent_delivery'})
        foreign = self.laptop_home / 'agent_delivery' / 'Library'
        foreign.mkdir(parents=True)
        (foreign / 'big.bin').write_bytes(b'x' * 100)
        self.show_json(str(self.page), '--name', 'first')                 # the server is up before timing
        started = time.monotonic()
        done = self.run_show(str(self.page), extra={'FAKE_SSH_MODE': 'slow-walk'})
        elapsed = time.monotonic() - started
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn('Laptop: arrival confirmed', done.stdout)
        self.assertIn('List (laptop): file://', done.stdout)              # names were read; only the count waited
        self.assertLess(elapsed, 20, done.stdout)
        page = self.laptop_list()
        row = page[page.index('Library'):]
        self.assertIn('size not counted in time', row[:row.index('</div></div>')])

    def test_two_hand_overs_at_once_leave_a_whole_list(self):
        self.set_config(port=free_port(), laptop={'ssh_host': 'localhost', 'dir': '~/agent_delivery'})
        self.show_json(str(self.page), '--name', 'first')               # the server is up before the race
        other = self.make_bundle(self.base / 'work' / 'other')
        runs = [subprocess.Popen([sys.executable, str(TOOL), str(folder), '--name', name], cwd=self.base, env=self.env,
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                for folder, name in ((self.page, 'first'), (other, 'second'))]
        for run in runs:
            out, err = run.communicate(timeout=120)
            self.assertEqual(run.returncode, 0, err)
            self.assertIn('Laptop: arrival confirmed', out)
        page = self.laptop_list()
        self.assertTrue(page.endswith('</html>\n'))
        self.assertEqual(list((self.laptop_home / 'agent_delivery').rglob('.hearting-index-*')), [])

    def test_a_list_rewritten_meanwhile_is_made_again_with_both_rows(self):
        """Two pages at once: the list made before the other one was handed over never replaces the newer list."""
        self.laptop_config()
        other = self.make_bundle(self.base / 'work' / 'other')
        held = self.base / 'held'
        held.mkdir()
        # the first hand-over has made its list (without the second page) and waits before the laptop writes it
        first = subprocess.Popen(
            [sys.executable, str(TOOL), str(self.page), '--name', 'first', '--json'], cwd=self.base,
            env={**self.env, 'FAKE_SSH_RECV_FROM': 'mkdir "$wk"\n',
                 'FAKE_SSH_RECV_TO': f'touch {held}/at; while [ ! -e {held}/go ]; do sleep 0.1; done; mkdir "$wk"\n'},
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.addCleanup(lambda: first.poll() is None and first.kill())
        self.wait_for(held / 'at')
        second = self.show_json(str(other), '--name', 'second')
        self.assertEqual(second['laptop_index']['state'], 'written')
        (held / 'go').touch()
        out, err = first.communicate(timeout=120)
        report = json.loads(out)
        self.assertEqual(report['laptop_index']['state'], 'written', err)
        page = self.laptop_list()
        for name, done in (('first', report), ('second', second)):
            self.assertIn(f'data-id="{done["bundle"]["id"]}"', page)
            self.assertIn(f'href="{name}/', page)                  # the name path, as the laptop writes it
        base = self.laptop_home / 'agent_delivery'
        self.assertEqual([p for pattern in ('.hearting-index-*', '.wk-*') for p in base.rglob(pattern)], [])
        calls = self.base / 'calls'             # nobody else wrote it: the list goes within the copy's two calls
        self.show_json(str(self.page), extra={'FAKE_SSH_CALLS': str(calls)})
        self.assertEqual(calls.read_text().count('call'), 2)

    def test_a_record_with_a_reason_no_longer_given_still_reads(self):
        self.set_config(port=free_port(), laptop={'ssh_host': 'localhost', 'dir': '~/agent_delivery'})
        self.run_show(str(self.page), extra={'FAKE_SSH_MODE': 'down'})
        registry = self.state / 'hearting' / 'show' / 'bundles.json'
        data = json.loads(registry.read_text())
        for record in data['bundles'].values():
            record['laptop'] = {**record['laptop'], 'reason': 'busy'}     # as a build with a lock once wrote
        registry.write_text(json.dumps(data))
        done = self.run_show('--status')
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn('No link to open on the laptop — the copy stopped', done.stdout)

    def test_a_partial_copy_is_reported_as_incomplete(self):
        self.set_config(port=free_port(), laptop={'ssh_host': 'localhost', 'dir': '~/agent_delivery'})
        done = self.run_show(str(self.page), extra={'FAKE_SSH_MODE': 'partial'})
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn('No link to open on the laptop — the copy is incomplete', done.stdout)
        self.assertIn('Laptop: copy incomplete (5/6 files match)', done.stdout)
        self.assertIn('State: handed over, not yet confirmed', done.stdout)
        report = self.show_json('--status')['bundles'][0]
        self.assertEqual((report['laptop']['state'], report['states']), ('mismatch', ['pending']))

    def test_a_laptop_dir_of_tilde_means_the_laptop_home(self):
        for folder, name in (('~/', 'slash'), ('~', 'bare')):
            self.set_config(port=free_port(), laptop={'ssh_host': 'localhost', 'dir': folder})
            report = self.show_json(str(self.page), '--name', name)
            self.assertEqual(report['bundle']['laptop']['state'], 'arrived', folder)
            self.assertEqual(Path(report['bundle']['laptop']['dir']), self.laptop_home.resolve() / name)
            self.assertTrue(os.readlink(self.laptop_home / name).startswith('.hearting-delivery/'), folder)
            self.kill_server()
        self.assertFalse((self.laptop_home / '~').exists())

    # -- checked versions on the laptop --------------------------------------
    def laptop_config(self):
        self.set_config(port=free_port(), laptop={'ssh_host': 'localhost', 'dir': '~/agent_delivery'})

    def store(self, rid):
        return self.laptop_home / 'agent_delivery' / D.STORE / rid

    def delivery(self, rid):
        return json.loads((self.store(rid) / 'delivery.json').read_text(encoding='utf-8'))

    def receiving(self, rid):
        """The sends' own receiving folders left in the delivery (the shared `incoming/` itself stays)."""
        incoming = self.store(rid) / 'incoming'
        return sorted(p.name for p in incoming.iterdir()) if incoming.is_dir() else []

    def opened(self, rid, version_id, rel):
        """A file read through a version's fixed path below the laptop folder."""
        state = self.delivery(rid)
        entry = state['versions'][version_id]['open']
        return (self.laptop_home / 'agent_delivery' / posixpath.dirname(entry) / rel).read_bytes()

    def tar_log(self):
        log = self.base / 'tars'
        log.mkdir(exist_ok=True)
        return log

    @staticmethod
    def payloads(log):
        """The files each logged tar stream carried, control members left out."""
        sent = []
        for path in sorted(log.iterdir()):
            with tarfile.open(path) as stream:
                sent.append(sorted(m.name for m in stream if not m.name.startswith('.hearting-ctl-')))
        return sent

    @staticmethod
    def bundle_rule(folder, rels):
        """`hearting-bundle/v1` computed here independently of the tool."""
        lines = []
        for rel in sorted(rels, key=lambda p: p.encode('utf-8')):
            data = (folder / rel).read_bytes()
            lines.append(f'{hashlib.sha256(data).hexdigest()}\t{len(data)}\t{rel}\n')
        return hashlib.sha256(''.join(lines).encode('utf-8')).hexdigest()

    def test_the_laptop_opens_a_version_checked_file_by_file(self):
        self.laptop_config()
        bundle = self.show_json(str(self.page), '--name', 'analysis')['bundle']
        laptop, rid = bundle['laptop'], bundle['id']
        self.assertEqual((laptop['state'], laptop['matched'], laptop['sent'], laptop['reused']), ('arrived', 6, 6, False))
        _, _, files = D.check_bundle(self.page, '분석 결과.html')
        digest = self.bundle_rule(self.page, files)
        version = digest[:16]
        self.assertEqual((laptop['version_id'], laptop['bundle_sha256']), (version, digest))
        self.assertRegex(laptop['attempt_id'], r'^tx_[0-9a-f]{16}$')
        copy = self.base / 'elsewhere' / 'page'
        shutil.copytree(self.page, copy)
        self.assertEqual(D.content_manifest(copy, files)['version_id'], version)     # same content, same version
        fixed = f'{D.STORE}/{rid}/v/{version}/분석 결과.html'
        base = (self.laptop_home / 'agent_delivery').resolve()
        self.assertEqual(laptop['url'], 'file://' + str(base) + '/' + quote(f'analysis/분석 결과.html'))  # the alias names it
        self.assertEqual(os.readlink(self.laptop_home / 'agent_delivery' / 'analysis'), f'{D.STORE}/{rid}/v/{version}')
        state = self.delivery(rid)
        self.assertEqual((state['schema'], state['delivery_id'], state['artifact_id']),
                         ('hearting-delivery/v1', rid, laptop['artifact']['artifact_id']))
        self.assertEqual(state['verified'], {'artifact_id': state['artifact_id'], 'version_id': version,
                                             'verified_at': state['versions'][version]['verified_at'], 'open': fixed})
        target = state['target']
        self.assertEqual((target['version_id'], target['attempt_id'], target['state'], target['received'],
                          target['missing'], target['reasons']), (version, laptop['attempt_id'], 'verified', 6, [], []))
        self.assertEqual(state['last_success_at'], state['last_attempt_at'])
        self.assertIs(state['versions'][version]['openable'], True)
        self.assertEqual(self.opened(rid, version, '영상/clip.mp4'), self.video)
        manifest = json.loads((self.store(rid) / f'manifests/{version}.json').read_text(encoding='utf-8'))
        self.assertEqual((manifest['schema'], manifest['bundle_rule'], manifest['version_id'], manifest['bundle_sha256'],
                          manifest['entry'], manifest['artifact_id']),
                         ('hearting-delivery-manifest/v1', 'hearting-bundle/v1', version, digest, '분석 결과.html',
                          state['artifact_id']))
        self.assertEqual([row['path'] for row in manifest['files']], sorted(files, key=lambda p: p.encode('utf-8')))
        self.assertEqual(manifest['files'][-1], {'path': '영상/clip.mp4', 'bytes': len(self.video),
                                                 'sha256': hashlib.sha256(self.video).hexdigest()})
        self.assertEqual(manifest['source']['sha256'], hashlib.sha256(self.entry_text.encode('utf-8')).hexdigest())
        self.assertNotIn(str(self.laptop_home), json.dumps(state['artifact_id']))
        self.assertEqual(bundle['laptop_current']['version_id'], version)

    def test_the_laptop_link_names_the_alias_path_and_the_record_keeps_the_fixed_path(self):
        """The link a person is given names the alias path; the recorded open path stays the version's own."""
        self.laptop_config()
        done = self.run_show(str(self.page), '--name', 'analysis')
        self.assertEqual(done.returncode, 0, done.stderr)
        rid = self.registered_id()
        base = (self.laptop_home / 'agent_delivery').resolve()
        expected = 'file://' + str(base) + '/' + quote('analysis/분석 결과.html')
        self.assertIn('Link (laptop file): ' + expected, done.stdout)
        status = self.show_json('--status', rid)['bundles'][0]
        self.assertEqual(status['laptop']['url'], expected)
        self.assertEqual(status['laptop_current']['url'], expected)
        state = self.delivery(rid)
        fixed = f"{D.STORE}/{rid}/v/{state['verified']['version_id']}/분석 결과.html"
        self.assertEqual(state['verified']['open'], fixed)          # other programs read the fixed path
        self.assertEqual(status['laptop_current']['open'], fixed)

    def test_the_laptop_link_stays_fixed_when_no_alias_points_at_the_version(self):
        """No name alias at this version: the link people are given stays the version's fixed path."""
        self.laptop_config()
        report = self.show_json(str(self.page), '--name', 'analysis', extra={
            'FAKE_SSH_RECV_FROM': 'place_alias || return 1',
            'FAKE_SSH_RECV_TO': ': || return 1'})['bundle']          # the alias is never placed
        laptop, rid = report['laptop'], report['id']
        self.assertEqual(laptop['state'], 'arrived')
        base = (self.laptop_home / 'agent_delivery').resolve()
        self.assertFalse((base / 'analysis').exists())              # no alias was placed
        state = self.delivery(rid)
        fixed = f"{D.STORE}/{rid}/v/{laptop['version_id']}/분석 결과.html"
        self.assertEqual(laptop['url'], 'file://' + str(base) + '/' + quote(fixed))
        self.assertEqual(state['verified']['open'], fixed)

    def test_same_size_other_bytes_fail_the_check_and_every_checked_copy_stays(self):
        self.laptop_config()
        first = self.show_json(str(self.page), '--name', 'analysis')['bundle']
        rid, old = first['id'], first['laptop']['version_id']
        success = self.delivery(rid)['last_success_at']
        time.sleep(1.1)                       # the next attempt is visibly later
        (self.page / 'notes.txt').write_text('changed', encoding='utf-8')
        done = self.run_show(str(self.page), extra={'FAKE_SSH_MODE': 'flip'})
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn('Laptop: copy incomplete (5/6 files match)', done.stdout)
        self.assertIn('Laptop: the last verified copy still opens: ' + first['laptop']['url'], done.stdout)
        self.assertNotIn('Link (laptop file)', done.stdout)                     # the new copy is not offered
        state = self.delivery(rid)
        new = state['target']['version_id']
        self.assertNotEqual(new, old)
        self.assertEqual((state['target']['state'], state['target']['received'], state['target']['mismatched'],
                          state['target']['reasons']), ('failed', 5, ['style.css'], ['hash-mismatch']))
        self.assertEqual((state['verified']['version_id'], state['last_success_at']), (old, success))
        self.assertNotEqual(state['last_attempt_at'], success)
        self.assertNotIn(new, state['versions'])
        self.assertEqual(self.opened(rid, old, 'notes.txt'), b'unrelated work beside the page')
        status = self.show_json('--status', rid)['bundles'][0]
        self.assertEqual((status['states'], status['laptop']['state'], status['laptop']['mismatched_paths']),
                         (['pending'], 'mismatch', ['style.css']))
        # The next hand-over sends only the damaged file; the earlier version stays and still opens.
        log = self.tar_log()
        again = self.show_json(str(self.page), extra={'FAKE_SSH_TAR_LOG': str(log)})['bundle']['laptop']
        self.assertEqual((again['state'], again['sent'], again['version_id']), ('arrived', 1, new))
        self.assertEqual(self.payloads(log), [['style.css']])
        self.assertEqual(sorted(p.name for p in (self.store(rid) / 'v').iterdir()), sorted([old, new]))
        self.assertEqual(self.opened(rid, old, 'notes.txt'), b'unrelated work beside the page')
        self.assertEqual(self.opened(rid, new, 'notes.txt'), b'changed')
        self.assertEqual(self.delivery(rid)['verified']['version_id'], new)

    def test_an_extra_file_fails_the_check_and_nothing_unchecked_opens(self):
        self.laptop_config()
        done = self.run_show(str(self.page), '--name', 'analysis', extra={'FAKE_SSH_MODE': 'extra'})
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn('Laptop: copy incomplete (6/6 files match)', done.stdout)
        self.assertIn('Laptop: 1 files that were not sent are in the new copy; it was not used', done.stdout)
        for line in ('Link (laptop file)', 'last verified copy', 'Laptop: arrival confirmed'):
            self.assertNotIn(line, done.stdout)
        self.assertFalse(os.path.lexists(self.laptop_home / 'agent_delivery' / 'analysis'))
        report = self.show_json('--status')['bundles'][0]
        self.assertEqual((report['states'], report['laptop']['extra'], report['laptop_current']), (['pending'], 1, None))
        state = self.delivery(report['id'])
        self.assertEqual((state['verified'], state['last_success_at'], state['versions']), (None, None, {}))
        self.assertEqual((state['target']['state'], state['target']['extra'], state['target']['extra_count'],
                          state['target']['reasons']), ('failed', ['extra.bin'], 1, ['extra-files']))
        # Next time the stray file is removed and every file already there is kept: nothing is sent.
        log = self.tar_log()
        done = self.run_show(str(self.page), extra={'FAKE_SSH_TAR_LOG': str(log)})
        self.assertIn('Laptop: arrival confirmed (6 files', done.stdout)
        self.assertIn('Laptop: 0 of 6 files sent; the rest were already there and verified', done.stdout)
        self.assertEqual(self.payloads(log), [[]])
        self.assertFalse((self.laptop_home / 'agent_delivery' / 'analysis' / 'extra.bin').exists())

    def test_a_copy_cut_off_continues_with_only_the_files_that_did_not_arrive(self):
        self.laptop_config()
        log = self.tar_log()
        done = self.run_show(str(self.page), '--name', 'analysis',
                             extra={'FAKE_SSH_MODE': 'cut', 'FAKE_SSH_CUT_AT': '영상/clip.mp4', 'FAKE_SSH_TAR_LOG': str(log)})
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn('No link to open on the laptop — the copy stopped', done.stdout)
        self.assertFalse(os.path.lexists(self.laptop_home / 'agent_delivery' / 'analysis'))
        rid = self.show_json('--status')['bundles'][0]['id']
        state = self.delivery(rid)
        self.assertEqual((state['verified'], state['target']['state'], state['target']['received'],
                          state['target']['mismatched']), (None, 'interrupted', 5, ['영상/clip.mp4']))
        self.assertIn('interrupted', state['target']['reasons'])
        done = self.run_show(str(self.page), extra={'FAKE_SSH_TAR_LOG': str(log)})
        self.assertIn('Laptop: arrival confirmed (6 files', done.stdout)
        self.assertIn('Laptop: 1 of 6 files sent; the rest were already there and verified', done.stdout)
        self.assertEqual([len(sent) for sent in self.payloads(log)], [6, 1])
        self.assertEqual(self.payloads(log)[1], ['영상/clip.mp4'])
        version = self.delivery(rid)['verified']['version_id']
        self.assertEqual(self.opened(rid, version, '영상/clip.mp4'), self.video)
        cut = list((self.store(rid) / 'incoming').iterdir())
        self.assertEqual([p.name.split('.')[0] for p in cut], [version])          # only the cut copy, copied from
        self.age(cut[0], 11 * 60)
        self.show_json(str(self.page))
        self.assertEqual(self.receiving(rid), [])

    def test_the_same_version_again_keeps_both_ids_and_makes_nothing_new(self):
        self.laptop_config()
        log = self.tar_log()
        first = self.show_json(str(self.page), '--name', 'analysis', extra={'FAKE_SSH_TAR_LOG': str(log)})['bundle']
        rid, version, before = first['id'], first['laptop']['version_id'], self.delivery(first['id'])
        again = self.show_json(str(self.page), extra={'FAKE_SSH_TAR_LOG': str(log)})['bundle']['laptop']
        self.assertEqual((again['state'], again['sent'], again['reused']), ('arrived', 0, True))
        self.assertEqual((again['version_id'], again['artifact']['artifact_id']),
                         (version, first['laptop']['artifact']['artifact_id']))
        self.assertNotEqual(again['attempt_id'], first['laptop']['attempt_id'])         # a new attempt, the same pair
        self.assertEqual([len(sent) for sent in self.payloads(log)], [6, 0])
        self.assertEqual(sorted(p.name for p in (self.store(rid) / 'v').iterdir()), [version])
        self.assertEqual(sorted(p.name for p in (self.store(rid) / 'manifests').iterdir()), [version + '.json'])
        self.assertEqual(self.receiving(rid), [])
        self.assertEqual(sorted(p.name for p in (self.laptop_home / 'agent_delivery').iterdir()),
                         ['.hearting-delivery', 'analysis', 'index.html'])
        after = self.delivery(rid)
        self.assertEqual((after['verified']['version_id'], after['target']['attempt_id']), (version, again['attempt_id']))
        self.assertEqual(after['versions'][version]['created_at'], before['versions'][version]['created_at'])
        self.assertEqual(after['versions'][version]['verified_at'], before['versions'][version]['verified_at'])

    def test_the_same_ids_with_other_content_are_kept_as_a_conflict(self):
        self.laptop_config()
        first = self.show_json(str(self.page), '--name', 'analysis')['bundle']
        rid, version = first['id'], first['laptop']['version_id']
        manifest = self.store(rid) / 'manifests' / f'{version}.json'
        recorded = manifest.read_text(encoding='utf-8').replace(first['laptop']['bundle_sha256'], '0' * 64)
        manifest.write_text(recorded, encoding='utf-8')         # as if this version had been sent with other bytes
        done = self.run_show(str(self.page))
        self.assertIn('No link to open this version on the laptop — the laptop holds other content under the same version; left as it is',
                      done.stdout)
        state = self.delivery(rid)
        self.assertEqual((state['target']['state'], state['verified']['version_id']), ('conflict', version))
        self.assertEqual((state['conflicts'][-1]['recorded_bundle_sha256'], state['conflicts'][-1]['sent_bundle_sha256']),
                         ('0' * 64, first['laptop']['bundle_sha256']))
        self.assertEqual(manifest.read_text(encoding='utf-8'), recorded)            # nothing rewritten

    def test_an_earlier_format_folder_still_opens_until_a_checked_version_replaces_it(self):
        self.laptop_config()
        rid = self.show_json(str(self.page), '--name', 'analysis', extra={'FAKE_SSH_MODE': 'down'})['bundle']['id']
        base = self.laptop_home / 'agent_delivery'
        old = base / 'analysis'
        old.mkdir(parents=True)
        (old / '.hearting-show').write_text(rid + '\n')
        (old / '분석 결과.html').write_text('earlier copy', encoding='utf-8')
        theirs = base / 'someone'
        theirs.mkdir()
        (theirs / '.hearting-show').write_text('0badc0de\n')
        (theirs / 'index.html').write_text('another hand-over')
        done = self.run_show(str(self.page), extra={'FAKE_SSH_MODE': 'flip'})
        self.assertIn('Laptop: copy incomplete (5/6 files match)', done.stdout)
        self.assertIn('Laptop: the last verified copy still opens: file://' + str(base.resolve() / 'analysis'), done.stdout)
        self.assertFalse(old.is_symlink())
        self.assertEqual(self.delivery(rid)['verified']['version_id'], 'legacy')
        done = self.run_show(str(self.page))
        self.assertIn('Laptop: arrival confirmed', done.stdout)
        self.assertTrue(old.is_symlink())
        self.assertEqual((old / '분석 결과.html').read_text(encoding='utf-8'), self.entry_text)
        state = self.delivery(rid)
        legacy = [v for v in state['versions'] if v.startswith('legacy-')]
        self.assertEqual(len(legacy), 1)
        self.assertEqual(self.opened(rid, legacy[0], '분석 결과.html'), 'earlier copy'.encode())
        self.assertFalse(theirs.is_symlink())
        self.assertEqual(sorted(p.name for p in theirs.iterdir()), ['.hearting-show', 'index.html'])

    def test_nothing_is_written_under_the_cairn_folder(self):
        self.laptop_config()
        cairn = self.laptop_home / 'agent_delivery' / 'cairn' / 'incoming'
        cairn.mkdir(parents=True)
        (cairn / 'note.txt').write_text('Cairn\'s own')
        bundle = self.show_json(str(self.page), '--name', 'cairn')['bundle']
        self.assertEqual(bundle['laptop']['state'], 'arrived')
        self.assertEqual(Path(bundle['laptop']['dir']).name, 'cairn-' + bundle['id'])
        self.assertEqual([str(p.relative_to(cairn.parent)) for p in sorted(cairn.parent.rglob('*'))],
                         ['incoming', 'incoming/note.txt'])

    def make_deck(self, root, body):
        (root / 'img').mkdir(parents=True, exist_ok=True)
        (root / 'type').mkdir(exist_ok=True)
        (root / 'img' / 'figure.png').write_bytes(b'\x89PNG-figure')
        (root / 'type' / 'body.woff2').write_bytes(b'wOF2' + bytes(range(64)))
        (root / 'style.css').write_text('@font-face { font-family: B; src: url("type/body.woff2") } body { font-family: B }')
        (root / 'index.html').write_text('<!doctype html><link rel="stylesheet" href="style.css">'
                                         f'<img src="img/figure.png"><p>{body}</p>', encoding='utf-8')

    def test_v1_opens_while_v2_is_cut_or_broken_and_both_open_once_v2_arrives(self):
        """The three synthetic cases agreed with Cairn (HTML, picture and font)."""
        self.laptop_config()
        deck = self.base / 'work' / 'deck'
        self.make_deck(deck, 'version one')
        v1 = self.show_json(str(deck), '--name', 'deck')['bundle']
        rid, one = v1['id'], v1['laptop']['version_id']
        first_success = self.delivery(rid)['last_success_at']
        alias = self.laptop_home / 'agent_delivery' / 'deck'
        # 1. v2 is cut just before its font: v2 does not open, v1 does.
        self.make_deck(deck, 'version two')
        log = self.tar_log()
        done = self.run_show(str(deck), extra={'FAKE_SSH_MODE': 'cut', 'FAKE_SSH_CUT_AT': 'type/body.woff2@start',
                                               'FAKE_SSH_TAR_LOG': str(log)})
        self.assertIn('No link to open this version on the laptop — the copy stopped', done.stdout)
        self.assertIn('Laptop: the last verified copy still opens: ' + v1['laptop']['url'], done.stdout)
        state = self.delivery(rid)
        two = state['target']['version_id']
        self.assertEqual((state['target']['state'], state['target']['missing'], state['verified']['version_id']),
                         ('interrupted', ['type/body.woff2'], one))
        self.assertEqual(state['target']['reasons'], ['interrupted', 'missing-files'])
        self.assertEqual(state['last_success_at'], first_success)
        self.assertNotIn(two, state['versions'])
        self.assertIn(b'version one', self.opened(rid, one, 'index.html'))
        self.assertIn(b'version one', (alias / 'index.html').read_bytes())
        # 2. Only the font is sent again, with other bytes of the same length: v2 fails, v1 still opens.
        done = self.run_show(str(deck), extra={'FAKE_SSH_MODE': 'flip', 'FAKE_SSH_FLIP': 'type/body.woff2',
                                               'FAKE_SSH_TAR_LOG': str(log)})
        self.assertIn('Laptop: copy incomplete (3/4 files match)', done.stdout)
        self.assertEqual(self.payloads(log)[1], ['type/body.woff2'])
        state = self.delivery(rid)
        self.assertEqual((state['target']['state'], state['target']['mismatched'], state['target']['reasons']),
                         ('failed', ['type/body.woff2'], ['hash-mismatch']))
        self.assertEqual((state['verified']['version_id'], state['last_success_at']), (one, first_success))
        self.assertIn(b'version one', (alias / 'index.html').read_bytes())
        # 3. A whole v2 arrives: v1 and v2 each open their own content, again and again.
        time.sleep(1.1)                       # the new success is visibly later
        done = self.run_show(str(deck), extra={'FAKE_SSH_TAR_LOG': str(log)})
        self.assertIn('Laptop: arrival confirmed (4 files', done.stdout)
        self.assertEqual(self.payloads(log)[2], ['type/body.woff2'])
        self.assertIn(b'version one', self.opened(rid, one, 'index.html'))
        self.assertIn(b'version two', self.opened(rid, two, 'index.html'))
        self.assertEqual(self.opened(rid, two, 'type/body.woff2'), (deck / 'type' / 'body.woff2').read_bytes())
        self.assertNotEqual(self.delivery(rid)['last_success_at'], first_success)
        again = self.show_json(str(deck), extra={'FAKE_SSH_TAR_LOG': str(log)})['bundle']['laptop']
        self.assertEqual((again['state'], again['sent'], self.payloads(log)[3]), ('arrived', 0, []))
        self.assertEqual(sorted(p.name for p in (self.store(rid) / 'v').iterdir()), sorted([one, two]))
        # A file changed on the laptop is never written over by sending the same version again.
        published = self.store(rid) / 'v' / two / 'index.html'
        published.write_text('edited on the laptop', encoding='utf-8')
        done = self.run_show(str(deck), extra={'FAKE_SSH_TAR_LOG': str(log)})
        self.assertIn('Laptop: this version is already there but only 3/4 files match; files changed or removed '
                      'there are left as they are', done.stdout)
        self.assertNotIn('Laptop: arrival confirmed', done.stdout)
        self.assertEqual(self.payloads(log)[4], [])
        self.assertEqual(published.read_text(encoding='utf-8'), 'edited on the laptop')
        state = self.delivery(rid)
        self.assertEqual(state['versions'][two]['device_changes'], {'changed': ['index.html'], 'missing': [], 'extra': []})
        self.assertEqual(state['verified']['version_id'], two)
        self.assertIn(b'version one', self.opened(rid, one, 'index.html'))
        self.assertEqual(sorted(state['versions']), sorted([one, two]))

    def test_the_artifact_id_is_the_producers_and_provenance_is_optional(self):
        root = self.base / 'proj' / '.agent_reports'
        cycle = root / 'campaigns' / '2026-12-01_c' / '2026-12-16_cy'
        page = cycle / 'artifacts' / 'designs' / 'deck'
        page.mkdir(parents=True)
        (page / 'index.html').write_text('<title>Deck</title>', encoding='utf-8')
        sha = hashlib.sha256((page / 'index.html').read_bytes()).hexdigest()
        (cycle / '.cycle.json').write_text(json.dumps({'campaign_id': 'camp_1', 'cycle_id': 'cyc_ab12'}))
        opened = root / '.runtime' / 'artifact-producer' / 'v1' / 'open-manifests'
        opened.mkdir(parents=True)
        revision = {'artifact_id': 'art_deck', 'artifact_revision_id': 'arev_deck', 'content_digest': 'sha256:' + sha,
                    'locator': {'kind': 'cycle-relative', 'path': 'artifacts/designs/deck/index.html'}}
        (opened / 'cyc_ab12.json').write_text(json.dumps({'manifest_id': 'man_1', 'cycle': {'cycle_id': 'cyc_ab12'},
                                                          'artifact_revisions': [revision]}))
        ref = D.artifact_ref(str(page), 'index.html', sha)
        self.assertEqual(ref, {'artifact_id': 'art_deck', 'kind': 'producer', 'locator': 'artifacts/designs/deck/index.html',
                               'manifest_id': 'man_1', 'cycle_id': 'cyc_ab12', 'artifact_revision_id': 'arev_deck'})
        extra = D.provenance(str(page), 'index.html', sha, {'title': 'Deck', 'campaign_key': 'c', 'item': 'deck'})
        self.assertEqual(extra['source'], {'sha256': sha, 'path': 'campaigns/2026-12-01_c/2026-12-16_cy/artifacts/'
                                                                     'designs/deck/index.html'})
        self.assertEqual(extra['work'], {'campaign_id': 'camp_1', 'cycle_id': 'cyc_ab12', 'campaign_key': 'c', 'item': 'deck'})
        self.assertEqual(extra['display_name'], 'Deck')
        # Not listed by the producer: a stable ID from the path below the root, the same on every call.
        (opened / 'cyc_ab12.json').write_text(json.dumps({'artifact_revisions': []}))
        first = D.artifact_ref(str(page), 'index.html', sha)
        self.assertEqual((first['kind'], first), ('root-path', D.artifact_ref(str(page), 'index.html', None)))
        self.assertRegex(first['artifact_id'], r'^show_[0-9a-f]{32}$')

    CONTROL = ('manifest.tsv', 'manifest.json', 'tx-ok.0', 'tx-bad.1')

    def leftovers(self, rid):
        """Scratch a receive may leave in the delivery folder: none once it ends."""
        return sorted(p.name for p in self.store(rid).iterdir() if p.name.startswith(('.ctl-', '.wk-', '.rx-', '.raced-', '.delivery-')))

    def test_a_copy_cut_in_its_control_members_changes_nothing_that_opens(self):
        self.laptop_config()
        rid = self.show_json(str(self.page), '--name', 'analysis', extra={'FAKE_SSH_MODE': 'down'})['bundle']['id']
        base = self.laptop_home / 'agent_delivery'
        old = base / 'analysis'
        old.mkdir(parents=True)
        (old / '.hearting-show').write_text(rid + '\n')
        (old / '분석 결과.html').write_text('earlier copy', encoding='utf-8')

        def cut(member):
            done = self.run_show(str(self.page), extra={'FAKE_SSH_MODE': 'cut', 'FAKE_SSH_CUT_AT': member})
            self.assertEqual(done.returncode, 0, done.stderr)
            self.assertRegex(done.stdout, r'No link to open (this version )?on the laptop — the copy stopped', member)
            self.assertEqual(self.receiving(rid), [], member)
            self.assertEqual(self.leftovers(rid), [], member)
            return done

        # new, first delivery over an earlier-format folder: nothing is published or moved.
        for member in self.CONTROL + ('ready@start',):
            cut(member)
            self.assertFalse(old.is_symlink(), member)
            self.assertEqual((old / '분석 결과.html').read_text(encoding='utf-8'), 'earlier copy')
            self.assertEqual(list((self.store(rid) / 'v').iterdir()), [], member)
            state = self.delivery(rid)                          # whole JSON, earlier record kept
            self.assertEqual((state['target']['state'], state['verified']['version_id']), ('receiving', 'legacy'))
            self.assertIn('legacy', state['versions'])
        one = self.show_json(str(self.page))['bundle']['laptop']['version_id']
        self.assertEqual(os.readlink(old), f'{D.STORE}/{rid}/v/{one}')
        # same: the state file and the alias stay byte for byte.
        before, success = (self.store(rid) / 'delivery.json').read_bytes(), self.delivery(rid)['last_success_at']
        for member in self.CONTROL:
            cut(member)
            self.assertEqual((self.store(rid) / 'delivery.json').read_bytes(), before, member)
            self.assertEqual(os.readlink(old), f'{D.STORE}/{rid}/v/{one}')
        # new over a verified version: it keeps opening, and the record keeps it.
        (self.page / 'notes.txt').write_text('changed', encoding='utf-8')
        for member in self.CONTROL:
            cut(member)
            state = self.delivery(rid)
            self.assertEqual((state['target']['state'], state['verified']['version_id'], state['last_success_at']),
                             ('receiving', one, success), member)
            self.assertIn(one, state['versions'])
            self.assertEqual(sorted(p.name for p in (self.store(rid) / 'v').iterdir() if not p.name.startswith('legacy-')),
                             [one], member)
            self.assertEqual(os.readlink(old), f'{D.STORE}/{rid}/v/{one}')
        # conflict: the recorded version is not touched, and no conflict is half-recorded.
        (self.page / 'notes.txt').write_text('unrelated work beside the page', encoding='utf-8')
        manifest = self.store(rid) / 'manifests' / f'{one}.json'
        manifest.write_text(re.sub(r'"bundle_sha256": "[0-9a-f]{64}"', '"bundle_sha256": "' + '0' * 64 + '"',
                                   manifest.read_text(encoding='utf-8'), count=1), encoding='utf-8')
        before, recorded = (self.store(rid) / 'delivery.json').read_bytes(), manifest.read_bytes()
        for member in self.CONTROL:
            cut(member)
            self.assertEqual((self.store(rid) / 'delivery.json').read_bytes(), before, member)
            self.assertEqual(manifest.read_bytes(), recorded)

    def test_a_choosing_call_cut_short_never_reads_as_a_missing_version(self):
        self.laptop_config()
        first = self.show_json(str(self.page), '--name', 'analysis')['bundle']
        rid, one = first['id'], first['laptop']['version_id']
        published = self.store(rid) / 'v' / one / 'style.css'
        published.write_text('body { color: red }', encoding='utf-8')      # changed on the laptop
        before = self.delivery(rid)
        record = next(iter(json.loads((self.state / 'hearting' / 'show' / 'bundles.json').read_text())['bundles'].values()))
        bundle = {k: record.get(k) for k in ('id', 'name', 'source', 'entry', 'about')}
        _, _, files = D.check_bundle(self.page, bundle['entry'])
        laptop = {'ssh_host': 'localhost', 'dir': '~/agent_delivery'}

        def deliver(slow_at):
            env = {**self.env, 'FAKE_SSH_SLOW_AT': slow_at, 'FAKE_SSH_SLOW': '4'}
            with mock.patch.dict(os.environ, env), mock.patch.object(D, 'CHOOSE_SECONDS', 1.5):
                return D.copy_to_laptop(laptop, bundle, self.page, files)

        # The time runs out after the call said the version is there: it is checked there, not sent.
        result = deliver('printf "@@inventoried')
        self.assertEqual((result['state'], result['sent'], result['reused'], result['matched']), ('mismatch', 0, True, 5))
        self.assertEqual(result['device_changes'], {'changed': ['style.css'], 'missing': [], 'extra': []})
        self.assertEqual(self.receiving(rid), [])
        state = self.delivery(rid)
        self.assertEqual(state['versions'][one]['verified_at'], before['versions'][one]['verified_at'])
        self.assertEqual(state['versions'][one]['device_changes']['changed'], ['style.css'])
        self.assertEqual(state['last_success_at'], before['last_success_at'])
        self.assertEqual(published.read_text(encoding='utf-8'), 'body { color: red }')
        # The time runs out before it said so: nothing is sent and nothing changes there.
        written = (self.store(rid) / 'delivery.json').read_bytes()
        result = deliver('printf "@@scan')
        self.assertEqual((result['state'], result['reason']), ('missing', 'slow'))
        self.assertNotIn('sent', result)
        self.assertEqual((self.store(rid) / 'delivery.json').read_bytes(), written)
        self.assertEqual(self.receiving(rid), [])

    def test_a_decomposed_listing_names_no_extra_but_a_real_one(self):
        """A laptop listing Hangul names decomposed (macOS) names no extra for them; a file really left is named."""
        self.laptop_config()
        first = self.show_json(str(self.page), '--name', 'analysis')['bundle']
        rid, one = first['id'], first['laptop']['version_id']
        (self.store(rid) / 'v' / one / 'style.css').write_text('body { color: red }', encoding='utf-8')
        seen = self.show_json(str(self.page), extra={'FAKE_SSH_NFD': '1'})['bundle']['laptop']
        self.assertEqual(seen['state'], 'mismatch')
        self.assertEqual(seen['device_changes'], {'changed': ['style.css'], 'missing': [], 'extra': []})
        self.assertEqual(self.delivery(rid)['versions'][one]['device_changes']['extra'], [])
        (self.store(rid) / 'v' / one / '남은 파일.txt').write_text('left', encoding='utf-8')
        seen = self.show_json(str(self.page), extra={'FAKE_SSH_NFD': '1'})['bundle']['laptop']
        self.assertEqual(seen['device_changes']['extra'], ['남은 파일.txt'])
        self.assertEqual(self.delivery(rid)['versions'][one]['device_changes']['extra'], ['남은 파일.txt'])

    def test_an_unreadable_state_file_is_kept_and_no_version_drops_out(self):
        self.laptop_config()
        first = self.show_json(str(self.page), '--name', 'analysis')['bundle']
        rid, one = first['id'], first['laptop']['version_id']
        path = self.store(rid) / 'delivery.json'
        text = path.read_text(encoding='utf-8')
        success = json.loads(text)['last_success_at']
        cut_at = text.index('\n', text.index('"last_success_at"')) + 1
        path.write_text(text[:cut_at], encoding='utf-8')            # as a reader would find a broken file
        (self.page / 'notes.txt').write_text('changed', encoding='utf-8')
        done = self.run_show(str(self.page), extra={'FAKE_SSH_MODE': 'flip'})
        self.assertIn('Laptop: copy incomplete (5/6 files match)', done.stdout)
        state = self.delivery(rid)
        self.assertEqual((state['target']['state'], state['verified']['version_id'], state['last_success_at']),
                         ('failed', one, success))
        self.assertEqual(state['versions'][one]['bundle_sha256'], first['laptop']['bundle_sha256'])
        kept = list(self.store(rid).glob('delivery.unreadable-*.json'))
        self.assertEqual([p.read_text(encoding='utf-8') for p in kept], [text[:cut_at]])
        two = self.show_json(str(self.page))['bundle']['laptop']['version_id']
        self.assertEqual(sorted(self.delivery(rid)['versions']), sorted([one, two]))
        self.assertEqual(len(list(self.store(rid).glob('delivery.unreadable-*.json'))), 1)

    def test_a_version_published_meanwhile_is_checked_and_never_nested(self):
        self.laptop_config()
        bundle = self.show_json(str(self.page), '--name', 'analysis', extra={'FAKE_SSH_MODE': 'race'})['bundle']
        rid, one = bundle['id'], bundle['laptop']['version_id']
        self.assertEqual(bundle['laptop']['state'], 'arrived')
        self.assertFalse((self.store(rid) / 'v' / one / one).exists())
        self.assertEqual(sorted(p.name for p in (self.store(rid) / 'v').iterdir()), [one])
        self.assertEqual(self.receiving(rid), [])
        self.assertEqual(self.leftovers(rid), [])
        self.assertEqual(self.opened(rid, one, '영상/clip.mp4'), self.video)

    def test_a_delivery_folder_that_is_a_link_is_left_alone(self):
        self.laptop_config()
        first = self.show_json(str(self.page), '--name', 'analysis')['bundle']
        rid, one = first['id'], first['laptop']['version_id']
        outside = self.base / 'outside'
        outside.mkdir()
        (self.store(rid) / 'incoming').rmdir()                                 # the shared folder, empty
        (self.store(rid) / 'incoming').symlink_to(outside)
        (self.page / 'notes.txt').write_text('changed', encoding='utf-8')
        done = self.run_show(str(self.page))
        self.assertIn('No link to open this version on the laptop — a Hearting folder on the laptop is a link; left alone', done.stdout)
        self.assertEqual(list(outside.iterdir()), [])
        self.assertEqual(os.readlink(self.laptop_home / 'agent_delivery' / 'analysis'), f'{D.STORE}/{rid}/v/{one}')

    def test_a_copy_cut_before_its_end_member_waits_and_the_next_send_publishes_it(self):
        self.laptop_config()
        first = self.show_json(str(self.page), '--name', 'analysis')['bundle']
        rid, one = first['id'], first['laptop']['version_id']
        success = self.delivery(rid)['last_success_at']
        alias = self.laptop_home / 'agent_delivery' / 'analysis'
        time.sleep(1.1)
        (self.page / 'notes.txt').write_text('changed', encoding='utf-8')
        done = self.run_show(str(self.page), extra={'FAKE_SSH_MODE': 'cut', 'FAKE_SSH_CUT_AT': 'end@start'})
        self.assertIn('No link to open this version on the laptop — the copy stopped', done.stdout)
        state = self.delivery(rid)
        two = state['target']['version_id']
        self.assertEqual((state['target']['state'], state['target']['reasons'], state['target']['received']),
                         ('interrupted', ['interrupted'], 6))                # every file checked, the end never came
        self.assertEqual((state['verified']['version_id'], state['last_success_at']), (one, success))
        self.assertNotIn(two, state['versions'])
        self.assertFalse((self.store(rid) / 'v' / two).exists())
        self.assertEqual(os.readlink(alias), f'{D.STORE}/{rid}/v/{one}')
        incoming = next((self.store(rid) / 'incoming').glob(two + '.*'))        # this send's own folder
        self.assertEqual((incoming / 'notes.txt').read_text(), 'changed')
        self.assertEqual((incoming / '영상' / 'clip.mp4').read_bytes(), self.video)
        # The next send has nothing to send: it copies the waiting files into its own folder, checks, publishes.
        log = self.tar_log()
        again = self.show_json(str(self.page), extra={'FAKE_SSH_TAR_LOG': str(log)})['bundle']['laptop']
        self.assertEqual((again['state'], again['sent'], again['version_id']), ('arrived', 0, two))
        self.assertEqual(self.payloads(log), [[]])
        state = self.delivery(rid)
        self.assertEqual(state['verified']['version_id'], two)
        self.assertNotEqual(state['last_success_at'], success)
        self.assertEqual(os.readlink(alias), f'{D.STORE}/{rid}/v/{two}')
        self.assertTrue(self.published_matches(rid, two))
        self.assertEqual((incoming / 'notes.txt').read_text(), 'changed')       # copied from, never moved

    def test_a_version_missing_a_file_on_the_laptop_is_not_opened(self):
        """Cairn's check: an edited version still opens; one missing a listed file does not, and the whole one before it does."""
        self.laptop_config()
        for gone in ('index.html', 'doc.css'):
            with self.subTest(gone=gone):
                name = 'doc-' + gone.replace('.', '-')
                deck = self.base / 'work' / name
                deck.mkdir(parents=True)
                (deck / 'index.html').write_text('<link rel="stylesheet" href="doc.css"><h1>demo</h1>', encoding='utf-8')
                (deck / 'doc.css').write_text('h1{color:blue}')
                base = self.show_json(str(deck), '--name', name)['bundle']
                rid, older = base['id'], base['laptop']['version_id']
                (deck / 'doc.css').write_text('h1{color:' + gone + '}')
                newer = self.show_json(str(deck))['bundle']['laptop']['version_id']
                store, alias = self.store(rid), self.laptop_home / 'agent_delivery' / name
                published = store / 'v' / newer
                # Edited there, nothing missing: it stays the one that opens, the edit untouched.
                (published / 'index.html').write_text((deck / 'index.html').read_text() + '<p>edited</p>', encoding='utf-8')
                edited = self.show_json(str(deck))['bundle']
                state = self.delivery(rid)
                self.assertEqual((state['verified']['version_id'], state['versions'][newer]['openable']), (newer, True))
                self.assertEqual(state['versions'][newer]['device_changes']['changed'], ['index.html'])
                self.assertNotEqual(edited['laptop']['state'], 'arrived')
                self.assertIn('<p>edited</p>', (published / 'index.html').read_text())
                success, verified_at = state['last_success_at'], state['versions'][newer]['verified_at']
                # A listed file gone there: not openable; the whole older version opens, the record stays.
                (published / gone).rename(self.base / f'{name}-{gone}')
                done = self.run_show(str(deck))
                self.assertNotIn('Laptop: arrival confirmed', done.stdout)
                self.assertIn('Laptop: the last verified copy still opens: file://', done.stdout)
                self.assertIn(f'/{name}/index.html', done.stdout)      # the alias points at the older version
                state = self.delivery(rid)
                self.assertEqual((state['verified']['version_id'], state['last_success_at']), (older, success))
                self.assertEqual((state['versions'][newer]['openable'], state['versions'][older]['openable']), (False, True))
                self.assertEqual(state['versions'][newer]['verified_at'], verified_at)
                self.assertIn(gone, state['versions'][newer]['device_changes']['missing'])
                self.assertFalse((published / gone).exists())                   # never put back
                self.assertEqual(os.readlink(alias), f'{D.STORE}/{rid}/v/{older}')
                self.assertTrue((self.laptop_home / 'agent_delivery' / state['verified']['open']).is_file())
                # Nothing whole: nothing opens, and the history and the last success stay.
                (store / 'v' / older / 'index.html').rename(self.base / f'{name}-older-entry')
                report = self.show_json(str(deck))['bundle']
                self.assertEqual((report['laptop']['state'], report['laptop_current']), ('mismatch', None))
                state = self.delivery(rid)
                self.assertEqual((state['verified'], state['last_success_at'], sorted(state['versions'])),
                                 (None, success, sorted([older, newer])))
                self.assertEqual({v['openable'] for v in state['versions'].values()}, {False})
                # A new version cut short changes none of that: nothing whole is never named as what opens.
                (deck / 'doc.css').write_text('h1{color:' + gone + '-again}')
                for member in ('manifest.tsv', 'end@start'):
                    done = self.run_show(str(deck), extra={'FAKE_SSH_MODE': 'cut', 'FAKE_SSH_CUT_AT': member})
                    self.assertIn('No link to open on the laptop — the copy stopped', done.stdout, member)
                    self.assertNotIn('last verified copy', done.stdout, member)
                    state = self.delivery(rid)
                    self.assertEqual((state['verified'], state['last_success_at']), (None, success), member)
                    self.assertIsNone(self.show_json('--status', name)['bundles'][0]['laptop_current'], member)

    def start_show(self, *args, extra=None):
        """A hand-over left running in the background (two at once)."""
        process = subprocess.Popen([sys.executable, str(TOOL), *args, '--json'], cwd=self.base,
                                   env={**self.env, **(extra or {})}, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                   text=True)
        self.addCleanup(lambda: process.poll() is None and process.kill())
        return process

    def wait_for(self, path, seconds=60):
        deadline = time.monotonic() + seconds
        while not path.exists():
            self.assertLess(time.monotonic(), deadline, f'{path} never appeared')
            time.sleep(0.1)

    def published_matches(self, rid, version):
        """Every file of a published version is the one its list names (nothing written into it after the check)."""
        manifest = json.loads((self.store(rid) / 'manifests' / f'{version}.json').read_text(encoding='utf-8'))
        folder = self.store(rid) / 'v' / version
        return all((folder / row['path']).is_file()
                   and hashlib.sha256((folder / row['path']).read_bytes()).hexdigest() == row['sha256']
                   for row in manifest['files'])

    # -- sends that overlap: none waits, none writes where another does ---------------
    def streaming(self, *args, at='notes.txt:5', extra=None):
        """A send held half way through a file (its tar still writing into its own folder)."""
        flags = self.base / f'flags-{time.monotonic_ns()}'
        flags.mkdir()
        process = self.start_show(*args, extra={'FAKE_SSH_PAUSE_IN': at, 'FAKE_SSH_FLAGS': str(flags), **(extra or {})})
        self.wait_for(flags / 'paused')
        return process, flags

    def finish(self, process, flags):
        (flags / 'go').touch()
        out, err = process.communicate(timeout=120)
        self.assertTrue(out, err)
        return json.loads(out)['bundle']['laptop']

    @staticmethod
    def age(path, seconds):
        """Make a folder and everything in it look untouched for that long (as time passing would)."""
        then = (time.time() - seconds,) * 2
        for folder, dirs, files in os.walk(path):
            for name in dirs + files:
                os.utime(os.path.join(folder, name), then, follow_symlinks=False)
        os.utime(path, then)

    def registered_id(self):
        return next(iter(json.loads((self.state / 'hearting' / 'show' / 'bundles.json').read_text())['bundles'].values()))['id']

    def state_matches_disk(self, rid, alias='analysis'):
        """`delivery.json` is what the disk says: every version folder, each openable as its files are, the alias."""
        state, store = self.delivery(rid), self.store(rid)
        folders = sorted(p.name for p in (store / 'v').iterdir() if p.is_dir() and not p.is_symlink())
        self.assertEqual(sorted(k for k in state['versions'] if k != 'legacy'), folders)
        for key in folders:
            manifest = json.loads((store / 'manifests' / f'{key}.json').read_text(encoding='utf-8'))
            whole = all((store / 'v' / key / row['path']).is_file() for row in manifest['files'])
            self.assertIs(state['versions'][key]['openable'], whole, key)
        if state['verified']:
            self.assertEqual(os.readlink(self.laptop_home / 'agent_delivery' / alias),
                             f'{D.STORE}/{rid}/v/{state["verified"]["version_id"]}')
        return state

    def test_two_sends_of_one_version_at_once_never_write_into_what_was_published(self):
        self.laptop_config()
        first, flags = self.streaming(str(self.page), '--name', 'analysis')
        rid = self.registered_id()
        second = self.show_json(str(self.page))['bundle']['laptop']              # nothing waits for the first
        self.assertEqual(second['state'], 'arrived')
        version = second['version_id']
        self.assertTrue(self.published_matches(rid, version))
        published = self.store(rid) / 'v' / version / 'style.css'
        published.write_text('edited on the laptop', encoding='utf-8')         # the person edits the published copy
        late = self.finish(first, flags)                                       # the first one's tar goes on to its end
        self.assertEqual(published.read_text(encoding='utf-8'), 'edited on the laptop')
        self.assertEqual((late['state'], late['device_changes']['changed']), ('mismatch', ['style.css']))
        self.assertEqual(sorted(p.name for p in (self.store(rid) / 'v').iterdir()), [version])
        self.assertFalse((self.store(rid) / 'v' / version / version).exists())
        self.assertEqual(self.receiving(rid), [])              # the first one's own copy is gone
        state = self.state_matches_disk(rid)
        self.assertEqual(state['verified']['version_id'], version)

    def test_a_send_published_first_by_another_takes_only_its_own_copy_out(self):
        """Another send publishes between this one's check and its rename: this one's folder lands inside, and goes."""
        self.laptop_config()
        flags = self.base / 'flags'
        flags.mkdir()
        first = self.start_show(str(self.page), '--name', 'analysis', extra={
            'FAKE_SSH_RECV_FROM': 'if [ "$clean" = 1 ] && [ "$torn" = 0 ]',
            'FAKE_SSH_RECV_TO': f'touch {flags}/checked; while [ ! -e {flags}/go ]; do sleep 0.1; done; '
                                'if [ "$clean" = 1 ] && [ "$torn" = 0 ]'})
        self.wait_for(flags / 'checked')                                       # checked, not yet renamed
        rid = self.registered_id()
        second = self.show_json(str(self.page))['bundle']['laptop']
        self.assertEqual(second['state'], 'arrived')
        version = second['version_id']
        published = self.store(rid) / 'v' / version
        (published / 'notes.txt').write_text('edited on the laptop', encoding='utf-8')
        before = sorted(str(p.relative_to(published)) for p in published.rglob('*'))
        (flags / 'go').touch()
        out, err = first.communicate(timeout=120)
        late = json.loads(out)['bundle']['laptop']
        self.assertEqual((late['state'], late['device_changes']['changed']), ('mismatch', ['notes.txt']), err)
        self.assertEqual(sorted(str(p.relative_to(published)) for p in published.rglob('*')), before)
        self.assertEqual((published / 'notes.txt').read_text(encoding='utf-8'), 'edited on the laptop')
        self.assertEqual(self.leftovers(rid), [])
        self.state_matches_disk(rid)

    def test_the_version_handed_over_last_opens_whichever_send_ends_last(self):
        self.laptop_config()
        for older_ends_last in (True, False):
            with self.subTest(older_ends_last=older_ends_last):
                (self.page / 'notes.txt').write_text(f'older {older_ends_last}', encoding='utf-8')
                older, flags = self.streaming(str(self.page), '--name', 'analysis')
                rid = self.registered_id()
                if not older_ends_last:
                    first = self.finish(older, flags)
                time.sleep(0.05)
                (self.page / 'notes.txt').write_text(f'newer {older_ends_last}', encoding='utf-8')
                newer = self.show_json(str(self.page))['bundle']
                if older_ends_last:
                    first = self.finish(older, flags)
                    self.assertEqual(first['current']['version_id'], newer['laptop']['version_id'])
                self.assertEqual((first['state'], newer['laptop']['state']), ('arrived', 'arrived'))
                state = self.state_matches_disk(rid)
                self.assertEqual(state['verified']['version_id'], newer['laptop']['version_id'])
                self.assertIn(first['version_id'], state['versions'])         # the older one is kept, not lost
                status = self.show_json('--status', rid)['bundles'][0]
                self.assertEqual((status['states'], status['laptop']['version_id'], status['laptop_current']['version_id']),
                                 (['arrived'], newer['laptop']['version_id'], newer['laptop']['version_id']))
                self.assertIn(b'newer', (self.laptop_home / 'agent_delivery' / 'analysis' / 'notes.txt').read_bytes())

    def test_three_sends_at_once_keep_every_version_and_end_on_the_last_one(self):
        self.laptop_config()
        sent = []
        for text in ('one', 'two'):
            (self.page / 'notes.txt').write_text(text, encoding='utf-8')
            sent.append(self.streaming(str(self.page), '--name', 'analysis'))
            time.sleep(0.05)
        rid = self.registered_id()
        (self.page / 'notes.txt').write_text('three', encoding='utf-8')
        third = self.show_json(str(self.page))['bundle']['laptop']
        ends = [self.finish(*sent[1]), self.finish(*sent[0])]
        self.assertEqual([r['state'] for r in ends + [third]], ['arrived'] * 3)
        state = self.state_matches_disk(rid)
        self.assertEqual(len(state['versions']), 3)
        self.assertEqual(state['verified']['version_id'], third['version_id'])
        self.assertEqual(state['target']['version_id'], third['version_id'])  # the latest hand-over
        for r in ends + [third]:
            self.assertTrue(self.published_matches(rid, r['version_id']))
        self.assertEqual(self.receiving(rid), [])

    def test_a_state_written_from_an_older_look_is_written_again(self):
        """A send builds the state, another publishes before the first writes it: the first reads again and rewrites."""
        self.laptop_config()
        self.show_json(str(self.page), '--name', 'analysis')
        rid = self.registered_id()
        flags = self.base / 'flags'
        flags.mkdir()
        (self.page / 'notes.txt').write_text('two', encoding='utf-8')
        slow = self.start_show(str(self.page), extra={
            'FAKE_SSH_RECV_FROM': 'build && put "$wk/delivery.json"',
            'FAKE_SSH_RECV_TO': f'build && {{ [ -e {flags}/go ] || {{ touch {flags}/built; while [ ! -e {flags}/go ]; '
                                'do sleep 0.1; done; }; } && put "$wk/delivery.json"'})
        self.wait_for(flags / 'built')                                         # built from what it saw, not yet written
        (self.page / 'notes.txt').write_text('three', encoding='utf-8')
        three = self.show_json(str(self.page))['bundle']['laptop']
        self.assertEqual(self.delivery(rid)['verified']['version_id'], three['version_id'])
        (flags / 'go').touch()
        out, err = slow.communicate(timeout=120)
        two = json.loads(out)['bundle']['laptop']
        self.assertEqual(two['state'], 'arrived', err)
        state = self.state_matches_disk(rid)
        self.assertEqual(len(state['versions']), 3)                            # no published version dropped out
        self.assertEqual(state['verified']['version_id'], three['version_id'])

    def test_a_send_killed_outright_leaves_nothing_wrong_and_the_next_one_reuses_its_files(self):
        self.laptop_config()
        first, flags = self.streaming(str(self.page), '--name', 'analysis', at='영상/clip.mp4:100')
        rid = self.registered_id()
        os.killpg(int((flags / 'pid').read_text()), signal.SIGKILL)            # the laptop side, outright
        first.kill()
        first.wait()
        cut = next((self.store(rid) / 'incoming').iterdir())
        self.assertEqual(self.delivery(rid)['target']['state'], 'receiving')   # as far as the disk can tell
        log = self.tar_log()
        again = self.show_json(str(self.page), extra={'FAKE_SSH_TAR_LOG': str(log)})['bundle']['laptop']
        self.assertEqual(again['state'], 'arrived')
        self.assertLess(again['sent'], 6)                                      # what had arrived was copied, not sent
        self.assertTrue(self.published_matches(rid, again['version_id']))
        self.assertTrue(cut.exists())                                          # someone else's folder: left for now
        self.age(cut, 11 * 60)
        self.show_json(str(self.page))
        self.assertEqual(self.receiving(rid), [])              # its version is there: cleared by age
        self.state_matches_disk(rid)

    def test_a_resumed_send_copies_from_the_cut_copy_holding_the_most_files_of_the_page(self):
        self.laptop_config()
        log = self.tar_log()
        self.run_show(str(self.page), '--name', 'analysis',
                      extra={'FAKE_SSH_MODE': 'cut', 'FAKE_SSH_CUT_AT': '영상/clip.mp4', 'FAKE_SSH_TAR_LOG': str(log)})
        rid = self.registered_id()
        held, flags = self.streaming(str(self.page), at='ready:0')          # its folder holds control members only
        again = self.show_json(str(self.page), extra={'FAKE_SSH_TAR_LOG': str(log)})['bundle']['laptop']
        self.assertEqual((again['state'], again['sent']), ('arrived', 1))
        self.assertEqual(self.payloads(log)[-1], ['영상/clip.mp4'])
        self.assertEqual(self.finish(held, flags)['state'], 'arrived')
        self.assertTrue(self.published_matches(rid, again['version_id']))

    def test_a_live_send_whose_folder_was_cleared_fails_and_writes_nothing(self):
        self.laptop_config()
        first, flags = self.streaming(str(self.page), '--name', 'analysis')
        rid = self.registered_id()
        mine = next((self.store(rid) / 'incoming').iterdir())
        self.age(mine, 25 * 3600)                                              # a day old as far as the disk says
        (self.page / 'notes.txt').write_text('another version meanwhile', encoding='utf-8')
        other = self.show_json(str(self.page))['bundle']['laptop']
        self.assertFalse(mine.exists())
        late = self.finish(first, flags)
        self.assertEqual((late['state'], late['reason']), ('missing', 'copy-failed'))
        self.assertFalse((self.store(rid) / 'v' / late['version_id']).exists())
        state = self.state_matches_disk(rid)
        self.assertEqual(state['verified']['version_id'], other['version_id'])
        self.assertTrue(self.published_matches(rid, other['version_id']))

    # -- the edges of the lock-free structure: clearing, writing, the sender's records, the order --------
    def test_a_copy_cut_a_day_ago_is_resumed_at_the_first_try(self):
        """가: leftovers are cleared only once the send's own work is done, never what it still needs."""
        self.laptop_config()
        log = self.tar_log()
        self.run_show(str(self.page), '--name', 'analysis',
                      extra={'FAKE_SSH_MODE': 'cut', 'FAKE_SSH_CUT_AT': '영상/clip.mp4', 'FAKE_SSH_TAR_LOG': str(log)})
        rid = self.registered_id()
        cut = next((self.store(rid) / 'incoming').iterdir())
        self.age(cut, 25 * 3600)
        again = self.show_json(str(self.page), extra={'FAKE_SSH_TAR_LOG': str(log)})['bundle']['laptop']
        self.assertEqual((again['state'], again['sent']), ('arrived', 1))
        self.assertEqual(self.payloads(log)[-1], ['영상/clip.mp4'])
        self.assertEqual(self.receiving(rid), [])           # arrived: what it copied from is a day old and done with

    def test_a_resumed_send_that_does_not_arrive_keeps_the_day_old_copy_it_continues(self):
        self.laptop_config()
        self.run_show(str(self.page), '--name', 'analysis',
                      extra={'FAKE_SSH_MODE': 'cut', 'FAKE_SSH_CUT_AT': '영상/clip.mp4'})
        rid = self.registered_id()
        cut = next((self.store(rid) / 'incoming').iterdir())
        self.age(cut, 25 * 3600)
        again = self.show_json(str(self.page), extra={'FAKE_SSH_MODE': 'cut',            # cut before its end member
                                                      'FAKE_SSH_CUT_AT': 'end@start'})['bundle']['laptop']
        self.assertNotEqual(again['state'], 'arrived')
        self.assertTrue(cut.exists())                       # not published: the next send still continues it

    def test_a_send_that_starts_while_another_ends_keeps_its_place(self):
        """가: a shared folder is never removed, so a send making its own place in it is never broken."""
        self.laptop_config()
        self.show_json(str(self.page), '--name', 'analysis')
        rid = self.registered_id()
        (self.page / 'notes.txt').write_text('two', encoding='utf-8')
        older, flags = self.streaming(str(self.page))      # its folder is the only one in incoming/
        (self.page / 'notes.txt').write_text('three', encoding='utf-8')
        held = self.base / 'held'
        held.mkdir()
        newer = self.start_show(str(self.page), extra={
            'FAKE_SSH_RECV_FROM': 'mkdir "$rx"',
            'FAKE_SSH_RECV_TO': f'touch {held}/at; while [ ! -e {held}/go ]; do sleep 0.1; done; mkdir "$rx"'})
        self.wait_for(held / 'at')
        self.assertEqual(self.finish(older, flags)['state'], 'arrived')     # its folder became v/<version>
        (held / 'go').touch()
        out, err = newer.communicate(timeout=120)
        last = json.loads(out)['bundle']['laptop']
        self.assertEqual(last['state'], 'arrived', err)
        self.assertEqual(self.state_matches_disk(rid)['verified']['version_id'], last['version_id'])

    def test_a_send_that_cannot_write_its_state_did_not_arrive_and_the_next_one_does(self):
        """나: nothing shared changes unless written whole; a send whose state could not be written did not arrive."""
        self.laptop_config()
        full = self.run_show(str(self.page), '--name', 'analysis', extra={      # the disk fills right after publishing
            'FAKE_SSH_RECV_FROM': 'build() { ',
            'FAKE_SSH_RECV_TO': 'build() { [ "$publish" = 1 ] && { trap "" XFSZ; ulimit -f 0; }; '})
        self.assertIn('No link to open on the laptop — the copy stopped', full.stdout)
        self.assertNotIn('Link (laptop file)', full.stdout)
        rid = self.registered_id()
        store = self.store(rid)
        version = next((store / 'v').iterdir()).name                          # published: it stays
        self.assertEqual(self.delivery(rid)['target']['state'], 'receiving')  # the state before, whole
        self.assertEqual([p.name for p in (store / 'meta').iterdir() if p.stat().st_size == 0]
                         if (store / 'meta').exists() else [], [])
        self.assertNotEqual(self.show_json('--status', rid)['bundles'][0]['states'], ['arrived'])
        again = self.show_json(str(self.page))['bundle']                       # space is back
        self.assertEqual((again['laptop']['state'], again['laptop']['sent'], again['laptop']['version_id']),
                         ('arrived', 0, version))
        state = self.state_matches_disk(rid)
        self.assertEqual((state['verified']['version_id'], state['versions'][version]['openable']), (version, True))

    def test_a_send_whose_own_record_cannot_be_written_did_not_arrive(self):
        """나: this send's own record is part of what it writes; without it, it did not arrive."""
        self.laptop_config()
        first = self.show_json(str(self.page), '--name', 'analysis')['bundle']['laptop']
        rid = self.registered_id()
        records = self.store(rid) / 'tx' / first['version_id']
        records.chmod(0o555)
        self.addCleanup(records.chmod, 0o755)
        again = self.show_json(str(self.page))['bundle']['laptop']
        self.assertEqual((again['state'], again['reason']), ('missing', 'copy-failed'))
        records.chmod(0o755)
        self.assertEqual(self.show_json(str(self.page))['bundle']['laptop']['state'], 'arrived')
        self.assertEqual(self.delivery(rid)['target']['state'], 'verified')

    def test_an_earlier_hand_over_ending_later_never_takes_back_the_record(self):
        """다: what a send handed over later recorded is not replaced by what an earlier one ends with."""
        self.laptop_config()
        older, flags = self.streaming(str(self.page), '--name', 'analysis')
        rid = self.registered_id()
        newer = self.show_json(str(self.page))['bundle']['laptop']            # same content, arrives
        os.killpg(int((flags / 'pid').read_text()), signal.SIGKILL)            # the earlier one's connection drops
        (flags / 'go').touch()
        out, _ = older.communicate(timeout=120)
        self.assertNotEqual(json.loads(out)['bundle']['laptop']['state'], 'arrived')
        status = self.show_json('--status', rid)['bundles'][0]
        self.assertEqual((status['states'], status['laptop']['state'], status['laptop']['version_id']),
                         (['arrived'], 'arrived', newer['version_id']))
        # What opens, as an earlier hand-over saw it before a later one published, never replaces the later view.
        (self.page / 'notes.txt').write_text('older content', encoding='utf-8')
        held = self.base / 'held'
        held.mkdir()
        last_line = '[ "$publish" = 1 ] || [ "$changed" = 1 ]'
        early = self.start_show(str(self.page), extra={
            'FAKE_SSH_RECV_FROM': last_line,
            'FAKE_SSH_RECV_TO': f'touch {held}/said; while [ ! -e {held}/go ]; do sleep 0.1; done; {last_line}'})
        self.wait_for(held / 'said')                                          # it has said what opens: its version
        (self.page / 'notes.txt').write_text('newer content', encoding='utf-8')
        late = self.show_json(str(self.page))['bundle']['laptop']
        (held / 'go').touch()
        out, err = early.communicate(timeout=120)
        self.assertEqual(json.loads(out)['bundle']['laptop']['current']['version_id'],
                         json.loads(out)['bundle']['laptop']['version_id'], err)
        status = self.show_json('--status', rid)['bundles'][0]
        self.assertEqual((status['laptop']['version_id'], status['laptop_current']['version_id']),
                         (late['version_id'], late['version_id']))

    def test_the_hand_over_order_only_grows_even_when_the_clock_goes_back(self):
        """라: hand-overs of a page are ordered by a value that only grows, not by the clock as it reads."""
        self.laptop_config()
        clock = self.base / 'clock'
        clock.mkdir()
        (clock / 'sitecustomize.py').write_text(
            "import os, time\nif os.environ.get('FAKE_CLOCK_OFFSET'):\n"
            "    _real, _off = time.time, float(os.environ['FAKE_CLOCK_OFFSET'])\n"
            "    time.time = lambda: _real() + _off\n")
        (self.page / 'notes.txt').write_text('OLD', encoding='utf-8')
        first = self.show_json(str(self.page), '--name', 'analysis',
                               extra={'PYTHONPATH': str(clock), 'FAKE_CLOCK_OFFSET': '600'})['bundle']

        def record():
            registry = json.loads((self.state / 'hearting' / 'show' / 'bundles.json').read_text())['bundles']
            return next(r for r in registry.values() if r['id'] == first['id'])
        ahead = record()
        (self.page / 'notes.txt').write_text('NEW', encoding='utf-8')
        second = self.show_json(str(self.page), extra={'PYTHONPATH': str(clock), 'FAKE_CLOCK_OFFSET': '0'})['bundle']
        self.assertEqual(second['laptop']['state'], 'arrived')
        rid = first['id']
        state = self.state_matches_disk(rid)
        self.assertEqual(state['verified']['version_id'], second['laptop']['version_id'])
        self.assertEqual((self.laptop_home / 'agent_delivery' / 'analysis' / 'notes.txt').read_text(), 'NEW')
        status = self.show_json('--status', rid)['bundles'][0]
        self.assertEqual(status['laptop_current']['version_id'], second['laptop']['version_id'])
        self.assertLess(record()['updated'], ahead['updated'])                # the clock as it read, kept for browsers
        self.assertGreater(record()['order'], ahead['order'])

    def test_a_copy_that_went_inside_a_published_version_is_no_change_there(self):
        """마: a send's own copy inside a published version a moment is not a change there, and goes by age."""
        self.laptop_config()
        held = self.base / 'held'
        held.mkdir()
        check = 'if [ "$clean" = 1 ] && [ "$torn" = 0 ]'
        inside = 'if [ -d "$store/v/$ver/$ver.$n" ]; then'
        slow = self.start_show(str(self.page), '--name', 'analysis', extra={
            'FAKE_SSH_RECV_FROM': check,
            'FAKE_SSH_RECV_TO': f'touch {held}/checked; while [ ! -e {held}/go ]; do sleep 0.1; done; {check}',
            'FAKE_SSH_RECV_FROM2': inside,
            'FAKE_SSH_RECV_TO2': f'echo $$ > {held}/pid; touch {held}/inside; while true; do sleep 0.1; done; {inside}'})
        self.wait_for(held / 'checked')
        rid = self.registered_id()
        version = self.show_json(str(self.page))['bundle']['laptop']['version_id']    # publishes first
        (held / 'go').touch()
        self.wait_for(held / 'inside')
        published = self.store(rid) / 'v' / version
        traces = [p for p in published.iterdir() if p.name.startswith(version + '.')]
        self.assertEqual(len(traces), 1)
        for _ in range(2):          # at that moment, and after its laptop side died there
            done = self.run_show(str(self.page))
            self.assertIn('Laptop: arrival confirmed', done.stdout)
            self.assertNotIn('files changed or removed there', done.stdout)
            self.assertNotIn('device_changes', self.delivery(rid)['versions'][version])
            if (held / 'pid').exists() and slow.poll() is None:
                os.kill(int((held / 'pid').read_text()), signal.SIGKILL)
                slow.communicate(timeout=60)
        self.assertTrue(traces[0].exists())
        old = time.time() - 11 * 60
        os.utime(traces[0], (old, old))
        self.show_json(str(self.page))
        self.assertFalse(traces[0].exists())                                  # cleared by age
        self.assertTrue(self.published_matches(rid, version))
        self.assertEqual(sorted(p.name for p in published.iterdir() if p.name.startswith(version)), [])

    # -- what opens is as new as what the laptop had seen; every end sweeps; traces; the first artifact ID ----------
    def row_of(self, rid):
        """This page's row in the laptop list another hand-over writes now (from this computer's records)."""
        registry = json.loads((self.state / 'hearting' / 'show' / 'bundles.json').read_text())['bundles']
        base = self.laptop_home / 'agent_delivery'
        listing = subprocess.run(['sh', '-c', f'base={shlex.quote(str(base))}' + D.index_page.LISTING],
                                 capture_output=True, text=True, timeout=30).stdout
        folders, _ = D.index_page.parse_listing(listing)
        with mock.patch.dict(os.environ, self.env):
            page = D.index_page.build(registry, folders, base=str(base), now=time.time(), t=D._translator())
        start = page.index(f'data-id="{rid}"')
        return page[start:min(i for i in (page.find('<div class="row', start), page.find('</section>', start)) if i > 0)]

    def test_what_opens_is_told_by_how_far_the_laptop_had_seen(self):
        """다: an answer given before another send published never hides it, whichever is recorded last."""
        self.laptop_config()
        last_line = '[ "$publish" = 1 ] || [ "$changed" = 1 ]'
        for n, (earlier, b_last) in enumerate(((False, False), (False, True), (True, False), (True, True))):
            with self.subTest(earlier_version=earlier, b_recorded_last=b_last):
                page, name = self.make_bundle(self.base / 'work' / f'case{n}'), f'case{n}'
                v0 = self.show_json(str(page), '--name', name)['bundle']['laptop']['version_id'] if earlier else None
                (page / 'notes.txt').write_text(f'content of A {n}', encoding='utf-8')
                a, flags = self.streaming(str(page), '--name', name)            # A, handed first, still streaming
                (page / 'notes.txt').write_text(f'content of B {n}', encoding='utf-8')
                held = self.base / f'held{n}'
                held.mkdir()
                hold = {'FAKE_SSH_RECV_FROM': last_line, 'FAKE_SSH_RECV_TO':
                        f'touch {held}/said; while [ ! -e {held}/go ]; do sleep 0.1; done; {last_line}'} if b_last else {}
                b = self.start_show(str(page), extra={'FAKE_SSH_MODE': 'flip', **hold})   # B, handed last, fails there
                if b_last:
                    self.wait_for(held / 'said')            # B has said what opens, before A was published
                else:
                    b_out, _ = b.communicate(timeout=120)
                ra = self.finish(a, flags)
                if b_last:
                    (held / 'go').touch()
                    b_out, _ = b.communicate(timeout=120)
                rb = json.loads(b_out)['bundle']
                rid = rb['id']
                self.assertEqual((ra['state'], rb['laptop']['state']), ('arrived', 'mismatch'))
                self.assertEqual((rb['laptop']['current'] or {}).get('version_id'), v0)     # what B saw then
                self.assertEqual(self.delivery(rid)['verified']['version_id'], ra['version_id'])
                status = self.show_json('--status', rid)['bundles'][0]
                self.assertEqual(status['laptop_current']['version_id'], ra['version_id'])
                row = self.row_of(rid)                                          # the list another page writes
                self.assertIn(f'href="{name}/', row)                             # the alias points at that version
                self.assertNotIn(f'/v/{ra["version_id"]}/', row)
                self.assertIn('href=', row)

    def test_a_send_ending_after_a_later_one_published_names_the_later_one(self):
        self.laptop_config()
        (self.page / 'notes.txt').write_text('A', encoding='utf-8')
        a, flags = self.streaming(str(self.page), '--name', 'analysis')
        rid = self.registered_id()
        (self.page / 'notes.txt').write_text('B', encoding='utf-8')
        b = self.show_json(str(self.page))['bundle']['laptop']
        ra = self.finish(a, flags)
        self.assertEqual((b['state'], ra['state'], ra['current']['version_id']), ('arrived', 'arrived', b['version_id']))
        self.assertEqual(self.show_json('--status', rid)['bundles'][0]['laptop_current']['version_id'], b['version_id'])
        self.assertEqual(self.state_matches_disk(rid)['verified']['version_id'], b['version_id'])

    def test_a_version_broken_there_is_no_longer_named_after_a_failed_send(self):
        """다: an answer that saw every publish there wins, so what opens can go back, or to none."""
        self.laptop_config()
        (self.page / 'notes.txt').write_text('one', encoding='utf-8')
        one = self.show_json(str(self.page), '--name', 'analysis')['bundle']
        rid = one['id']
        (self.page / 'notes.txt').write_text('two', encoding='utf-8')
        two = self.show_json(str(self.page))['bundle']
        self.assertEqual(two['laptop_current']['version_id'], two['laptop']['version_id'])
        (self.store(rid) / 'v' / two['laptop']['version_id'] / 'style.css').unlink()      # the person breaks it there
        (self.page / 'notes.txt').write_text('three', encoding='utf-8')
        failed = self.show_json(str(self.page), extra={'FAKE_SSH_MODE': 'flip'})['bundle']
        self.assertEqual(failed['laptop']['state'], 'mismatch')
        status = self.show_json('--status', rid)['bundles'][0]
        self.assertEqual(status['laptop_current']['version_id'], one['laptop']['version_id'])
        (self.store(rid) / 'v' / one['laptop']['version_id'] / 'style.css').unlink()
        (self.page / 'notes.txt').write_text('four', encoding='utf-8')
        self.show_json(str(self.page), extra={'FAKE_SSH_MODE': 'flip'})
        status = self.show_json('--status', rid)['bundles'][0]
        self.assertIn('laptop_current', status)
        self.assertIsNone(status['laptop_current'])                          # nothing whole: no link anywhere
        self.assertNotIn('href=', self.row_of(rid))                          # in the list another page writes

    def test_a_send_that_does_not_arrive_still_clears_what_is_old(self):
        """가: every end of a send sweeps, so an old copy filling the disk does not stop the next one."""
        self.laptop_config()
        self.run_show(str(self.page), '--name', 'analysis', extra={'FAKE_SSH_MODE': 'cut', 'FAKE_SSH_CUT_AT': '영상/clip.mp4'})
        rid = self.registered_id()
        stale = next((self.store(rid) / 'incoming').iterdir())
        self.age(stale, 25 * 3600)
        (self.page / 'notes.txt').write_text('new content', encoding='utf-8')
        full = {'FAKE_SSH_RECV_FROM': 'mkdir "$wk"\n',       # every file write fails while that copy is there
                'FAKE_SSH_RECV_TO': f'[ ! -e "{stale}" ] || {{ trap "" XFSZ; ulimit -f 0; }}; mkdir "$wk"\n'}
        first = self.show_json(str(self.page), extra=full)['bundle']['laptop']
        self.assertEqual((first['state'], first['reason']), ('missing', 'copy-failed'))
        self.assertFalse(stale.exists())
        again = self.show_json(str(self.page), extra=full)['bundle']['laptop']
        self.assertEqual(again['state'], 'arrived')
        self.state_matches_disk(rid)

    def test_a_send_that_does_not_arrive_keeps_a_copy_younger_than_a_day(self):
        """가: a failed write must not make a receiving copy two hours old look a day old to the sweep."""
        self.laptop_config()
        self.run_show(str(self.page), '--name', 'analysis', extra={'FAKE_SSH_MODE': 'cut', 'FAKE_SSH_CUT_AT': '영상/clip.mp4'})
        rid = self.registered_id()
        young = next((self.store(rid) / 'incoming').iterdir())
        self.age(young, 2 * 3600)
        (self.page / 'notes.txt').write_text('new content', encoding='utf-8')
        full = {'FAKE_SSH_RECV_FROM': 'mkdir "$wk"\n',       # every file write fails while that copy is there
                'FAKE_SSH_RECV_TO': f'[ ! -e "{young}" ] || {{ trap "" XFSZ; ulimit -f 0; }}; mkdir "$wk"\n'}
        first = self.show_json(str(self.page), extra=full)['bundle']['laptop']
        self.assertEqual((first['state'], first['reason']), ('missing', 'copy-failed'))
        self.assertTrue(young.exists())

    def test_a_version_without_its_list_is_not_whole_and_the_rest_goes_on(self):
        """A list missing or empty is a fact of the disk (that version never opens); one that cannot be read changes nothing."""
        self.laptop_config()
        one = self.show_json(str(self.page), '--name', 'analysis')['bundle']
        rid, v1 = one['id'], one['laptop']['version_id']
        store = self.store(rid)

        def forget(version):
            for path in (store / 'meta').glob(version + '*'):
                path.unlink()
        (store / 'manifests' / f'{v1}.json').write_text('')                   # left empty (the power went)
        forget(v1)
        (self.page / 'notes.txt').write_text('second', encoding='utf-8')
        two = self.show_json(str(self.page))['bundle']['laptop']
        self.assertEqual(two['state'], 'arrived')
        state = self.delivery(rid)
        self.assertEqual((state['versions'][v1]['openable'], state['versions'][two['version_id']]['openable']),
                         (False, True))
        (store / 'manifests' / f'{two["version_id"]}.json').unlink()           # gone
        forget(two['version_id'])
        (self.page / 'notes.txt').write_text('third', encoding='utf-8')
        three = self.show_json(str(self.page))['bundle']['laptop']
        self.assertEqual(three['state'], 'arrived')
        state = self.delivery(rid)
        self.assertEqual([state['versions'][v]['openable'] for v in (v1, two['version_id'], three['version_id'])],
                         [False, False, True])
        self.assertEqual(state['verified']['version_id'], three['version_id'])
        unreadable = store / 'manifests' / f'{three["version_id"]}.json'      # there but unreadable: nothing changes
        forget(three['version_id'])
        unreadable.chmod(0)
        self.addCleanup(unreadable.chmod, 0o644)
        before = (store / 'delivery.json').read_bytes()
        (self.page / 'notes.txt').write_text('fourth', encoding='utf-8')
        four = self.show_json(str(self.page))['bundle']['laptop']
        self.assertEqual((four['state'], four['reason']), ('missing', 'copy-failed'))
        self.assertEqual((store / 'delivery.json').read_bytes(), before)

    def test_a_trace_is_told_from_the_one_listing_and_a_persons_copy_is_left(self):
        """마: a send's own copy inside a version, gone by the time it is looked at, is no change; a person's copy is."""
        self.laptop_config()
        held = self.base / 'held'
        held.mkdir()
        check = 'if [ "$clean" = 1 ] && [ "$torn" = 0 ]'
        inside = 'if [ -d "$store/v/$ver/$ver.$n" ]; then'
        slow = self.start_show(str(self.page), '--name', 'analysis', extra={
            'FAKE_SSH_RECV_FROM': check,
            'FAKE_SSH_RECV_TO': f'touch {held}/checked; while [ ! -e {held}/go ]; do sleep 0.1; done; {check}',
            'FAKE_SSH_RECV_FROM2': inside,
            'FAKE_SSH_RECV_TO2': f'touch {held}/inside; while [ ! -e {held}/out ]; do sleep 0.1; done; {inside}'})
        self.wait_for(held / 'checked')
        rid = self.registered_id()
        version = self.show_json(str(self.page))['bundle']['laptop']['version_id']     # publishes first
        (held / 'go').touch()
        self.wait_for(held / 'inside')                                     # the slow one's copy sits inside it
        listed = '> "$ctl/in.o"; '
        looking = self.start_show(str(self.page), extra={
            'FAKE_SSH_RECV_FROM': listed,
            'FAKE_SSH_RECV_TO': f'{listed}touch {held}/listed; while [ ! -e {held}/gone ]; do sleep 0.1; done; '})
        self.wait_for(held / 'listed')                                     # listed with the copy in it
        (held / 'out').touch()
        slow.communicate(timeout=120)                                      # the copy is taken out
        (held / 'gone').touch()
        out, err = looking.communicate(timeout=120)
        seen = json.loads(out)['bundle']['laptop']
        self.assertEqual((seen['state'], seen.get('device_changes')), ('arrived', None), err)
        self.assertNotIn('device_changes', self.delivery(rid)['versions'][version])
        # A person's own copy of the version kept inside it under a dated name (the version's mark in it): never
        # a trace, never cleared, and seen there as what it is.
        folder = self.store(rid) / 'v' / version
        keep = folder / f'{version}.20261216'
        shutil.copytree(folder, keep)
        (keep / 'notes.txt').write_text("the person's own notes", encoding='utf-8')
        self.age(keep, 11 * 60)
        again = self.show_json(str(self.page))['bundle']['laptop']
        self.assertEqual(again['state'], 'mismatch')
        self.assertIn(f'{version}.20261216/notes.txt', again['device_changes']['extra'])
        self.assertEqual((keep / 'notes.txt').read_text(encoding='utf-8'), "the person's own notes")
        self.assertTrue(self.published_matches(rid, version))

    def test_a_live_copy_whose_own_folder_time_is_old_is_not_cleared(self):
        """가: a receiving folder is left while anything in it changed in the last ten minutes."""
        self.laptop_config()
        first, flags = self.streaming(str(self.page), '--name', 'analysis')
        rid = self.registered_id()
        mine = next((self.store(rid) / 'incoming').iterdir())
        old = time.time() - 11 * 60
        os.utime(mine, (old, old))                                         # its own time old; it is still being written
        other = self.show_json(str(self.page))['bundle']['laptop']         # the same version, published by another
        self.assertEqual(other['state'], 'arrived')
        self.assertTrue(mine.exists())
        self.assertEqual(self.finish(first, flags)['state'], 'arrived')

    def test_a_pages_first_artifact_id_stays_when_the_producer_lists_it_later(self):
        """The ID a page was first handed over under names every later hand-over; the producer's rides beside it."""
        self.laptop_config()
        root = self.base / 'proj' / '.agent_reports'
        cycle = root / 'campaigns' / '2026-12-01_c' / '2026-12-16_cy'
        page = cycle / 'artifacts' / 'designs' / 'deck'
        page.mkdir(parents=True)
        (page / 'index.html').write_text('<title>Deck</title><p>one</p>', encoding='utf-8')
        (cycle / '.cycle.json').write_text(json.dumps({'campaign_id': 'camp_1', 'cycle_id': 'cyc_ab12'}))
        opened = root / '.runtime' / 'artifact-producer' / 'v1' / 'open-manifests'
        opened.mkdir(parents=True)
        listing = opened / 'cyc_ab12.json'

        def lists(**pages):
            revisions = [{'artifact_id': art, 'artifact_revision_id': 'arev_' + art[4:],
                          'content_digest': 'sha256:' + hashlib.sha256((cycle / 'artifacts' / 'designs' / folder / 'index.html')
                                                                       .read_bytes()).hexdigest(),
                          'locator': {'kind': 'cycle-relative', 'path': f'artifacts/designs/{folder}/index.html'}}
                         for folder, art in pages.items()]
            listing.write_text(json.dumps({'manifest_id': 'man_1', 'cycle': {'cycle_id': 'cyc_ab12'},
                                           'artifact_revisions': revisions}))
        lists()                                                              # not listed yet
        first = self.show_json(str(page), '--name', 'deck')['bundle']
        rid, v1, fixed = first['id'], first['laptop']['version_id'], first['laptop']['artifact']['artifact_id']
        self.assertRegex(fixed, r'^show_[0-9a-f]{32}$')
        published = (self.store(rid) / 'manifests' / f'{v1}.json').read_bytes()
        lists(deck='art_deck')                                               # listed now
        again = self.show_json(str(page))['bundle']['laptop']               # the same version again
        self.assertEqual((again['version_id'], again['artifact']['artifact_id'], again['sent']), (v1, fixed, 0))
        (page / 'index.html').write_text('<title>Deck</title><p>two</p>', encoding='utf-8')
        new = self.show_json(str(page))['bundle']['laptop']                 # a new version
        v2 = new['version_id']
        self.assertNotEqual(v2, v1)
        listed = json.loads((self.store(rid) / 'manifests' / f'{v2}.json').read_text(encoding='utf-8'))
        self.assertEqual((listed['artifact_id'], listed['artifact']['artifact_id'], listed['artifact']['producer_artifact_id']),
                         (fixed, fixed, 'art_deck'))
        self.assertEqual((self.store(rid) / 'manifests' / f'{v1}.json').read_bytes(), published)   # byte for byte
        self.assertNotIn('producer_artifact_id', json.loads(published)['artifact'])
        state = self.delivery(rid)
        self.assertEqual((state['artifact_id'], state['verified']['artifact_id']), (fixed, fixed))
        self.assertEqual({v['artifact_id'] for v in state['versions'].values()}, {fixed})
        registry = json.loads((self.state / 'hearting' / 'show' / 'bundles.json').read_text())['bundles']
        record = next(r for r in registry.values() if r['id'] == rid)
        first = record['first_artifacts'][str(page / 'index.html')]
        self.assertEqual((first['artifact_id'], first['producer_artifact_id']), (fixed, 'art_deck'))
        self.assertEqual(D.page_artifact(record)['artifact_id'], fixed)     # the one place a registration reads too
        # A page the producer lists from the start: its producer ID is its first, and rides as such too.
        other = cycle / 'artifacts' / 'designs' / 'other'
        other.mkdir()
        (other / 'index.html').write_text('<title>Other</title>', encoding='utf-8')
        lists(deck='art_deck', other='art_other')
        sent = self.show_json(str(other), '--name', 'other')['bundle']
        self.assertEqual(sent['laptop']['artifact']['artifact_id'], 'art_other')
        listed = json.loads((self.store(sent['id']) / 'manifests' / f'{sent["laptop"]["version_id"]}.json').read_text())
        self.assertEqual((listed['artifact_id'], listed['artifact']['producer_artifact_id']), ('art_other', 'art_other'))

    def producer_cycle(self):
        """A cycle's artifacts folder and `lists(**{'<path below artifacts>': 'art_…'})` for its producer list."""
        root = self.base / 'proj' / '.agent_reports'
        cycle = root / 'campaigns' / '2026-12-01_c' / '2026-12-17_cy'
        (cycle / 'artifacts').mkdir(parents=True)
        (cycle / '.cycle.json').write_text(json.dumps({'campaign_id': 'camp_1', 'cycle_id': 'cyc_cd34'}))
        listing = root / '.runtime' / 'artifact-producer' / 'v1' / 'open-manifests' / 'cyc_cd34.json'
        listing.parent.mkdir(parents=True)

        def lists(**pages):
            listing.write_text(json.dumps({'manifest_id': 'man_2', 'cycle': {'cycle_id': 'cyc_cd34'}, 'artifact_revisions': [
                {'artifact_id': art, 'artifact_revision_id': 'arev_' + art[4:],
                 'content_digest': 'sha256:' + hashlib.sha256((cycle / 'artifacts' / rel).read_bytes()).hexdigest(),
                 'locator': {'kind': 'cycle-relative', 'path': 'artifacts/' + rel}} for rel, art in pages.items()]}))
        lists()
        return cycle / 'artifacts', lists

    def record_of(self, rid):
        registry = json.loads((self.state / 'hearting' / 'show' / 'bundles.json').read_text())['bundles']
        return next(r for r in registry.values() if r['id'] == rid)

    def listed_artifact(self, sent):
        """The artifact in the laptop's list of the version that hand-over sent."""
        return json.loads((self.store(sent['id']) / 'manifests' / f'{sent["laptop"]["version_id"]}.json')
                          .read_text(encoding='utf-8'))['artifact']

    def test_a_page_handed_as_its_file_or_its_folder_keeps_one_first_id(self):
        """The first ID is found by the entry path, whichever way the page is handed over and under any name."""
        self.laptop_config()
        artifacts, lists = self.producer_cycle()
        rows = [('file', 'folder', False), ('folder', 'file', False), ('file', 'folder', True), ('folder', 'file', True)]
        for n, (first, second, named) in enumerate(rows):
            with self.subTest(first=first, second=second, named=named):
                folder = artifacts / f'example{n}'
                folder.mkdir()
                (folder / 'index.html').write_text(f'<title>Example {n}</title><link rel="stylesheet" href="doc.css">',
                                                   encoding='utf-8')
                (folder / 'doc.css').write_text('body{color:#123}', encoding='utf-8')
                target = {'file': str(folder / 'index.html'), 'folder': str(folder)}
                a = self.show_json(target[first], *(('--name', f'a{n}') if named else ()))['bundle']
                lists(**{f'example{n}/index.html': f'art_example{n}'})          # the producer lists it now
                b = self.show_json(target[second], *(('--name', f'b{n}') if named else ()))['bundle']
                self.assertNotEqual(a['id'], b['id'])                        # two records, two laptop folders
                self.assertEqual(a['laptop']['version_id'], b['laptop']['version_id'])
                fixed = a['laptop']['artifact']['artifact_id']
                self.assertRegex(fixed, r'^show_[0-9a-f]{32}$')
                self.assertEqual(b['laptop']['artifact']['artifact_id'], fixed)
                self.assertEqual((self.delivery(a['id'])['artifact_id'], self.delivery(b['id'])['artifact_id']), (fixed, fixed))
                self.assertNotIn('producer_artifact_id', self.listed_artifact(a))
                self.assertEqual((self.listed_artifact(b)['artifact_id'], self.listed_artifact(b)['producer_artifact_id']),
                                 (fixed, f'art_example{n}'))
                # the first hand-over's record learns the producer ID too when handed again
                again = self.show_json(target[first])['bundle']['laptop']
                self.assertEqual((again['artifact']['artifact_id'], again['artifact']['producer_artifact_id']),
                                 (fixed, f'art_example{n}'))

    def test_each_entry_path_keeps_its_own_first_id_through_a_change_and_back(self):
        """Another entry file is another page; a folder whose entry changes and changes back keeps each one's ID."""
        self.laptop_config()
        artifacts, lists = self.producer_cycle()
        folder = artifacts / 'deck'
        folder.mkdir()
        (folder / 'report.html').write_text('<title>Report</title><p>one</p>', encoding='utf-8')
        a = self.show_json(str(folder), '--name', 'deck')['bundle']          # entry report.html
        report = a['laptop']['artifact']['artifact_id']
        (folder / 'index.html').write_text('<title>Cover</title>', encoding='utf-8')
        b = self.show_json(str(folder))['bundle']                            # entry index.html, the same record
        self.assertEqual((b['id'], b['entry']), (a['id'], 'index.html'))
        cover = b['laptop']['artifact']['artifact_id']
        self.assertNotEqual(cover, report)                                   # another page: never the other's ID
        (folder / 'index.html').unlink()
        lists(**{'deck/report.html': 'art_report'})
        c = self.show_json(str(folder))['bundle']                            # report.html again: the same version
        self.assertEqual((c['entry'], c['laptop']['version_id'], c['laptop']['sent']), ('report.html', a['laptop']['version_id'], 0))
        self.assertEqual(c['laptop']['artifact']['artifact_id'], report)
        # the laptop's list of that version and this computer's record name the same ID
        self.assertEqual(self.listed_artifact(c)['artifact_id'], report)
        self.assertEqual(D.page_artifact(self.record_of(a['id']))['artifact_id'], report)
        (folder / 'report.html').write_text('<title>Report</title><p>two</p>', encoding='utf-8')
        d = self.show_json(str(folder))['bundle']                            # a new version of it
        self.assertEqual((self.listed_artifact(d)['artifact_id'], self.listed_artifact(d)['producer_artifact_id']),
                         (report, 'art_report'))
        (folder / 'index.html').write_text('<title>Cover</title>', encoding='utf-8')
        e = self.show_json(str(folder / 'index.html'), '--name', 'cover')['bundle']   # the cover as a file
        self.assertEqual(e['laptop']['artifact']['artifact_id'], cover)
        self.assertEqual(set(self.record_of(a['id'])['first_artifacts']),
                         {str(folder / 'report.html'), str(folder / 'index.html')})

    def test_a_version_whose_list_went_is_not_whole_even_with_its_cache(self):
        """Whether a version's list is there is looked at every time; its cache only spares reading it."""
        self.laptop_config()
        rows = [('empty', True), ('gone', True), ('empty', False), ('gone', False)]
        for n, (how, cache) in enumerate(rows):
            with self.subTest(list=how, cache_kept=cache):
                page, name = self.make_bundle(self.base / 'work' / f'row{n}'), f'row{n}'
                one = self.show_json(str(page), '--name', name)['bundle']
                rid, v1, store = one['id'], one['laptop']['version_id'], self.store(one['id'])
                listed = store / 'manifests' / f'{v1}.json'
                listed.write_text('') if how == 'empty' else listed.unlink()
                if not cache:
                    for path in (store / 'meta').glob(v1 + '*'):
                        path.unlink()
                (page / 'notes.txt').write_text(f'second {n}', encoding='utf-8')
                two = self.show_json(str(page))['bundle']['laptop']
                state = self.delivery(rid)
                self.assertEqual((state['versions'][v1]['openable'], state['versions'][two['version_id']]['openable']),
                                 (False, True))
                self.assertEqual(state['verified']['version_id'], two['version_id'])
        # The version that opens loses its list: what opens goes to the next whole one, then to none.
        page = self.make_bundle(self.base / 'work' / 'opening')
        one = self.show_json(str(page), '--name', 'opening')['bundle']
        rid, v1, store = one['id'], one['laptop']['version_id'], self.store(one['id'])
        (page / 'notes.txt').write_text('two', encoding='utf-8')
        v2 = self.show_json(str(page))['bundle']['laptop']['version_id']
        (store / 'manifests' / f'{v2}.json').unlink()
        (page / 'notes.txt').write_text('three', encoding='utf-8')
        self.show_json(str(page), extra={'FAKE_SSH_MODE': 'flip'})            # a send that fails there
        state = self.delivery(rid)
        self.assertEqual((state['verified']['version_id'], state['versions'][v2]['openable']), (v1, False))
        self.assertEqual(os.readlink(self.laptop_home / 'agent_delivery' / 'opening'), f'{D.STORE}/{rid}/v/{v1}')
        (store / 'manifests' / f'{v1}.json').write_text('')
        (page / 'notes.txt').write_text('four', encoding='utf-8')
        self.show_json(str(page), extra={'FAKE_SSH_MODE': 'flip'})
        self.assertIsNone(self.delivery(rid)['verified'])
        self.assertIsNone(self.show_json('--status', rid)['bundles'][0]['laptop_current'])

    def test_a_list_that_cannot_be_read_changes_nothing_and_an_empty_one_is_written_again(self):
        """A read error is not a missing list (what opens stays); a list left empty is written again by the same version."""
        self.laptop_config()
        one = self.show_json(str(self.page), '--name', 'analysis')['bundle']
        rid, v0, store = one['id'], one['laptop']['version_id'], self.store(one['id'])
        alias = self.laptop_home / 'agent_delivery' / 'analysis'
        (self.page / 'notes.txt').write_text('V1', encoding='utf-8')
        v1 = self.show_json(str(self.page))['bundle']['laptop']['version_id']
        listed = store / 'manifests' / f'{v1}.json'
        whole = listed.read_bytes()
        broken = [('unreadable', lambda: listed.chmod(0), lambda: listed.chmod(0o644)),
                  ('unreadable and empty', lambda: (listed.write_text(''), listed.chmod(0)),
                   lambda: (listed.chmod(0o644), listed.write_bytes(whole)))]
        if os.path.exists('/proc/self/mem'):            # there, but every read fails (`grep -c` still prints 0)
            broken.append(('read error', lambda: (listed.unlink(), listed.symlink_to('/proc/self/mem')),
                           lambda: (listed.unlink(), listed.write_bytes(whole))))
        for n, (how, breaks, mends) in enumerate(broken):
            for cache in (True, False):
                with self.subTest(list=how, cache_kept=cache):
                    if cache and not (store / 'meta' / v1).exists():         # made again by any whole look
                        self.show_json(str(self.page), extra={'FAKE_SSH_MODE': 'flip'})
                    if cache:
                        self.assertTrue((store / 'meta' / v1).exists())
                    else:
                        for path in (store / 'meta').glob(v1 + '*'):
                            path.unlink()
                    breaks()
                    try:
                        (self.page / 'notes.txt').write_text(f'V2 {n} {cache}', encoding='utf-8')
                        failed = self.show_json(str(self.page), extra={'FAKE_SSH_MODE': 'flip'})['bundle']['laptop']
                    finally:
                        mends()
                    self.assertNotEqual(failed['state'], 'arrived')
                    self.assertEqual(os.readlink(alias), f'{D.STORE}/{rid}/v/{v1}')       # V1 still opens
                    self.assertEqual(self.delivery(rid)['verified']['version_id'], v1)
        # A list left empty (the power went right after it was written) is written again when the version is sent
        # again, and the version opens.
        (self.page / 'notes.txt').write_text('V3', encoding='utf-8')
        v3 = self.show_json(str(self.page), extra={
            'FAKE_SSH_RECV_FROM': 'settle 1 3 || bad=1',
            'FAKE_SSH_RECV_TO': ': > "$store/manifests/$ver.json"; settle 1 3 || bad=1'})['bundle']['laptop']['version_id']
        self.assertEqual(self.delivery(rid)['verified']['version_id'], v1)    # V3 there without its list: not whole
        again = self.show_json(str(self.page))['bundle']
        self.assertEqual((again['laptop']['state'], again['laptop_current']['version_id']), ('arrived', v3))
        self.assertEqual(self.state_matches_disk(rid)['verified']['version_id'], v3)
        self.assertNotEqual(v0, v3)

    def test_a_page_with_nothing_whole_has_no_link_in_a_list_another_hand_over_writes(self):
        self.laptop_config()
        alpha = self.base / 'work' / 'alpha'
        alpha.mkdir(parents=True)
        (alpha / 'index.html').write_text('<title>Alpha</title><link rel="stylesheet" href="style.css">', encoding='utf-8')
        (alpha / 'style.css').write_text('body{}')
        first = self.show_json(str(alpha), '--name', 'alpha')['bundle']
        rid, one = first['id'], first['laptop']['version_id']
        (self.store(rid) / 'v' / one / 'style.css').unlink()
        self.show_json(str(alpha))                                          # nothing whole there now
        (alpha / 'style.css').write_text('body{color:red}')
        self.run_show(str(alpha), extra={'FAKE_SSH_MODE': 'flip'})          # a failed send between
        self.show_json(str(self.page), '--name', 'beta')                    # another page rewrites the list
        registry = json.loads((self.state / 'hearting' / 'show' / 'bundles.json').read_text())['bundles']
        record = next(r for r in registry.values() if r['id'] == rid)
        self.assertIn('laptop_current', record)
        self.assertIsNone(record['laptop_current'])                          # said: nothing whole opens
        self.assertIsNone(self.show_json('--status', rid)['bundles'][0]['laptop_current'])
        base = self.laptop_home / 'agent_delivery'
        listing = subprocess.run(['sh', '-c', f'base={shlex.quote(str(base))}' + D.index_page.LISTING],
                                 capture_output=True, text=True, timeout=30).stdout
        folders, _ = D.index_page.parse_listing(listing)
        with mock.patch.dict(os.environ, self.env):
            page = D.index_page.build(registry, folders, base=str(base), now=time.time(), t=D._translator())
        start = page.index(f'data-id="{rid}"')
        row = page[start:min(i for i in (page.find('<div class="row', start), page.find('</section>', start)) if i > 0)]
        self.assertNotIn('href=', row)
        self.assertNotIn('On laptop ✓', row)
        # A whole version again: the link comes back.
        (alpha / 'style.css').write_text('body{color:blue}')
        again = self.show_json(str(alpha))['bundle']
        self.assertEqual((again['laptop']['state'], again['laptop_current']['version_id']),
                         ('arrived', again['laptop']['version_id']))

    def test_stray_names_holding_a_newline_never_reach_outside_the_receiving_folder(self):
        self.laptop_config()
        log = self.tar_log()
        self.run_show(str(self.page), '--name', 'analysis',
                      extra={'FAKE_SSH_MODE': 'cut', 'FAKE_SSH_CUT_AT': '영상/clip.mp4', 'FAKE_SSH_TAR_LOG': str(log)})
        rid = self.show_json('--status')['bundles'][0]['id']
        incoming = next((self.store(rid) / 'incoming').iterdir())
        crafted = incoming / 'd' / 'z\n..'
        crafted.mkdir(parents=True)
        (crafted / 'b').write_text('stray')
        victim = self.store(rid) / 'incoming' / 'b'
        victim.write_text('outside the receiving folder')
        self.run_show(str(self.page))
        self.assertEqual(victim.read_text(), 'outside the receiving folder')

    def test_an_older_version_sent_again_opens_as_its_edited_copy(self):
        self.laptop_config()
        first = self.show_json(str(self.page), '--name', 'analysis')['bundle']
        rid, one = first['id'], first['laptop']['version_id']
        (self.store(rid) / 'v' / one / 'style.css').write_text('body { color: red }')       # edited on the laptop
        (self.page / 'notes.txt').write_text('changed', encoding='utf-8')
        self.show_json(str(self.page))
        (self.page / 'notes.txt').write_text('unrelated work beside the page', encoding='utf-8')
        again = self.show_json(str(self.page))['bundle']
        self.assertEqual((again['laptop']['state'], again['laptop_current']['version_id']), ('mismatch', one))
        state = self.delivery(rid)
        self.assertEqual((state['verified']['version_id'], state['versions'][one]['device_changes']['changed']),
                         (one, ['style.css']))
        self.assertEqual(os.readlink(self.laptop_home / 'agent_delivery' / 'analysis'), f'{D.STORE}/{rid}/v/{one}')

    def test_the_same_version_cut_before_its_end_moves_nothing(self):
        self.laptop_config()
        first = self.show_json(str(self.page), '--name', 'analysis')['bundle']
        rid, one = first['id'], first['laptop']['version_id']
        (self.page / 'notes.txt').write_text('changed', encoding='utf-8')
        two = self.show_json(str(self.page))['bundle']['laptop']['version_id']
        before = self.delivery(rid)
        (self.page / 'notes.txt').write_text('unrelated work beside the page', encoding='utf-8')     # back to the first
        done = self.run_show(str(self.page), extra={'FAKE_SSH_MODE': 'cut', 'FAKE_SSH_CUT_AT': 'end@start'})
        self.assertIn('No link to open this version on the laptop — the copy stopped', done.stdout)
        state = self.delivery(rid)
        self.assertEqual((state['target']['version_id'], state['target']['state']), (one, 'interrupted'))
        self.assertEqual((state['verified']['version_id'], state['last_success_at']), (two, before['last_success_at']))
        self.assertEqual(os.readlink(self.laptop_home / 'agent_delivery' / 'analysis'), f'{D.STORE}/{rid}/v/{two}')

    def test_an_earlier_format_folder_not_whole_is_never_named_as_what_opens(self):
        self.laptop_config()
        rid = self.show_json(str(self.page), '--name', 'analysis', extra={'FAKE_SSH_MODE': 'down'})['bundle']['id']
        old = self.laptop_home / 'agent_delivery' / 'analysis'
        old.mkdir(parents=True)
        (old / '.hearting-show').write_text(rid + '\n')
        (old / 'other.html').write_text('the earlier copy, without its entry page')
        self.run_show(str(self.page), extra={'FAKE_SSH_MODE': 'flip'})
        state = self.delivery(rid)
        self.assertEqual((state['verified'], state['versions']['legacy']['openable']), (None, False))
        done = self.run_show(str(self.page), extra={'FAKE_SSH_MODE': 'cut', 'FAKE_SSH_CUT_AT': 'manifest.tsv'})
        self.assertNotIn('last verified copy', done.stdout)
        self.assertIsNone(self.delivery(rid)['verified'])
        self.assertIsNone(self.show_json('--status', rid)['bundles'][0]['laptop_current'])

    def test_three_hundred_versions_keep_the_command_small(self):
        self.laptop_config()
        first = self.show_json(str(self.page), '--name', 'analysis')['bundle']
        rid, one = first['id'], first['laptop']['version_id']
        store = self.store(rid)
        record = next(iter(json.loads((self.state / 'hearting' / 'show' / 'bundles.json').read_text())['bundles'].values()))
        bundle = {k: record.get(k) for k in ('id', 'name', 'source', 'entry', 'about')}
        laptop = {'ssh_host': 'localhost', 'dir': '~/agent_delivery'}
        sizes, make = [], D._receive_script

        def measured(*args, **kwargs):
            script = make(*args, **kwargs)
            sizes.append(len(script.encode('utf-8')))
            return script

        def deliver(text):
            (self.page / 'notes.txt').write_text(text, encoding='utf-8')
            _, _, files = D.check_bundle(self.page, bundle['entry'])
            with mock.patch.dict(os.environ, self.env), mock.patch.object(D, '_receive_script', measured):
                return D.copy_to_laptop(laptop, bundle, self.page, files)
        self.assertEqual(deliver('second')['state'], 'arrived')           # two versions there
        state = self.delivery(rid)
        made = []
        for i in range(299):        # versions published earlier, as the laptop keeps them
            vid = f'{i + 1:016x}'
            shutil.copytree(store / 'v' / one, store / 'v' / vid, symlinks=True)
            shutil.copy(store / 'manifests' / f'{one}.json', store / 'manifests' / f'{vid}.json')
            state['versions'][vid] = {**state['versions'][one], 'path': f'v/{vid}',
                                      'open': f'{D.STORE}/{rid}/v/{vid}/분석 결과.html', 'manifest': f'manifests/{vid}.json'}
            made.append(vid)
        (store / 'delivery.json').write_text(D._dump(state), encoding='utf-8')
        result = deliver('changed')
        self.assertEqual(result['state'], 'arrived', result)
        # what is sent does not grow with the versions there (one line per version would add some 15 KB)
        self.assertLess(abs(sizes[1] - sizes[0]), 1 << 10, sizes)
        self.assertLess(sizes[1], 24 << 10)
        _, _, files = D.check_bundle(self.page, bundle['entry'])
        state = self.delivery(rid)
        self.assertEqual(len(state['versions']), 302)
        self.assertTrue(all(v['openable'] for v in state['versions'].values()))
        self.assertEqual(state['verified']['version_id'], result['version_id'])
        # A copy that cannot even start says so in one line; the hand-over itself still stands.
        real = subprocess.Popen

        def popen(command, *args, **kwargs):           # only the receiving call is too long to start
            if any('tar -xf' in str(part) for part in command):
                raise OSError(7, 'Argument list too long')
            return real(command, *args, **kwargs)

        with mock.patch.dict(os.environ, self.env), mock.patch.object(D.subprocess, 'Popen', popen):
            failed = D.copy_to_laptop(laptop, bundle, self.page, files)
        self.assertEqual((failed['state'], failed['reason']), ('missing', 'launch'))
        with mock.patch.dict(os.environ, self.env), mock.patch.object(D, 'copy_to_laptop', side_effect=OSError(7, 'E2BIG')), \
                mock.patch('sys.stdout', new_callable=io.StringIO) as printed:
            code = D.cmd_show(str(self.page), None, False)
        self.assertIn(code, (0, 1))
        self.assertNotRegex(printed.getvalue(), LOOPBACK)
        self.assertIn('No link to open this version on the laptop — the copy could not be started on this computer', printed.getvalue())

    def test_names_that_split_lines_elsewhere_keep_the_state_readable(self):
        self.laptop_config()
        folder = self.base / 'work' / 'seps'
        folder.mkdir(parents=True)
        (folder / 'index.html').write_text('<p>page</p>', encoding='utf-8')
        (folder / 'a\u2028b.txt').write_text('odd name sent', encoding='utf-8')
        report = self.show_json(str(folder), '--name', 'seps')['bundle']
        rid = report['id']
        first = self.delivery(rid)
        # A file placed beside it on the laptop, its name holding them too, goes into the state as it is.
        (self.store(rid) / 'v' / report['laptop']['version_id'] / 'memo\u2028x\u2029y\u0085z.txt').write_text('mine')
        for _ in range(2):
            self.assertEqual(self.show_json(str(folder))['bundle']['laptop']['state'], 'mismatch')
        self.assertEqual(list(self.store(rid).glob('delivery.unreadable-*.json')), [])
        version = report['laptop']['version_id']
        self.assertEqual(self.delivery(rid)['versions'][version]['verified_at'], first['versions'][version]['verified_at'])

    def test_a_backslash_name_is_left_out_and_the_rest_goes(self):
        self.laptop_config()
        folder = self.base / 'work' / 'slash'
        folder.mkdir(parents=True)
        (folder / 'index.html').write_text('<p>page</p>', encoding='utf-8')
        (folder / 'back\\slash.txt').write_text('cannot be opened here')
        done = self.run_show(str(folder), '--name', 'slash')
        self.assertIn('Laptop: arrival confirmed (1 files', done.stdout)
        self.assertIn('Laptop: left out 1 files whose names hold a backslash (they cannot be opened here): '
                      'back\\slash.txt', done.stdout)
        # An entry page named so cannot go at all, and the line says why (sending again would not help).
        page = folder / 'odd\\name.html'
        page.write_text('<p>entry</p>', encoding='utf-8')
        done = self.run_show(str(page), '--name', 'slash-entry')
        self.assertIn("No link to open on the laptop — the entry page's name holds a backslash, which cannot be opened "
                      "here; rename it\n", done.stdout)

    def test_scratch_an_attempt_killed_outright_left_is_cleared_later(self):
        self.laptop_config()
        rid = self.show_json(str(self.page), '--name', 'analysis')['bundle']['id']
        store = self.store(rid)
        old, fresh = store / '.ctl-0badc0de', store / '.rx-1badc0de'
        stale = store / 'incoming' / '0123456789abcdef.2badc0de'
        for path in (old, fresh, stale):
            path.mkdir(parents=True)
            (path / 'x').write_text('left behind')
        for path in (old, stale):
            self.age(path, 25 * 3600)
        (self.page / 'notes.txt').write_text('changed', encoding='utf-8')
        self.show_json(str(self.page))
        self.assertFalse(old.exists())
        self.assertFalse(stale.exists())
        self.assertTrue(fresh.exists())                 # it may be another send's, still running: by age only

    def test_awkward_names_are_hashed_in_one_run_and_resumed(self):
        self.laptop_config()
        folder = self.base / 'work' / 'names'
        folder.mkdir(parents=True)
        (folder / 'index.html').write_text('<p>names</p>', encoding='utf-8')
        for name in ('-dash.txt', 'quo"te.txt', 'sp ace.txt'):
            (folder / name).write_text('content of ' + name, encoding='utf-8')
        log = self.tar_log()
        done = self.run_show(str(folder), '--name', 'names',
                             extra={'FAKE_SSH_MODE': 'cut', 'FAKE_SSH_CUT_AT': 'sp ace.txt', 'FAKE_SSH_TAR_LOG': str(log)})
        self.assertIn('No link to open on the laptop — the copy stopped', done.stdout)
        report = self.show_json(str(folder), extra={'FAKE_SSH_TAR_LOG': str(log)})['bundle']['laptop']
        self.assertEqual((report['state'], report['matched'], report['sent']), ('arrived', 4, 1))
        self.assertEqual(self.payloads(log)[1], ['sp ace.txt'])
        rid = self.show_json('--status', 'names')['bundles'][0]['id']
        self.assertEqual(self.opened(rid, report['version_id'], 'quo"te.txt'), b'content of quo"te.txt')

    def test_the_list_links_a_checked_copy_by_name_path_when_the_alias_points_there(self):
        laptop = {'ssh_host': 'localhost', 'dir': '~/agent_delivery'}
        bundle = {'id': 'abcdef12', 'name': 'analysis', 'source': str(self.page), 'entry': '분석 결과.html', 'page': None,
                  'updated': time.time(), 'files': 6, 'bytes': 4436}
        _, _, files = D.check_bundle(self.page, bundle['entry'])
        listed = self.laptop_home / 'agent_delivery' / 'index.html'

        def deliver(mode=None):
            with mock.patch.dict(os.environ, {**self.env, **({'FAKE_SSH_MODE': mode} if mode else {})}):
                t = D._translator()

                def index(folders, base, outcome):
                    return D.index_page.build({'tok': {**bundle, **outcome}}, folders, base=base, now=time.time(), t=t)
                result = D.copy_to_laptop(laptop, bundle, self.page, files, index=index)
            self.assertEqual(result.get('index', {}).get('state'), 'written', result)
            page = listed.read_text(encoding='utf-8')
            start = page.index('data-id="abcdef12"')
            ends = [i for i in (page.find('<div class="row', start), page.find('</section>', start)) if i > 0]
            return result, page[start:min(ends)]

        result, row = deliver('flip')                       # nothing checked yet: nothing to open
        self.assertEqual((result['state'], result['current']), ('mismatch', None))
        self.assertIn('Not on laptop', row)
        self.assertNotIn('href=', row)
        result, row = deliver()
        one = result['version_id']
        self.assertEqual(result['state'], 'arrived')
        self.assertIn('On laptop ✓', row)
        self.assertIn('href="analysis/', row)
        self.assertNotIn(f'href="{D.STORE}/abcdef12/v/{one}/', row)
        # Edited there: it still opens, as an edited copy, and the list does not call it arrived.
        published = self.laptop_home / 'agent_delivery' / D.STORE / 'abcdef12' / 'v' / one / 'notes.txt'
        published.write_text('edited on the laptop', encoding='utf-8')
        result, row = deliver()
        self.assertEqual((result['state'], result['current']['version_id']), ('mismatch', one))
        self.assertIn('Last verified copy', row)
        self.assertNotIn('On laptop ✓', row)
        self.assertIn('href="analysis/', row)
        self.assertNotIn(f'href="{D.STORE}/abcdef12/v/{one}/', row)
        (self.page / 'notes.txt').write_text('changed', encoding='utf-8')
        result, row = deliver('flip')                       # a newer copy failed: the checked one still opens
        self.assertEqual((result['state'], result['current']['version_id']), ('mismatch', one))
        self.assertNotEqual(result['version_id'], one)
        self.assertIn('Last verified copy', row)
        self.assertNotIn('On laptop ✓', row)
        self.assertIn('href="analysis/', row)
        self.assertNotIn(f'href="{D.STORE}/abcdef12/v/{one}/', row)
        (published.parent / 'style.css').unlink()          # now nothing whole is there: no link, copy incomplete
        result, row = deliver('flip')
        self.assertEqual((result['state'], result['current']), ('mismatch', None))
        self.assertIn('Copy incomplete', row)
        self.assertNotIn('href=', row)

    def test_user_config_is_validated_and_reported(self):
        with mock.patch.dict(os.environ, {'XDG_CONFIG_HOME': str(self.config)}):
            self.assertEqual(D.validate_user_config()['status'], 'absent')
            self.set_config(port=5501, laptop={'ssh_host': 'localhost', 'dir': '~/x'})
            self.assertEqual(D.validate_user_config()['status'], 'valid')
            for bad in ({'port': 80}, {'laptop': {'ssh_host': '-oProxyCommand=x', 'dir': '~/x'}},
                        {'laptop': {'ssh_host': 'h', 'dir': 'relative'}}):
                self.set_config(**bad)
                self.assertEqual(D.validate_user_config()['status'], 'invalid', bad)
        done = self.run_show(str(self.page))
        self.assertEqual(done.returncode, 2)
        self.assertIn('show.json', done.stderr)


class ScriptReachedTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix='script-reached-')
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def put(self, rel, text=''):
        path = self.root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding='utf-8')

    def select(self):
        files = D._Files(self.root, listed=True).sizes
        reached = D.check_bundle(self.root, 'index.html', from_page=True)[2]
        return D.script_reached(self.root, files, reached)

    def test_names_directories_fragments_attributes_and_following(self):
        self.put('index.html', '''<script type="application/json">{"figure":"named.png"}</script>
            <script src="main.js"></script><div data-file="data.png" onclick="open('clicked.png')"
            data-prefix="detail-" data-suffix=".html" srcdoc="<img src='inside.png'>"></div>''')
        self.put('main.js', '''let a = 'shots/' + row; let b = `plan-${p}-${s}.html`;
            let c = 'next.html'; let d = 'not-another.png-suffix';''')
        for name in ('named.png', 'data.png', 'clicked.png', 'inside.png', 'shots/a/b.png',
                     'plan-1-now.html', 'detail-one.html', 'next.html', 'nested.png', 'notes.md', 'runs/big.bin', 'another.png'):
            self.put(name)
        self.put('next.html', '<script>"nested.png"</script>')
        got = self.select()
        self.assertEqual(set(got), {'named.png', 'data.png', 'clicked.png', 'inside.png', 'shots/a/b.png',
                                    'plan-1-now.html', 'detail-one.html', 'next.html', 'nested.png'})

    def test_bad_required_resources_exclude_only_the_named_page(self):
        self.put('index.html', '<script>"missing.html"; "remote.html"; "dynamic.html"; "good.html"</script>')
        self.put('missing.html', '<img src="absent.png">')
        self.put('remote.html', '<link rel="stylesheet" href="https://example.invalid/x.css">')
        self.put('dynamic.html', '<img src="${image}">')
        self.put('good.html', '<img src="good.png">')
        self.put('good.png')
        self.assertEqual(set(self.select()), {'good.html', 'good.png'})

    def test_fragments_across_successive_reached_scripts(self):
        self.put('index.html', '<script>"cross-"; "later.js"</script>')
        self.put('later.js', 'const suffix = ".html";')
        self.put('cross-result.html')
        self.assertEqual(set(self.select()), {'later.js', 'cross-result.html'})

    def test_quoted_fragments_match_the_old_expression(self):
        cases = {
            'quote kinds': """'single-'; "double-"; `tick-`; '.png'""",
            'escaped and doubled backslashes': r'''".png"; "before-\"hidden-"; 'even-\\'; "after-"''',
            'escaped quote as the only close': r'''".png"; 'before-${x}fallback-\' \w+''',
            'template substitutions': '`template-${first}-${second}.png`',
            'multiline string': '"/foo\n/bar/multiline-"; ".png"',
            'unclosed quote and substitution': '".png"; "before-"; "${open"; `unclosed-',
        }
        names = {f'{head}-picked.png' for head in ('single', 'double', 'tick', 'before', 'hidden',
                                                   'even', 'after', 'fallback', 'template', 'multiline',
                                                   'unclosed')}
        for case, text in cases.items():
            with self.subTest(case=case):
                pieces = {part for match in re.finditer(r"""(['"`])((?:\\.|(?!\1).)*?)\1""", text, re.S)
                          for part in re.split(r'\$\{[^}]*\}', match[2])}
                heads = tuple(p.rsplit('/', 1)[-1] for p in pieces if len(p.rsplit('/', 1)[-1]) >= 3)
                tails = tuple(p for p in pieces if '.' in p)
                expected = {name for name in names if name.startswith(heads) and name.endswith(tails)}
                self.assertTrue(expected)
                self.put('index.html', f'<script>{text}</script>')
                reached = {'index.html': (self.root / 'index.html').stat().st_size}
                files = {**reached, **dict.fromkeys(names, 0)}
                self.assertEqual(set(D.script_reached(self.root, files, reached)), expected)

    def test_later_script_can_close_a_quote_and_substitution(self):
        self.put('index.html', '<script>later.js; `cross-${pending</script>')
        self.put('later.js', 'value}.png`')
        self.put('cross-result.png')
        self.assertEqual(set(self.select()), {'later.js', 'cross-result.png'})

    def test_raw_matches_keep_boundaries_and_overlap(self):
        self.put('index.html', '<script>asset more.png; _wrong.png; wrong2.png-extra; '
                               'near-dir/both; /some folder/path; 한글.png; {icon}.png</script>')
        for name in ('asset', 'asset more.png', 'wrong.png', 'wrong2.png', 'dir/other',
                     'near-dir/other', 'some folder/other', '한글.png', '{icon}.png'):
            self.put(name)
        self.assertEqual(set(self.select()), {'asset', 'asset more.png', 'near-dir/other',
                                             'some folder/other', '한글.png', '{icon}.png'})

    def test_large_minified_scripts_with_escaped_quotes(self):
        links = []
        expected = set()
        for i in range(8):
            script, asset = f'bundle-{i}.js', f'asset-{i}.png'
            links.append(f'<script src="{script}"></script>')
            body = f'const asset = "{asset}"; void /\x27/;' + r"void /\'\w+/;" * 16_000
            body += r'void /\w+/;' * ((500_000 - len(body)) // len(r'void /\w+/;'))
            self.put(script, body.ljust(500_000))
            self.put(asset)
            expected.add(asset)
        self.put('index.html', ''.join(links))
        self.put('notes.md')
        start = time.perf_counter()
        self.assertEqual(set(self.select()), expected)
        elapsed = time.perf_counter() - start
        self.assertLess(elapsed, 20, f'minified script selection took {elapsed:.3f} s')

    def test_limits_names_read_failure_and_max_parse_size(self):
        self.put('index.html', '<script>"many/"; "huge.bin"; "bad\\name.png"; "oversize.js"</script>')
        self.put('oversize.js', '"unseen.png"')
        self.put('unseen.png')
        base = {'index.html': (self.root / 'index.html').stat().st_size, 'oversize.js': D.MAX_PARSE_BYTES + 1,
                'unseen.png': 0, 'bad\\name.png': 0}
        self.assertEqual(D.script_reached(self.root, base, {'index.html': base['index.html']}), {'oversize.js': base['oversize.js']})
        exactly = {'index.html': base['index.html'], **{f'many/{i}.bin': 0 for i in range(2000)}}
        self.assertEqual(len(D.script_reached(self.root, exactly, {'index.html': base['index.html']})), 2000)
        files = {**base, **{f'many/{i}.bin': 0 for i in range(2001)}}
        self.assertEqual(D.script_reached(self.root, files, {'index.html': base['index.html']}), {})
        exact_bytes = {'index.html': base['index.html'], 'huge.bin': 50 << 20}
        self.assertEqual(D.script_reached(self.root, exact_bytes, {'index.html': base['index.html']}),
                         {'huge.bin': 50 << 20})
        files = {**base, 'huge.bin': (50 << 20) + 1}
        self.assertEqual(D.script_reached(self.root, files, {'index.html': base['index.html']}), {})
        with mock.patch.object(Path, 'read_bytes', side_effect=OSError('unreadable')):
            self.assertEqual(D.script_reached(self.root, base, {'index.html': base['index.html']}), {})

    def test_refs_keep_their_order_and_include_all_script_text(self):
        parser = D._Refs()
        parser.feed('<img src="one.png" data-x="value"><script type="module">import "./two.js"</script>')
        self.assertEqual(parser.found, [('resource', 'one.png'), ('module', 'import "./two.js"')])
        self.assertEqual(parser.scripts, ['value', 'import "./two.js"'])

    def test_3000_file_selection_measurement(self):
        self.put('index.html', '<script>"selected.png"</script>')
        self.put('selected.png', 'x')
        for i in range(2998):
            self.put(f'files/item-{i}.bin', 'x')
        files = D._Files(self.root, listed=True).sizes
        self.assertEqual(len(files), 3000)
        started = time.perf_counter()
        got = D.script_reached(self.root, files, {'index.html': files['index.html']})
        print(f'3000-file script selection: {time.perf_counter() - started:.6f} s', flush=True)
        self.assertEqual(got, {'selected.png': 1})


if __name__ == '__main__':
    unittest.main()
