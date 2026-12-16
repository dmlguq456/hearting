#!/usr/bin/env python3
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
"""`hearting show` registering on Cairn (`cairn_register.py`), run as the real command.

Cairn's command is a small stand-in `node` that answers by the contract
`cairn.instant-registration/v1` (stored, duplicate, busy, error, usage,
rejected, no output, broken JSON, another ID, no answer). With
`HEARTING_REQUIRE_CAIRN_CLI=<cli.mjs>` the flow test runs against Cairn's real
command and the real `node` instead, in a temporary server root. `ssh` is a
stand-in that logs every call, first on the PATH.

`hearting show` does not register a source under /tmp, /var/tmp or /dev/shm
(a test), and the test's own temp folder is usually there. So the pages a test
registers live in a temporary folder under the checkout's `.agent_runtime/`
(ignored by git through its own `.gitignore`) and are removed at the end;
HOME, the XDG folders and the server root stay in the test's temp folder. A
source in a test place is checked as its own case.
"""
import hashlib
import json
import re
import shutil
import stat
import subprocess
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
import cairn_register as C  # noqa: E402
import page_delivery as D  # noqa: E402

REAL_CLI = os.environ.get('HEARTING_REQUIRE_CAIRN_CLI', '')
SOURCES = HERE.parent / '.agent_runtime'       # outside the test-source roots, ignored by git
# The real `hearting show`, with this test's limits: the call limit and the
# pause before trying `busy` again.
LAUNCH = r'''
import sys
sys.path.insert(0, sys.argv[1])
import cairn_register
cairn_register.CALL_SECONDS = float(sys.argv[2])
cairn_register.BUSY_PAUSES = (0.05, 0.05)
import page_delivery
sys.exit(page_delivery.main(sys.argv[3:]))
'''


def sources_folder(test: unittest.TestCase) -> Path:
    """A folder for the pages a test registers, removed with the test (and `.agent_runtime/` if this made it)."""
    made = not SOURCES.exists()
    SOURCES.mkdir(exist_ok=True)
    ignore = SOURCES / '.gitignore'
    if not ignore.exists():
        ignore.write_text('*\n')
    folder = Path(tempfile.mkdtemp(prefix='cairn-register-test-', dir=SOURCES))
    self_check = not any(str(folder).startswith(root) for root in C.SCRATCH)
    test.assertTrue(self_check, folder)

    def remove():
        shutil.rmtree(folder, ignore_errors=True)
        if made and {p.name for p in SOURCES.iterdir()} <= {'.gitignore'}:
            shutil.rmtree(SOURCES, ignore_errors=True)
    test.addCleanup(remove)
    return folder
# Answers by the contract. FAKE_CAIRN_MODES holds the modes still to come, one per
# call, separated by spaces; the last one stays. Every call is logged with the
# request as it was read and the sha256 of each file below `reading.root`.
FAKE_NODE = r'''#!/usr/bin/env python3
import hashlib, json, os, sys, time
args = sys.argv[1:]
path = os.environ['FAKE_CAIRN_MODES']
try:
    modes = open(path).read().split()
except FileNotFoundError:
    modes = []
mode = modes[0] if modes else 'stored'
if len(modes) > 1:
    open(path, 'w').write(' '.join(modes[1:]))
opts = dict(zip(args[2::2], args[3::2]))
request = opts.get('--request', '')
text = open(request, 'rb').read() if os.path.isfile(request) else b''
files, rid = {}, None
try:
    req = json.loads(text)
    rid = req['registration_id']
    reading = os.path.join(os.path.dirname(request), req['reading']['root'])
    for cur, _, names in os.walk(reading):
        for name in names:
            full = os.path.join(cur, name)
            files[os.path.relpath(full, reading)] = hashlib.sha256(open(full, 'rb').read()).hexdigest()
except Exception:
    pass
with open(os.environ['FAKE_CAIRN_LOG'], 'a') as log:
    log.write(json.dumps({'argv': args, 'mode': mode, 'request': text.decode('utf-8', 'replace'), 'files': files,
                          'synthetic_env': os.environ.get('CAIRN_WORK_HOME_ALLOW_SYNTHETIC')}) + '\n')
def reply(code, **body):
    print(json.dumps(body))
    sys.exit(code)
if mode == 'slow':          # stored, after a while
    time.sleep(1.5)
    mode = 'stored'
if mode == 'stored':
    root = opts['--root']
    db_path = os.path.join(root, 'db.json')
    db = json.load(open(db_path)) if os.path.exists(db_path) else {'next': 1, 'seen': {}}
    sha = hashlib.sha256(text).hexdigest()
    seen = db['seen'].get(rid)
    if seen and seen['sha'] != sha:
        reply(4, ok=False, status='rejected', registration_id=rid, reason='the same registration with other content')
    if seen:
        reply(0, ok=True, status='duplicate', registration_id=rid, sequence=seen['sequence'])
    db['seen'][rid] = {'sha': sha, 'sequence': db['next']}
    db['next'] += 1
    os.makedirs(root, exist_ok=True)
    json.dump(db, open(db_path, 'w'))
    reply(0, ok=True, status='stored', registration_id=rid, sequence=db['seen'][rid]['sequence'], extra='ignored')
if mode == 'busy':
    reply(75, ok=False, status='busy', registration_id=rid)
if mode == 'error':
    reply(1, ok=False, status='error', registration_id=rid, reason='store failed')
if mode == 'usage':
    reply(2, ok=False, status='usage', reason='--root needs an existing folder')
if mode == 'rejected':
    reply(4, ok=False, status='rejected', registration_id=rid, reason='reading.entry is not in reading.root')
if mode == 'silent':
    sys.exit(0)
if mode == 'broken':
    print('{"ok": true, "status": "sto')
    sys.exit(0)
if mode == 'other-id':
    reply(0, ok=True, status='stored', registration_id='hreg_someone_else', sequence=9)
if mode == 'zero':
    reply(0, ok=True, status='stored', registration_id=rid, sequence=0)
if mode == 'hang':
    time.sleep(30)
sys.exit(70)
'''
# Logs every call, then runs the command here with the laptop's HOME (a laptop copy works).
FAKE_SSH = r'''#!/usr/bin/env python3
import json, os, sys
with open(os.environ['FAKE_SSH_LOG'], 'a') as log:
    log.write(json.dumps(sys.argv[1:]) + '\n')
args, i = sys.argv[1:], 0
while i < len(args) and args[i].startswith('-'):
    i += 2 if args[i] in ('-o', '-p') else 1
os.environ['HOME'] = os.environ['FAKE_LAPTOP_HOME']
os.execvp('sh', ['sh', '-c', ' '.join(args[i + 1:])])
'''
PAGE = ('<!doctype html><meta charset="utf-8"><title>{title}</title><link rel="stylesheet" href="assets/doc.css">'
        '<h1>{title}</h1><img src="figures/그림 1.png"><p>{body}</p>')


class CairnRegisterTests(unittest.TestCase):
    real = False

    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix='cr-')
        self.addCleanup(tmp.cleanup)
        self.marker = 'cr-test-' + uuid.uuid4().hex[:12]
        self.addCleanup(fixture_processes.reap, self.marker)     # servers go before their folder
        self.base = Path(tmp.name)
        self.config = self.base / 'config'
        self.state = self.base / 'state'
        self.laptop_home = self.base / 'laptop'
        self.laptop_home.mkdir()
        self.bin = self.base / 'bin'
        self.bin.mkdir()
        (self.bin / 'ssh').write_text(FAKE_SSH)
        (self.bin / 'ssh').chmod(0o755)
        node = shutil.which('node') if self.real else None
        if not self.real:
            (self.bin / 'node').write_text(FAKE_NODE)
            (self.bin / 'node').chmod(0o755)
        self.ssh_log, self.node_log, self.modes = self.base / 'ssh.log', self.base / 'node.log', self.base / 'modes'
        self.server_root = self.base / 'cairn-server'
        self.server_root.mkdir()
        # Nothing of a real Cairn or sink setting reaches the command.
        env = {k: v for k, v in os.environ.items()
               if not k.startswith('CAIRN_') and k != 'AGENT_ARTIFACT_SINK_COMMAND'}
        path = os.pathsep.join([str(self.bin)] + ([str(Path(node).parent)] if node else [])
                               + [os.environ.get('PATH', '')])
        self.env = {**env, 'XDG_CONFIG_HOME': str(self.config), 'XDG_STATE_HOME': str(self.state),
                    'HOME': str(self.base / 'home'), 'FLEET_NOW_LANG': 'en', 'HS_TEST_MARKER': self.marker,
                    'PATH': path, 'FAKE_LAPTOP_HOME': str(self.laptop_home), 'FAKE_SSH_LOG': str(self.ssh_log),
                    'FAKE_CAIRN_LOG': str(self.node_log), 'FAKE_CAIRN_MODES': str(self.modes),
                    'CAIRN_WORK_HOME_ALLOW_SYNTHETIC': '1'}
        # No test may reach a real ssh, or a real Cairn unless asked for.
        self.assertEqual(shutil.which('ssh', path=path), str(self.bin / 'ssh'))
        self.assertEqual(shutil.which('node', path=path), node or str(self.bin / 'node'))
        self.cli = REAL_CLI if self.real else str(self.base / 'cairn' / 'lib' / 'instant' / 'cli.mjs')
        self.work = sources_folder(self)
        self.reports = self.make_root(self.work / 'proj')
        self.page_dir = self.make_page(self.reports / 'campaigns' / '2026-12-16_2026-12-16-patent' / '2026-12-16_draft'
                                       / 'artifacts' / 'spec', '실용신안 명세서 v1', 'first')

    # -- fixtures -------------------------------------------------------
    def make_root(self, project: Path) -> Path:
        reports = project / '.agent_reports'
        (reports / '.runtime' / 'artifact-admission' / 'v1').mkdir(parents=True)
        self.repo_id, self.root_id = 'repo_' + 'a' * 32, 'root_' + 'b' * 32
        (reports / '.runtime' / 'artifact-admission' / 'v1' / 'root-identity.json').write_text(json.dumps({
            'schema_version': 1, 'artifact_root_id': self.root_id, 'repository_id': self.repo_id,
            'issued_at': '2026-12-16T00:00:00Z', 'producer_contract_version': '1'}))
        campaign = reports / 'campaigns' / '2026-12-16_2026-12-16-patent'
        (campaign / '2026-12-16_draft').mkdir(parents=True)
        self.campaign_id = 'camp_' + 'c' * 32
        (campaign / 'meta.json').write_text(json.dumps({'campaign': {'title': '실용신안 등록 준비'}}, ensure_ascii=False))
        (campaign / '2026-12-16_draft' / '.cycle.json').write_text(json.dumps(
            {'campaign_id': self.campaign_id, 'cycle_id': 'cyc_' + 'd' * 32}))
        return reports

    def make_page(self, folder: Path, title: str, body: str) -> Path:
        (folder / 'assets').mkdir(parents=True, exist_ok=True)
        (folder / 'figures').mkdir(exist_ok=True)
        (folder / 'assets' / 'doc.css').write_text('h1 { color: #123 } body { background: url("../figures/bg.png") }')
        (folder / 'figures' / '그림 1.png').write_bytes(b'\x89PNG-figure-' + body.encode())
        (folder / 'figures' / 'bg.png').write_bytes(b'\x89PNG-bg')
        (folder / 'index.html').write_text(PAGE.format(title=title, body=body), encoding='utf-8')
        (folder / '.private-notes').write_text('never sent')
        (folder / 'journal.jsonl').write_text('{"private": "a journal beside the page"}\n')
        return folder

    def set_show(self, **values):
        (self.config / 'hearting').mkdir(parents=True, exist_ok=True)
        (self.config / 'hearting' / 'show.json').write_text(json.dumps({'schema_version': 1, **values}))

    def set_cairn(self, text=None, **values):
        (self.config / 'hearting').mkdir(parents=True, exist_ok=True)
        if text is None:
            text = json.dumps({'schema_version': 1, 'cli_path': self.cli, 'server_root': str(self.server_root),
                               'synthetic': True, **values})
        (self.config / 'hearting' / 'cairn-register.json').write_text(text)

    def set_modes(self, modes: str):
        self.modes.write_text(modes)

    def run_show(self, *args, limit=8.0, extra=None):
        return subprocess.run([sys.executable, '-c', LAUNCH, str(HERE), str(limit), *args],
                              cwd=self.base, capture_output=True, text=True, env={**self.env, **(extra or {})},
                              timeout=180)

    def show_page(self, page=None, *args, **kw):
        done = self.run_show(str((page or self.page_dir) / 'index.html'), *args, **kw)
        self.assertIn(done.returncode, (0, 1), done.stdout + done.stderr)
        return done

    def calls(self) -> list[dict]:
        if not self.node_log.exists():
            return []
        return [json.loads(line) for line in self.node_log.read_text().splitlines()]

    def ssh_calls(self) -> list:
        return self.ssh_log.read_text().splitlines() if self.ssh_log.exists() else []

    def show_state(self) -> Path:
        return self.state / 'hearting' / 'show'

    def ledger(self) -> dict:
        return json.loads((self.show_state() / 'cairn' / 'ledger.json').read_text())

    def events(self, server_root=None) -> dict:
        """The ledger's registrations for one server root (the one set up by default)."""
        return self.ledger()['roots'][C.root_key(str(server_root or self.server_root))]['events']

    def pending_folder(self, rid: str, server_root=None) -> Path:
        return self.show_state() / 'cairn' / 'pending' / C.root_key(str(server_root or self.server_root)) / rid

    def bundles(self) -> dict:
        return json.loads((self.show_state() / 'bundles.json').read_text())['bundles']

    def record(self, page=None) -> dict:
        source = str((page or self.page_dir).resolve())
        return next(b for b in self.bundles().values() if b['source'] == source)

    def pending(self, server_root=None) -> list[str]:
        """The registrations waiting (or kept to fix) for one server root."""
        folder = self.pending_folder('', server_root)
        return sorted(p.name for p in folder.iterdir() if not p.name.startswith('.')) if folder.is_dir() else []


class SettingAndAnswerTests(unittest.TestCase):
    """The setting, the IDs and each answer, without starting anything."""

    def test_the_setting_is_absent_invalid_or_valid_and_never_guessed(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / 'cairn-register.json'
            self.assertEqual(C.load(path)['state'], 'absent')
            cases = {
                '{': 'json', '[]': 'schema', '{"cli_path": "/c.mjs", "server_root": "/s"}': 'schema',
                '{"schema_version": true, "cli_path": "/c.mjs", "server_root": "/s"}': 'schema',
                '{"schema_version": 1, "server_root": "/s"}': 'missing',
                '{"schema_version": 1, "cli_path": "/c.mjs"}': 'missing',
                '{"schema_version": 1, "cli_path": "c.mjs", "server_root": "/s"}': 'relative',
                '{"schema_version": 1, "cli_path": "/c.mjs", "server_root": "srv"}': 'relative',
                '{"schema_version": 1, "cli_path": "/c.mjs", "server_root": "/s", "synthetic": "yes"}': 'synthetic',
            }
            for text, problem in cases.items():
                path.write_text(text)
                self.assertEqual((C.load(path)['state'], C.load(path)['problem']), ('invalid', problem), text)
            path.unlink()
            path.symlink_to(Path(td) / 'elsewhere.json')
            self.assertEqual(C.load(path)['problem'], 'not-file')
            path.unlink()
            path.write_text('{"schema_version": 1, "cli_path": "/c.mjs", "server_root": "/s"}')
            setting = C.load(path)
            self.assertEqual((setting['state'], setting['cli_path'], setting['server_root'], setting['synthetic']),
                             ('valid', '/c.mjs', '/s', False))
            # Where it is read: the same rule as show.json.
            for xdg, want in (('', Path(td) / 'home' / '.config'), ('relative/x', Path(td) / 'home' / '.config'),
                              (td, Path(td))):
                with mock.patch.dict(os.environ, {'XDG_CONFIG_HOME': xdg, 'HOME': str(Path(td) / 'home')}):
                    self.assertEqual(C.config_path(), want / 'hearting' / 'cairn-register.json')
                    self.assertEqual(C.config_path().parent, D.config_path().parent)

    def test_config_status_reads_it_like_show_json(self):
        with tempfile.TemporaryDirectory() as td, mock.patch.dict(os.environ, {'XDG_CONFIG_HOME': td}):
            self.assertEqual(C.validate_user_config()['status'], 'absent')
            self.assertTrue(C.validate_user_config()['ok'])
            (Path(td) / 'hearting').mkdir()
            (Path(td) / 'hearting' / 'cairn-register.json').write_text('{"schema_version": 1, "cli_path": "/c.mjs"}')
            row = C.validate_user_config()
            self.assertEqual((row['status'], row['ok']), ('invalid', False))
            self.assertIn('"server_root" is missing', row['detail'])
            (Path(td) / 'hearting' / 'cairn-register.json').write_text(
                '{"schema_version": 1, "cli_path": "/c.mjs", "server_root": "/srv/cairn"}')
            row = C.validate_user_config()
            self.assertEqual((row['status'], row['ok']), ('valid', True))
            self.assertIn('/srv/cairn', row['detail'])

    def test_each_answer_means_what_the_contract_says(self):
        rid = 'hreg_' + '1' * 32

        def line(**body):
            return (json.dumps(body) + '\n').encode()

        cases = [
            ((0, line(ok=True, status='stored', registration_id=rid, sequence=3)), ('accepted', None)),
            ((0, line(ok=True, status='duplicate', registration_id=rid, sequence=1, more=1)), ('accepted', None)),
            ((0, b'cairn: note\n' + line(ok=True, status='stored', registration_id=rid, sequence=2)), ('accepted', None)),
            ((0, line(ok=False, status='stored', registration_id=rid, sequence=3)), ('pending', 'unreadable')),
            ((0, line(ok=True, status='queued', registration_id=rid, sequence=3)), ('pending', 'unreadable')),
            ((0, line(ok=True, status='stored', registration_id=rid, sequence=0)), ('pending', 'unreadable')),
            ((0, line(ok=True, status='stored', registration_id=rid, sequence=True)), ('pending', 'unreadable')),
            ((0, line(ok=True, status='stored', registration_id=rid, sequence='4')), ('pending', 'unreadable')),
            ((0, line(ok=True, status='stored', registration_id=rid)), ('pending', 'unreadable')),
            ((0, line(ok=True, status='stored', registration_id='hreg_x', sequence=3)), ('pending', 'mismatch')),
            ((0, b''), ('pending', 'unreadable')),
            ((0, b'{"ok": tr'), ('pending', 'unreadable')),
            ((0, b'\xff\xfe'), ('pending', 'unreadable')),
            ((75, line(ok=False, status='busy')), ('pending', 'busy')),
            ((1, line(ok=False, status='error')), ('pending', 'error')),
            ((3, b''), ('pending', 'error')),
            ((-9, b''), ('pending', 'error')),
            ((2, line(ok=False, status='usage', reason='--root is required')), ('fix', 'usage')),
            ((4, line(ok=False, status='rejected', reason='entry missing')), ('fix', 'rejected')),
            ((4, b''), ('fix', 'rejected')),
        ]
        for (code, out), (state, reason) in cases:
            got = C.judge(code, out, rid)
            self.assertEqual((got['state'], got.get('reason')), (state, reason), (code, out))
        self.assertEqual(C.judge(4, line(ok=False, status='rejected', reason='entry\nmissing'), rid)['detail'],
                         'entry missing')
        self.assertEqual(C.judge(0, line(ok=True, status='duplicate', registration_id=rid, sequence=7), rid)['sequence'], 7)

    def test_an_outcome_never_replaces_a_newer_hand_overs_record(self):
        with tempfile.TemporaryDirectory() as td:
            state = Path(td)
            D._save_registry(state, {'tok': {'updated': 20.0, 'cairn': {'registration_id': 'hreg_new', 'state': 'pending'}}})
            # This hand-over (at 10) ended after the page was handed over again (at 20): the newer record stands.
            D._settle_cairn(state, [], {'token': 'tok', 'registration_id': 'hreg_old', 'state': 'accepted'}, 10.0)
            self.assertEqual(D._registry(state)['tok']['cairn']['registration_id'], 'hreg_new')
            # An earlier one tried again is kept only over the same registration.
            D._settle_cairn(state, [{'token': 'tok', 'registration_id': 'hreg_old', 'state': 'accepted'}])
            self.assertEqual(D._registry(state)['tok']['cairn']['registration_id'], 'hreg_new')
            D._settle_cairn(state, [{'token': 'tok', 'registration_id': 'hreg_new', 'state': 'accepted', 'sequence': 4}])
            self.assertEqual(D._registry(state)['tok']['cairn'], {'registration_id': 'hreg_new', 'state': 'accepted',
                                                                  'sequence': 4})
            D._settle_cairn(state, [], {'token': 'tok', 'registration_id': 'hreg_next', 'state': 'pending'}, 20.0)
            self.assertEqual(D._registry(state)['tok']['cairn']['registration_id'], 'hreg_next')

    def test_ids_are_stable_follow_cairns_rule_and_carry_no_path(self):
        project, work, art, other = 'repo_' + 'a' * 32, 'work_' + '1' * 32, 'show_' + 'e' * 32, 'art_' + 'f' * 32
        review, select = C.attention_id(project, work, art, 'review'), C.attention_id(project, work, art, 'select')
        self.assertEqual(review, C.attention_id(project, work, art, 'review'))
        self.assertNotEqual(review, select)
        self.assertNotEqual(review, C.attention_id(project, work, other, 'review'))
        rid = C.registration_id(art, '05c7d8d0950d6024', review)
        self.assertEqual(rid, C.registration_id(art, '05c7d8d0950d6024', review))
        for changed in (C.registration_id(other, '05c7d8d0950d6024', review),
                        C.registration_id(art, '05c7d8d0950d6025', review),
                        C.registration_id(art, '05c7d8d0950d6024', select)):
            self.assertNotEqual(rid, changed)
        for value in (rid, review, C.root_key('/srv/cairn')):
            self.assertRegex(value, C.ID_RE)
        self.assertNotEqual(C.root_key('/srv/cairn'), C.root_key('/srv/cairn-2'))
        self.assertEqual(C.root_key('/srv/cairn'), C.root_key('/srv/cairn/'))

    def test_two_works_seeing_one_artifact_keep_two_requests_and_a_new_version_keeps_each(self):
        """[b6]'s case: two works reviewing the same artifact must not fold into one request in Cairn."""
        with mock.patch.dict(os.environ, {'FLEET_NOW_LANG': 'en'}):
            t = D._translator()
        art = 'show_' + 'e' * 32
        a = C.placement({'project': 'proj', 'campaign_key': '2026-12-16-patent', 'campaign_title': '특허'},
                        {'repository_id': 'repo_' + 'a' * 32, 'campaign_id': 'camp_' + '1' * 32}, t)
        b = C.placement({'project': 'proj', 'campaign_key': '2026-12-17-review', 'campaign_title': '검토'},
                        {'repository_id': 'repo_' + 'a' * 32, 'campaign_id': 'camp_' + '2' * 32}, t)
        first, second = (C.attention_id(p['id'], w['id'], art, 'review') for p, w in (a, b))
        self.assertNotEqual(first, second)
        self.assertNotEqual(C.registration_id(art, 'v1v1v1v1v1v1v1v1', first),
                            C.registration_id(art, 'v1v1v1v1v1v1v1v1', second))
        # A new version of the same request: the attention stays, the registration is new.
        again = C.attention_id(a[0]['id'], a[1]['id'], art, 'review')
        self.assertEqual(again, first)
        self.assertNotEqual(C.registration_id(art, 'v2v2v2v2v2v2v2v2', again),
                            C.registration_id(art, 'v1v1v1v1v1v1v1v1', first))

    def test_works_are_provisional_and_apart_for_each_project(self):
        """Hearting names no work: the campaign or the project's unsorted work, both marked provisional."""
        for lang, unsorted, campaign in (('en', 'Unsorted (provisional)', '특허 (provisional, by campaign)'),
                                         ('ko', '분류 전 (임시)', '특허 (캠페인 기준 임시 분류)')):
            with mock.patch.dict(os.environ, {'FLEET_NOW_LANG': lang}):
                t = D._translator()
            p, q = C.placement({'project': 'p'}, {}, t), C.placement({'project': 'q'}, {}, t)
            self.assertEqual((p[1]['title'], q[1]['title']), (unsorted, unsorted))
            self.assertNotEqual(p[1]['id'], q[1]['id'])
            self.assertEqual(p, C.placement({'project': 'p'}, {}, t))      # one unsorted work per project
            # The same campaign name in two repositories stays two works.
            here = C.placement({'project': 'p', 'campaign_key': 'k', 'campaign_title': '특허'}, {'repository_id': 'repo_' + 'a' * 32}, t)
            there = C.placement({'project': 'p', 'campaign_key': 'k', 'campaign_title': '특허'}, {'repository_id': 'repo_' + 'b' * 32}, t)
            self.assertEqual(here[1]['title'], campaign)
            self.assertNotEqual(here[1]['id'], there[1]['id'])
            self.assertNotEqual(here[1]['id'], C.placement({'project': 'p', 'campaign_key': 'k'},
                                                           {'repository_id': 'repo_' + 'a' * 32, 'campaign_id': 'camp_' + '3' * 32}, t)[1]['id'])
            outside = C.placement({'project': None}, {}, t)
            for value in (*here, *there, *p, *outside):
                self.assertRegex(value['id'], C.ID_RE)
                self.assertNotIn('/', value['id'])
                self.assertLessEqual(len(value['title']), 200)


class FlowTests(CairnRegisterTests):
    """Register, receive, hand again, a new version; against the stand-in or Cairn's real command."""

    def test_register_receive_hand_again_and_a_new_version(self):
        self.set_show(laptop={'ssh_host': 'laptop', 'dir': '~/agent_delivery'})     # never used once Cairn is set up
        self.set_cairn()
        first = self.show_page()
        out = first.stdout
        manifest = D.content_manifest(self.page_dir.resolve(), {
            'index.html': 0, 'assets/doc.css': 0, 'figures/그림 1.png': 0, 'figures/bg.png': 0})
        self.assertIn('Received by the Cairn server — 실용신안 명세서 v1 · v1 (sequence ', out)
        self.assertNotIn('Laptop', out)
        self.assertNotIn('Link (laptop file)', out)
        self.assertEqual(self.ssh_calls(), [])
        self.assertEqual(self.pending(), [])        # the fixed copy has done its work
        record = self.record()
        cairn = record['cairn']
        self.assertEqual((cairn['state'], cairn['version_id'], cairn['label']), ('accepted', manifest['version_id'], 'v1'))
        self.assertIsInstance(cairn['sequence'], int)
        self.assertRegex(cairn['accepted_at'], r'^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$')
        self.assertNotIn('laptop', record)
        event = self.events()[cairn['registration_id']]
        self.assertEqual((event['state'], event['sequence'], event['tries']), ('accepted', cairn['sequence'], 1))
        if not self.real:
            calls = self.calls()
            self.assertEqual(len(calls), 1)
            request_path = str(self.pending_folder(cairn['registration_id']) / C.REQUEST)
            self.assertEqual(calls[0]['argv'], [self.cli, 'register', '--root', str(self.server_root),
                                                '--request', request_path])
            self.assertEqual(calls[0]['synthetic_env'], '1')      # the caller's environment, as it is
            request = json.loads(calls[0]['request'])
            self.assertEqual(list(request), ['schema', 'registration_id', 'synthetic', 'project', 'work', 'artifact',
                                             'revision', 'attention', 'reading'])
            self.assertEqual(request['schema'], 'cairn.instant-registration/v1')
            self.assertEqual(request['registration_id'], cairn['registration_id'])
            self.assertIs(request['synthetic'], True)
            self.assertEqual(request['project'], {'id': self.repo_id, 'title': 'proj'})
            work_id = 'work_' + hashlib.sha256(f'{self.repo_id}\ncampaign\n{self.campaign_id}'.encode()).hexdigest()[:32]
            self.assertEqual(request['work'], {'id': work_id, 'title': '실용신안 등록 준비 (provisional, by campaign)'})
            artifact_id = D.artifact_ref(str(self.page_dir.resolve()), 'index.html')['artifact_id']
            self.assertEqual(request['artifact'], {'id': artifact_id, 'title': '실용신안 명세서 v1', 'kind': 'document'})
            self.assertEqual(request['revision']['id'], manifest['version_id'])
            self.assertEqual(request['revision']['label'], 'v1')
            self.assertRegex(request['revision']['created_at'], r'^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$')
            self.assertEqual(request['attention']['kind'], 'new_result')
            self.assertEqual(request['attention']['id'], C.attention_id(self.repo_id, work_id, artifact_id, 'new_result'))
            self.assertEqual(request['attention']['reason'], 'A new result is ready; please take a look.')
            self.assertEqual(request['reading'], {'root': 'reading', 'entry': 'index.html', 'include': [
                'assets/doc.css', 'figures/bg.png', 'figures/그림 1.png']})
            self.assertEqual(request['registration_id'], C.registration_id(
                artifact_id, manifest['version_id'], request['attention']['id']))
            self.assertEqual(calls[0]['files'], {row['path']: row['sha256'] for row in manifest['files']})

        # The same version handed again: received before, nothing is called.
        again = self.show_page()
        self.assertIn('Already received by the Cairn server — 실용신안 명세서 v1 · v1 (sequence '
                      f"{cairn['sequence']})", again.stdout)
        self.assertEqual(self.events()[cairn['registration_id']]['tries'], 1)
        if not self.real:
            self.assertEqual(len(self.calls()), 1)

        # New content: a new version under the same artifact and attention, labelled v2.
        self.make_page(self.page_dir, '실용신안 명세서 v2', 'second')
        second = self.show_page()
        self.assertIn('Received by the Cairn server — 실용신안 명세서 v2 · v2 (sequence ', second.stdout)
        cairn2 = self.record()['cairn']
        self.assertNotEqual(cairn2['version_id'], cairn['version_id'])
        self.assertNotEqual(cairn2['registration_id'], cairn['registration_id'])
        self.assertGreater(cairn2['sequence'], cairn['sequence'])
        if not self.real:
            request2 = json.loads(self.calls()[-1]['request'])
            self.assertEqual(request2['attention']['id'], request['attention']['id'])
            self.assertEqual(request2['artifact']['id'], request['artifact']['id'])
            self.assertEqual((request2['revision']['label'], len(self.calls())), ('v2', 2))
        status = self.run_show('--status')
        self.assertIn('Received by the Cairn server — 실용신안 명세서 v2 · v2', status.stdout)
        self.assertNotIn('Link (laptop file)', status.stdout + second.stdout)
        self.assertEqual(self.ssh_calls(), [])


@unittest.skipUnless(REAL_CLI, "set HEARTING_REQUIRE_CAIRN_CLI=<Cairn's lib/instant/cli.mjs> to run against it")
class RealCliFlowTests(FlowTests):
    real = True


class WaitingTests(CairnRegisterTests):
    """Every failure waits or is kept to fix; the next command tries what waits with the same request."""

    def test_each_failure_waits_or_is_kept_and_the_next_command_receives_the_same_request(self):
        self.set_show(laptop={'ssh_host': 'laptop', 'dir': '~/agent_delivery'})
        self.set_cairn()
        # Refusals first: a later hand-over tries what still waits with the answer of its own turn.
        cases = [('usage', 'fix', '--root needs an existing folder', 1),
                 ('rejected', 'fix', 'reading.entry is not in reading.root', 1),
                 ('hang', 'pending', 'no answer in time', 1),
                 ('busy', 'pending', 'the Cairn server is busy', 3),
                 ('error', 'pending', 'the registration command failed', 1),
                 ('silent', 'pending', 'the answer could not be read', 1),
                 ('broken', 'pending', 'the answer could not be read', 1),
                 ('other-id', 'pending', 'the answer named another registration', 1),
                 ('zero', 'pending', 'the answer could not be read', 1)]
        pages, first_request = {}, {}
        for mode, state, words, tries in cases:
            page = self.make_page(self.reports / 'research' / f'page-{mode}', f'Page {mode}', mode)
            self.set_modes(mode)
            before = len(self.calls())
            done = self.show_page(page, limit=2.5 if mode == 'hang' else 8.0)
            record = self.record(page)['cairn']
            self.assertEqual(record['state'], state, (mode, done.stdout))
            mine = [c for c in self.calls()[before:] if json.loads(c['request'])['registration_id']
                    == record['registration_id']]
            self.assertEqual(len(mine), tries, mode)
            first_request[record['registration_id']] = (mine[0]['request'], mine[0]['files'])
            if state == 'pending':
                self.assertIn(f'Cairn registration waiting — {words}. Tried again at the next `hearting show`', done.stdout)
            else:
                self.assertIn(f'Cairn registration refused — {words}', done.stdout)
            self.assertIn(record['registration_id'], self.pending())    # the data is kept either way
            pages[mode] = (page, record['registration_id'])
        # `--status` tries each waiting one once more, with the request as it was first sent; the refused ones never.
        self.set_modes('stored')
        before = len(self.calls())
        status = self.run_show('--status')
        retried = self.calls()[before:]
        waiting = [rid for mode, (_, rid) in pages.items() if mode not in ('usage', 'rejected')]
        self.assertEqual(sorted(json.loads(c['request'])['registration_id'] for c in retried), sorted(waiting))
        for call in retried:
            rid = json.loads(call['request'])['registration_id']
            self.assertEqual((call['request'], call['files']), first_request[rid])
        for mode, (page, rid) in pages.items():
            record = self.record(page)['cairn']
            if mode in ('usage', 'rejected'):
                self.assertEqual(record['state'], 'fix')
                self.assertIn(rid, self.pending())
            else:
                self.assertEqual(record['state'], 'accepted', mode)
                self.assertNotIn(rid, self.pending())
                self.assertIn(f'Received by the Cairn server — Page {mode} · v1', status.stdout)
        self.assertIn('Cairn registration refused — --root needs an existing folder', status.stdout)
        again = len(self.calls())
        self.run_show('--status')
        self.assertEqual(len(self.calls()), again)       # nothing waits; the refused ones are not repeated
        self.assertEqual(self.ssh_calls(), [])

    def test_busy_is_tried_twice_more_within_the_same_command(self):
        self.set_cairn()
        self.set_modes('busy busy stored')
        done = self.show_page()
        self.assertIn('Received by the Cairn server — 실용신안 명세서 v1 · v1 (sequence 1)', done.stdout)
        self.assertEqual([c['mode'] for c in self.calls()], ['busy', 'busy', 'stored'])
        self.assertEqual(len({c['request'] for c in self.calls()}), 1)
        self.set_modes('busy')
        page = self.make_page(self.reports / 'research' / 'busy', 'Always busy', 'b')
        done = self.show_page(page)
        self.assertIn('Cairn registration waiting — the Cairn server is busy', done.stdout)
        self.assertEqual(len(self.calls()), 6)

    def test_two_hand_overs_at_once_send_the_version_once(self):
        self.set_cairn()
        self.set_modes('slow')
        launch = [sys.executable, '-c', LAUNCH, str(HERE), '8', str(self.page_dir / 'index.html')]
        both = [subprocess.Popen(launch, cwd=self.base, env=self.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                 text=True) for _ in range(2)]
        outs = [process.communicate(timeout=120)[0] for process in both]
        self.assertEqual(len(self.calls()), 1, outs)
        self.assertEqual(sorted('Already received' in out for out in outs), [False, True], outs)
        self.assertEqual(self.pending(), [])

    def test_a_command_that_cannot_start_waits(self):
        self.set_cairn()
        empty = self.base / 'no-node'
        empty.mkdir()
        (empty / 'ssh').symlink_to(self.bin / 'ssh')
        done = self.show_page(extra={'PATH': str(empty)})
        self.assertIn('Cairn registration waiting — the registration command could not be started', done.stdout)
        self.assertEqual(self.record()['cairn']['state'], 'pending')
        done = self.run_show('--status')
        self.assertIn('Received by the Cairn server — 실용신안 명세서 v1 · v1', done.stdout)

    def test_the_source_changed_while_waiting_leaves_the_fixed_copy_and_request_as_they_were(self):
        self.set_cairn()
        self.set_modes('error')
        self.show_page()
        rid = self.record()['cairn']['registration_id']
        sent = self.calls()[0]
        (self.page_dir / 'index.html').write_text(PAGE.format(title='changed meanwhile', body='other'), encoding='utf-8')
        (self.page_dir / 'figures' / '그림 1.png').write_bytes(b'other bytes')
        self.set_modes('stored')
        other = self.make_page(self.reports / 'research' / 'other', 'Another page', 'x')
        done = self.show_page(other)             # any hand-over tries what waits, after its own
        order = [json.loads(c['request'])['registration_id'] for c in self.calls()[1:]]
        self.assertEqual(order, [self.record(other)['cairn']['registration_id'], rid])     # the new one first
        retried = [c for c in self.calls()[1:] if json.loads(c['request'])['registration_id'] == rid]
        self.assertEqual((retried[0]['request'], retried[0]['files']), (sent['request'], sent['files']))
        lines = done.stdout.splitlines()
        own = '  Received by the Cairn server — Another page · v1 (sequence 1)'
        earlier = 'Received by the Cairn server — 실용신안 명세서 v1 · v1 (sequence 2)'
        self.assertLess(lines.index(own), lines.index(earlier))
        self.assertEqual(self.record()['cairn']['state'], 'accepted')
        self.assertEqual(self.pending(), [])

    def test_a_waiting_copy_that_differs_is_not_sent_as_that_version(self):
        self.set_cairn()
        self.set_modes('error')
        self.show_page()
        rid = self.record()['cairn']['registration_id']
        copy = self.pending_folder(rid) / 'reading' / 'figures' / 'bg.png'
        copy.write_bytes(b'tampered')
        self.set_modes('stored')
        before = len(self.calls())
        status = self.run_show('--status')
        self.assertEqual(len(self.calls()), before)
        self.assertIn('Not registered on Cairn — the waiting copy no longer matches', status.stdout)
        # Handing it over again fixes it anew from the source and registers it.
        done = self.show_page()
        self.assertIn('Received by the Cairn server — 실용신안 명세서 v1 · v1', done.stdout)
        self.assertEqual(self.calls()[-1]['files']['figures/bg.png'], hashlib.sha256(b'\x89PNG-bg').hexdigest())


class BoundaryTests(CairnRegisterTests):
    """No setting, an unusable setting, test sources, and what never leaves."""

    def test_without_the_setting_the_hand_over_and_laptop_copy_are_as_before(self):
        self.set_show(laptop={'ssh_host': 'laptop', 'dir': '~/agent_delivery'})
        done = self.show_page(None, '--ask', 'review', '--reason', 'look at claim 2', '--kind', 'drawing')
        self.assertTrue(self.ssh_calls())
        self.assertIn('Laptop: arrival confirmed', done.stdout)
        self.assertNotIn('Cairn', done.stdout)
        self.assertFalse((self.show_state() / 'cairn').exists())
        self.assertEqual(self.calls(), [])
        record = self.record()
        self.assertNotIn('cairn', record)
        self.assertEqual(record['asked'], {'ask': 'review', 'reason': 'look at claim 2', 'kind': 'drawing'})
        data = json.loads(self.run_show('--status', '--json').stdout)
        self.assertNotIn('cairn', data)
        self.assertNotIn('cairn', data['bundles'][0])
        plain = self.show_page()                 # without the options nothing is kept for them
        self.assertNotIn('asked', self.record())
        self.assertNotIn('Cairn', plain.stdout + self.run_show('--status').stdout)

    def test_an_unusable_setting_hands_over_at_the_address_and_leaves_what_waits(self):
        self.set_show(laptop={'ssh_host': 'laptop', 'dir': '~/agent_delivery'})
        self.set_cairn()
        self.set_modes('error')
        self.show_page()
        rid = self.record()['cairn']['registration_id']
        kept = sorted((p.relative_to(self.show_state()), p.read_bytes()) for p in
                      self.pending_folder(rid).rglob('*') if p.is_file())
        self.set_cairn(json.dumps({'schema_version': 1, 'cli_path': self.cli}))
        self.set_modes('stored')
        other = self.make_page(self.reports / 'research' / 'other', 'Another page', 'x')
        done = self.show_page(other)
        path = self.config / 'hearting' / 'cairn-register.json'
        self.assertIn(f'Cairn setting error — "server_root" is missing ({path}). Nothing is registered', done.stdout)
        self.assertIn('Link (office PC through VS Code, server screen): http://localhost:', done.stdout)
        self.assertEqual(len(self.calls()), 1)
        self.assertEqual(self.ssh_calls(), [])          # Cairn was meant: no second way to the laptop
        self.assertEqual(kept, sorted((p.relative_to(self.show_state()), p.read_bytes()) for p in
                                      self.pending_folder(rid).rglob('*') if p.is_file()))
        status = self.run_show('--status', '--json')
        data = json.loads(status.stdout)
        self.assertEqual((data['cairn']['setting'], data['cairn']['problem']), ('invalid', 'missing'))
        self.assertEqual(len(self.calls()), 1)
        self.assertNotIn('cairn', self.record(other))

    def test_a_test_source_is_not_registered(self):
        self.set_cairn()
        parent = next(root.rstrip('/') for root in C.SCRATCH if os.access(root.rstrip('/'), os.W_OK))
        scratch = Path(tempfile.mkdtemp(prefix='cairn-register-scratch-', dir=parent))
        self.addCleanup(shutil.rmtree, scratch, True)
        page = self.make_page(scratch / 'try', 'A trial page', 't')
        done = self.show_page(page)
        self.assertIn('Not registered on Cairn — the source is in a test place (/tmp and the like)', done.stdout)
        self.assertEqual(self.calls(), [])
        self.assertEqual(self.pending(), [])

    def test_the_request_and_the_waiting_folder_hold_only_the_bundle(self):
        self.set_cairn()
        self.set_modes('error')
        self.show_page(None, '--ask', 'select', '--reason', '  로고 시안  셋 중   하나를 골라 주세요 ', '--kind', 'logo')
        rid = self.record()['cairn']['registration_id']
        folder = self.pending_folder(rid)
        self.assertEqual(sorted(p.name for p in folder.iterdir()), [C.MANIFEST, C.REQUEST, 'reading'])
        files = sorted(p.relative_to(folder / 'reading').as_posix() for p in (folder / 'reading').rglob('*')
                       if not p.is_dir())
        self.assertEqual(files, ['assets/doc.css', 'figures/bg.png', 'figures/그림 1.png', 'index.html'])
        for path in [folder, *folder.rglob('*')]:
            mode = os.lstat(path).st_mode
            self.assertFalse(stat.S_ISLNK(mode), path)
            self.assertEqual(stat.S_IMODE(mode), 0o700 if stat.S_ISDIR(mode) else 0o600, path)
        for name in (C.REQUEST, C.MANIFEST):
            text = (folder / name).read_text(encoding='utf-8')
            for private in (str(self.base), str(self.work), str(HERE.parent), '/home/', '/tmp/', '/var/tmp/', 'journal',
                            'private-notes', 'show.json', 'access.log', 'host_path', 'ssh', 'server_root', 'cairn-server'):
                self.assertNotIn(private, text, (name, private))
        request = json.loads((folder / C.REQUEST).read_text(encoding='utf-8'))
        self.assertEqual(request['attention']['kind'], 'select')
        self.assertEqual(request['attention']['reason'], '로고 시안 셋 중 하나를 골라 주세요')
        self.assertEqual(request['artifact']['kind'], 'logo')
        self.assertEqual(request['attention']['id'], C.attention_id(
            request['project']['id'], request['work']['id'], request['artifact']['id'], 'select'))
        manifest = json.loads((folder / C.MANIFEST).read_text(encoding='utf-8'))
        self.assertEqual(manifest['version_id'], request['revision']['id'])
        self.assertEqual(manifest['bundle_sha256'][:16], manifest['version_id'])

    def test_json_and_korean_lines_say_the_same(self):
        self.set_cairn()
        data = json.loads(self.run_show(str(self.page_dir / 'index.html'), '--json', '--ask', 'review').stdout)
        cairn = data['bundle']['cairn']
        self.assertEqual((cairn['state'], cairn['label'], cairn['sequence'], cairn['attention']),
                         ('accepted', 'v1', 1, 'review'))
        self.assertIsNone(data['bundle']['laptop'])
        self.assertEqual((data['cairn']['setting'], data['cairn']['retried']), ('valid', []))
        status = json.loads(self.run_show('--status', '--json').stdout)
        self.assertEqual(status['bundles'][0]['cairn']['registration_id'], cairn['registration_id'])
        ko = self.run_show('--status', extra={'FLEET_NOW_LANG': 'ko'})
        self.assertIn(f"케언 서버에 접수됨 — 실용신안 명세서 v1 · v1(순번 1)", ko.stdout)
        page = self.make_page(self.reports / 'research' / 'ko', '한국어 페이지', 'k')
        done = self.show_page(page, '--ask', 'approve', extra={'FLEET_NOW_LANG': 'ko'})
        self.assertIn('케언 서버에 접수됨 — 한국어 페이지 · v1(순번 2)', done.stdout)
        request = json.loads(self.calls()[-1]['request'])
        self.assertEqual(request['attention']['reason'], '승인할지 정해 주세요.')
        self.assertEqual(request['work']['title'], '분류 전 (임시)')


class SameRequestTests(CairnRegisterTests):
    """The same (artifact, version, attention) handed again keeps its first request and says what it did not take."""

    def test_another_reason_for_a_received_version_calls_nothing_and_says_it_was_not_taken(self):
        self.set_cairn()
        self.show_page(None, '--ask', 'review', '--reason', 'check claim 1')
        first = self.calls()[0]['request']
        done = self.show_page(None, '--ask', 'review', '--reason', 'check claim 2 instead', '--kind', 'drawing')
        self.assertEqual(len(self.calls()), 1)
        self.assertIn('Already received by the Cairn server — 실용신안 명세서 v1 · v1 (sequence 1) · not taken in '
                      '(reason, kind): the request first sent stands', done.stdout)
        data = json.loads(self.run_show(str(self.page_dir / 'index.html'), '--json', '--ask', 'review',
                                        '--reason', 'check claim 2 instead').stdout)
        self.assertEqual((data['bundle']['cairn']['state'], data['bundle']['cairn']['not_taken']), ('accepted', ['reason']))
        # The same values, or none given, change nothing and say nothing more.
        same = self.show_page(None, '--ask', 'review', '--reason', 'check claim 1')
        self.assertNotIn('not taken in', same.stdout)
        self.assertNotIn('not taken in', self.show_page(None, '--ask', 'review').stdout)
        self.assertEqual(len(self.calls()), 1)
        self.assertEqual(json.loads(first)['attention']['reason'], 'check claim 1')
        # Another `--ask` is another request: a new registration of the same version.
        done = self.show_page(None, '--ask', 'approve')
        self.assertIn('Received by the Cairn server — 실용신안 명세서 v1 · v1 (sequence 2)', done.stdout)
        self.assertEqual(json.loads(self.calls()[-1]['request'])['attention']['kind'], 'approve')

    def test_another_reason_while_waiting_sends_the_first_request_word_for_word(self):
        self.set_cairn()
        self.set_modes('error')
        self.show_page(None, '--reason', 'first words')
        self.set_modes('stored')
        done = self.show_page(None, '--reason', 'second words')
        calls = self.calls()
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[1]['request'], calls[0]['request'])
        self.assertEqual(json.loads(calls[1]['request'])['attention']['reason'], 'first words')
        self.assertIn('Received by the Cairn server — 실용신안 명세서 v1 · v1 (sequence 1) · not taken in (reason): '
                      'the request first sent stands', done.stdout)
        ko = self.show_page(None, '--reason', '세 번째 글', extra={'FLEET_NOW_LANG': 'ko'})
        self.assertIn('케언 서버에 이미 접수됨 — 실용신안 명세서 v1 · v1(순번 1) · 반영되지 않음(이유 글): 처음 보낸 요청 그대로입니다',
                      ko.stdout)


class ServerRootTests(CairnRegisterTests):
    """Waiting copies and receipts are apart for each server root."""

    def test_a_receipt_in_one_server_root_is_not_one_in_another(self):
        self.set_cairn()
        self.show_page()
        waiting = self.make_page(self.reports / 'research' / 'waiting', 'Waiting page', 'w')
        self.set_modes('error')
        self.show_page(waiting)
        waiting_rid = self.record(waiting)['cairn']['registration_id']
        other_root = self.base / 'cairn-server-2'
        other_root.mkdir()
        self.set_cairn(server_root=str(other_root))
        self.set_modes('stored')
        before = len(self.calls())
        status = self.run_show('--status')
        self.assertEqual(len(self.calls()), before)          # the first root's waiting one is not sent here
        self.assertIn(waiting_rid, self.pending())
        self.assertNotIn('Received by the Cairn server — 실용신안 명세서', status.stdout)     # that receipt was the first root's
        done = self.show_page()
        self.assertIn('Received by the Cairn server — 실용신안 명세서 v1 · v1 (sequence 1)', done.stdout)
        self.assertEqual(self.calls()[-1]['argv'][3], str(other_root))
        self.assertEqual(self.events(other_root)[self.record()['cairn']['registration_id']]['state'], 'accepted')
        self.assertEqual(self.events()[self.record()['cairn']['registration_id']]['state'], 'accepted')
        self.assertIn(waiting_rid, self.pending())          # still kept for the first root

    def test_synthetic_is_always_a_boolean_and_false_unless_set(self):
        self.set_cairn(json.dumps({'schema_version': 1, 'cli_path': self.cli, 'server_root': str(self.server_root)}))
        self.show_page()
        self.assertIs(json.loads(self.calls()[0]['request'])['synthetic'], False)


class EntranceTurnTests(CairnRegisterTests):
    """The artifact entrance's refresh worker tries what waits, after its own work and with nothing held."""

    def spawn_refresh(self, root: Path, env: dict):
        import artifact_entrance as E
        children, popen = [], subprocess.Popen

        def spawn(args, **kwargs):
            child = popen(args, **kwargs)
            children.append(child)
            return child

        def settle():
            for child in children:
                try:
                    child.wait(timeout=30)
                except subprocess.TimeoutExpired:
                    child.kill()
                    child.wait(timeout=5)
        self.addCleanup(settle)
        with mock.patch.dict(os.environ, env, clear=True), mock.patch.object(E, 'in_test_process', return_value=False), \
                mock.patch.object(E.subprocess, 'Popen', side_effect=spawn):
            E.request_refresh(root)
        self.assertEqual(len(children), 1)
        return children[0]

    def test_a_refresh_worker_receives_what_waits_once_its_own_work_is_done(self):
        import fcntl
        self.set_cairn()
        self.set_modes('error')
        self.show_page()
        rid = self.record()['cairn']['registration_id']
        self.set_modes('slow')
        root = self.base / 'elsewhere' / '.agent_reports'
        root.mkdir(parents=True)
        child = self.spawn_refresh(root, self.env)
        deadline = time.monotonic() + 30
        while len(self.calls()) < 2 and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertEqual(len(self.calls()), 2)
        # While Cairn answers, the refresh has written its pages and holds nothing: its result and timing stand.
        self.assertTrue((root / 'README.md').is_file())
        fd = os.open(root / '.runtime' / 'artifact-entrance-refresh.lock', os.O_RDWR)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        finally:
            os.close(fd)
        self.assertEqual(child.wait(timeout=30), 0)
        self.assertEqual(self.calls()[1]['request'], self.calls()[0]['request'])
        self.assertEqual(self.record()['cairn']['state'], 'accepted')
        self.assertEqual(self.events()[rid]['state'], 'accepted')
        self.assertEqual(self.pending(), [])

    def test_without_a_setting_or_anything_waiting_the_turn_is_one_check(self):
        probe = ('import sys; sys.path.insert(0, sys.argv[1]); import artifact_entrance as e; '
                 'e._retry_cairn_registrations(); print("page_delivery" in sys.modules)')
        run = lambda: subprocess.run([sys.executable, '-c', probe, str(HERE)], env=self.env, capture_output=True,  # noqa: E731
                                     text=True, timeout=60).stdout.strip()
        self.assertEqual(run(), 'False')          # no setting
        self.set_cairn()
        self.assertEqual(run(), 'False')          # a setting, nothing waiting
        self.set_modes('error')
        self.show_page()
        self.assertEqual(run(), 'True')           # something waits: tried
        self.assertEqual(len(self.calls()), 2)

    def test_a_worker_seeing_other_folders_touches_nothing_here(self):
        """A refresh started where HOME or the XDG folders differ (a masked worker) looks at its own view only."""
        self.set_cairn()
        self.set_modes('error')
        self.show_page()
        rid = self.record()['cairn']['registration_id']
        self.set_modes('stored')
        masked = {**self.env, 'XDG_STATE_HOME': str(self.base / 'masked-state'),
                  'XDG_CONFIG_HOME': str(self.base / 'masked-config')}
        root = self.base / 'elsewhere' / '.agent_reports'
        root.mkdir(parents=True)
        self.assertEqual(self.spawn_refresh(root, masked).wait(timeout=30), 0)
        self.assertEqual(len(self.calls()), 1)
        self.assertIn(rid, self.pending())
        self.assertFalse((self.base / 'masked-state' / 'hearting' / 'show' / 'cairn').exists())


if __name__ == '__main__':
    unittest.main()
