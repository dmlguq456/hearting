#!/usr/bin/env python3
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
import hashlib
import json
import contextlib
import io
import http.client
import os
import re
import shutil
import socket
import signal
import subprocess
import select
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock
sys.path.insert(0, str(Path(__file__).resolve().parent))
import artifact_viewer as V
from artifact_markdown import safe_url


class ViewerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.root = self.base / 'root'; self.root.mkdir()
        self.outside = self.base / 'outside'; self.outside.write_bytes(b'EXTERNAL_SENTINEL')
        (self.root/'campaigns'/'camp'/'cycles'/'cycle'/'artifacts').mkdir(parents=True)
        self.folder = self.root/'campaigns'/'camp'/'cycles'/'cycle'/'artifacts'
        (self.folder/'sound.wav').write_bytes(b'0123456789')
        (self.folder/'a b%한글.png').write_bytes(b'PNG')
        (self.folder/'doc.md').write_text('# Hello\n\n![pic](a%20b%25%ED%95%9C%EA%B8%80.png)\n\n<audio controls src="sound.wav"></audio>', encoding='utf-8')
        (self.folder/'report.html').write_bytes(b'<img src="a%20b%25%ED%95%9C%EA%B8%80.png"><audio src="sound.wav"></audio>')
        for hidden in V.HIDDEN:
            for parent in (self.root, self.root/'campaigns', self.root/'campaigns'/'camp', self.folder):
                (parent/hidden).mkdir(); (parent/hidden/'secret').write_bytes(b'SECRET')
        (self.root/'_internal-report.md').write_text('visible')
        (self.root/'leaf').symlink_to(self.outside)
        (self.root/'inner').symlink_to(self.folder, target_is_directory=True)
        os.mkfifo(self.root/'fifo')
        self.server = V.ViewerServer(self.root, 0)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True); self.thread.start()

    def tearDown(self):
        self.server.shutdown(); self.thread.join(timeout=5); self.server.server_close()
        self.assertFalse(self.thread.is_alive())
        self.tmp.cleanup()

    def request(self, path, method='GET', headers=None):
        conn = http.client.HTTPConnection('127.0.0.1', self.port, timeout=2)
        conn.request(method, path, headers=headers or {})
        response = conn.getresponse(); body = response.read(); status = response.status; h = dict(response.getheaders()); conn.close()
        return status, h, body

    def wire(self, target, headers):
        with socket.create_connection(('127.0.0.1', self.port), timeout=2) as sock:
            sock.sendall(('GET '+target+' HTTP/1.1\r\n'+headers+'\r\n\r\n').encode('ascii'))
            data = b''
            while True:
                chunk = sock.recv(65536)
                if not chunk: break
                data += chunk
            return int(data.split(b' ', 2)[1]), data

    def test_host_corpus(self):
        self.assertEqual(self.server.server_address[0], '127.0.0.1')
        for host in (f'localhost:{self.port}', f'127.0.0.1:{self.port}'):
            self.assertEqual(self.wire('/', 'Host: '+host)[0], 200)
        for header in ('', 'Host: example.com', f'Host: localhost.evil:{self.port}', f'Host: user@localhost:{self.port}', 'Host: 127.1:8765', 'Host: localhost:1', f'Host: localhost:{self.port}\r\nHost: localhost:{self.port}', f'Host: evil\r\nX-Forwarded-Host: localhost:{self.port}'):
            self.assertEqual(self.wire('/', header)[0], 400, header)

    def test_path_attacks_hidden_and_special(self):
        host = f'Host: localhost:{self.port}'
        attacks = ['/../outside', '/%2e%2e/outside', '/%2fetc', '/%5cetc', '/foo//bar', '//evil/path', 'http://evil/path', '/%00', '/%ff', '/%zz', '/leaf', '/inner/doc.md', '/fifo']
        for target in attacks:
            status, data = self.wire(target, host)
            self.assertEqual(status, 404, target); self.assertNotIn(b'EXTERNAL_SENTINEL', data)
        for hidden in V.HIDDEN:
            for prefix in ('', '/campaigns', '/campaigns/camp', '/campaigns/camp/cycles/cycle/artifacts'):
                for method in ('GET', 'HEAD'):
                    for suffix in ('', '?raw=1'):
                        status, _, body = self.request(prefix+'/'+hidden+'/secret'+suffix, method, {'Range': 'bytes=0-2'})
                        self.assertEqual(status, 404); self.assertNotIn(b'SECRET', body)
        self.assertEqual(self.request('/_internal-report.md')[0], 200)
        listing = self.request('/')[2]
        self.assertNotIn(b'_scratch', listing); self.assertNotIn(b'>leaf<', listing)

    def test_media_range_and_head(self):
        path = '/campaigns/camp/cycles/cycle/artifacts/sound.wav'
        for value, expected, content_range in [('bytes=0-3', b'0123', 'bytes 0-3/10'), ('bytes=4-', b'456789', 'bytes 4-9/10'), ('bytes=-4', b'6789', 'bytes 6-9/10'), ('bytes=8-99', b'89', 'bytes 8-9/10')]:
            status, headers, body = self.request(path, headers={'Range': value})
            self.assertEqual((status, body, headers['Content-Range']), (206, expected, content_range))
            self.assertEqual(int(headers['Content-Length']), len(expected))
        for value in ('bytes=10-', 'bytes=2-1', 'bytes=-0', 'bytes=0-1,3-4', 'other=0-2', 'bytes=-'):
            status, h, body = self.request(path, headers={'Range': value})
            self.assertEqual((status, h['Content-Range'], body), (416, 'bytes */10', b''))
        status, h, body = self.request(path, 'HEAD', {'Range':'bytes=0-1'})
        self.assertEqual((status, h['Content-Length'], body), (200, '10', b''))
        self.assertEqual(self.request(path)[2], b'0123456789')

    def test_streaming_limit_and_empty_range(self):
        large = self.folder/'large.mp3'; large.write_bytes(b'x' * (V.CHUNK * 3 + 7))
        empty = self.folder/'empty.wav'; empty.write_bytes(b'')
        sizes = []
        original = V.os.read
        def tracked(fd, amount):
            sizes.append(amount)
            return original(fd, amount)
        with mock.patch.object(V.os, 'read', side_effect=tracked):
            status, _, body = self.request('/campaigns/camp/cycles/cycle/artifacts/large.mp3')
        self.assertEqual((status, len(body)), (200, V.CHUNK * 3 + 7))
        self.assertTrue(sizes); self.assertLessEqual(max(sizes), V.CHUNK)
        status, headers, _ = self.request('/campaigns/camp/cycles/cycle/artifacts/empty.wav', headers={'Range':'bytes=0-'})
        self.assertEqual((status, headers['Content-Range']), (416, 'bytes */0'))

    def test_documents_and_directories(self):
        prefix = '/campaigns/camp/cycles/cycle/artifacts/'
        status, h, body = self.request(prefix+'doc.md')
        self.assertEqual(status, 200); self.assertIn(b'<h1 id="hello">', body)
        self.assertIn(b'<audio controls src="sound.wav">', body)
        self.assertIn('sandbox', h['Content-Security-Policy'])
        self.assertEqual(self.request(prefix+'a%20b%25%ED%95%9C%EA%B8%80.png')[2], b'PNG')
        self.assertEqual(self.request(prefix+'doc.md?raw=1')[2], (self.folder/'doc.md').read_bytes())
        self.assertEqual(self.request(prefix+'report.html')[2], (self.folder/'report.html').read_bytes())
        self.assertEqual(self.request(prefix[:-1])[0], 301)
        self.assertEqual(self.request(prefix+'sound.wav', 'POST')[0], 405)
        (self.folder/'huge.md').write_bytes(b'x'*(V.MAX_MARKDOWN+1))
        result = self.request(prefix+'huge.md')[2]
        self.assertIn(b'?raw=1', result); self.assertLess(len(result), 1000)

    def test_static_document_sandbox_including_xhtml_and_xml(self):
        prefix = '/campaigns/camp/cycles/cycle/artifacts/'
        policy = 'sandbox allow-scripts allow-popups'
        for filename, expected_mime in (
            ('active.xhtml', 'application/xhtml+xml'),
            ('active.svg', 'image/svg+xml'),
            ('active.xml', 'application/xml'),
            ('active.html', 'text/html'),
            ('unknown.unlisted-hearting-test', 'application/octet-stream'),
        ):
            body = b'<document>unchanged bytes</document>'
            (self.folder/filename).write_bytes(body)
            for method in ('GET', 'HEAD'):
                with self.subTest(filename=filename, method=method):
                    status, headers, data = self.request(prefix+filename, method)
                    self.assertEqual(status, 200)
                    self.assertEqual(headers['Content-Type'], expected_mime)
                    self.assertEqual(headers['Content-Security-Policy'], policy)
                    self.assertEqual(headers['X-Content-Type-Options'], 'nosniff')
                    self.assertEqual(data, body if method == 'GET' else b'')
        status, headers, data = self.request(prefix+'active.xhtml', headers={'Range': 'bytes=0-7'})
        self.assertEqual((status, data), (206, b'<documen'))
        self.assertEqual(headers['Content-Security-Policy'], policy)

    def test_live_probe_and_read_only(self):
        def inventory():
            return sorted((str(p.relative_to(self.root)), p.lstat().st_mode, p.lstat().st_mtime_ns, hashlib.sha256(p.read_bytes()).hexdigest() if p.is_file() and not p.is_symlink() else '') for p in self.root.rglob('*'))
        before = inventory()
        self.assertTrue(V._probe(self.root, self.port)); self.assertFalse(V._probe(self.base, self.port))
        url = V.viewer_url(self.root, self.folder/'doc.md', self.port)
        self.assertIn('campaigns/camp', url)
        self.assertIsNone(V.viewer_url(self.root, self.outside, self.port))
        self.request('/'); self.request('/leaf'); self.request('/campaigns/')
        self.assertEqual(before, inventory())

    def test_legacy_cycle_and_directory_pages(self):
        status, _, body = self.request('/campaigns/camp/')
        self.assertEqual(status, 200)
        self.assertIn(b'href="cycles/cycle/"', body)
        self.assertNotIn(b'>cycles/', body)
        for i in range(205):
            (self.root / f'file-{i:03}').write_text('x')
        status, _, body = self.request('/?offset=200')
        self.assertEqual(status, 200); self.assertIn(b'offset=0', body)
        self.assertNotIn(b'file-000', body)
        self.assertEqual(self.request('/campaigns/camp/cycles/cycle/artifacts/report.html', 'HEAD')[2], b'')

    def test_ancestor_symlink_swap_and_unknown_method(self):
        parent = self.root/'race'; parent.mkdir(); (parent/'doc').write_bytes(b'safe')
        outside_dir = self.base/'external-dir'; outside_dir.mkdir(); (outside_dir/'doc').write_bytes(b'EXTERNAL_SENTINEL')
        original = V.os.open
        def swapped(path, flags, *args, **kwargs):
            if path == 'race':
                parent.rename(self.root/'race-old'); parent.symlink_to(outside_dir, target_is_directory=True)
            return original(path, flags, *args, **kwargs)
        with mock.patch.object(V.os, 'open', side_effect=swapped):
            status, _, body = self.request('/race/doc')
        self.assertEqual(status, 404); self.assertNotIn(b'EXTERNAL_SENTINEL', body)
        self.assertEqual(self.request('/', 'WHATEVER')[0], 405)

    def test_no_follow_swap(self):
        # Swap the leaf just before descriptor-relative open, after path parsing.
        original = V.os.open
        target = self.folder/'swap'
        target.write_bytes(b'safe')
        def swapped(path, flags, *args, **kwargs):
            if path == 'swap':
                target.unlink(); target.symlink_to(self.outside)
            return original(path, flags, *args, **kwargs)
        with mock.patch.object(V.os, 'open', side_effect=swapped):
            status, _, body = self.request('/campaigns/camp/cycles/cycle/artifacts/swap')
        self.assertEqual(status, 404); self.assertNotIn(b'EXTERNAL_SENTINEL', body)


    def test_helpers_are_the_shared_nofollow_ones(self):
        # The viewer opens through artifact_nofollow; only hidden-name policy is its own.
        with mock.patch.object(V.nofollow, 'open_relative', side_effect=FileNotFoundError) as shared:
            self.assertEqual(self.request('/campaigns')[0], 404)
        shared.assert_called()
        self.assertEqual(shared.call_args.args[2], V.HIDDEN)

    def test_completion_view_accepts_only_the_bound_verified_revision(self):
        import artifact_producer_store
        import artifact_lifecycle
        import artifact_manifest
        import artifact_manifest_copies
        import deliverables
        cycle, revision = 'cyc_' + 'a' * 32, 'mrev_' + 'b' * 32
        path = '/__hearting_completion__/' + cycle + '/' + revision
        document = {'manifest_revision_id': revision, 'cycle': {'cycle_id': cycle, 'state': 'completed'},
                    'artifact_revisions': [{'artifact_id': 'art_' + '1' * 32, 'artifact_revision_id': 'arev_' + '2' * 32}]}
        snapshot = artifact_lifecycle.manifest_snapshot_path(self.root, cycle, revision)
        snapshot.parent.mkdir(parents=True, exist_ok=True)
        snapshot.write_text(json.dumps(document))
        record = {'cycle_id': cycle, 'completion': {'revision_id': revision,
                  'manifest_digest': artifact_manifest.manifest_digest(document)}}
        with mock.patch.object(artifact_producer_store, 'read_cycle_record', return_value=record):
            status, _, body = self.request(path)
            self.assertEqual(status, 200)
            self.assertEqual(json.loads(body)['artifact_revisions'][0]['artifact_revision_id'], 'arev_' + '2' * 32)
            self.assertEqual(self.request(path, 'HEAD')[2], b'')
            self.assertEqual(self.request(path.replace(revision, 'mrev_' + 'c' * 32))[0], 404)
            snapshot.write_text('{}')
            self.assertEqual(self.request(path)[0], 404)
            snapshot.write_text(json.dumps(document))
            self.assertTrue(artifact_manifest_copies.pack(snapshot))
            status, _, packed_body = self.request(path)
            self.assertEqual((status, packed_body), (200, body))
            artifact_manifest_copies.packed_path(snapshot).write_bytes(b'bad gzip')
            self.assertEqual(self.request(path)[0], 404)
            self.assertEqual(self.request('/.runtime/secret')[0], 404)

    def test_completion_evidence_page_and_cli_never_link_unverified_snapshot(self):
        import artifact_entrance
        import artifact_lifecycle
        import artifact_manifest
        import artifact_producer_store
        import deliverables
        from types import SimpleNamespace
        cycle, revision = 'cyc_' + 'a' * 32, 'mrev_' + 'b' * 32
        document = {'manifest_revision_id': revision, 'cycle': {'cycle_id': cycle, 'state': 'completed'}}
        snapshot = artifact_lifecycle.manifest_snapshot_path(self.root, cycle, revision)
        snapshot.parent.mkdir(parents=True, exist_ok=True); snapshot.write_text(json.dumps(document))
        record = {'cycle_id': cycle, 'completion': {'revision_id': revision,
                  'manifest_digest': artifact_manifest.manifest_digest(document)}}
        link = '__hearting_completion__/' + cycle + '/' + revision
        work = {'completion_link': link, 'completion_revision_id': revision,
                'completion_file': str(snapshot.relative_to(self.root)), 'path': str(self.root),
                'version': {'kind': 'unknown'}, 'continuity': 'initial'}
        row = {'id': 'art_' + '1' * 32, 'name': 'Example', 'title': 'Example', 'state': 'current',
               'location_class': 'artifact-root', 'kind': 'design', 'version_short': None, 'works': [work],
               'path': str(self.root), 'unit': 'folder', 'version': {'kind': 'unknown'}, 'note': None}
        data = {'deliverables': {'deliverables': [row]}}
        def t(key, **values):
            return key + (' ' + ' '.join(str(v) for v in values.values()) if values else '')
        page = artifact_entrance.render_deliverables_html(data, t)
        self.assertNotIn('.runtime/artifact-producer', page)
        self.assertIn('deliverables.completion_viewer_hint', page)
        self.assertIn(revision, page)
        (self.root / 'deliverables.html').write_text(page)
        output = io.StringIO()
        with (mock.patch.object(artifact_producer_store, 'read_cycle_record', return_value=record),
              mock.patch.object(deliverables, '_match_results', return_value=[({}, row)]),
              mock.patch.object(deliverables, '_evidence_state', side_effect=lambda root, item: item),
              contextlib.redirect_stdout(output)):
            self.assertEqual(self.request('/deliverables.html')[0], 200)
            self.assertEqual(self.request('/' + link)[0], 200)
            self.assertEqual(deliverables._show_command(self.root, SimpleNamespace(query=['Example'], json=False), t), 0)
            self.assertIn('deliverables.completion_verified', output.getvalue())
            self.assertNotIn(str(snapshot), output.getvalue())
            snapshot.write_text('{"replacement": true}')
            output.seek(0); output.truncate(0)
            self.assertEqual(self.request('/' + link)[0], 404)
            self.assertEqual(deliverables._show_command(self.root, SimpleNamespace(query=['Example'], json=False), t), 0)
            self.assertIn('deliverables.completion_unavailable', output.getvalue())
            self.assertNotIn('.runtime/artifact-producer', (self.root / 'deliverables.html').read_text())

    def test_viewer_imports_no_producer_modules(self):
        code = ('import sys; sys.path.insert(0, sys.argv[1]); import artifact_viewer; '
                'bad = [m for m in ("artifact_entrance", "artifact_meta", "artifact_producer_store", '
                '"artifact_producer_manifest") if m in sys.modules]; '
                'print(",".join(bad)); sys.exit(1 if bad else 0)')
        done = subprocess.run([sys.executable, '-I', '-S', '-c', code, str(Path(V.__file__).resolve().parent)],
                              capture_output=True, text=True, timeout=30)
        self.assertEqual((done.returncode, done.stdout.strip(), done.stderr.strip()), (0, '', ''))

    def test_bind_failure_closes_root_fd_once_and_reports_busy(self):
        import errno
        busy = socket.socket(); busy.bind(('127.0.0.1', 0)); busy.listen(1)
        try:
            before = len(os.listdir('/proc/self/fd')) if os.path.isdir('/proc/self/fd') else None
            with self.assertRaises(OSError) as caught:
                V.ViewerServer(self.root, busy.getsockname()[1])
            self.assertEqual(caught.exception.errno, errno.EADDRINUSE)
            if before is not None:
                self.assertEqual(len(os.listdir('/proc/self/fd')), before)
        finally:
            busy.close()

    def test_cli_busy_port_names_the_selected_port_and_a_free_port_option(self):
        resolved = mock.Mock(returncode=0, stdout=str(self.base), stderr='')
        error = io.StringIO()
        with mock.patch.object(V.subprocess, 'run', return_value=resolved), contextlib.redirect_stderr(error):
            self.assertEqual(V.main(['--port', str(self.port)]), 2)
        self.assertIn(str(self.port), error.getvalue())
        self.assertIn('--port 0', error.getvalue())
        self.assertTrue(V._probe(self.root, self.port))


class MovedProjectLinkTests(unittest.TestCase):
    """A project copied or moved elsewhere: an old absolute link opens the file of the folder being viewed."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()

    def project(self, parent, folder='.agent_reports', repo='proj'):
        root = self.base / parent / repo / folder
        (root/'campaigns'/'camp').mkdir(parents=True)
        return root

    def serve(self, root):
        server = V.ViewerServer(root, 0)
        thread = threading.Thread(target=server.serve_forever, daemon=True); thread.start()
        def stop():
            server.shutdown(); thread.join(timeout=5); server.server_close()
        self.addCleanup(stop)
        return server.server_address[1]

    def get(self, port, path):
        conn = http.client.HTTPConnection('127.0.0.1', port, timeout=2)
        conn.request('GET', path)
        response = conn.getresponse(); body = response.read(); conn.close()
        return response.status, body.decode('utf-8', 'replace')

    def follow(self, port, document='/campaigns/camp/report.md'):
        """The addresses the rendered document links to, as a browser would ask for them."""
        status, page = self.get(port, document)
        self.assertEqual(status, 200)
        return re.findall(r'<a href="(/[^"#]*)', page)

    def test_copy_opens_its_own_document_and_keeps_the_report_bytes(self):
        original = self.project('here')
        target = original/'campaigns'/'camp'/'대상 문서.md'
        target.write_text('ORIGINAL BODY', encoding='utf-8')
        encoded = str(target).replace(' ', '%20')
        report = original/'campaigns'/'camp'/'report.md'
        report.write_text(f'[plain](<{target}>) [encoded]({encoded}?raw=1#part) <a href="{encoded}">html</a>',
                          encoding='utf-8')
        digest = hashlib.sha256(report.read_bytes()).hexdigest()
        copy = self.base/'elsewhere'/'code'/'proj'
        shutil.copytree(original.parent, copy)
        (copy/'.agent_reports'/'campaigns'/'camp'/'대상 문서.md').write_text('COPY BODY', encoding='utf-8')
        port = self.serve(copy/'.agent_reports')
        for original_present in (True, False):
            if not original_present:
                shutil.rmtree(original.parent)
            links = self.follow(port)
            self.assertEqual(len(links), 3, links)
            for link in links:
                status, body = self.get(port, link)
                self.assertEqual(status, 200, link)
                self.assertIn('COPY BODY', body)
                self.assertNotIn('ORIGINAL BODY', body)
        self.assertEqual(hashlib.sha256((copy/'.agent_reports'/'campaigns'/'camp'/'report.md').read_bytes()).hexdigest(), digest)

    def test_old_and_new_report_folder_names_open_each_other(self):
        for old, new in (('.claude_reports', '.agent_reports'), ('.agent_reports', '.claude_reports')):
            with self.subTest(old=old, new=new):
                root = self.project(f'now-{new}', folder=new)
                (root/'campaigns'/'camp'/'target.md').write_text('CURRENT', encoding='utf-8')
                (root/'campaigns'/'camp'/'report.md').write_text(
                    f'[old](/gone/away/proj/{old}/campaigns/camp/target.md)', encoding='utf-8')
                port = self.serve(root)
                links = self.follow(port)
                self.assertEqual(links, ['/campaigns/camp/target.md'])
                self.assertIn('CURRENT', self.get(port, links[0])[1])

    def test_what_stays_blocked(self):
        root = self.project('now')
        camp = root/'campaigns'/'camp'
        (camp/'target.md').write_text('CURRENT', encoding='utf-8')
        (self.base/'outside.md').write_text('OUTSIDE', encoding='utf-8')
        (camp/'leak.md').symlink_to(self.base/'outside.md')
        (camp/'inner').symlink_to(camp, target_is_directory=True)
        for hidden in V.HIDDEN:
            (root/hidden).mkdir(); (root/hidden/'secret.md').write_text('SECRET', encoding='utf-8')
        nested = camp/'proj'/'.agent_reports'; nested.mkdir(parents=True)
        (nested/'absent.md').write_text('NESTED', encoding='utf-8')
        old = '/gone/proj/.agent_reports'
        blocked = [
            '/gone/other/.agent_reports/campaigns/camp/target.md',      # another project
            '/gone/proj-copy/.agent_reports/campaigns/camp/target.md',  # a name that only starts alike
            '/gone/proj/reports/campaigns/camp/target.md',              # not an artifact folder
            f'{old}/campaigns/camp/absent.md',                          # not in this folder
            f'{old}/campaigns/camp',                                    # a folder, not a file
            f'{old}/../../../etc/passwd',
            f'{old}/%2e%2e/%2e%2e/outside.md',
            f'{old}/campaigns/camp/leak.md',
            f'{old}/campaigns/camp/inner/target.md',
            f'{old}/campaigns/camp/target.md%00',
            f'{old}/campaigns/camp/proj/.agent_reports/absent.md',      # the last place decides
        ] + [f'{old}/{hidden}/secret.md' for hidden in V.HIDDEN]
        for link in blocked:
            with self.subTest(link=link):
                self.assertIsNone(safe_url(link, root))
        self.assertEqual(safe_url('/x/proj/.claude_reports/y' + f'{old}/campaigns/camp/target.md', root),
                         '/campaigns/camp/target.md')

    def test_line_suffix_and_links_that_already_worked_are_unchanged(self):
        root = self.project('now')
        (root/'campaigns'/'camp'/'target.md').write_text('CURRENT', encoding='utf-8')
        old = '/gone/proj/.agent_reports'
        for tail in ('campaigns/camp/target.md', 'campaigns/camp/target.md:12', 'campaigns/camp/target.md:12?raw=1#L3'):
            with self.subTest(tail=tail):
                self.assertEqual(safe_url(f'{old}/{tail}', root), safe_url(f'{root}/{tail}', root))
        self.assertIsNone(safe_url(f'{old}/campaigns/camp/absent.md:12', root))
        # Inside the current folder nothing is looked up; relative and outside addresses are untouched.
        self.assertEqual(safe_url(f'{root}/campaigns/absent.md', root), '/campaigns/absent.md')
        self.assertEqual(safe_url('../absent.md', root), '../absent.md')
        self.assertEqual(safe_url('https://example.com/proj/.agent_reports/a.md', root),
                         'https://example.com/proj/.agent_reports/a.md')


class ProbeTests(unittest.TestCase):
    def test_default_port_is_preserved_without_opening_a_listener(self):
        resolved = mock.Mock(returncode=0, stdout='/tmp/private-viewer-root', stderr='')
        server = mock.Mock(server_address=('127.0.0.1', V.PORT))
        server.t.side_effect = lambda key, **kw: kw.get('url', key)
        server.serve_forever.side_effect = KeyboardInterrupt
        selected = []
        def viewer(root, port=V.PORT):
            selected.append((root, port))
            return server
        output = io.StringIO()
        with mock.patch.object(V.subprocess, 'run', return_value=resolved), \
                mock.patch.object(V, 'ViewerServer', side_effect=viewer), \
                mock.patch.object(V, 'own_computer', return_value=False), \
                contextlib.redirect_stdout(output):
            self.assertEqual(V.main([]), 0)
        self.assertEqual(selected, [('/tmp/private-viewer-root', 8765)])
        self.assertEqual(output.getvalue().splitlines(), ['http://127.0.0.1:8765/', 'show.link.server_note'])
        server.server_close.assert_called_once()

    def test_the_address_is_the_persons_link_only_on_their_own_computer(self):
        say = lambda key, **kw: key + ' ' + kw.get('url', '')
        server_lines = ['show.link.server u', 'show.link.server_note ']
        for platform, lines in (('darwin', ['show.link.own u']), ('win32', ['show.link.own u']), ('linux', server_lines)):
            with self.subTest(platform), mock.patch.object(V.sys, 'platform', platform):
                self.assertEqual(V.address_lines('u', say).split('\n'), lines)

    def test_invalid_ports_and_help_do_not_resolve_a_root_or_open_a_listener(self):
        with mock.patch.object(V.subprocess, 'run') as resolve, mock.patch.object(V, 'ViewerServer') as listen:
            for args in (['--port', '-1'], ['--port', '65536'], ['--port', 'invalid'],
                         ['--port', '1.5'], ['--port'], ['--host', '0.0.0.0']):
                with self.subTest(args=args), contextlib.redirect_stderr(io.StringIO()):
                    self.assertEqual(V.main(args), 2)
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                self.assertEqual(V.main(['--help']), 0)
            self.assertIn('--port', output.getvalue())
            resolve.assert_not_called()
            listen.assert_not_called()

    def test_root_refusal_and_arguments(self):
        for result, code in ((mock.Mock(returncode=7, stderr='refused', stdout=''), 7),
                             (mock.Mock(returncode=0, stderr='', stdout='  '), 2)):
            with mock.patch.object(V.subprocess, 'run', return_value=result), contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(V.main([]), code)
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(V.main(['--host']), 2)

    def test_invalid_response_and_timeout(self):
        for status, body in ((200, b'{'), (302, b'{}'), (200, b'{' + b' ' * 4096), (200, b'[]'),
                             (200, b'{"protocol":"other","root_key":"wrong"}')):
            response = mock.Mock(status=status); response.read.return_value = body
            connection = mock.Mock(); connection.getresponse.return_value = response
            with mock.patch.object(V.http.client, 'HTTPConnection', return_value=connection):
                self.assertFalse(V._probe('/tmp/root'))
                connection.close.assert_called_once()
        with mock.patch.object(V.http.client, 'HTTPConnection', side_effect=socket.timeout):
            self.assertFalse(V._probe('/tmp/root'))
        connection = mock.Mock(); connection.request.side_effect = socket.timeout
        with mock.patch.object(V.http.client, 'HTTPConnection', return_value=connection):
            self.assertFalse(V._probe('/tmp/root'))
            connection.close.assert_called_once()


class ViewerCLITests(unittest.TestCase):
    def test_foreground_same_root_and_other_root(self):
        # The CLI chooses a private ephemeral port; never probe the host's 8765.
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp); root = base/'root'; root.mkdir(); other = base/'other'; other.mkdir()
            env = dict(os.environ, AGENT_ARTIFACT_ROOT=str(root), HOME=tmp, PYTHONDONTWRITEBYTECODE='1', FLEET_NOW_LANG='en')
            # The server's wording, whatever computer runs this test.
            script = ('import sys; sys.path.insert(0, sys.argv.pop(1)); import artifact_viewer; sys.platform = "linux"; '
                      'sys.exit(artifact_viewer.main(sys.argv[1:]))')
            run = [sys.executable, '-B', '-c', script, str(Path(__file__).resolve().parent)]
            process = subprocess.Popen(run + ['--port', '0'], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env)
            try:
                ready, _, _ = select.select([process.stdout], [], [], 10)
                self.assertTrue(ready, 'viewer did not report readiness')
                match = re.search(r'server screen only \(not on the laptop\): http://127\.0\.0\.1:(\d+)/',
                                  process.stdout.readline())
                self.assertIsNotNone(match, 'viewer must print its actual loopback URL, named as server-screen only')
                self.assertIn('To hand them a page, file, or folder, run `hearting show <page|file|folder>`.',
                              process.stdout.readline())
                port = match.group(1)
                self.assertGreater(int(port), 0)
                duplicate = subprocess.run(run + ['--port', port], capture_output=True, text=True, env=env, timeout=10)
                self.assertEqual(duplicate.returncode, 0, duplicate.stderr)
                first, last = duplicate.stdout.splitlines()
                self.assertIn('server screen only (not on the laptop): http://127.0.0.1:' + port, first)
                self.assertTrue(last.startswith('Do not give that address to the person as a link'), last)
                other_env = dict(env, AGENT_ARTIFACT_ROOT=str(other))
                collision = subprocess.run(run + ['--port', port], capture_output=True, text=True, env=other_env, timeout=10)
                self.assertEqual(collision.returncode, 2); self.assertIn(port, collision.stderr)
                self.assertIn('--port 0', collision.stderr)
                self.assertIsNone(process.poll(), 'a collision must leave the original viewer running')
                invalid = subprocess.run(run + ['--host'], capture_output=True, text=True, env=env, timeout=10)
                self.assertEqual(invalid.returncode, 2)
            finally:
                process.send_signal(signal.SIGINT)
                try: process.communicate(timeout=10)
                except subprocess.TimeoutExpired:
                    process.kill(); process.communicate(); self.fail('viewer did not stop')
            self.assertEqual(process.returncode, 0)


if __name__ == '__main__': unittest.main()
