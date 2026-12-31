#!/usr/bin/env python3
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
"""`hearting show` registering on Cairn (`cairn_register.py`), run as the real command.

Cairn's command is a small stand-in `node` that answers by the contract
`cairn.instant-registration/v1` (stored, duplicate, busy, error, usage,
rejected, no output, broken JSON, another ID, no answer, a child left holding
its output, extra lines, deep nesting). It finds its mode and log files beside
itself, since the command gets only a narrow environment. With
`HEARTING_REQUIRE_CAIRN_CLI=<cli.mjs>` the flow test runs against Cairn's real
command and the real `node` instead, in a temporary server root. `ssh` is a
stand-in that logs every call, first on the PATH.

A page under /tmp, /var/tmp or /dev/shm takes its project from the folder
`hearting show` is called from, not from its path, and the test's own temp
folder is usually there. So the pages a test registers live in a temporary
folder under the checkout's `.agent_runtime/` (ignored by git through its own
`.gitignore`) and are removed at the end; HOME, the XDG folders and the server
root stay in the test's temp folder. A page in a temporary folder is checked as
its own case.
"""
import contextlib
import hashlib
import io
import json
import re
import signal
import shlex
import shutil
import stat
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
import cairn_register as C  # noqa: E402
import page_delivery as D  # noqa: E402

REAL_CLI = os.environ.get('HEARTING_REQUIRE_CAIRN_CLI', '')
SOURCES = HERE.parent / '.agent_runtime'       # outside the test-source roots, ignored by git
# The source pages live in the checkout, so a checkout under a temporary folder (/tmp and the like)
# would make every one a temporary page: the suite counts only the other roots, `LAUNCH` alike.
C.index_page.SCRATCH_ROOTS = tuple(r for r in C.index_page.SCRATCH_ROOTS if not f'{HERE.parent}/'.startswith(r))
ROOT = os.geteuid() == 0                       # permissions do not stop root: those cases are skipped
# The real `hearting show`, with this test's limits (one call, every waiting one
# together, the pause before trying `busy` again) and, with `full`, a disk that
# is full whenever a record, pointer or copy file is written, with
# `clock:<ms>` a clock that stands at that millisecond, or with `py:<code>` that
# code run first (`C` the module, `D` `hearting show`, `wait_for(name)` and
# `touch(name)` for flag files beside the test's bin folder): a fault or a pause
# put in at one exact place.
LAUNCH = r'''
import errno, os, sys, time
sys.path.insert(0, sys.argv[1])
import cairn_register
cairn_register.index_page.SCRATCH_ROOTS = tuple(
    r for r in cairn_register.index_page.SCRATCH_ROOTS if not (os.path.dirname(sys.argv[1]) + '/').startswith(r))
cairn_register.CALL_SECONDS = float(sys.argv[2])
cairn_register.SWEEP_SECONDS = float(sys.argv[3])
cairn_register.BUSY_PAUSES = (0.05, 0.05)
if sys.argv[4] == 'full':
    def full(*args, **kwargs):
        raise OSError(errno.ENOSPC, 'No space left on device')
    cairn_register._write_private = full
if sys.argv[4].startswith('clock:'):
    cairn_register._now_ms = lambda: int(sys.argv[4][6:])
import page_delivery
if sys.argv[4].startswith('py:'):
    flags = os.path.join(os.path.dirname(os.environ['FAKE_SSH_LOG']), 'flags')
    os.makedirs(flags, exist_ok=True)
    def touch(name):
        open(os.path.join(flags, name), 'w').close()
    def wait_for(name, seconds=30):
        deadline = time.monotonic() + seconds
        while not os.path.exists(os.path.join(flags, name)) and time.monotonic() < deadline:
            time.sleep(0.02)
    exec(sys.argv[4][3:], {'C': cairn_register, 'D': page_delivery, 'errno': errno, 'os': os, 'time': time,
                           'sys': sys, 'touch': touch, 'wait_for': wait_for})
sys.exit(page_delivery.main(sys.argv[5:]))
'''


def sources_folder(test: unittest.TestCase) -> Path:
    """A folder for the pages a test registers, removed with the test (and `.agent_runtime/` if this made it)."""
    made = not SOURCES.exists()
    SOURCES.mkdir(exist_ok=True)
    ignore = SOURCES / '.gitignore'
    if not ignore.exists():
        ignore.write_text('*\n')
    folder = Path(tempfile.mkdtemp(prefix='cairn-register-test-', dir=SOURCES))
    test.assertFalse(C.index_page.is_scratch(str(folder / 'index.html')), folder)

    def remove():
        shutil.rmtree(folder, ignore_errors=True)
        if made and {p.name for p in SOURCES.iterdir()} <= {'.gitignore'}:
            shutil.rmtree(SOURCES, ignore_errors=True)
    test.addCleanup(remove)
    return folder


# Answers by the contract. `modes` beside the bin folder holds the modes still to
# come, one per call, separated by spaces; the last one stays. Every call is
# logged with the request as it was read, the sha256 of each file below
# `reading.root` and the names of the environment it got.
FAKE_NODE = r'''#!/usr/bin/env python3
import hashlib, json, os, subprocess, sys, time
BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
args = sys.argv[1:]
path = os.path.join(BASE, 'modes')
try:
    modes = open(path).read().split()
except FileNotFoundError:
    modes = []
mode = modes[0] if modes else 'stored'
if len(modes) > 1:
    open(path, 'w').write(' '.join(modes[1:]))
opts = dict(zip(args[2::2], args[3::2]))
request = opts.get('--request', '')
if args[1] in ('contracts', 'listed', 'on', 'reached'):     # the questions; `cairn.json` says how it answers
    conf_path = os.path.join(BASE, 'cairn.json')
    conf = json.load(open(conf_path)) if os.path.exists(conf_path) else {}
    with open(os.path.join(BASE, 'ask.log'), 'a') as log:
        log.write(json.dumps({'argv': args, 'request': open(request).read() if request else None,
                              'env': sorted(os.environ)}) + '\n')
    if args[1] == 'listed' and conf.get('meanwhile'):   # another window, while the trial is looked for
        path, written = conf['meanwhile']
        if written is None:
            os.replace(path, path + '.off')
        else:
            open(path, 'w').write(written)
    old = 'usage' if args[1] == 'reached' else None     # a Cairn knows `reached` only when `cairn.json` says how
    how = conf.get(args[1], old) if args[0] == 'cairn' else 'usage'     # `cli.mjs` has none of the four
    if how == 'silent':
        time.sleep(30)
    if how in ('usage', 'busy', 'error'):
        sys.exit({'usage': 2, 'busy': 75, 'error': 1}[how])
    if how == 'junk':
        print('not an answer')
        sys.exit(0)
    if args[1] == 'contracts':
        print(json.dumps({'schema': 'cairn.contracts/v1', 'app': '9.9', 'state': conf.get('state', 'on'),
                          'server_root': opts['--root'], 'accepts': conf.get('accepts', [])}))
        sys.exit(0)
    if args[1] == 'on':
        if how != 'nothing':
            json.dump({**conf, 'state': 'on'}, open(conf_path, 'w'))
        sys.exit(0)
    db_path = os.path.join(opts['--root'], 'db.json')
    seen = json.load(open(db_path))['seen'] if os.path.exists(db_path) else {}
    if args[1] == 'reached':     # `how`: the answer for every number received here, but those in its `unknown`
        items = []
        for one in json.loads(open(request).read())['registration_ids']:
            knows = one in seen and one not in how.get('unknown', [])
            items.append({'registration_id': one, 'status': how.get('status', 'waiting') if knows else 'unknown',
                          'at': how.get('at') if knows else None})
        print(json.dumps({'ok': True, 'items': items, 'laptop_seen_at': how.get('laptop_seen_at')}))
        sys.exit(0)
    rid = json.loads(open(request).read())['registration_id']
    there = rid in seen and how != 'not-listed'
    print(json.dumps({'ok': True, 'status': 'listed' if there else 'not-listed', 'registration_id': rid,
                      'title': 'trial' if there else None}))
    sys.exit(0)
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
with open(os.path.join(BASE, 'node.log'), 'a') as log:
    log.write(json.dumps({'argv': args, 'mode': mode, 'request': text.decode('utf-8', 'replace'), 'files': files,
                          'env': sorted(os.environ), 'synthetic_env': os.environ.get('CAIRN_WORK_HOME_ALLOW_SYNTHETIC'),
                          't': time.time()}) + '\n')
def reply(code, **body):
    print(json.dumps(body), flush=True)
    sys.exit(code)
def stored():
    root = opts['--root']
    db_path = os.path.join(root, 'db.json')
    db = json.load(open(db_path)) if os.path.exists(db_path) else {'next': 1, 'seen': {}}
    sha = hashlib.sha256(text).hexdigest()
    seen = db['seen'].get(rid)
    if args[1] == 'told':       # a registration not there is no refusal; `cairn told` gives a sequence only for what is new
        reply(0, ok=True, status='duplicate' if seen else 'unknown-registration', registration_id=rid,
              question_id=req['question']['id'])
    if args[1] == 'arrival':
        if not seen:
            reply(4, ok=False, status='rejected', reason='registration-not-found')
        reply(0, ok=True, status='stored', registration_id=rid, sequence=seen['sequence'])
    if args[1] == 'origin':     # a repository is added to a receipt that has only a project's name, and never replaced
        if not seen:
            reply(4, ok=False, status='rejected', reason='registration-not-found')
        if list(req['origin']) != ['repository_id']:
            reply(4, ok=False, status='rejected', reason='request-origin')
        same = seen['repository'] == req['origin']['repository_id']
        if not same and (seen['repository'] or not seen['project'].startswith('proj_')):
            reply(4, ok=False, status='rejected', reason='origin-conflict')
        seen['repository'] = req['origin']['repository_id']
        json.dump(db, open(db_path, 'w'))
        reply(0, ok=True, status='duplicate' if same else 'stored', registration_id=rid, sequence=seen['sequence'])
    if seen and seen['sha'] != sha:
        reply(4, ok=False, status='rejected', registration_id=rid, reason='the same registration with other content')
    if seen:
        reply(0, ok=True, status='duplicate', registration_id=rid, sequence=seen['sequence'])
    db['seen'][rid] = {'sha': sha, 'sequence': db['next'], 'project': (req.get('project') or {}).get('id', ''),
                       'repository': (req.get('origin') or {}).get('repository_id')}
    db['next'] += 1
    os.makedirs(root, exist_ok=True)
    json.dump(db, open(db_path, 'w'))
    reply(0, ok=True, status='stored', registration_id=rid, sequence=db['seen'][rid]['sequence'], extra='ignored')
if mode == 'slow':          # stored, after a while
    time.sleep(1.5)
    stored()
if mode == 'daemon':        # leaves a child in its own session holding stdout, then answers at once
    child = subprocess.Popen(['sleep', '30'], start_new_session=True)
    open(os.path.join(BASE, 'daemon.pid'), 'a').write(f'{child.pid}\n')
    stored()
if mode == 'daemon-hang':   # leaves such a child and never answers
    child = subprocess.Popen(['sleep', '30'], start_new_session=True)
    open(os.path.join(BASE, 'daemon.pid'), 'a').write(f'{child.pid}\n')
    time.sleep(30)
if mode == 'stored':
    stored()
if mode == 'junk':          # a warning line before the answer: not the one line the contract asks for
    print('warning: something')
    stored()
if mode == 'deep':
    print('[' * 100000)
    sys.exit(0)
if mode == 'busy':
    reply(75, ok=False, status='busy', registration_id=rid)
if mode == 'error':
    reply(1, ok=False, status='error', registration_id=rid, reason='store failed')
if mode == 'usage':
    reply(2, ok=False, status='usage', reason='--root needs an existing folder')
if mode == 'rejected':
    reply(4, ok=False, status='rejected', registration_id=rid, reason='reading.entry is not in reading.root')
if mode == 'rejected-detail':   # Cairn's code and its one-line `detail`
    reply(4, ok=False, status='rejected', reason='reading-file-unavailable',
          detail='열람에 필요한 파일 ‘figures/x.png’을 추가하거나 참조 경로를 고쳐 주세요.')
if mode == 'rejected-plain':    # Cairn's code alone
    reply(4, ok=False, status='rejected', reason='reading-file-unavailable')
if mode == 'rejected-odd-detail':   # a `detail` that is not a string
    reply(4, ok=False, status='rejected', reason='reading-file-unavailable', detail={'path': 'figures/x.png'})
if mode == 'rejected-long-detail':  # control characters and far more than one line's worth
    reply(4, ok=False, status='rejected', reason='reading-file-unavailable',
          detail='first\nsecond\tthird\x07\x1b[31m ' + 'x' * 600)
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
# The `cairn` command: it knows its own Node and data folder and hands the call to the stand-in above.
FAKE_CAIRN = r'''#!/usr/bin/env python3
import json, os, sys
BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
conf = json.load(open(os.path.join(BASE, 'cairn.json')))
node = os.path.join(BASE, 'bin', 'node')
os.execv(node, [node, 'cairn', sys.argv[1], '--root', conf['server_root'], *sys.argv[2:]])
'''
# `hearting connect` / `disconnect` as the real command, with a shorter wait for a Cairn that does not answer.
HEARTING = r'''
import sys
sys.path.insert(0, sys.argv[1])
sys.path.insert(0, sys.argv[2])
import cairn_register
cairn_register.CALL_SECONDS = cairn_register.CONTRACTS_SECONDS = float(sys.argv[3])
cairn_register.BUSY_PAUSES = (0.05, 0.05)
import installer
sys.exit(installer.main(sys.argv[4:]))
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
        self.addCleanup(self.stop_children)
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
                               + [one for one in os.environ.get('PATH', '').split(os.pathsep)
                                  if not (Path(one) / 'cairn').exists()])      # never this computer's own Cairn
        self.env = {**env, 'XDG_CONFIG_HOME': str(self.config), 'XDG_STATE_HOME': str(self.state),
                    'HOME': str(self.base / 'home'), 'FLEET_NOW_LANG': 'en', 'HS_TEST_MARKER': self.marker,
                    'PATH': path, 'FAKE_LAPTOP_HOME': str(self.laptop_home), 'FAKE_SSH_LOG': str(self.ssh_log),
                    'CAIRN_WORK_HOME_ALLOW_SYNTHETIC': '1'}
        # No test may reach a real ssh, or a real Cairn unless asked for.
        self.assertEqual(shutil.which('ssh', path=path), str(self.bin / 'ssh'))
        self.assertEqual(shutil.which('node', path=path), node or str(self.bin / 'node'))
        if self.real:
            self.cli = REAL_CLI
        else:
            self.cli = str(self.base / 'cairn' / 'lib' / 'instant' / 'cli.mjs')
            Path(self.cli).parent.mkdir(parents=True)
            Path(self.cli).write_text('// the stand-in node answers instead\n')
        self.work = sources_folder(self)
        self.reports = self.make_root(self.work / 'proj')
        self.page_dir = self.make_page(self.reports / 'campaigns' / '2026-12-16_2026-12-16-patent' / '2026-12-16_draft'
                                       / 'artifacts' / 'spec', '실용신안 명세서 v1', 'first')

    def stop_children(self):
        """Children a stand-in command left running on purpose."""
        with contextlib.suppress(OSError):
            for pid in (self.base / 'daemon.pid').read_text().split():
                with contextlib.suppress(OSError):
                    os.killpg(int(pid), signal.SIGKILL)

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

    def run_show(self, *args, limit=8.0, sweep=20.0, disk='ok', extra=None, timeout=180, before=None, cwd=None):
        return subprocess.run([sys.executable, '-c', LAUNCH, str(HERE), str(limit), str(sweep), disk, *args],
                              cwd=cwd or self.base, capture_output=True, text=True, env={**self.env, **(extra or {})},
                              timeout=timeout, preexec_fn=before)

    def start_show(self, *args, disk='ok'):
        """The real command, started and left running (its output is read with `communicate`)."""
        return subprocess.Popen([sys.executable, '-c', LAUNCH, str(HERE), '8', '20', disk, *args], cwd=self.base,
                                env=self.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)

    def blocks(self, out: str) -> tuple[list[str], list[str]]:
        """(the lines not for the person, the lines given to them) of one run's output."""
        lines = out.splitlines()
        self.assertIn(lines[0], ('Not for the person (for the agent):', '사용자에게 건네지 않는 줄 (에이전트 확인용):'), out)
        at = next(i for i, x in enumerate(lines) if x.startswith(('Lines for the person', '사용자에게 건넬 줄')))
        return lines[:at], lines[at + 1:]

    def json_show(self, page=None, *args, **kw) -> dict:
        done = self.run_show(str((page or self.page_dir) / 'index.html'), '--json', *args, **kw)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        return json.loads(done.stdout)

    def records(self, page=None) -> list[dict]:
        """Every record of the page's artifact, in label order."""
        artifact = D.artifact_ref(str((page or self.page_dir).resolve()), 'index.html')['artifact_id']
        rows = [json.loads(p.read_text()) for p in
                (self.show_state() / 'cairn' / 'records' / C.artifact_key(artifact)).glob('*/*.json')]
        return sorted(rows, key=lambda r: (int(r['label'][1:]), r['attention']))

    def show_page(self, page=None, *args, **kw):
        done = self.run_show(str((page or self.page_dir) / 'index.html'), *args, **kw)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        return done

    def calls(self) -> list[dict]:
        if not self.node_log.exists():
            return []
        return [json.loads(line) for line in self.node_log.read_text().splitlines()]

    def ssh_calls(self) -> list:
        return self.ssh_log.read_text().splitlines() if self.ssh_log.exists() else []

    def show_state(self) -> Path:
        return self.state / 'hearting' / 'show'

    def bundles(self) -> dict:
        return json.loads((self.show_state() / 'bundles.json').read_text())['bundles']

    def bundle(self, page=None) -> dict:
        source = str((page or self.page_dir).resolve())
        return next({'token': token, **b} for token, b in self.bundles().items() if b['source'] == source)

    def page_name(self, page=None) -> str:
        """How `hearting show` heads the page's block: `name [id]`."""
        bundle = self.bundle(page)
        return f"{bundle['name']} [{bundle['id']}]"

    def pointer(self, page=None) -> dict:
        return json.loads((self.show_state() / 'cairn' / 'pages' / f"{self.bundle(page)['token']}.json").read_text())

    def record_file(self, rid: str, server_root=None) -> Path:
        key = C.root_key(str(server_root or self.server_root))
        return next((self.show_state() / 'cairn' / 'records').glob(f'*/{key}/{rid}.json'))

    def rec(self, page=None) -> dict:
        """The registration record of the page's last hand-over."""
        return json.loads(self.record_file(self.pointer(page)['registration_id']).read_text())

    def info(self, page=None) -> dict | None:
        """What the screen shows for the page now (the command's own reader; nothing is sent)."""
        with mock.patch.dict(os.environ, {'XDG_CONFIG_HOME': str(self.config), 'XDG_STATE_HOME': str(self.state),
                                          'HOME': str(self.base / 'home')}):
            return C.Turn(self.show_state()).info(self.bundle(page))

    def pending_folder(self, rid: str, server_root=None) -> Path:
        return self.show_state() / 'cairn' / 'pending' / C.root_key(str(server_root or self.server_root)) / rid

    def pending(self, server_root=None) -> list[str]:
        """The waiting (or refused) copies for one server root."""
        folder = self.pending_folder('', server_root)
        return sorted(p.name for p in folder.iterdir() if not p.name.startswith('.')) if folder.is_dir() else []


class SettingAndAnswerTests(unittest.TestCase):
    """The setting, the IDs, the environment and each answer, without starting anything."""

    def test_the_setting_is_absent_invalid_or_valid_and_never_guessed(self):
        with tempfile.TemporaryDirectory() as td:
            cli = Path(td) / 'cli.mjs'
            cli.write_text('')
            path = Path(td) / 'cairn-register.json'
            self.assertEqual(C.load(path)['state'], 'absent')
            cases = {
                '{': 'json', '[]': 'schema', f'{{"cli_path": "{cli}", "server_root": "/s"}}': 'schema',
                f'{{"schema_version": true, "cli_path": "{cli}", "server_root": "/s"}}': 'schema',
                '{"schema_version": 1, "server_root": "/s"}': 'missing',
                f'{{"schema_version": 1, "cli_path": "{cli}"}}': 'missing',
                '{"schema_version": 1, "cli_path": "c.mjs", "server_root": "/s"}': 'relative',
                f'{{"schema_version": 1, "cli_path": "{cli}", "server_root": "srv"}}': 'relative',
                f'{{"schema_version": 1, "cli_path": "{td}/none.mjs", "server_root": "/s"}}': 'cli-missing',
                f'{{"schema_version": 1, "cli_path": "{td}", "server_root": "/s"}}': 'cli-missing',
                f'{{"schema_version": 1, "cli_path": "{cli}", "server_root": "/s", "synthetic": "yes"}}': 'synthetic',
            }
            for text, problem in cases.items():
                path.write_text(text)
                self.assertEqual((C.load(path)['state'], C.load(path)['problem']), ('invalid', problem), text)
            path.unlink()
            path.symlink_to(Path(td) / 'elsewhere.json')
            self.assertEqual(C.load(path)['problem'], 'not-file')
            path.unlink()
            path.write_text(f'{{"schema_version": 1, "cli_path": "{cli}", "server_root": "/s"}}')
            setting = C.load(path)
            self.assertEqual((setting['state'], setting['cli_path'], setting['server_root'], setting['synthetic']),
                             ('valid', str(cli), '/s', False))
            for xdg, want in (('', Path(td) / 'home' / '.config'), ('relative/x', Path(td) / 'home' / '.config'),
                              (td, Path(td))):
                with mock.patch.dict(os.environ, {'XDG_CONFIG_HOME': xdg, 'HOME': str(Path(td) / 'home')}):
                    self.assertEqual(C.config_path(), want / 'hearting' / 'cairn-register.json')
                    self.assertEqual(C.config_path().parent, D.config_path().parent)

    def test_the_setting_connect_writes_names_the_cairn_command(self):
        with tempfile.TemporaryDirectory() as td, mock.patch.dict(os.environ, {'XDG_CONFIG_HOME': td}):
            command, plain = Path(td) / 'cairn', Path(td) / 'plain'
            command.write_text('#!/bin/sh\n')
            command.chmod(0o755)
            plain.write_text('')
            path = Path(td) / 'hearting' / 'cairn-register.json'
            path.parent.mkdir()
            way = {'schema_version': 1, 'cairn_command': str(command), 'server_root': '/srv/cairn'}
            path.write_text(json.dumps(way))
            got = C.load()
            self.assertEqual((got['state'], got['cairn_command'], got['server_root']), ('valid', str(command), '/srv/cairn'))
            self.assertIn(f'registers through {command} into /srv/cairn', C.validate_user_config()['detail'])
            for change, problem in (({'cairn_command': str(plain)}, 'command-missing'),
                                    ({'cairn_command': f'{td}/none'}, 'command-missing'),
                                    ({'cairn_command': 'cairn'}, 'relative'), ({'server_root': ''}, 'missing'),
                                    ({'cli_path': str(plain)}, 'both'), ({'inbox_path': td}, 'both'),
                                    ({'cairn_server': 'a'}, 'both'), ({'blocked_folders': 'x'}, 'blocked'),
                                    ({'blocked_folders': ['relative']}, 'blocked')):
                path.write_text(json.dumps({**way, **change}))
                self.assertEqual((C.load()['state'], C.load()['problem']), ('invalid', problem), change)
            # With the `cairn` command a list of blocked folders stays in the setting, unused, for the way that has them.
            path.write_text(json.dumps({**way, 'blocked_folders': ['/srv/private']}))
            self.assertEqual((C.load()['state'], C.load()['blocked_folders']), ('valid', ['/srv/private']))
            self.assertIn('; blocked folders kept, not used here: /srv/private', C.validate_user_config()['detail'])
            path.write_text(json.dumps({'schema_version': 1, 'cli_path': str(plain), 'server_root': '/srv/cairn',
                                        'blocked_folders': []}))
            self.assertEqual(C.load()['problem'], 'both')

    def test_the_laptop_copy_line_is_keep_or_an_error(self):
        with tempfile.TemporaryDirectory() as td, mock.patch.dict(os.environ, {'XDG_CONFIG_HOME': td}):
            (Path(td) / 'hearting').mkdir()
            (Path(td) / 'cli.mjs').write_text('')
            setting = Path(td) / 'hearting' / 'cairn-register.json'
            direct = {'schema_version': 1, 'cli_path': f'{td}/cli.mjs', 'server_root': '/srv/cairn'}
            inbox = {'schema_version': 1, 'inbox_path': f'{td}/inbox', 'host': 'host-a'}
            for way in (direct, inbox):
                setting.write_text(json.dumps(way))
                self.assertNotIn('laptop_copy', C.load())
                self.assertTrue(C.validate_user_config()['detail'].endswith('; no laptop copy over ssh'))
                setting.write_text(json.dumps({**way, 'laptop_copy': 'keep'}))
                self.assertEqual((C.load()['state'], C.load()['laptop_copy']), ('valid', 'keep'))
                row = C.validate_user_config()
                self.assertEqual((row['status'], row['ok']), ('valid', True))
                self.assertTrue(row['detail'].endswith('; laptop copy over ssh kept'), row)
                for wrong in ('Keep', 'yes', '', True, None, ['keep']):
                    setting.write_text(json.dumps({**way, 'laptop_copy': wrong}))
                    got = C.load()
                    self.assertEqual((got['state'], got['problem'], got['key']), ('invalid', 'laptop-copy', 'laptop_copy'), wrong)
                    self.assertNotIn('laptop_copy', got)
                    row = C.validate_user_config()
                    self.assertEqual((row['status'], row['ok'], row['detail']), (
                        'invalid', False, '"laptop_copy" must be "keep" (or left out); fix or remove it'))
            for lang, words in (('en', 'must be "keep"'), ('ko', '"keep"이거나 없어야 함')):
                with mock.patch.dict(os.environ, {'FLEET_NOW_LANG': lang}):
                    self.assertIn(words, C.setting_line(C.load(), D._translator()))
            setting.write_text(json.dumps({**direct, 'cli_path': f'{td}/gone.mjs', 'laptop_copy': 'keep'}))
            self.assertEqual((C.load()['state'], C.load()['laptop_copy']), ('invalid', 'keep'))
            self.assertEqual(C.validate_user_config()['detail'],
                             '"cli_path" is not a file; fix or remove it; laptop copy over ssh kept')

    def test_config_status_reads_it_like_show_json(self):
        with tempfile.TemporaryDirectory() as td, mock.patch.dict(os.environ, {'XDG_CONFIG_HOME': td}):
            self.assertEqual(C.validate_user_config()['status'], 'absent')
            self.assertTrue(C.validate_user_config()['ok'])
            (Path(td) / 'hearting').mkdir()
            (Path(td) / 'cli.mjs').write_text('')
            setting = Path(td) / 'hearting' / 'cairn-register.json'
            setting.write_text(f'{{"schema_version": 1, "cli_path": "{td}/cli.mjs"}}')
            row = C.validate_user_config()
            self.assertEqual((row['status'], row['ok']), ('invalid', False))
            self.assertIn('"server_root" is missing', row['detail'])
            setting.write_text(f'{{"schema_version": 1, "cli_path": "{td}/gone.mjs", "server_root": "/srv/cairn"}}')
            self.assertIn('"cli_path" is not a file', C.validate_user_config()['detail'])
            setting.write_text(f'{{"schema_version": 1, "cli_path": "{td}/cli.mjs", "server_root": "/srv/cairn"}}')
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
            ((0, b'\n' + line(ok=True, status='stored', registration_id=rid, sequence=2) + b'\n'), ('accepted', None)),
            # Only the one line the contract asks for: a warning before it is not an answer.
            ((0, b'cairn: note\n' + line(ok=True, status='stored', registration_id=rid, sequence=2)), ('pending', 'unreadable')),
            ((0, line(ok=True, status='stored', registration_id=rid, sequence=2) * 2), ('pending', 'unreadable')),
            ((0, b'[' * 100000), ('pending', 'unreadable')),
            ((0, b'{"ok": true, "x": "' + b'a' * (C.MAX_REPLY + 10) + b'"}'), ('pending', 'unreadable')),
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
            ((2, line(ok=False, status='usage', reason='--root is required')), ('fix', '--root is required')),
            ((4, line(ok=False, status='rejected', reason='entry missing')), ('fix', 'entry missing')),
            ((4, b''), ('fix', None)),
            ((4, b'[' * 100000), ('fix', None)),
        ]
        for (code, out), (state, reason) in cases:
            got = C.judge(code, out, rid)
            self.assertEqual((got['state'], got.get('reason')), (state, reason), (code, out[:60]))
        # Cairn's code in `reason`, its words in `detail`: filtered to one printable line of at most 300 characters.
        got = C.judge(4, line(ok=False, status='rejected', reason='entry\nmissing', detail='add\x07 it\nplease'), rid)
        self.assertEqual((got['reason'], got['detail'], got['code']), ('entry missing', 'add it please', 4))
        self.assertIsNone(C.judge(4, line(ok=False, status='rejected', reason='x', detail=['no']), rid)['detail'])
        self.assertEqual(len(C.judge(4, line(ok=False, status='rejected', reason='x', detail='y' * 900), rid)['detail']),
                         300)
        self.assertEqual(C.judge(0, line(ok=True, status='duplicate', registration_id=rid, sequence=7), rid)['sequence'], 7)

    def test_times_carry_milliseconds_and_read_back(self):
        self.assertEqual(C._utc(1797400000123), '2026-12-16T05:46:40.123Z')
        self.assertEqual(C._utc(1797400000003), '2026-12-16T05:46:40.003Z')
        for ms in (0, 1797400000123, 1797400000999):
            self.assertEqual(C._ms(C._utc(ms)), ms)
        self.assertEqual(C._ms('2026-12-16T05:46:40Z'), 1797400000000)      # one written before milliseconds
        self.assertIsNone(C._ms('2026-12-16 10:13:20'))

    def test_the_command_gets_only_what_it_needs(self):
        caller = {'PATH': '/bin', 'HOME': '/h', 'LANG': 'ko_KR.UTF-8', 'LC_ALL': 'C', 'LC_TIME': 'C', 'TZ': 'UTC',
                  'TMPDIR': '/t', 'CAIRN_WORK_HOME_ALLOW_SYNTHETIC': '1', 'CAIRN_DB_MODE': 'remote',
                  'DATABASE_URL': 'libsql://example', 'CAIRN_INGEST_TOKEN': 'secret', 'GITHUB_TOKEN': 'secret',
                  'AGENT_ARTIFACT_SINK_COMMAND': '/x', 'XDG_STATE_HOME': '/s'}
        self.assertEqual(C.call_environment(caller), {k: caller[k] for k in (
            'PATH', 'HOME', 'LANG', 'LC_ALL', 'LC_TIME', 'TZ', 'TMPDIR', 'CAIRN_WORK_HOME_ALLOW_SYNTHETIC')})
        self.assertNotIn('CAIRN_WORK_HOME_ALLOW_SYNTHETIC', C.call_environment({'PATH': '/bin'}))

    def test_the_fallback_text_takes_a_field_called_key(self):
        with mock.patch.dict(sys.modules, {'ui_text': None}):
            t = D._translator()
        self.assertEqual(t('show.cairn.problem.missing', key='server_root'), 'show.cairn.problem.missing key=server_root')
        self.assertIn('show.cairn.config', C.setting_line({'state': 'invalid', 'problem': 'missing', 'key': 'cli_path',
                                                          'path': '/x'}, t))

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
            self.assertEqual(p, C.placement({'project': 'p'}, {}, t))
            here = C.placement({'project': 'p', 'campaign_key': 'k', 'campaign_title': '특허'}, {'repository_id': 'repo_' + 'a' * 32}, t)
            there = C.placement({'project': 'p', 'campaign_key': 'k', 'campaign_title': '특허'}, {'repository_id': 'repo_' + 'b' * 32}, t)
            self.assertEqual(here[1]['title'], campaign)
            self.assertNotEqual(here[1]['id'], there[1]['id'])
            outside = C.placement({'project': None}, {}, t)
            for value in (*here, *there, *p, *outside):
                self.assertRegex(value['id'], C.ID_RE)
                self.assertNotIn('/', value['id'])
                self.assertLessEqual(len(value['title']), 200)

    def test_the_origin_carries_the_chip_pieces_clipped_to_one_line(self):
        repo, camp, cycle = 'repo_' + 'a' * 32, 'camp_' + 'c' * 32, 'cyc_' + 'd' * 32
        where = {'source': {'repository_id': repo, 'root_id': 'root_' + 'b' * 32},
                 'work': {'campaign_id': camp, 'cycle_id': cycle}}
        ids = {'repository_id': repo, 'root_id': 'root_' + 'b' * 32, 'campaign_id': camp, 'cycle_id': cycle}
        # The chip's own words, and no campaign key beside a campaign ID.
        self.assertEqual(C.origin_of(where, {'campaign_key': '2026-12-08-project-b-video',
                                             'campaign_short': 'APP-03', 'item': 'R12-35'}),
                         {**ids, 'campaign_short': 'APP-03', 'item': 'R12-35'})
        # No short ID recorded: the shortened key is the chip's front piece.
        self.assertEqual(C.origin_of(where, {'campaign_key': '2026-12-08-project-b-video', 'item': 'R12-35'}),
                         {**ids, 'campaign_short': 'project-b-video', 'item': 'R12-35'})
        # Without a campaign ID the key still goes, beside the pieces.
        self.assertEqual(C.origin_of({'source': {}, 'work': {}}, {'campaign_key': '2026-12-08-x', 'item': 'I'}),
                         {'campaign_key': '2026-12-08-x', 'campaign_short': 'x', 'item': 'I'})
        # Unknown pieces are left out entirely; known ones are one clipped line.
        self.assertEqual(C.origin_of(where, {}), ids)
        long_piece = C.origin_of(where, {'campaign_short': '  APP\n03\x07 ' + 'x' * 300, 'item': 7})
        self.assertEqual(long_piece['campaign_short'], 'APP 03 ' + 'x' * 193)
        self.assertEqual(len(long_piece['campaign_short']), 200)
        self.assertNotIn('item', long_piece)


class FlowTests(CairnRegisterTests):
    """Register, receive, hand again, a new version; against the stand-in or Cairn's real command."""

    def test_register_receive_hand_again_and_a_new_version(self):
        self.set_show(laptop={'ssh_host': 'laptop', 'dir': '~/agent_delivery'})     # never used once Cairn is set up
        self.set_cairn()
        out = self.show_page().stdout
        manifest = D.content_manifest(self.page_dir.resolve(), {
            'index.html': 0, 'assets/doc.css': 0, 'figures/그림 1.png': 0, 'figures/bg.png': 0})
        self.assertIn('Received by the Cairn server — 실용신안 명세서 v1 · v1 (sequence ', out)
        self.assertNotIn('Laptop', out)
        self.assertNotIn('Link (laptop file)', out)
        self.assertEqual(self.ssh_calls(), [])
        self.assertEqual(self.pending(), [])        # the copy has done its work
        record = self.rec()
        self.assertEqual((record['state'], record['version_id'], record['label'], record['tries']),
                         ('accepted', manifest['version_id'], 'v1', 1))
        self.assertIsInstance(record['sequence'], int)
        self.assertRegex(record['accepted_at'], r'^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z$')
        self.assertRegex(record['created_at'], r'^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z$')
        self.assertNotIn('cairn', self.bundle())        # bundles.json holds no Cairn state
        self.assertNotIn('laptop', self.bundle())
        if not self.real:
            calls = self.calls()
            self.assertEqual(len(calls), 1)
            self.assertEqual(calls[0]['argv'], [self.cli, 'register', '--root', str(self.server_root),
                                                '--request', str(self.pending_folder(record['registration_id']) / C.REQUEST)])
            self.assertEqual(calls[0]['synthetic_env'], '1')
            request = json.loads(calls[0]['request'])
            self.assertEqual(calls[0]['request'], record['request'])      # the record keeps the request word for word
            self.assertEqual(list(request), ['schema', 'registration_id', 'synthetic', 'project', 'work', 'artifact',
                                             'revision', 'attention', 'origin', 'handed', 'reading'])
            self.assertEqual(request['schema'], 'cairn.instant-registration/v1')
            self.assertIs(request['synthetic'], True)
            self.assertEqual(request['project'], {'id': self.repo_id, 'title': 'proj'})
            work_id = 'work_' + hashlib.sha256(f'{self.repo_id}\ncampaign\n{self.campaign_id}'.encode()).hexdigest()[:32]
            self.assertEqual(request['work'], {'id': work_id, 'title': '실용신안 등록 준비 (provisional, by campaign)'})
            artifact_id = D.artifact_ref(str(self.page_dir.resolve()), 'index.html')['artifact_id']
            self.assertEqual(request['artifact'], {'id': artifact_id, 'title': '실용신안 명세서 v1', 'kind': 'document'})
            self.assertEqual((request['revision']['id'], request['revision']['label']), (manifest['version_id'], 'v1'))
            self.assertEqual(request['attention']['kind'], 'new_result')
            self.assertEqual(request['attention']['id'], C.attention_id(self.repo_id, work_id, artifact_id, 'new_result'))
            self.assertEqual(request['attention']['reason'], 'A new result is ready; please take a look.')
            self.assertIs(request['attention']['stated'], False)       # the default line, not a given `--reason`
            self.assertEqual(request['origin'], {'repository_id': self.repo_id, 'root_id': self.root_id,
                                                 'campaign_id': self.campaign_id, 'cycle_id': 'cyc_' + 'd' * 32,
                                                 'campaign_short': 'patent', 'item': 'spec'})
            self.assertEqual(request['reading'], {'root': 'reading', 'entry': 'index.html', 'include': [
                'assets/doc.css', 'figures/bg.png', 'figures/그림 1.png']})
            self.assertEqual(request['registration_id'], C.registration_id(
                artifact_id, manifest['version_id'], request['attention']['id']))
            self.assertEqual(calls[0]['files'], {row['path']: row['sha256'] for row in manifest['files']})
        again = self.show_page()
        bundle = self.bundle()
        self.assertEqual(again.stdout.splitlines(), [
            'Not for the person (for the agent):',
            f"{bundle['name']} [{bundle['id']}]: 4 files, {D._size(bundle['bytes'])}",
            "  Server self-check: 4/4 files served (the command's own requests, not the person's)",
            '  Browser: no request from the person yet',
            f"  Already received by the Cairn server — 실용신안 명세서 v1 · v1 (sequence {record['sequence']})",
            '  State: handed over, not yet confirmed',
            'Lines for the person — pass on only what follows, as is (`hearting show --status '
            f"{bundle['id']}` later says whether their browser opened the page):",
            '  “실용신안 명세서 v1” (v1) in Cairn artifacts',
        ])
        self.assertEqual(self.rec()['tries'], 1)
        if not self.real:
            self.assertEqual(len(self.calls()), 1)
        self.make_page(self.page_dir, '실용신안 명세서 v2', 'second')
        second = self.show_page()
        self.assertIn('Received by the Cairn server — 실용신안 명세서 v2 · v2 (sequence ', second.stdout)
        record2 = self.rec()
        self.assertNotEqual(record2['version_id'], record['version_id'])
        self.assertNotEqual(record2['registration_id'], record['registration_id'])
        self.assertEqual(record2['attention_id'], record['attention_id'])
        self.assertGreater(record2['sequence'], record['sequence'])
        status = self.run_show('--status')
        self.assertIn('Received by the Cairn server — 실용신안 명세서 v2 · v2', status.stdout)
        self.assertNotIn('Link (laptop file)', status.stdout + second.stdout)
        self.assertEqual(self.ssh_calls(), [])

    def test_a_folder_of_files_is_copied_and_registered_as_one_bundle(self):
        folder = self.work / 'package'
        (folder / 'docs').mkdir(parents=True)
        (folder / 'docs' / 'readme.txt').write_text('Installation notes')
        (folder / 'demo.apk').write_bytes(b'\x00\xffsynthetic APK')
        (folder / '.hidden.html').write_text('private')
        (folder / 'linked.html').symlink_to('demo.apk')
        self.set_show(laptop={'ssh_host': 'laptop', 'dir': '~/agent_delivery'})
        self.set_cairn(laptop_copy='keep')

        for _ in range(2):
            done = self.run_show(str(folder), '--json')
            self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
            bundle = json.loads(done.stdout)['bundle']
            self.assertEqual(bundle['entry'], 'demo.apk')
            self.assertEqual(bundle['files'], 2)
            self.assertEqual(bundle['laptop']['state'], 'arrived')
            self.assertEqual(bundle['cairn']['state'], 'accepted')
            self.assertNotIn('skipped_files', bundle['cairn'])
            self.assertEqual(json.loads(self.rec(folder)['request'])['reading'], {
                'root': 'reading', 'entry': 'demo.apk', 'include': ['docs/readme.txt'],
            })
        copy = self.laptop_home / 'agent_delivery' / 'package'
        for rel in ('demo.apk', 'docs/readme.txt'):
            self.assertEqual((copy / rel).read_bytes(), (folder / rel).read_bytes())
        self.assertFalse((copy / '.hidden.html').exists())
        self.assertFalse((copy / 'linked.html').exists())

    def test_a_single_apk_zip_png_or_pdf_still_registers_by_itself(self):
        folder = self.work / 'downloads'
        folder.mkdir()
        self.set_cairn()
        filenames = ('demo.apk', 'bundle.zip', 'figure.png', 'report.pdf')
        for name in filenames:
            (folder / name).write_bytes(b'\x00\xffsynthetic file')
        for name in filenames:
            with self.subTest(name=name):
                done = self.run_show(str(folder / name), '--json')
                self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
                bundle = json.loads(done.stdout)['bundle']
                self.assertEqual(bundle['cairn']['state'], 'accepted')
                record = next(r for r in self.bundles().values() if r['entry'] == name)
                rid = bundle['cairn']['registration_id']
                request = json.loads(json.loads(self.record_file(rid).read_text())['request'])
                self.assertEqual(record['only'], [name])
                self.assertEqual(request['reading'], {'root': 'reading', 'entry': name, 'include': []})


@unittest.skipUnless(REAL_CLI, "set HEARTING_REQUIRE_CAIRN_CLI=<Cairn's lib/instant/cli.mjs> to run against it")
class RealCliFlowTests(FlowTests):
    real = True


class WaitingTests(CairnRegisterTests):
    """Every failure waits or is kept to fix; the next command tries what waits with the same request."""

    def test_each_failure_waits_or_is_kept_and_the_next_command_receives_the_same_request(self):
        self.set_show(laptop={'ssh_host': 'laptop', 'dir': '~/agent_delivery'})
        self.set_cairn()
        cases = [('usage', 'fix', '--root needs an existing folder', 1),
                 ('rejected', 'fix', 'reading.entry is not in reading.root', 1),
                 ('hang', 'pending', 'no answer in time', 1),
                 ('busy', 'pending', 'the Cairn server is busy', 3),
                 ('error', 'pending', 'the registration command failed', 1),
                 ('silent', 'pending', 'the answer could not be read', 1),
                 ('broken', 'pending', 'the answer could not be read', 1),
                 ('other-id', 'pending', 'the answer named another registration', 1),
                 ('zero', 'pending', 'the answer could not be read', 1),
                 ('junk', 'pending', 'the answer could not be read', 1),
                 ('deep', 'pending', 'the answer could not be read', 1)]
        pages, first_request = {}, {}
        for mode, state, words, tries in cases:
            page = self.make_page(self.reports / 'research' / f'page-{mode}', f'Page {mode}', mode)
            self.set_modes(mode)
            before = len(self.calls())
            done = self.show_page(page, limit=2.5 if mode == 'hang' else 8.0, sweep=3.5 if mode == 'hang' else 20.0)
            record = self.rec(page)
            self.assertEqual(record['state'], state, (mode, done.stdout))
            mine = [c for c in self.calls()[before:] if json.loads(c['request'])['registration_id']
                    == record['registration_id']]
            self.assertEqual(len(mine), tries, mode)
            first_request[record['registration_id']] = (mine[0]['request'], mine[0]['files'])
            if state == 'pending':
                self.assertIn(f'Cairn registration waiting (v1) — {words}. Tried again at the next `hearting show`', done.stdout)
            else:
                self.assertIn(f'Cairn registration refused (v1) — {words}. Fix it, then hand this page over again to register it',
                              done.stdout)
            self.assertIn(record['registration_id'], self.pending())    # the data is kept either way
            pages[mode] = (page, record['registration_id'])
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
            if mode in ('usage', 'rejected'):
                self.assertEqual(self.rec(page)['state'], 'fix')
                self.assertIn(rid, self.pending())
            else:
                self.assertEqual(self.rec(page)['state'], 'accepted', mode)
                self.assertNotIn(rid, self.pending())
                self.assertIn(f'Received by the Cairn server — Page {mode} · v1', status.stdout)
        self.assertIn('Cairn registration refused (v1) — reading.entry is not in reading.root. Fix it', status.stdout)
        self.assertEqual(self.info(pages['usage'][0])['reason'], '--root needs an existing folder')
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

    def test_two_hand_overs_at_once_send_the_version_once(self):
        self.set_cairn()
        self.set_modes('slow')
        launch = [sys.executable, '-c', LAUNCH, str(HERE), '8', '20', 'ok', str(self.page_dir / 'index.html')]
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
        self.assertIn('Cairn registration waiting (v1) — the registration command could not be started', done.stdout)
        self.assertEqual(self.rec()['state'], 'pending')
        done = self.run_show('--status')
        self.assertIn('Received by the Cairn server — 실용신안 명세서 v1 · v1', done.stdout)

    def test_the_recorded_node_runs_registration_with_no_node_on_path(self):
        self.set_cairn()
        env_bin = self.base / 'python-only'
        env_bin.mkdir()
        (env_bin / 'python3').symlink_to(sys.executable)
        data = self.base / 'data'
        node_record = data / 'hearting' / 'session-shell' / 'node'
        node_record.parent.mkdir(parents=True)
        node_record.write_text(str(self.bin / 'node') + '\n')
        self.assertIsNone(shutil.which('node', path=str(env_bin)))

        receipt = self.json_show(extra={'PATH': str(env_bin), 'XDG_DATA_HOME': str(data)})
        self.assertEqual(receipt['bundle']['cairn']['state'], 'accepted')
        self.assertEqual(self.calls()[0]['argv'][1], 'register')
        self.assertEqual(self.rec()['sequence'], 1)

    def test_a_new_hand_over_goes_before_what_waits_and_a_changed_source_leaves_the_copy(self):
        self.set_cairn()
        self.set_modes('error')
        self.show_page()
        rid = self.pointer()['registration_id']
        sent = self.calls()[0]
        (self.page_dir / 'index.html').write_text(PAGE.format(title='changed meanwhile', body='other'), encoding='utf-8')
        (self.page_dir / 'figures' / '그림 1.png').write_bytes(b'other bytes')
        self.set_modes('stored')
        other = self.make_page(self.reports / 'research' / 'other', 'Another page', 'x')
        done = self.show_page(other)
        order = [json.loads(c['request'])['registration_id'] for c in self.calls()[1:]]
        self.assertEqual(order, [self.pointer(other)['registration_id'], rid])     # the new one first
        retried = [c for c in self.calls()[1:] if json.loads(c['request'])['registration_id'] == rid]
        self.assertEqual((retried[0]['request'], retried[0]['files']), (sent['request'], sent['files']))
        lines = done.stdout.splitlines()
        own = '  Received by the Cairn server — Another page · v1 (sequence 1)'
        earlier = f'  {self.page_name()} · v1 — received (sequence 2)'      # apart, named, after the page's block
        self.assertLess(lines.index(own), lines.index('1 Cairn registration that was waiting from before:'))
        rest, person = self.blocks(done.stdout)
        self.assertEqual(rest[-1], earlier)
        self.assertEqual(person, ['  “Another page” (v1) in Cairn artifacts, under ‘건넨 것’ (handed over)'])
        self.assertEqual(json.loads(self.record_file(rid).read_text())['state'], 'accepted')
        self.assertEqual(self.pending(), [])

    def test_a_waiting_copy_that_really_differs_is_not_sent_as_that_version(self):
        self.set_cairn()
        self.set_modes('error')
        self.show_page()
        rid = self.pointer()['registration_id']
        (self.pending_folder(rid) / 'reading' / 'figures' / 'bg.png').write_bytes(b'tampered')
        self.set_modes('stored')
        before = len(self.calls())
        status = self.run_show('--status')
        self.assertEqual(len(self.calls()), before)
        self.assertIn('Not registered on Cairn (v1) — the waiting copy no longer matches', status.stdout)
        done = self.show_page()             # handing it over again makes the copy anew, with the same request
        self.assertIn('Received by the Cairn server — 실용신안 명세서 v1 · v1', done.stdout)
        self.assertEqual(self.calls()[-1]['files']['figures/bg.png'], hashlib.sha256(b'\x89PNG-bg').hexdigest())
        self.assertEqual(self.calls()[-1]['request'], self.calls()[0]['request'])

    def test_one_stuck_registration_never_starves_the_others(self):
        self.set_cairn()
        self.set_modes('error')
        self.show_page(self.make_page(self.reports / 'research' / 'old', 'OLD-HANGS', 'o'))
        self.show_page(self.make_page(self.reports / 'research' / 'new', 'NEWER', 'n'))
        self.set_modes('hang')
        sent = []
        for _ in range(2):          # each `--status` has room for one stuck call
            before = len(self.calls())
            self.run_show('--status', limit=2.0, sweep=4.0)
            sent += [json.loads(c['request'])['artifact']['title'] for c in self.calls()[before:]]
        self.assertEqual(sorted(sent), ['NEWER', 'OLD-HANGS'])     # least recently tried first: both get their turn

    def test_a_child_left_holding_the_output_never_stretches_the_time_limit(self):
        self.set_cairn()
        self.set_modes('daemon')
        started = time.monotonic()
        done = self.show_page(limit=3.0)
        self.assertLess(time.monotonic() - started, 12)
        self.assertIn('Received by the Cairn server — 실용신안 명세서 v1 · v1', done.stdout)   # it answered in time
        self.set_modes('daemon-hang')
        page = self.make_page(self.reports / 'research' / 'hang', 'Hangs', 'h')
        started = time.monotonic()
        done = self.show_page(page, limit=3.0)
        self.assertLess(time.monotonic() - started, 15)
        self.assertIn('Cairn registration waiting (v1) — no answer in time', done.stdout)


class StateTests(CairnRegisterTests):
    """One record per registration is the only truth; it moves forward only and is never moved or restarted."""

    def test_a_receipt_is_never_turned_back_into_waiting_by_another_command(self):
        self.set_cairn()
        self.set_modes('error')
        one = self.make_page(self.reports / 'research' / 'one', 'ITEM-ONE', '1')
        two = self.make_page(self.reports / 'research' / 'two', 'ITEM-TWO', '2')
        self.show_page(one)
        self.show_page(two)
        self.set_modes('slow')
        launch = [sys.executable, '-c', LAUNCH, str(HERE), '8', '20', 'ok', '--status']
        first = subprocess.Popen(launch, cwd=self.base, env=self.env, stdout=subprocess.PIPE, text=True)
        time.sleep(0.8)
        second = subprocess.Popen(launch, cwd=self.base, env=self.env, stdout=subprocess.PIPE, text=True)
        first.communicate(timeout=60)
        second.communicate(timeout=60)
        for page in (one, two):
            self.assertEqual(self.rec(page)['state'], 'accepted')
            self.assertEqual(self.info(page)['state'], 'accepted')
        later = self.run_show('--status')
        self.assertIn('Received by the Cairn server — ITEM-ONE · v1', later.stdout)
        self.assertIn('Received by the Cairn server — ITEM-TWO · v1', later.stdout)
        self.assertNotIn('another command is sending', later.stdout)
        self.assertNotIn('held', json.dumps([self.rec(one), self.rec(two)]))

    def test_a_command_stopped_during_the_call_still_shows_the_receipt_later(self):
        self.set_cairn()
        self.set_modes('slow stored')
        launch = [sys.executable, '-c', LAUNCH, str(HERE), '8', '20', 'ok', str(self.page_dir / 'index.html')]
        process = subprocess.Popen(launch, cwd=self.base, env=self.env, stdout=subprocess.DEVNULL,
                                   stderr=subprocess.DEVNULL)
        deadline = time.monotonic() + 30
        while not self.calls() and time.monotonic() < deadline:
            time.sleep(0.05)
        time.sleep(0.3)
        process.kill()
        process.wait()
        time.sleep(1.5)
        self.assertEqual(self.info()['state'], 'pending')
        status = self.run_show('--status')
        self.assertIn('Received by the Cairn server — 실용신안 명세서 v1 · v1', status.stdout)
        again = self.run_show('--status')
        self.assertIn('Received by the Cairn server — 실용신안 명세서 v1 · v1', again.stdout)

    @unittest.skipIf(ROOT, 'permissions do not stop root')
    def test_an_unreadable_record_waits_and_is_never_moved_or_restarted(self):
        self.set_cairn()
        self.set_modes('error')
        self.show_page()
        rid = self.pointer()['registration_id']
        path = self.record_file(rid)
        before = path.read_bytes()
        path.chmod(0)
        self.addCleanup(path.chmod, 0o600)
        self.set_modes('stored')
        status = self.run_show('--status')
        self.assertEqual(status.returncode, 0)
        self.assertEqual(self.blocks(status.stdout)[0][-1], '1 Cairn record or waiting copy could not be read or written '
                         'now; left as it is and read again at the next `hearting show`')     # its own line, no group
        self.assertNotIn('waiting from before', status.stdout)
        self.assertIn('Cairn registration waiting — the registration record could not be read or written', status.stdout)
        self.assertEqual(len(self.calls()), 1)
        self.assertEqual(sorted(p.name for p in path.parent.iterdir() if not p.name.startswith('.')), [path.name])
        self.assertIn(rid, self.pending())
        path.chmod(0o600)
        self.assertEqual(path.read_bytes(), before)
        status = self.run_show('--status')
        self.assertIn('Received by the Cairn server — 실용신안 명세서 v1 · v1', status.stdout)
        self.assertEqual(self.calls()[-1]['request'], self.calls()[0]['request'])

    @unittest.skipIf(ROOT, 'permissions do not stop root')
    def test_a_received_version_is_never_sent_again_with_another_request(self):
        self.set_cairn()
        self.show_page()
        path = self.record_file(self.pointer()['registration_id'])
        path.chmod(0)
        self.addCleanup(path.chmod, 0o600)
        time.sleep(1.1)
        done = self.show_page()
        self.assertEqual(len(self.calls()), 1)          # deferred, not remade with another first-seen time
        self.assertIn('the registration record could not be read or written', done.stdout)
        path.chmod(0o600)
        path.write_text('{broken')                      # broken, with no waiting copy left to rebuild it from
        done = self.show_page()
        self.assertEqual(len(self.calls()), 1)
        self.assertEqual(path.read_text(), '{broken')   # kept as it is
        self.assertIn('the registration record could not be read or written', done.stdout)

    def test_a_broken_record_is_rebuilt_from_its_waiting_copy(self):
        self.set_cairn()
        self.set_modes('error')
        self.show_page()
        record = self.rec()
        self.record_file(record['registration_id']).write_text('not json')
        self.set_modes('stored')
        status = self.run_show('--status')
        self.assertIn('Received by the Cairn server — 실용신안 명세서 v1 · v1', status.stdout)
        self.assertEqual(self.calls()[-1]['request'], record['request'])
        rebuilt = self.rec()
        self.assertEqual((rebuilt['state'], rebuilt['label'], rebuilt['created_at'], rebuilt['request']),
                         ('accepted', record['label'], record['created_at'], record['request']))

    @unittest.skipIf(ROOT, 'permissions do not stop root')
    def test_labels_come_from_the_records_and_are_never_counted_again(self):
        self.set_cairn()
        self.show_page()
        first = self.rec()
        self.make_page(self.page_dir, '실용신안 명세서 v2', 'second')
        self.show_page()
        second = self.rec()
        self.assertEqual((first['label'], second['label']), ('v1', 'v2'))
        path = self.record_file(first['registration_id'])
        path.chmod(0)
        self.addCleanup(path.chmod, 0o600)
        self.make_page(self.page_dir, '실용신안 명세서 v3', 'third')
        done = self.show_page()             # a new version while a version's label cannot be read: deferred
        self.assertIn('the registration record could not be read or written', done.stdout)
        self.assertEqual(len(self.calls()), 2)
        self.make_page(self.page_dir, '실용신안 명세서 v2', 'second')
        self.assertIn('Already received by the Cairn server — 실용신안 명세서 v2 · v2', self.show_page().stdout)
        path.chmod(0o600)
        self.make_page(self.page_dir, '실용신안 명세서 v3', 'third')
        self.assertIn('Received by the Cairn server — 실용신안 명세서 v3 · v3', self.show_page().stdout)
        self.assertEqual(json.loads(self.calls()[-1]['request'])['revision']['label'], 'v3')

    def versions(self) -> list[tuple[str, str]]:
        """(label, created_at) of each version of the page's artifact, in label order."""
        artifact = self.pointer()['artifact_id']
        rows = {(json.loads(p.read_text())['label'], json.loads(p.read_text())['created_at'])
                for p in (self.show_state() / 'cairn' / 'records' / C.artifact_key(artifact)).glob('*/*.json')}
        return sorted(rows, key=lambda row: int(row[0][1:]))

    def test_two_versions_in_the_same_millisecond_get_rising_times(self):
        self.set_cairn()
        clock = 'clock:1797400000123'
        self.show_page(disk=clock)
        self.make_page(self.page_dir, '실용신안 명세서 v2', 'second')
        self.show_page(disk=clock)
        self.assertEqual(self.versions(), [('v1', '2026-12-16T05:46:40.123Z'), ('v2', '2026-12-16T05:46:40.124Z')])
        sent = [json.loads(c['request'])['revision'] for c in self.calls()]
        self.assertEqual([(r['label'], r['created_at']) for r in sent], self.versions())

    def test_a_clock_set_back_never_puts_a_new_version_before_the_last(self):
        self.set_cairn()
        self.show_page(disk='clock:1797400000500')
        self.make_page(self.page_dir, '실용신안 명세서 v2', 'second')
        self.show_page(disk='clock:1797399940000')          # a minute earlier
        self.make_page(self.page_dir, '실용신안 명세서 v3', 'third')
        self.show_page(disk='clock:1797400100000')          # and later again
        self.assertEqual(self.versions(), [('v1', '2026-12-16T05:46:40.500Z'), ('v2', '2026-12-16T05:46:40.501Z'),
                                           ('v3', '2026-12-16T05:48:20.000Z')])
        times = [C._ms(created_at) for _, created_at in self.versions()]
        self.assertEqual(times, sorted(set(times)))

    def test_a_waiting_v1_sent_after_v2_keeps_its_first_label_and_time(self):
        self.set_cairn()
        self.set_modes('error')
        self.show_page(disk='clock:1797400000000')           # v1 waits
        v1 = self.rec()
        self.make_page(self.page_dir, '실용신안 명세서 v2', 'second')
        self.set_modes('stored')
        done = self.show_page(disk='clock:1797400000000')    # v2 goes first, then v1
        v2 = self.rec()
        calls = [json.loads(c['request']) for c in self.calls()]
        self.assertEqual([(r['registration_id'], r['revision']['label']) for r in calls],
                         [(v1['registration_id'], 'v1'), (v2['registration_id'], 'v2'), (v1['registration_id'], 'v1')])
        self.assertEqual(self.calls()[2]['request'], self.calls()[0]['request'])     # word for word
        self.assertEqual((calls[0]['revision']['created_at'], calls[1]['revision']['created_at']),
                         ('2026-12-16T05:46:40.000Z', '2026-12-16T05:46:40.001Z'))
        self.assertEqual(calls[2]['revision'], calls[0]['revision'])
        self.assertIn('  Received by the Cairn server — 실용신안 명세서 v2 · v2 (sequence 1)', done.stdout.splitlines())
        self.assertEqual(self.blocks(done.stdout)[0][-2:], ['1 Cairn registration that was waiting from before:',
                                                            f'  {self.page_name()} · v1 — received (sequence 2)'])

    def test_received_stays_received_and_refused_stays_until_handed_over_again(self):
        self.set_cairn()
        self.show_page()
        refused = self.make_page(self.reports / 'research' / 'refused', 'REFUSED', 'r')
        self.set_modes('rejected')
        self.show_page(refused)
        self.set_modes('stored')
        before = len(self.calls())
        self.run_show('--status')
        self.run_show('--status')
        self.assertEqual(len(self.calls()), before)     # neither is sent by itself
        self.assertEqual((self.rec()['state'], self.rec(refused)['state']), ('accepted', 'fix'))
        self.assertIn('Received by the Cairn server — REFUSED · v1', self.show_page(refused).stdout)


class BoundaryTests(CairnRegisterTests):
    """No setting, an unusable setting, test pages, what never leaves, and nothing that fails the command."""

    def test_without_the_setting_the_hand_over_and_laptop_copy_are_as_before(self):
        self.set_show(laptop={'ssh_host': 'laptop', 'dir': '~/agent_delivery'})
        done = self.show_page(None, '--ask', 'review', '--reason', 'look at claim 2', '--kind', 'drawing')
        self.assertTrue(self.ssh_calls())
        self.assertIn('Laptop: arrival confirmed', done.stdout)
        self.assertNotIn('Cairn', done.stdout)
        self.assertFalse((self.show_state() / 'cairn').exists())
        self.assertEqual(self.calls(), [])
        record = self.bundle()
        self.assertNotIn('cairn', record)
        self.assertEqual(record['asked'], {'ask': 'review', 'reason': 'look at claim 2', 'kind': 'drawing'})
        data = json.loads(self.run_show('--status', '--json').stdout)
        self.assertNotIn('cairn', data)
        self.assertNotIn('cairn', data['bundles'][0])
        plain = self.show_page()
        self.assertNotIn('asked', self.bundle())
        self.assertNotIn('Cairn', plain.stdout + self.run_show('--status').stdout)
        # A reason that is not UTF-8 is written safely, with or without a setting.
        odd = self.show_page(None, '--reason', os.fsdecode(b'bad \xff byte'))
        self.assertIn('Link (laptop file)', odd.stdout)
        self.assertEqual(self.bundle()['asked'], {'reason': 'bad ? byte'})

    def test_an_unusable_setting_hands_over_at_the_address_and_leaves_what_waits(self):
        self.set_show(laptop={'ssh_host': 'laptop', 'dir': '~/agent_delivery'})
        self.set_cairn()
        self.set_modes('error')
        self.show_page()
        rid = self.pointer()['registration_id']
        kept = sorted((p.relative_to(self.show_state()), p.read_bytes()) for p in
                      self.pending_folder(rid).rglob('*') if p.is_file())
        other = self.make_page(self.reports / 'research' / 'other', 'Another page', 'x')
        path = self.config / 'hearting' / 'cairn-register.json'
        for text, words in ((json.dumps({'schema_version': 1, 'cli_path': self.cli}), '"server_root" is missing'),
                            (json.dumps({'schema_version': 1, 'cli_path': str(self.base / 'gone.mjs'),
                                         'server_root': str(self.server_root)}), '"cli_path" is not a file'),
                            (json.dumps({'schema_version': 1, 'cli_path': str(self.base),
                                         'server_root': str(self.server_root)}), '"cli_path" is not a file')):
            self.set_cairn(text)
            self.set_modes('stored')
            done = self.show_page(other)
            self.assertIn(f'Cairn setting error — {words} ({path}). Nothing is registered', done.stdout)
            self.assertIn('  State: ', done.stdout)
            self.assertNotRegex(done.stdout, r'localhost|127\.0\.0\.1')
            self.assertEqual(len(self.calls()), 1)
            self.assertEqual(self.ssh_calls(), [])
        self.assertEqual(kept, sorted((p.relative_to(self.show_state()), p.read_bytes()) for p in
                                      self.pending_folder(rid).rglob('*') if p.is_file()))
        data = json.loads(self.run_show('--status', '--json').stdout)
        self.assertEqual((data['cairn']['setting'], data['cairn']['problem']), ('invalid', 'cli-missing'))
        self.assertEqual(len(self.calls()), 1)

    def scratch_folder(self) -> Path:
        parent = next(root for root in C.index_page.SCRATCH_ROOTS if os.access(root, os.W_OK))
        scratch = Path(tempfile.mkdtemp(prefix='cairn-register-scratch-', dir=parent))
        self.addCleanup(shutil.rmtree, scratch, True)
        return scratch

    def test_a_page_in_a_temporary_folder_is_registered_under_the_project_it_was_called_from(self):
        self.set_cairn()
        scratch = self.scratch_folder()
        page = self.make_page(scratch / 'try', 'A page from a session', 't')
        done = self.show_page(page, cwd=self.work / 'proj')
        self.assertIn('Received by the Cairn server — A page from a session · v1 (sequence 1)', done.stdout)
        [request] = [json.loads(call['request']) for call in self.calls()]
        self.assertEqual(request['project'], {'id': self.repo_id, 'title': 'proj'})
        self.assertEqual(request['origin'], {'repository_id': self.repo_id})       # its own root and work are not known
        self.assertNotIn(str(scratch), self.calls()[0]['request'])
        self.assertEqual(self.bundle(page)['about']['project'], 'proj')
        self.assertEqual(self.bundle(page)['caller'], dict.fromkeys(('folder', 'project'), str((self.work / 'proj').resolve())))
        # Handed over again from the temporary folder itself, which is in no project: still the same registration.
        self.assertIn('Already received by the Cairn server', self.show_page(page, cwd=scratch).stdout)
        self.assertEqual((self.bundle(page)['about']['project'], len(self.calls())), ('proj', 1))
        # A page right under the temporary root, called from a project without an artifact root, then from none.
        for name, cwd, project in (('named', self.work / 'plain', 'plain'), ('nowhere', scratch, 'Outside any project')):
            fd, path = tempfile.mkstemp(prefix='cairn-register-scratch-', suffix='.html', dir=scratch.parent)
            os.close(fd)
            self.addCleanup(os.unlink, path)
            Path(path).write_text(f'<!doctype html><title>{name}</title><h1>x</h1>')
            (self.work / 'plain' / '.git').mkdir(parents=True, exist_ok=True)
            done = self.run_show(path, cwd=cwd)
            self.assertIn(f'Received by the Cairn server — {name} · v1', done.stdout + done.stderr)
            request = json.loads(self.calls()[-1]['request'])
            self.assertEqual(request['project']['title'], project)
            self.assertNotIn('origin', request)

    def test_a_blank_reason_is_the_default_and_a_given_one_is_stated(self):
        self.set_cairn()
        blank = self.make_page(self.reports / 'research' / 'stated-blank', 'Blank reason', 'b')
        self.show_page(blank, '--reason', '   ')
        request = json.loads(self.calls()[-1]['request'])
        self.assertEqual((request['attention']['reason'], request['attention']['stated']),
                         ('A new result is ready; please take a look.', False))
        given = self.make_page(self.reports / 'research' / 'stated-given', 'Given reason', 'g')
        self.show_page(given, '--reason', '  look  closely ')
        request = json.loads(self.calls()[-1]['request'])
        self.assertEqual((request['attention']['reason'], request['attention']['stated']), ('look closely', True))

    def test_a_page_outside_every_root_takes_the_calling_projects_id(self):
        self.set_cairn()
        # A raw-data folder that is a repository of its own, named like the calling project or not (an empty `.git`:
        # the folder names a project, with no ID), and a folder whose name comes from further up.
        for label, parts, own in (('same', ('raw', 'proj'), True), ('different', ('raw', 'other'), True),
                                  ('plain', ('loose',), False)):
            with self.subTest(label):
                raw = self.work.joinpath(f'raw-{label}', *parts)
                if own:
                    (raw / '.git').mkdir(parents=True)
                page = self.make_page(raw / 'data' / label, f'Raw {label}', label)
                done = self.show_page(page, cwd=self.work / 'proj')
                self.assertIn(f'Received by the Cairn server — Raw {label} · v1', done.stdout)
                request = json.loads(self.calls()[-1]['request'])
                self.assertEqual(request['project'], {'id': self.repo_id, 'title': 'proj'})
                self.assertEqual(request['origin'], {'repository_id': self.repo_id})
                self.assertNotIn(str(raw), self.calls()[-1]['request'])

    def test_a_page_outside_every_root_called_without_an_identity_keeps_the_name_from_its_path(self):
        self.set_cairn()
        (self.work / 'plain' / '.git').mkdir(parents=True)
        raw = self.work / 'raw' / 'other'
        (raw / '.git').mkdir(parents=True)
        self.show_page(self.make_page(raw / 'data' / 'page', 'Raw page', 'x'), cwd=self.work / 'plain')
        request = json.loads(self.calls()[-1]['request'])
        self.assertEqual(request['project'], {'id': 'proj_' + C._h('project:other'), 'title': 'other'})
        self.assertNotIn('origin', request)

    def test_a_page_below_an_artifact_root_never_takes_the_calling_projects_id(self):
        self.set_cairn()
        for label, repository in (('identified', 'repo_' + 'e' * 32), ('unidentified', None)):
            with self.subTest(label):
                reports = self.work / label / '.agent_reports'
                if repository:
                    identity = reports / '.runtime' / 'artifact-admission' / 'v1' / 'root-identity.json'
                    identity.parent.mkdir(parents=True)
                    identity.write_text(json.dumps({
                        'schema_version': 1, 'artifact_root_id': 'root_' + 'e' * 32, 'repository_id': repository,
                        'issued_at': '2026-12-16T00:00:00Z', 'producer_contract_version': '1'}))
                page = self.make_page(reports / 'research' / 'note', f'Note {label}', label)
                self.show_page(page, cwd=self.work / 'proj')
                request = json.loads(self.calls()[-1]['request'])
                self.assertEqual(request['project'],
                                 {'id': repository or 'proj_' + C._h('project:' + label), 'title': label})
                self.assertEqual((request.get('origin') or {}).get('repository_id'), repository)

    def test_a_note_from_when_temporary_pages_were_not_registered_reads_as_that(self):
        self.set_cairn()
        self.show_page()
        pointer = self.show_state() / 'cairn' / 'pages' / f"{self.bundle()['token']}.json"
        kept = {key: self.pointer()[key] for key in ('root', 'order')}
        pointer.write_text(json.dumps({**kept, 'unsent': 'scratch'}))
        self.assertIn('  Not registered on Cairn — handed over when pages in temporary folders (/tmp and the like) were not '
                      'registered; hand it over again to register it\n', self.run_show('--status').stdout)

    def test_the_request_and_the_waiting_folder_hold_only_the_sent_files(self):
        self.set_cairn()
        self.set_modes('error')
        self.show_page(None, '--ask', 'select', '--reason', '  로고 시안  셋 중   하나를 골라 주세요 ', '--kind', 'logo')
        rid = self.pointer()['registration_id']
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
        self.assertIs(request['attention']['stated'], True)
        self.assertEqual(request['artifact']['kind'], 'logo')
        self.assertEqual(request['attention']['id'], C.attention_id(
            request['project']['id'], request['work']['id'], request['artifact']['id'], 'select'))
        manifest = json.loads((folder / C.MANIFEST).read_text(encoding='utf-8'))
        self.assertEqual(manifest['version_id'], request['revision']['id'])
        self.assertEqual(manifest['bundle_sha256'][:16], manifest['version_id'])

    def test_a_folder_hand_over_sends_only_what_the_entry_page_reaches(self):
        self.set_cairn()
        arts = self.reports / 'campaigns' / '2026-12-16_2026-12-16-patent' / '2026-12-16_draft' / 'artifacts'
        (arts / 'units' / 'unit').mkdir(parents=True)
        (arts / 'report.md').write_text(f'worktree: {self.work}\n')
        (arts / 'units' / 'unit' / 'review.md').write_text('review notes')
        (arts / 'journal.jsonl').write_text('{"private": 1}\n')
        (arts / 'index.html').write_text('<!doctype html><title>RESULT</title><link rel="stylesheet" href="spec/assets/doc.css">'
                                         '<img src="spec/figures/bg.png"><a href="spec/index.html">spec</a>', encoding='utf-8')
        done = self.run_show(str(arts), '--json')
        self.assertEqual(done.returncode, 0, done.stderr)
        data = json.loads(done.stdout)
        request = json.loads(self.calls()[0]['request'])
        reached = ['index.html', 'spec/assets/doc.css', 'spec/figures/bg.png', 'spec/figures/그림 1.png', 'spec/index.html']
        self.assertEqual(sorted([request['reading']['entry']] + request['reading']['include']), sorted(reached))
        self.assertEqual(request['revision']['id'], D.content_manifest(arts.resolve(), dict.fromkeys(reached, 0))['version_id'])
        for private in ('journal', 'report.md', 'review.md', str(self.work)):
            self.assertNotIn(private, self.calls()[0]['request'])
        skipped = data['bundle']['files'] - len(reached)
        self.assertGreater(skipped, 0)
        self.assertEqual(data['bundle']['cairn']['skipped'], skipped)
        self.assertIn(f'Not sent to Cairn: {skipped} files the entry page does not reach', self.run_show(str(arts)).stdout)

    def test_a_laptop_copy_names_the_apk_left_out_of_the_html_folders_request(self):
        self.set_show(laptop={'ssh_host': 'laptop', 'dir': '~/agent_delivery'})
        self.set_cairn(laptop_copy='keep')
        folder = self.work / 'guide'
        folder.mkdir()
        (folder / 'demo.apk').write_bytes(b'APK')
        entry = folder / 'index.html'
        entry.write_text('<!doctype html><title>Guide</title>')
        text = self.run_show(str(folder))
        self.assertEqual(text.returncode, 0, text.stdout + text.stderr)
        self.assertEqual([line for line in text.stdout.splitlines() if 'demo.apk' in line],
                         ["  Laptop copy files outside the Cairn request — 'demo.apk'"])
        warning = self.run_show(str(folder), '--json')
        self.assertEqual(warning.returncode, 0, warning.stdout + warning.stderr)
        bundle = json.loads(warning.stdout)['bundle']
        self.assertEqual(bundle['laptop']['state'], 'arrived')
        self.assertEqual(bundle['cairn']['skipped_files'], ['demo.apk'])
        self.assertEqual(self.calls()[0]['files'].keys(), {'index.html'})

        entry.write_text('<!doctype html><title>Guide</title><a href="demo.apk">Demo</a>')
        text = self.run_show(str(folder))
        self.assertEqual(text.returncode, 0, text.stdout + text.stderr)
        self.assertNotIn('demo.apk', text.stdout)
        self.assertNotIn('Laptop copy files outside the Cairn request', text.stdout)
        self.assertEqual(self.calls()[-1]['files'].keys(), {'index.html', 'demo.apk'})
        clean = self.run_show(str(folder), '--json')
        self.assertEqual(clean.returncode, 0, clean.stdout + clean.stderr)
        self.assertNotIn('skipped_files', json.loads(clean.stdout)['bundle']['cairn'])

    def test_folder_registration_adds_script_files_and_skips_unsafe_pages(self):
        self.set_cairn()
        folder = self.page_dir
        (folder / 'index.html').write_text('<script>"good.html"; "remote.html"; "missing.html"; "picture.png"</script>')
        (folder / 'good.html').write_text('<link rel="stylesheet" href="dynamic.css"><script src="dep.js"></script>')
        (folder / 'dynamic.css').write_text('body { background: url("background.png") }')
        (folder / 'dep.js').write_text('const image = "nested.png";')
        (folder / 'remote.html').write_text('<link rel="stylesheet" href="https://example.invalid/x.css">')
        (folder / 'missing.html').write_text('<p>valid content</p>')
        for name in ('picture.png', 'nested.png', 'background.png', 'notes.md'):
            (folder / name).write_text(name)
        (folder / 'runs').mkdir()
        (folder / 'runs' / 'big.bin').write_bytes(b'private')
        # The resource disappears after the ordinary folder check, before registration.
        race = ("original = D.check_bundle\n"
                "def check(root, entry, from_page=False):\n"
                "    result = original(root, entry, from_page=from_page)\n"
                "    if not from_page: (root / 'missing.html').write_text('<img src=absent.png>')\n"
                "    return result\n"
                "D.check_bundle = check")
        done = self.run_show(str(folder), '--json', disk='py:' + race)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        request = json.loads(self.calls()[0]['request'])
        self.assertEqual(set([request['reading']['entry']] + request['reading']['include']),
                         {'index.html', 'good.html', 'dep.js', 'dynamic.css', 'background.png', 'nested.png', 'picture.png'})
        self.assertEqual(json.loads(done.stdout)['bundle']['cairn']['state'], 'accepted')

    def test_folder_selection_over_byte_limit_registers_original_and_single_page_is_unchanged(self):
        self.set_cairn()
        folder = self.page_dir
        (folder / 'index.html').write_text('<script>"huge.bin"; "extra.png"</script>')
        with (folder / 'huge.bin').open('wb') as handle:
            handle.truncate((50 << 20) + 1)
        (folder / 'extra.png').write_bytes(b'one')
        done = self.run_show(str(folder), '--json')
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        request = json.loads(self.calls()[0]['request'])
        self.assertEqual([request['reading']['entry']] + request['reading']['include'], ['index.html'])
        self.assertEqual(json.loads(done.stdout)['bundle']['cairn']['state'], 'accepted')
        files = D.check_bundle(folder, 'index.html', from_page=True)[2]
        self.assertEqual(C.reached_files({'source': str(folder), 'entry': 'index.html', 'page': True}, files, D), files)
        single = self.run_show(str(folder / 'index.html'), '--json')
        self.assertEqual(single.returncode, 0, single.stdout + single.stderr)
        self.assertEqual(json.loads(single.stdout)['bundle']['cairn']['state'], 'accepted')
        self.assertEqual(json.loads(self.calls()[-1]['request'])['revision']['id'], request['revision']['id'])

    def test_folder_selection_excludes_unusable_names(self):
        folder = self.page_dir
        (folder / 'index.html').write_text('<script>"unsafe/"</script>')
        unsafe = folder / 'unsafe'
        unsafe.mkdir()
        (unsafe / 'back\\slash.png').write_bytes(b'x')
        (unsafe / 'control\u0085.png').write_bytes(b'x')
        deep = unsafe.joinpath(*(['a' * 130] * 4))
        deep.mkdir(parents=True)
        (deep / 'long.png').write_bytes(b'x')
        files = D._Files(folder, listed=True).sizes
        bundle = {'source': str(folder), 'entry': 'index.html', 'page': False}
        self.assertEqual(set(C.reached_files(bundle, files, D)), {'index.html'})

    def test_the_command_gets_no_database_values_or_tokens(self):
        self.set_cairn()
        self.show_page(extra={'CAIRN_DB_MODE': 'remote', 'DATABASE_URL': 'libsql://example.invalid',
                              'CAIRN_INGEST_TOKEN': 'secret', 'SOME_API_TOKEN': 'secret', 'LC_TIME': 'C'})
        got = self.calls()[0]['env']
        for name in ('CAIRN_DB_MODE', 'DATABASE_URL', 'CAIRN_INGEST_TOKEN', 'SOME_API_TOKEN', 'XDG_STATE_HOME',
                     'FAKE_SSH_LOG', 'HS_TEST_MARKER'):
            self.assertNotIn(name, got)
        for name in ('PATH', 'HOME', 'CAIRN_WORK_HOME_ALLOW_SYNTHETIC', 'LC_TIME'):
            self.assertIn(name, got)

    def test_nothing_on_the_cairn_side_fails_the_command(self):
        self.set_cairn()
        link = '  State: handed over, not yet confirmed'
        # The Cairn folder is a file.
        self.show_state().mkdir(parents=True)
        (self.show_state() / 'cairn').write_text('not a folder')
        done = self.show_page()
        self.assertIn(link, done.stdout)
        self.assertIn('Cairn registration deferred — the registration record could not be read or written. Hand this '
                      'page over again to register it', done.stdout)
        status = self.run_show('--status')
        self.assertEqual(status.returncode, 0, status.stderr)
        self.assertIn(link, status.stdout)
        (self.show_state() / 'cairn').unlink()
        # A full disk wherever a record, pointer or copy is written.
        done = self.show_page(disk='full')
        self.assertIn(link, done.stdout)
        self.assertIn('could not be read or written. Hand this page over again to register it', done.stdout)
        # A deeply nested answer.
        self.set_modes('deep')
        done = self.show_page(self.make_page(self.reports / 'research' / 'deep', 'DEEP', 'd'))
        self.assertIn('Cairn registration waiting (v1) — the answer could not be read', done.stdout)
        # A reason that is not UTF-8.
        self.set_modes('stored')
        done = self.show_page(self.make_page(self.reports / 'research' / 'odd', 'ODD', 'o'), '--reason',
                              os.fsdecode(b'bad \xff byte'))
        self.assertIn('Received by the Cairn server — ODD · v1', done.stdout)
        odd = [json.loads(c['request']) for c in self.calls() if json.loads(c['request'])['artifact']['title'] == 'ODD']
        self.assertEqual((odd[0]['attention']['reason'], odd[0]['attention']['stated']), ('bad ? byte', True))
        if not ROOT:        # a records folder that cannot be written
            records = self.show_state() / 'cairn' / 'records'
            records.chmod(0o500)
            self.addCleanup(records.chmod, 0o700)
            done = self.show_page(self.make_page(self.reports / 'research' / 'ro', 'READONLY', 'r'))
            self.assertIn(link, done.stdout)
            self.assertIn('could not be read or written. Hand this page over again to register it', done.stdout)
            records.chmod(0o700)
        # Something that is not even an OS error, in the middle of a hand-over and of what waits.
        with mock.patch.object(C.Turn, '_hand_over', side_effect=RecursionError('deep')), \
                mock.patch.object(C.Turn, '_sweep', side_effect=ValueError('odd')), \
                mock.patch.dict(os.environ, {'XDG_CONFIG_HOME': str(self.config), 'XDG_STATE_HOME': str(self.state)}):
            turn = C.Turn(self.show_state(), D._translator())
            turn.hand_over(self.bundle(), self.page_dir, {}, {}, D)
            self.assertEqual(turn.info(self.bundle())['reason'], 'deferred-error')
            self.assertEqual(turn.failed, 'ValueError')
            self.assertEqual(turn.tail_lines(), ['Trying earlier Cairn registrations again stopped on an error; tried '
                                                 'again at the next `hearting show`'])

    def test_tidying_keeps_records_and_what_still_waits(self):
        self.set_cairn()
        self.set_modes('rejected')
        refused = self.make_page(self.reports / 'research' / 'refused', 'REFUSED', 'r')
        self.show_page(refused)
        self.set_modes('error')
        self.show_page()
        refused_rid, waiting_rid = self.pointer(refused)['registration_id'], self.pointer()['registration_id']
        old = time.time() - 8 * 86400
        for rid in (refused_rid, waiting_rid):
            os.utime(self.pending_folder(rid), (old, old))
        half = self.pending_folder('.tmp-hreg_x-1234')
        half.mkdir()
        os.utime(half, (time.time() - 2 * 86400,) * 2)
        fresh = self.pending_folder('.tmp-hreg_y-5678')
        fresh.mkdir()
        self.run_show('--status')
        self.assertFalse(self.pending_folder(refused_rid).exists())      # refused, a week old: its copy goes
        self.assertTrue(self.pending_folder(waiting_rid).exists())       # waiting: never tidied
        self.assertFalse(half.exists())
        self.assertTrue(fresh.exists())
        self.assertTrue(self.record_file(refused_rid).exists())          # the record and its request stay
        self.assertEqual(json.loads(self.record_file(refused_rid).read_text())['state'], 'fix')
        self.set_modes('stored')
        self.assertIn('Received by the Cairn server — REFUSED · v1', self.show_page(refused).stdout)

    def test_json_and_korean_lines_say_the_same(self):
        self.set_cairn()
        data = json.loads(self.run_show(str(self.page_dir / 'index.html'), '--json', '--ask', 'review').stdout)
        cairn = data['bundle']['cairn']
        self.assertEqual((cairn['state'], cairn['label'], cairn['sequence'], cairn['attention']),
                         ('accepted', 'v1', 1, 'review'))
        self.assertIsNone(data['bundle']['laptop'])
        self.assertEqual((data['cairn']['setting'], data['cairn']['retried'], data['cairn']['deferred']),
                         ('valid', [], 0))
        status = json.loads(self.run_show('--status', '--json').stdout)
        self.assertEqual(status['bundles'][0]['cairn']['registration_id'], cairn['registration_id'])
        ko = self.run_show('--status', extra={'FLEET_NOW_LANG': 'ko'})
        self.assertIn('케언 서버에 접수됨 — 실용신안 명세서 v1 · v1(순번 1)', ko.stdout)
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
        same = self.show_page(None, '--ask', 'review', '--reason', 'check claim 1')
        self.assertNotIn('not taken in', same.stdout)
        self.assertNotIn('not taken in', self.show_page(None, '--ask', 'review').stdout)
        self.assertEqual(len(self.calls()), 1)
        self.assertEqual((json.loads(first)['attention']['reason'], json.loads(first)['attention']['stated']),
                         ('check claim 1', True))
        self.assertEqual(self.rec()['request'], first)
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
        waiting_rid = self.pointer(waiting)['registration_id']
        other_root = self.base / 'cairn-server-2'
        other_root.mkdir()
        self.set_cairn(server_root=str(other_root))
        self.set_modes('stored')
        before = len(self.calls())
        status = self.run_show('--status')
        self.assertEqual(len(self.calls()), before)
        self.assertIn(waiting_rid, self.pending())
        self.assertNotIn('Received by the Cairn server — 실용신안 명세서', status.stdout)
        done = self.show_page()
        self.assertIn('Received by the Cairn server — 실용신안 명세서 v1 · v1 (sequence 1)', done.stdout)
        self.assertEqual(self.calls()[-1]['argv'][3], str(other_root))
        rid = self.pointer()['registration_id']
        self.assertEqual(json.loads(self.record_file(rid, other_root).read_text())['state'], 'accepted')
        self.assertEqual(json.loads(self.record_file(rid).read_text())['state'], 'accepted')
        self.assertIn(waiting_rid, self.pending())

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
        self.set_modes('slow')
        root = self.base / 'elsewhere' / '.agent_reports'
        root.mkdir(parents=True)
        child = self.spawn_refresh(root, self.env)
        deadline = time.monotonic() + 30
        while len(self.calls()) < 2 and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertEqual(len(self.calls()), 2)
        self.assertTrue((root / 'README.md').is_file())
        fd = os.open(root / '.runtime' / 'artifact-entrance-refresh.lock', os.O_RDWR)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        finally:
            os.close(fd)
        self.assertEqual(child.wait(timeout=30), 0)
        self.assertEqual(self.calls()[1]['request'], self.calls()[0]['request'])
        self.assertEqual(self.rec()['state'], 'accepted')
        self.assertEqual(self.info()['state'], 'accepted')
        self.assertEqual(self.pending(), [])

    def test_without_a_setting_or_anything_waiting_the_turn_is_one_check(self):
        probe = ('import sys; sys.path.insert(0, sys.argv[1]); import artifact_entrance as e; '
                 'e._retry_cairn_registrations(); print("page_delivery" in sys.modules)')
        run = lambda: subprocess.run([sys.executable, '-c', probe, str(HERE)], env=self.env, capture_output=True,  # noqa: E731
                                     text=True, timeout=60).stdout.strip()
        self.assertEqual(run(), 'False')
        self.set_cairn()
        self.assertEqual(run(), 'False')
        self.set_modes('error')
        self.show_page()
        self.set_modes('stored')
        self.assertEqual(run(), 'False')          # tried without loading `hearting show`
        self.assertEqual(len(self.calls()), 2)
        self.assertEqual(self.rec()['state'], 'accepted')

    def test_a_worker_seeing_other_folders_touches_nothing_here(self):
        self.set_cairn()
        self.set_modes('error')
        self.show_page()
        rid = self.pointer()['registration_id']
        self.set_modes('stored')
        masked = {**self.env, 'XDG_STATE_HOME': str(self.base / 'masked-state'),
                  'XDG_CONFIG_HOME': str(self.base / 'masked-config')}
        root = self.base / 'elsewhere' / '.agent_reports'
        root.mkdir(parents=True)
        self.assertEqual(self.spawn_refresh(root, masked).wait(timeout=30), 0)
        self.assertEqual(len(self.calls()), 1)
        self.assertIn(rid, self.pending())
        self.assertFalse((self.base / 'masked-state' / 'hearting' / 'show' / 'cairn').exists())



class ThisHandOverTests(CairnRegisterTests):
    """A hand-over's line comes only from the record of its own version and request, never an earlier receipt."""

    RECEIVED = ('Received by the Cairn server', 'Already received by the Cairn server', '케언 서버에')

    def received_v1_then_changed(self):
        self.set_cairn()
        self.assertIn('Received by the Cairn server — 실용신안 명세서 v1 · v1 (sequence 1)', self.show_page().stdout)
        self.make_page(self.page_dir, '실용신안 명세서 v2', 'second')

    def assert_not_received(self, done, data=None):
        for words in self.RECEIVED:
            self.assertNotIn(words, done.stdout)
        if data is not None:
            self.assertNotEqual(data['bundle']['cairn']['state'], 'accepted')
            self.assertNotIn('sequence', data['bundle']['cairn'])

    @unittest.skipIf(ROOT, 'permissions do not stop root')
    def test_v1_received_then_v2_failing_is_never_answered_by_v1(self):
        self.received_v1_then_changed()
        records = self.record_file(self.pointer()['registration_id']).parent
        records.chmod(0o500)        # no record of v2 can be written: nothing of v2 is recorded
        self.addCleanup(records.chmod, 0o700)
        done = self.show_page()
        data = self.json_show()
        self.assert_not_received(done, data)
        v2 = D.content_manifest(self.page_dir.resolve(), dict.fromkeys(
            ['index.html', 'assets/doc.css', 'figures/bg.png', 'figures/그림 1.png'], 0))['version_id']
        self.assertEqual((data['bundle']['cairn']['state'], data['bundle']['cairn']['version_id']), ('deferred', v2))
        self.assertIn('  Cairn registration deferred — the registration record could not be read or written. Hand this '
                      'page over again to register it', done.stdout.splitlines())
        ko = self.show_page(extra={'FLEET_NOW_LANG': 'ko'})
        self.assertIn('  케언 등록 미룸 — 등록 기록을 읽거나 쓰지 못함. 이 페이지를 다시 건네면 등록', ko.stdout.splitlines())
        self.assertEqual(len(self.calls()), 1)
        # `--status` names the page's last hand-over (v2), which has no record: hand it over again.
        status = self.run_show('--status').stdout
        self.assertIn('  Not registered on Cairn — no registration record; hand it over again to register it', status)
        self.assertNotIn('Received', status)
        records.chmod(0o700)
        done = self.show_page()
        self.assertIn('Received by the Cairn server — 실용신안 명세서 v2 · v2 (sequence 2)', done.stdout)
        self.assertNotIn('not noted here', self.run_show('--status').stdout)

    def test_any_fault_before_v2_is_recorded_says_hand_it_over_again(self):
        self.received_v1_then_changed()
        cases = (
            ('any error before the version is worked out',
             "def boom(*a, **k):\n    raise RuntimeError('x')\nC.placement = boom", 'the registration step stopped on an error'),
            ('a record that cannot be written',
             "def write(self, record, **kw):\n    raise C.Deferred('record')\nC.Store.write = write",
             'the registration record could not be read or written'))
        for name, code, words in cases:
            with self.subTest(name):
                done = self.show_page(disk='py:' + code)
                data = self.json_show(disk='py:' + code)
                self.assert_not_received(done, data)
                self.assertIn(f'Cairn registration deferred — {words}. Hand this page over again to register it',
                              done.stdout)
                self.assertNotIn('Tried again at the next', done.stdout)
                self.assertEqual(data['bundle']['cairn']['state'], 'deferred')
        self.assertEqual(len(self.calls()), 1)
        # The same v1 with another --ask: another request, never answered by the first one's receipt.
        self.make_page(self.page_dir, '실용신안 명세서 v1', 'first')
        point = "def write(self, record, **kw):\n    raise C.Deferred('record')\nC.Store.write = write"
        done = self.show_page(None, '--ask', 'approve', disk='py:' + point)
        self.assert_not_received(done, self.json_show(None, '--ask', 'approve', disk='py:' + point))
        self.assertIn('Cairn registration deferred — the registration record could not be read or written', done.stdout)
        self.assertEqual(len(self.calls()), 1)
        done = self.show_page(None, '--ask', 'approve')
        self.assertIn('Received by the Cairn server — 실용신안 명세서 v1 · v1 (sequence 2)', done.stdout)
        self.assertEqual(json.loads(self.calls()[-1]['request'])['attention']['kind'], 'approve')

    def test_v2_waiting_in_the_queue_says_the_next_show_tries_again(self):
        self.received_v1_then_changed()
        self.set_modes('error')
        done = self.show_page()
        self.assert_not_received(done)
        self.assertIn('Cairn registration waiting (v2) — the registration command failed. Tried again at the next '
                      '`hearting show`', done.stdout)
        ko = self.run_show('--status', extra={'FLEET_NOW_LANG': 'ko'})
        self.assertIn('케언 등록 대기(v2) — 등록 명령이 실패함. 다음 `hearting show` 때 다시 시도', ko.stdout)
        self.set_modes('stored')
        status = self.run_show('--status')
        self.assertIn('Received by the Cairn server — 실용신안 명세서 v2 · v2 (sequence 2)', status.stdout)

    def test_the_line_is_checked_against_this_hand_overs_version_and_request(self):
        self.set_cairn()
        self.show_page()
        record = self.rec()
        with mock.patch.dict(os.environ, {'XDG_CONFIG_HOME': str(self.config), 'XDG_STATE_HOME': str(self.state)}):
            turn = C.Turn(self.show_state(), D._translator())
        same = {'rid': record['registration_id'], 'artifact_id': record['artifact_id'],
                'version_id': record['version_id'], 'attention_id': record['attention_id']}
        self.assertEqual((turn._answer(same)['state'], turn._answer(same)['again']), ('accepted', True))
        self.assertNotIn('again', turn._answer({**same, 'took': True}))
        for other in ({**same, 'version_id': 'another'}, {**same, 'attention_id': 'att_other'}, {**same, 'rid': None},
                      {'reason': 'deferred-error'}, {}):
            self.assertEqual(turn._answer(other)['state'], 'deferred', other)
        # A record under this ID that names another version is not this hand-over's either.
        self.record_file(record['registration_id']).write_text(json.dumps({**record, 'version_id': 'another'}))
        self.assertEqual(turn._answer(same)['state'], 'deferred')


class OneWriterTests(CairnRegisterTests):
    """Every record is written by one function, under its lock, and received is never turned into anything else."""

    def test_the_one_writer_never_turns_received_into_another_state(self):
        self.set_cairn()
        self.show_page()
        record = self.rec()
        rid = record['registration_id']
        path = self.record_file(rid)
        before = path.read_bytes()
        store = C.Store(self.show_state(), str(self.server_root))
        for state in ('pending', 'fixing', 'unsent', 'fix'):
            self.assertEqual(store.write({**record, 'state': state, 'reason': 'waiting'})['state'], 'accepted')
            self.assertEqual(path.read_bytes(), before)
        self.assertEqual(store.write({**record, 'state': 'pending', 'rebuilt': True}, fresh=True)['state'], 'accepted')
        # A copy left behind makes no record again over the received one.
        folder = self.pending_folder(rid)
        (folder / 'reading').mkdir(parents=True)
        (folder / C.REQUEST).write_text(record['request'])
        (folder / C.MANIFEST).write_text(json.dumps({'files': []}))
        self.assertEqual(store.rebuild(rid)['state'], 'accepted')
        self.assertEqual(store.read(record['artifact_id'], rid)['state'], 'accepted')
        self.assertEqual(path.read_bytes(), before)
        self.assertEqual(store.write({**record, 'status': 'duplicate'})['status'], 'duplicate')     # received again

    def test_a_status_rebuilding_a_copy_while_a_hand_over_receives_it_keeps_the_receipt(self):
        self.set_cairn()
        old = self.make_page(self.reports / 'research' / 'old', 'Old', 'o')
        self.show_page(old)
        new = self.make_page(self.reports / 'research' / 'new', 'New', 'n')
        # A (--status) lists the records before B's record exists, then waits until B calls.
        a = self.start_show('--status', disk='py:' + (
            "real_parse = C._parse_record\nseen = []\n"
            "def parse(raw, rid):\n    seen.append(rid)\n"
            "    if len(seen) == 2:\n        touch('a-listed'); wait_for('b-calling')\n    return real_parse(raw, rid)\n"
            "C._parse_record = parse\n"
            "real_write = C.Store.write\n"
            "def write(self, record, **kw):\n"
            "    if record.get('rebuilt'):\n        touch('a-rebuilding'); wait_for('b-done')\n"
            "    return real_write(self, record, **kw)\n"
            "C.Store.write = write"))
        listed, deadline = self.base / 'flags' / 'a-listed', time.monotonic() + 30
        while not listed.exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertTrue(listed.exists(), 'A never listed the records')
        # B (the hand-over) calls only once A is making the record again from B's copy, and is received meanwhile.
        b = self.start_show(str(new / 'index.html'), disk='py:' + (
            "real_call = C.call\n"
            "def call(*a):\n    touch('b-calling'); wait_for('a-rebuilding', 10); return real_call(*a)\n"
            "C.call = call\n"
            "real_attempt = C.Turn._attempt\n"
            "def attempt(self, *a, **kw):\n    out = real_attempt(self, *a, **kw); touch('b-done'); return out\n"
            "C.Turn._attempt = attempt"))
        b_out, a_out = b.communicate(timeout=120)[0], a.communicate(timeout=120)[0]
        self.assertTrue((self.base / 'flags' / 'a-rebuilding').exists(), a_out)
        self.assertIn('Received by the Cairn server — New · v1', b_out)
        self.assertEqual(self.rec(new)['state'], 'accepted', a_out)
        status = self.run_show('--status').stdout
        self.assertIn('Received by the Cairn server — New · v1', status)
        self.assertNotIn('Not registered on Cairn', status)


class ReviewFixTests(CairnRegisterTests):
    """What goes, a held lock, a copy left after a receipt, a missing record, an unlistable folder, a refusal."""

    def test_a_page_that_reaches_nothing_sends_itself_alone_never_the_folder(self):
        self.set_cairn()
        arts = self.page_dir.parent
        (arts / 'journal.jsonl').write_text('{"private": 1}\n')
        (arts / 'index.html').write_text('<!doctype html><title>RESULT</title><p>result</p>', encoding='utf-8')
        nothing = ("real = D.check_bundle\n"
                   "def check_bundle(root, entry, from_page=False):\n"
                   "    found = real(root, entry, from_page=from_page)\n"
                   "    return (found[0], found[1], {}) if from_page else found\n"
                   "D.check_bundle = check_bundle")
        done = self.run_show(str(arts), disk='py:' + nothing)
        self.assertEqual(done.returncode, 0, done.stderr)
        request = json.loads(self.calls()[0]['request'])
        self.assertEqual((request['reading']['entry'], request['reading']['include']), ('index.html', []))
        self.assertEqual(list(self.calls()[0]['files']), ['index.html'])
        self.assertNotIn('journal', self.calls()[0]['request'])

    def test_a_held_artifact_lock_defers_instead_of_waiting(self):
        import fcntl
        self.set_cairn()
        artifact = D.artifact_ref(str(self.page_dir.resolve()), 'index.html')['artifact_id']
        lock = self.show_state() / 'cairn' / 'records' / C.artifact_key(artifact) / '.lock'
        lock.parent.mkdir(parents=True)
        fd = os.open(lock, os.O_RDWR | os.O_CREAT, 0o600)
        self.addCleanup(os.close, fd)
        fcntl.flock(fd, fcntl.LOCK_EX)
        started = time.monotonic()
        done = self.run_show(str(self.page_dir / 'index.html'), disk='py:C.HOLD_SECONDS = 1.0', timeout=60)
        self.assertLess(time.monotonic() - started, 30)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("Cairn registration deferred — another command is writing this artifact's records. Hand this "
                      'page over again to register it', done.stdout)
        self.assertEqual(self.calls(), [])
        fcntl.flock(fd, fcntl.LOCK_UN)
        self.assertIn('Received by the Cairn server — 실용신안 명세서 v1 · v1', self.show_page().stdout)

    def test_a_copy_left_after_a_receipt_is_tidied_and_does_not_wait(self):
        self.set_cairn()
        # Stopped after the receipt was kept and before its copy went (and before this command tidied).
        self.show_page(disk='py:C.Store.drop_copy = lambda self, record: None\nC.Turn._tidy = lambda self: None')
        rid = self.pointer()['registration_id']
        self.assertEqual(self.rec()['state'], 'accepted')
        self.assertIn(rid, self.pending())
        with mock.patch.dict(os.environ, {'XDG_CONFIG_HOME': str(self.config), 'XDG_STATE_HOME': str(self.state)}):
            self.assertFalse(C.waiting_here(self.show_state()))
        self.run_show('--status')
        self.assertEqual(self.pending(), [])
        self.assertEqual(len(self.calls()), 1)
        self.assertEqual(self.rec()['state'], 'accepted')

    def test_a_missing_record_comes_back_from_its_waiting_copy_unchanged(self):
        self.set_cairn()
        self.set_modes('error')
        self.show_page()
        first = self.rec()
        self.record_file(first['registration_id']).unlink()
        time.sleep(1.1)             # a record made anew would carry another first-seen time
        self.set_modes('stored')
        done = self.show_page()
        self.assertIn('Received by the Cairn server — 실용신안 명세서 v1 · v1', done.stdout)
        self.assertEqual([c['request'] for c in self.calls()], [first['request']] * 2)
        again = self.rec()
        self.assertEqual((again['label'], again['created_at'], again['request']),
                         (first['label'], first['created_at'], first['request']))

    @unittest.skipIf(ROOT, 'permissions do not stop root')
    def test_a_records_folder_that_cannot_be_listed_is_never_taken_as_empty(self):
        self.set_cairn()
        self.show_page()
        first = self.rec()
        other_root = self.base / 'cairn-server-2'
        other_root.mkdir()
        self.set_cairn(server_root=str(other_root))
        hidden = self.record_file(first['registration_id']).parent      # the first server root's records of it
        hidden.chmod(0)
        self.addCleanup(hidden.chmod, 0o700)
        self.make_page(self.page_dir, '실용신안 명세서 v2', 'second')
        done = self.show_page()
        self.assertIn('Cairn registration deferred — the registration record could not be read or written', done.stdout)
        self.assertEqual(len(self.calls()), 1)          # never sent as `v1` again
        hidden.chmod(0o700)
        done = self.show_page()
        self.assertIn('Received by the Cairn server — 실용신안 명세서 v2 · v2', done.stdout)
        self.assertEqual(json.loads(self.calls()[-1]['request'])['revision']['label'], 'v2')

    def test_a_refusal_shows_cairns_detail_first_then_what_to_do_and_its_code(self):
        self.set_cairn()
        self.set_modes('rejected-detail')
        words = '열람에 필요한 파일 ‘figures/x.png’을 추가하거나 참조 경로를 고쳐 주세요.'
        done = self.show_page()
        self.assertIn(f'Cairn registration refused (v1) — {words} Fix it, then hand this page over again to register '
                      'it (reading-file-unavailable)', done.stdout)
        ko = self.run_show('--status', extra={'FLEET_NOW_LANG': 'ko'})
        self.assertIn(f'케언 등록 거절(v1) — {words} 고친 뒤 이 페이지를 다시 건네면 등록됩니다 (reading-file-unavailable)',
                      ko.stdout)
        # `reason` is Cairn's code, `detail` Cairn's words, `note` Hearting's guidance; in the record too.
        cairn = json.loads(self.run_show('--status', '--json').stdout)['bundles'][0]['cairn']
        self.assertEqual((cairn['state'], cairn['reason'], cairn['detail'], cairn['code']),
                         ('fix', 'reading-file-unavailable', words, 4))
        self.assertEqual(cairn['note'], 'Fix it, then hand this page over again to register it')
        self.assertEqual((self.rec()['reason'], self.rec()['detail']), ('reading-file-unavailable', words))
        self.assertNotIn('note', self.rec())
        for mode, name in (('rejected-plain', 'plain'), ('rejected-odd-detail', 'odd')):
            self.set_modes(mode)
            page = self.make_page(self.reports / 'research' / name, name, name)
            self.assertIn('Cairn registration refused (v1) — reading-file-unavailable. Fix it, then hand this page '
                          'over again to register it', self.show_page(page).stdout)
            self.assertNotIn('detail', self.info(page))
        self.set_modes('rejected-long-detail')
        page = self.make_page(self.reports / 'research' / 'long', 'long', 'l')
        self.show_page(page)
        detail = self.info(page)['detail']
        self.assertEqual(len(detail), 300)
        self.assertTrue(detail.startswith('first second third'))
        self.assertTrue(detail.isprintable())
        line = next(x for x in self.run_show('--status').stdout.splitlines() if 'refused' in x and 'first second' in x)
        self.assertTrue(line.endswith('Fix it, then hand this page over again to register it (reading-file-unavailable)'))

    def test_a_refusal_recorded_before_reads_its_code_and_words(self):
        self.set_cairn()
        self.set_modes('rejected-plain')
        self.show_page()
        path = self.record_file(self.pointer()['registration_id'])
        old = {**json.loads(path.read_text()), 'reason': 'rejected', 'detail': 'reading-file-unavailable',
               'note': 'add figures/x.png'}        # the shape written before: Hearting's word, the code, Cairn's words
        path.write_text(json.dumps(old))
        self.assertIn('Cairn registration refused (v1) — add figures/x.png Fix it, then hand this page over again to '
                      'register it (reading-file-unavailable)', self.run_show('--status').stdout)
        cairn = json.loads(self.run_show('--status', '--json').stdout)['bundles'][0]['cairn']
        self.assertEqual((cairn['reason'], cairn['detail']), ('reading-file-unavailable', 'add figures/x.png'))

    def test_a_hint_whose_file_is_missing_is_not_sent_and_nothing_stands_in(self):
        self.set_cairn()
        page = ('<!doctype html><meta charset="utf-8"><title>Hints</title>'
                '<link rel="icon" href="favicon.ico"><link rel="preload" href="f.woff2" as="font" crossorigin>'
                '<link rel="modulepreload" href="gone.js"><link rel="apple-touch-icon" href="touch.png">'
                '<link rel="preload" href="here.woff2" as="font" crossorigin><h1>hints</h1>')
        for name, hand in (('hints-page', lambda f: self.show_page(f)), ('hints-folder', lambda f: self.run_show(str(f)))):
            folder = self.reports / 'research' / name
            folder.mkdir(parents=True)
            (folder / 'touch.png').write_bytes(b'\x89PNG-touch')
            (folder / 'here.woff2').write_bytes(b'wOF2-here')
            (folder / 'index.html').write_text(page, encoding='utf-8')
            before = len(self.calls())
            self.assertEqual(hand(folder).returncode, 0)
            call = self.calls()[before]
            request = json.loads(call['request'])
            self.assertEqual(sorted(request['reading']['include']), ['here.woff2', 'touch.png'], name)
            self.assertEqual(sorted(call['files']), ['here.woff2', 'index.html', 'touch.png'], name)   # no stand-in



class EarlierRegistrationTests(CairnRegisterTests):
    """What an earlier registration tried again comes to is said apart from the page's block, naming its page."""

    DETAIL = '열람에 필요한 파일 ‘figures/x.png’을 추가하거나 참조 경로를 고쳐 주세요.'

    def block(self, out: str) -> list[str]:
        """The page's own block: its head and the indented lines under it."""
        lines = out.splitlines()
        start = next(i for i, x in enumerate(lines) if re.match(r'\S.* \[\w{8}\]: ', x))
        end = next((i for i in range(start + 1, len(lines)) if not lines[i].startswith('  ')), len(lines))
        return lines[start:end]

    def test_another_pages_refusal_comes_after_the_links_naming_that_page(self):
        self.set_cairn()
        other = self.make_page(self.reports / 'research' / 'other', 'Other page', 'o')
        self.set_modes('error')
        self.show_page(other)
        self.set_modes('stored rejected-detail')
        done = self.show_page()
        own = self.block(done.stdout)
        self.assertEqual([x for x in own if 'the Cairn server' in x], ['  Received by the Cairn server — 실용신안 명세서 v1 · v1 (sequence 1)'])
        self.assertEqual(self.blocks(done.stdout)[0][-2:], [
            '1 Cairn registration that was waiting from before:',
            f'  {self.page_name(other)} · v1 — refused: {self.DETAIL} Fix that page, then hand it over again to register '
            'it (reading-file-unavailable)'])
        self.assertNotIn('this page', done.stdout)
        # Korean, --status: the pages' blocks first, each with its own line; the group after them.
        self.set_modes('error')
        third = self.make_page(self.reports / 'research' / 'third', 'Third page', 't')
        self.show_page(third)
        self.set_modes('stored')
        ko = self.blocks(self.run_show('--status', extra={'FLEET_NOW_LANG': 'ko'}).stdout)[0]
        self.assertEqual(ko[-2:], ['앞서 대기하던 케언 등록 1건:', f'  {self.page_name(third)} · v1 — 접수됨(순번 2)'])
        self.assertIn(f'  케언 등록 거절(v1) — {self.DETAIL} 고친 뒤 이 페이지를 다시 건네면 등록됩니다 (reading-file-unavailable)',
                      ko[:-2])
        retried = json.loads(self.run_show('--status', '--json').stdout)['cairn']['retried']
        self.assertEqual(retried, [])           # nothing waits any more

    def test_the_same_pages_earlier_version_is_named_by_its_version(self):
        self.set_cairn()
        self.set_modes('error')
        self.show_page()
        self.make_page(self.page_dir, '실용신안 명세서 v2', 'second')
        name = self.page_name()
        for modes, what in (('stored rejected-plain', 'refused: reading-file-unavailable. Fix that page, then hand it '
                                                     'over again to register it'),):
            self.set_modes(modes)
            done = self.json_show()
            self.assertEqual(done['bundle']['cairn']['label'], 'v2')
            self.assertEqual([(r['page'], r['label'], r['state']) for r in done['cairn']['retried']],
                             [(name, 'v1', 'fix')])
        self.make_page(self.page_dir, '실용신안 명세서 v3', 'third')
        self.set_modes('error')
        self.show_page()                         # v3 waits
        self.make_page(self.page_dir, '실용신안 명세서 v4', 'fourth')
        self.set_modes('stored error')
        done = self.show_page().stdout
        self.assertIn('  Received by the Cairn server — 실용신안 명세서 v4 · v4 (sequence 2)', self.block(done))
        rest = self.blocks(done)[0]
        self.assertEqual(rest[-2:], [
            '1 Cairn registration that was waiting from before:',
            f'  {name} · v3 — still waiting: the registration command failed. Tried again at the next `hearting show`'])
        self.assertNotIn('this page', '\n'.join(rest[-2:]))

    def test_two_pages_shown_alike_are_told_apart_by_their_versions(self):
        turn = C.Turn(self.show_state(), D._translator())
        turn.retried = [{'state': 'accepted', 'title': 'Same', 'artifact_id': 'a1', 'version_id': '1111222233334444',
                         'label': 'v1', 'sequence': 1},
                        {'state': 'accepted', 'title': 'Same', 'artifact_id': 'a2', 'version_id': '5555666677778888',
                         'label': 'v1', 'sequence': 2},
                        {'state': 'accepted', 'page': {'name': 'spec', 'id': 'abcd1234'}, 'title': 'Same',
                         'artifact_id': 'a3', 'version_id': '9999', 'label': 'v1', 'sequence': 3}]
        self.assertEqual(turn.tail_lines(), ['3 Cairn registrations that were waiting from before:',
                                             '  Same (11112222) · v1 — received (sequence 1)',
                                             '  Same (55556666) · v1 — received (sequence 2)',
                                             '  spec [abcd1234] · v1 — received (sequence 3)'])


class RoundThreeFixTests(CairnRegisterTests):
    """Overlapping hand-overs, a hand-over that could not work, its cause, another command holding, tidying, counts."""

    def test_an_earlier_hand_over_ending_late_never_replaces_the_later_ones_pointer(self):
        self.set_cairn()
        for change in (False, True):
            with self.subTest(changed=change):
                slow = self.start_show(str(self.page_dir / 'index.html'), disk='py:' + (
                    "real = C.Store.point\n"
                    "def point(self, token, pointer):\n"
                    "    touch('a-at-pointer'); wait_for('b-done'); return real(self, token, pointer)\n"
                    "C.Store.point = point"))
                deadline = time.monotonic() + 60
                while not (self.base / 'flags' / 'a-at-pointer').exists() and time.monotonic() < deadline:
                    time.sleep(0.05)
                if change:
                    self.make_page(self.page_dir, '실용신안 명세서 changed', 'changed')
                later = self.show_page()
                (self.base / 'flags' / 'b-done').touch()
                slow.communicate(timeout=120)
                status = self.run_show('--status').stdout
                self.assertNotIn('not noted here', status)
                self.assertIn('Received by the Cairn server', [x for x in self.block_lines(status) if 'Cairn' in x][0])
                self.assertIn('Received by the Cairn server', later.stdout)
                for name in ('a-at-pointer', 'b-done'):
                    (self.base / 'flags' / name).unlink()

    def block_lines(self, out: str) -> list[str]:
        return [x for x in out.splitlines() if x.startswith('  ')]

    @unittest.skipIf(ROOT, 'permissions do not stop root')
    def test_a_hand_over_that_could_not_work_answers_deferred_over_an_earlier_refusal(self):
        self.set_cairn()
        self.set_modes('rejected-plain')
        self.show_page()
        rid = self.pointer()['registration_id']
        folder = self.record_file(rid).parent
        folder.chmod(0o500)                     # the record cannot be written again now
        self.addCleanup(folder.chmod, 0o700)
        self.set_modes('stored')
        done = self.show_page()
        data = self.json_show()
        self.assertIn('  Cairn registration deferred (v1) — the registration record could not be read or written. Hand '
                      'this page over again to register it', done.stdout.splitlines())
        self.assertNotIn('refused', done.stdout)
        cairn = data['bundle']['cairn']
        self.assertEqual((cairn['state'], cairn['reason']), ('deferred', 'deferred-record'))
        self.assertEqual(cairn['blocked'], self.record_file(rid).relative_to(self.show_state()).as_posix())
        self.assertEqual(len(self.calls()), 1)
        folder.chmod(0o700)
        self.assertIn('Received by the Cairn server — 실용신안 명세서 v1 · v1', self.show_page().stdout)

    def test_a_deferral_names_its_cause_in_json_only(self):
        self.set_cairn()
        boom = "def boom(*a, **k):\n    raise RuntimeError('x')\nC.placement = boom"
        data = self.json_show(disk='py:' + boom)
        self.assertEqual((data['bundle']['cairn']['state'], data['bundle']['cairn']['error']), ('deferred', 'RuntimeError'))
        out = self.show_page(disk='py:' + boom).stdout
        self.assertIn('  Cairn registration deferred — the registration step stopped on an error. Hand this page over '
                      'again to register it', out.splitlines())
        self.assertNotIn('RuntimeError', out)
        if not ROOT:        # an earlier registration whose record cannot be read: named in `cairn.blocked`
            self.set_modes('error')
            other = self.make_page(self.reports / 'research' / 'other', 'Other', 'o')
            self.show_page(other)
            path = self.record_file(self.pointer(other)['registration_id'])
            path.chmod(0)
            self.addCleanup(path.chmod, 0o600)
            data = json.loads(self.run_show('--status', '--json').stdout)
            self.assertEqual(data['cairn']['blocked'], [path.relative_to(self.show_state()).as_posix()])
            self.assertNotIn(str(self.base), json.dumps(data['cairn']['blocked']))

    def test_another_command_holding_the_registration_is_not_promised_a_retry(self):
        import fcntl
        self.set_cairn()
        self.set_modes('error')
        self.show_page()
        rid = self.pointer()['registration_id']
        lock = self.record_file(rid).parent / f'.{rid}.lock'
        fd = os.open(lock, os.O_RDWR)
        self.addCleanup(os.close, fd)
        fcntl.flock(fd, fcntl.LOCK_EX)
        done = self.show_page(disk='py:C.HOLD_SECONDS = 0.5')
        self.assertIn('  Cairn registration being sent (v1) — another command is sending it; see `hearting show '
                      '--status` for the result', done.stdout.splitlines())
        self.assertNotIn('Tried again', done.stdout)
        ko = self.show_page(disk='py:C.HOLD_SECONDS = 0.5', extra={'FLEET_NOW_LANG': 'ko'})
        self.assertIn('  케언 등록 보내는 중(v1) — 다른 명령이 이 등록을 보내고 있음. 결과는 `hearting show --status`에서',
                      ko.stdout.splitlines())
        fcntl.flock(fd, fcntl.LOCK_UN)

    def test_tidying_leaves_a_refused_copy_whose_registration_is_held(self):
        import fcntl
        self.set_cairn()
        self.set_modes('rejected-plain')
        self.show_page()
        rid = self.pointer()['registration_id']
        old = time.time() - 8 * 86400
        os.utime(self.pending_folder(rid), (old, old))
        fd = os.open(self.record_file(rid).parent / f'.{rid}.lock', os.O_RDWR)
        self.addCleanup(os.close, fd)
        fcntl.flock(fd, fcntl.LOCK_EX)
        self.run_show('--status')
        self.assertIn(rid, self.pending())          # held by another command: left this time
        fcntl.flock(fd, fcntl.LOCK_UN)
        self.run_show('--status')
        self.assertNotIn(rid, self.pending())

    def test_counts_agree_in_english(self):
        self.set_cairn()
        arts = self.page_dir.parent
        (arts / 'journal.jsonl').write_text('{"private": 1}\n')
        (arts / 'index.html').write_text('<!doctype html><title>R</title><img src="spec/figures/bg.png">', encoding='utf-8')
        for extra in arts.iterdir():
            if extra.name not in ('index.html', 'journal.jsonl', 'spec'):
                shutil.rmtree(extra) if extra.is_dir() else extra.unlink()
        shutil.rmtree(arts / 'spec')
        (arts / 'spec' / 'figures').mkdir(parents=True)
        (arts / 'spec' / 'figures' / 'bg.png').write_bytes(b'\x89PNG-bg')
        out = self.run_show(str(arts)).stdout
        self.assertIn('Not sent to Cairn: 1 file the entry page does not reach',
                      out)


class FirstArtifactIdTests(CairnRegisterTests):
    """A page keeps the artifact ID of its first hand-over; the producer's ID rides on new requests only."""

    PRODUCER = 'art_' + 'e' * 32

    def list_by_producer(self, page=None):
        folder = (page or self.page_dir).resolve()
        cycle = folder.parents[1]
        manifest = (self.reports / '.runtime' / 'artifact-producer' / 'v1' / 'open-manifests'
                    / ('cyc_' + 'd' * 32 + '.json'))
        manifest.parent.mkdir(parents=True, exist_ok=True)
        rel = (folder / 'index.html').relative_to(cycle).as_posix()
        digest = hashlib.sha256((folder / 'index.html').read_bytes()).hexdigest()
        manifest.write_text(json.dumps({'manifest_id': 'man_1', 'cycle': {'cycle_id': 'cyc_' + 'd' * 32},
                                        'artifact_revisions': [{'artifact_id': self.PRODUCER, 'artifact_revision_id': 'rev_1',
                                                                'locator': {'kind': 'cycle-relative', 'path': rel},
                                                                'content_digest': 'sha256:' + digest}]}))

    def test_one_artifact_and_one_request_before_and_after_the_producer_lists_the_page(self):
        self.set_cairn()
        self.assertIn('Received by the Cairn server — 실용신안 명세서 v1 · v1 (sequence 1)', self.show_page().stdout)
        self.list_by_producer()
        self.assertIn('Already received by the Cairn server — 실용신안 명세서 v1 · v1 (sequence 1)', self.show_page().stdout)
        self.assertEqual(len(self.calls()), 1)
        self.make_page(self.page_dir, '실용신안 명세서 v2', 'second')
        self.assertIn('Received by the Cairn server — 실용신안 명세서 v2 · v2 (sequence 2)', self.show_page().stdout)
        first, second = [json.loads(c['request']) for c in self.calls()]
        self.assertEqual(first['artifact']['id'], second['artifact']['id'])
        self.assertTrue(first['artifact']['id'].startswith('show_'))
        self.assertEqual(first['attention']['id'], second['attention']['id'])
        self.assertNotIn('producer_artifact_id', first['artifact'])
        self.assertEqual(second['artifact']['producer_artifact_id'], self.PRODUCER)
        self.assertEqual(second['artifact']['id'], D.page_artifact(self.bundle())['artifact_id'])

    def test_a_waiting_request_goes_word_for_word_after_the_producer_lists_the_page(self):
        self.set_cairn()
        self.set_modes('error')
        self.show_page()
        self.list_by_producer()
        self.set_modes('stored')
        self.run_show('--status')
        self.assertEqual(self.calls()[1]['request'], self.calls()[0]['request'])
        self.assertNotIn('producer_artifact_id', self.calls()[1]['request'])

    def test_a_page_listed_from_the_start_carries_the_producers_id_as_both(self):
        self.set_cairn()
        self.list_by_producer()
        self.show_page()
        artifact = json.loads(self.calls()[0]['request'])['artifact']
        self.assertEqual((artifact['id'], artifact['producer_artifact_id']), (self.PRODUCER, self.PRODUCER))



class PointerSideNoteTests(CairnRegisterTests):
    """A page's pointer is a side note for `--status`: never a condition of registering a version."""

    def pointer_file(self, page=None) -> Path:
        return self.show_state() / 'cairn' / 'pages' / f"{self.bundle(page)['token']}.json"

    def own_lines(self, out: str) -> list[str]:
        return [x for x in out.splitlines() if x.startswith('  ') and ('Cairn' in x or 'Hand' in x)]

    def test_an_empty_or_unreadable_pointer_never_stops_a_new_version(self):
        self.set_cairn()
        for case in ('empty', 'unreadable'):
            if case == 'unreadable' and ROOT:
                continue
            with self.subTest(case):
                page = self.make_page(self.reports / 'research' / case, f'Page {case}', 'one')
                self.assertIn(f'Received by the Cairn server — Page {case} · v1', self.show_page(page).stdout)
                pointer = self.pointer_file(page)
                if case == 'empty':
                    pointer.write_text('')
                else:
                    pointer.chmod(0)
                    self.addCleanup(lambda p=pointer: p.exists() and p.chmod(0o600))
                status = self.run_show('--status', str(page / 'index.html')).stdout
                rest, person = self.blocks(status)
                self.assertEqual(self.own_lines('\n'.join(rest)), [])      # as with no pointer: nothing promised
                self.assertEqual(person, ['  No Cairn registration is recorded for it'])
                for words in ('Tried again', 'Hand this page over again', 'hand it over again', 'deferred'):
                    self.assertNotIn(words, status)
                self.make_page(page, f'Page {case} two', 'two')
                done = self.show_page(page)
                self.assertIn(f'Received by the Cairn server — Page {case} two · v2', done.stdout)
                self.assertEqual(json.loads(pointer.read_text())['registration_id'], self.rec(page)['registration_id'])
                self.assertEqual(self.rec(page)['label'], 'v2')

    @unittest.skipIf(ROOT, 'permissions do not stop root')
    def test_a_pointer_lock_that_cannot_be_opened_never_stops_a_hand_over(self):
        self.set_cairn()
        self.show_page()
        lock = self.pointer_file().with_name(f".{self.bundle()['token']}.lock")
        lock.chmod(0)
        self.addCleanup(lock.chmod, 0o600)
        self.make_page(self.page_dir, '실용신안 명세서 v2', 'second')
        self.assertIn('Received by the Cairn server — 실용신안 명세서 v2 · v2 (sequence 2)', self.show_page().stdout)
        self.assertEqual(json.loads(self.pointer_file().read_text())['registration_id'], self.rec()['registration_id'])

    @unittest.skipIf(ROOT, 'permissions do not stop root')
    def test_a_pointer_that_cannot_be_written_never_stops_a_hand_over(self):
        self.set_cairn()
        self.show_page()
        pages = self.pointer_file().parent
        pages.chmod(0o500)
        self.addCleanup(pages.chmod, 0o700)
        self.make_page(self.page_dir, '실용신안 명세서 v2', 'second')
        done = self.show_page()
        self.assertIn('Received by the Cairn server — 실용신안 명세서 v2 · v2 (sequence 2)', done.stdout)
        self.assertNotIn('v1 · v1', done.stdout)
        status = self.run_show('--status').stdout          # the note still names v1, and says it is behind
        self.assertIn('Received by the Cairn server — 실용신안 명세서 v1 · v1 (sequence 1)', status)
        self.assertIn("The page's last hand-over is not noted here, so the line above is from the hand-over before it; "
                      'hand the page over again to see the current one', status)
        ko = self.run_show('--status', extra={'FLEET_NOW_LANG': 'ko'}).stdout
        self.assertIn('이 페이지의 마지막 건넴이 여기 적히지 않아 위 줄은 그 앞 건넴의 것입니다. 다시 건네면 지금 판으로 확인', ko)
        pages.chmod(0o700)
        self.assertIn('Already received by the Cairn server — 실용신안 명세서 v2 · v2 (sequence 2)', self.show_page().stdout)
        status = self.run_show('--status').stdout
        self.assertIn('Received by the Cairn server — 실용신안 명세서 v2 · v2 (sequence 2)', status)
        self.assertNotIn('not noted here', status)


class PersonLinesTests(CairnRegisterTests):
    """The last block is all the person is given: a received page's title as Cairn shows it, else why not and its link."""

    LAPTOP = {'ssh_host': 'laptop', 'dir': '~/agent_delivery'}

    def setUp(self):
        super().setUp()
        self.set_show(laptop=self.LAPTOP)
        self.set_cairn(laptop_copy='keep')      # a laptop link and a list exist, and are still not the person's

    def page(self, title: str, folder: str = 'zz-folder') -> Path:
        return self.make_page(self.reports / 'research' / folder / title.lower(), title, title)

    def person(self, *args, **kw) -> list[str]:
        done = self.run_show(*args, **kw)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        return self.blocks(done.stdout)[1]

    def no_place_of_files(self, lines: list[str]):
        said = '\n'.join(lines)
        for word in ('file://', 'http://', 'https://', '/', str(self.base), 'zz-folder', 'agent_delivery', 'Link', '링크'):
            self.assertNotIn(word, said)

    def test_a_page_that_goes_as_a_document_is_told_which_kinds_there_are(self):
        said = lambda done: '--kind' in '\n'.join(self.blocks(done.stdout)[0])  # noqa: E731
        done = self.show_page()
        self.assertTrue(said(done), done.stdout)
        self.assertNotIn('--kind', '\n'.join(self.blocks(done.stdout)[1]))             # never among the person's lines
        self.assertFalse(said(self.show_page()))                                       # the same version: settled
        self.assertFalse(said(self.run_show('--status')))
        (self.page_dir / 'index.html').write_text('<title>Page</title><p>second</p>')
        self.assertFalse(said(self.show_page(None, '--kind', 'report')))
        (self.page_dir / 'index.html').write_text('<title>Page</title><p>third</p>')
        self.assertTrue(said(self.show_page(None, '--kind', 'other')))
        folder = self.base / 'attached'
        folder.mkdir()
        (folder / 'table.csv').write_text('a,b\n1,2\n')
        self.assertFalse(said(self.run_show(str(folder / 'table.csv'))))                # Cairn tells a file by itself

    def test_a_page_handed_over_without_a_reason_is_told_so(self):
        said = lambda done: '--reason' in '\n'.join(self.blocks(done.stdout)[0])  # noqa: E731
        done = self.show_page()
        self.assertTrue(said(done), done.stdout)
        self.assertNotIn('--reason', '\n'.join(self.blocks(done.stdout)[1]))           # never among the person's lines
        self.assertFalse(said(self.show_page()))                                       # the same version: settled
        self.assertFalse(said(self.run_show('--status')))
        for number, given in enumerate((('--reason', 'two looks to compare'), ('--ask', 'review'))):
            (self.page_dir / 'index.html').write_text(f'<title>Page</title><p>{number}</p>')
            self.assertFalse(said(self.show_page(None, *given)), given)

    def test_a_received_page_is_given_by_its_title_alone(self):
        for lang, lines in (('en', ('“{}” (v1) in Cairn artifacts, under ‘건넨 것’ (handed over)',
                                    '“{}” (v1) in Cairn artifacts, under ‘지금 볼 것’ (to look at now)',
                                    '“{}” (v1) in Cairn artifacts')),
                            ('ko', ('케언 산출물의 ‘건넨 것’에 있는 「{}」 (v1)', '케언 산출물의 ‘지금 볼 것’에 있는 「{}」 (v1)',
                                    '케언 산출물에 있는 「{}」 (v1)'))):
            handed, now, there = (lambda title, form=form: ['  ' + form.format(title)] for form in lines)
            said = {'extra': {'FLEET_NOW_LANG': lang}}
            # A new result with no word of why stands under its day; a request or a reason puts it on top.
            for case, flags, form in (('Plain', (), handed), ('Asked', ('--ask', 'review'), now),
                                      ('Reasoned', ('--reason', 'look at table 2'), now)):
                with self.subTest(lang=lang, case=case):
                    title = f'{case}-{lang}'
                    path = str(self.page(title) / 'index.html')
                    done = self.run_show(path, *flags, **said)
                    rest, person = self.blocks(done.stdout)
                    self.assertEqual(person, form(title))
                    self.no_place_of_files(person)
                    self.assertTrue(any('file://' in line for line in rest), done.stdout)     # the agent still sees it
                    again = self.person(path, *flags, **said)
                    status = self.person('--status', path, **said)
                    self.assertEqual((again, status), (there(title), there(title)))
                    data = json.loads(self.run_show(path, *flags, '--json', **said).stdout)
                    self.assertEqual(data['for_person'], [line.strip() for line in there(title)])
                    self.assertNotIn('link', data['bundle'])
                    self.no_place_of_files(data['for_person'])

    def test_a_received_folder_of_documents_names_them(self):
        books = self.base / 'books'
        books.mkdir()
        for name in ('b.pdf', 'a.pdf'):
            (books / name).write_bytes(b'%PDF-1.4 ' + name.encode())
        self.assertTrue(self.person(str(books))[0].endswith('(v1) in Cairn artifacts, under ‘건넨 것’ (handed over) '
                                                            '· 2 files: a.pdf, b.pdf'))
        self.assertTrue(self.person('--status', str(books))[0].endswith(' · 2 files: a.pdf, b.pdf'))
        for name in 'cdefg':
            (books / f'{name}.pdf').write_bytes(b'%PDF-1.4')
        self.assertTrue(self.person(str(books))[0].endswith(' · 7 files: a.pdf, b.pdf, c.pdf, d.pdf, e.pdf, …'))

    def test_a_page_cairn_does_not_have_is_given_the_reason_and_its_link(self):
        for number, (modes, words) in enumerate((('error', 'Cairn registration waiting (v1)'),
                                                 ('rejected-plain', 'Cairn registration refused (v1)'))):
            with self.subTest(words):
                self.set_modes(modes)
                why, link = self.person(str(self.page(f'Kept-{number}') / 'index.html'))
                self.assertTrue(why.startswith('  ' + words), why)
                self.assertTrue(link.startswith('  Link (laptop file): file://'), link)
        self.set_modes('error')
        self.set_cairn()        # Cairn alone brings files: there is no link to give
        [why] = self.person(str(self.page('Alone') / 'index.html'))
        self.assertTrue(why.startswith('  Cairn registration waiting (v1)'), why)
        self.set_cairn(json.dumps({'schema_version': 1, 'cli_path': self.cli, 'laptop_copy': 'keep'}))
        why, link = self.person(str(self.page('Unusable') / 'index.html'))
        self.assertIn('Cairn setting error — "server_root" is missing', why)
        self.assertTrue(link.startswith('  Link (laptop file): file://'), link)
        (self.config / 'hearting' / 'cairn-register.json').unlink()      # no Cairn here: the link line, as before
        done = self.run_show(str(self.page('Without') / 'index.html'))
        rest, person = self.blocks(done.stdout)
        self.assertEqual(person, [line for line in rest if line.startswith('  Link')])
        self.assertEqual(len(person), 1, done.stdout)

    def test_what_changes_what_the_person_sees_stays_in_their_lines(self):
        path = str(self.page('Kept') / 'index.html')
        self.person(path)
        [line] = self.person(path, '--reason', 'look again')
        self.assertEqual(line, '  “Kept” (v1) in Cairn artifacts · not taken in (reason): the request first sent stands')
        setting = self.config / 'hearting' / 'cairn-register.json'
        text = setting.read_text()
        setting.unlink()
        self.person(path)           # handed over where nothing registers it
        setting.write_text(text)
        line, stale = self.person('--status', path)
        self.assertTrue(line.startswith('  “Kept” (v1) in Cairn artifacts'), line)
        self.assertTrue(stale.startswith("  The page's last hand-over is not noted here"), stale)

    def test_status_of_several_pages_names_the_page_wherever_a_line_does_not(self):
        received, waiting = self.page('Received'), self.page('Waiting')
        self.person(str(received / 'index.html'))
        self.set_modes('error')
        self.person(str(waiting / 'index.html'))
        name = 'Waiting'     # its title: several pages can share the name `index`
        done = self.run_show('--status')
        why, link, line = self.blocks(done.stdout)[1]
        self.assertTrue(why.startswith(f'  {name}: Cairn registration waiting (v1)'), why)
        self.assertTrue(link.startswith(f'  {name}: Link (laptop file): file://'), link)
        self.assertEqual(line, '  “Received” (v1) in Cairn artifacts')
        data = json.loads(self.run_show('--status', '--json').stdout)
        self.assertEqual(data['for_person'], [x.strip() for x in (why, link, line)])

    def test_the_section_follows_the_day_it_was_handed(self):
        path = self.page('Late')
        self.person(str(path / 'index.html'), '--ask', 'approve')
        with mock.patch.dict(os.environ, {'XDG_CONFIG_HOME': str(self.config), 'XDG_STATE_HOME': str(self.state)}):
            turn = C.Turn(self.show_state())
            record = self.rec(path)
            info = {'artifact_id': record['artifact_id'], 'registration_id': record['registration_id']}
            self.assertEqual(turn._section(info), 'now')
            later = C._now_ms() + 3 * 86_400_000
            with mock.patch.object(C, '_now_ms', return_value=later):
                self.assertEqual(turn._section(info), 'handed')

    def test_a_version_asked_about_again_names_no_section(self):
        path = str(self.page('Twice') / 'index.html')
        self.assertEqual(self.person(path, '--ask', 'review'),
                         ['  “Twice” (v1) in Cairn artifacts, under ‘지금 볼 것’ (to look at now)'])
        # Another request about the same version: the person may have checked it off in Cairn since.
        self.assertEqual(self.person(path, '--ask', 'approve'), ['  “Twice” (v1) in Cairn artifacts'])

    def test_a_markdown_page_is_named_by_its_own_title(self):
        folder = self.reports / 'research' / 'zz-folder' / 'notes'
        folder.mkdir(parents=True)
        note = folder / 'plan.md'
        note.write_text('```\n# not this\n```\n\n# 케언을 하팅의 plugin으로\n', encoding='utf-8')
        said = '  “케언을 하팅의 plugin으로” (v1) in Cairn artifacts, under ‘건넨 것’ (handed over)'
        self.assertEqual(self.person(str(note), '--name', 'cairn-as-plugin'), [said])
        self.assertEqual(self.rec_of(str(note))['title'], '케언을 하팅의 plugin으로')
        only = self.reports / 'research' / 'zz-folder' / 'folder-of-notes'
        only.mkdir()
        (only / 'first.md').write_text('---\ntitle: "From the block"\n---\n# A heading\n', encoding='utf-8')
        [line] = self.person(str(only))
        self.assertTrue(line.startswith('  “From the block” (v1) '), line)

    def test_a_markdown_page_received_under_its_name_is_not_said_to_have_changed(self):
        folder = self.reports / 'research' / 'zz-folder' / 'old'
        folder.mkdir(parents=True)
        (folder / 'old.md').write_text('# Its own title\n', encoding='utf-8')
        before = 'py:C.index_page.is_markdown = lambda path: False'        # as before titles were read from Markdown
        self.person(str(folder / 'old.md'), '--name', 'old-name', disk=before)
        done = self.run_show(str(folder / 'old.md'), '--name', 'old-name')
        self.assertNotIn('not taken in', done.stdout)
        self.assertEqual(self.blocks(done.stdout)[1], ['  “old-name” (v1) in Cairn artifacts'])

    def rec_of(self, page: str) -> dict:
        data = json.loads(self.run_show(page, '--json').stdout)
        return json.loads(self.record_file(data['bundle']['cairn']['registration_id']).read_text())


class EarlierGroupTests(CairnRegisterTests):
    """The group says only what came of earlier registrations, in their own words; the rest stands apart."""

    def test_an_earlier_pages_refusal_in_json_says_that_page(self):
        self.set_cairn()
        other = self.make_page(self.reports / 'research' / 'other', 'Other page', 'o')
        self.set_modes('error')
        self.show_page(other)
        self.set_modes('stored rejected-plain')
        data = self.json_show()
        self.assertNotIn('note', data['bundle']['cairn'])
        [retried] = data['cairn']['retried']
        self.assertEqual((retried['page'], retried['state'], retried['note']),
                         (self.page_name(other), 'fix', 'Fix that page, then hand it over again to register it'))
        mine = json.loads(self.run_show('--status', str(other / 'index.html'), '--json').stdout)['bundles'][0]['cairn']
        self.assertEqual(mine['note'], 'Fix it, then hand this page over again to register it')    # its own page

    @unittest.skipIf(ROOT, 'permissions do not stop root')
    def test_unreadable_records_stand_apart_from_the_group(self):
        self.set_cairn()
        self.set_modes('error')
        hidden = self.make_page(self.reports / 'research' / 'hidden', 'Hidden', 'h')
        waiting = self.make_page(self.reports / 'research' / 'waiting', 'Waiting', 'w')
        self.show_page(hidden)
        self.show_page(waiting)
        path = self.record_file(self.pointer(hidden)['registration_id'])
        path.chmod(0)
        self.addCleanup(path.chmod, 0o600)
        self.set_modes('stored')
        lines = self.blocks(self.show_page().stdout)[0]
        self.assertEqual(lines[-3:], ['1 Cairn registration that was waiting from before:',
                                      f'  {self.page_name(waiting)} · v1 — received (sequence 2)',
                                      '1 Cairn record or waiting copy could not be read or written now; left as it is '
                                      'and read again at the next `hearting show`'])
        # This page's own record, unreadable: its own line says so, and it is not counted again apart.
        own = self.record_file(self.pointer()['registration_id'])
        own.chmod(0)
        self.addCleanup(own.chmod, 0o600)
        path.chmod(0o600)
        out = self.show_page().stdout
        self.assertIn('the registration record could not be read or written', out)
        self.assertNotIn('could not be read or written now', out)

class CairnSide:
    """Cairn's side of the inbox, by its contract: checks each bundle as placed, answers it, then clears it."""

    SAFE = {'schema': 'cairn.nas-inbox/v1', 'inbox_id': 'inbox-one', 'last_pass_at': '2026-12-23T02:00:00.000Z',
            'paused': None, 'accepts': ['plain']}

    def __init__(self, test: unittest.TestCase, root: Path):
        self.test, self.root, self.seen = test, root, {}
        root.mkdir()

    def open(self, **values):
        """Write `inbox.json` (a value given as `...` is left out)."""
        data = {k: v for k, v in {**self.SAFE, **values}.items() if v is not ...}
        (self.root / 'inbox.json').write_text(json.dumps(data, ensure_ascii=False))

    def bundles(self) -> list[Path]:
        return sorted(p for p in (self.root / 'incoming').glob('*/*') if not p.name.startswith('.'))

    def unseen(self) -> list[Path]:
        return sorted(p for p in (self.root / 'incoming').glob('*/.*'))

    def envelope(self, folder: Path) -> dict:
        return json.loads((folder / 'hearting-inbox.json').read_text())

    def check(self, folder: Path) -> dict:
        """The bundle as the contract asks for it; its request."""
        t = self.test
        envelope = self.envelope(folder)
        request, manifest = (folder / 'hearting-request.json').read_bytes(), (folder / 'hearting-manifest.json').read_bytes()
        t.assertEqual({k: envelope[k] for k in ('schema', 'inbox_id', 'host', 'registration_id', 'encoding')}, {
            'schema': 'cairn.nas-inbox-bundle/v1', 'inbox_id': 'inbox-one', 'host': folder.parent.name,
            'registration_id': folder.name, 'encoding': 'plain'})
        t.assertEqual(set(envelope), {'schema', 'inbox_id', 'host', 'registration_id', 'attempt', 'sent_at', 'encoding',
                                      'request_sha256', 'manifest_sha256'})
        t.assertGreaterEqual(len(envelope['attempt']), 16)
        t.assertIsNotNone(C._ms(envelope['sent_at']))
        t.assertEqual(envelope['request_sha256'], hashlib.sha256(request).hexdigest())
        t.assertEqual(envelope['manifest_sha256'], hashlib.sha256(manifest).hexdigest())
        t.assertEqual(json.loads(request)['registration_id'], folder.name)
        rows = {row['path']: (row['sha256'], row['bytes']) for row in json.loads(manifest)['files']}
        found = {}
        for path in folder.rglob('*'):
            info = path.lstat()
            if stat.S_ISDIR(info.st_mode):
                t.assertEqual(stat.S_IMODE(info.st_mode) & 0o777, 0o755, path)
                continue
            t.assertTrue(stat.S_ISREG(info.st_mode), path)
            t.assertEqual((stat.S_IMODE(info.st_mode), info.st_nlink), (0o644, 1), path)
            if path.relative_to(folder).parts[0] == 'reading':
                data = path.read_bytes()
                found[path.relative_to(folder / 'reading').as_posix()] = (hashlib.sha256(data).hexdigest(), len(data))
        t.assertEqual(found, rows)
        t.assertEqual(sorted(p.name for p in folder.iterdir()),
                      ['hearting-inbox.json', 'hearting-manifest.json', 'hearting-request.json', 'reading'])
        return json.loads(request)

    def result_file(self, folder: Path) -> Path:
        return self.root / 'results' / folder.parent.name / (folder.name + '.json')

    def write(self, folder: Path, code: int, reply, /, clear=True, **changes) -> Path:
        """One result, moved into place, then the bundle cleared (`changes` for a result that is not ours)."""
        envelope = self.envelope(folder)
        data = {'schema': 'cairn.nas-inbox-result/v1', **{k: envelope[k] for k in (
            'inbox_id', 'host', 'registration_id', 'attempt', 'request_sha256')},
                'at': '2026-12-23T02:00:01.000Z', 'exit': code, 'reply': reply, **changes}
        path = self.result_file(folder)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name('.' + path.name)
        tmp.write_text(json.dumps(data, ensure_ascii=False))
        os.replace(tmp, path)
        if clear:
            shutil.rmtree(folder)
        return path

    def take(self, folder: Path | None = None) -> dict:
        """Register one bundle: `stored`, or `duplicate` with the first sequence for the same content and request."""
        folder = folder or self.bundles()[0]
        request = self.check(folder)
        same = (request['artifact']['id'], request['revision']['id'], request['attention']['id'])
        reply = {'ok': True, 'status': 'duplicate' if same in self.seen else 'stored', 'registration_id': folder.name,
                 'sequence': self.seen.setdefault(same, len(self.seen) + 1)}
        self.write(folder, 0, reply)
        return request


class InboxTests(CairnRegisterTests):
    """A host without a Cairn server: the waiting copy goes to Cairn's inbox and its answer is read there."""

    def setUp(self):
        super().setUp()
        self.cairn = CairnSide(self, self.base / 'shared')
        self.cairn.open()
        self.host = 'host-a'
        self.set_inbox()

    # -- fixtures -------------------------------------------------------
    def set_inbox(self, **values):
        data = {'schema_version': 1, 'inbox_path': str(self.cairn.root), 'host': self.host, 'synthetic': True, **values}
        self.set_cairn(json.dumps(data))

    @contextlib.contextmanager
    def here(self):
        with mock.patch.dict(os.environ, {'XDG_CONFIG_HOME': str(self.config), 'XDG_STATE_HOME': str(self.state),
                                          'HOME': str(self.base / 'home'), 'FLEET_NOW_LANG': 'en'}):
            yield

    def look_again(self, late=0.0) -> C.Turn:
        """What waits, tried once more by the command's own code; `late`: how long a placement counts as just made."""
        with self.here(), mock.patch.object(C, 'RESULT_LATE_SECONDS', late):
            turn = C.Turn(self.show_state(), D._translator())
            turn.sweep()
        self.assertIsNone(turn.failed)
        return turn

    def lines(self) -> str:
        with self.here():
            return '\n'.join(C.Turn(self.show_state(), D._translator()).page_lines(self.bundle()))

    def record_file(self, rid: str, server_root=None) -> Path:
        return next((self.show_state() / 'cairn' / 'records').glob(f'*/{C.inbox_key(self.host)}/{rid}.json'))

    def pending_folder(self, rid: str, server_root=None) -> Path:
        return self.show_state() / 'cairn' / 'pending' / C.inbox_key(self.host) / rid

    def another_host(self, host: str):
        """The same page handed over from another server: its own setting and state, the same inbox."""
        self.host, self.state, self.config = host, self.base / f'state-{host}', self.base / f'config-{host}'
        self.env.update(XDG_STATE_HOME=str(self.state), XDG_CONFIG_HOME=str(self.config))
        self.set_inbox()

    def test_the_person_is_given_the_title_once_cairn_answered(self):
        path = str(self.page_dir / 'index.html')
        [why] = self.blocks(self.show_page().stdout)[1]
        self.assertTrue(why.startswith('  Cairn registration waiting (v1) — it is in the Cairn inbox'), why)
        self.cairn.take()
        self.assertEqual(self.blocks(self.run_show('--status', path).stdout)[1],
                         ['  “실용신안 명세서 v1” (v1) in Cairn artifacts'])

    # -- placing --------------------------------------------------------
    def test_a_page_is_placed_whole_waits_and_is_received_by_cairns_answer(self):
        done = self.run_show(str(self.page_dir / 'index.html'), disk='py:os.umask(0o077)')
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertIn('Cairn registration waiting (v1) — it is in the Cairn inbox, with no answer yet. '
                      'Tried again at the next `hearting show`', done.stdout)
        self.assertEqual((self.calls(), self.ssh_calls(), self.cairn.unseen()), ([], [], []))
        [folder] = self.cairn.bundles()
        rid = self.pointer()['registration_id']
        self.assertEqual((folder.name, folder.parent.name), (rid, 'host-a'))
        request = self.cairn.check(folder)
        self.assertEqual(request['schema'], 'cairn.instant-registration/v1')
        waiting = self.pending_folder(rid)
        for name in ('hearting-request.json', 'hearting-manifest.json'):
            self.assertEqual((folder / name).read_bytes(), (waiting / name).read_bytes())
        self.assertNotIn(str(self.work), ''.join(p.read_text() for p in folder.glob('hearting-*.json')))
        # No answer yet: it stays waiting, and nothing is placed again.
        attempt = self.cairn.envelope(folder)['attempt']
        [again] = self.look_again().retried
        self.assertEqual((again['state'], again['reason']), ('pending', 'inbox-waiting'))
        self.assertEqual(self.cairn.envelope(folder)['attempt'], attempt)
        # The answer: received, the waiting copy gone, and Cairn's own files left to Cairn.
        self.cairn.take()
        [got] = self.look_again().retried
        self.assertEqual((got['state'], got['status'], got['sequence']), ('accepted', 'stored', 1))
        self.assertEqual((self.pending(), self.rec()['state']), ([], 'accepted'))
        self.assertNotIn('placed', self.rec())
        self.assertTrue(self.cairn.result_file(folder).is_file())
        self.assertIn('Already received by the Cairn server', self.show_page().stdout)
        self.assertEqual(self.cairn.bundles(), [])

    def test_the_bundle_is_seen_only_whole_synced_and_noted_in_the_record(self):
        (self.cairn.root / 'inbox.json').unlink()
        self.show_page()
        self.cairn.open()
        synced, seen, rename, fsync = set(), self.base / 'seen', os.rename, os.fsync    # it is placed in a child process

        def note_sync(fd):
            synced.add(os.fstat(fd).st_ino)
            fsync(fd)

        def note_rename(src, dst, **kw):
            if str(src).startswith('.tmp-hreg_'):
                [tmp] = self.cairn.unseen()
                self.assertEqual((tmp.name, tmp.parent.name, self.cairn.bundles()), (src, 'host-a', []))
                seen.write_text(json.dumps([len({p.stat().st_ino for p in (tmp, *tmp.rglob('*'))} - synced), len(synced) > 5,
                                            self.cairn.envelope(tmp)['attempt'] == self.rec()['placed']['attempt']]))
            rename(src, dst, **kw)
        with mock.patch.object(C.os, 'rename', note_rename), mock.patch.object(C.os, 'fsync', note_sync):
            self.look_again()
        self.assertEqual(json.loads(seen.read_text()), [0, True, True])
        self.cairn.check(self.cairn.bundles()[0])

    def test_a_bundle_already_there_is_never_written_over(self):
        (self.cairn.root / 'inbox.json').unlink()
        self.show_page()
        self.cairn.open()
        there = self.cairn.root / 'incoming' / 'host-a' / self.pointer()['registration_id']
        there.mkdir(parents=True)
        (there / 'earlier').write_text('kept')
        [again] = self.look_again().retried
        self.assertEqual((again['state'], again['reason']), ('pending', 'inbox-waiting'))
        self.assertEqual(([p.name for p in there.iterdir()], self.cairn.unseen()), (['earlier'], []))
        shutil.rmtree(there)
        self.look_again()
        self.cairn.check(there)

    def test_a_folder_that_could_not_be_finished_is_removed_and_waits(self):
        (self.cairn.root / 'inbox.json').unlink()
        self.show_page()
        self.cairn.open()
        put, names = C._put, []

        def full(parent, name, chunks):
            names.append(name)
            if len(names) == 3:
                raise OSError(28, 'No space left on device')
            return put(parent, name, chunks)
        with mock.patch.object(C, '_put', full):
            [again] = self.look_again().retried
        self.assertEqual((again['state'], again['reason']), ('pending', 'inbox-write'))
        self.assertEqual((self.cairn.unseen(), self.cairn.bundles()), ([], []))
        self.assertNotIn('placed', self.rec())
        self.look_again()
        self.cairn.take()

    # -- the inbox itself -------------------------------------------------
    def test_nothing_is_placed_in_what_is_not_an_open_inbox(self):
        self.cairn.open(schema='someone.else/v1')
        done = self.show_page()
        self.assertIn('Cairn registration waiting (v1) — the `inbox.json` in the set folder is not a Cairn inbox\'s.',
                      done.stdout)
        path = self.cairn.root / 'inbox.json'

        def text(value):
            path.unlink(missing_ok=True)
            path.write_text(value)

        def link():
            real = self.base / 'elsewhere.json'
            real.write_text(json.dumps(self.cairn.SAFE))
            path.unlink()
            path.symlink_to(real)
        cases = (('inbox-missing', path.unlink), ('inbox-other', lambda: text('{')), ('inbox-other', lambda: text('[]')),
                 ('inbox-other', lambda: text('[' * 100000)), ('inbox-other', link),
                 ('inbox-other', lambda: text(json.dumps({**self.cairn.SAFE, 'pad': 'x' * C.MAX_INBOX_FILE}))),
                 ('inbox-other', lambda: self.cairn.open(inbox_id=...)),
                 ('inbox-no-plain', lambda: self.cairn.open(accepts=['sealed'])),
                 ('inbox-no-plain', lambda: self.cairn.open(accepts=...)),
                 # `paused` beside any of them changes nothing: still not placed, for the same reason.
                 ('inbox-no-plain', lambda: self.cairn.open(accepts=['sealed'], paused='점검')),
                 ('inbox-other', lambda: self.cairn.open(schema='someone.else/v1', paused='점검')))
        for reason, change in cases:
            change()
            [again] = self.look_again().retried
            self.assertEqual((again['state'], again['reason']), ('pending', reason))
            self.assertFalse((self.cairn.root / 'incoming').exists(), reason)
        self.cairn.open()
        self.look_again()
        self.cairn.take()
        self.look_again()
        self.assertEqual(self.rec()['state'], 'accepted')

    def test_a_paused_inbox_still_gets_the_page_and_its_reason_shows_until_lifted(self):
        plain = 'it is in the Cairn inbox, with no answer yet. Tried again'
        paused = 'it is in the Cairn inbox, with no answer yet; Cairn says: 디스크 여유가 부족함(…/store). Tried again'
        self.cairn.open(paused='디스크 여유가 부족함(/srv/cairn/store)')
        self.assertIn(paused, self.show_page().stdout)
        [folder] = self.cairn.bundles()
        self.cairn.check(folder)
        self.assertEqual({k: self.info()[k] for k in ('state', 'reason', 'detail')},
                         {'state': 'pending', 'reason': 'inbox-paused', 'detail': '디스크 여유가 부족함(…/store)'})
        attempt = self.cairn.envelope(folder)['attempt']
        # Lifted, then written again while the page waits: the line follows, and nothing is placed again.
        for change, words in (({}, plain), ({'paused': '디스크 여유가 부족함(/srv/cairn/store)'}, paused), ({}, plain)):
            self.cairn.open(**change)
            self.look_again()
            self.assertIn(words, self.lines())
            self.assertEqual('detail' in self.info(), bool(change))
            self.assertEqual(self.cairn.envelope(folder)['attempt'], attempt)
        # A long reason is cut, and one that is no text still says there is one.
        for reason, shown in (('가' * 400, '가' * 300), (True, '?')):
            self.cairn.open(paused=reason)
            self.look_again()
            self.assertEqual(self.info()['detail'], shown)

    def test_an_answer_already_written_counts_while_the_inbox_is_paused(self):
        self.show_page()
        self.cairn.take()
        self.cairn.open(paused='점검')
        self.look_again()
        self.assertEqual(self.rec()['state'], 'accepted')

    def test_a_new_inbox_folder_gets_what_waits(self):
        self.show_page()
        self.cairn = CairnSide(self, self.base / 'moved')
        self.cairn.open(inbox_id='inbox-two')
        self.set_inbox()
        self.look_again(late=600)
        [folder] = self.cairn.bundles()
        self.assertEqual(self.cairn.envelope(folder)['inbox_id'], 'inbox-two')

    # -- answers ----------------------------------------------------------
    def test_a_refusal_shows_cairns_reason_and_handing_over_again_is_a_new_attempt(self):
        self.show_page()
        cases = [(4, name) for name in ('inbox-envelope', 'inbox-encoding', 'inbox-manifest', 'inbox-file-mismatch',
                                        'inbox-unlisted-file', 'inbox-too-large', 'inbox-unsafe-file')]
        attempts = set()
        for code, reason in [*cases, (4, 'reading-file-unavailable'), (2, 'usage-reason')]:
            [folder] = self.cairn.bundles()
            attempts.add(self.cairn.envelope(folder)['attempt'])
            self.cairn.write(folder, code, {'ok': False, 'status': 'rejected', 'registration_id': folder.name,
                                            'reason': reason, 'detail': '파일 /srv/cairn/in/그림.png이 목록과 다릅니다.'})
            self.look_again()
            record = self.rec()
            self.assertEqual((record['state'], record['reason'], record['code'], record['detail']),
                             ('fix', reason, code, '파일 …/그림.png이 목록과 다릅니다.'))
            self.assertIn(f'refused (v1) — 파일 …/그림.png이 목록과 다릅니다. Fix it, then hand this page over again to '
                          f'register it ({reason})', self.lines())
            self.assertEqual(self.pending(), [folder.name])
            self.assertEqual(self.look_again().retried, [])         # refused stays until handed over again
            # Handed over again: the earlier answer, still there, is not this attempt's.
            with self.here():
                turn = C.Turn(self.show_state())
                turn._attempt(record['artifact_id'], folder.name, 8, source=(self.page_dir, [], ''))
            self.assertEqual(self.rec()['reason'], 'inbox-waiting')
        self.assertEqual(len(attempts), len(cases) + 2)
        self.cairn.take()
        self.look_again()
        self.assertEqual(self.rec()['state'], 'accepted')

    def test_an_answer_that_is_not_to_this_attempt_or_not_whole_is_never_used(self):
        self.show_page()
        [folder] = self.cairn.bundles()
        rid = folder.name
        good = {'ok': True, 'status': 'stored', 'registration_id': rid, 'sequence': 7}
        path = self.cairn.result_file(folder)
        for changes in ({'attempt': 'f' * 32}, {'request_sha256': '0' * 64}, {'inbox_id': 'inbox-two'}, {'host': 'host-c'},
                        {'registration_id': 'hreg_' + '0' * 32}, {'schema': 'cairn.nas-inbox-result/v2'}, {'exit': 75},
                        {'exit': 1}, {'exit': True}, {'exit': '0'}, {'reply': 'stored'}, {'reply': {**good, 'sequence': 0}},
                        {'reply': {**good, 'registration_id': 'hreg_x'}}, {'pad': 'x' * C.MAX_INBOX_FILE}):
            self.cairn.write(folder, 0, good, clear=False, **changes)
            [again] = self.look_again().retried
            self.assertEqual((again['state'], again['reason']), ('pending', 'inbox-waiting'), changes)
        real = self.base / 'result.json'
        os.replace(self.cairn.write(folder, 0, good, clear=False), real)
        for make in (lambda: path.write_text('{"schema": "cairn.nas'), lambda: path.write_text('[' * 100000),
                     lambda: path.symlink_to(real), lambda: os.mkfifo(path), path.mkdir):
            make()
            [again] = self.look_again().retried
            self.assertEqual((again['state'], again['reason']), ('pending', 'inbox-waiting'))
            path.rmdir() if path.is_dir() and not path.is_symlink() else path.unlink()
        self.cairn.write(folder, 0, good)
        self.look_again()
        self.assertEqual((self.rec()['state'], self.rec()['sequence']), ('accepted', 7))

    def test_a_lost_answer_places_the_same_bundle_again_and_is_a_duplicate(self):
        self.show_page()
        [folder] = self.cairn.bundles()
        first, request = self.cairn.envelope(folder), (folder / 'hearting-request.json').read_bytes()
        self.cairn.take()
        self.cairn.result_file(folder).unlink()
        self.look_again(late=600)                   # just placed: its answer may only be late to show
        self.assertEqual(self.cairn.bundles(), [])
        self.look_again()
        self.assertEqual((folder / 'hearting-request.json').read_bytes(), request)
        self.assertNotEqual(self.cairn.envelope(folder)['attempt'], first['attempt'])
        self.cairn.take()
        self.look_again()
        self.assertEqual((self.rec()['status'], self.rec()['sequence']), ('duplicate', 1))

    def test_the_refresh_workers_turn_reads_the_answer(self):
        self.show_page()
        self.cairn.take()
        with self.here():
            self.assertTrue(C.waiting_here())
            C.retry_waiting()
            self.assertFalse(C.waiting_here())
        self.assertEqual(self.rec()['state'], 'accepted')

    def test_a_missing_record_comes_back_from_its_waiting_copy_with_the_bare_label(self):
        self.show_page()
        rid = self.pointer()['registration_id']
        before = self.rec()
        self.record_file(rid).unlink()
        self.look_again()
        self.assertEqual({k: self.rec()[k] for k in ('label', 'created_at', 'request')},
                         {k: before[k] for k in ('label', 'created_at', 'request')})
        self.assertEqual(self.rec()['label'], 'v1')

    # -- blocked folders ----------------------------------------------------
    def test_a_file_really_under_a_blocked_folder_keeps_the_page_here(self):
        wall = self.work / 'company'
        self.set_inbox(blocked_folders=[str(self.work / 'by-another-name')])
        (self.work / 'by-another-name').symlink_to(wall)
        page = self.make_page(wall / 'team', 'Company page', 'x')
        (self.work / 'link').symlink_to(wall / 'team')
        done = self.show_page(self.work / 'link')
        self.assertIn('Not registered on Cairn (v1) — a file of it is under a folder this server\'s setting does not send '
                      'from (`blocked_folders`)', done.stdout)
        self.assertEqual((self.cairn.bundles(), self.cairn.unseen(), self.pending()), ([], [], []))
        self.assertEqual(self.rec(page)['state'], 'unsent')
        # One file is enough, wherever the page is; a folder that only begins alike is not under it.
        self.set_inbox(blocked_folders=[str(self.page_dir / 'figures')])
        self.assertIn('blocked_folders', self.show_page().stdout)
        self.assertEqual(self.cairn.bundles(), [])
        self.set_inbox(blocked_folders=[str(self.page_dir / 'fig'), str(wall)])
        self.show_page()
        self.assertEqual(len(self.cairn.bundles()), 1)

    def test_a_folder_blocked_later_stops_what_waits_from_before(self):
        (self.cairn.root / 'inbox.json').unlink()
        self.show_page()
        self.cairn.open()
        self.set_inbox(blocked_folders=[str(self.reports)])
        [again] = self.look_again().retried
        self.assertEqual((again['state'], again['reason']), ('unsent', 'blocked-folder'))
        self.assertFalse((self.cairn.root / 'incoming').exists())

    def test_with_blocked_folders_a_rebuilt_record_waits_for_a_new_hand_over(self):
        (self.cairn.root / 'inbox.json').unlink()
        self.show_page()
        self.cairn.open()
        self.set_inbox(blocked_folders=['/company'])
        self.record_file(self.pointer()['registration_id']).unlink()
        [again] = self.look_again().retried         # where its files are from is not known any more
        self.assertEqual((again['state'], again['reason']), ('unsent', 'no-record'))
        self.assertFalse((self.cairn.root / 'incoming').exists())
        self.show_page()
        self.cairn.take()

    def link_into(self, wall: Path, path: Path, change=None) -> str:
        """Move a metadata file under `wall` and link it back; its text as sent before."""
        data = json.loads(path.read_text()) if path.exists() else {}
        real = wall / f'{len(list(wall.iterdir()))}-{path.name}'
        real.write_text(json.dumps({**data, **(change or {})}, ensure_ascii=False))
        path.unlink(missing_ok=True)
        path.symlink_to(real)

    def test_a_metadata_file_under_a_blocked_folder_keeps_the_page_here(self):
        """Every file the request has words or IDs from is checked like the page's own files."""
        wall = self.work / 'company'
        wall.mkdir()
        self.set_inbox(blocked_folders=[str(wall)])
        campaign = self.reports / 'campaigns' / '2026-12-16_2026-12-16-patent'
        cycle = campaign / '2026-12-16_draft'
        by_hand = self.reports / 'campaigns' / '2026-12-16_patent'
        listed = {'artifact_revisions': [{'artifact_id': 'COMPANY-ID', 'locator': {'path': 'artifacts/spec/index.html'}}]}
        opened = self.reports / '.runtime' / 'artifact-producer' / 'v1' / 'open-manifests' / f"cyc_{'d' * 32}.json"
        opened.parent.mkdir(parents=True)
        by_hand.mkdir()
        cases = (('meta.json', campaign / 'meta.json', {'campaign': {'title': 'COMPANY-TITLE'}}),
                 ('a sibling meta.json', by_hand / 'meta.json', {'campaign': {'title': 'COMPANY-TITLE'}}),
                 ('root-identity.json', self.reports / '.runtime' / 'artifact-admission' / 'v1' / 'root-identity.json',
                  {'repository_id': 'repo_' + 'c' * 32}),
                 ('manifest.json', cycle / 'manifest.json', listed), ('an open manifest', opened, listed),
                 ('.cycle.json', cycle / '.cycle.json', None))
        for name, path, change in cases:
            with self.subTest(name):
                kept = path.read_text() if path.exists() else None
                own = (campaign / 'meta.json').read_text()
                if path.parent == by_hand:              # the title comes from the folder with the same key
                    (campaign / 'meta.json').write_text('{}')
                self.link_into(wall, path, change)
                done = self.show_page()
                self.assertIn('Not registered on Cairn (v1) — a file of it is under a folder this server\'s setting does '
                              'not send from (`blocked_folders`)', done.stdout)
                self.assertFalse((self.cairn.root / 'incoming').exists())
                path.unlink()
                if kept is not None:
                    path.write_text(kept)
                (campaign / 'meta.json').write_text(own)
        # With the files back in their place the same page goes, and nothing of the blocked ones is in its request.
        self.show_page()
        [folder] = self.cairn.bundles()
        request = self.cairn.check(folder)
        self.assertNotIn('COMPANY', json.dumps(request))
        self.assertIn('실용신안 등록 준비', request['work']['title'])
        self.assertEqual((request['project']['id'], request['revision']['label']), (self.repo_id, 'v1 · host-a'))

    def test_a_temporary_page_called_from_a_blocked_folder_keeps_here(self):
        scratch = BoundaryTests.scratch_folder(self)
        page = self.make_page(scratch / 'draft', 'Draft', 'x')
        company = self.work / 'company' / 'secret-project'
        (company / '.git').mkdir(parents=True)
        self.set_inbox(blocked_folders=[str(self.work / 'company')])
        done = self.show_page(page, cwd=company)
        self.assertIn('Not registered on Cairn (v1) — a file of it is under a folder this server\'s setting does not send '
                      'from (`blocked_folders`)', done.stdout)
        self.assertEqual((self.cairn.bundles(), self.cairn.unseen()), ([], []))
        # Called from elsewhere it goes, with that project's name and IDs.
        self.show_page(page, cwd=self.work / 'proj')
        [folder] = self.cairn.bundles()
        request = self.cairn.check(folder)
        self.assertEqual((request['project'], request['origin']),
                         ({'id': self.repo_id, 'title': 'proj'}, {'repository_id': self.repo_id}))
        self.assertNotIn('secret-project', json.dumps(request))

    UNKNOWN = ('Not registered on Cairn (v{}) — this server blocks folders (`blocked_folders`), and which project a page from '
               'a temporary folder belongs to is not known; unless that project is blocked, hand it over again from the '
               "project's folder to register it")

    def test_a_page_outside_a_root_called_from_a_blocked_project_keeps_here(self):
        wall = self.work / 'company'
        caller = wall / 'proj'
        identity = caller / '.agent_reports' / '.runtime' / 'artifact-admission' / 'v1' / 'root-identity.json'
        identity.parent.mkdir(parents=True)
        identity.write_text(json.dumps({'schema_version': 1, 'artifact_root_id': 'root_' + 'f' * 32,
                                        'repository_id': 'repo_' + 'c' * 32, 'issued_at': '2026-12-16T00:00:00Z',
                                        'producer_contract_version': '1'}))
        self.set_inbox(blocked_folders=[str(wall)])
        for name in ('proj', 'other'):      # named like the calling project or not, the request would carry its ID
            with self.subTest(name):
                raw = self.work / 'raw' / name
                (raw / '.git').mkdir(parents=True)
                page = self.make_page(raw / 'data' / 'page', f'Raw blocked page {name}', name)
                done = self.show_page(page, cwd=caller)
                self.assertIn('Not registered on Cairn (v1) — a file of it is under a folder this server\'s setting does '
                              'not send from (`blocked_folders`)', done.stdout)
                self.assertEqual((self.cairn.bundles(), self.cairn.unseen()), ([], []))
                self.assertEqual((self.rec(page)['state'], self.rec(page)['reason']), ('unsent', 'blocked-folder'))

    def test_with_folders_to_block_a_temporary_page_goes_only_from_a_known_project(self):
        scratch, proj = BoundaryTests.scratch_folder(self), self.work / 'proj'
        (scratch / 'clone' / '.git').mkdir(parents=True)        # a repository in a temporary folder says nothing either
        self.set_inbox(blocked_folders=[str(self.work / 'company')])
        page = self.make_page(scratch / 'draft', 'Draft', 'first')
        for cwd in (scratch, scratch / 'clone'):
            self.assertIn(self.UNKNOWN.format(1), self.show_page(page, cwd=cwd).stdout)
        korean = self.show_page(page, cwd=scratch, extra={'FLEET_NOW_LANG': 'ko'}).stdout
        self.assertIn('임시 폴더의 페이지가 어느 프로젝트의 것인지 알 수 없음. 막히지 않은 프로젝트라면 그 폴더에서 다시 건네면 등록', korean)
        self.assertIn('unknown-caller', json.dumps(self.json_show(page, cwd=scratch)['bundle']['cairn']))
        self.assertEqual((self.cairn.bundles(), self.cairn.unseen(), self.pending()), ([], [], []))
        self.show_page(page, cwd=proj)
        [folder] = self.cairn.bundles()
        self.assertEqual(self.cairn.check(folder)['project'], {'id': self.repo_id, 'title': 'proj'})
        # A new version called from the temporary folder: the project known before does not say where this one is from.
        self.cairn.take()
        self.make_page(page, 'Draft', 'second')
        self.assertIn(self.UNKNOWN.format(2), self.show_page(page, cwd=scratch).stdout)
        self.assertEqual(self.bundle(page)['about']['project'], 'proj')         # the list still names it
        self.assertEqual(self.cairn.bundles(), [])
        self.show_page(page, cwd=proj)                          # the same registration, made anew from a known place
        [folder] = self.cairn.bundles()
        self.assertEqual(self.cairn.check(folder)['revision']['label'], 'v2 · host-a')

    def test_a_temporary_page_below_an_artifact_root_is_held_to_the_same_wall(self):
        scratch = BoundaryTests.scratch_folder(self)
        company = self.work / 'company' / 'secret-project'
        (company / '.git').mkdir(parents=True)
        page = self.make_page(scratch / 'copy' / '.agent_reports' / 'research' / 'note', 'Copied note', 'x')
        self.set_inbox(blocked_folders=[str(self.work / 'company')])
        self.assertIn('a file of it is under a folder', self.show_page(page, cwd=company).stdout)
        self.assertIn(self.UNKNOWN.format(1), self.show_page(page, cwd=scratch / 'copy').stdout)
        self.assertEqual(self.cairn.bundles(), [])
        self.show_page(page, cwd=self.work / 'proj')
        self.assertEqual(len(self.cairn.bundles()), 1)

    def test_a_temporary_page_waiting_from_before_folders_were_blocked_stays_here(self):
        scratch = BoundaryTests.scratch_folder(self)
        (self.cairn.root / 'inbox.json').unlink()
        self.show_page(self.make_page(scratch / 'draft', 'Draft', 'x'), cwd=scratch)
        self.cairn.open()
        self.set_inbox(blocked_folders=[str(self.work / 'company')])
        [again] = self.look_again().retried
        self.assertEqual((again['state'], again['reason']), ('unsent', 'unknown-caller'))
        self.assertFalse((self.cairn.root / 'incoming').exists())

    def test_without_folders_to_block_a_temporary_page_goes_from_anywhere(self):
        scratch = BoundaryTests.scratch_folder(self)
        for number, values in enumerate(({}, {'blocked_folders': []})):
            self.set_inbox(**values)
            self.show_page(self.make_page(scratch / f'draft-{number}', 'Draft', str(number)), cwd=scratch)
            self.assertEqual(len(self.cairn.bundles()), number + 1)

    def test_a_request_waiting_with_a_blocked_title_is_made_anew(self):
        wall = self.work / 'company'
        wall.mkdir()
        meta = self.reports / 'campaigns' / '2026-12-16_2026-12-16-patent' / 'meta.json'
        kept = meta.read_text()
        self.link_into(wall, meta, {'campaign': {'title': 'COMPANY-TITLE'}})
        (self.cairn.root / 'inbox.json').unlink()
        self.show_page()
        self.assertIn('COMPANY-TITLE', self.rec()['request'])
        self.cairn.open()
        self.set_inbox(blocked_folders=[str(wall)])
        [again] = self.look_again().retried
        self.assertEqual((again['state'], again['reason']), ('unsent', 'blocked-folder'))
        meta.unlink()
        meta.write_text(kept)
        self.show_page()
        self.assertNotIn('COMPANY', json.dumps(self.cairn.check(self.cairn.bundles()[0])))
        # The same when Cairn refused it before the folder was blocked: one hand-over is enough.
        self.cairn.take()
        self.set_inbox()
        self.link_into(wall, meta, {'campaign': {'title': 'COMPANY-TITLE'}})
        self.make_page(self.page_dir, '실용신안 명세서 v1', 'second')
        self.show_page()
        [folder] = self.cairn.bundles()
        self.assertIn('COMPANY-TITLE', json.dumps(self.cairn.check(folder)))
        self.cairn.write(folder, 4, {'ok': False, 'status': 'rejected', 'reason': 'inbox-manifest'})
        self.look_again()
        self.set_inbox(blocked_folders=[str(wall)])
        meta.unlink()
        meta.write_text(kept)
        self.show_page()
        self.assertNotIn('COMPANY', json.dumps(self.cairn.check(folder)))

    def test_a_page_keeps_its_artifact_id_when_the_manifest_cannot_be_read(self):
        """Blocked folders or not: the producer's ID, or nothing is placed; never another ID for the same page."""
        manifest = self.page_dir.parents[1] / 'manifest.json'
        listed = json.dumps({'artifact_revisions': [
            {'artifact_id': 'art_' + 'e' * 32, 'locator': {'path': 'artifacts/spec/index.html'}}]})
        for walls in ([], [str(self.work / 'company')]):
            with self.subTest(walls=len(walls)):
                self.another_host(f'host-{len(walls)}')
                self.set_inbox(blocked_folders=walls)
                for body, text in (('first', listed), ('second', '{'), ('third', None)):
                    self.make_page(self.page_dir, '실용신안 명세서 v1', body)
                    manifest.unlink(missing_ok=True)
                    if text is not None:
                        manifest.write_text(text)
                    self.show_page()
                requests = [self.cairn.check(p) for p in self.cairn.bundles() if p.parent.name == self.host]
                self.assertEqual({r['artifact']['id'] for r in requests}, {'art_' + 'e' * 32})
                self.assertEqual(sorted(r['revision']['label'] for r in requests),
                                 [f'v{n} · {self.host}' for n in (1, 2, 3)])
        # Fixed before any registration noted its file: nothing goes until the manifest can be read again.
        self.another_host('host-new')
        self.set_inbox(blocked_folders=[str(self.work / 'company')])
        (self.config / 'hearting' / 'cairn-register.json').rename(self.base / 'later.json')
        manifest.write_text(listed)
        self.show_page()
        (self.base / 'later.json').rename(self.config / 'hearting' / 'cairn-register.json')
        manifest.write_text('{')
        self.assertIn('Not registered on Cairn (v1) — the file that gave this page its artifact ID', self.show_page().stdout)
        self.assertEqual([p for p in self.cairn.bundles() if p.parent.name == self.host], [])
        manifest.write_text(listed)
        self.show_page()
        [folder] = [p for p in self.cairn.bundles() if p.parent.name == self.host]
        self.assertEqual(self.cairn.check(folder)['artifact']['id'], 'art_' + 'e' * 32)

    def test_a_producers_id_recorded_from_a_blocked_manifest_never_goes_later(self):
        wall = self.work / 'company'
        wall.mkdir()
        self.set_inbox(blocked_folders=[str(wall)])
        manifest = self.page_dir.parents[1] / 'manifest.json'
        self.link_into(wall, manifest, {'artifact_revisions': [
            {'artifact_id': 'COMPANY-ID', 'locator': {'path': 'artifacts/spec/index.html'}}]})
        self.assertIn('`blocked_folders`', self.show_page().stdout)
        self.assertIn('COMPANY-ID', json.dumps(self.bundle()['first_artifacts']))    # the page's first ID, here only
        manifest.unlink()
        self.assertIn('Not registered on Cairn', self.show_page().stdout)       # nor another ID in its place
        self.assertFalse((self.cairn.root / 'incoming').exists())

    # -- blocked only after it was placed -----------------------------------
    def test_a_folder_blocked_after_placing_leaves_the_state_true_and_says_so(self):
        since = 'a folder of it was blocked after it was placed (`blocked_folders`); what was placed is not taken back'
        refused = {'ok': False, 'status': 'rejected', 'reason': 'inbox-manifest', 'detail': 'the list differs'}
        self.show_page()
        [folder] = self.cairn.bundles()
        self.set_inbox(blocked_folders=[str(self.reports)])
        # Waiting: still waiting, by any command, and never placed again when the bundle is gone.
        turn = self.look_again()
        self.assertEqual([(r['state'], r['reason'], r['blocked_since']) for r in turn.retried],
                         [('pending', 'inbox-waiting', True)])
        self.assertTrue(turn.tail_lines()[1].endswith('Tried again at the next `hearting show` · ' + since))
        out = self.show_page().stdout
        self.assertIn('Cairn registration waiting (v1) — it is in the Cairn inbox, with no answer yet. '
                      'Tried again at the next `hearting show` · ' + since, out)
        kept = self.base / 'kept'
        shutil.copytree(folder, kept)
        shutil.rmtree(folder)
        self.look_again()
        self.assertEqual((self.cairn.bundles(), self.info()['state']), ([], 'pending'))
        # Refused: Cairn's reason. Handed over again it is not placed, and that is what the line says.
        shutil.copytree(kept, folder)
        self.cairn.write(folder, 4, refused)
        self.look_again()
        self.assertIn('refused (v1) — the list differs', self.lines())
        self.assertIn(since, self.lines())
        out = self.show_page().stdout
        self.assertIn('Not registered on Cairn (v1)', out)
        self.assertNotIn(since, out)
        self.assertEqual(self.cairn.bundles(), [])
        # Received, whether the folder was blocked before the answer was read or after.
        self.set_inbox()
        self.show_page()
        self.set_inbox(blocked_folders=[str(self.reports)])
        self.cairn.take()
        self.look_again()
        self.assertIn('eceived by the Cairn server', self.lines())
        self.assertIn(since, self.lines())
        self.assertTrue(self.info()['blocked_since'])
        self.set_inbox()
        self.assertNotIn(since, self.lines())

    # -- the links first ------------------------------------------------------
    def test_the_links_come_before_a_stalled_inbox(self):
        stall = ("import contextlib\nopen_folder = C.Inbox._folder\n@contextlib.contextmanager\n"
                 "def stalled(self, *a, **k):\n    touch('reached')\n    wait_for('go', 12)\n"
                 "    with open_folder(self, *a, **k) as fd:\n        yield fd\nC.Inbox._folder = stalled")
        done = self.start_show(str(self.page_dir / 'index.html'), disk='py:' + stall)
        first = []
        while not any(text.startswith('  State: ') for text in first):
            text = done.stdout.readline()
            self.assertTrue(text, first)
            first.append(text)
        go = self.base / 'flags' / 'go'
        self.assertFalse((self.cairn.root / 'incoming').exists())
        self.assertNotIn('Cairn', ''.join(first))
        waited = time.monotonic()
        go.parent.mkdir(exist_ok=True)
        go.touch()
        rest, err = done.communicate(timeout=60)
        self.assertEqual(done.returncode, 0, err)
        self.assertLess(time.monotonic() - waited, 12)
        after, person = self.blocks(''.join(first) + rest)
        for block in (after, person):       # said in the page's lines, and why it is not there to the person
            self.assertEqual(sum('Cairn registration waiting (v1)' in x for x in block), 1, rest)
        self.assertEqual((''.join(first) + rest).count('  State: '), 1)
        self.assertNotRegex(''.join(first) + rest, r'localhost|127\.0\.0\.1')
        self.assertNotIn('\n\n', ''.join(first) + rest)
        self.assertEqual(len(self.cairn.bundles()), 1)

    # -- a shared folder that does not answer ---------------------------------
    STALLED = 'not placed in the Cairn inbox yet: the shared folder does not answer. Tried again at the next'
    # Every step below the inbox waits for the flag `go`; the command waits one second for all of them.
    STALL = ("import contextlib\nC.INBOX_SECONDS, C.HOLD_SECONDS = 1.0, 0.2\nopen_folder = C.Inbox._folder\n"
             "@contextlib.contextmanager\ndef stalled(self, *a, **k):\n    wait_for('go', 60)\n"
             "    with open_folder(self, *a, **k) as fd:\n        yield fd\nC.Inbox._folder = stalled")
    # Only the second file written stalls: the bundle is half made in its unseen folder.
    STALL_PUT = ("C.INBOX_SECONDS, C.HOLD_SECONDS = 1.0, 0.2\nput, names = C._put, []\n"
                 "def stalled(parent, name, chunks):\n    names.append(name)\n    if len(names) == 2:\n"
                 "        open(os.path.join(os.path.dirname(os.environ['FAKE_SSH_LOG']), 'child'), 'w').write(str(os.getpid()))\n"
                 "        wait_for('go', 60)\n    return put(parent, name, chunks)\nC._put = stalled")

    # Only the sync after the rename stalls: the bundle is placed, and its child does not come back in time.
    STALL_SYNC = ("C.INBOX_SECONDS, C.HOLD_SECONDS = 1.0, 0.2\nfsync = os.fsync\ndef stalled(fd):\n"
                  "    if os.path.basename(os.readlink(f'/proc/self/fd/{fd}')) == 'host-a':\n        wait_for('go', 60)\n"
                  "    fsync(fd)\nos.fsync = stalled")

    # The folder answers every write, a little late each time, and there is much to place; the last file waits for `go`.
    SLOW_PUT = ("C.INBOX_SECONDS, C.HOLD_SECONDS = 2.0, 0.2\nput = C._put\n"
                "def slow(parent, name, chunks):\n    time.sleep(0.1)\n"
                "    if name == C.ENVELOPE:\n        wait_for('go', 60)\n"
                "    return put(parent, name, chunks)\nC._put = slow")
    PLACING = ('being placed in the Cairn inbox: it goes on in the background and is recorded when done; '
               'see `hearting show --status`')
    PLACING_KO = ('케언 접수함에 놓는 중 — 뒤에서 이어 놓고 있고, 끝나면 기록에 남음. `hearting show --status`에서 확인')

    def many_files(self):
        names = [f'figures/n{i}.png' for i in range(40)]
        for name in names:
            (self.page_dir / name).write_bytes(b'\x89PNG-' + name.encode())
        with (self.page_dir / 'index.html').open('a', encoding='utf-8') as page:
            page.write(''.join(f'<img src="{name}">' for name in names))

    def wait_placed(self):
        deadline = time.monotonic() + 30
        while 'sent_at' not in self.rec()['placed'] and time.monotonic() < deadline:
            time.sleep(0.05)

    def timed(self, *args, stall=None, **how):
        started = time.monotonic()
        done = self.run_show(*args, disk='py:' + (stall or self.STALL), timeout=50, **how)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertLess(time.monotonic() - started, 15)         # the stand-in stall lasts sixty seconds
        return done.stdout

    def test_every_command_ends_when_the_shared_folder_does_not_answer(self):
        page = str(self.page_dir / 'index.html')
        out = self.timed(page)
        self.assertIn('  State: ', out)
        self.assertNotRegex(out, r'localhost|127\.0\.0\.1')
        self.assertIn('Cairn registration waiting (v1) — ' + self.STALLED, out)
        rid = self.pointer()['registration_id']
        self.assertEqual((self.pending(), self.rec()['state'], self.rec()['reason']), ([rid], 'pending', 'inbox-stalled'))
        data = json.loads(self.timed(page, '--json'))
        self.assertEqual((data['bundle']['cairn']['state'], data['bundle']['cairn']['reason']), ('pending', 'inbox-stalled'))
        self.assertIn(self.STALLED, self.timed('--status'))
        self.assertFalse((self.cairn.root / 'incoming').exists())
        # The next command, once the folder answers, places it; then its answer is what cannot be read for a while.
        [again] = self.look_again().retried
        self.assertEqual((again['state'], again['reason']), ('pending', 'inbox-waiting'))
        self.cairn.take()
        self.assertIn('it was placed in the Cairn inbox, and the shared folder does not answer', self.timed('--status'))
        self.look_again()
        self.assertEqual(self.rec()['state'], 'accepted')

    def test_a_placement_that_runs_past_the_limit_in_an_answering_folder_is_said_to_be_going_on(self):
        self.many_files()
        out = self.timed(str(self.page_dir / 'index.html'), stall=self.SLOW_PUT)
        self.assertIn('  Cairn registration waiting (v1) — ' + self.PLACING, out.splitlines())
        self.assertNotIn('does not answer', out)
        self.assertNotIn('Tried again', out)
        record = self.rec()
        self.assertEqual((record['state'], record['reason'], 'sent_at' in record['placed']),
                         ('pending', 'inbox-placing', False))
        self.assertIn('  케언 등록 대기(v1) — ' + self.PLACING_KO,
                      self.timed('--status', extra={'FLEET_NOW_LANG': 'ko'}).splitlines())
        (self.base / 'flags' / 'go').touch()
        self.wait_placed()
        self.cairn.check(self.cairn.bundles()[0])
        self.assertIn('it is in the Cairn inbox, with no answer yet', self.lines())

    def test_an_earlier_registration_still_being_placed_is_said_to_be_going_on(self):
        self.many_files()
        (self.cairn.root / 'inbox.json').unlink()
        self.show_page()
        self.cairn.open()
        put, go = C._put, self.base / 'go'

        def slow(parent, name, chunks):
            time.sleep(0.1)
            while name == C.ENVELOPE and not go.exists():
                time.sleep(0.02)
            return put(parent, name, chunks)
        with mock.patch.object(C, 'INBOX_SECONDS', 2.0), mock.patch.object(C, '_put', slow):
            turn = self.look_again()
        self.assertEqual([r['reason'] for r in turn.retried], ['inbox-placing'])
        self.assertTrue(turn.tail_lines()[1].endswith(' — still waiting: ' + self.PLACING), turn.tail_lines())
        go.touch()
        self.wait_placed()

    def test_all_steps_of_a_command_share_one_limit(self):
        for name in ('one', 'two', 'three'):
            self.show_page(self.make_page(self.reports / 'research' / name, name, name))
        folder = C.Inbox._folder

        @contextlib.contextmanager
        def slow(inbox, *parts, **how):
            time.sleep(20)
            with folder(inbox, *parts, **how) as fd:
                yield fd
        started = time.monotonic()
        with mock.patch.object(C, 'INBOX_SECONDS', 0.6), mock.patch.object(C.Inbox, '_folder', slow):
            turn = self.look_again()
            with self.here():
                self.assertIn('(not usable now: inbox-stalled)', C.validate_user_config()['detail'])
        self.assertLess(time.monotonic() - started, 8)
        self.assertEqual([r['reason'] for r in turn.retried], ['inbox-unread'])    # the others wait for the next command

    def test_a_placement_cut_off_finishes_once_and_is_never_seen_half_made(self):
        out = self.timed(str(self.page_dir / 'index.html'), stall=self.STALL_PUT)
        self.assertIn(self.STALLED, out)
        self.assertEqual((len(self.cairn.unseen()), self.cairn.bundles()), (1, []))
        # While it still hangs, no other command places the same registration beside it.
        self.assertEqual(self.look_again().retried, [])
        self.assertIn('another command is sending it', self.timed(str(self.page_dir / 'index.html'), stall=self.STALL_PUT))
        self.assertEqual((len(self.cairn.unseen()), self.cairn.bundles()), (1, []))
        before = self.rec()
        attempt = before['placed']['attempt']
        (self.base / 'flags' / 'go').touch()
        deadline = time.monotonic() + 20
        while 'sent_at' not in self.rec()['placed'] and time.monotonic() < deadline:
            time.sleep(0.05)
        [folder] = self.cairn.bundles()
        self.cairn.check(folder)
        self.assertEqual((self.cairn.envelope(folder)['attempt'], self.cairn.unseen()), (attempt, []))
        self.assertEqual([self.rec()[k] for k in ('tries', 'last_try_at')], [before[k] for k in ('tries', 'last_try_at')])
        self.assertIn('it is in the Cairn inbox, with no answer yet', self.lines())
        # Taken with its answer late to show, it is not placed a second time; then the answer is its own.
        self.cairn.take()
        result = self.cairn.result_file(folder)
        result.rename(self.base / 'late.json')
        self.look_again(late=600)
        self.assertEqual(self.cairn.bundles(), [])
        (self.base / 'late.json').rename(result)
        self.look_again()
        self.assertEqual((self.rec()['state'], self.rec()['status']), ('accepted', 'stored'))

    def test_a_bundle_placed_whose_child_does_not_come_back_is_said_to_be_placed(self):
        out = self.timed(str(self.page_dir / 'index.html'), stall=self.STALL_SYNC)
        self.assertIn('it is in the Cairn inbox, with no answer yet', out)
        [folder] = self.cairn.bundles()
        record = self.rec()
        self.assertEqual((record['reason'], record['tries']), ('inbox-waiting', 1))
        self.assertIsNotNone(C._ms(record['placed']['sent_at']))
        # Cairn takes it, its answer late to show; the child ends. It is not placed a second time.
        self.cairn.take()
        result = self.cairn.result_file(folder)
        result.rename(self.base / 'late.json')
        (self.base / 'flags' / 'go').touch()
        deadline = time.monotonic() + 20
        while not self.look_again(late=600).retried and time.monotonic() < deadline:     # held until the child ends
            time.sleep(0.05)
        self.assertEqual((self.cairn.bundles(), self.rec()['reason']), ([], 'inbox-waiting'))
        (self.base / 'late.json').rename(result)
        self.look_again()
        self.assertEqual((self.rec()['state'], self.rec()['status']), ('accepted', 'stored'))

    def test_the_command_writing_at_the_same_moment_does_not_take_back_that_it_was_placed(self):
        (self.cairn.root / 'inbox.json').unlink()
        self.show_page()
        self.cairn.open()
        fsync, after = os.fsync, []

        def command_writes(fd):         # its own word, from what it read before the child wrote
            if os.path.basename(os.readlink(f'/proc/self/fd/{fd}')) == 'host-a':
                record = self.rec()
                placed = {k: v for k, v in record['placed'].items() if k != 'sent_at'}
                self.record_file(record['registration_id']).write_text(json.dumps(
                    {**record, 'placed': placed, 'reason': 'inbox-stalled', 'tries': 7}))
            fsync(fd)

        def here(work, seconds, **how):
            value = work()
            after.append(self.rec())
            return value
        with mock.patch.object(C, '_apart', here), mock.patch.object(C.os, 'fsync', command_writes):
            self.look_again()
        self.assertEqual((after[-1]['reason'], after[-1]['tries'], 'sent_at' in after[-1]['placed']),
                         ('inbox-waiting', 7, True))

    def test_a_command_called_with_its_stdin_closed_keeps_the_limit_and_the_record(self):
        page = str(self.page_dir / 'index.html')
        done = self.run_show(page, before=lambda: os.close(0))
        self.assertIn('it is in the Cairn inbox, with no answer yet', done.stdout)
        self.assertIsNotNone(C._ms(self.rec()['placed']['sent_at']))
        self.cairn.take()
        self.look_again()
        self.assertEqual(self.rec()['state'], 'accepted')
        self.make_page(self.page_dir, '실용신안 명세서 v1', 'second')
        self.assertIn(self.STALLED, self.timed(page, stall=self.STALL_PUT, before=lambda: os.close(0)))
        self.assertNotIn('sent_at', self.rec()['placed'])

    def test_the_child_keeps_only_what_it_is_given_whatever_its_number(self):
        code = ("import json, os, sys\nsys.path.insert(0, sys.argv[1])\nimport cairn_register as C\n"
                "keep = tuple(int(n) for n in sys.argv[3].split(','))\nout = os.open(sys.argv[2], os.O_RDWR | os.O_CREAT)\n"
                "os.dup2(out, 40)\nfor fd in keep:\n    os.dup2(40, fd)\n"
                "same = lambda fd: os.path.samestat(os.fstat(fd), os.stat(sys.argv[2]))\n"
                "def alive(fd):\n    try:\n        return bool(os.fstat(fd))\n    except OSError:\n        return False\n"
                "seen = C._apart(lambda: [[fd for fd in range(64) if alive(fd)], [fd for fd in range(3) if alive(fd) and same(fd)],"
                " all(same(fd) for fd in keep)], 5, keep=keep)\nos.write(40, json.dumps(seen).encode())\n")
        for keep in ((0,), (1,), (2,), (0, 1), (0, 2), (0, 1, 2), (0, 9), (9,), (20, 30)):
            with self.subTest(keep=keep):
                path = self.base / 'seen.json'
                path.unlink(missing_ok=True)
                subprocess.run([sys.executable, '-c', code, str(HERE), str(path), ','.join(map(str, keep))], env=self.env,
                               timeout=60, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                alive, low, kept = json.loads(path.read_text())
                self.assertTrue(kept)
                self.assertEqual(low, [fd for fd in keep if fd < 3])        # nothing else stands in for stdio
                self.assertTrue({0, 1, 2, *keep} <= set(alive))
                self.assertEqual(len(alive), len({0, 1, 2, *keep}) + 1)     # and the pipe its answer goes through

    def test_a_placement_that_died_is_placed_by_the_next_command(self):
        self.timed(str(self.page_dir / 'index.html'), stall=self.STALL_PUT)
        os.kill(int((self.base / 'child').read_text()), signal.SIGKILL)
        deadline = time.monotonic() + 20
        while not self.cairn.bundles() and time.monotonic() < deadline:
            self.look_again(late=600)           # at once, not after the time an answer may be late
        [folder] = self.cairn.bundles()
        self.cairn.take(folder)
        self.look_again()
        self.assertEqual((self.rec()['state'], len(self.cairn.unseen())), ('accepted', 1))     # Cairn clears the rest

    # -- several hosts, one Cairn -------------------------------------------
    def hand_over_from(self, host: str, page=None) -> dict:
        """The request one host places for a page, with Cairn's answer read back."""
        if host != self.host:
            self.another_host(host)
        self.show_page(page)
        request = self.cairn.take()
        self.look_again()
        return {**request, 'answer': self.rec(page)}

    def test_no_repository_is_told_through_an_inbox(self):
        project = LaterRepository.root(self, 'late')
        first = LaterRepository.page(self, project, 'first')
        self.show_page(first)
        self.cairn.take()
        LaterRepository.number(self, project, LaterRepository.ONE)
        for name in ('second', 'third'):
            self.show_page(LaterRepository.page(self, project, name))
            self.cairn.take()
        self.show_page(LaterRepository.page(self, project, 'third'))
        self.assertEqual((self.rec(first)['state'], [k for k in self.rec(first) if k.startswith('origin_')]),
                         ('accepted', []))
        self.assertFalse((self.show_state() / 'cairn' / 'origin').exists())

    def test_two_hosts_handing_one_page_are_two_registrations_of_one_artifact(self):
        first, second = self.hand_over_from('host-a'), self.hand_over_from('host-c')
        self.assertNotEqual(first['registration_id'], second['registration_id'])
        self.assertEqual(first['artifact']['id'], second['artifact']['id'])         # below a root with an identity
        self.assertEqual(first['artifact']['id'], D.artifact_ref(str(self.page_dir), 'index.html')['artifact_id'])
        self.assertEqual((second['answer']['status'], second['answer']['sequence']), ('duplicate', 1))
        self.assertEqual((first['revision']['label'], second['revision']['label']), ('v1 · host-a', 'v1 · host-c'))

    def test_two_hosts_versions_of_one_artifact_never_share_a_label(self):
        first = self.hand_over_from('host-a')
        self.make_page(self.page_dir, '실용신안 명세서 v1', 'changed on the other host')
        second = self.hand_over_from('host-c')
        self.assertEqual(first['artifact']['id'], second['artifact']['id'])
        self.assertNotEqual(first['revision']['id'], second['revision']['id'])
        self.assertNotEqual(first['revision']['label'], second['revision']['label'])
        self.make_page(self.page_dir, '실용신안 명세서 v1', 'and once more')
        third = self.hand_over_from('host-c')
        self.assertEqual((third['revision']['label'], third['answer']['label']), ('v2 · host-c', 'v2'))

    def test_an_artifact_named_by_its_path_alone_is_apart_for_each_host(self):
        outside = self.make_page(self.work / 'plain', 'Outside every root', 'x')
        nameless = self.make_page(self.work / 'same-name' / '.agent_reports' / 'research' / 'r', 'No identity', 'x')
        for page, key in ((outside, f'host-path\n{outside}/index.html'),
                          (nameless, 'project:same-name\nresearch/r/index.html')):
            with self.subTest(page.name):
                ids = [self.hand_over_from(host, page)['artifact']['id'] for host in ('host-a', 'host-c')]
                here = 'show_' + hashlib.sha256(key.encode()).hexdigest()[:32]
                self.assertEqual(D.artifact_ref(str(page), 'index.html')['artifact_id'], here)     # as before
                self.assertEqual(len({*ids, here}), 3)


# The line to the other servers. `way` beside the test's folders says how it is now; each server is a home of its own.
SERVER_SSH = r"""#!/usr/bin/env python3
import json, os, subprocess, sys, time
base, argv = os.environ['SERVERS'], sys.argv[1:]
way = open(base + '/way').read().split() if os.path.exists(base + '/way') else ['open']
with open(base + '/ssh.log', 'a') as log:
    log.write(json.dumps({'argv': argv, 'way': way[0], 'env': sorted(os.environ), 't': time.time()}) + '\n')
name = argv[-2].split('@')[-1].split('.')[0]
if name == 'laptop':
    if way[0] == 'no-laptop':
        sys.exit(255)
    os.environ['HOME'] = os.environ['FAKE_LAPTOP_HOME']
    os.execvp('sh', ['sh', '-c', argv[-1]])
said = {'off': 'ssh: connect to host %s port 22: Connection timed out\n', 'key': 'Host key verification failed.\n%.0s',
        'closed': 'u@%s: Permission denied (publickey).\n'}.get(way[0])
if said:
    sys.stderr.write(said % name); sys.exit(255)
if way[0] == 'stuck':       # the line is up, and the command there neither reads nor answers
    time.sleep(60)
home = os.path.join(base, name)
env = {'HOME': home, 'PATH': '/usr/bin:/bin', 'LANG': 'C.UTF-8', 'SERVERS': base, 'HEARTING_TEST_ISOLATED': '1',
       'CAIRN_WORK_HOME_ALLOW_SYNTHETIC': '1'}
call = subprocess.Popen(['sh', '-c', argv[-1]], env=env, stdin=subprocess.PIPE, start_new_session=True,
                        stdout=subprocess.DEVNULL if way[0] in ('cut', 'half') else None)
if way[0] == 'slow':        # what the line carries takes this many seconds more
    time.sleep(float(way[1]))
left = int(way[1]) if way[0] in ('half', 'still') else None
try:
    while chunk := os.read(0, 1 << 16 if left is None else min(left, 1 << 16)):
        call.stdin.write(chunk)
        if way[0] == 'thin':        # so many bytes a second, and never a pause
            time.sleep(len(chunk) / int(way[1]))
        if left is not None:
            left -= len(chunk)
            if not left:
                break
    if way[0] != 'still':   # the line is up and carries nothing more
        call.stdin.close()
except OSError:
    pass
code = call.wait()
if way[0] in ('cut', 'half'):       # broken off: before the answer, or in the middle of the copy
    sys.stderr.write('client_loop: send disconnect: Broken pipe\r\n'); sys.exit(255)
sys.exit(code)
"""
# `hearting run <utility> <argument>` on a server; `hearting-is` in its home makes it an older one.
SERVER_HEARTING = r"""#!/bin/sh
was=$(cat "$HOME/hearting-is" 2>/dev/null)
[ "$was" = silent ] && exit 0
[ "$was" = odd ] && { echo 'hearting-cairn-answer: {"reason": []}'; exit 0; }
[ "$was" = hasty ] && exec "@PYTHON@" -c "import sys; sys.path.insert(0, '@HERE@'); import $2 as C; C.IDLE_SECONDS = 1; C.main(['$3'])"
[ "$was" = before-origin ] && exec "@PYTHON@" -c "import sys; sys.path.insert(0, '@HERE@'); import $2 as C; C.COMMANDS.pop(C.ORIGIN_SCHEMA); C.ORIGIN_SCHEMA = None; C.main(['$3'])"
[ "$was" = without ] && { echo "harness: no utility named $2 under /srv/hearting/utilities" >&2; exit 2; }
[ "$was" = before-reached ] && exec "@PYTHON@" -c "import sys; sys.path.insert(0, '@HERE@'); import $2 as C; C.COMMANDS.pop(C.REACHED_SCHEMA); C.REACHED_SCHEMA = None; C.main(['$3'])"
[ "$was" = before-contracts ] && exec "@PYTHON@" -c "import sys; sys.path.insert(0, '@HERE@'); import $2 as C; C.COMMANDS.pop(C.CONTRACTS_SCHEMA); C.CONTRACTS_SCHEMA = C.LISTED_SCHEMA = None; C.main(['$3'])"
[ "$was" = before-told ] && exec "@PYTHON@" -c "import sys; sys.path.insert(0, '@HERE@'); import $2 as C; C.COMMANDS.pop(C.TOLD_SCHEMA); C.main(['$3'])"
exec "@PYTHON@" "@HERE@/$2.py" "$3"
"""


class ServerSide(CairnRegisterTests):
    """Two servers' homes and the ssh line between them: this host, and one with its own Cairn."""

    THERE = 'main-a'

    def setUp(self):
        super().setUp()
        (self.bin / 'ssh').write_text(SERVER_SSH)
        self.env.update(SERVERS=str(self.base))
        self.env.pop('COMPUTE_HOSTS_CONFIG', None)
        self.there = self.make_server(self.THERE)
        self.set_there()
        self.set_server()

    # -- fixtures -------------------------------------------------------
    def make_server(self, name: str) -> Path:
        home = self.base / name
        for program, text in (('hearting', SERVER_HEARTING), ('node', FAKE_NODE)):
            path = home / '.local' / 'bin' / program
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text.replace('@PYTHON@', sys.executable).replace('@HERE@', str(HERE)))
            path.chmod(0o755)
        self.inventory(home / '.config', name)
        return home

    def inventory(self, config: Path, own: str):
        """The registered servers, the same list on each; `own` is where it is read."""
        (config / 'hearting').mkdir(parents=True, exist_ok=True)
        (config / 'hearting' / 'compute-hosts.yaml').write_text('schema_version: 1\nrun_root: /tmp/runs\nhosts:\n' + ''.join(
            f'  {name}:\n    ssh_host: {"local" if name == own else name + ".test"}\n    ssh_user: u\n'
            for name in ('gpu-b', self.THERE, 'third-c')))

    def set_there(self, text=None):
        """The other server's own setting: its own Cairn unless `text` says something else."""
        root = self.there / 'cairn-server'
        root.mkdir(exist_ok=True)
        (self.there / '.config' / 'hearting' / 'cairn-register.json').write_text(text or json.dumps(
            {'schema_version': 1, 'cli_path': self.cli, 'server_root': str(root)}))

    def set_server(self, **values):
        self.inventory(self.config, 'gpu-b')
        self.set_cairn(json.dumps({'schema_version': 1, 'cairn_server': self.THERE, 'synthetic': True, **values}))

    def way(self, *way):
        (self.base / 'way').write_text(' '.join(way))

    def set_modes(self, modes: str):
        (self.there / '.local' / 'modes').write_text(modes)

    def record_file(self, rid: str, server_root=None) -> Path:
        return next((self.show_state() / 'cairn' / 'records').glob(f'*/{C.server_key(self.THERE)}/{rid}.json'))

    def pending_folder(self, rid: str, server_root=None) -> Path:
        return self.show_state() / 'cairn' / 'pending' / C.server_key(self.THERE) / rid

    def calls_there(self, home=None) -> list[dict]:
        log = (home or self.there) / '.local' / 'node.log'
        return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []

    def ssh_calls(self) -> list:
        return [json.loads(line) for line in super().ssh_calls()]

    def left_there(self) -> list:
        """What an arrival left behind on the other server."""
        return [str(p) for p in (self.there / '.local' / 'state').rglob('*') if not p.is_dir() or p.name.startswith('.')]

    def until(self, done, seconds=20):
        end = time.monotonic() + seconds
        while not done():
            self.assertLess(time.monotonic(), end)
            time.sleep(0.05)


class ServerTests(ServerSide):
    """A host with neither a Cairn nor its shared folder: another registered server's Cairn takes the copy over ssh."""

    # -- going over -----------------------------------------------------
    def pages(self) -> dict:
        """A page's folder, one PDF, and a folder without HTML; the last two outside any artifact root."""
        plain = self.work / 'downloads'
        (plain / 'app' / 'docs').mkdir(parents=True)
        (plain / 'report.pdf').write_bytes(b'%PDF-1.7\x00\xff')
        (plain / 'app' / '데모.apk').write_bytes(bytes(range(256)) * 9000)
        (plain / 'app' / 'docs' / 'readme.txt').write_text('Installation notes')
        return {'page': self.page_dir / 'index.html', 'pdf': plain / 'report.pdf', 'folder': plain / 'app'}

    def test_the_person_is_given_the_title_of_what_the_other_servers_cairn_received(self):
        self.assertEqual(self.blocks(self.show_page().stdout)[1],
                         ['  “실용신안 명세서 v1” (v1) in Cairn artifacts, under ‘건넨 것’ (handed over)'])

    def test_what_is_handed_here_is_registered_there_as_if_it_was_handed_there(self):
        pages = self.pages()
        for sequence, (what, path) in enumerate(pages.items(), 1):
            out = self.run_show(str(path), '--ask', 'review', '--summary', 'one line').stdout
            self.assertRegex(out, rf'Received by the Cairn server — .* · v1 \(sequence {sequence}\)', what)
        self.assertEqual((self.calls(), len(self.ssh_calls()), self.left_there()), ([], 3, []))
        self.assertEqual(self.pending(), [])
        for call in self.ssh_calls():       # no name or word of what goes is on the command line
            self.assertEqual(call['argv'][-1], 'bash -lc ' + shlex.quote(C.ARRIVE_COMMAND))
            self.assertFalse([word for word in call['argv'] if re.search('report|데모|index|hreg_|show_', word)])
        # The same three handed over on a host with its own Cairn: what its registration command got.
        self.set_cairn()
        self.env['XDG_STATE_HOME'] = str(self.base / 'state-direct')
        for path in pages.values():
            self.assertEqual(self.run_show(str(path), '--ask', 'review', '--summary', 'one line').returncode, 0)
        for (what, _), over, direct in zip(pages.items(), self.calls_there(), self.calls(), strict=True):
            self.assertEqual(over['files'], direct['files'], what)
            self.assertEqual(over['argv'][:4], [self.cli, 'register', '--root', str(self.there / 'cairn-server')])
            got, want = json.loads(over['request']), json.loads(direct['request'])
            # What tells hosts of one Cairn apart, as through an inbox, and the times.
            self.assertEqual(got['revision'].pop('label'), want['revision'].pop('label') + ' · gpu-b')
            self.assertNotEqual(got.pop('registration_id'), want.pop('registration_id'))
            for request in (got, want):
                for part, key in (('revision', 'created_at'), ('handed', 'at')):
                    self.assertIsNotNone(C._ms(request[part].pop(key)))
            if what != 'page':              # an ID made from a path alone
                self.assertNotEqual(got['artifact'].pop('id'), want['artifact'].pop('id'))
                self.assertNotEqual(got['attention'].pop('id'), want['attention'].pop('id'))
            self.assertEqual(got, want, what)

    def test_the_command_there_gets_the_kept_request_word_for_word(self):
        self.show_page()
        [call] = self.calls_there()
        record = self.rec()
        self.assertEqual((call['request'], record['state'], record['status'], record['sequence']),
                         (record['request'], 'accepted', 'stored', 1))
        self.assertEqual(self.json_show()['bundle']['cairn']['again'], True)       # handed again: nothing goes
        self.assertIn('Already received by the Cairn server', self.show_page().stdout)
        self.assertEqual((len(self.calls_there()), len(self.ssh_calls())), (1, 1))

    def test_an_answer_that_never_came_back_is_a_duplicate_the_next_time(self):
        self.way('cut')
        out = self.show_page().stdout
        self.assertIn('Cairn registration waiting (v1) — the server with Cairn: the connection broke off. '
                      'Tried again at the next `hearting show`', out)
        self.assertEqual((self.rec()['state'], len(self.pending()), len(self.calls_there())), ('pending', 1, 1))
        self.way('open')
        self.assertIn('(sequence 1)', self.run_show('--status').stdout)
        record = self.rec()
        self.assertEqual((record['state'], record['status'], record['sequence']), ('accepted', 'duplicate', 1))
        first, second = self.calls_there()
        self.assertEqual((first['request'], first['files']), (second['request'], second['files']))
        self.assertEqual((self.pending(), self.left_there()), ([], []))
        self.assertEqual(json.loads((self.there / 'cairn-server' / 'db.json').read_text())['next'], 2)

    def test_a_copy_cut_in_the_middle_leaves_nothing_there_and_goes_whole_the_next_time(self):
        (self.page_dir / 'figures' / 'bg.png').write_bytes(os.urandom(3 << 20))
        self.way('half', str(1 << 20))
        self.show_page()
        self.assertEqual((self.rec()['reason'], self.calls_there(), self.left_there()), ('connection-lost', [], []))
        self.way('open')
        self.show_page()
        self.assertEqual((self.rec()['state'], self.rec()['status'], len(self.calls_there())), ('accepted', 'stored', 1))

    def test_each_way_it_does_not_go_has_its_own_line_and_the_next_command_sends_it(self):
        own = (self.there / '.config' / 'hearting' / 'cairn-register.json').read_text()
        hearting, moved = self.there / '.local' / 'bin' / 'hearting', self.there / '.local' / 'bin' / 'hearting-away'
        was = self.there / 'hearting-is'
        too_old = 'its Hearting is from before it took pages of other servers'
        no_cairn = 'its own `cairn-register.json` does not name a Cairn on it'
        cases = (
            ('server-unreachable', 'that server is off or cannot be reached', lambda: self.way('off')),
            ('ssh-host-key-unknown', 'its ssh host key is not known', lambda: self.way('key')),
            ('ssh-not-open', 'ssh to it is not open', lambda: self.way('closed')),
            ('hearting-too-old', too_old, lambda: was.write_text('silent')),
            ('hearting-too-old', too_old, lambda: was.write_text('without')),
            ('no-hearting-there', 'Hearting is not installed there', lambda: hearting.rename(moved)),
            ('server-answer-unreadable', 'its answer could not be read', lambda: was.write_text('odd')),
            ('server-no-cairn', no_cairn, lambda: (self.there / '.config/hearting/cairn-register.json').unlink()),
            ('server-no-cairn', no_cairn, lambda: self.set_there('{')),
            ('server-no-cairn', no_cairn, lambda: self.set_there(json.dumps(    # it is never sent on to a third
                {'schema_version': 1, 'cairn_server': 'third-c'}))),
        )
        first = True
        for reason, words, spoil in cases:
            with self.subTest(reason=reason):
                spoil()
                done = self.run_show(*((str(self.page_dir / 'index.html'),) if first else ('--status',)))
                first = False
                self.assertEqual(done.returncode, 0, done.stderr)
                self.assertIn('Cairn registration waiting (v1) — the server with Cairn: ' + words, done.stdout)
                record = self.rec()
                self.assertEqual((record['state'], record['reason'], len(self.pending())), ('pending', reason, 1))
                self.assertEqual((self.calls_there(), self.left_there()), ([], []))
            self.way('open')
            was.unlink(missing_ok=True)
            if moved.exists():
                moved.rename(hearting)
            self.set_there(own)
        self.assertEqual({call['argv'][-2] for call in self.ssh_calls()}, {'u@main-a.test'})
        self.assertIn('Received by the Cairn server', self.run_show('--status').stdout)
        self.assertEqual((self.rec()['status'], len(self.calls_there())), ('stored', 1))

    def test_cairns_own_answers_mean_there_what_they_mean_here(self):
        for mode, state, reason, words in (
                ('usage', 'fix', '--root needs an existing folder', '--root needs an existing folder'),
                ('rejected-detail', 'fix', 'reading-file-unavailable', '‘figures/x.png’'),
                ('busy', 'pending', 'busy', 'the Cairn server is busy'),
                ('error', 'pending', 'error', 'the registration command failed'),
                ('other-id', 'pending', 'mismatch', 'the answer named another registration'),
                ('silent', 'pending', 'unreadable', 'the answer could not be read')):
            with self.subTest(mode=mode):
                self.set_modes(mode)
                out = self.show_page().stdout
                record = self.rec()
                self.assertEqual((record['state'], record['reason'], record.get('code')), (
                    state, reason, {'usage': 2, 'rejected-detail': 4, 'busy': 75, 'error': 1}.get(mode)))
                self.assertIn(words, out)
                self.assertEqual((len(self.pending()), self.left_there()), (1, []))
        self.set_modes('stored')
        self.assertIn('(sequence 1)', self.show_page().stdout)

    def test_a_server_that_does_not_answer_is_asked_once_by_a_command(self):
        self.way('off')
        pages = [self.make_page(self.reports / 'research' / name, name, name) for name in ('one', 'two', 'three')]
        for asked, page in enumerate(pages, 1):
            self.show_page(page)
            self.assertEqual(len(self.ssh_calls()), asked)
        self.run_show('--status')
        self.assertEqual(len(self.ssh_calls()), 4)
        self.way('open')
        out = self.run_show('--status').stdout
        self.assertEqual((out.count('Received by the Cairn server'), self.pending()), (3, []))

    # -- a line slower than the command -----------------------------------
    def test_a_copy_the_command_cannot_wait_for_goes_on_and_is_received_once(self):
        self.way('slow', '6')
        started = time.monotonic()
        done = self.run_show(str(self.page_dir / 'index.html'), limit=1, extra={tag: 'x' for tag in D.WORKER_TAGS})
        self.assertLess(time.monotonic() - started, 5)
        self.assertIn('Cairn registration waiting (v1) — being sent to the server with Cairn: it goes on in the background',
                      done.stdout)
        self.assertNotIn('Tried again', done.stdout)
        # Another command meanwhile neither sends it beside the first nor takes its state back.
        status = self.run_show('--status')
        self.assertIn('being sent to the server with Cairn', status.stdout)
        self.assertEqual((self.rec()['reason'], len(self.pending()), len(self.ssh_calls())), ('server-sending', 1, 1))
        self.until(lambda: self.rec()['state'] == 'accepted')
        [call] = self.ssh_calls()      # the one copy; a `--status` after this also asks where the page got to
        self.assertIn('(sequence 1)', self.run_show('--status').stdout)
        self.assertEqual((set(call['env']) & set(D.WORKER_TAGS), 'HS_TEST_MARKER' in call['env']), (set(), True))
        self.assertEqual((len(self.calls_there()), self.pending(), self.left_there()), (1, [], []))

    def sender_with(self, **limits) -> str:
        """The code that gives the process sending a copy these limits (one it does not have changes nothing)."""
        run = f'import sys; sys.path.insert(0, {str(HERE)!r}); import cairn_register as C; ' \
              + ''.join(f'C.{name} = {value}; ' for name, value in limits.items()) + 'sys.exit(C.main(sys.argv[1:]))'
        return ('py:real = C.subprocess.Popen\nC.subprocess.Popen = lambda argv, **how: real('
                f"[argv[0], '-c', {run!r}, *argv[2:]] if '__send' in argv else argv, **how)")

    def test_a_copy_goes_through_at_once_however_long_it_takes_while_bytes_go(self):
        (self.page_dir / 'figures' / 'bg.png').write_bytes(os.urandom(6 << 20))
        self.way('thin', str(1 << 20))
        started = time.monotonic()
        self.show_page(limit=0.5, disk=self.sender_with(SENDING_SECONDS=3, STILL_SECONDS=5))
        self.until(lambda: self.rec().get('reason') != 'server-sending', 40)
        took, record = time.monotonic() - started, self.rec()
        self.assertEqual((record['state'], record.get('status'), len(self.ssh_calls()), len(self.calls_there())),
                         ('accepted', 'stored', 1, 1))
        self.assertGreater(took, 5)     # longer than either limit

    def test_a_copy_that_stands_still_ends_waits_and_lets_go_of_the_lock(self):
        (self.page_dir / 'figures' / 'bg.png').write_bytes(os.urandom(4 << 20))
        for way, there, reason in ((('still', str(1 << 20)), 'hasty', 'server-refused-copy'),    # nothing more comes there
                                   (('stuck',), '', 'server-no-answer')):                         # nothing is taken there
            with self.subTest(way=way):
                self.way(*way)
                (self.there / 'hearting-is').write_text(there)
                self.show_page(disk=self.sender_with(STILL_SECONDS=2 if way[0] == 'stuck' else 60), limit=20)
                record = self.rec()
                self.assertEqual((record['state'], record['reason'], len(self.pending())), ('pending', reason, 1))
                self.assertEqual((self.calls_there(), self.left_there()), ([], []))
                store = C.Store(self.show_state(), host='gpu-b', server=self.THERE)
                with store.hold(record['artifact_id'], record['registration_id']) as held:
                    self.assertTrue(held)
        self.way('open')
        (self.there / 'hearting-is').unlink()
        self.assertIn('(sequence 1)', self.run_show('--status').stdout)

    def test_a_command_starts_no_second_copy_while_one_takes_the_line(self):
        first, second = (self.make_page(self.reports / 'research' / name, name, name) for name in ('first', 'second'))
        self.way('off')
        self.show_page(first)
        self.show_page(second)
        self.way('slow', '3')
        self.assertEqual(self.show_page(limit=0.5).returncode, 0)
        self.assertEqual(len(self.ssh_calls()), 3)      # the two that found it off, and this page's own
        self.until(lambda: self.rec()['state'] == 'accepted')
        self.way('open')
        self.assertEqual(self.run_show('--status').stdout.count('Received by the Cairn server'), 3)

    def test_a_sender_that_died_leaves_it_to_the_next_command(self):
        die = "import subprocess\nreal = subprocess.Popen\n" \
              "C.subprocess.Popen = lambda argv, **how: real(['false'] if '__send' in argv else argv, **how)"
        self.assertIn('waiting (v1) — the registration command failed', self.show_page(disk='py:' + die).stdout)
        self.assertEqual(self.ssh_calls(), [])
        self.assertIn('(sequence 1)', self.run_show('--status').stdout)

    # -- what stays here, and what else the setting says ------------------
    def test_a_file_under_a_blocked_folder_stays_here(self):
        self.set_server(blocked_folders=[str(self.reports)])
        self.assertIn('Not registered on Cairn (v1) — a file of it is under a folder this server\'s setting does not send from',
                      self.show_page().stdout)
        other = self.make_page(self.work / 'plain', 'Elsewhere', 'x')
        self.assertIn('Received by the Cairn server', self.show_page(other, cwd=self.work).stdout)
        self.assertEqual(len(self.ssh_calls()), 1)

    def test_with_the_laptop_copy_kept_the_arrival_is_told_there(self):
        self.set_show(laptop={'ssh_host': 'laptop', 'dir': '~/agent_delivery'})
        self.set_server(laptop_copy='keep')
        self.way('no-laptop')
        self.assertIn('Received by the Cairn server', self.show_page().stdout)
        self.way('open')
        self.show_page()
        register, arrival = self.calls_there()
        self.assertEqual((json.loads(register['request'])['handed']['laptop']['state'], arrival['argv'][1]),
                         ('missing', 'arrival'))
        notice = json.loads(arrival['request'])
        self.assertEqual((notice['registration_id'], notice['laptop']['state'], arrival['files']),
                         (self.pointer()['registration_id'], 'arrived', {}))
        self.assertIn('arrival_told', self.rec())
        self.assertEqual(self.left_there(), [])

    def test_the_setting_names_another_registered_server_and_nothing_beside_it(self):
        def problem(**values):
            self.set_server(**values)
            with mock.patch.dict(os.environ, {'XDG_CONFIG_HOME': str(self.config)}):
                os.environ.pop('COMPUTE_HOSTS_CONFIG', None)
                return C.load(), C.validate_user_config()
        got, row = problem(blocked_folders=['/home/x'], laptop_copy='keep')
        self.assertEqual({k: got[k] for k in ('state', 'cairn_server', 'host', 'blocked_folders', 'laptop_copy', 'synthetic')},
                         {'state': 'valid', 'cairn_server': 'main-a', 'host': 'gpu-b', 'blocked_folders': ['/home/x'],
                          'laptop_copy': 'keep', 'synthetic': True})
        self.assertEqual((row['status'], row['detail']), (
            'valid', "registers over ssh on main-a's Cairn as gpu-b; blocked folders: /home/x; laptop copy over ssh kept; "
                     'synthetic requests'))
        for values, want in (({'cairn_server': 'gpu-b'}, 'cairn-server'), ({'cairn_server': 'nowhere'}, 'cairn-server'),
                             ({'cairn_server': ''}, 'missing'), ({'cairn_server': 7}, 'missing'),
                             ({'cli_path': self.cli, 'server_root': '/s'}, 'both'), ({'server_root': '/s'}, 'both'),
                             ({'inbox_path': '/x', 'host': 'gpu-b'}, 'both'), ({'host': 'gpu-b'}, 'both'),
                             ({'blocked_folders': ['x']}, 'blocked'), ({'synthetic': 1}, 'synthetic'),
                             ({'laptop_copy': 'yes'}, 'laptop-copy')):
            got, row = problem(**values)
            self.assertEqual((got['state'], got.get('problem'), row['status']), ('invalid', want, 'invalid'), values)
            for lang in ('en', 'ko'):
                with mock.patch.dict(os.environ, {'FLEET_NOW_LANG': lang}):
                    self.assertNotIn('show.cairn', C.setting_line(got, D._translator()))
        (self.config / 'hearting' / 'compute-hosts.yaml').unlink()
        self.set_cairn(json.dumps({'schema_version': 1, 'cairn_server': self.THERE}))
        self.assertIn('Cairn setting error — "cairn_server" must be the name of another server', self.show_page().stdout)
        self.assertEqual(self.ssh_calls(), [])


class ArrivalTests(ServerSide):
    """`__arrive` itself: only one whole copy, as its own manifest says it is, reaches Cairn, and nothing stays."""

    def tar(self, *members, request=None, rows=None) -> bytes:
        """A copy as one tar: its request, its manifest (`rows`: name to bytes), then `members` as given."""
        rows = {'index.html': b'<h1>x</h1>'} if rows is None else rows
        request = request or {'schema': C.SCHEMA, 'registration_id': 'hreg_x', 'reading': {'root': 'reading'}}
        listed = [{'path': path, 'sha256': hashlib.sha256(body).hexdigest(), 'bytes': len(body)} if isinstance(body, bytes)
                  else {'path': path, 'sha256': '0' * 64, 'bytes': body} for path, body in rows.items()]
        out = io.BytesIO()
        with tarfile.open(fileobj=out, mode='w', format=tarfile.PAX_FORMAT) as archive:
            for name, body, *kind in ((C.REQUEST, json.dumps(request).encode()),
                                      (C.MANIFEST, json.dumps({'files': listed}).encode()), *members):
                info = tarfile.TarInfo(name)
                if kind:
                    info.type, info.linkname = kind[0], body
                    archive.addfile(info)
                else:
                    info.size = len(body)
                    archive.addfile(info, io.BytesIO(body))
        return out.getvalue()

    def environment(self) -> dict:
        return {'HOME': str(self.there), 'PATH': f"{self.there / '.local' / 'bin'}:/usr/bin:/bin",
                'HEARTING_TEST_ISOLATED': '1', 'LANG': 'C.UTF-8'}

    def arrive(self, body: bytes) -> dict:
        done = subprocess.run([sys.executable, str(HERE / 'cairn_register.py'), '__arrive'], input=body,
                              env=self.environment(), capture_output=True, timeout=30)
        self.assertEqual((done.returncode, done.stderr), (0, b''))
        [line] = done.stdout.decode().splitlines()
        return json.loads(line.removeprefix(C.ANSWER))

    def test_only_a_whole_copy_as_its_manifest_says_is_taken(self):
        page = ('reading/index.html', b'<h1>x</h1>')
        secret = self.base / 'secret'
        secret.write_text('not to be read')
        refused = {
            'a symbolic link': self.tar(('reading/index.html', str(secret), tarfile.SYMTYPE)),
            'a hard link': self.tar(('reading/index.html', C.REQUEST, tarfile.LNKTYPE)),
            'a device': self.tar(('reading/index.html', '', tarfile.CHRTYPE)),
            'a folder link before its file': self.tar(('reading/a', str(self.base), tarfile.SYMTYPE), ('reading/a/x', b'x'),
                                                      rows={'a/x': b'x'}),
            'a path going up': self.tar(('reading/../../../out', b'x'), rows={'../../../out': b'x'}),
            'an absolute path': self.tar((str(self.base / 'out'), b'x'), rows={str(self.base / 'out'): b'x'}),
            'a file beside reading': self.tar(('index.html', b'<h1>x</h1>')),
            'a file the manifest does not have': self.tar(page, ('reading/more.txt', b'x')),
            'the same file twice': self.tar(page, page),
            'other bytes of the same size': self.tar(('reading/index.html', b'<h1>y</h1>')),
            'another size': self.tar(('reading/index.html', b'<h1>xx</h1>')),
            'a missing file': self.tar(page, rows={'index.html': page[1], 'gone.txt': b'x'}),
            'more than a bundle may hold': self.tar(page, rows={'index.html': page[1], 'big.bin': C.MAX_BYTES}),
            'a size below nothing': self.tar(page, rows={'index.html': page[1], 'odd.bin': -1}),
            'a request of another kind': self.tar(page, request={'schema': 'x/v1', 'registration_id': 'hreg_x'}),
            'cut in a file': self.tar(page)[:-10240 - 500], 'no tar at all': b'hello', 'nothing': b'',
        }
        for what, body in refused.items():
            with self.subTest(what):
                self.assertEqual(self.arrive(body), {'reason': 'server-refused-copy'})
                self.assertEqual((self.calls_there(), self.left_there()), ([], []))
        self.assertFalse((self.base / 'out').exists() or (self.there / 'out').exists())
        answer = self.arrive(self.tar(page))
        self.assertEqual((answer['exit'], answer['reply']['status'], answer['reply']['registration_id']), (0, 'stored', 'hreg_x'))
        self.assertEqual(self.calls_there()[0]['files'], {'index.html': hashlib.sha256(page[1]).hexdigest()})
        self.assertEqual(self.left_there(), [])

    def test_a_connection_that_ends_or_stands_still_leaves_nothing(self):
        body = self.tar(('reading/index.html', bytes(1 << 20)), rows={'index.html': bytes(1 << 20)})
        lane = self.there / '.local' / 'state' / 'hearting' / 'show' / 'cairn' / 'pending'
        still = f'import sys; sys.path.insert(0, {str(HERE)!r}); import cairn_register as C; C.IDLE_SECONDS = 1; C.arrive()'
        for how in (signal.SIGHUP, signal.SIGTERM, None):
            with self.subTest(how=how):
                command = [sys.executable, str(HERE / 'cairn_register.py'), '__arrive'] if how else [sys.executable, '-c', still]
                with subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, env=self.environment()) as call:
                    call.stdin.write(body[:len(body) // 2])
                    call.stdin.flush()
                    self.until(lambda: any(lane.glob('*/.tmp-arrive-*/reading/index.html')))
                    if how:
                        call.send_signal(how)
                    self.assertIn(b'server-refused-copy', call.stdout.read())
                self.assertEqual((self.calls_there(), self.left_there()), ([], []))

    def test_what_a_killed_arrival_left_is_tidied_and_never_counted(self):
        left = Path(C.Store(self.there / '.local/state/hearting/show', str(self.there / 'cairn-server')).pending)
        for name, age in (('.tmp-arrive-old', C.HALF_MADE_SECONDS + 60), ('.tmp-arrive-new', 0)):
            (left / name / 'reading').mkdir(parents=True)
            os.utime(left / name, (time.time() - age,) * 2)
        with mock.patch.dict(os.environ, self.environment()):
            os.environ.pop('XDG_STATE_HOME', None)
            os.environ.pop('XDG_CONFIG_HOME', None)
            self.assertFalse(C.waiting_here())
            C.Turn(C.show_state()).sweep()
        self.assertEqual([p.name for p in left.iterdir()], ['.tmp-arrive-new'])


class ConnectSide:
    """`hearting connect cairn` / `disconnect cairn` with a stand-in `cairn` (contract 2 of the promise)."""

    def setting_file(self) -> Path:
        return self.config / 'hearting' / 'cairn-register.json'

    def setting(self) -> dict:
        return json.loads(self.setting_file().read_text())

    def install_cairn(self, folder: Path | None = None, root: Path | None = None, **conf):
        folder = folder or self.base
        (folder / 'bin').mkdir(parents=True, exist_ok=True)
        (folder / 'bin' / 'cairn').write_text(FAKE_CAIRN)
        (folder / 'bin' / 'cairn').chmod(0o755)
        (folder / 'cairn.json').write_text(json.dumps({'server_root': str(root or self.server_root), **conf}))

    def hearting(self, *args, seconds=8.0, code=0, language='ko', extra=None) -> list[str]:
        done = subprocess.run(
            [sys.executable, '-c', HEARTING, str(HERE), str(HERE.parent / 'tools' / 'install'), str(seconds), *args],
            cwd=self.base, capture_output=True, text=True, timeout=180,
            env={**self.env, 'FLEET_NOW_LANG': language, **(extra or {})})
        self.assertEqual(done.returncode, code, done.stdout + done.stderr)
        return done.stdout.splitlines()

    def asked(self, folder: Path | None = None) -> list[dict]:
        log = (folder or self.base) / 'ask.log'
        return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []


CONNECTED = ['  cairn  연결됨', '  건네는 산출물이 이제 케언에 올라갑니다.']
NEXT = '  건네는 산출물은 기다렸다가 케언이 받으면 올라갑니다. 다시 확인: hearting connect cairn'
OLD = '  cairn  연결하지 않았습니다. 따로 깔린 케언이 옛 판입니다. 새로 올린 뒤 hearting connect cairn'
CHANGE = '  바꾸려면: hearting disconnect cairn 뒤 hearting connect cairn'
FIX = '  그 파일을 고친 뒤 다시: hearting connect cairn'
READY = '  cairn은 연결할 수 있습니다: hearting connect cairn'
CHANGED = '  cairn  확인하는 동안 설정이 바뀌었습니다. 다시 확인: hearting connect cairn'


class ConnectTests(ConnectSide, CairnRegisterTests):
    """One computer."""

    def test_connecting_writes_the_setting_and_says_connected_after_a_received_and_listed_trial(self):
        self.install_cairn()
        self.assertEqual(self.hearting('connect', 'cairn'), CONNECTED)
        written = self.setting_file().read_bytes()
        self.assertEqual(self.setting(), {'schema_version': 1, 'cairn_command': str(self.bin / 'cairn'),
                                          'server_root': str(self.server_root)})
        [register] = self.calls()
        [_, listed] = self.asked()
        request = json.loads(register['request'])
        self.assertEqual((register['argv'][1], request['synthetic'], request['artifact']['title'],
                          request['project']['title'], request['work']['title'], sorted(register['files'])),
                         ('register', True, '하팅 연결 확인', '하팅 연결 확인', '하팅 연결 확인', ['index.html']))
        self.assertEqual(json.loads(listed['request']),
                         {'schema': 'cairn.listed/v1', 'registration_id': request['registration_id']})
        self.assertEqual([call['argv'][1] for call in self.asked()], ['contracts', 'listed'])
        # A trial even where the caller has the synthetic switch: with it Cairn would keep it as a real one.
        self.assertIsNone(register['synthetic_env'])
        # The trial is no hand-over: no record, no waiting copy, no scratch left.
        cairn = self.show_state() / 'cairn'
        self.assertEqual([p.name for p in cairn.iterdir()], [])
        self.assertEqual(stat.S_IMODE(self.show_state().stat().st_mode), 0o700)
        # The second call checks again what is there and changes nothing.
        self.assertEqual(self.hearting('connect', 'cairn'), CONNECTED)
        self.assertEqual(self.setting_file().read_bytes(), written)
        # Each call sends something else: its own ID and its own page, with this server's name and the time.
        self.assertEqual(len({json.loads(c['request'])['registration_id'] for c in self.calls()}), 2)
        self.assertEqual(len({json.loads(c['request'])['artifact']['id'] for c in self.calls()}), 2)
        self.assertEqual(len({c['files']['index.html'] for c in self.calls()}), 2)
        # A page handed over now goes through the `cairn` command.
        self.assertIn('Received by the Cairn server', self.show_page().stdout)
        self.assertEqual(self.calls()[-1]['argv'][:4], ['cairn', 'register', '--root', str(self.server_root)])

    def test_a_cairn_that_is_off_is_turned_on_and_one_that_cannot_be_leaves_no_setting(self):
        for on, said in (('usage', '이 판의 케언은 아직 스스로 켜지 못합니다'), ('error', '케언이 오류로 답했습니다'),
                         ('nothing', '켠 뒤에도 꺼져 있다고 답합니다')):
            self.install_cairn(state='off', on=on)
            self.assertEqual(self.hearting('connect', 'cairn', code=3),
                             [f'  cairn  켜지 못했습니다: {said}. 하팅은 그대로 됩니다.'])
            self.assertFalse(self.setting_file().exists(), on)
        self.assertEqual(self.calls(), [])
        self.install_cairn(state='off')
        self.assertEqual(self.hearting('connect', 'cairn'), CONNECTED)
        self.assertTrue(self.setting_file().exists())

    def test_anything_short_of_received_and_listed_is_never_called_connected(self):
        self.install_cairn()
        cases = (
            ('rejected', {}, '케언이 받지 않았습니다 (reading.entry is not in reading.root)'),
            ('busy', {}, '케언이 바쁩니다'),
            ('error', {}, '케언이 오류로 답했습니다'),
            ('broken', {}, '케언의 답을 읽을 수 없습니다'),
            ('hang', {}, '케언이 답하지 않습니다'),
            ('stored', {'listed': 'not-listed'}, '시험 자료를 받았지만 ‘지금 볼 것’에 없습니다'),
            ('stored', {'listed': 'busy'}, '케언이 바쁩니다'),
            ('stored', {'listed': 'silent'}, '케언이 답하지 않습니다'),
            ('stored', {'listed': 'junk'}, '케언의 답을 읽을 수 없습니다'),
        )
        for mode, conf, said in cases:
            with self.subTest(mode=mode, conf=conf):
                self.install_cairn(**conf)
                self.set_modes(mode)
                lines = self.hearting('connect', 'cairn', code=3, seconds=2.0)
                self.assertEqual(lines, [f'  cairn  설정됨 — 아직 확인하지 못했습니다: {said}', NEXT])
                self.assertNotIn('연결됨', ''.join(lines))
        self.assertFalse([c for c in self.asked() if c['argv'][1] not in ('contracts', 'listed')])

    def test_a_cairn_that_does_not_answer_the_first_question_writes_nothing(self):
        for conf, said in (({'contracts': 'silent'}, '케언이 답하지 않습니다'), ({'contracts': 'busy'}, '케언이 바쁩니다'),
                           ({'contracts': 'junk'}, '케언의 답을 읽을 수 없습니다')):
            self.install_cairn(**conf)
            self.assertEqual(self.hearting('connect', 'cairn', code=3, seconds=2.0),
                             [f'  cairn  연결하지 않았습니다: {said}'])
            self.assertFalse(self.setting_file().exists())

    def test_an_unknown_request_is_an_older_cairn_only_when_contracts_shows_it(self):
        self.install_cairn(contracts='usage')
        self.assertEqual(self.hearting('connect', 'cairn', code=3), [OLD])
        self.assertFalse(self.setting_file().exists())
        # `listed` unknown, and `contracts` asked again does not name it: the setting this run wrote goes again.
        self.install_cairn(listed='usage', accepts=['cairn.instant-registration/v1'])
        self.assertEqual(self.hearting('connect', 'cairn', code=3), [OLD])
        self.assertFalse(self.setting_file().exists())
        self.assertEqual([c['argv'][1] for c in self.asked()][-3:], ['contracts', 'listed', 'contracts'])
        # `contracts` names it: only this request was not understood.
        self.install_cairn(listed='usage', accepts=['cairn.instant-registration/v1', 'cairn.listed/v1'])
        self.assertEqual(self.hearting('connect', 'cairn', code=3),
                         ['  cairn  설정됨 — 아직 확인하지 못했습니다: 케언이 요청을 알지 못합니다', NEXT])
        # A setting that was there stays, and says so.
        self.install_cairn(contracts='usage')
        before = self.setting_file().read_bytes()
        self.assertEqual(self.hearting('connect', 'cairn', code=3),
                         ['  cairn  설정됨 — 아직 확인하지 못했습니다: 케언이 옛 판입니다', NEXT])
        self.assertEqual(self.setting_file().read_bytes(), before)

    def test_a_hand_written_setting_of_the_same_cairn_is_only_checked(self):
        self.set_cairn(laptop_copy='keep')
        self.install_cairn()
        before = self.setting_file().read_bytes()
        self.assertEqual(self.hearting('connect', 'cairn'), CONNECTED)
        self.assertEqual(self.setting_file().read_bytes(), before)
        # It registers the way hand-overs go; `listed` is asked of the `cairn` command, which alone has it.
        self.assertEqual((self.calls()[-1]['argv'][:2], self.asked()[-1]['argv'][:2]),
                         ([self.cli, 'register'], ['cairn', 'listed']))
        # Without the command there is nobody to ask: a Cairn from before it.
        (self.bin / 'cairn').unlink()
        self.assertEqual(self.hearting('connect', 'cairn', code=3),
                         ['  cairn  설정됨 — 아직 확인하지 못했습니다: 케언이 옛 판입니다', NEXT])
        self.assertEqual(self.setting_file().read_bytes(), before)

    def test_a_setting_of_another_cairn_or_one_that_cannot_be_read_is_never_written_over(self):
        self.install_cairn()
        other = self.base / 'other-root'
        other.mkdir()
        for text, lines in (
                (json.dumps({'schema_version': 1, 'cli_path': self.cli, 'server_root': str(other)}),
                 ['  cairn  연결하지 않았습니다. 지금 설정이 다른 케언을 가리켜 덮지 않았습니다.',
                  f'  지금 설정: 이 컴퓨터의 케언 (server_root {other})',
                  f'  찾은 케언: 이 컴퓨터의 케언 (server_root {self.server_root})', CHANGE]),
                (json.dumps({'schema_version': 1, 'inbox_path': str(other), 'host': 'host-a'}),
                 ['  cairn  연결하지 않았습니다. 지금 설정이 다른 케언을 가리켜 덮지 않았습니다.',
                  f'  지금 설정: 공유 접수함 {other}', f'  찾은 케언: 이 컴퓨터의 케언 ({self.bin / "cairn"})', CHANGE]),
                ('{broken', ['  cairn  연결하지 않았습니다. 지금 설정을 읽을 수 없어 덮지 않았습니다: JSON으로 읽을 수 없음 '
                             f'({self.setting_file()})', FIX])):
            self.set_cairn(text)
            self.assertEqual(self.hearting('connect', 'cairn', code=3), lines)
            self.assertEqual(self.setting_file().read_text(), text)
        self.assertEqual(self.calls(), [])
        (self.bin / 'cairn').unlink()
        self.set_cairn(json.dumps({'schema_version': 1, 'inbox_path': str(other), 'host': 'host-a'}))
        before, calls = self.setting_file().read_bytes(), len(self.calls())
        self.assertEqual(self.hearting('connect', 'cairn', code=3),
                         ['  cairn  설정됨 — 이 방식(공유 접수함)으로는 확인할 수 없습니다'])
        self.assertEqual((self.setting_file().read_bytes(), len(self.calls())), (before, calls))
        self.assertTrue(self.hearting('connect')[-1].endswith('확인 —'))

    def test_the_earlier_receipts_stay_after_the_setting_is_replaced_and_the_laptop_copy_goes_on(self):
        self.set_show(laptop=LaptopCopyKeptTests.LAPTOP)
        self.set_cairn(json.dumps({'schema_version': 1, 'cli_path': self.cli, 'server_root': str(self.server_root),
                                   'laptop_copy': 'keep', 'note_of_mine': ['kept']}))
        self.assertIn('Received by the Cairn server', self.show_page().stdout)
        self.install_cairn()
        hand_written = self.setting_file().read_bytes()
        self.assertEqual(self.hearting('disconnect', 'cairn'), [
            '  cairn  →  끊김. 케언에 올라간 자료는 그대로 남습니다. 다시 잇기: hearting connect cairn',
            '  케언 자체는 끄지 않았습니다.'])
        off = self.setting_file().with_name('cairn-register.json.off')
        self.assertEqual((self.setting_file().exists(), off.read_bytes()), (False, hand_written))
        self.assertEqual(self.hearting('connect', 'cairn'),
                         [*CONNECTED, '  앞 설정에서 되살렸습니다: laptop_copy, note_of_mine'])
        self.assertEqual(self.setting(), {
            'schema_version': 1, 'cairn_command': str(self.bin / 'cairn'), 'server_root': str(self.server_root),
            'laptop_copy': 'keep', 'note_of_mine': ['kept']})
        registered, copied = len(self.calls()), len(self.ssh_calls())
        out = self.show_page().stdout
        self.assertIn('Already received by the Cairn server', out)
        self.assertEqual(len(self.calls()), registered)
        self.assertGreater(len(self.ssh_calls()), copied)
        self.assertEqual(off.read_bytes(), hand_written)
        # Another disconnect keeps the earlier one put aside.
        written = self.setting_file().read_bytes()
        self.hearting('disconnect', 'cairn')
        self.assertEqual((off.read_bytes(), off.with_name(off.name + '.1').read_bytes()), (written, hand_written))
        self.assertEqual(self.hearting('disconnect', 'cairn'), ['  cairn  연결돼 있지 않습니다.'])

    def test_disconnect_says_what_still_waits_and_leaves_it(self):
        self.install_cairn()
        self.hearting('connect', 'cairn')
        self.set_modes('busy')
        self.assertIn('Cairn registration waiting', self.show_page().stdout)
        [waiting] = self.pending()
        self.assertEqual(self.hearting('disconnect', 'cairn')[2], '  보내지 못한 1건은 남겨 두었습니다.')
        self.assertEqual(self.pending(), [waiting])
        calls = len(self.calls())
        self.assertNotIn('Cairn', self.run_show(str(self.page_dir / 'index.html')).stdout)
        self.assertEqual(len(self.calls()), calls)
        self.set_modes('stored')
        self.hearting('connect', 'cairn')
        self.assertIn('(sequence', self.run_show('--status').stdout)
        self.assertEqual(self.pending(), [])

    def test_the_table_has_a_cairn_line_only_where_cairn_or_a_setting_is_and_sends_nothing(self):
        plain = self.hearting('connect')
        self.assertFalse([line for line in plain if 'cairn' in line.lower() or '케언' in line])
        self.assertEqual(self.hearting('connect', 'cairn', code=3),
                         ['  cairn  이 컴퓨터에 없습니다. 케언 없이도 하팅은 그대로 됩니다.'])
        self.assertEqual(self.hearting('connect'), plain)
        self.install_cairn(state='off')
        self.assertEqual(self.hearting('connect'), [*plain, '', '  cairn       켜짐 ✕ · 설정 ○ · 확인 —', READY])
        self.hearting('connect', 'cairn')
        calls = len(self.calls()), len([c for c in self.asked() if c['argv'][1] == 'listed'])
        table = self.hearting('connect')
        self.assertEqual(table[:-2], plain)
        self.assertRegex(table[-1], r'^  cairn       켜짐 ✓ · 설정 ✓ · 확인 ✓ \(\d\d-\d\d \d\d:\d\d\)$')
        self.assertEqual((len(self.calls()), len([c for c in self.asked() if c['argv'][1] == 'listed'])), calls)
        self.install_cairn(listed='not-listed')
        self.hearting('connect', 'cairn', code=3)
        self.assertIn('확인 ✕ (', self.hearting('connect')[-1])
        self.set_cairn('{broken')
        self.assertEqual(self.hearting('connect')[-1], '  cairn       켜짐 ✓ · 설정 ✕ · 확인 —')
        self.setting_file().unlink()
        (self.bin / 'cairn').unlink()
        self.assertEqual(self.hearting('connect'), plain)


    def test_two_windows_disconnecting_at_once_keep_the_setting_put_aside(self):
        sys.path.insert(0, str(HERE.parent / 'tools' / 'install'))
        import harness_connect
        off = self.setting_file().with_name('cairn-register.json.off')
        theirs = json.dumps({'schema_version': 1, 'cli_path': self.cli, 'server_root': str(self.server_root),
                             'note_of_mine': 'now'})
        env = {'XDG_CONFIG_HOME': str(self.config), 'XDG_STATE_HOME': str(self.state), 'HOME': str(self.base / 'home'),
               'FLEET_NOW_LANG': 'ko'}
        for earlier in (None, '{"schema_version": 1, "note_of_mine": "earlier"}'):
            for left in self.setting_file().parent.glob('cairn-register*') if off.parent.is_dir() else ():
                left.unlink()
            self.set_cairn(theirs)
            if earlier:
                off.write_text(earlier)
            real = C.set_aside

            def after_the_other_window():
                """Both windows have seen the setting; the other one is done before this one moves it."""
                self.assertEqual(self.hearting('disconnect', 'cairn')[0].split('.')[0], '  cairn  →  끊김')
                return real()
            with mock.patch.dict(os.environ, env), mock.patch.object(C, 'set_aside', after_the_other_window):
                result = harness_connect.disconnect_cairn()
            self.assertEqual((result['exit'], result['lines']), (0, ['  cairn  연결돼 있지 않습니다.']), earlier)
            self.assertEqual(off.read_text(), theirs)
            kept = sorted(p.name for p in off.parent.glob('cairn-register*'))
            self.assertEqual(kept, ['cairn-register.json.off', *['cairn-register.json.off.1'] * bool(earlier)])
            if earlier:
                self.assertEqual(off.with_name(off.name + '.1').read_text(), earlier)

    def test_a_setting_changed_while_it_was_checked_is_not_called_connected(self):
        path = str(self.setting_file())
        self.install_cairn(meanwhile=[path, None])      # disconnected in another window
        self.assertEqual(self.hearting('connect', 'cairn', code=3), [CHANGED])
        self.assertFalse(self.setting_file().exists())
        # What another window wrote is not taken away either, where this run would take back its own.
        theirs = json.dumps({'schema_version': 1, 'cli_path': self.cli, 'server_root': str(self.server_root)})
        self.install_cairn(meanwhile=[path, theirs], listed='usage', accepts=['cairn.instant-registration/v1'])
        self.assertEqual(self.hearting('connect', 'cairn', code=3), [CHANGED])
        self.assertEqual(self.setting_file().read_text(), theirs)

    def test_the_laptop_copy_that_goes_on_now_goes_on_after_connecting(self):
        self.set_show(laptop=LaptopCopyKeptTests.LAPTOP)
        self.show_page()
        copied = len(self.ssh_calls())
        self.assertTrue(copied)
        self.install_cairn()
        self.assertEqual(self.hearting('connect', 'cairn'), CONNECTED)
        self.assertEqual(self.setting()['laptop_copy'], 'keep')
        self.make_page(self.page_dir, '실용신안 명세서 v1', 'second')
        self.assertIn('Received by the Cairn server', self.show_page().stdout)
        self.assertGreater(len(self.ssh_calls()), copied)
        # An earlier setting's own value comes first: what it did not have is not put in.
        self.hearting('disconnect', 'cairn')
        self.setting_file().with_name('cairn-register.json.off').write_text('{"schema_version": 1}')
        self.hearting('connect', 'cairn')
        self.assertNotIn('laptop_copy', self.setting())


class ConnectServerTests(ConnectSide, ServerSide):
    """A server without a Cairn: the one registered server that has its own takes what is handed over."""

    THIRD = 'third-c'

    def setUp(self):
        super().setUp()
        self.setting_file().unlink()
        self.third = self.make_server(self.THIRD)
        self.there_cairn()

    def there_cairn(self, **conf):
        """The `cairn` command on the other server, beside its `cli_path` setting."""
        self.install_cairn(self.there / '.local', self.there / 'cairn-server', **conf)

    def third_has_cairn(self):
        root = self.third / 'cairn-server'
        root.mkdir(exist_ok=True)
        (self.third / '.config' / 'hearting' / 'cairn-register.json').write_text(json.dumps(
            {'schema_version': 1, 'cli_path': self.cli, 'server_root': str(root)}))
        self.install_cairn(self.third / '.local', root)

    def test_the_one_server_with_a_cairn_is_taken(self):
        self.assertEqual(self.hearting('connect', 'cairn'),
                         ['  cairn  연결됨 — main-a의 케언', '  건네는 산출물이 이제 케언에 올라갑니다.'])
        self.assertEqual(self.setting(), {'schema_version': 1, 'cairn_server': self.THERE})
        [register] = self.calls_there()
        self.assertEqual((register['argv'][1], json.loads(register['request'])['synthetic'], sorted(register['files'])),
                         ('register', True, ['index.html']))
        self.assertEqual([c['argv'][1] for c in self.asked(self.there / '.local')], ['contracts', 'listed'])
        self.assertFalse([p for p in self.left_there() if '.tmp-arrive' in p or '/pending/' in p])
        # A second call asks only the server the setting names.
        before = len(self.ssh_calls())
        self.assertEqual(self.hearting('connect', 'cairn')[0], '  cairn  연결됨 — main-a의 케언')
        self.assertEqual({call['argv'][-2] for call in self.ssh_calls()[before:]}, {'u@main-a.test'})
        self.assertIn('Received by the Cairn server', self.show_page().stdout)

    def test_a_server_whose_setting_is_the_new_form_takes_it_too(self):
        self.set_there(json.dumps({'schema_version': 1, 'cairn_command': str(self.there / '.local' / 'bin' / 'cairn'),
                                   'server_root': str(self.there / 'cairn-server')}))
        self.assertEqual(self.hearting('connect', 'cairn')[0], '  cairn  연결됨 — main-a의 케언')
        self.assertIn('Received by the Cairn server', self.show_page().stdout)
        self.assertEqual(self.calls_there()[-1]['argv'][:2], ['cairn', 'register'])

    def test_two_are_named_and_one_is_picked_with_a_flag(self):
        self.third_has_cairn()
        self.assertEqual(self.hearting('connect', 'cairn', code=3), [
            '  cairn  연결하지 않았습니다. 케언이 있는 서버가 둘 이상입니다: main-a, third-c',
            '  하나를 골라 다시: hearting connect cairn --server <이름>'])
        self.assertFalse(self.setting_file().exists())
        self.assertEqual(self.hearting('connect', 'cairn', '--server', 'third-c')[0], '  cairn  연결됨 — third-c의 케언')
        self.assertEqual(self.setting(), {'schema_version': 1, 'cairn_server': 'third-c'})
        self.assertEqual(self.hearting('connect', 'cairn', '--server', 'main-a', code=3), [
            '  cairn  연결하지 않았습니다. 지금 설정이 다른 케언을 가리켜 덮지 않았습니다.',
            '  지금 설정: third-c의 케언', '  찾은 케언: main-a의 케언', CHANGE])

    def test_none_an_older_one_and_a_closed_line_are_each_said(self):
        none = '  cairn  이 컴퓨터에 없습니다. 케언 없이도 하팅은 그대로 됩니다.'
        self.set_there('{}')
        self.assertEqual(self.hearting('connect', 'cairn', code=3), [none])
        self.set_there()
        (self.there / 'hearting-is').write_text('before-contracts')
        self.assertEqual(self.hearting('connect', 'cairn', code=3),
                         [none, '  main-a: 그 서버의 하팅이 옛 판이라 케언을 물어볼 수 없습니다'])
        (self.there / 'hearting-is').unlink()
        self.there_cairn(contracts='usage')
        self.assertEqual(self.hearting('connect', 'cairn', code=3), [OLD, '  main-a: 케언이 옛 판입니다'])
        (self.there / '.local' / 'bin' / 'cairn').unlink()       # its Cairn is from before the command
        self.assertEqual(self.hearting('connect', 'cairn', code=3), [OLD, '  main-a: 케언이 옛 판입니다'])
        self.there_cairn()
        self.way('closed')
        lines = self.hearting('connect', 'cairn', code=3)
        self.assertEqual((lines[0], [line.split(':')[0] for line in lines[1:]]), (none, ['  main-a', '  third-c']))
        self.assertIn('ssh', lines[1])
        self.assertFalse(self.setting_file().exists())
        self.assertEqual(self.calls_there(), [])

    def test_a_trial_the_server_does_not_list_is_set_up_and_not_connected(self):
        self.there_cairn(listed='not-listed')
        self.assertEqual(self.hearting('connect', 'cairn', code=3), [
            '  cairn  설정됨 — 아직 확인하지 못했습니다: 시험 자료를 받았지만 ‘지금 볼 것’에 없습니다', NEXT])
        self.assertEqual(self.setting(), {'schema_version': 1, 'cairn_server': self.THERE})

    def secret_page(self) -> tuple[Path, Path]:
        """(a folder to block, a page under it)."""
        secret = self.work / 'secret'
        reports = self.make_root(secret / 'proj2')
        return secret, self.make_page(reports / 'campaigns' / '2026-12-16_2026-12-16-patent' / '2026-12-16_draft'
                                      / 'artifacts' / 'p', '막아 둔 글', 'secret')

    def titles_there(self) -> list[str]:
        return [json.loads(call['request'])['artifact']['title'] for call in self.calls_there()]

    def test_an_unreadable_setting_never_loses_the_blocked_folders(self):
        secret, page = self.secret_page()
        good = {'schema_version': 1, 'cairn_server': self.THERE, 'blocked_folders': [str(secret)]}
        self.set_cairn(json.dumps(good)[:-1] + ',}')
        self.assertEqual(self.hearting('connect', 'cairn', code=3), [
            f'  cairn  연결하지 않았습니다. 지금 설정을 읽을 수 없어 덮지 않았습니다: JSON으로 읽을 수 없음 ({self.setting_file()})',
            FIX])
        self.hearting('disconnect', 'cairn')
        off = self.setting_file().with_name('cairn-register.json.off')
        for text, problem in ((off.read_text(), 'JSON으로 읽을 수 없음'), ('[]', '"schema_version": 1인 JSON 객체여야 함')):
            off.write_text(text)
            self.assertEqual(self.hearting('connect', 'cairn', code=3), [
                f'  cairn  연결하지 않았습니다. 앞 설정의 값 때문에 새 설정을 쓸 수 없습니다: {problem} ({off})', FIX])
            self.assertFalse(self.setting_file().exists(), text)
        off.write_text(json.dumps(good))
        self.hearting('connect', 'cairn')
        self.assertEqual(self.setting()['blocked_folders'], [str(secret)])
        self.show_page(page)
        self.assertNotIn('막아 둔 글', self.titles_there())

    def test_the_blocked_folders_stay_through_a_detour_by_this_computers_cairn(self):
        secret, page = self.secret_page()
        self.set_cairn(json.dumps({'schema_version': 1, 'cairn_server': self.THERE, 'blocked_folders': [str(secret)]}))
        self.hearting('disconnect', 'cairn')
        self.install_cairn()
        self.hearting('connect', 'cairn')
        self.hearting('disconnect', 'cairn')
        (self.bin / 'cairn').unlink()
        self.hearting('connect', 'cairn')
        self.assertEqual(self.setting(), {'schema_version': 1, 'cairn_server': self.THERE,
                                          'blocked_folders': [str(secret)]})
        self.show_page(page)
        self.assertNotIn('막아 둔 글', self.titles_there())

    def test_a_server_already_set_is_asked_whether_it_is_on_before_a_trial_goes(self):
        self.hearting('connect', 'cairn')
        sent = len(self.calls_there())
        self.there_cairn(state='off')
        self.assertEqual(self.hearting('connect', 'cairn', code=3), [
            '  cairn  설정됨 — 아직 확인하지 못했습니다: main-a의 케언이 꺼져 있습니다', NEXT])
        self.there_cairn()
        (self.there / 'hearting-is').write_text('before-contracts')
        self.assertEqual(self.hearting('connect', 'cairn', code=3), [
            '  cairn  설정됨 — 아직 확인하지 못했습니다: 그 서버의 하팅이 옛 판이라 케언을 물어볼 수 없습니다', NEXT])
        self.assertEqual(len(self.calls_there()), sent)

    def test_the_first_connect_to_a_server_keeps_the_laptop_copy(self):
        self.set_show(laptop=LaptopCopyKeptTests.LAPTOP)
        self.hearting('connect', 'cairn')
        self.assertEqual(self.setting(), {'schema_version': 1, 'cairn_server': self.THERE, 'laptop_copy': 'keep'})

    def test_disconnect_and_connect_bring_the_persons_values_back(self):
        self.set_cairn(json.dumps({'schema_version': 1, 'cairn_server': self.THERE, 'laptop_copy': 'keep',
                                   'blocked_folders': ['/srv/private'], 'note_of_mine': 1}))
        self.hearting('disconnect', 'cairn')
        self.assertEqual(self.hearting('connect', 'cairn')[2],
                         '  앞 설정에서 되살렸습니다: laptop_copy, blocked_folders, note_of_mine')
        self.assertEqual(self.setting(), {'schema_version': 1, 'cairn_server': self.THERE, 'laptop_copy': 'keep',
                                          'blocked_folders': ['/srv/private'], 'note_of_mine': 1})
        # This computer's own Cairn does not use `blocked_folders`: they stay in the setting.
        self.hearting('disconnect', 'cairn')
        self.install_cairn()
        self.assertEqual(self.hearting('connect', 'cairn'), [
            *CONNECTED, '  앞 설정에서 되살렸습니다: laptop_copy, blocked_folders, note_of_mine'])
        self.assertEqual(self.setting()['blocked_folders'], ['/srv/private'])


def stamp(ago: float = 0) -> str:
    """A time as Cairn writes it, `ago` seconds before now."""
    return time.strftime('%Y-%m-%dT%H:%M:%S.000Z', time.gmtime(time.time() - ago))


def clock(value: str) -> str:
    return time.strftime('%m-%d %H:%M', time.localtime(C._ms(value) / 1000))


class ReachedSide(ConnectSide):
    """`--status` asking `cairn reached`: what the stand-in answers, and what the command then says."""

    KO = {'FLEET_NOW_LANG': 'ko'}
    LINE = '노트북의 케언'
    PERSON = ' · 노트북에는 케언 앱을 켜면 내려받습니다'
    ASK_NOTHING = 'C.Turn.ask_reached = lambda self, bundles: None'     # the output as it was before

    def reached(self, how, folder: Path | None = None, root: Path | None = None):
        self.install_cairn(folder, root, reached=how)

    def status(self, *args, extra=None, disk='ok') -> str:
        done = self.run_show('--status', *args, extra=self.KO if extra is None else extra, disk=disk)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertEqual(done.stderr, '')
        return done.stdout

    def said(self, out: str) -> list[str]:
        """The reached lines, each checked to stand directly under its page's received line."""
        lines = out.splitlines()
        found = [i for i, line in enumerate(lines) if line.startswith('  ' + self.LINE)]
        for i in found:
            self.assertIn('케언 서버에 접수됨', lines[i - 1], out)
        return [lines[i].strip() for i in found]

    def questions(self, folder: Path | None = None) -> list[list[str]]:
        return [json.loads(call['request'])['registration_ids']
                for call in self.asked(folder) if call['argv'][1] == 'reached']


class ReachedTests(ReachedSide, CairnRegisterTests):
    """This computer's own Cairn."""

    def setUp(self):
        super().setUp()
        self.install_cairn()
        self.command_setting()

    def command_setting(self, **values):
        self.set_cairn(json.dumps({'schema_version': 1, 'cairn_command': str(self.bin / 'cairn'),
                                   'server_root': str(self.server_root), 'synthetic': True, **values}))

    def test_each_answer_is_one_line_under_the_received_line(self):
        self.show_page()
        at, old, fresh = '2026-12-29T21:52:07.123Z', stamp(3600 * 20), stamp(60)
        head = '노트북의 케언: '
        for case, how, line, away in (
                ('arrived', {'status': 'arrived', 'at': at, 'laptop_seen_at': old}, f'도착함 ({clock(at)})', False),
                ('arrived, no time', {'status': 'arrived'}, '도착함', False),
                ('on', {'laptop_seen_at': fresh}, '아직 받지 않음 — 앱이 켜져 있어 곧 받습니다', False),
                ('off', {'laptop_seen_at': old},
                 f'아직 받지 않음 — 앱이 마지막으로 물은 때는 {clock(old)}입니다. 앱을 켜면 받습니다', True),
                ('never', {}, '아직 받지 않음 — 케언 앱을 켜면 받습니다', True),
                ('not coming', {'status': 'not-coming', 'laptop_seen_at': old}, '노트북으로 내려가지 않는 산출물입니다', False),
                ('unknown', {'status': 'unknown', 'laptop_seen_at': old}, None, False)):
            with self.subTest(case):
                self.reached(how)
                out = self.status()
                self.assertEqual(self.said(out), [head + line] if line else [], out)
                [person] = self.blocks(out)[1]
                self.assertEqual((person.endswith(self.PERSON), person.count('케언 앱')), (away, int(away)), person)
                self.assertIn('실용신안 명세서 v1', person)
                data = json.loads(self.status('--json'))
                self.assertEqual(data['bundles'][0]['cairn']['reached'],
                                 {'status': how.get('status', 'waiting'), 'at': how.get('at'),
                                  'laptop_seen_at': how.get('laptop_seen_at')})
                self.assertEqual(data['for_person'][0].endswith(self.PERSON), away)
        self.assertEqual(self.questions()[-1], [self.rec()['registration_id']])

    def test_the_words_in_english_and_the_time_of_this_computer(self):
        self.show_page()
        self.reached({'status': 'arrived', 'at': '2026-12-29T21:52:07.123Z'})
        self.assertIn('  Cairn on the laptop: arrived (12-30 06:52)\n',
                      self.status(extra={'FLEET_NOW_LANG': 'en', 'TZ': 'Asia/Seoul'}))
        self.reached({'laptop_seen_at': '2026-12-29T14:10:00Z'})
        out = self.status(extra={'FLEET_NOW_LANG': 'en', 'TZ': 'Asia/Seoul'})
        self.assertIn('  Cairn on the laptop: not fetched yet — the app last asked at 12-29 23:10; it fetches once '
                      'the app is on\n', out)
        self.assertIn(' · the laptop downloads it once the Cairn app is on', self.blocks(out)[1][0])

    def test_one_question_holds_the_shown_pages_newest_first(self):
        self.show_page()
        first = self.rec()['registration_id']
        other = self.make_page(self.work / 'second', 'Second', 'x')
        self.show_page(other)
        second = self.rec(other)['registration_id']
        self.reached({'status': 'arrived'})
        out = self.status()
        self.assertEqual((self.said(out), self.questions()), (['노트북의 케언: 도착함'] * 2, [[second, first]]), out)
        out = self.status(disk='py:C.REACHED_MAX = 1')
        self.assertEqual((self.said(out), self.questions()[-1]), (['노트북의 케언: 도착함'], [second]), out)

    def test_a_version_received_before_is_asked_by_that_number_too(self):
        self.show_page()
        first = self.rec()['registration_id']
        self.show_page(None, '--ask', 'review')        # the same version under another request
        second = self.rec()['registration_id']
        self.assertNotEqual(first, second)
        self.reached({'status': 'arrived', 'unknown': [second]})
        out = self.status()
        self.assertEqual((self.said(out), self.questions()), (['노트북의 케언: 도착함'], [[second, first]]), out)

    def test_a_cli_path_setting_asks_through_this_computers_command(self):
        self.set_cairn()
        self.show_page()
        self.reached({'status': 'arrived'})
        self.assertEqual(self.said(self.status()), ['노트북의 케언: 도착함'])

    def test_the_output_is_unchanged_when_there_is_nothing_to_say(self):
        self.show_page()
        before = self.status(disk='py:' + self.ASK_NOTHING)
        self.assertIn('케언 서버에 접수됨', before)
        quick = 'py:C.REACHED_SECONDS = 1.0'
        for case, how in (('an older Cairn', 'usage'), ('busy', 'busy'), ('it fails', 'error'), ('junk', 'junk'),
                          ('it does not answer', 'silent'), ('no time in it', {'laptop_seen_at': 'yesterday'}),
                          ('no such day', {'status': 'arrived', 'at': '2026-13-40T00:00:00Z'})):
            with self.subTest(case):
                self.reached(how)
                asked, started = len(self.questions()), time.monotonic()
                self.assertEqual(self.status(disk=quick), before)
                self.assertLess(time.monotonic() - started, 20)
                self.assertGreater(len(self.questions()), asked)       # it was asked, and nothing came of it
        self.assertLessEqual(C.REACHED_SECONDS, 5)

    def test_nothing_is_asked_without_a_setting_or_with_the_copy_kept(self):
        self.show_page()
        self.reached({'status': 'arrived'})
        for case, change in (('keep', lambda: self.command_setting(laptop_copy='keep')),
                             ('a setting that cannot be used', lambda: self.command_setting(synthetic='yes')),
                             ('no setting', (self.config / 'hearting' / 'cairn-register.json').unlink)):
            with self.subTest(case):
                change()
                out = self.status()
                self.assertEqual((out, self.questions()), (self.status(disk='py:' + self.ASK_NOTHING), []))
                self.assertNotIn(self.LINE, out)


class ReachedServerTests(ReachedSide, ServerSide):
    """Another server's Cairn: the question crosses the same way as `contracts` and `listed`."""

    def setUp(self):
        super().setUp()
        self.reached({'status': 'arrived'}, self.there / '.local', self.there / 'cairn-server')

    def test_the_question_crosses_to_the_other_servers_cairn(self):
        self.show_page()
        out = self.status()
        self.assertEqual((self.said(out), self.questions(self.there / '.local')),
                         (['노트북의 케언: 도착함'], [[self.rec()['registration_id']]]), out)
        self.assertEqual(self.left_there(), [])

    def test_an_older_hearting_or_a_line_that_is_down_there_adds_nothing(self):
        self.show_page()
        before = self.status(disk='py:' + self.ASK_NOTHING)
        for case, change in (('older', lambda: (self.there / 'hearting-is').write_text('before-reached')),
                             ('off', lambda: self.way('off')), ('stuck', lambda: self.way('stuck'))):
            with self.subTest(case):
                change()
                self.assertEqual(self.status(disk='py:C.REACHED_SECONDS = 1.0'), before)
        self.assertEqual(self.questions(self.there / '.local'), [])


class AboutSide(ConnectSide):
    """A question about the page just handed over (`questions ask --about`); `question_told.test.py` has the rest."""

    ACCEPTS = ['cairn.told/v1']

    def ask(self, argv: list[str]) -> dict:
        """`hearting run questions <argv>` in a window of its own, and the process it started ended; the question's row."""
        import human_wait_state as waits
        import questions
        import session_tidy as tidy
        from fleet import process_identity
        out, seat = io.StringIO(), tidy.session_seat(tidy.Seat('pane', 'about-seat', pane='fixture:p1', harness='claude'),
                                                     'claude', 'about-window')
        with mock.patch.dict(os.environ, self.env, clear=True), contextlib.redirect_stdout(out), \
                mock.patch.object(waits, '_request_producer'), mock.patch.object(tidy, 'resolve_seat', return_value=seat), \
                mock.patch.object(process_identity, 'current_launch_context', return_value=None), \
                mock.patch('dispatch_parent_completion.interactive_parent_identity', return_value=('claude', 'about-window')):
            self.assertEqual(questions.main([*argv, '--json']), 0)
            with open(waits.state_root() / 'cairn-told.lock') as lock:
                C.fcntl.flock(lock, C.fcntl.LOCK_EX)
            return waits._find_message(json.loads(out.getvalue())['id'])

    def told(self, calls: list[dict]) -> list[dict]:
        return [json.loads(call['request']) for call in calls if call['argv'][1] == 'told']


class AskAboutTests(AboutSide, CairnRegisterTests):
    """The line for the agent with the question's command, as it is to be run."""

    LINE = 'hearting run questions ask'

    def setUp(self):
        super().setUp()
        self.install_cairn(accepts=self.ACCEPTS)
        self.set_cairn(json.dumps({'schema_version': 1, 'cairn_command': str(self.bin / 'cairn'),
                                   'server_root': str(self.server_root)}))

    def lines(self, *args, **kw) -> tuple[list[str], list[str]]:
        """The question commands in (the agent's block, the person's)."""
        return tuple([x.strip() for x in block if self.LINE in x]
                     for block in self.blocks(self.show_page(None, *args, **kw).stdout))

    def test_a_choice_or_an_approval_asked_for_prints_its_command(self):
        for ask in ('select', 'approve'):
            for language in ('ko', 'en'):
                with self.subTest(ask=ask, language=language):
                    agent, person = self.lines('--ask', ask, '--reason', 'pick one', extra={'FLEET_NOW_LANG': language})
                    self.assertEqual((len(agent), person), (1, []), agent)
                    self.assertTrue(agent[0].endswith(f" --recommend 1 --about {self.bundle()['id']}"), agent)
        self.assertEqual(self.lines('--ask', 'review', '--reason', 'read it'), ([], []))
        self.assertEqual(self.lines('--reason', 'a new result'), ([], []))
        self.show_page(None, '--ask', 'select', '--reason', 'pick one')
        self.assertNotIn(self.LINE, self.run_show('--status').stdout)

    def test_the_printed_command_asks_a_question_that_cairn_hears_of(self):
        agent, _ = self.lines('--ask', 'select', '--reason', 'pick one')
        row = self.ask(shlex.split(agent[0][agent[0].index(self.LINE):])[3:])
        self.assertEqual([page['registration_id'] for page in row['about']], [self.rec()['registration_id']])
        self.assertEqual([(told['registration_id'], told['question']['id'], told['question']['state'])
                          for told in self.told(self.calls())], [(self.rec()['registration_id'], row['id'], 'asked')])

    def test_one_that_waits_prints_it_and_one_not_registered_does_not(self):
        self.set_modes('busy')
        self.assertEqual(len(self.lines('--ask', 'select', '--reason', 'pick one')[0]), 1)
        self.set_modes('rejected')
        self.assertEqual(self.lines('--ask', 'select', '--reason', 'pick one'), ([], []))
        self.set_cairn(json.dumps({'schema_version': 1, 'inbox_path': str(self.base / 'inbox'), 'host': 'here'}))
        self.assertEqual(self.lines('--ask', 'select', '--reason', 'pick one'), ([], []))
        (self.config / 'hearting' / 'cairn-register.json').unlink()
        self.assertEqual(self.lines('--ask', 'select', '--reason', 'pick one'), ([], []))


class ToldServerTests(AboutSide, ServerSide):
    """Another server's Cairn hears of the question over the same line."""

    def setUp(self):
        super().setUp()
        self.install_cairn(self.there / '.local', self.there / 'cairn-server', accepts=self.ACCEPTS)
        (self.there / '.config' / 'hearting' / 'cairn-register.json').write_text(json.dumps(
            {'schema_version': 1, 'cairn_command': str(self.there / '.local' / 'bin' / 'cairn'),
             'server_root': str(self.there / 'cairn-server')}))
        self.show_page(None, '--ask', 'select', '--reason', 'pick one')

    def test_the_request_crosses_word_for_word(self):
        row = self.ask(['ask', 'which one?', '--choice', 'a', '--choice', 'b', '--about', self.bundle()['id']])
        rid = self.rec()['registration_id']
        self.assertEqual(self.told(self.calls_there()), [{'schema': 'cairn.told/v1', 'registration_id': rid, 'question': {
            'id': row['id'], 'state': 'asked', 'asked_at': C._utc(int(row['since'] * 1000))}}])
        self.assertEqual([page['told'] for page in row['about']], ['asked'])
        self.assertNotIn('which one?', (self.base / 'ssh.log').read_text())
        self.assertEqual((self.left_there(), self.calls()), ([], []))

    def test_an_older_hearting_or_a_line_that_is_down_keeps_it(self):
        for case, change in (('older', lambda: (self.there / 'hearting-is').write_text('before-told')),
                             ('off', lambda: self.way('off'))):
            with self.subTest(case):
                change()
                row = self.ask(['ask', case, '--about', self.bundle()['id']])
                self.assertEqual((self.told(self.calls_there()), [page.get('told') for page in row['about']]), ([], [None]))


class DirectWayUnchangedTests(CairnRegisterTests):
    """Registering on this host's own Cairn keeps every ID and label it had before the inbox."""

    def test_ids_and_the_label_name_no_host(self):
        self.set_cairn()
        for page, key in ((self.page_dir, f'{self.root_id}\n{self.page_dir.relative_to(self.reports)}/index.html'),
                          (self.make_page(self.work / 'plain', 'Outside', 'x'), f'host-path\n{self.work}/plain/index.html'),
                          (self.make_page(self.work / 'n' / '.agent_reports' / 'research' / 'r', 'No identity', 'x'),
                           'project:n\nresearch/r/index.html')):
            self.show_page(page)
            request = json.loads(self.calls()[-1]['request'])
            artifact, version = 'show_' + hashlib.sha256(key.encode()).hexdigest()[:32], request['revision']['id']
            self.assertEqual((request['artifact']['id'], request['revision']['label']), (artifact, 'v1'))
            self.assertEqual(request['registration_id'], 'hreg_' + hashlib.sha256(
                f"{artifact}\n{version}\n{request['attention']['id']}".encode()).hexdigest()[:32])
            self.assertEqual(set(self.rec(page)) & {'source', 'placed', 'metas', 'named_by'}, set())

    def test_no_shared_folder_is_touched_without_an_inbox(self):
        never = "def never(*a, **k):\n    touch('touched')\n    raise SystemExit(9)\nC._apart = C.Inbox.__init__ = never"
        for set_up in (lambda: None, self.set_cairn):
            set_up()
            for args in ((str(self.page_dir / 'index.html'),), ('--status',)):
                done = self.run_show(*args, disk='py:' + never)
                self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertEqual(self.rec()['state'], 'accepted')
        self.assertFalse((self.base / 'flags' / 'touched').exists())


class LaptopCopyKeptTests(CairnRegisterTests):
    """`"laptop_copy": "keep"`: the laptop copy and its list go on as without the setting, and each page is registered."""

    LAPTOP = {'ssh_host': 'laptop', 'dir': '~/agent_delivery'}
    RECEIVED = 'Received by the Cairn server — 실용신안 명세서 v1 · v1 (sequence 1)'

    def setUp(self):
        super().setUp()
        self.set_show(laptop=self.LAPTOP)

    def set_way(self, **values):
        """The switch, registering on this host's own Cairn."""
        self.set_cairn(**values)

    def answer(self):
        """What Cairn does by itself before the next command (its own command answers at once)."""

    def set_ssh(self, script: str):
        (self.bin / 'ssh').write_text(script)
        (self.bin / 'ssh').chmod(0o755)

    def laptop_list(self) -> str:
        return (self.laptop_home / 'agent_delivery' / 'index.html').read_text(encoding='utf-8')

    def registered_rid(self) -> str:
        return self.pointer()['registration_id']

    def first_line(self) -> str:
        """The registration's line right after a page's first hand-over."""
        return self.RECEIVED

    @staticmethod
    def without_cairn(text: str) -> list[str]:
        return [line for line in text.splitlines() if 'Cairn' not in line]

    def test_a_page_is_copied_and_registered_links_first(self):
        self.set_way(laptop_copy='keep')
        out = self.show_page().stdout
        base = (self.laptop_home / 'agent_delivery').resolve()
        places = [out.index(text) for text in ('  Link (laptop file): file://', f'  List (laptop): file://{base}/index.html\n',
                                               '  Laptop: arrival confirmed (', self.first_line())]
        self.assertEqual(places, sorted(places), out)
        self.assertNotRegex(out, r'localhost|127\.0\.0\.1')
        bundle = self.bundle()
        self.assertEqual((bundle['laptop']['state'], bundle['laptop_current']['version_id']),
                         ('arrived', bundle['laptop']['version_id']))
        self.assertIn(f'data-id="{bundle["id"]}"', self.laptop_list())
        self.assertIn('실용신안 명세서 v1', self.laptop_list())
        self.answer()
        status = self.run_show('--status').stdout
        places = [status.index(text) for text in ('  Link (laptop file): file://', '  Laptop: arrival confirmed (', self.RECEIVED)]
        self.assertEqual(places, sorted(places), status)
        self.assertEqual(self.rec()['state'], 'accepted')
        data = json.loads(self.run_show('--status', '--json').stdout)['bundles'][0]
        self.assertEqual((data['laptop']['state'], data['states'], data['cairn']['state']), ('arrived', ['arrived'], 'accepted'))
        self.assertIn('laptop_current', data)
        handed = self.json_show()
        self.assertEqual((handed['bundle']['laptop']['state'], handed['laptop_index']['state'], handed['bundle']['cairn']['state']),
                         ('arrived', 'written', 'accepted'))

    def test_the_laptop_side_reads_as_without_the_setting(self):
        self.show_page()
        plain, plain_status = self.show_page().stdout, self.run_show('--status').stdout
        self.assertEqual(self.without_cairn(plain), plain.splitlines())
        calls = len(self.ssh_calls())
        self.show_page()
        each = len(self.ssh_calls()) - calls
        self.set_way(laptop_copy='keep')
        calls = len(self.ssh_calls())
        kept = self.show_page().stdout
        self.assertEqual(len(self.ssh_calls()) - calls, each)
        self.assertEqual(self.without_cairn('\n'.join(self.blocks(kept)[0])), self.blocks(plain)[0])
        self.assertIn(self.first_line(), kept)
        self.answer()
        self.run_show('--status')       # an inbox's answer is read here, in a group of its own after the page
        kept_status = self.run_show('--status').stdout
        self.assertEqual(self.without_cairn('\n'.join(self.blocks(kept_status)[0])), self.blocks(plain_status)[0])
        self.assertIn(self.RECEIVED, kept_status)
        # Without the line, Cairn alone brings files: nothing of the laptop is said or sent.
        self.set_way()
        calls = len(self.ssh_calls())
        for out in (self.show_page().stdout, self.run_show('--status').stdout):
            self.assertNotIn('laptop file', out)
            self.assertNotIn('Laptop', out)
        self.assertEqual(len(self.ssh_calls()), calls)

    def test_a_laptop_out_of_reach_never_stops_the_registration(self):
        self.set_way(laptop_copy='keep')
        for script, why in (('#!/bin/sh\nexit 255\n', 'no connection to the laptop'), ('not a program', None)):
            with self.subTest(why):
                self.set_ssh(script)
                page = self.make_page(self.reports / 'research' / f'far-{why is None}', '실용신안 명세서 v1', str(why))
                out = self.show_page(page).stdout
                self.assertIn('  No link to open on the laptop — ' + (why or ''), out)
                self.assertLess(out.index('No link to open'), out.index('Cairn'))
                self.answer()
                self.run_show('--status')
                self.assertEqual(self.rec(page)['state'], 'accepted')

    def test_the_refresh_worker_registers_what_waits_and_copies_nothing(self):
        self.set_way(laptop_copy='keep')
        self.hold_back()
        self.show_page()
        self.assertEqual(self.rec()['state'], 'pending')
        calls = self.ssh_calls()
        self.let_go()
        probe = 'import sys; sys.path.insert(0, sys.argv[1]); import artifact_entrance as e; e._retry_cairn_registrations()'
        for _ in range(2):      # an inbox places it in one turn and reads the answer in the next
            subprocess.run([sys.executable, '-c', probe, str(HERE)], env=self.env, check=True, timeout=60)
            self.answer()
        self.assertEqual((self.rec()['state'], self.ssh_calls()), ('accepted', calls))

    def hold_back(self):
        self.set_modes('error')

    def let_go(self):
        self.set_modes('stored')

    def test_the_persons_own_computer_has_no_copy_to_keep(self):
        self.set_way()
        mac = {'disk': 'py:sys.platform = "darwin"'}
        self.show_page(**mac)
        self.answer()
        self.run_show('--status', **mac)
        alone = [self.show_page(**mac).stdout, self.run_show('--status', **mac).stdout]
        self.set_way(laptop_copy='keep')
        self.assertEqual([self.show_page(**mac).stdout, self.run_show('--status', **mac).stdout], alone)
        self.assertNotIn('laptop', alone[0].lower())
        self.assertEqual(self.ssh_calls(), [])

    def test_an_unusable_setting_still_copies_and_says_so_once(self):
        path = self.config / 'hearting' / 'cairn-register.json'
        for number, (text, words) in enumerate((
                ({'schema_version': 1, 'cli_path': self.cli, 'laptop_copy': 'keep'}, '"server_root" is missing'),
                ({'schema_version': 1, 'inbox_path': '/shared', 'laptop_copy': 'keep'}, '"host" must be 1 to 40'),
                ({'laptop_copy': 'keep'}, 'needs a JSON object'))):
            with self.subTest(words):
                self.set_cairn(json.dumps(text))
                page = self.make_page(self.reports / 'research' / f'page-{number}', f'Page {number}', 'x')
                out = self.show_page(page).stdout
                self.assertIn(f'Cairn setting error — {words}', out)
                for block in self.blocks(out):      # once in the page's lines and once to the person
                    self.assertEqual(sum('Cairn' in line for line in block), 1, out)
                self.assertIn(f'({path}). Nothing is registered', out)
                self.assertIn('  Link (laptop file): file://', out)
                self.assertIn('  List (laptop): file://', out)
                self.assertIn(f'Page {number}', self.laptop_list())
                status = self.run_show('--status').stdout
                self.assertIn('Cairn setting error — ', status)
                self.assertIn('  Laptop: arrival confirmed (', status)
        # Nothing says to keep it: a file that cannot be read as JSON, or a value that is not `keep`.
        calls = self.ssh_calls()
        for text in ('{"laptop_copy": "keep"', json.dumps({'schema_version': 1, 'cli_path': self.cli, 'laptop_copy': 'yes',
                                                          'server_root': str(self.server_root)})):
            self.set_cairn(text)
            for out in (self.show_page().stdout, self.run_show('--status').stdout):
                self.assertIn('Cairn setting error — ', out)
                self.assertIn(f'({path}). Nothing is registered, and no laptop copy is made\n', out)
                self.assertNotIn('laptop file', out)
        korean = self.run_show('--status', extra={'FLEET_NOW_LANG': 'ko'}).stdout
        self.assertIn(f'({path}). 등록하지 않고 노트북 복사도 하지 않음\n', korean)
        self.assertEqual((self.ssh_calls(), self.calls()), (calls, []))

    def test_a_page_handed_over_before_the_line_was_added_was_not_sent_then(self):
        self.set_way()
        self.show_page()
        self.set_way(laptop_copy='keep')
        self.assertIn('  No link to open on the laptop — it was not sent to the laptop at that time\n',
                      self.run_show('--status').stdout)
        self.assertIn('  노트북에서 열 링크 없음 — 그때는 보내지 않았음\n',
                      self.run_show('--status', extra={'FLEET_NOW_LANG': 'ko'}).stdout)
        self.set_show()                     # no laptop set up at all: there is no way
        self.assertIn('  No link to open on the laptop — there was no way to send it to the laptop from this server\n',
                      self.run_show('--status').stdout)

    # -- what the request says of the hand-over ------------------------------
    def request(self, page=None) -> dict:
        return json.loads(self.rec(page)['request'])

    def copied(self, handed: dict, state: str, version_id: str | None):
        """The copy's result in a request: this host's own Cairn gets it."""
        self.assertRegex(handed['laptop'].pop('at'), r'^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z$')
        self.assertEqual(handed.pop('laptop'), {'state': state, 'version_id': version_id})

    def test_the_request_says_when_the_page_was_handed_over_and_whether_it_arrived(self):
        self.set_way(laptop_copy='keep')
        self.show_page()
        bundle, handed = self.bundle(), self.request()['handed']
        at = handed['at']
        self.assertEqual(at, C._utc(int(bundle['updated'] * 1000)))
        self.copied(handed, 'arrived', bundle['laptop_current']['version_id'])
        self.assertEqual(handed, {'at': at})

    def test_the_files_of_a_handed_folder_that_stay_here_are_counted(self):
        self.set_way(laptop_copy='keep')
        out = self.run_show(str(self.page_dir)).stdout
        self.assertIn('Not sent to Cairn: 1 file the entry page does not reach', out)
        request, bundle = self.request(), self.bundle()
        self.assertEqual(request['handed']['not_sent_files'], 1)
        # Each hash is of its own set: the laptop got the whole folder, Cairn what the page reaches.
        self.assertNotEqual(bundle['laptop']['version_id'], request['revision']['id'])
        self.copied(request['handed'], 'arrived', bundle['laptop']['version_id'])

    def test_a_copy_that_did_not_arrive_is_said_and_the_page_registered(self):
        self.set_way(laptop_copy='keep')
        self.set_ssh('#!/bin/sh\nexit 255\n')
        self.show_page()
        handed = self.request()['handed']
        self.copied(handed, 'missing', self.bundle()['laptop']['version_id'])
        self.assertEqual(list(handed), ['at'])

    def test_without_a_laptop_copy_only_the_time_is_said(self):
        for number, (way, show) in enumerate((({}, self.LAPTOP), ({'laptop_copy': 'keep'}, None))):
            with self.subTest(way):
                self.set_show(**({'laptop': show} if show else {}))
                self.set_way(**way)
                page = self.make_page(self.reports / 'research' / f'alone-{number}', f'Alone {number}', 'x')
                self.show_page(page)
                self.assertEqual(self.request(page)['handed'], {'at': C._utc(int(self.bundle(page)['updated'] * 1000))})


class LaptopCopyKeptWhileCairnFailsTests(LaptopCopyKeptTests):
    """The other half, on this host's own Cairn: whatever its command does, the page is on the laptop and said so."""

    def test_no_answer_from_cairn_takes_the_copy_or_its_link_back(self):
        self.set_way(laptop_copy='keep')
        for mode, line in (('error', 'Cairn registration waiting (v1)'), ('rejected', 'Cairn registration refused (v1)'),
                           ('hang', 'Cairn registration waiting (v1) — no answer in time')):
            with self.subTest(mode):
                self.set_modes(mode)
                page = self.make_page(self.reports / 'research' / mode, f'Page {mode}', mode)
                out = self.show_page(page, limit=1.0, sweep=1.0).stdout
                self.assertLess(out.index('  Link (laptop file): file://'), out.index(line))
                self.assertEqual(self.bundle(page)['laptop']['state'], 'arrived')
                self.assertIn(f'Page {mode}', self.laptop_list())

    def test_the_link_is_printed_before_cairn_is_called(self):
        self.set_way(laptop_copy='keep')
        self.set_modes('hang')
        running = self.start_show(str(self.page_dir / 'index.html'))
        self.addCleanup(running.communicate)
        self.addCleanup(running.kill)
        seen = []
        while not seen or seen[-1] and 'State: ' not in seen[-1]:
            seen.append(running.stdout.readline())
        self.assertIsNone(running.poll())
        self.assertIn('  Link (laptop file): file://', ''.join(seen))
        self.assertNotIn('Cairn', ''.join(seen))


class LaptopCopyKeptInboxTests(LaptopCopyKeptTests):
    """The same through an inbox: the page waits there, and Cairn's answer is read by the next command."""

    def setUp(self):
        super().setUp()
        self.cairn = CairnSide(self, self.base / 'shared')
        self.cairn.open()

    def set_way(self, **values):
        self.set_cairn(json.dumps({'schema_version': 1, 'inbox_path': str(self.cairn.root), 'host': 'host-a',
                                   'synthetic': True, **values}))

    def answer(self):
        for folder in self.cairn.bundles():
            self.cairn.take(folder)

    def first_line(self) -> str:
        return 'Cairn registration waiting (v1) — it is in the Cairn inbox, with no answer yet.'

    def record_file(self, rid: str, server_root=None) -> Path:
        return next((self.show_state() / 'cairn' / 'records').glob(f'*/{C.inbox_key("host-a")}/{rid}.json'))

    def hold_back(self):
        (self.cairn.root / 'inbox.json').unlink()

    def let_go(self):
        self.cairn.open()

    def copied(self, handed: dict, state: str, version_id: str | None):
        self.assertNotIn('laptop', handed)      # through the inbox, only when it was handed over


class LateArrivalTests(CairnRegisterTests):
    """A page the laptop did not get goes when it answers again, and Cairn is told it arrived."""

    LINE = 'Earlier pages the laptop had not received, sent now: '
    GOING_ON = 'Earlier pages going on to the laptop after this command: '
    ALONE = 'D._send_after = lambda state, turn: False\n'          # the command by itself: nothing goes on after it

    def setUp(self):
        super().setUp()
        self.set_show(laptop={'ssh_host': 'laptop', 'dir': '~/agent_delivery'})

    def laptop_on(self, on: bool = True):
        (self.bin / 'ssh').write_text(FAKE_SSH if on else '#!/bin/sh\nexit 255\n')
        (self.bin / 'ssh').chmod(0o755)

    def other(self, name: str) -> Path:
        return self.make_page(self.reports / 'research' / name, name, name)

    def missed(self, *pages):
        self.laptop_on(False)
        for page in pages:
            self.show_page(page)
            self.assertEqual(self.bundle(page)['laptop']['state'], 'missing')
        self.laptop_on()

    def arrivals(self) -> list[dict]:
        return [json.loads(c['request']) for c in self.calls() if c['argv'][1] == 'arrival']

    def test_the_next_hand_over_sends_what_the_laptop_missed_and_tells_cairn_once(self):
        self.set_cairn(laptop_copy='keep')
        first, gone = self.other('first'), self.other('gone')
        self.missed(first, gone)
        rid = self.pointer(first)['registration_id']
        shutil.rmtree(gone)
        out = self.show_page().stdout
        self.assertIn(self.LINE + '1', out)
        self.assertEqual(self.bundle(first)['laptop']['state'], 'arrived')
        self.assertIn(self.bundle(first)['id'], (self.laptop_home / 'agent_delivery' / 'index.html').read_text())
        [sent] = self.arrivals()
        self.assertEqual((sent['schema'], sent['registration_id'], sent['laptop']['state'], sent['laptop']['version_id']),
                         ('cairn.handed-arrival/v1', rid, 'arrived', self.bundle(first)['laptop']['version_id']))
        self.assertRegex(sent['laptop']['at'], r'^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z$')
        out = self.show_page().stdout
        self.assertNotIn(self.LINE, out)
        self.assertEqual(len(self.arrivals()), 1)

    def test_handing_the_same_page_again_tells_cairn(self):
        self.set_cairn(laptop_copy='keep')
        self.missed(self.page_dir)
        out = self.show_page().stdout
        self.assertNotIn(self.LINE, out)
        self.assertEqual([a['registration_id'] for a in self.arrivals()], [self.pointer()['registration_id']])

    def test_cairn_off_or_refusing_never_fails_the_hand_over_and_is_told_later(self):
        self.set_cairn(laptop_copy='keep')
        first = self.other('first')
        self.missed(first)
        for mode in ('error', 'rejected'):
            self.set_modes(f'stored {mode}')        # this page's registration, then the notice
            out = self.show_page(self.other(mode)).stdout
            self.assertIn('Received by the Cairn server', out)
        self.assertEqual(self.bundle(first)['laptop']['state'], 'arrived')
        self.assertEqual(len(self.arrivals()), 2)
        self.set_modes('stored')
        self.show_page()
        self.show_page()
        self.assertEqual(len(self.arrivals()), 3)

    def test_a_laptop_out_of_reach_is_tried_once_and_no_more(self):
        first, second = self.other('first'), self.other('second')
        self.missed(first, second)
        self.laptop_on(False)
        script = '#!/bin/sh\necho x >> "$FAKE_SSH_LOG"\nexit 255\n'
        (self.bin / 'ssh').write_text(script)
        out = self.show_page().stdout
        self.assertEqual((len(self.ssh_calls()) - self.ssh_calls().count('x'), self.ssh_calls().count('x')),
                         (len(self.ssh_calls()) - 1, 1))
        self.assertNotIn(self.LINE, out)
        # Answering for this page, then gone: the first earlier one is tried, the rest are left.
        flag = self.base / 'used'
        (self.bin / 'ssh.real').write_text(FAKE_SSH)
        (self.bin / 'ssh.real').chmod(0o755)
        (self.bin / 'ssh').write_text(
            f'#!/bin/sh\nn=$(cat {flag} 2>/dev/null || echo 0); echo $((n+1)) > {flag}\n'
            f'[ "$n" -lt 2 ] && exec {self.bin}/ssh.real "$@"\nexit 255\n')
        out = self.show_page().stdout
        self.assertEqual((flag.read_text().strip(), self.bundle()['laptop']['state']), ('3', 'arrived'))
        self.assertNotIn(self.LINE, out)

    def test_the_time_added_is_limited_and_the_rest_goes_later(self):
        first = self.other('first')
        self.missed(first)
        out = self.show_page(disk='py:' + self.ALONE + 'D.CATCH_UP_SECONDS = 0').stdout
        self.assertEqual((self.bundle(first)['laptop']['state'], self.LINE in out, self.GOING_ON in out),
                         ('missing', False, False))
        # A copy that does not end is stopped at the limit.
        (self.bin / 'ssh.real').write_text(FAKE_SSH)
        (self.bin / 'ssh.real').chmod(0o755)
        (self.bin / 'ssh').write_text(f'#!/bin/sh\ncase "$*" in *{self.bundle(first)["id"]}*tar*) exec sleep 60;; esac\n'
                                      f'exec {self.bin}/ssh.real "$@"\n')
        began = time.monotonic()
        out = self.show_page(disk='py:' + self.ALONE + 'D.CATCH_UP_SECONDS = 6').stdout
        self.assertLess(time.monotonic() - began, 30)
        self.assertEqual((self.bundle(first)['laptop']['state'], self.bundle(first)['laptop']['reason'],
                          self.bundle()['laptop']['state']), ('missing', 'timeout', 'arrived'))
        self.laptop_on()
        self.assertIn(self.LINE + '1', self.show_page().stdout)

    # -- what the independent review of the catch-up found --------------------
    def stand_in_ssh(self, before: str):
        """The stand-in `ssh`, after `before` (shell; `$*` holds the laptop's script)."""
        (self.bin / 'ssh.real').write_text(FAKE_SSH)
        (self.bin / 'ssh.real').chmod(0o755)
        (self.bin / 'ssh').write_text(f'#!/bin/sh\n{before}\nexec {self.bin}/ssh.real "$@"\n')

    # -- what the hand-over's time could not take goes on after the command ---
    def until(self, true, seconds=60):
        deadline = time.monotonic() + seconds
        while not true():
            self.assertLess(time.monotonic(), deadline, 'not in time')
            time.sleep(0.05)

    def turn_free(self) -> bool:
        with D._late_turn(self.show_state()) as turn:
            return turn is not None

    def tars(self, page) -> str:
        """A shell pattern: the call that carries this page's files."""
        return f'*{self.bundle(page)["id"]}*tar*'

    def test_a_page_that_never_fits_the_limit_arrives_without_another_command(self):
        self.set_cairn(laptop_copy='keep')
        first = self.other('first')
        self.missed(first)
        sends = self.base / 'sends'
        # Cut twice with the whole limit while nothing could go on after the command: the command leaves it out.
        self.stand_in_ssh(f'case "$*" in {self.tars(first)}) echo x >> {sends}; exec sleep 60;; esac')
        for _ in range(3):
            self.show_page(disk='py:' + self.ALONE + 'D.CATCH_UP_SECONDS = 4')
        self.assertEqual(sends.read_text().count('x'), 2)      # the second try had no fewer files to send
        self.assertEqual((self.bundle(first)['laptop']['reason'], self.bundle(first)['laptop']['stuck']),
                         ('timeout', True))
        # It still takes longer than the limit: any next hand-over ends as before, and the page arrives after it.
        self.stand_in_ssh(f'case "$*" in {self.tars(first)}) echo x >> {sends}; sleep 8;; esac')
        began = time.monotonic()
        out = self.show_page(disk='py:D.CATCH_UP_SECONDS = 4').stdout
        self.assertLess(time.monotonic() - began, 8)
        self.assertEqual((self.LINE in out, self.GOING_ON + '1' in out, self.bundle(first)['laptop']['state']),
                         (False, True, 'missing'))
        self.until(lambda: self.bundle(first)['laptop']['state'] == 'arrived' and self.turn_free())
        self.assertEqual(sends.read_text().count('x'), 3)
        self.assertEqual([a['registration_id'] for a in self.arrivals()], [self.pointer(first)['registration_id']])
        out = self.show_page().stdout
        self.assertEqual((self.GOING_ON in out, len(self.arrivals()), sends.read_text().count('x')), (False, 1, 3))

    def test_every_page_the_time_did_not_reach_goes_on_after_the_command(self):
        pages = [self.other(name) for name in ('first', 'second', 'third')]
        gone = self.other('gone')
        self.missed(*pages, gone)
        shutil.rmtree(gone)
        self.assertEqual(self.json_show(disk='py:D.CATCH_UP_SECONDS = 0')['laptop_going_on'], 3)
        self.until(lambda: {self.bundle(p)['laptop']['state'] for p in pages} == {'arrived'} and self.turn_free())
        self.assertNotIn('laptop_going_on', self.json_show())

    def test_a_page_cut_with_little_time_left_goes_on_after_the_command(self):
        self.set_cairn(laptop_copy='keep')
        first, second = self.other('first'), self.other('second')
        self.missed(first, second)
        cut = self.base / 'cut'
        # The first page takes part of the time; the second one's first copy stands still until the limit cuts it.
        self.stand_in_ssh(f'case "$*" in {self.tars(first)}) sleep 4;; '
                          f'{self.tars(second)}) [ -e {cut} ] || {{ touch {cut}; exec sleep 60; }};; esac')
        out = self.show_page(disk='py:D.CATCH_UP_SECONDS = 10').stdout
        self.assertEqual((cut.exists(), self.LINE + '1' in out, self.GOING_ON + '1' in out), (True, True, True), out)
        self.until(lambda: self.bundle(second)['laptop']['state'] == 'arrived' and self.turn_free())
        self.assertEqual(sorted(a['registration_id'] for a in self.arrivals()),
                         sorted(self.pointer(p)['registration_id'] for p in (first, second)))

    def test_a_first_call_cut_by_the_limit_is_no_laptop_out_of_reach(self):
        for name, says in (('nothing', ''), ('its folder only', "printf '@@dir\\t/x\\n'; ")):
            with self.subTest(said=name):
                first, second = (self.other(f'{n} {len(name)}') for n in ('first', 'second'))
                self.missed(first, second)
                cut = self.base / f'cut-{len(name)}'
                self.stand_in_ssh(f'case "$*" in {self.tars(first)}) ;; *{self.bundle(first)["id"]}*@@inventoried*) '
                                  f'[ -e {cut} ] || {{ touch {cut}; {says}exec sleep 60; }};; esac')
                out = self.show_page(disk='py:D.CATCH_UP_SECONDS = 4').stdout
                self.assertTrue(cut.exists())
                self.assertIn(self.GOING_ON + '2', out)         # that page, and the one behind it
                self.until(lambda: {self.bundle(p)['laptop']['state'] for p in (first, second)} == {'arrived'}
                           and self.turn_free())

    def test_a_page_whose_source_no_longer_passes_is_not_said_to_go_on(self):
        first = self.other('first')
        self.missed(first)
        with D._locked(self.show_state()):
            bundles = D._registry(self.show_state())
            bundles[self.bundle(first)['token']]['laptop']['stuck'] = True
            D._save_registry(self.show_state(), bundles)
        style = first / 'assets' / 'doc.css'
        kept = style.read_text()
        style.unlink()
        self.assertNotIn('laptop_going_on', self.json_show())
        style.write_text(kept)
        self.assertEqual(self.json_show()['laptop_going_on'], 1)
        self.until(lambda: self.bundle(first)['laptop']['state'] == 'arrived' and self.turn_free())

    def test_a_command_called_without_stdin_hands_its_turn_over_too(self):
        first = self.other('first')
        self.missed(first)
        sends, go = self.base / 'sends', self.base / 'go'
        self.stand_in_ssh(f'case "$*" in {self.tars(first)}) echo x >> {sends}; '
                          f'while [ ! -e {go} ]; do sleep 0.1; done;; esac')
        self.show_page(disk='py:D.CATCH_UP_SECONDS = 0', before=lambda: os.close(0))
        self.until(sends.exists)
        free = self.turn_free()
        go.touch()
        self.assertFalse(free)
        self.until(lambda: self.bundle(first)['laptop']['state'] == 'arrived' and self.turn_free())

    def test_hand_overs_meanwhile_never_send_the_same_page_beside_it(self):
        self.set_cairn(laptop_copy='keep')
        first = self.other('first')
        self.missed(first)
        sends, go = self.base / 'sends', self.base / 'go'
        self.stand_in_ssh(f'case "$*" in {self.tars(first)}) echo x >> {sends}; '
                          f'while [ ! -e {go} ]; do sleep 0.1; done;; esac')
        self.show_page(disk='py:D.CATCH_UP_SECONDS = 0')
        self.until(sends.exists)
        for name in ('another', 'and-another'):         # both end while the page is still on its way
            out = self.show_page(self.other(name)).stdout
            self.assertNotIn(self.LINE, out)
            self.assertNotIn(self.GOING_ON, out)
        # `--earlier` waits for it to end instead of sending the page a second time.
        earlier = self.start_show('--earlier')
        self.addCleanup(earlier.kill)
        self.assertIn('Another command is sending the laptop earlier pages', earlier.stderr.readline())
        go.touch()
        out, err = earlier.communicate(timeout=60)
        self.assertEqual((earlier.returncode, 'Not on the laptop' in out), (0, False), out + err)
        self.assertEqual((sends.read_text().count('x'), self.bundle(first)['laptop']['state']), (1, 'arrived'))
        self.assertEqual([a['registration_id'] for a in self.arrivals()], [self.pointer(first)['registration_id']])

    def test_a_version_that_arrived_meanwhile_is_not_written_again(self):
        first = self.other('first')
        self.missed(first)
        there, go = self.base / 'there', self.base / 'go'
        self.stand_in_ssh(f'case "$*" in {self.tars(first)}) if [ ! -e {there} ]; then touch {there}; '
                          f'while [ ! -e {go} ]; do sleep 0.1; done; fi;; esac')
        self.show_page(disk='py:D.CATCH_UP_SECONDS = 0')
        self.until(there.exists)
        self.show_page(first)                           # handed over again while its earlier copy is on its way
        laptop = self.bundle(first)['laptop']
        self.assertEqual(laptop['state'], 'arrived')
        folder = self.laptop_home / 'agent_delivery' / D.STORE / self.bundle(first)['id'] / 'v' / laptop['version_id']

        def there_now():
            return sorted((str(p.relative_to(folder)), p.stat().st_ino, p.stat().st_mtime_ns) for p in folder.rglob('*'))
        before = there_now()
        go.touch()
        self.until(self.turn_free)
        self.assertEqual((there_now(), [p.name for p in folder.parent.iterdir()]), (before, [folder.name]))
        self.assertEqual(self.bundle(first)['laptop']['state'], 'arrived')

    def test_a_laptop_gone_meanwhile_ends_it_quietly_and_the_next_hand_over_goes_on(self):
        first, second = self.other('first'), self.other('second')
        self.missed(first, second)
        cut, tried = self.base / 'cut', self.base / 'tried'
        # The connection drops inside the first page's files, and from then on nothing answers.
        self.stand_in_ssh(f'[ -e {cut} ] && {{ echo x >> {tried}; exit 255; }}\n'
                          f'case "$*" in {self.tars(first)}) touch {cut}; '
                          f'head -c 20000 | {self.bin}/ssh.real "$@"; exit 255;; esac')
        self.show_page(disk='py:D.CATCH_UP_SECONDS = 0')
        self.until(lambda: tried.exists() and self.turn_free())
        self.assertEqual(tried.read_text().count('x'), 1)          # the second page asked once, and no more after it
        self.assertEqual({self.bundle(p)['laptop']['state'] for p in (first, second)}, {'missing'})
        self.assertEqual((self.show_state() / 'server.log').read_text(), '')
        self.laptop_on()
        self.assertIn(self.LINE + '2', self.show_page().stdout)
        self.assertEqual({self.bundle(p)['laptop']['state'] for p in (first, second)}, {'arrived'})

    def test_it_carries_no_worker_cleanup_tags(self):
        first, env = self.other('first'), self.base / 'env'
        self.missed(first)
        self.stand_in_ssh(f'case "$*" in {self.tars(first)}) env > {env}.new; mv {env}.new {env};; esac')
        self.show_page(disk='py:D.CATCH_UP_SECONDS = 0', extra={tag: 'x' for tag in D.WORKER_TAGS})
        self.until(lambda: env.exists() and self.turn_free())
        names = {line.partition('=')[0] for line in env.read_text().splitlines()}
        self.assertEqual((names & set(D.WORKER_TAGS), 'HS_TEST_MARKER' in names), (set(), True))

    def test_only_a_try_with_the_whole_limit_and_no_progress_is_judged(self):
        state = self.base / 'judged'
        state.mkdir()
        record = {'token': 't', 'id': 'i', 'order': 1, 'updated': 1.0}

        def tries(*attempts):
            """`(files to send, seconds it had)` for each, all cut off (or ended as a third item says): whether the
            command then leaves the page out."""
            D._save_registry(state, {'t': dict(record)})
            for sent, seconds, *ended in attempts:
                cut = {'state': 'missing', 'reason': 'timeout', 'version_id': 'v', 'sent': sent}
                cut.update(zip(('reason', 'version_id'), ended))
                with mock.patch.object(D, 'copy_to_laptop', return_value=cut):
                    D._copy_and_keep(state, {}, dict(record), state, {}, None, seconds)
            return bool(D._registry(state)['t']['laptop'].get('stuck'))

        whole = D.CATCH_UP_SECONDS
        self.assertTrue(tries((8, whole), (8, whole)))
        self.assertFalse(tries((8, whole), (8, 4.0)))                  # nor does a second try cut short
        self.assertTrue(tries((8, whole), (8, 4.0), (8, whole)))        # the first try still stands after it
        self.assertFalse(tries((8, whole), (3, whole)))                # it goes on from the files that arrived
        self.assertFalse(tries((8, 4.0), (8, whole)))                  # what was left of the time proves nothing
        self.assertFalse(tries((8, None), (8, whole)))
        # A try after the command that found the laptop gone takes no judgement back; other content is judged anew.
        self.assertTrue(tries((8, whole), (8, whole), (8, D.AFTER_SECONDS, 'unreachable')))
        self.assertFalse(tries((8, whole), (8, whole), (8, None, 'unreachable', 'w')))

    def test_a_page_handed_again_during_the_copy_is_not_told_as_arrived(self):
        self.set_cairn(laptop_copy='keep')
        first = self.other('first')
        self.missed(first)
        copying = self.bundle(first)        # what a catch-up holds while it copies
        self.make_page(first, 'first', 'second words')
        self.missed(first)                  # handed again meanwhile; this copy did not get there
        arrived = {'state': 'arrived', 't': time.time(), 'version_id': 'abc'}
        with mock.patch.dict(os.environ, self.env):
            self.assertIsNone(C.Turn(self.show_state()).arrive({**copying, 'laptop': arrived}, D))
            self.assertEqual(self.arrivals(), [])
            older = {k: v for k, v in self.bundle(first).items() if k != 'order'}       # as earlier releases left it
            self.assertEqual(C.Turn(self.show_state()).arrive({**older, 'laptop': arrived}, D), 'told')

    def test_earlier_keeps_that_the_source_changed(self):
        page = self.other('unregistered')
        self.missed(page)
        self.make_page(page, 'unregistered', 'changed since it was handed over')
        self.set_cairn(laptop_copy='keep')
        dry = self.run_show('--earlier', '--dry-run').stdout
        out = self.run_show('--earlier').stdout
        for text in (dry, out):
            self.assertIn('the source changed', text)
        handed = json.loads(self.rec(page)['request'])['handed']
        self.assertEqual((handed['source_changed'], handed['laptop']['state']), (True, 'arrived'))

    def test_writing_the_list_again_stays_within_the_limit(self):
        first = self.other('first')
        self.missed(first)
        flag, listed = self.base / 'flag', self.laptop_home / 'agent_delivery' / 'index.html'
        # Another hand-over writes the list during the copy, then the laptop stops answering the second look.
        self.stand_in_ssh(f'case "$*" in *{self.bundle(first)["id"]}*tar*) touch {flag}; '
                          f'echo "</html>" >> {listed};; *@@listed*) [ -e {flag} ] && exec sleep 60;; esac')
        began = time.monotonic()
        self.show_page(disk='py:D.CATCH_UP_SECONDS = 8')
        self.assertLess(time.monotonic() - began, 25)
        self.assertEqual(self.bundle(first)['laptop']['state'], 'arrived')

    def test_one_refusal_ends_the_notices_of_that_command_and_goes_last_after(self):
        self.set_cairn(laptop_copy='keep')
        first, second = self.other('first'), self.other('second')
        self.missed(first, second)
        self.set_modes('stored rejected')           # this page's registration, then every notice
        self.show_page()
        self.assertEqual((len(self.arrivals()), self.bundle(second)['laptop']['state']), (1, 'arrived'))
        self.set_modes('stored rejected')           # one notice is taken, the next refused
        self.show_page()
        self.assertEqual([bool(self.rec(p).get('arrival_told')) for p in (first, second)], [False, True])

    def test_a_small_page_cut_twice_by_bad_luck_is_not_left_out(self):
        first, second = self.other('first'), self.other('second')
        self.missed(first, second)
        ids = {name: self.bundle(page)['id'] for name, page in (('first', first), ('second', second))}

        def sends(**how):           # what the stand-in does before sending each page
            self.stand_in_ssh('case "$*" in ' + ' '.join(f'*{ids[n]}*tar*) {run};;' for n, run in how.items()) + ' esac')
        limit = 'py:' + self.ALONE + 'D.CATCH_UP_SECONDS = 10'
        sends(first='exec sleep 60')                                # a bad line takes the whole limit
        self.show_page(disk=limit)
        sends(first='sleep 6', second='sleep 5')                    # the other page goes first: too little is left
        self.show_page(disk=limit)
        laptop = self.bundle(first)['laptop']
        self.assertEqual((laptop['reason'], self.bundle(second)['laptop']['state']), ('timeout', 'arrived'))
        self.assertNotIn('stuck', laptop)
        sends(first='sleep 6')                                      # alone, it fits the limit
        self.show_page(disk=limit)
        self.assertEqual(self.bundle(first)['laptop']['state'], 'arrived')

    # -- the notice says so when the laptop got other content than Cairn holds ------
    def told_after(self, change) -> dict:
        """A page the laptop missed, `change`d, then sent by the next hand-over: the notice's `laptop`."""
        self.set_cairn(laptop_copy='keep')
        first = self.other('first')
        self.missed(first)
        change(first)
        self.show_page()
        [sent] = self.arrivals()
        return sent['laptop']

    def test_the_notice_says_the_source_changed(self):
        sent = self.told_after(lambda page: self.make_page(page, 'first', 'edited after it was handed over'))
        self.assertIs(sent['source_changed'], True)
        self.assertEqual(sorted(sent), ['at', 'source_changed', 'state', 'version_id'])

    def test_the_notice_of_an_unchanged_source_says_nothing_of_it(self):
        self.assertEqual(sorted(self.told_after(lambda page: None)), ['at', 'state', 'version_id'])

    def test_a_file_beside_the_page_is_no_change_of_it(self):
        self.set_cairn(laptop_copy='keep')
        notes, figure = self.other('notes'), self.other('figure')
        self.laptop_on(False)
        for folder in (notes, figure):                      # the folder, with the records beside the page
            self.assertEqual(self.run_show(str(folder)).returncode, 0)
        self.laptop_on()
        (notes / 'journal.jsonl').write_text('more of the journal\n')         # the page does not reach it
        (figure / 'figures' / 'bg.png').write_bytes(b'\x89PNG-redrawn')        # the page does
        self.show_page()
        said = {a['registration_id']: a['laptop'] for a in self.arrivals()}
        notes_sent, figure_sent = (said[self.pointer(p)['registration_id']] for p in (notes, figure))
        self.assertEqual(sorted(notes_sent), ['at', 'state', 'version_id'])
        self.assertIs(figure_sent.get('source_changed'), True)
        # the folder's own fingerprint did change for the notes: what Cairn holds is what was compared
        handed = json.loads(self.rec(notes)['request'])['handed']['laptop']
        self.assertNotEqual(notes_sent['version_id'], handed['version_id'])

    def test_where_the_version_cannot_be_made_again_the_folder_fingerprints_tell(self):
        self.set_cairn(laptop_copy='keep')
        pages = {name: self.other(name) for name in ('same', 'other', 'unknown')}
        self.missed(*pages.values())
        rids = {name: self.pointer(page)['registration_id'] for name, page in pages.items()}
        self.make_page(pages['other'], 'other', 'edited before it went')
        record = self.record_file(rids['unknown'])
        kept = json.loads(record.read_text())
        request = json.loads(kept['request'])
        del request['handed']['laptop']['version_id']       # a hand-over that kept no fingerprint
        record.write_text(json.dumps({**kept, 'request': json.dumps(request)}))
        self.set_modes('stored error')                      # this page's registration, then no notice is answered
        self.show_page()
        self.assertEqual({self.bundle(p)['laptop']['state'] for p in pages.values()}, {'arrived'})
        for name, page in pages.items():                    # edited after it went: that version cannot be made again
            self.make_page(page, name, 'edited after it went')
        self.set_modes('stored')
        before = len(self.arrivals())
        self.show_page()
        said = {a['registration_id']: a['laptop'].get('source_changed') for a in self.arrivals()[before:]}
        self.assertEqual({name: said[rid] for name, rid in rids.items()}, {'same': None, 'other': True, 'unknown': None})

    def test_earlier_counts_sends_and_tells(self):
        self.set_cairn(laptop_copy='keep')
        first, gone, there = self.other('first'), self.other('gone'), self.other('there')
        self.show_page(there)
        kept = self.bundle(there)
        self.missed(first, gone)
        shutil.rmtree(gone)
        before, ssh = self.bundles(), self.ssh_calls()
        calls = len(self.calls())
        dry = self.run_show('--earlier', '--dry-run').stdout
        self.assertIn('Not on the laptop: 2 (2 registered on Cairn): to send 1 · source gone 1', dry)
        self.assertIn('laptop: not there, will be sent', dry)
        self.assertEqual((self.bundles(), self.ssh_calls(), len(self.calls())), (before, ssh, calls))
        done = self.run_show('--earlier')
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertIn('Not on the laptop: 2 (2 registered on Cairn): sent 1 · source gone 1', done.stdout)
        self.assertEqual((self.bundle(first)['laptop']['state'], self.bundle(there)), ('arrived', kept))
        self.assertEqual([a['registration_id'] for a in self.arrivals()], [self.pointer(first)['registration_id']])
        again = self.run_show('--earlier').stdout
        self.assertIn('Not on the laptop: 1 (1 registered on Cairn): source gone 1', again)
        self.assertEqual(len(self.arrivals()), 1)

    def test_earlier_sends_the_laptop_before_it_registers(self):
        page = self.other('unregistered')
        self.missed(page)                       # handed over before Cairn was set up
        self.set_cairn(laptop_copy='keep')
        out = self.run_show('--earlier').stdout
        self.assertIn('Not on the laptop: 1 (0 registered on Cairn): sent 1', out)
        self.assertEqual((json.loads(self.rec(page)['request'])['handed']['laptop']['state'], self.arrivals()),
                         ('arrived', []))

    def test_an_inbox_is_told_nothing(self):
        self.set_cairn(json.dumps({'schema_version': 1, 'inbox_path': str(self.base / 'inbox'), 'host': 'h1',
                                   'laptop_copy': 'keep'}))
        first = self.other('first')
        self.missed(first)
        self.assertIn(self.LINE + '1', self.show_page().stdout)
        self.assertEqual((self.bundle(first)['laptop']['state'], self.arrivals()), ('arrived', []))

    def test_earlier_with_the_laptop_away_leaves_them(self):
        self.set_cairn(laptop_copy='keep')
        self.missed(self.other('first'), self.other('second'))
        self.laptop_on(False)
        (self.bin / 'ssh').write_text('#!/bin/sh\necho x >> "$FAKE_SSH_LOG"\nexit 255\n')
        ssh = self.ssh_calls().count('x')
        done = self.run_show('--earlier')
        self.assertEqual((done.returncode, self.ssh_calls().count('x') - ssh), (1, 1), done.stdout)
        self.assertIn('Not on the laptop: 2 (2 registered on Cairn): not sent 2', done.stdout)


class LaterRepository:
    """Pages handed over before their folder had a repository ID: Cairn is told it once the folder has one."""

    ONE, TWO = 'repo_' + '1' * 32, 'repo_' + '2' * 32
    # Busy, and a Cairn from before the command: how often it is asked. The limit is one a busy Cairn's tries fit in.
    TROUBLE = (('busy', 9.0, 3), ('usage', 9.0, 1))

    def root(self, *parts) -> Path:
        """A project's folder with an artifact root that has no identity yet."""
        project = self.work.joinpath(*parts)
        (project / '.agent_reports').mkdir(parents=True)
        return project

    def number(self, project: Path, repository: str):
        identity = project / '.agent_reports' / '.runtime' / 'artifact-admission' / 'v1' / 'root-identity.json'
        identity.parent.mkdir(parents=True, exist_ok=True)
        identity.write_text(json.dumps({
            'schema_version': 1, 'artifact_root_id': 'root_' + repository[5:], 'repository_id': repository,
            'issued_at': '2026-12-29T00:00:00Z', 'producer_contract_version': '1'}))

    def page(self, project: Path, name: str, body='x') -> Path:
        return self.make_page(project / '.agent_reports' / 'research' / name, name, body)

    def hand(self, page: Path, **kw) -> str:
        """The page handed over and received: the registration's ID."""
        self.assertIn('eceived by the Cairn server', self.show_page(page, **kw).stdout)
        return self.pointer(page)['registration_id']

    def cairn_calls(self) -> list[dict]:
        return self.calls()

    def told(self) -> list[tuple]:
        """What Cairn was told with `origin`: (registration, repository) of each call."""
        out = []
        for call in self.cairn_calls():
            if call['argv'][1] == 'origin':
                notice = json.loads(call['request'])
                self.assertEqual((notice.pop('schema'), sorted(notice), call['files']),
                                 ('cairn.registration-origin/v1', ['origin', 'registration_id'], {}))
                self.assertEqual(list(notice['origin']), ['repository_id'])
                out.append((notice['registration_id'], notice['origin']['repository_id']))
        return out

    def note(self, rid: str) -> dict:
        return json.loads(self.record_file(rid).read_text())

    def edit(self, rid: str, change):
        """A record as this command's earlier release left it."""
        record = self.note(rid)
        change(record)
        self.record_file(rid).write_text(json.dumps(record))

    def test_pages_from_before_the_folder_had_an_id_are_named_once(self):
        project = self.root('late')
        first, second = (self.page(project, name) for name in ('first', 'second'))
        earlier = [self.hand(first), self.hand(second)]
        before = {rid: self.note(rid) for rid in earlier}
        for record in before.values():
            request = json.loads(record['request'])
            self.assertEqual((request['project']['id'], 'repository_id' in request.get('origin', {})),
                             ('proj_' + C._h('project:late'), False))
        self.hand(self.page(project, 'third'))
        self.assertEqual(self.told(), [])           # no ID yet, so nothing to say
        earlier.append(self.pointer(project / '.agent_reports' / 'research' / 'third')['registration_id'])
        self.number(project, self.ONE)
        fourth = self.page(project, 'fourth')
        out = self.show_page(fourth).stdout
        self.assertEqual(sorted(self.told()), sorted((rid, self.ONE) for rid in earlier))
        for rid, record in before.items():          # nothing else of the record moved
            now = self.note(rid)
            self.assertRegex(now.pop('origin_told'), r'^\d{4}-\d\d-\d\dT')
            self.assertEqual(now, record)
        self.assertFalse(list((self.show_state() / 'cairn' / 'origin').iterdir()))
        fifth = self.show_page(self.page(project, 'fifth')).stdout
        self.assertEqual(len(out.splitlines()), len(fifth.splitlines()), out)       # nothing of it is printed
        self.hand(fourth)
        self.assertEqual(len(self.told()), 3)

    def test_the_same_page_again_and_pages_from_a_temporary_folder_are_named(self):
        project, scratch = self.root('late'), BoundaryTests.scratch_folder(self)
        draft, other = self.make_page(scratch / 'draft', 'Draft', '1'), self.make_page(scratch / 'other', 'Other', '1')
        below = self.page(project, 'below')
        earlier = [self.hand(draft, cwd=project), self.hand(other, cwd=project), self.hand(below)]
        self.assertEqual({json.loads(self.note(rid)['request'])['project']['id'] for rid in earlier},
                         {'proj_' + C._h('project:late')})
        shutil.rmtree(other)                        # gone since: the project it was called from still says its ID
        self.number(project, self.ONE)
        self.make_page(draft, 'Draft', '2')
        self.hand(draft, cwd=project)
        self.assertEqual(sorted(self.told()), sorted((rid, self.ONE) for rid in earlier))

    def test_another_folder_of_the_same_name_is_never_named(self):
        one, two, none = (self.root(parent, 'same') for parent in ('a', 'b', 'c'))
        scratch = BoundaryTests.scratch_folder(self)
        mine, *others = [self.hand(self.page(project, 'note', project.parent.name)) for project in (one, two, none)]
        draft = self.make_page(scratch / 'draft', 'Draft', '1')
        from_one = self.hand(draft, cwd=one)
        others += [self.hand(self.make_page(scratch / parent, 'Draft', parent), cwd=project)
                   for parent, project in (('b', two), ('c', none))]
        nowhere = self.hand(self.make_page(scratch / 'nowhere', 'Nowhere', '1'), cwd=scratch)
        self.number(one, self.ONE)
        self.number(two, self.TWO)
        self.make_page(draft, 'Draft', '2')
        self.hand(draft, cwd=two)                   # the same page, now called from the other folder of that name
        self.assertEqual(sorted(self.told()), sorted((rid, self.TWO) for rid in (others[0], others[2])))
        self.hand(self.page(one, 'next'))
        self.assertEqual(sorted(self.told()[2:]), sorted((rid, self.ONE) for rid in (mine, from_one)))
        for rid in (others[1], others[3], nowhere):
            self.assertNotIn('origin_told', self.note(rid))

    def test_a_record_from_before_its_folder_was_kept_is_left_alone(self):
        one, two, scratch = self.root('a', 'same'), self.root('b', 'same'), BoundaryTests.scratch_folder(self)
        draft = self.make_page(scratch / 'draft', 'Draft', '1')
        rid = self.hand(draft, cwd=one)
        # Handed again unchanged from another project of that name: the same registration, and the pages list and the
        # page's pointer both name this hand-over now.
        self.assertEqual((self.hand(draft, cwd=two), self.bundle(draft)['caller']['project']), (rid, str(two)))
        old = [rid, self.hand(self.page(two, 'below')), self.hand(self.make_page(scratch / 'b', 'B', '1'), cwd=two)]
        for each in old:
            self.edit(each, lambda record: (record.pop('folder', None), record.pop('place', None)))
        self.number(two, self.ONE)
        self.hand(self.page(two, 'next'))
        self.assertEqual(self.told(), [])

    def test_the_first_folder_of_a_registration_handed_again_elsewhere_counts(self):
        one, two, scratch = self.root('a', 'same'), self.root('b', 'same'), BoundaryTests.scratch_folder(self)
        draft = self.make_page(scratch / 'draft', 'Draft', '1')
        rid = self.hand(draft, cwd=one)
        self.assertEqual(self.hand(draft, cwd=two), rid)
        self.number(two, self.TWO)
        self.hand(self.page(two, 'next'))
        self.assertEqual(self.told(), [])
        self.number(one, self.ONE)
        self.hand(self.page(one, 'next'))
        self.assertEqual(self.told(), [(rid, self.ONE)])

    def test_another_repository_in_the_folders_place_is_never_named(self):
        for how in ('another folder', 'a link'):
            with self.subTest(how):
                parent, scratch = how.replace(' ', '-'), BoundaryTests.scratch_folder(self)
                project, other = self.root(parent, 'here'), self.root(parent, 'other')
                earlier = [self.hand(self.page(project, 'first', how)),
                           self.hand(self.make_page(scratch / 'draft', 'Draft', how), cwd=project)]
                away = project.rename(project.with_name('away'))        # kept, so its inode is not given again
                if how == 'a link':
                    project.symlink_to(other)
                else:
                    self.root(parent, 'here')
                self.number(project, self.TWO)
                before = len(self.told())
                self.hand(self.page(project, 'next'))
                self.hand(self.make_page(scratch / 'more', 'More', how), cwd=project)
                self.assertEqual(self.told()[before:], [])
                # Back in its place, with an ID of its own: the very folder it was.
                project.rename(project.with_name('gone')) if how == 'another folder' else project.unlink()
                away.rename(project)
                self.number(project, self.ONE)
                self.hand(self.page(project, 'last'))
                self.assertEqual(sorted(self.told()[before:]), sorted((rid, self.ONE) for rid in earlier))

    def test_another_artifact_root_in_the_same_project_is_never_named(self):
        project = self.root('late')
        self.hand(self.page(project, 'first'))
        (project / '.agent_reports').rename(project / 'reports-before')
        self.number(project, self.ONE)
        self.hand(self.page(project, 'next'))
        self.assertEqual(self.told(), [])

    def test_a_project_whose_artifact_root_comes_with_the_id_is_named(self):
        project, scratch = self.work / 'bare', BoundaryTests.scratch_folder(self)
        (project / '.git').mkdir(parents=True)
        rid = self.hand(self.make_page(scratch / 'draft', 'Draft', '1'), cwd=project)
        self.assertFalse((project / '.agent_reports').exists())
        self.number(project, self.ONE)
        self.hand(self.page(project, 'next'))
        self.assertEqual(self.told(), [(rid, self.ONE)])

    def test_a_folder_that_does_not_answer_ends_within_the_limit(self):
        project, other = self.root('stuck'), self.root('other')
        earlier = [self.hand(self.page(project, name)) for name in ('first', 'second')]
        self.number(project, self.ONE)
        self.number(other, self.ONE)                # two artifact roots of one repository
        identity = project / '.agent_reports' / '.runtime' / 'artifact-admission' / 'v1' / 'root-identity.json'
        identity.unlink()
        os.mkfifo(identity)                         # reading it never ends
        start = time.monotonic()
        self.assertIn('Received by the Cairn server', self.show_page(
            self.page(other, 'page'), disk='py:C.Turn.name_earlier.__defaults__ = (2.0,)', timeout=20).stdout)
        self.assertGreater(time.monotonic() - start, 2.0)
        self.assertEqual(self.told(), [])
        identity.unlink()
        self.number(project, self.ONE)
        self.hand(self.page(other, 'next'))
        self.assertEqual(sorted(self.told()), sorted((rid, self.ONE) for rid in earlier))

    def test_a_cairn_that_does_not_take_it_now_is_told_at_the_next_hand_over(self):
        project = self.root('late')
        earlier = [self.hand(self.page(project, name)) for name in ('first', 'second')]
        self.number(project, self.ONE)
        for number, (mode, limit, calls) in enumerate(self.TROUBLE):        # this page is received all the same
            with self.subTest(mode):
                self.set_modes(f'stored {mode}')
                before = len(self.told())
                self.hand(self.page(project, f'page-{number}'),
                          disk=f'py:C.Turn.name_earlier.__defaults__ = ({limit},)')
                self.assertEqual(len(self.told()) - before, calls)
                self.assertFalse([rid for rid in earlier if {'origin_told', 'origin_refused'} & set(self.note(rid))])
        self.set_modes('stored')
        before = len(self.told())
        self.hand(self.page(project, 'last'))
        self.assertEqual(sorted(self.told()[before:]), sorted((rid, self.ONE) for rid in earlier))

    def test_a_refusal_is_final_and_trouble_with_one_does_not_stop_the_others(self):
        project = self.root('late')
        earlier = {self.hand(self.page(project, name)) for name in ('first', 'second', 'third')}
        self.number(project, self.ONE)
        self.set_modes('stored rejected error stored')
        self.hand(self.page(project, 'page'))
        refused, failed, told = [rid for rid, _ in self.told()]
        self.assertEqual({refused, failed, told}, earlier)
        self.assertEqual([[key for key in self.note(rid) if key.startswith('origin_')] for rid in (refused, failed, told)],
                         [['origin_refused'], [], ['origin_told']])
        self.hand(self.page(project, 'next'))
        self.assertEqual([rid for rid, _ in self.told()[3:]], [failed])

    def test_a_folder_replaced_while_it_is_read_names_nothing(self):
        project, other, stranger = self.root('late'), self.root('other'), self.root('stranger')
        self.hand(self.page(project, 'first'))
        self.number(other, self.ONE)
        self.number(stranger, self.ONE)
        self.hand(self.page(other, 'page'), disk=f"""py:import artifact_identity
real = artifact_identity.read_root_identity
def moved(root, *args, **kw):
    if str(root).startswith({str(project)!r}) and not os.path.exists({str(project) + '-away'!r}):
        touch('moved')
        os.rename({str(project)!r}, {str(project) + '-away'!r})
        os.rename({str(stranger)!r}, {str(project)!r})
    return real(root, *args, **kw)
artifact_identity.read_root_identity = moved""")
        self.assertTrue((self.base / 'flags' / 'moved').exists())
        self.assertEqual(self.told(), [])

    def test_a_record_made_anew_of_another_folder_is_not_named_by_the_one_read(self):
        project, other = self.root('late'), self.root('other')
        rid = self.hand(self.page(project, 'first'))
        self.number(project, self.ONE)
        self.number(other, self.ONE)
        self.hand(self.page(other, 'page'), disk=f"""py:import json
read = C._number_now
def anew(folder, show):
    out = read(folder, show)
    path = {str(self.record_file(rid))!r}
    record = json.load(open(path))
    record['folder']['inode'] += 1
    json.dump(record, open(path, 'w'))
    touch('anew')
    return out
C._number_now = anew""")
        self.assertTrue((self.base / 'flags' / 'anew').exists())
        self.assertEqual(self.told(), [])


class LaterRepositoryTests(LaterRepository, CairnRegisterTests):
    """With this host's own Cairn."""

    TROUBLE = (*LaterRepository.TROUBLE, ('hang', 3.0, 1))

    def setUp(self):
        super().setUp()
        self.set_cairn()

    def test_what_cairn_did_not_receive_yet_is_named_once_received(self):
        project = self.root('late')
        self.set_modes('error')
        waiting = self.page(project, 'waiting')
        self.assertIn('Cairn registration waiting (v1)', self.show_page(waiting).stdout)
        rid = self.pointer(waiting)['registration_id']
        self.number(project, self.ONE)
        self.show_page(self.page(project, 'page'))      # Cairn takes nothing: nothing more is asked of it
        self.assertEqual(self.told(), [])
        self.set_modes('stored')
        self.hand(self.page(project, 'next'))           # received by this very command, before
        self.assertEqual(self.told(), [(rid, self.ONE)])

    def test_the_time_added_is_limited_and_the_rest_goes_later(self):
        project = self.root('late')
        earlier = {self.hand(self.page(project, name)) for name in ('first', 'second')}
        self.number(project, self.ONE)
        self.set_modes('stored slow')                   # each answer takes 1.5 seconds
        self.hand(self.page(project, 'page'), disk='py:C.Turn.name_earlier.__defaults__ = (2.5,)')
        self.assertEqual(len(self.told()), 1)
        self.set_modes('stored')
        self.hand(self.page(project, 'next'))
        self.assertEqual({rid for rid, _ in self.told()}, earlier)
        self.assertEqual(len(self.told()), 2)

    def test_one_another_command_holds_is_left_and_no_note_on_a_record_is_lost(self):
        self.set_show(laptop={'ssh_host': 'laptop', 'dir': '~/agent_delivery'})
        self.set_cairn(laptop_copy='keep')
        project = self.root('late')
        (self.bin / 'ssh').write_text('#!/bin/sh\nexit 255\n')
        rid = self.hand(self.page(project, 'first'))
        self.number(project, self.ONE)
        lock = self.record_file(rid).parent / f'.{rid}.lock'
        with open(lock, 'w') as handle:
            C.fcntl.flock(handle, C.fcntl.LOCK_EX)
            self.hand(self.page(project, 'second'))
        self.assertEqual(self.told(), [])
        (self.bin / 'ssh').write_text(FAKE_SSH)
        self.hand(self.page(project, 'third'))          # the laptop gets the first one now, and Cairn hears both
        self.assertEqual(self.told(), [(rid, self.ONE)])
        self.assertTrue({'arrival_told', 'origin_told'} <= set(self.note(rid)))

    def test_an_id_on_every_request_reads_no_folder(self):
        reads = "py:C._number_now = lambda *a: touch('read')\nC.Turn._name = lambda *a: touch('named')"
        for name in ('first', 'second'):
            self.hand(self.make_page(self.reports / 'research' / name, name, name), disk=reads)
        self.assertEqual((self.told(), list((self.base / 'flags').iterdir())), ([], []))


class LaterRepositoryOverSshTests(LaterRepository, ServerSide):
    """With another server's Cairn: the same words, through one ssh call each."""

    def cairn_calls(self) -> list[dict]:
        return self.calls_there()

    def tearDown(self):
        self.assertEqual(self.left_there(), [])

    def test_an_answer_that_never_came_back_is_a_duplicate_the_next_time(self):
        project = self.root('late')
        rid = self.hand(self.page(project, 'first'))
        self.number(project, self.ONE)
        self.hand(self.page(project, 'page'), disk=(
            "py:was = C.Turn.name_earlier\n"
            "def cut(*args):\n"
            "    open(os.path.join(os.environ['SERVERS'], 'way'), 'w').write('cut')\n"
            "    was(*args)\n"
            "C.Turn.name_earlier = cut"))
        self.assertEqual((self.told(), 'origin_told' in self.note(rid)), ([(rid, self.ONE)], False))
        self.way('open')
        self.hand(self.page(project, 'next'))
        self.assertEqual((self.told(), 'origin_told' in self.note(rid)), ([(rid, self.ONE)] * 2, True))

    def test_a_server_from_before_this_command_keeps_it_waiting(self):
        project = self.root('late')
        earlier = {self.hand(self.page(project, name)) for name in ('first', 'second')}
        self.number(project, self.ONE)
        (self.there / 'hearting-is').write_text('before-origin')
        before = len(self.ssh_calls())
        self.hand(self.page(project, 'page'))
        self.assertEqual((len(self.ssh_calls()) - before, self.told()), (2, []))       # the page, then one question
        (self.there / 'hearting-is').unlink()
        self.hand(self.page(project, 'next'))
        self.assertEqual({rid for rid, _ in self.told()}, earlier)

    def test_an_id_read_below_a_blocked_folder_never_goes(self):
        project, other = self.root('company', 'late'), self.root('late')
        scratch = BoundaryTests.scratch_folder(self)
        earlier = [self.hand(self.page(project, 'first')),
                   self.hand(self.make_page(scratch / 'draft', 'Draft', '1'), cwd=project)]
        for root in (project, other):               # two artifact roots of one repository, one of them blocked now
            self.number(root, self.ONE)
        self.set_server(blocked_folders=[str(project)])
        self.assertIn('Not registered on Cairn', self.show_page(self.page(project, 'second')).stdout)
        self.hand(self.page(other, 'page'))
        self.assertEqual(self.told(), [])
        self.set_server(blocked_folders=[str(self.work / 'elsewhere')])
        self.hand(self.page(other, 'next'))
        self.assertEqual(sorted(self.told()), sorted((rid, self.ONE) for rid in earlier))


class RequestFieldTests(CairnRegisterTests):
    """What was done and where the page is from: beside the request's words, in no ID."""

    def request(self, page=None) -> dict:
        return json.loads(self.rec(page)['request'])

    def test_the_origin_carries_known_ids_only(self):
        self.set_cairn()
        ids = {'repository_id': self.repo_id, 'root_id': self.root_id}
        campaigns = self.reports / 'campaigns'
        by_hand = campaigns / '2026-12-01_by-hand'
        registered = campaigns / '2026-12-02_2026-12-01-with-meta'
        registered.mkdir()
        (registered / 'meta.json').write_text(json.dumps({'campaign_id': 'camp_' + 'e' * 32, 'campaign': {'title': 'M'}}))
        cases = ((self.page_dir, {**ids, 'campaign_id': self.campaign_id, 'cycle_id': 'cyc_' + 'd' * 32,
                                  'campaign_short': 'patent', 'item': 'spec'}),
                 (by_hand / 'show', {**ids, 'campaign_key': '2026-12-01-by-hand', 'campaign_short': 'by-hand'}),
                 (registered / 'show', {**ids, 'campaign_id': 'camp_' + 'e' * 32,
                                        'campaign_short': 'with-meta'}),
                 (self.reports / 'research' / 'note', ids), (self.work / 'outside' / 'note', None))
        for folder, origin in cases:
            with self.subTest(folder.name):
                self.show_page(self.make_page(folder, 'Page', 'x'))
                self.assertEqual(self.request(folder).get('origin'), origin)
                self.assertNotIn(str(self.work), self.rec(folder)['request'])

    def test_what_was_done_is_filled_in_order_and_never_from_the_reason(self):
        self.set_cairn()
        meta = self.reports / 'campaigns' / '2026-12-16_2026-12-16-patent' / 'meta.json'
        entry = self.page_dir / 'index.html'
        self.show_page(None, '--reason', 'look at claim 2')
        self.assertNotIn('summary', self.request()['revision'])
        self.assertNotIn('summary', json.dumps(self.bundle()['asked']))
        meta.write_text(json.dumps({'campaign': {'title': 'T'}, 'cycles': {'cyc_' + 'd' * 32: {'title': '명세서 초안'}}}))
        entry.write_text(entry.read_text() + '<p>2')
        self.show_page()
        self.assertEqual(self.request()['revision']['summary'], '명세서 초안')
        entry.write_text(entry.read_text().replace('<title>', '<meta name="description" content="청구항 셋을 고침"><title>'))
        self.show_page()
        self.assertEqual(self.request()['revision']['summary'], '청구항 셋을 고침')
        entry.write_text(entry.read_text() + '<p>4')
        self.show_page(None, '--summary', '  도면을 \n 다시 그림 ')
        self.assertEqual(self.request()['revision']['summary'], '도면을 다시 그림')
        self.assertEqual(self.bundle()['about']['summary'], '도면을 다시 그림')      # kept beside the page's record
        # The same version again: the first request stands, and another summary given now is said not to be in it.
        out = self.show_page(None, '--summary', '다른 말').stdout
        self.assertIn('not taken in (what was done): the request first sent stands', out)
        self.assertNotIn('what was done', self.show_page().stdout)

    def test_a_long_summary_stays_within_cairns_limit(self):
        self.assertEqual(C.summary_text('가' * 5000), '가' * 4000)
        self.assertEqual(C.summary_text('🙂' * 3000), '🙂' * 2000)       # Cairn counts UTF-16 units
        self.assertIsNone(C.summary_text(' \n '))

    def test_a_request_made_before_these_fields_keeps_its_ids_and_is_a_duplicate(self):
        """The words of the release before this one, handed over again by this one."""
        self.set_cairn()
        before = ("make = C.build_request\n"
                  "def as_before(setting, *, origin, handed, revision, **rest):\n"
                  "    revision.pop('summary', None)\n"
                  "    request = make(setting, origin={}, handed={}, revision=revision, **rest)\n"
                  "    del request['handed']\n"
                  "    return request\n"
                  "C.build_request = as_before")
        self.show_page(None, '--summary', 'x', disk='py:' + before)
        old = self.rec()
        request = json.loads(old['request'])
        self.assertEqual([key for key in ('origin', 'handed') if key in request] + [request['revision'].get('summary')], [None])
        # Its answer lost: sent again word for word.
        self.record_file(old['registration_id']).write_text(json.dumps(
            {**{k: v for k, v in old.items() if k not in ('sequence', 'status', 'accepted_at')}, 'state': 'pending'}))
        self.show_page(None, '--summary', 'x')
        now = self.rec()
        self.assertEqual((now['state'], now['status'], now['sequence']), ('accepted', 'duplicate', old['sequence']))
        self.assertEqual(now['request'], old['request'])
        # Received: nothing is called, under the same IDs.
        calls = len(self.calls())
        self.assertIn('Already received by the Cairn server', self.show_page().stdout)
        self.assertEqual((len(self.calls()), self.pointer()['registration_id']), (calls, old['registration_id']))
        # Made anew on an empty state with every new field, the page has the same IDs.
        shutil.rmtree(self.show_state() / 'cairn')
        self.server_root = self.base / 'another-server'
        self.server_root.mkdir()
        self.set_cairn()
        self.show_page(None, '--summary', 'y')
        fresh = self.request()
        self.assertEqual((fresh['revision']['summary'], sorted(fresh['handed'])), ('y', ['at']))
        for part, key in ((request, 'registration_id'), (request['attention'], 'id'), (request['artifact'], 'id'),
                          (request['revision'], 'id'), (request['project'], 'id'), (request['work'], 'id')):
            name = next((n for n in ('attention', 'artifact', 'revision', 'project', 'work') if request[n] is part), None)
            self.assertEqual((fresh[name] if name else fresh)[key], part[key], name)

    def test_a_past_hand_over_is_told_with_the_same_function(self):
        bundle = {'updated': 1798073153.5, 'laptop': {'state': 'arrived', 'version_id': 'ab' * 8, 't': 1798073160}}
        at = '2026-12-24T00:45:53.500Z'
        self.assertEqual(C.handed_over(bundle, 3, earlier=True, source_changed=False), {
            'at': at, 'earlier': True, 'source_changed': False, 'not_sent_files': 3,
            'laptop': {'state': 'arrived', 'version_id': 'ab' * 8, 'at': '2026-12-24T00:46:00.000Z'}})
        # An older record holds no hash, and whether the source changed may not be known: left out.
        self.assertEqual(C.handed_over({**bundle, 'laptop': {'state': 'mismatch', 't': 1798073160}}, earlier=True), {
            'at': at, 'earlier': True, 'laptop': {'state': 'missing', 'at': '2026-12-24T00:46:00.000Z'}})
        self.assertEqual(C.handed_over({'updated': bundle['updated']}), {'at': at})
        # Through the one way a hand-over is registered.
        self.set_cairn()
        past = ("real = C.Turn.hand_over\n"
                "C.Turn.hand_over = lambda *a, **k: real(*a, **k, earlier=True, source_changed=True)")
        self.show_page(disk='py:' + past)
        handed = self.request()['handed']
        self.assertEqual((handed['earlier'], handed['source_changed']), (True, True))


class PastRecords(CairnRegisterTests):
    """Hand-over records as earlier releases left them, for `hearting show --earlier`."""

    CYCLE = 'cyc_' + 'd' * 32

    def setUp(self):
        super().setUp()
        self.past: dict[str, dict] = {}
        self.day = 1797195298.5         # 2026-12-13T20:54:58.5Z; each older record a little later than the one before
        self.scratch = BoundaryTests.scratch_folder(self).resolve()

    def hand(self, folder: Path, name: str, *, page=False, laptop='arrived', hashed=True, about=None, **more) -> dict:
        """The record of a page handed over as `folder` stands now (`about`: absent in the oldest ones)."""
        folder = folder.resolve()
        files = D.check_bundle(folder, 'index.html', from_page=page)[2]
        self.day += 3600
        token = hashlib.sha256(name.encode()).hexdigest()[:16]
        copy = {'state': laptop, 't': self.day + 5, **({'reason': 'unreachable'} if laptop == 'missing' else {}),
                **({'version_id': D.content_manifest(folder, files)['version_id']} if hashed else {})}
        self.past[token] = {
            'created': self.day, 'id': D._bundle_id(token), 'name': name, 'source': str(folder), 'entry': 'index.html',
            'page': 'index.html' if page else None, 'updated': self.day, 'files': len(files),
            'bytes': sum(files.values()), **({'laptop': copy} if laptop else {}),
            **({'only': sorted(files)} if page else {}), **({'about': about} if about else {}), **more}
        D._save_registry(self.show_state(), self.past)
        return {'token': token, **self.past[token]}

    def page(self, name: str, body='x', head='') -> Path:
        folder = self.make_page(self.reports / 'research' / name, name, body)
        entry = folder / 'index.html'
        entry.write_text(entry.read_text(encoding='utf-8').replace('<title>', head + '<title>'), encoding='utf-8')
        return folder

    def every_kind(self) -> dict[str, dict]:
        """One of each: as handed, without a hash, changed (seen by hash, or by size only), gone, in a temporary folder."""
        meta = self.reports / 'campaigns' / '2026-12-16_2026-12-16-patent' / 'meta.json'
        meta.write_text(json.dumps({'campaign': {'title': '실용신안 등록 준비'}, 'cycles': {self.CYCLE: {'title': '명세서 초안'}}}))
        rows = {'cycle': self.hand(self.page_dir, 'cycle', asked={'ask': 'select', 'reason': 'pick one', 'kind': 'design'},
                                   order=int((self.day + 3600) * 1e6), about={'title': 'old title', 'project': 'proj'}),
                'unhashed': self.hand(self.page('unhashed', head='<meta name="description" content="세 안을 견줌">'),
                                      'unhashed', hashed=False, laptop='missing'),
                'edited': self.hand(self.page('edited', 'first'), 'edited', page=True),
                'resized': self.hand(self.page('resized'), 'resized', hashed=False),
                'uncopied': self.hand(self.page('uncopied'), 'uncopied', laptop=None),
                'gone': self.hand(self.page('gone'), 'gone')}
        temporary = {'title': 'T', 'project': 'tmp'}        # what was recorded then for a page in a temporary folder
        rows['scratch'] = self.hand(self.make_page(self.scratch / 'live', 'Scratch', 'x'), 'scratch', about=temporary)
        rows['scratch-gone'] = self.hand(self.make_page(self.scratch / 'lost', 'Lost', 'x'), 'scratch-gone', about=temporary)
        for name, body in (('edited', 'other'), ('resized', 'much longer than before')):       # `edited`: the same size
            self.make_page(self.reports / 'research' / name, name, body)
        shutil.rmtree(self.reports / 'research' / 'gone')
        shutil.rmtree(self.scratch / 'lost')
        return rows

    # -- the command --------------------------------------------------------
    def earlier(self, *args, **kw) -> dict:
        done = self.run_show('--earlier', '--json', *args, **kw)
        self.assertIn(done.returncode, (0, 1), done.stdout + done.stderr)
        return {**json.loads(done.stdout), 'rc': done.returncode}

    @staticmethod
    def verdicts(out: dict) -> dict[str, str]:
        return {row['name']: row['verdict'] + (':' + row['reason'] if 'reason' in row else '') for row in out['pages']}

    def sent(self) -> dict[str, dict]:
        """Each request Cairn's command got, by the page's title."""
        return {request['artifact']['title']: request for request in (json.loads(c['request']) for c in self.calls())}

    def everything(self) -> dict:
        """Every file and folder of the state, setting and server root, with its times."""
        return {str(p): (p.lstat().st_mtime_ns, p.lstat().st_ctime_ns, p.lstat().st_size)
                for top in (self.state, self.config, self.server_root) if top.exists() for p in (top, *top.rglob('*'))}


class PastHandOverTests(PastRecords):
    """What was handed over before the setting was there, registered afterwards."""

    JUDGED = {'cycle': 'send', 'unhashed': 'send-unhashed', 'edited': 'send-changed', 'resized': 'send-changed',
              'uncopied': 'send-unhashed', 'gone': 'not-sent:source-gone', 'scratch': 'send',
              'scratch-gone': 'not-sent:source-gone'}

    # -- 1. what each comes to, and the request ------------------------------
    def test_each_kind_is_judged_and_its_request_follows_the_contract(self):
        rows = self.every_kind()
        self.set_cairn(laptop_copy='keep')     # no laptop set up: what one missed is sent in `LateArrivalTests`
        kept = (self.show_state() / 'bundles.json').read_bytes()
        out = self.earlier()
        self.assertEqual((self.verdicts(out), out['rc']), (self.JUDGED, 0))
        self.assertEqual(out['counts'], {'send': 2, 'send-unhashed': 2, 'send-changed': 2, 'source-gone': 2})
        sent = self.sent()
        self.assertEqual(sorted(sent), sorted(['실용신안 명세서 v1', 'unhashed', 'edited', 'resized', 'uncopied', 'Scratch']))
        self.assertEqual([row['name'] for row in out['pages']], list(rows))             # oldest first, one after another
        self.assertEqual([json.loads(c['request'])['handed']['at'] for c in self.calls()],
                         [C._utc(int(rows[n]['updated'] * 1000)) for n in rows if 'gone' not in n])

        def laptop(name, state='arrived'):
            return {'state': state, **({'version_id': rows[name]['laptop']['version_id']}
                                       if 'version_id' in rows[name]['laptop'] else {}),
                    'at': C._utc(int(rows[name]['laptop']['t'] * 1000))}

        # The folder the cycle's page was handed as holds one file more than it reaches: the two hashes differ, and the
        # source is still as it was, since the handed folder is compared with the handed folder.
        request = sent['실용신안 명세서 v1']
        self.assertNotEqual(request['revision']['id'], request['handed']['laptop']['version_id'])
        self.assertEqual({k: v for k, v in request['handed'].items() if k != 'at'}, {
            'earlier': True, 'source_changed': False, 'not_sent_files': 1, 'laptop': laptop('cycle')})
        self.assertEqual(request['origin'], {'repository_id': self.repo_id, 'root_id': self.root_id,
                                             'campaign_id': self.campaign_id, 'cycle_id': self.CYCLE,
                                             'campaign_short': 'patent', 'item': 'spec'})
        self.assertEqual((request['revision']['summary'], request['attention']['kind'], request['attention']['reason'],
                          request['attention']['stated'], request['artifact']['kind']),
                         ('명세서 초안', 'select', 'pick one', True, 'design'))
        # No hash was kept: neither the laptop's nor whether it changed is said.
        self.assertEqual({k: v for k, v in sent['unhashed']['handed'].items() if k != 'at'}, {
            'earlier': True, 'not_sent_files': 1, 'laptop': laptop('unhashed', 'missing')})
        self.assertEqual(sent['unhashed']['revision']['summary'], '세 안을 견줌')
        # The oldest records name no project: the folder they lie in does, as for a page handed over today.
        self.assertEqual(sent['unhashed']['project'], {'id': self.repo_id, 'title': 'proj'})
        self.assertEqual({k: v for k, v in sent['uncopied']['handed'].items() if k != 'at'}, {'earlier': True, 'not_sent_files': 1})
        for name in ('edited', 'resized'):
            self.assertIs(sent[name]['handed']['source_changed'], True)
            self.assertEqual(sent[name]['handed']['laptop'], laptop(name))
            self.assertNotIn('summary', sent[name]['revision'])         # nothing said, nothing made up
        # What was sent is the source as it is now.
        self.assertEqual(self.calls()[2]['files']['index.html'],
                         hashlib.sha256((self.reports / 'research' / 'edited' / 'index.html').read_bytes()).hexdigest())
        # A page in a temporary folder whose project was not recorded: outside any project, nothing guessed.
        self.assertEqual(sent['Scratch']['project']['title'], 'Outside any project')
        self.assertNotIn('origin', sent['Scratch'])
        self.assertIsNone(next(r for r in out['pages'] if r['name'] == 'scratch')['project'])
        # Copied nothing, rewrote no list, left the hand-over records as they were.
        self.assertEqual((self.ssh_calls(), list(self.laptop_home.iterdir())), ([], []))
        self.assertEqual((self.show_state() / 'bundles.json').read_bytes(), kept)
        self.assertFalse((self.show_state() / 'server.json').exists())

    def test_a_folder_that_only_grew_is_the_version_the_laptop_has(self):
        page = self.page('grown')
        (page / 'journal.jsonl').unlink()
        bundle = self.hand(page, 'grown')
        (page / 'later-note.md').write_text('added after')
        self.set_cairn()
        self.assertEqual(self.verdicts(self.earlier()), {'grown': 'send'})
        handed = self.sent()['grown']['handed']
        self.assertEqual((handed['source_changed'], handed['laptop']['version_id'], handed['not_sent_files']),
                         (False, bundle['laptop']['version_id'], 1))

    def test_what_is_too_large_or_has_no_entry_page_is_not_sent_and_says_why(self):
        self.hand(self.page('many'), 'many')
        self.hand(self.page('page-in-a-large-folder'), 'page-in-a-large-folder', page=True)
        self.hand(self.page('heavy'), 'heavy', page=True)
        self.hand(self.page('no-entry'), 'no-entry')
        (self.reports / 'research' / 'no-entry' / 'index.html').unlink()
        with (self.reports / 'research' / 'heavy' / 'figures' / 'bg.png').open('ab') as figure:
            figure.write(b'0' * 5000)
        self.set_cairn()
        limits = 'py:D.MAX_FILES = 4; C.MAX_BYTES = 4000'
        out = self.earlier(disk=limits)
        self.assertEqual(self.verdicts(out), {'many': 'not-sent:too-large', 'page-in-a-large-folder': 'send',
                                              'heavy': 'not-sent:too-large', 'no-entry': 'not-sent:source-gone'})
        self.assertEqual(list(self.sent()), ['page-in-a-large-folder'])
        done = self.run_show('--earlier', '--dry-run', disk=limits)
        self.assertRegex(done.stdout, r'many \[\w{8}\] · proj — not sent: too large')
        self.assertRegex(done.stdout, r'no-entry \[\w{8}\] · proj — not sent: the source is gone')

    def test_one_page_that_cannot_be_worked_out_never_stops_the_others(self):
        self.hand(self.page('odd'), 'odd')
        self.hand(self.page('fine'), 'fine')
        self.set_cairn()
        fault = ("real = D.content_manifest\n"
                 "def broken(root, files):\n"
                 "    if str(root).endswith('odd'): raise ValueError('odd')\n"
                 "    return real(root, files)\n"
                 "D.content_manifest = broken")
        out = self.earlier(disk='py:' + fault)
        self.assertEqual((self.verdicts(out), out['rc']), ({'odd': 'not-sent:unreadable-source', 'fine': 'send'}, 0))
        self.assertEqual(list(self.sent()), ['fine'])

    # -- 2. again, after a stop, and while Cairn is busy ----------------------
    def test_a_second_run_sends_nothing_also_when_a_source_changed_since(self):
        rows = self.every_kind()
        self.set_cairn()
        self.earlier()
        calls = len(self.calls())
        want = {name: 'registered' if 'gone' not in name else 'not-sent:source-gone' for name in rows}
        self.make_page(self.reports / 'research' / 'unhashed', 'unhashed', 'written over after it was registered')
        for args in ((), ('--dry-run',)):
            out = self.earlier(*args)
            self.assertEqual((self.verdicts(out), len(self.calls())), (want, calls))
        self.assertIn('Received by the Cairn server — edited · v1', self.run_show('--status', 'edited').stdout)
        # The pages' own notes are not needed for it while the source is as it was.
        shutil.rmtree(self.show_state() / 'cairn' / 'pages')
        self.make_page(self.reports / 'research' / 'unhashed', 'unhashed', 'x')
        page = self.reports / 'research' / 'unhashed' / 'index.html'
        page.write_text(page.read_text().replace('<title>', '<meta name="description" content="세 안을 견줌"><title>'))
        self.assertEqual((self.verdicts(self.earlier()), len(self.calls())), (want, calls))
        # Handing one over again calls nothing.
        self.assertIn('Already received by the Cairn server — edited · v1',
                      self.show_page(self.reports / 'research' / 'edited').stdout)
        self.assertEqual(len(self.calls()), calls)

    def test_after_busy_the_same_request_goes_word_for_word(self):
        self.hand(self.page('one'), 'one')
        self.hand(self.page('two'), 'two')
        self.set_cairn()
        self.set_modes('busy busy busy stored')
        out = self.earlier()
        self.assertEqual((out['rc'], [row['result']['state'] for row in out['pages']]), (1, ['pending', 'accepted']))
        first = [c['request'] for c in self.calls()]
        self.assertEqual((len(first), len(set(first[:3]))), (4, 1))     # the first tried three times, then the next once
        self.make_page(self.reports / 'research' / 'one', 'one', 'changed while its request waited')
        self.assertEqual(self.verdicts(self.earlier('--dry-run')), {'one': 'waiting', 'two': 'registered'})
        out = self.earlier()
        self.assertEqual((out['rc'], self.verdicts(out)), (0, {'one': 'waiting', 'two': 'registered'}))
        self.assertEqual([c['request'] for c in self.calls()][4:], first[:1])
        self.assertEqual(self.verdicts(self.earlier()), {'one': 'registered', 'two': 'registered'})
        self.assertEqual(len(self.calls()), 5)

    def test_a_run_stopped_in_the_middle_goes_on_with_what_is_left(self):
        for name in ('one', 'two', 'three'):
            self.hand(self.page(name), name)
        self.set_cairn()
        # Killed right after Cairn stored the second, before its answer was recorded.
        stop = ("real, seen = C.call, []\n"
                "def call(*args):\n"
                "    answer = real(*args)\n"
                "    seen.append(1)\n"
                "    if len(seen) == 2: os._exit(9)\n"
                "    return answer\n"
                "C.call = call")
        self.assertEqual(self.run_show('--earlier', disk='py:' + stop).returncode, 9)
        self.assertEqual(self.verdicts(self.earlier('--dry-run')), {'one': 'registered', 'two': 'waiting', 'three': 'send'})
        out = self.earlier()
        self.assertEqual([row.get('result', {}).get('status') for row in out['pages']], [None, 'duplicate', 'stored'])
        titles = [json.loads(c['request'])['artifact']['title'] for c in self.calls()]
        self.assertEqual(titles, ['one', 'two', 'two', 'three'])
        self.assertEqual(self.calls()[1]['request'], self.calls()[2]['request'])

    def test_a_page_handed_over_as_a_file_and_as_its_folder_is_one_registration_of_the_later(self):
        page = self.page('both', 'first')
        self.hand(page, 'both-page', page=True)
        self.make_page(page, 'both', 'second')
        later = self.hand(page, 'both-folder')
        self.set_cairn()
        self.assertEqual(self.verdicts(self.earlier('--dry-run')), {'both-page': 'same', 'both-folder': 'send'})
        out = self.earlier()
        self.assertEqual(out['counts'], {'send': 1, 'same': 1})
        [call] = self.calls()
        handed = json.loads(call['request'])['handed']
        self.assertEqual((handed['at'], handed['source_changed']), (C._utc(int(later['updated'] * 1000)), False))
        self.make_page(page, 'both', 'third')
        self.assertEqual(self.verdicts(self.earlier()), {'both-page': 'same', 'both-folder': 'registered'})
        self.assertEqual(len(self.calls()), 1)

    def test_a_page_registered_when_it_was_handed_over_is_left_alone(self):
        self.set_cairn()
        self.show_page()
        self.make_page(self.page_dir, '실용신안 명세서 v1', 'changed since')
        self.assertEqual(list(self.verdicts(self.earlier()).values()), ['registered'])
        self.assertEqual(len(self.calls()), 1)
        # Handed over again while the setting was away: that hand-over was not registered, and is now.
        (self.config / 'hearting' / 'cairn-register.json').unlink()
        self.show_page()
        self.set_cairn()
        self.assertEqual(list(self.verdicts(self.earlier()).values()), ['send-unhashed'])
        request = json.loads(self.rec()['request'])
        self.assertEqual((request['revision']['label'], request['handed']['earlier']), ('v2', True))

    def test_a_page_another_command_is_handing_over_now_is_left_to_it(self):
        self.hand(self.page('now'), 'now')
        self.past[next(iter(self.past))].update(updated=time.time(), laptop={'state': 'missing', 'reason': 'pending', 't': time.time()})
        D._save_registry(self.show_state(), self.past)
        self.set_cairn()
        self.assertEqual((self.verdicts(self.earlier()), self.calls()), ({'now': 'not-sent:being-handed'}, []))

    def handed_meanwhile(self, *, as_folder=False, copying=True) -> dict[str, str]:
        """The verdicts of a run during whose first call the second listed page is rewritten and handed over as usual.

        That hand-over is still copying to the laptop when the run goes on (`copying`), or done. Whatever the run
        makes of the page, Cairn must hold the new words once, as that hand-over says them.
        """
        self.set_cairn(laptop_copy='keep')
        self.set_show(laptop={'ssh_host': 'laptop', 'dir': '~/agent_delivery'})
        flags, page = self.base / 'flags', self.page('second')
        flags.mkdir()
        self.hand(self.page('first'), 'first')
        listed = self.hand(page, 'second', page=True)

        def start(*args, code):
            command = self.start_show(*args, disk='py:' + code)
            self.addCleanup(command.communicate)
            self.addCleanup(command.kill)
            return command

        def until(name):
            deadline = time.monotonic() + 30
            while not (flags / name).exists():
                self.assertLess(time.monotonic(), deadline, name)
                time.sleep(0.02)

        run = start('--earlier', '--json', code="real = C.call\n"
                    "def call(*args):\n    touch('sending'); wait_for('go')\n    return real(*args)\nC.call = call")
        until('sending')
        self.make_page(page, 'second, rewritten', 'new words')
        usual = start(str(page if as_folder else page / 'index.html'), code="real = D.copy_to_laptop\n"
                      "def copy(*args, **kw):\n    touch('copying'); wait_for('release')\n    return real(*args, **kw)\n"
                      "D.copy_to_laptop = copy")
        until('copying')
        if not copying:
            (flags / 'release').touch()
            said = usual.communicate(timeout=60)[0]
        (flags / 'go').touch()
        out, trouble = run.communicate(timeout=60)
        self.assertEqual(run.returncode, 0, out + trouble)
        if copying:
            (flags / 'release').touch()
            said = usual.communicate(timeout=60)[0]
        self.assertIn('  Received by the Cairn server — second, rewritten · v1', said)
        self.assertEqual(sorted(self.sent()), ['first', 'second, rewritten'])
        request, bundle = self.sent()['second, rewritten'], max(self.bundles().values(), key=lambda b: b['updated'])
        self.assertGreater(bundle['updated'], listed['updated'])
        self.assertEqual((request['handed']['at'], request['handed'].get('earlier'), len(self.calls())),
                         (C._utc(int(bundle['updated'] * 1000)), None, 2))
        return self.verdicts(json.loads(out))

    def test_a_page_handed_over_while_others_are_sent_is_left_to_that_command(self):
        self.assertEqual(self.handed_meanwhile(), {'first': 'send', 'second': 'not-sent:being-handed'})

    def test_a_page_handed_over_as_its_folder_while_others_are_sent_is_left_to_that_command(self):
        self.assertEqual(self.handed_meanwhile(as_folder=True), {'first': 'send', 'second': 'same'})

    def test_a_page_handed_over_and_registered_while_others_are_sent_does_not_go_again(self):
        self.assertEqual(self.handed_meanwhile(copying=False), {'first': 'send', 'second': 'registered'})

    def test_a_page_rewritten_while_others_are_sent_says_its_source_changed(self):
        self.set_cairn()
        self.hand(self.page('first'), 'first')
        self.hand(self.page('second'), 'second')
        entry = self.reports / 'research' / 'second' / 'index.html'
        rewrite = ("real = C.call\n"
                   "def call(*args):\n"
                   f"    open({str(entry)!r}, 'a').write('<p>more')\n"
                   "    C.call = real\n"
                   "    return real(*args)\n"
                   "C.call = call")
        self.assertEqual(self.verdicts(self.earlier(disk='py:' + rewrite)), {'first': 'send', 'second': 'send-changed'})
        self.assertIs(self.sent()['second']['handed']['source_changed'], True)

    def test_a_refused_one_says_cairns_words_and_goes_again_at_the_next_run(self):
        self.hand(self.page('one'), 'one')
        self.set_cairn()
        self.set_modes('rejected-detail stored')
        done = self.run_show('--earlier')
        self.assertEqual(done.returncode, 1)
        self.assertIn('refused: 열람에 필요한 파일 ‘figures/x.png’을 추가하거나 참조 경로를 고쳐 주세요.', done.stdout)
        self.assertEqual(self.earlier()['pages'][0]['result']['state'], 'accepted')

    def test_one_page_can_be_named(self):
        self.hand(self.page('one'), 'one')
        two = self.hand(self.page('two'), 'two')
        self.set_cairn()
        for ref in ('two', two['id'], two['source']):
            self.assertEqual(self.verdicts(self.earlier('--dry-run', ref)), {'two': 'send'})
        self.earlier('two')
        self.assertEqual(list(self.sent()), ['two'])
        self.assertEqual(self.run_show('--earlier', 'nothing-like-it').returncode, 2)

    # -- 3. and 5. the dry run and a host where it is off ----------------------
    def test_a_dry_run_writes_nothing_with_or_without_the_setting(self):
        self.every_kind()
        self.config.mkdir()
        for setting in (None, {}, {'server_root': str(self.server_root / 'other')}):
            if setting is not None:
                self.set_cairn(**setting)
            before = self.everything()
            time.sleep(0.02)
            out = self.earlier('--dry-run')
            text = self.run_show('--earlier', '--dry-run')
            self.assertEqual(self.everything(), before)
            self.assertEqual((self.verdicts(out), out['dry_run'], out['rc'], text.returncode), (self.JUDGED, True, 0, 0))
            self.assertEqual('Registration is off on this host' in text.stdout, setting is None)
        self.assertEqual((self.calls(), self.ssh_calls()), ([], []))
        # Nor with records there, one of them broken and only to be read back from its waiting copy.
        self.set_cairn()
        self.set_modes('stored error')
        self.earlier()
        self.set_modes('stored')
        waiting = self.pending()[0]
        self.record_file(waiting).write_text('{')
        before = self.everything()
        out = self.earlier('--dry-run')
        self.assertEqual((self.everything(), list(self.verdicts(out).values()).count('waiting')), (before, 5))

    def test_the_table_says_each_page_the_totals_and_the_projects(self):
        self.every_kind()
        done = self.run_show('--earlier', '--dry-run', extra={'FLEET_NOW_LANG': 'ko', 'TZ': 'Asia/Seoul'})
        self.assertEqual((done.returncode, done.stderr), (0, ''))
        lines, person = self.blocks(done.stdout)
        self.assertEqual(lines[1], '지난 전달 8건 — 예행: 아무것도 보내거나 쓰지 않음')
        self.assertRegex(lines[2], r'^이 서버는 등록이 꺼져 있음')
        self.assertEqual(person, ['  ' + lines[1], '  ' + lines[2], '  ' + next(x for x in lines if x.startswith('합계'))])
        rows = {re.sub(r' \[\w{8}\]', '', line.strip()) for line in lines[3:]}
        for row in ('2026-12-14 06:54 cycle · proj — 보냄', '2026-12-14 07:54 unhashed · proj — 보냄(지문 없음)',
                    '2026-12-14 08:54 edited · proj — 보냄(원본이 바뀜)',
                    '2026-12-14 09:54 resized · proj — 보냄(원본이 바뀜) · 지문 없음',
                    '2026-12-14 11:54 gone · proj — 보내지 않음: 원본 없음',
                    '2026-12-14 12:54 scratch · 프로젝트 밖 자료 · 임시 폴더 — 보냄',
                    '합계: 보냄 2 · 보냄(지문 없음) 2 · 보냄(원본이 바뀜) 2 · 보내지 않음: 원본 없음 2',
                    'proj 6건: 보냄 1 · 보냄(지문 없음) 2 · 보냄(원본이 바뀜) 2 · 보내지 않음: 원본 없음 1',
                    '프로젝트 밖 자료 2건: 보냄 1 · 보내지 않음: 원본 없음 1'):
            self.assertIn(row, rows)
        self.assertNotIn(str(self.scratch), done.stdout)

    def test_a_sending_run_says_what_came_of_each(self):
        self.every_kind()
        self.set_cairn()
        done = self.run_show('--earlier')
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertTrue(done.stdout.startswith('Not for the person (for the agent):\n8 earlier hand-overs\n'))
        person = self.blocks(done.stdout)[1]
        self.assertEqual(sum(x.endswith(' in Cairn artifacts') for x in person), 6, person)
        self.assertTrue(person[-1].startswith('  Total: '), person)
        self.assertRegex(done.stdout, r'cycle \[\w{8}\] · proj — sent: v1, received \(sequence 1\)')
        self.assertRegex(done.stdout, r'resized \[\w{8}\] · proj — sent \(the source changed\) · no hash: v1, received \(sequence 4\)')
        self.assertNotIn('dry run', done.stdout)

    def test_without_the_setting_nothing_goes_and_one_line_says_why(self):
        self.every_kind()
        before = self.everything()
        done = self.run_show('--earlier')
        self.assertEqual((done.returncode, done.stdout, len(done.stderr.splitlines())), (2, '', 1))
        self.assertIn('registration is off on this host', done.stderr.lower())
        self.assertEqual((self.everything(), self.calls()), (before, []))
        # A setting that cannot be used says what is wrong with it, and sends nothing either.
        self.set_cairn('{')
        done = self.run_show('--earlier')
        self.assertEqual((done.returncode, len(done.stderr.splitlines()), self.calls()), (2, 1, []))
        self.assertIn('Cairn setting error — not valid JSON', done.stderr)
        self.assertIn('Cairn setting error — not valid JSON', self.run_show('--earlier', '--dry-run').stdout)
        self.assertEqual(self.run_show('--dry-run').returncode, 2)      # it goes with `--earlier` only

    def test_no_hand_over_yet(self):
        done = self.run_show('--earlier', '--dry-run')
        self.assertEqual((done.returncode, self.state.exists()), (0, False))
        self.assertIn('No page has been handed over yet.', done.stdout)


class PastHandOverInboxTests(PastRecords):
    """The same through Cairn's inbox: only what differs there."""

    def setUp(self):
        super().setUp()
        self.cairn = CairnSide(self, self.base / 'shared')
        self.cairn.open()

    def set_inbox(self, **values):
        self.set_cairn(json.dumps({'schema_version': 1, 'inbox_path': str(self.cairn.root), 'host': 'host-a',
                                   'synthetic': True, **values}))

    def test_what_is_under_a_blocked_folder_stays_here(self):
        wall = self.work / 'company'
        self.hand(self.make_page(wall / 'team', 'Company', 'x'), 'company')
        self.hand(self.page('open'), 'open')
        self.hand(self.make_page(self.scratch / 'live', 'Scratch', 'x'), 'scratch')
        self.set_inbox(blocked_folders=[str(wall)])
        want = {'company': 'not-sent:blocked-folder', 'open': 'send', 'scratch': 'not-sent:unknown-caller'}
        before = self.everything()
        self.assertEqual((self.verdicts(self.earlier('--dry-run')), self.everything(), self.cairn.bundles()), (want, before, []))
        out = self.earlier()
        self.assertEqual((self.verdicts(out), out['rc']), (want, 0))    # placed: its answer comes later
        [folder] = self.cairn.bundles()
        request = self.cairn.take(folder)
        self.assertEqual(sorted(request['handed']), ['at', 'earlier', 'not_sent_files', 'source_changed'])
        self.assertIn('blocked folder', self.run_show('--earlier', '--dry-run').stdout)
        out = self.earlier()                                            # the answer is read, nothing placed again
        self.assertEqual((out['pages'][1]['result']['state'], self.cairn.bundles()), ('accepted', []))
        self.assertEqual(self.verdicts(self.earlier())['open'], 'registered')

    def test_a_shared_folder_that_used_up_its_time_leaves_the_rest_for_the_next_run(self):
        for name in ('one', 'two', 'three'):
            self.hand(self.page(name), name)
        self.set_inbox()
        spent = ("real = C.Inbox.send\n"
                 "def send(self, *args):\n"
                 "    answer = real(self, *args)\n"
                 "    self.left = 0.0\n"
                 "    return answer\n"
                 "C.Inbox.send = send")
        done = self.run_show('--earlier', disk='py:' + spent)
        self.assertEqual((done.returncode, len(self.cairn.bundles())), (1, 1))
        self.assertIn('2 left: run the same command again', done.stdout)
        self.earlier()
        self.assertEqual(len(self.cairn.bundles()), 3)


class InboxSettingTests(unittest.TestCase):
    """The setting for a host without Cairn, its status line and what is shown of another program's words."""

    def test_the_setting_names_one_way_and_is_never_guessed(self):
        with tempfile.TemporaryDirectory() as td:
            path, cli = Path(td) / 'cairn-register.json', Path(td) / 'cli.mjs'
            cli.write_text('')
            good = {'schema_version': 1, 'inbox_path': '/shared/inbox', 'host': 'host-a'}
            direct = {'cli_path': str(cli), 'server_root': '/s'}
            for change, problem in (({'inbox_path': ...}, 'missing'), ({'inbox_path': 'shared'}, 'relative'),
                                    ({'host': ...}, 'host'), ({'host': 'HOSTA'}, 'host'), ({'host': 'a' * 41}, 'host'),
                                    ({'host': '../x'}, 'host'), ({'host': 'host-a\n'}, 'host'),
                                    ({'blocked_folders': '/home/nas'}, 'blocked'), ({'blocked_folders': ['nas']}, 'blocked'),
                                    ({'blocked_folders': [1]}, 'blocked'), ({'synthetic': 'yes'}, 'synthetic'),
                                    (direct, 'both'), ({'cli_path': str(cli)}, 'both'),
                                    ({**direct, 'inbox_path': ..., 'host': ..., 'blocked_folders': []}, 'both')):
                path.write_text(json.dumps({k: v for k, v in {**good, **change}.items() if v is not ...}))
                got = C.load(path)
                self.assertEqual((got['state'], got.get('problem')), ('invalid', problem), change)
                for lang in ('en', 'ko'):
                    with mock.patch.dict(os.environ, {'FLEET_NOW_LANG': lang}):
                        self.assertNotIn('show.cairn', C.setting_line(got, D._translator()))
            path.write_text(json.dumps(good))
            self.assertEqual({k: C.load(path)[k] for k in ('state', 'inbox_path', 'host', 'blocked_folders', 'synthetic')},
                             {'state': 'valid', 'inbox_path': '/shared/inbox', 'host': 'host-a', 'blocked_folders': [],
                              'synthetic': False})

    def test_config_status_says_where_it_goes_and_what_stays(self):
        with tempfile.TemporaryDirectory() as td, mock.patch.dict(os.environ, {'XDG_CONFIG_HOME': td}):
            (Path(td) / 'hearting').mkdir()
            setting = Path(td) / 'hearting' / 'cairn-register.json'
            value = {'schema_version': 1, 'inbox_path': td + '/inbox', 'host': 'host-c', 'blocked_folders': ['/home/nas']}
            setting.write_text(json.dumps(value))
            row = C.validate_user_config()
            self.assertEqual((row['status'], row['ok']), ('valid', True))
            self.assertEqual(row['detail'], f'hands pages to the inbox {td}/inbox as host-c (not usable now: inbox-missing); '
                                            'blocked folders: /home/nas; no laptop copy over ssh')
            (Path(td) / 'inbox').mkdir()
            (Path(td) / 'inbox' / 'inbox.json').write_text(json.dumps(CairnSide.SAFE))
            setting.write_text(json.dumps({**value, 'blocked_folders': []}))
            self.assertIn('as host-c (an inbox now); blocked folders: none;', C.validate_user_config()['detail'])
            (Path(td) / 'inbox' / 'inbox.json').write_text(json.dumps({**CairnSide.SAFE, 'paused': '점검(/srv/cairn)'}))
            self.assertIn('as host-c (an inbox now; paused: 점검(…/cairn)); blocked', C.validate_user_config()['detail'])
            setting.write_text(json.dumps({**value, 'cli_path': td}))
            row = C.validate_user_config()
            self.assertEqual((row['status'], row['ok']), ('invalid', False))
            self.assertIn('keep one', row['detail'])

    def test_every_reason_to_wait_has_its_words_in_both_languages(self):
        for lang in ('en', 'ko'):
            with mock.patch.dict(os.environ, {'FLEET_NOW_LANG': lang}):
                t = D._translator()
            for reason in C.WAIT_REASONS:
                self.assertNotIn('show.cairn', C.line({'state': 'pending', 'reason': reason}, t))
            for reason in C.UNSENT_REASONS:
                self.assertNotIn('show.cairn', C.line({'state': 'unsent', 'reason': reason}, t))

    def test_labels_stay_within_cairns_limit_and_come_back_bare(self):
        self.assertEqual((C.sent_label('v2'), C.sent_label('v2', 'host-c')), ('v2', 'v2 · host-c'))
        long = C.sent_label('v' + '9' * 30, 'h' * 40)
        self.assertEqual((len(long), C.bare_label(long)), (60, 'v' + '9' * 30))
        self.assertEqual(C.bare_label('v2'), 'v2')

    def test_another_programs_words_lose_absolute_paths_only(self):
        for text, want in (('/home/nas/a/b.png이 없음', '…/b.png이 없음'), ('파일 ‘/srv/x/그림 1.png’', '파일 ‘…/그림 1.png’'),
                           ('경로:/srv/store 없음', '경로:…/store 없음'), ('see file:///srv/a/b.html', 'see …/b.html'),
                           ('root=/srv/a (/srv/b)', 'root=…/a (…/b)'), ('figures/x.png을 추가', 'figures/x.png을 추가'),
                           ('https://example.org/a/b', 'https://example.org/a/b'), ('1/2 and/or 3 / 4', '1/2 and/or 3 / 4'),
                           ('../a/b.png', '../a/b.png')):
            self.assertEqual(C._without_paths(text), want)


if __name__ == '__main__':
    unittest.main()
