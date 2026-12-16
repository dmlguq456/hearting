#!/usr/bin/env python3
"""`hearting show` on a host joined to Cairn: each handed version registered once.

One file turns it on: `$XDG_CONFIG_HOME/hearting/cairn-register.json`
(`~/.config/hearting/` when XDG_CONFIG_HOME is empty or relative, as for
`show.json`) with `{"schema_version": 1, "cli_path": "<absolute .mjs>",
"server_root": "<absolute folder>"}` and, for isolated tests only,
`"synthetic": true`. Without the file nothing changes. With it, a hand-over
registers its version on this host's Cairn server with one command,
`node <cli_path> register --root <server_root> --request <file>` (contract
`cairn.instant-registration/v1`, arguments as a list, the caller's environment
as it is), and the laptop copy over ssh is not made: Cairn alone brings files
to the laptop. A file that cannot be used is one setting-error line: no path is
guessed, nothing is registered, and what waits is left as it is.

What goes: the files `check_bundle` chose, as one version (`content_manifest`'s
bundle hash), under `artifact_ref`'s artifact ID; the label `v1`, `v2`, ... in
the order this host first saw the artifact's versions and the time it first saw
the version, both fixed then; the project (the artifact root's repository ID
and the project name); a provisional work, since Hearting names no work of its
own: the campaign under the project, or the project's one "unsorted" work, both
marked provisional in their title; what the person is asked (`--ask
review|select|approve`, a new result by default; `--reason`; `--kind`, a
document by default). The attention ID follows (project, work, artifact, kind)
and stays across versions; the registration ID follows (artifact, version,
attention). A source under `/tmp`, `/var/tmp` or `/dev/shm` is a test and is
not registered. Journals, route reports, reviews, session records,
`show.json`, the access log and absolute paths never go in.

Waiting is Hearting's, apart for each server root. Before the first call the
request and a real copy of the files are fixed in
`<state>/cairn/pending/<server root key>/<registration ID>/` (0700, files 0600:
`hearting-request.json`, `hearting-manifest.json`, and only the bundle's files
in `reading/`), and
before every call that copy is checked against the manifest and the request
against its recorded hash; a copy that differs is not registered as that
version. Only exit 0 with a JSON line saying `ok`, `stored` or `duplicate`, the
same registration ID and a positive sequence counts as received: then that
copy is removed and the registration ID, sequence and time are kept. Exit 2
and 4 are kept as "to fix" with Cairn's reason and are not repeated by
themselves; everything else waits (`busy` is tried twice more at once). A
hand-over registers its own version first; then it, `--status`, and the
artifact entrance's refresh worker once it has finished its own work, try what
waits once more, within a time limit, with the fixed request as it is: no
daemon and no polling. The same (artifact, version, attention) handed again
keeps the request first sent, word for word (received: nothing is called), and
says which of this call's values (reason, kind, title) were not taken in.
Received on the server is not arrived on the laptop: nothing here says the
laptop can open it.
"""
from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import os
import re
import secrets
import shutil
import signal
import stat
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import artifact_nofollow as nofollow  # noqa: E402
import delivery_index as index_page  # noqa: E402

SCHEMA = 'cairn.instant-registration/v1'
KINDS = ('document', 'drawing', 'research', 'design', 'image', 'logo', 'screenshot', 'report', 'data', 'other')
ASKS = ('review', 'select', 'approve')
ATTENTION_KINDS = ASKS + ('new_result',)
# Cairn's identifier rule (work-index): 1-200 of these characters.
ID_RE = re.compile(r'[A-Za-z0-9가-힣][A-Za-z0-9가-힣._:@/+~-]{0,199}')
REQUEST, MANIFEST, READING = 'hearting-request.json', 'hearting-manifest.json', 'reading'
SCRATCH = index_page.SCRATCH_ROOTS          # a source under these is a test: never registered
MAX_BYTES = 1 << 30
CALL_SECONDS = 30.0                         # one registration, its busy retries included
SWEEP_SECONDS = 20.0                        # every earlier waiting registration, together
HOLD_SECONDS = 10.0                         # how long a hand-over waits while another command sends the same one
BUSY_PAUSES = (0.5, 1.5)                    # `busy` is tried this many more times at once
# Reasons a registration waits, is refused or is not made; each has a line in the catalog.
WAIT_REASONS = frozenset({'waiting', 'busy', 'error', 'launch', 'timeout', 'unreadable', 'mismatch', 'held'})
FIX_REASONS = frozenset({'usage', 'rejected'})
UNSENT_REASONS = frozenset({'scratch', 'too-large', 'unreadable-source', 'source-changed', 'copy-changed'})
KEPT_FIELDS = ('reason', 'kind', 'title')   # a value given again that the kept request does not carry


# ---------------------------------------------------------------- the setting

def _xdg(name: str, default: str) -> Path:
    value = os.environ.get(name, '')
    return Path(value) if value and os.path.isabs(value) else Path.home() / default


def config_path() -> Path:
    return _xdg('XDG_CONFIG_HOME', '.config') / 'hearting' / 'cairn-register.json'


def show_state() -> Path:
    """`hearting show`'s state folder (the same rule as `page_delivery.state_dir`)."""
    return _xdg('XDG_STATE_HOME', '.local/state') / 'hearting' / 'show'


def waiting_here(state: Path | None = None) -> bool:
    """Whether anything waits to be registered in this environment's view.

    Without a setting this is one file check; with one, a listing of the
    waiting folder. Used by the entrance refresh worker before it imports
    anything else.
    """
    if not config_path().is_file():
        return False
    pending = Path(state or show_state()) / 'cairn' / 'pending'
    try:
        return any(not name.startswith('.') for folder in os.scandir(pending) if folder.is_dir(follow_symlinks=False)
                   for name in os.listdir(folder.path))
    except OSError:
        return False


def load(path: Path | None = None) -> dict:
    """The setting: `state` absent, invalid (with `problem`, `key`) or valid (with the values)."""
    path = path or config_path()
    out = {'path': str(path)}
    if not path.exists() and not path.is_symlink():
        return {**out, 'state': 'absent'}

    def bad(problem: str, key: str = '') -> dict:
        return {**out, 'state': 'invalid', 'problem': problem, 'key': key}

    if path.is_symlink() or not path.is_file():
        return bad('not-file')
    try:
        data = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, UnicodeError, ValueError):
        return bad('json')
    version = data.get('schema_version') if isinstance(data, dict) else None
    if not isinstance(data, dict) or version != 1 or isinstance(version, bool):
        return bad('schema')
    for key in ('cli_path', 'server_root'):
        value = data.get(key)
        if not isinstance(value, str) or not value.strip():
            return bad('missing', key)
        if not os.path.isabs(value) or any(c in value for c in '\0\n\r'):
            return bad('relative', key)
    synthetic = data.get('synthetic', False)
    if not isinstance(synthetic, bool):
        return bad('synthetic', 'synthetic')
    return {**out, 'state': 'valid', 'cli_path': data['cli_path'], 'server_root': data['server_root'],
            'synthetic': synthetic}


PROBLEMS_EN = {
    'not-file': 'not a regular file', 'json': 'not valid JSON', 'schema': 'needs a JSON object with "schema_version": 1',
    'missing': '"{key}" is missing', 'relative': '"{key}" must be an absolute path',
    'synthetic': '"synthetic" must be true or false',
}


def validate_user_config() -> dict:
    """`harness config status` reading for the optional cairn-register.json."""
    setting = load()
    if setting['state'] == 'absent':
        return {'status': 'absent', 'ok': True, 'path': setting['path'],
                'detail': 'optional; without it `hearting show` registers nothing on Cairn'}
    if setting['state'] == 'invalid':
        return {'status': 'invalid', 'ok': False, 'path': setting['path'],
                'detail': PROBLEMS_EN[setting['problem']].format(key=setting['key']) + '; fix or remove it'}
    detail = f"registers through {setting['cli_path']} into {setting['server_root']}; no laptop copy over ssh"
    return {'status': 'valid', 'ok': True, 'path': setting['path'],
            'detail': detail + ('; synthetic requests' if setting['synthetic'] else '')}


# ---------------------------------------------------------------- identifiers

def _h(text: str, digits: int = 32) -> str:
    return hashlib.sha256(text.encode('utf-8')).hexdigest()[:digits]


def attention_id(project_id: str, work_id: str, artifact_id: str, kind: str) -> str:
    """One request per (project, work, artifact, kind): kept across versions, apart for another work."""
    return 'att_' + _h(f'{project_id}\n{work_id}\n{artifact_id}\n{kind}')


def root_key(server_root: str) -> str:
    """Waiting copies and receipts are kept apart for each server root."""
    return 'root_' + _h('server-root\n' + os.path.normpath(server_root), 16)


def registration_id(artifact_id: str, version_id: str, attention: str) -> str:
    """One per (artifact, version, attention): never per attempt."""
    return 'hreg_' + _h(f'{artifact_id}\n{version_id}\n{attention}')


def _utc(ts: float) -> str:
    return time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(ts))


def _clip(value, limit: int) -> str | None:
    if not isinstance(value, str):
        return None
    text = ' '.join(''.join(c if c.isprintable() else ' ' for c in value).split())
    return text[:limit] or None


def placement(about: dict, origin: dict, t) -> tuple[dict, dict]:
    """(project, work): stable IDs and names, never a path.

    The project is the artifact root's repository ID (or its artifact-root ID)
    when the root has an identity, else derived from the project name. Hearting
    names no work of its own, so the work is provisional and its title says so:
    the campaign, with an ID from the project and the campaign's ID (else its
    key), so a campaign of the same name in another repository stays apart; or,
    outside campaigns, the project's one unsorted work.
    """
    name = _clip(about.get('project'), 200)
    project_id = origin.get('repository_id') or origin.get('root_id') or 'proj_' + _h('project:' + (name or ''))
    project = {'id': project_id, 'title': name or t('show.cairn.project.none')}
    key = about.get('campaign_key')
    if isinstance(key, str) and key:
        campaign = origin.get('campaign_id') or 'key:' + key
        title = _clip(about.get('campaign_title'), 150) or _clip(key, 150)
        work = {'id': 'work_' + _h(f'{project_id}\ncampaign\n{campaign}'),
                'title': t('show.cairn.work.campaign', title=title)[:200]}
    else:
        work = {'id': 'work_' + _h(f'{project_id}\nunsorted'), 'title': t('show.cairn.work.unsorted')}
    return project, work


def _listing_hash(rows: list[dict]) -> str:
    listing = ''.join(f"{row['sha256']}\t{row['bytes']}\t{row['path']}\n" for row in rows)
    return hashlib.sha256(listing.encode('utf-8')).hexdigest()


def _dump(value) -> str:
    return json.dumps(value, ensure_ascii=False, indent=2) + '\n'


# ---------------------------------------------------------------- where waiting lives

def _write_private(path: Path, text: str) -> None:
    tmp = path.with_name(f'.{path.name}.{os.getpid()}.{secrets.token_hex(3)}.tmp')
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, 'w', encoding='utf-8') as handle:
        handle.write(text)
    os.replace(tmp, path)


def _sha_file(path: Path) -> tuple[str, int]:
    digest, size = hashlib.sha256(), 0
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    with os.fdopen(fd, 'rb') as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b''):
            digest.update(chunk)
            size += len(chunk)
    return digest.hexdigest(), size


class _Changed(Exception):
    """The source changed while it was being fixed."""


class Store:
    """`<state>/cairn/`: the ledger (labels, first-seen times, each registration per server root) and the fixed copies.

    Registrations are kept apart for each server root: a receipt in one root
    never counts for another, and only this root's waiting copies are sent.
    """

    def __init__(self, state: Path, server_root: str):
        self.root = Path(state) / 'cairn'
        self.server_root = server_root
        self.key = root_key(server_root)
        self.pending = self.root / 'pending' / self.key

    def exists(self) -> bool:
        return (self.root / 'ledger.json').is_file()

    def events(self, ledger: dict) -> dict:
        """This server root's registrations in the ledger."""
        place = ledger['roots'].setdefault(self.key, {})
        place['server_root'] = self.server_root
        if not isinstance(place.get('events'), dict):
            place['events'] = {}
        return place['events']

    def _prepare(self) -> None:
        self.root.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        for folder in (self.root, self.pending.parent, self.pending):
            folder.mkdir(mode=0o700, exist_ok=True)

    def _read(self) -> dict:
        path = self.root / 'ledger.json'
        try:
            data = json.loads(path.read_text(encoding='utf-8'))
        except FileNotFoundError:
            data = {}
        except (OSError, UnicodeError, ValueError):
            # Kept beside, never thrown away; the ledger starts again.
            with contextlib.suppress(OSError):
                os.replace(path, self.root / f'ledger.unreadable-{int(time.time())}.json')
            data = {}
        if not isinstance(data, dict):
            data = {}
        for key in ('artifacts', 'roots'):
            if not isinstance(data.get(key), dict):
                data[key] = {}
        data['schema_version'] = 1
        return data

    @contextlib.contextmanager
    def ledger(self):
        """The ledger, read and written while its lock is held (short sections only)."""
        self._prepare()
        fd = os.open(self.root / 'lock', os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            data = self._read()
            before = json.dumps(data, sort_keys=True)
            yield data
            if json.dumps(data, sort_keys=True) != before:
                _write_private(self.root / 'ledger.json', json.dumps(data, ensure_ascii=False, indent=1) + '\n')
        finally:
            os.close(fd)

    @contextlib.contextmanager
    def holding(self, rid: str, wait: float = 0.0):
        """One caller per registration at a time; yields whether this one holds it."""
        self._prepare()
        path = self.pending / f'.{rid}.lock'
        fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
        deadline = time.monotonic() + wait
        got = False
        try:
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    got = True
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        break
                    time.sleep(0.1)
            yield got
        finally:
            os.close(fd)

    def drop_lock(self, rid: str) -> None:
        with contextlib.suppress(OSError):
            os.unlink(self.pending / f'.{rid}.lock')

    def folder(self, rid: str) -> Path:
        return self.pending / rid

    def fix(self, rid: str, source: Path, rows: list[dict], request: str, manifest: str) -> str:
        """Copy the version's files and write its request: `fixed`, `there` (fixed before), `changed` or `unreadable`.

        Real copies, never links: each file is read without following a link
        and must match its manifest row while it is copied, so a source that
        changes meanwhile is not fixed as this version.
        """
        self._prepare()
        target = self.folder(rid)
        if target.is_dir():
            return 'there'
        tmp = self.pending / f'.tmp-{rid}-{secrets.token_hex(4)}'
        os.mkdir(tmp, 0o700)
        try:
            reading = tmp / READING
            os.mkdir(reading, 0o700)
            root_fd = nofollow.open_root(source)
            try:
                for row in rows:
                    parts = row['path'].split('/')
                    folder = reading
                    for part in parts[:-1]:
                        folder = folder / part
                        if not os.path.lexists(folder):
                            os.mkdir(folder, 0o700)
                    digest, size = hashlib.sha256(), 0
                    src = os.fdopen(nofollow.open_relative(root_fd, parts), 'rb')
                    dst = os.fdopen(os.open(folder / parts[-1], os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                                            0o600), 'wb')
                    with src, dst:
                        for chunk in iter(lambda: src.read(1 << 20), b''):
                            digest.update(chunk)
                            size += len(chunk)
                            dst.write(chunk)
                    if digest.hexdigest() != row['sha256'] or size != row['bytes']:
                        raise _Changed
            finally:
                os.close(root_fd)
            _write_private(tmp / MANIFEST, manifest)
            _write_private(tmp / REQUEST, request)
            try:
                os.rename(tmp, target)
            except OSError:
                if not target.is_dir():
                    raise
                shutil.rmtree(tmp, ignore_errors=True)      # another command fixed it first
                return 'there'
            return 'fixed'
        except _Changed:
            shutil.rmtree(tmp, ignore_errors=True)
            return 'changed'
        except OSError:
            shutil.rmtree(tmp, ignore_errors=True)
            return 'unreadable'

    def intact(self, rid: str, event: dict) -> bool:
        """The fixed copy is the version recorded: request hash, manifest hash, and exactly its files."""
        folder = self.folder(rid)
        try:
            if _sha_file(folder / REQUEST)[0] != event.get('request_sha256'):
                return False
            rows = json.loads((folder / MANIFEST).read_text(encoding='utf-8')).get('files')
            if not isinstance(rows, list) or _listing_hash(rows) != event.get('bundle_sha256'):
                return False
            want = {row['path']: (row['sha256'], row['bytes']) for row in rows}
            found = {}
            reading = folder / READING
            for current, dirs, names in os.walk(reading, followlinks=False):
                for name in dirs + names:
                    mode = os.lstat(os.path.join(current, name)).st_mode
                    if not (stat.S_ISDIR(mode) or stat.S_ISREG(mode)):
                        return False
                for name in names:
                    full = Path(current) / name
                    found[full.relative_to(reading).as_posix()] = _sha_file(full)
            return found == want
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            return False


# ---------------------------------------------------------------- one call

def _reply(stdout: bytes) -> dict | None:
    try:
        lines = [line for line in stdout.decode('utf-8').splitlines() if line.strip()]
        data = json.loads(lines[-1]) if lines else None
    except (UnicodeError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def judge(code: int, stdout: bytes, rid: str) -> dict:
    """What one answer means, by the contract: received, to fix, or waiting."""
    reply = _reply(stdout)
    if code == 0:
        if reply is None:
            return {'state': 'pending', 'reason': 'unreadable'}
        if reply.get('registration_id') != rid:
            return {'state': 'pending', 'reason': 'mismatch'}
        sequence = reply.get('sequence')
        if reply.get('ok') is True and reply.get('status') in ('stored', 'duplicate') \
                and isinstance(sequence, int) and not isinstance(sequence, bool) and sequence > 0:
            return {'state': 'accepted', 'status': reply['status'], 'sequence': sequence}
        return {'state': 'pending', 'reason': 'unreadable'}
    if code in (2, 4):
        return {'state': 'fix', 'reason': 'usage' if code == 2 else 'rejected',
                'detail': _clip((reply or {}).get('reason'), 300), 'code': code}
    if code == 75:
        return {'state': 'pending', 'reason': 'busy', 'code': code}
    return {'state': 'pending', 'reason': 'error', 'code': code}


def _run_once(setting: dict, request: Path, rid: str, timeout: float) -> dict:
    argv = [shutil.which('node') or 'node', setting['cli_path'], 'register',
            '--root', setting['server_root'], '--request', str(request)]
    try:
        process = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                   cwd=str(request.parent), start_new_session=True)
    except OSError:
        return {'state': 'pending', 'reason': 'launch'}
    try:
        stdout, _ = process.communicate(timeout=max(0.5, timeout))
    except subprocess.TimeoutExpired:
        with contextlib.suppress(OSError):
            os.killpg(process.pid, signal.SIGKILL)
        process.communicate()
        return {'state': 'pending', 'reason': 'timeout'}
    return judge(process.returncode, stdout, rid)


def call(setting: dict, request: Path, rid: str, timeout: float) -> dict:
    """The command once, and `busy` up to twice more within `timeout`."""
    deadline = time.monotonic() + timeout
    pauses = list(BUSY_PAUSES)
    while True:
        result = _run_once(setting, request, rid, deadline - time.monotonic())
        if result.get('reason') != 'busy' or not pauses or deadline - time.monotonic() < pauses[0] + 0.5:
            return result
        time.sleep(pauses.pop(0))


# ---------------------------------------------------------------- registering

def outcome(event: dict, **extra) -> dict:
    """What `bundles.json` and the output keep of one registration."""
    keys = ('state', 'registration_id', 'artifact_id', 'version_id', 'label', 'title', 'attention', 'root',
            'sequence', 'status', 'accepted_at', 'reason', 'detail', 'code', 'token')
    out = {k: event[k] for k in keys if event.get(k) is not None}
    out.update({k: v for k, v in extra.items() if v is not None})
    out['t'] = time.time()
    return out


def attempt(store: Store, setting: dict, rid: str, *, timeout: float, wait: float = 0.0) -> dict | None:
    """Send one fixed registration once (busy retries included) and record what came back."""
    with store.holding(rid, wait) as got:
        with store.ledger() as ledger:
            event = dict(store.events(ledger).get(rid) or {})
        if not event:
            store.drop_lock(rid)
            return None
        if event.get('state') == 'accepted':     # received meanwhile through another command
            shutil.rmtree(store.folder(rid), ignore_errors=True)     # a copy fixed again meanwhile is not needed
            store.drop_lock(rid)
            return outcome(event, again=True)
        if not got:
            return outcome({**event, 'state': 'pending', 'reason': 'held'})
        if not store.intact(rid, event):
            result = {'state': 'unsent', 'reason': 'copy-changed'}
        else:
            result = call(setting, store.folder(rid) / REQUEST, rid, timeout)
        now = time.time()
        with store.ledger() as ledger:
            event = store.events(ledger).setdefault(rid, event)
            for key in ('reason', 'detail', 'code', 'status', 'sequence'):
                event.pop(key, None)
            event.update(result, tries=int(event.get('tries') or 0) + 1, last_try_at=_utc(now))
            if result['state'] == 'accepted':
                event['accepted_at'] = _utc(now)
            event = dict(event)
        if result['state'] == 'accepted':       # the fixed copy has done its work; nothing else is touched
            shutil.rmtree(store.folder(rid), ignore_errors=True)
            store.drop_lock(rid)
        return outcome(event)


def sweep(store: Store, setting: dict, *, exclude=(), seconds: float | None = None) -> list[dict]:
    """This server root's registrations still waiting, oldest first, tried once more within `seconds` together."""
    if not store.exists():
        return []
    with store.ledger() as ledger:
        events = store.events(ledger)
        waiting = sorted((rid for rid, event in events.items()
                          if isinstance(event, dict) and event.get('state') == 'pending' and rid not in exclude),
                         key=lambda rid: events[rid].get('first_at') or '')
    deadline = time.monotonic() + (SWEEP_SECONDS if seconds is None else seconds)
    results = []
    for rid in waiting:
        left = deadline - time.monotonic()
        if left < 3:
            break           # the rest waits for the next command
        result = attempt(store, setting, rid, timeout=min(CALL_SECONDS, left))
        if result is not None:
            results.append(result)
    return results


def build_request(setting: dict, *, rid: str, project: dict, work: dict, artifact: dict, revision: dict,
                  attention: dict, entry: str, include: list[str]) -> dict:
    return {
        'schema': SCHEMA, 'registration_id': rid, 'synthetic': setting.get('synthetic') is True,
        'project': project, 'work': work, 'artifact': artifact, 'revision': revision, 'attention': attention,
        'reading': {'root': READING, 'entry': entry, 'include': include},
    }


def not_taken(sent: dict, given: dict) -> list[str]:
    """This call's values that differ from the request kept for the same registration."""
    return [field for field in KEPT_FIELDS if field in given and field in sent and given[field] != sent[field]]


def hand_over(store: Store, setting: dict, *, bundle: dict, content: dict | None, artifact_id: str, about: dict,
              origin: dict, asked: dict, t, scratch=None) -> tuple[dict, list[dict]]:
    """Register this hand-over's version first, then try once more what still waits.

    Returns (this hand-over's outcome, the earlier ones tried now). The same
    (artifact, version, attention) handed again keeps its first request word
    for word; `not_taken` names this call's values (`--reason`, `--kind`, the
    title) that request does not carry.
    """
    scratch = SCRATCH if scratch is None else scratch
    base = {'artifact_id': artifact_id, 'token': bundle.get('token'), 'root': store.key}
    if index_page.is_scratch(bundle['source'], scratch):
        return outcome({**base, 'state': 'unsent', 'reason': 'scratch'}), []
    if not content:
        return outcome({**base, 'state': 'unsent', 'reason': 'unreadable-source'}), []
    if content['bytes'] > MAX_BYTES:
        return outcome({**base, 'state': 'unsent', 'reason': 'too-large'}), []
    version_id = content['version_id']
    kind = asked.get('ask') if asked.get('ask') in ASKS else 'new_result'
    project, work = placement(about, origin, t)
    attention = attention_id(project['id'], work['id'], artifact_id, kind)
    rid = registration_id(artifact_id, version_id, attention)
    title = _clip(about.get('title'), 300) or bundle.get('name') or artifact_id
    sent = {'title': title, 'kind': asked.get('kind') if asked.get('kind') in KINDS else 'document',
            'reason': _clip(asked.get('reason'), 1000) or t('show.cairn.ask.' + kind)}
    # Compared only with what this call gave: the title, and `--kind` / `--reason` when passed.
    given = {'title': title, **{field: sent[field] for field in ('kind', 'reason') if asked.get(field)}}
    now = time.time()
    with store.ledger() as ledger:
        revisions = ledger['artifacts'].setdefault(artifact_id, {}).setdefault('revisions', {})
        if version_id not in revisions:      # fixed once: the first time this host saw the version
            revisions[version_id] = {'label': f'v{len(revisions) + 1}', 'created_at': _utc(now)}
        revision = dict(revisions[version_id])
        events = store.events(ledger)
        event = dict(events.get(rid) or {})
        if event:
            events[rid]['token'] = bundle.get('token')
    kept = not_taken(event.get('sent') or {}, given) if event and event.get('state') != 'unsent' else []
    if event.get('state') == 'accepted':     # received before: nothing is called
        return outcome({**event, 'token': bundle.get('token')}, again=True, not_taken=kept or None), []
    if not event or event.get('state') == 'unsent':
        if event:       # a copy that no longer matched (or never was): fixed anew
            shutil.rmtree(store.folder(rid), ignore_errors=True)
        request = build_request(
            setting, rid=rid, project=project, work=work,
            artifact={'id': artifact_id, 'title': title, 'kind': sent['kind']},
            revision={'id': version_id, 'label': revision['label'], 'created_at': revision['created_at']},
            attention={'id': attention, 'kind': kind, 'reason': sent['reason']},
            entry=bundle['entry'], include=[row['path'] for row in content['files'] if row['path'] != bundle['entry']])
        manifest = {'schema': 'hearting-delivery-manifest/v1', 'bundle_rule': 'hearting-bundle/v1',
                    'artifact_id': artifact_id, 'version_id': version_id, 'bundle_sha256': content['bundle_sha256'],
                    'entry': bundle['entry'], 'files': content['files'], 'bytes': content['bytes'],
                    'created_at': revision['created_at']}
        fixed = store.fix(rid, Path(bundle['source']), content['files'], _dump(request), _dump(manifest))
        if fixed in ('changed', 'unreadable'):
            reason = 'source-changed' if fixed == 'changed' else 'unreadable-source'
            return outcome({**base, 'state': 'unsent', 'reason': reason, 'version_id': version_id,
                            'label': revision['label'], 'title': title}), []
        try:
            fixed_request = (store.folder(rid) / REQUEST).read_bytes()
        except OSError:
            return outcome({**base, 'state': 'unsent', 'reason': 'copy-changed'}), []
        if fixed == 'there':    # another command fixed it first: its request stands
            try:
                first = json.loads(fixed_request)
                kept = not_taken({'title': first['artifact']['title'], 'kind': first['artifact']['kind'],
                                  'reason': first['attention']['reason']}, given)
                sent = {'title': first['artifact']['title'], 'kind': first['artifact']['kind'],
                        'reason': first['attention']['reason']}
            except (ValueError, KeyError, TypeError):
                pass
        with store.ledger() as ledger:
            events = store.events(ledger)
            current = events.get(rid)
            if not current or current.get('state') == 'unsent':
                events[rid] = {
                    'state': 'pending', 'reason': 'waiting', 'registration_id': rid, 'artifact_id': artifact_id,
                    'version_id': version_id, 'attention_id': attention, 'attention': kind, 'label': revision['label'],
                    'title': title, 'token': bundle.get('token'), 'root': store.key, 'first_at': _utc(now),
                    'sent': sent, 'request_sha256': hashlib.sha256(fixed_request).hexdigest(),
                    'bundle_sha256': content['bundle_sha256']}
    # This hand-over first (waiting or to fix: the same request once more now), then what still waits.
    result = attempt(store, setting, rid, timeout=CALL_SECONDS, wait=HOLD_SECONDS)
    if result is None:
        result = outcome({**base, 'state': 'pending', 'reason': 'waiting'})
    result['token'] = bundle.get('token')
    if kept:
        result['not_taken'] = kept
    return result, sweep(store, setting, exclude={rid})


# ---------------------------------------------------------------- lines

def line(info: dict, t) -> str | None:
    """The one line a person reads about a registration, with what this call could not change."""
    state = info.get('state')
    reason = info.get('reason')
    if state == 'accepted':
        text = t('show.cairn.already' if info.get('again') else 'show.cairn.accepted',
                 title=info.get('title') or info.get('artifact_id'), label=info.get('label') or '?',
                 sequence=info.get('sequence'))
    elif state == 'fix':
        text = t('show.cairn.refused', reason=info.get('detail') or t(
            'show.cairn.why.' + (reason if reason in FIX_REASONS else 'rejected')))
    elif state == 'unsent':
        text = t('show.cairn.unsent', reason=t('show.cairn.why.' + (reason if reason in UNSENT_REASONS
                                                                    else 'unreadable-source')))
    elif state == 'pending':
        text = t('show.cairn.pending', reason=t('show.cairn.why.' + (reason if reason in WAIT_REASONS else 'waiting')))
    else:
        return None
    fields = [f for f in info.get('not_taken') or () if f in KEPT_FIELDS]
    if fields:
        text += ' · ' + t('show.cairn.not_taken', fields=', '.join(t('show.cairn.field.' + f) for f in fields))
    return text


def setting_line(setting: dict, t) -> str | None:
    if setting.get('state') != 'invalid':
        return None
    detail = t('show.cairn.problem.' + setting['problem'], key=setting.get('key') or '')
    return t('show.cairn.config', path=setting['path'], detail=detail)


def report(setting: dict, retried: list[dict]) -> dict:
    """The `--json` field: the setting and the earlier registrations tried by this command."""
    out = {'setting': setting['state'], 'path': setting['path']}
    if setting['state'] == 'invalid':
        out['problem'] = setting['problem']
        if setting.get('key'):
            out['key'] = setting['key']
    if setting['state'] == 'valid':
        out['server_root_key'] = root_key(setting['server_root'])
    out['retried'] = [{k: v for k, v in r.items() if k != 'token'} for r in retried]
    return out
