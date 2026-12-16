#!/usr/bin/env python3
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
import http.client
import json
import re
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
# flip (one byte of style.css changed on the way, same size), extra (a file that
# was not sent appears beside the received ones), cut (the connection drops in
# the middle of the file FAKE_SSH_CUT_AT), index-fail (the list cannot be renamed
# into place), listing-cut (the laptop folder listing never reaches its end),
# slow-walk (counting a folder from outside Hearting takes 25 seconds).
# FAKE_SSH_TAR_LOG: a folder that keeps every tar stream sent, before any cut.
FAKE_SSH = r'''#!/usr/bin/env python3
import io, os, subprocess, sys, tarfile, time
mode = os.environ.get('FAKE_SSH_MODE')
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
    command = command.replace('tar -xf -;', 'tar -xf -; printf X | dd of=style.css bs=1 count=1 conv=notrunc 2>/dev/null;')
if mode == 'extra':
    command = command.replace('tar -xf -;', 'tar -xf -; printf x > extra.bin;')
if mode == 'index-fail':
    command = command.replace('elif mv -f', 'elif false')
if mode == 'listing-cut':
    command = command.replace('@@end', '@@cut')
if mode == 'slow-walk':
    command = command.replace('du -sk', 'sleep 25; du -sk')
os.environ['HOME'] = os.environ['FAKE_LAPTOP_HOME']
log = os.environ.get('FAKE_SSH_TAR_LOG')
if 'tar -xf' in command and (log or mode == 'cut'):
    data = sys.stdin.buffer.read()
    if log:
        with open(os.path.join(log, '%03d.tar' % len(os.listdir(log))), 'wb') as handle:
            handle.write(data)
    if mode == 'cut':
        with tarfile.open(fileobj=io.BytesIO(data)) as stream:
            member = next(m for m in stream if m.name == os.environ['FAKE_SSH_CUT_AT'])
        data = data[:member.offset_data + member.size // 2]
    done = subprocess.run(['sh', '-c', command], input=data)
    sys.exit(255 if mode == 'cut' else done.returncode)
os.execvp('sh', ['sh', '-c', command])
'''


def free_port():
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        return sock.getsockname()[1]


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
        match = re.search(rf'http://localhost:{port}/(analysis-[0-9a-f]{{16}})/(\S+)', done.stdout)
        self.assertIsNotNone(match, done.stdout)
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
        self.assertIn(first, done.stdout)                       # same folder, same address
        self.assertIn('started again on the same port', done.stdout)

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
            self.assertIn(f'http://localhost:{moved}/', done.stdout)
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

    def test_no_tunnel_says_the_laptop_has_not_received_it(self):
        self.set_config(port=free_port(), laptop={'ssh_host': 'localhost', 'ssh_port': 2222, 'dir': '~/agent_delivery'})
        done = self.run_show(str(self.page), extra={'FAKE_SSH_MODE': 'down'})
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn('Laptop: not delivered (no connection to the laptop)', done.stdout)
        self.assertIn('State: handed over, not yet confirmed', done.stdout)
        self.assertNotIn('file://', done.stdout)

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
        if D.index_page.is_scratch(str(self.page)):      # a /tmp source is a test hand-over: hidden, named below
            self.assertNotIn(f'data-id="{bundle["id"]}"', page)
            self.assertIn('test deliveries from /tmp hidden (analysis)', page)
        else:
            self.assertIn(f'data-id="{bundle["id"]}"', page)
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

    def test_a_partial_copy_is_reported_as_incomplete(self):
        self.set_config(port=free_port(), laptop={'ssh_host': 'localhost', 'dir': '~/agent_delivery'})
        done = self.run_show(str(self.page), extra={'FAKE_SSH_MODE': 'partial'})
        self.assertEqual(done.returncode, 0, done.stderr)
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

    def test_the_laptop_opens_a_version_checked_file_by_file(self):
        self.laptop_config()
        bundle = self.show_json(str(self.page), '--name', 'analysis')['bundle']
        laptop = bundle['laptop']
        self.assertEqual((laptop['state'], laptop['matched'], laptop['sent'], laptop['reused']), ('arrived', 6, 6, False))
        _, _, files = D.check_bundle(self.page, '분석 결과.html')
        content = D.content_manifest(self.page, files)
        version = content['version']
        self.assertEqual((laptop['version'], laptop['content_digest']), (version, content['content_digest']))
        copy = self.base / 'elsewhere' / 'page'
        shutil.copytree(self.page, copy)
        self.assertEqual(D.content_manifest(copy, files)['version'], version)       # same content, same version
        link = self.laptop_home / 'agent_delivery' / 'analysis'
        self.assertEqual(os.readlink(link), f'{D.STORE}/{bundle["id"]}/v/{version}')
        self.assertEqual((link / '영상' / 'clip.mp4').read_bytes(), self.video)
        state = self.delivery(bundle['id'])
        self.assertEqual((state['schema'], state['delivery_id'], state['current'], state['latest'], state['previous']),
                         ('hearting-delivery/v1', bundle['id'], version, version, None))
        self.assertEqual(state['open'], 'analysis/분석 결과.html')
        self.assertIsNotNone(state['last_sync_at'])
        row = state['versions'][version]
        self.assertEqual((row['state'], row['files'], row['received'], row['extra'], row['path']),
                         ('arrived', 6, 6, 0, f'v/{version}'))
        manifest = json.loads((self.store(bundle['id']) / row['manifest']).read_text(encoding='utf-8'))
        self.assertEqual((manifest['schema'], manifest['version'], manifest['files']),
                         ('hearting-delivery-manifest/v1', version, content['files']))
        self.assertEqual(state['artifact'], laptop['artifact'])
        self.assertEqual(state['artifact']['kind'], 'host-path')                    # the fixture is outside an artifact root
        self.assertTrue(state['artifact']['artifact_id'].startswith('show_'))
        self.assertNotIn(str(self.laptop_home), json.dumps(state['artifact'], ensure_ascii=False))
        self.assertEqual(bundle['laptop_current'], {'version': version, 'url': laptop['url'], 't': laptop['t']})

    def test_same_size_other_bytes_fail_the_check_and_the_checked_copy_stays(self):
        self.laptop_config()
        first = self.show_json(str(self.page), '--name', 'analysis')['bundle']
        old, link = first['laptop']['version'], self.laptop_home / 'agent_delivery' / 'analysis'
        (self.page / 'notes.txt').write_text('changed', encoding='utf-8')
        done = self.run_show(str(self.page), extra={'FAKE_SSH_MODE': 'flip'})
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn('Laptop: copy incomplete (5/6 files match)', done.stdout)
        self.assertIn('Laptop: the last verified copy still opens: ' + first['laptop']['url'], done.stdout)
        self.assertNotIn('Link (laptop file)', done.stdout)                     # the new copy is not offered
        self.assertIn('State: handed over, not yet confirmed', done.stdout)
        self.assertEqual(os.readlink(link), f'{D.STORE}/{first["id"]}/v/{old}')
        self.assertEqual((link / 'notes.txt').read_text(), 'unrelated work beside the page')
        self.assertEqual((link / 'style.css').read_bytes(), (self.page / 'style.css').read_bytes())
        state = self.delivery(first['id'])
        new = state['latest']
        self.assertNotEqual(new, old)
        self.assertEqual((state['current'], state['versions'][old]['state']), (old, 'arrived'))
        self.assertEqual((state['versions'][new]['state'], state['versions'][new]['received']), ('failed', 5))
        status = self.show_json('--status', first['id'])['bundles'][0]
        self.assertEqual((status['states'], status['laptop']['state'], status['laptop']['bad']),
                         (['pending'], 'mismatch', ['style.css']))
        self.assertEqual(status['laptop_current']['version'], old)
        # The next hand-over sends only the damaged file; the copy it replaces stays as the previous one.
        log = self.tar_log()
        again = self.show_json(str(self.page), extra={'FAKE_SSH_TAR_LOG': str(log)})['bundle']['laptop']
        self.assertEqual((again['state'], again['sent'], again['version']), ('arrived', 1, new))
        self.assertEqual(self.payloads(log), [['style.css']])
        self.assertEqual(os.readlink(link), f'{D.STORE}/{first["id"]}/v/{new}')
        self.assertEqual((link / 'notes.txt').read_text(), 'changed')
        state = self.delivery(first['id'])
        self.assertEqual((state['current'], state['previous']), (new, old))
        self.assertEqual(sorted(p.name for p in (self.store(first['id']) / 'v').iterdir()), sorted([old, new]))

    def test_an_extra_file_fails_the_check_and_nothing_unchecked_opens(self):
        self.laptop_config()
        done = self.run_show(str(self.page), '--name', 'analysis', extra={'FAKE_SSH_MODE': 'extra'})
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn('Laptop: copy incomplete (6/6 files match)', done.stdout)
        self.assertIn('Laptop: 1 files that were not sent are in the new copy; it was not used', done.stdout)
        for line in ('Link (laptop file)', 'last verified copy', 'Laptop: arrival confirmed'):
            self.assertNotIn(line, done.stdout)
        link = self.laptop_home / 'agent_delivery' / 'analysis'
        self.assertFalse(os.path.lexists(link))
        report = self.show_json('--status')['bundles'][0]
        self.assertEqual((report['states'], report['laptop']['extra'], report['laptop_current']), (['pending'], 1, None))
        state = self.delivery(report['id'])
        self.assertIsNone(state['current'])
        self.assertEqual((state['versions'][state['latest']]['state'], state['versions'][state['latest']]['extra']),
                         ('failed', 1))
        # Next time the stray file is removed and every file already there is kept: nothing is sent.
        log = self.tar_log()
        done = self.run_show(str(self.page), extra={'FAKE_SSH_TAR_LOG': str(log)})
        self.assertIn('Laptop: arrival confirmed (6 files', done.stdout)
        self.assertIn('Laptop: 0 of 6 files sent; the rest were already there and verified', done.stdout)
        self.assertEqual(self.payloads(log), [[]])
        self.assertFalse((link / 'extra.bin').exists())

    def test_a_copy_cut_off_continues_with_only_the_files_that_did_not_arrive(self):
        self.laptop_config()
        log = self.tar_log()
        done = self.run_show(str(self.page), '--name', 'analysis',
                             extra={'FAKE_SSH_MODE': 'cut', 'FAKE_SSH_CUT_AT': '영상/clip.mp4', 'FAKE_SSH_TAR_LOG': str(log)})
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn('Laptop: not delivered (the copy stopped)', done.stdout)
        link = self.laptop_home / 'agent_delivery' / 'analysis'
        self.assertFalse(os.path.lexists(link))
        rid = self.show_json('--status')['bundles'][0]['id']
        state = self.delivery(rid)
        self.assertEqual((state['current'], state['versions'][state['latest']]['state']), (None, 'receiving'))
        incoming = self.store(rid) / 'incoming' / state['latest']
        self.assertEqual((incoming / 'notes.txt').read_text(), 'unrelated work beside the page')
        self.assertLess((incoming / '영상' / 'clip.mp4').stat().st_size, len(self.video))
        done = self.run_show(str(self.page), extra={'FAKE_SSH_TAR_LOG': str(log)})
        self.assertIn('Laptop: arrival confirmed (6 files', done.stdout)
        self.assertIn('Laptop: 1 of 6 files sent; the rest were already there and verified', done.stdout)
        self.assertEqual([len(sent) for sent in self.payloads(log)], [6, 1])
        self.assertEqual(self.payloads(log)[1], ['영상/clip.mp4'])
        self.assertEqual((link / '영상' / 'clip.mp4').read_bytes(), self.video)
        self.assertFalse((self.store(rid) / 'incoming').exists())

    def test_the_same_version_again_sends_nothing_and_makes_nothing_new(self):
        self.laptop_config()
        log = self.tar_log()
        first = self.show_json(str(self.page), '--name', 'analysis', extra={'FAKE_SSH_TAR_LOG': str(log)})['bundle']
        version, before = first['laptop']['version'], self.delivery(first['id'])
        done = self.run_show(str(self.page), extra={'FAKE_SSH_TAR_LOG': str(log)})
        self.assertIn('Laptop: arrival confirmed (6 files', done.stdout)
        self.assertIn('Laptop: 0 of 6 files sent', done.stdout)
        self.assertEqual([len(sent) for sent in self.payloads(log)], [6, 0])
        store = self.store(first['id'])
        self.assertEqual(sorted(p.name for p in (store / 'v').iterdir()), [version])
        self.assertEqual(sorted(p.name for p in (store / 'manifests').iterdir()), [version + '.json'])
        self.assertFalse((store / 'incoming').exists())
        self.assertEqual(sorted(p.name for p in (self.laptop_home / 'agent_delivery').iterdir()),
                         ['.hearting-delivery', 'analysis', 'index.html'])
        after = self.delivery(first['id'])
        self.assertEqual((after['current'], after['previous']), (version, None))
        self.assertEqual(after['versions'][version]['created_at'], before['versions'][version]['created_at'])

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
        self.assertEqual((old / '분석 결과.html').read_text(encoding='utf-8'), 'earlier copy')
        done = self.run_show(str(self.page))
        self.assertIn('Laptop: arrival confirmed', done.stdout)
        self.assertTrue(old.is_symlink())
        self.assertEqual((old / '분석 결과.html').read_text(encoding='utf-8'), self.entry_text)
        state = self.delivery(rid)
        self.assertRegex(state['previous'], r'^legacy-[0-9a-f]{8}$')
        kept = self.store(rid) / 'v' / state['previous']
        self.assertEqual((kept / '분석 결과.html').read_text(encoding='utf-8'), 'earlier copy')
        self.assertFalse(theirs.is_symlink())
        self.assertEqual(sorted(p.name for p in theirs.iterdir()), ['.hearting-show', 'index.html'])

    def test_the_list_links_only_a_checked_copy(self):
        laptop = {'ssh_host': 'localhost', 'dir': '~/agent_delivery'}
        bundle = {'id': 'abcdef12', 'name': 'analysis', 'source': str(self.page), 'entry': '분석 결과.html', 'page': None,
                  'updated': time.time(), 'files': 6, 'bytes': 4436}
        _, _, files = D.check_bundle(self.page, bundle['entry'])
        listed = self.laptop_home / 'agent_delivery' / 'index.html'

        def deliver(mode=None):
            with mock.patch.dict(os.environ, {**self.env, **({'FAKE_SSH_MODE': mode} if mode else {})}):
                t = D._translator()

                def index(folders, base, outcome):      # scratch=(): this /tmp fixture is listed like real work
                    return D.index_page.build({'tok': {**bundle, **outcome}}, folders, base=base, now=time.time(),
                                              t=t, scratch=())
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
        self.assertEqual(result['state'], 'arrived')
        self.assertIn('On laptop ✓', row)
        self.assertIn('href="analysis/', row)
        (self.page / 'notes.txt').write_text('changed', encoding='utf-8')
        result, row = deliver('flip')                       # a newer copy failed: the checked one still opens
        self.assertEqual((result['state'], result['current']['version']), ('mismatch', result['current']['version']))
        self.assertNotEqual(result['current']['version'], result['version'])
        self.assertIn('Last verified copy', row)
        self.assertNotIn('On laptop ✓', row)
        self.assertIn('href="analysis/', row)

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


if __name__ == '__main__':
    unittest.main()
