#!/usr/bin/env python3
"""`hearting show` on a host joined to Cairn: each handed version registered once.

One file turns it on: `$XDG_CONFIG_HOME/hearting/cairn-register.json`
(`~/.config/hearting/` when XDG_CONFIG_HOME is empty or relative, as for
`show.json`) with `{"schema_version": 1, "cli_path": "<absolute .mjs>",
"server_root": "<absolute folder>"}` and, for isolated tests only,
`"synthetic": true`. Without the file nothing changes. With it, a hand-over
registers its version on this host's Cairn server with one command,
`node <cli_path> register --root <server_root> --request <file>` (contract
`cairn.instant-registration/v1`, arguments as a list; the command gets PATH,
HOME, LANG, LC_*, TZ, TMPDIR and, when the caller has it,
CAIRN_WORK_HOME_ALLOW_SYNTHETIC, nothing else), and the laptop copy over ssh is
not made: Cairn alone brings files to the laptop. A file that cannot be used
(a `cli_path` that is not a file included) is one setting-error line: no path
is guessed, nothing is registered, and what waits is left as it is.

What goes: the files the entry page reaches through its references (the set a
single page hands over, also when a folder was handed; the files left out are
counted in the output; when it reaches nothing, the page alone; a file a hint
such as an icon or a preload names that is not there is not sent, and nothing
stands in for it), as one version (`content_manifest`'s bundle hash of that
set), under the page's artifact ID fixed at its first hand-over
(`page_artifact`; the producer's ID, once known, rides on new requests as
`producer_artifact_id`); a label `v1`, `v2`, ... in the order this host first
saw the artifact's versions and the time it first saw the version, in
milliseconds and strictly rising with the label (Cairn takes the latest as the
current version; an older waiting version sent later never takes its place);
the project (the artifact root's repository ID and the project name); a
provisional work, since Hearting names no work of its own (the campaign under
the project, or the project's one "unsorted" work, both marked provisional in
their title); what the person is asked (`--ask review|select|approve`, a new
result by default; `--reason`; `--kind`, a document by default). The attention
ID follows (project, work, artifact, kind) and stays across versions; the
registration ID follows (artifact, version, attention). An entry page under
`/tmp`, `/var/tmp` or `/dev/shm` is a test and is not registered.

One record per registration is the only truth about it:
`<state>/cairn/records/<artifact key>/<server root key>/<registration ID>.json`,
written whole and moved into place, and only through one function that holds
the registration's lock and reads what is there first. It keeps the request
first made, word for word, its label and first-seen time, the state and the
sequence. A state only moves forward: that function never turns received into
another state, a record made again never replaces a readable one, and refused
stays until the page is handed over again. The request and a real copy of the
files wait in `<state>/cairn/pending/<server root key>/<registration ID>/`
(0700, files 0600: `hearting-request.json`, `hearting-manifest.json`, and only
the sent files in `reading/`), checked against the record before every call;
only a copy whose contents really differ is not sent as that version. Only exit
0 with a single stdout line of JSON saying `ok`, `stored` or `duplicate`, the
same registration ID and a positive sequence counts as received: then the copy
is removed and the record keeps the rest. Exit 2 and 4 are kept as refused with
Cairn's `reason` code and, when it gives one, its one-line `detail` (filtered
and cut, never rewritten): the line shows the detail, what to do, then the
code (or the code and what to do), and `--json` keeps `reason`, `detail` and
Hearting's `note` apart. Everything else waits. The time limit holds even when
the command leaves a child holding its output.

`bundles.json` holds no Cairn state. A hand-over's line comes only from the
record of the version and request it worked out; another version's or
request's receipt is never its answer, and when the hand-over could not do its
work that is its answer even over an earlier refusal (received stays
received). What earlier registrations tried again come to is one group after
everything else, each line naming its page (`name [id]`, as its block is
headed) and version; "this page" is said only in a page's own lines. When that record is missing or cannot
be read, the line says why and, only when a waiting copy is there, that the
next `hearting show` tries again; otherwise that handing the page over again
registers it; when another command holds it, that the result is in `--status`.
`--status` reads the version the page's last recorded hand-over names
(`<state>/cairn/pages/<token>.json`, identity only, never replaced by an
earlier hand-over of the page that ends late) and says so when the page's last
hand-over is not noted there. The pointer is a side note, never a condition of
registering: one that cannot be read is none, one that cannot be written is
skipped. `--json` names what blocked a deferral. Records or copies that could
not be read are counted on a line of their own, apart from the group. A record, copy, folder or lock that cannot be
had now is left as it is and the registration waits or is deferred (one line);
a broken or missing record is rebuilt from its waiting copy's request when one
is there, never made anew.

A hand-over registers its own version first; then it, `--status`, and the
artifact entrance's refresh worker once its own work is done try what waits
once more, least recently tried first, within a time limit: no daemon and no
polling. The same (artifact, version, attention) handed again keeps its
request (received: nothing is called) and says which of this call's values
(reason, kind, title) it does not carry. A received one's copy goes at once,
refused copies after seven days, copies a killed command left half made after
one; records stay. Nothing on this side ever fails `hearting show` or
`--status`: whatever goes wrong is one line. Received on the server is not
arrived on the laptop: nothing here says the laptop can open it.
"""
from __future__ import annotations

import calendar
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
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import artifact_nofollow as nofollow  # noqa: E402
import delivery_index as index_page  # noqa: E402

SCHEMA = 'cairn.instant-registration/v1'
RECORD_SCHEMA = 'hearting-cairn-registration/v1'
KINDS = ('document', 'drawing', 'research', 'design', 'image', 'logo', 'screenshot', 'report', 'data', 'other')
ASKS = ('review', 'select', 'approve')
STATES = ('fixing', 'pending', 'accepted', 'fix', 'unsent')
# Cairn's identifier rule (work-index): 1-200 of these characters.
ID_RE = re.compile(r'[A-Za-z0-9가-힣][A-Za-z0-9가-힣._:@/+~-]{0,199}')
REQUEST, MANIFEST, READING = 'hearting-request.json', 'hearting-manifest.json', 'reading'
SCRATCH = index_page.SCRATCH_ROOTS          # an entry page under these is a test: never registered
MAX_BYTES = 1 << 30
MAX_REPLY = 64 << 10                        # the answer is one line; more is not read
CALL_SECONDS = 30.0                         # one registration, its busy retries included
SWEEP_SECONDS = 20.0                        # every earlier waiting registration, together
HOLD_SECONDS = 10.0                         # how long a hand-over waits while another command sends the same one
POINT_SECONDS = 1.0                         # how long a page's pointer note waits for its lock (a side note)
BUSY_PAUSES = (0.5, 1.5)                    # `busy` is tried this many more times at once
REFUSED_COPY_SECONDS = 7 * 86400            # a refused (or no longer matching) copy is kept this long
HALF_MADE_SECONDS = 86400                   # a copy a killed command left half made
PASSED_ENV = ('PATH', 'HOME', 'LANG', 'TZ', 'TMPDIR')
SYNTHETIC_ENV = 'CAIRN_WORK_HOME_ALLOW_SYNTHETIC'
# Reasons a registration waits, is refused or is not made; each has a line in the catalog.
WAIT_REASONS = frozenset({'waiting', 'busy', 'error', 'launch', 'timeout', 'unreadable', 'mismatch', 'held',
                          'deferred-record', 'deferred-copy', 'deferred-lock', 'deferred-error'})
# A refusal keeps Cairn's own code in `reason`; these two words name exit 2 and 4 when it gives none
# (and were the `reason` of a refusal recorded before).
FIX_REASONS = frozenset({'usage', 'rejected'})
UNSENT_REASONS = frozenset({'scratch', 'too-large', 'unreadable-source', 'source-changed', 'copy-changed',
                            'no-record', 'no-copy'})
KEPT_FIELDS = ('reason', 'kind', 'title')   # a value given again that the kept request does not carry


class Deferred(Exception):
    """A record (`what='record'`), waiting copy (`'copy'`) or lock (`'lock'`) not to be had now: left as it is.

    `path` is what could not be had, shown in `--json` (below the state folder) so the cause can be found.
    """

    def __init__(self, what: str, path=None):
        super().__init__(what)
        self.what = what
        self.path = path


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
    waiting folder (a copy whose record says received, refused or unsent does
    not wait). Used by the entrance refresh worker.
    """
    if not config_path().is_file():
        return False
    cairn = Path(state or show_state()) / 'cairn'
    try:
        for root in os.scandir(cairn / 'pending'):
            if root.is_dir(follow_symlinks=False):
                for rid in os.listdir(root.path):
                    if not rid.startswith('.') and not _settled(cairn / 'records', root.name, rid):
                        return True
    except OSError:
        return False
    return False


def load(path: Path | None = None) -> dict:
    """The setting: `state` absent, invalid (with `problem`, `key`) or valid (with the values)."""
    path = path or config_path()
    out = {'path': str(path)}

    def bad(problem: str, key: str = '') -> dict:
        return {**out, 'state': 'invalid', 'problem': problem, 'key': key}

    try:
        if not os.path.lexists(path):
            return {**out, 'state': 'absent'}
        if path.is_symlink() or not path.is_file():
            return bad('not-file')
        data = json.loads(path.read_text(encoding='utf-8'))
    except (UnicodeError, ValueError, RecursionError):
        return bad('json')
    except OSError:
        return bad('unreadable')
    version = data.get('schema_version') if isinstance(data, dict) else None
    if not isinstance(data, dict) or version != 1 or isinstance(version, bool):
        return bad('schema')
    for key in ('cli_path', 'server_root'):
        value = data.get(key)
        if not isinstance(value, str) or not value.strip():
            return bad('missing', key)
        if not os.path.isabs(value) or any(c in value for c in '\0\n\r'):
            return bad('relative', key)
    if not os.path.isfile(data['cli_path']):
        return bad('cli-missing', 'cli_path')
    synthetic = data.get('synthetic', False)
    if not isinstance(synthetic, bool):
        return bad('synthetic', 'synthetic')
    return {**out, 'state': 'valid', 'cli_path': data['cli_path'], 'server_root': data['server_root'],
            'synthetic': synthetic}


PROBLEMS_EN = {
    'not-file': 'not a regular file', 'json': 'not valid JSON', 'unreadable': 'cannot be read',
    'schema': 'needs a JSON object with "schema_version": 1', 'missing': '"{key}" is missing',
    'relative': '"{key}" must be an absolute path', 'cli-missing': '"cli_path" is not a file',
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


def artifact_key(artifact_id: str) -> str:
    return 'art_' + _h('artifact\n' + artifact_id, 24)


def registration_id(artifact_id: str, version_id: str, attention: str) -> str:
    """One per (artifact, version, attention): never per attempt."""
    return 'hreg_' + _h(f'{artifact_id}\n{version_id}\n{attention}')


def _now_ms() -> int:
    """The clock, in milliseconds (the one place a time is read)."""
    return time.time_ns() // 1_000_000


def _utc(ms: int | None = None) -> str:
    """ISO 8601 in UTC with milliseconds, e.g. `2026-12-16T10:20:30.123Z`."""
    ms = _now_ms() if ms is None else ms
    return time.strftime('%Y-%m-%dT%H:%M:%S', time.gmtime(ms // 1000)) + f'.{ms % 1000:03d}Z'


def _ms(stamp: str) -> int | None:
    """Milliseconds of a time this module wrote (with or without milliseconds); None when it is not one."""
    match = re.fullmatch(r'(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(?:\.(\d{3}))?Z', stamp or '')
    if not match:
        return None
    seconds = calendar.timegm(time.strptime(match.group(1), '%Y-%m-%dT%H:%M:%S'))
    return seconds * 1000 + int(match.group(2) or 0)


def _clip(value, limit: int) -> str | None:
    """Printable text on one line, at most `limit` characters; any string is safe to write afterwards."""
    if not isinstance(value, str):
        return None
    value = value.encode('utf-8', 'replace').decode('utf-8')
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


# ---------------------------------------------------------------- files

def _mkdirs(folder: Path) -> None:
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)


def _write_private(path: Path, text: str) -> None:
    """The whole file, written beside and moved into place."""
    _mkdirs(path.parent)
    tmp = path.with_name(f'.{path.name}.{os.getpid()}.{secrets.token_hex(3)}.tmp')
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, 'w', encoding='utf-8') as handle:
            handle.write(text)
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


def _read_bytes(path: Path) -> bytes:
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    with os.fdopen(fd, 'rb') as handle:
        return handle.read()


def _sha_file(path: Path) -> tuple[str, int]:
    digest, size = hashlib.sha256(), 0
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    with os.fdopen(fd, 'rb') as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b''):
            digest.update(chunk)
            size += len(chunk)
    return digest.hexdigest(), size


@contextlib.contextmanager
def _flock(path: Path, wait: float):
    """An exclusive lock on `path`, waited for at most `wait` seconds. Yields whether it is held."""
    _mkdirs(path.parent)
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        deadline = time.monotonic() + max(0.0, wait)
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    yield False
                    return
                time.sleep(0.05)
        yield True
    finally:
        os.close(fd)


def _names(folder: Path) -> list[str]:
    """A folder's names. A missing folder has none; one that cannot be listed is deferred, never taken as empty."""
    try:
        with os.scandir(folder) as entries:
            return sorted(entry.name for entry in entries)
    except FileNotFoundError:
        return []
    except OSError:
        raise Deferred('record', folder) from None


def _settled(records: Path, key: str, rid: str) -> bool:
    """Whether a readable record says the registration needs nothing more by itself (received, refused, unsent)."""
    try:
        artifacts = _names(records)
    except Deferred:
        return False
    for artifact in artifacts:
        try:
            record = _parse_record(_read_bytes(records / artifact / key / f'{rid}.json'), rid)
        except OSError:
            continue
        if record is not None:
            return record['state'] in ('accepted', 'fix', 'unsent')
    return False


class _Changed(Exception):
    """The source changed while it was being copied."""


class _SourceUnreadable(Exception):
    """The source could not be read while it was being copied."""


class Store:
    """`<state>/cairn/`: one record per registration, the waiting copies and each page's pointer.

    Registrations are kept apart for each server root: a receipt in one root
    never counts for another, and only this root's waiting copies are sent.
    """

    def __init__(self, state: Path, server_root: str):
        self.base = Path(state) / 'cairn'
        self.key = root_key(server_root)
        self.records = self.base / 'records'
        self.pending = self.base / 'pending' / self.key
        self.pages = self.base / 'pages'
        self._held: set[tuple[str, str]] = set()        # registrations this command holds now

    def record_path(self, artifact_id: str, rid: str, key: str | None = None) -> Path:
        return self.records / artifact_key(artifact_id) / (key or self.key) / f'{rid}.json'

    def copy(self, rid: str, key: str | None = None) -> Path:
        return self.base / 'pending' / (key or self.key) / rid

    @contextlib.contextmanager
    def hold(self, artifact_id: str, rid: str, key: str | None = None, wait: float = 0.0):
        """The registration's lock, at most `wait` seconds; held again freely by this command. Yields whether held."""
        mark = (key or self.key, rid)
        if mark in self._held:
            yield True
            return
        lock = self.record_path(artifact_id, rid, key).parent / f'.{rid}.lock'
        with _flock(lock, wait) as held:
            if held:
                self._held.add(mark)
            try:
                yield held
            finally:
                if held:
                    self._held.discard(mark)

    # -- records ----------------------------------------------------------

    def read(self, artifact_id: str, rid: str, key: str | None = None) -> dict | None:
        """The record; None when there is none. A missing or broken one comes back from its waiting copy when it can."""
        path = self.record_path(artifact_id, rid, key)
        try:
            raw = _read_bytes(path)
        except FileNotFoundError:
            raw = None
        except OSError:
            raise Deferred('record', path) from None
        if raw is not None:
            record = _parse_record(raw, rid)
            if record is not None:
                return record
        rebuilt = self.rebuild(rid, key)
        if rebuilt is None:
            if raw is None:
                return None
            raise Deferred('record', path)        # broken and not rebuildable: kept as it is
        if rebuilt['artifact_id'] != artifact_id:
            raise Deferred('record', path)
        return rebuilt

    def write(self, record: dict, *, fresh: bool = False, wait: float = 0.0) -> dict:
        """The one way a record is written; returns the record that stands afterwards.

        It holds the registration's lock and reads what is there now before
        writing: received is never turned into another state, and with `fresh`
        (a record made or made again) a readable record is never replaced.
        What cannot be read or written now is deferred.
        """
        artifact_id, rid, key = record['artifact_id'], record['registration_id'], record.get('root') or self.key
        path = self.record_path(artifact_id, rid, key)
        try:
            with self.hold(artifact_id, rid, key, wait) as held:
                if not held:
                    raise Deferred('lock', path.parent / f'.{rid}.lock')
                try:
                    current = _parse_record(_read_bytes(path), rid)
                except FileNotFoundError:
                    current = None
                if current is not None and (fresh or (current['state'] == 'accepted'
                                                      and record['state'] != 'accepted')):
                    return current
                _write_private(path, json.dumps(record, ensure_ascii=False, indent=1) + '\n')
                return record
        except OSError:
            raise Deferred('record', path) from None

    def rebuild(self, rid: str, key: str | None = None) -> dict | None:
        """A record made again from the waiting copy's request: its label and first-seen time come with it."""
        folder = self.copy(rid, key)
        try:
            text = _read_bytes(folder / REQUEST).decode('utf-8')
            manifest = json.loads(_read_bytes(folder / MANIFEST).decode('utf-8'))
        except FileNotFoundError:
            return None
        except OSError:
            raise Deferred('copy', folder) from None
        except (UnicodeError, ValueError, RecursionError):
            return None
        try:
            request = json.loads(text)
            artifact_id, version_id = request['artifact']['id'], request['revision']['id']
            attention = request['attention']['id']
            if request['registration_id'] != rid or registration_id(artifact_id, version_id, attention) != rid:
                return None
            record = {
                'schema': RECORD_SCHEMA, 'registration_id': rid, 'root': key or self.key,
                'artifact_id': artifact_id, 'version_id': version_id,
                'attention_id': attention, 'attention': request['attention']['kind'],
                'label': request['revision']['label'], 'created_at': request['revision']['created_at'],
                'title': request['artifact']['title'], 'request': text,
                'bundle_sha256': _listing_hash(manifest['files']),
                'sent': {'title': request['artifact']['title'], 'kind': request['artifact']['kind'],
                         'reason': request['attention']['reason']},
                'state': 'pending', 'reason': 'waiting', 'first_at': _utc(), 'tries': 0, 'rebuilt': True,
                **({'page': manifest['page']} if isinstance(manifest.get('page'), dict) else {})}
            if _parse_record(json.dumps(record).encode(), rid) is None:
                return None
        except (KeyError, TypeError, ValueError, RecursionError):
            return None
        return self.write(record, fresh=True)

    def label_for(self, artifact_id: str, version_id: str) -> tuple[str, str]:
        """(label, first-seen time) of a version, from the artifact's records; a new version is numbered after them.

        Within an artifact the first-seen time rises strictly with the label
        (Cairn takes the latest `created_at` as the current version): a new
        version seen in the same millisecond as the last one, or with the clock
        set back, gets the last one's time plus one millisecond. Both are fixed
        once made and never made again. A folder that cannot be listed or a
        record that cannot be read defers the new version: nothing is counted
        again.
        """
        known, unknown = {}, False
        folder = self.records / artifact_key(artifact_id)
        for key in _names(folder):
            if key.startswith('.'):
                continue
            for name in _names(folder / key):
                if name.startswith('.') or not name.endswith('.json'):
                    continue
                try:
                    record = self.read(artifact_id, name[:-5], key)
                except Deferred as exc:
                    unknown = exc.path or folder / key / name
                    continue
                if record:
                    known[record['version_id']] = (record['label'], record['created_at'])
        if version_id in known:
            return known[version_id]
        if unknown:         # a version's label could be among the unreadable ones: never counted again
            raise Deferred('record', unknown)
        numbers = [int(label[1:]) for label, _ in known.values() if re.fullmatch(r'v\d+', label)]
        times = [_ms(created_at) for _, created_at in known.values()]
        if None in times:       # a first-seen time this module did not write: the order cannot be kept
            raise Deferred('record', folder)
        return f'v{max(numbers, default=0) + 1}', _utc(max([_now_ms()] + [ms + 1 for ms in times]))

    # -- the waiting copy -------------------------------------------------

    def queued(self, rid: str | None) -> bool:
        """Whether the registration has a waiting copy, so what waits tries it again by itself."""
        if not rid:
            return False
        try:
            return stat.S_ISDIR(os.lstat(self.copy(rid)).st_mode)
        except OSError:
            return False

    def check_copy(self, record: dict) -> str:
        """`ok`, `missing` or `differs` (its contents really differ); one that cannot be read now is deferred."""
        folder = self.copy(record['registration_id'], record.get('root'))
        try:
            info = os.lstat(folder)
        except FileNotFoundError:
            return 'missing'
        except OSError:
            raise Deferred('copy', folder) from None
        if not stat.S_ISDIR(info.st_mode):
            return 'differs'
        try:
            if _read_bytes(folder / REQUEST) != record['request'].encode('utf-8'):
                return 'differs'
            rows = json.loads(_read_bytes(folder / MANIFEST).decode('utf-8')).get('files')
            if not isinstance(rows, list) or _listing_hash(rows) != record['bundle_sha256']:
                return 'differs'
            want = {row['path']: (row['sha256'], row['bytes']) for row in rows}
            found = {}
            reading = folder / READING
            for current, dirs, names in os.walk(reading, followlinks=False, onerror=_raise):
                for name in dirs + names:
                    mode = os.lstat(os.path.join(current, name)).st_mode
                    if not (stat.S_ISDIR(mode) or stat.S_ISREG(mode)):
                        return 'differs'
                for name in names:
                    full = Path(current) / name
                    found[full.relative_to(reading).as_posix()] = _sha_file(full)
            return 'ok' if found == want else 'differs'
        except FileNotFoundError:
            return 'differs'
        except OSError:
            raise Deferred('copy', folder) from None
        except (UnicodeError, ValueError, KeyError, TypeError, AttributeError, RecursionError):
            return 'differs'

    def make_copy(self, record: dict, source: Path, rows: list[dict], manifest: str) -> str:
        """Copy the version's files beside the record's request: `fixed`, `changed` or `unreadable-source`.

        Real copies, never links: each file is read without following a link
        and must match its manifest row while it is copied. A copy that cannot
        be written (a full disk, a read-only folder) is deferred, never a result.
        """
        rid = record['registration_id']
        target = self.copy(rid, record.get('root'))
        try:
            _mkdirs(target.parent)
            if os.path.lexists(target):
                shutil.rmtree(target) if target.is_dir() and not target.is_symlink() else os.unlink(target)
            tmp = target.parent / f'.tmp-{rid}-{secrets.token_hex(4)}'
            os.mkdir(tmp, 0o700)
        except OSError:
            raise Deferred('copy', target) from None
        try:
            reading = tmp / READING
            os.mkdir(reading, 0o700)
            try:
                root_fd = nofollow.open_root(source)
            except OSError:
                raise _SourceUnreadable from None
            try:
                for row in rows:
                    parts = row['path'].split('/')
                    folder = reading
                    for part in parts[:-1]:
                        folder = folder / part
                        if not os.path.lexists(folder):
                            os.mkdir(folder, 0o700)
                    try:
                        src = os.fdopen(nofollow.open_relative(root_fd, parts), 'rb')
                    except OSError:
                        raise _SourceUnreadable from None
                    digest, size = hashlib.sha256(), 0
                    with src, os.fdopen(os.open(folder / parts[-1], os.O_WRONLY | os.O_CREAT | os.O_EXCL
                                                | os.O_NOFOLLOW, 0o600), 'wb') as dst:
                        while True:
                            try:
                                chunk = src.read(1 << 20)
                            except OSError:
                                raise _SourceUnreadable from None
                            if not chunk:
                                break
                            digest.update(chunk)
                            size += len(chunk)
                            dst.write(chunk)
                    if digest.hexdigest() != row['sha256'] or size != row['bytes']:
                        raise _Changed
            finally:
                os.close(root_fd)
            _write_private(tmp / MANIFEST, manifest)
            _write_private(tmp / REQUEST, record['request'])
            os.rename(tmp, target)
            return 'fixed'
        except _Changed:
            shutil.rmtree(tmp, ignore_errors=True)
            return 'changed'
        except _SourceUnreadable:
            shutil.rmtree(tmp, ignore_errors=True)
            return 'unreadable-source'
        except OSError:
            shutil.rmtree(tmp, ignore_errors=True)
            raise Deferred('copy', target) from None

    def drop_copy(self, record: dict) -> None:
        shutil.rmtree(self.copy(record['registration_id'], record.get('root')), ignore_errors=True)

    # -- pages ------------------------------------------------------------

    def point(self, token: str, pointer: dict) -> bool:
        """Note which version and request the page's last hand-over registers; whether the note was written.

        The pointer is a side note for `--status`, never a condition of
        registering: nothing here stops a hand-over. A pointer of a later
        hand-over of the page (its `order`, which rises strictly with each
        hand-over) is not replaced by an earlier one that ends later; one that
        cannot be read is none (`pointer`), and when its lock cannot be had the
        note is written once without that comparison.
        """
        with contextlib.ExitStack() as stack:
            try:
                held = stack.enter_context(_flock(self.pages / f'.{token}.lock', POINT_SECONDS))
            except OSError:
                held = False
            current = self.pointer(token) if held else None
            if current and _order(current) > _order(pointer):
                return False
            try:
                _write_private(self.pages / f'{token}.json', json.dumps(pointer, ensure_ascii=False) + '\n')
                return True
            except OSError:
                return False

    def pointer(self, token: str) -> dict | None:
        """The page's pointer; one that is missing or cannot be read (gone, unreadable, empty, broken) is none."""
        try:
            data = json.loads(_read_bytes(self.pages / f'{token}.json').decode('utf-8'))
        except (OSError, UnicodeError, ValueError, RecursionError):
            return None
        return data if isinstance(data, dict) else None


def _raise(error):
    raise error


def _order(pointer: dict) -> int:
    """The page's hand-over a pointer belongs to (`hearting show`'s strictly rising `order`); 0 when unknown."""
    value = pointer.get('order')
    return value if isinstance(value, int) and not isinstance(value, bool) else 0


def _parse_record(raw: bytes, rid: str) -> dict | None:
    try:
        record = json.loads(raw.decode('utf-8'))
    except (UnicodeError, ValueError, RecursionError):
        return None
    ok = (isinstance(record, dict) and record.get('schema') == RECORD_SCHEMA and record.get('registration_id') == rid
          and record.get('state') in STATES and all(isinstance(record.get(k), str) for k in (
              'artifact_id', 'version_id', 'label', 'created_at', 'request', 'bundle_sha256')))
    return record if ok else None


# ---------------------------------------------------------------- one call

def _reply(stdout: bytes) -> dict | None:
    """The answer: exactly one non-empty line of JSON on stdout, within MAX_REPLY bytes."""
    if len(stdout) > MAX_REPLY:
        return None
    try:
        lines = [line for line in stdout.decode('utf-8').splitlines() if line.strip()]
        data = json.loads(lines[0]) if len(lines) == 1 else None
    except (UnicodeError, ValueError, RecursionError):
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
        reply = reply or {}
        # Cairn's `reason` code and, when it gives one, its one-line `detail`, as Cairn wrote them
        # (control characters out, one line, at most 300 characters); Hearting explains neither.
        return {'state': 'fix', 'reason': _clip(reply.get('reason'), 300), 'detail': _clip(reply.get('detail'), 300),
                'code': code}
    if code == 75:
        return {'state': 'pending', 'reason': 'busy', 'code': code}
    return {'state': 'pending', 'reason': 'error', 'code': code}


def call_environment(environ=None) -> dict[str, str]:
    """What the command gets: PATH, HOME, LANG, LC_*, TZ, TMPDIR, and the synthetic switch when the caller has it."""
    environ = os.environ if environ is None else environ
    return {key: value for key, value in environ.items()
            if key in PASSED_ENV or key.startswith('LC_') or key == SYNTHETIC_ENV}


def _run_once(setting: dict, request: Path, rid: str, timeout: float) -> dict:
    """One run. Its output goes to files, so a child it leaves holding them never stretches the limit."""
    argv = [shutil.which('node') or 'node', setting['cli_path'], 'register',
            '--root', setting['server_root'], '--request', str(request)]
    with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err:
        try:
            process = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=out, stderr=err, cwd=str(request.parent),
                                       start_new_session=True, env=call_environment())
        except OSError:
            return {'state': 'pending', 'reason': 'launch'}
        try:
            code = process.wait(timeout=max(0.5, timeout))
        except subprocess.TimeoutExpired:
            with contextlib.suppress(OSError):
                os.killpg(process.pid, signal.SIGKILL)
            with contextlib.suppress(subprocess.TimeoutExpired):
                process.wait(timeout=5)
            return {'state': 'pending', 'reason': 'timeout'}
        out.seek(0)
        return judge(code, out.read(MAX_REPLY + 1), rid)


def call(setting: dict, request: Path, rid: str, timeout: float) -> dict:
    """The command once, and `busy` up to twice more within `timeout`."""
    deadline = time.monotonic() + timeout
    pauses = list(BUSY_PAUSES)
    while True:
        result = _run_once(setting, request, rid, deadline - time.monotonic())
        if result.get('reason') != 'busy' or not pauses or deadline - time.monotonic() < pauses[0] + 0.5:
            return result
        time.sleep(pauses.pop(0))


# ---------------------------------------------------------------- one command's part

ANSWER_KEYS = ('reason', 'detail', 'note', 'code', 'status', 'sequence')


def outcome(record: dict, **extra) -> dict:
    """What the output shows of one registration.

    For a refusal `reason` is Cairn's code and `detail` Cairn's words. A
    record written before kept Hearting's word (`usage`, `rejected`) in
    `reason`, Cairn's code in `detail` and Cairn's words in `note`: read so.
    """
    if record.get('state') == 'fix' and record.get('reason') in FIX_REASONS:
        record = {**record, 'reason': record.get('detail'), 'detail': record.get('note')}
    keys = ('state', 'registration_id', 'artifact_id', 'version_id', 'attention_id', 'label', 'title', 'page',
            'attention', 'sequence', 'status', 'accepted_at', 'reason', 'detail', 'code')
    out = {k: record[k] for k in keys if record.get(k) is not None}
    out.update({k: v for k, v in extra.items() if v is not None})
    return out


class Turn:
    """The Cairn part of one `hearting show` or `--status`; nothing in it ever fails the command.

    Every step (this hand-over, what waits, reading a page's state) is one
    guarded boundary: whatever goes wrong becomes a line, and the links and
    the rest of the output stand. A hand-over's line comes only from the record
    of the version and request it worked out (`own`); `--status` reads the
    version the page's pointer names.
    """

    def __init__(self, state: Path, t=None):
        self.t = t or (lambda message, /, **fields: message)
        self.own: dict[str, dict] = {}         # this command's hand-overs: what each worked out and met; never kept
        self.shown: dict[str, dict | None] = {}
        self.retried: list[dict] = []
        self.deferred = 0                      # earlier ones' records or copies left as they were this time
        self.blocked: list[str] = []           # what could not be had for them (below the state folder)
        self.failed = None
        try:
            self.setting = load()
        except Exception as exc:  # noqa: BLE001 -- the setting check itself never fails the command
            self.setting = {'path': str(config_path()), 'state': 'invalid', 'problem': 'unreadable', 'key': '',
                            'error': type(exc).__name__}
        self.on = self.setting['state'] != 'absent'      # set up, even when unusable: no laptop copy over ssh
        self.store = Store(state, self.setting['server_root']) if self.setting['state'] == 'valid' else None

    # -- this hand-over ------------------------------------------------

    def hand_over(self, bundle: dict, root: Path, files: dict[str, int], asked: dict, show) -> None:
        """Register this hand-over's version first, then try once more what still waits."""
        if self.store is None:
            return
        token = bundle.get('token')
        facts = self.own[token] = {}
        self.shown.pop(token, None)
        try:
            self._hand_over(facts, bundle, root, files, asked or {}, show)
        except Deferred as exc:
            facts.update(reason='deferred-' + exc.what, blocked=self._where(exc.path))
        except OSError as exc:      # the state folder itself (a lock, a folder): left as it is
            facts.update(reason='deferred-record', blocked=self._where(exc.filename))
        except Exception as exc:  # noqa: BLE001 -- one line, never a failed hand-over
            facts.update(reason='deferred-error', error=type(exc).__name__)
        self.sweep(exclude={facts['rid']} if facts.get('rid') else ())

    def _where(self, path) -> str | None:
        """What could not be had, below the state folder (never an absolute path in the output)."""
        if not path:
            return None
        path = Path(os.fsdecode(path))
        try:
            return path.relative_to(self.store.base.parent).as_posix()
        except ValueError:
            return path.name

    def _hand_over(self, facts: dict, bundle, root, files, asked, show) -> None:
        store, t, token = self.store, self.t, bundle['token']
        source, entry = bundle['source'], bundle['entry']
        mark = {'root': store.key, 'order': bundle.get('order')}     # which hand-over of the page this is

        def unsent(reason: str) -> None:
            facts['unsent'] = reason
            store.point(token, {**mark, 'unsent': reason, **({'skipped': facts['skipped']} if 'skipped' in facts else {})})

        if index_page.is_scratch(os.path.join(source, entry), SCRATCH):
            return unsent('scratch')
        # Only what the entry page reaches goes: a folder's notes and records beside the page stay here.
        # When it reaches nothing, the page alone: never the whole folder.
        reached = files if bundle.get('page') else show.check_bundle(Path(source), entry, from_page=True)[2]
        reached = {rel: size for rel, size in reached.items() if rel in files}
        if entry not in files:
            return unsent('unreadable-source')
        reached.setdefault(entry, files[entry])
        facts['skipped'] = skipped = len(set(files) - set(reached))
        try:
            content = show.content_manifest(root, reached)
        except OSError:
            return unsent('unreadable-source')
        if content['bytes'] > MAX_BYTES:
            return unsent('too-large')
        sums = {row['path']: row['sha256'] for row in content['files']}
        # The page's ID fixed at its first hand-over (one place decides it for every way a page goes), and the
        # producer's ID once it is known: carried by a new request only, never mixed into any ID.
        artifact = show.page_artifact(bundle, sums.get(entry))
        artifact_id, producer = artifact['artifact_id'], _clip(artifact.get('producer_artifact_id'), 200)
        page = {k: v for k, v in (('name', _clip(bundle.get('name'), 120)), ('id', _clip(bundle.get('id'), 32))) if v}
        about = bundle.get('about') if isinstance(bundle.get('about'), dict) else {}
        where = show.provenance(source, entry, sums.get(entry), about)
        origin = {**{k: v for k, v in (where.get('source') or {}).items() if k in ('repository_id', 'root_id')},
                  **{k: v for k, v in (where.get('work') or {}).items() if k == 'campaign_id'}}
        version_id = content['version_id']
        kind = asked.get('ask') if asked.get('ask') in ASKS else 'new_result'
        project, work = placement(about, origin, t)
        attention = attention_id(project['id'], work['id'], artifact_id, kind)
        rid = registration_id(artifact_id, version_id, attention)
        facts.update(rid=rid, artifact_id=artifact_id, version_id=version_id, attention_id=attention)
        title = _clip(about.get('title'), 300) or bundle.get('name') or artifact_id
        sent = {'title': title, 'kind': asked.get('kind') if asked.get('kind') in KINDS else 'document',
                'reason': _clip(asked.get('reason'), 1000) or t('show.cairn.ask.' + kind)}
        # Compared only with what this call gave: the title, and `--kind` / `--reason` when passed.
        given = {'title': title, **{field: sent[field] for field in ('kind', 'reason') if asked.get(field)}}
        pointer = {**mark, 'registration_id': rid, 'artifact_id': artifact_id, 'version_id': version_id,
                   'skipped': skipped}
        store.point(token, pointer)      # first, when it can: `--status` names what the page's last hand-over registers
        with _flock(store.records / artifact_key(artifact_id) / '.lock', HOLD_SECONDS) as held:
            if not held:
                raise Deferred('lock', store.records / artifact_key(artifact_id) / '.lock')
            record = store.read(artifact_id, rid)
            if record is None:
                label, created_at = store.label_for(artifact_id, version_id)
                request = _dump(build_request(
                    self.setting, rid=rid, project=project, work=work,
                    artifact={'id': artifact_id, 'title': title, 'kind': sent['kind'],
                              **({'producer_artifact_id': producer} if producer else {})},
                    revision={'id': version_id, 'label': label, 'created_at': created_at},
                    attention={'id': attention, 'kind': kind, 'reason': sent['reason']},
                    entry=entry, include=[row['path'] for row in content['files'] if row['path'] != entry]))
                record = store.write({
                    'schema': RECORD_SCHEMA, 'registration_id': rid, 'root': store.key, 'artifact_id': artifact_id,
                    'version_id': version_id, 'attention_id': attention, 'attention': kind, 'label': label,
                    'created_at': created_at, 'title': title, 'request': request,
                    'bundle_sha256': content['bundle_sha256'], 'sent': sent, 'state': 'fixing', 'first_at': _utc(),
                    'tries': 0, **({'page': page} if page else {})}, fresh=True, wait=HOLD_SECONDS)
        kept = not_taken(record.get('sent') or {}, given)
        if kept:
            facts['not_taken'] = kept
            store.point(token, {**pointer, 'not_taken': kept})
        if record['state'] == 'accepted':       # received before: nothing is called
            return
        manifest = _dump({'schema': 'hearting-delivery-manifest/v1', 'bundle_rule': 'hearting-bundle/v1',
                          'artifact_id': artifact_id, 'version_id': version_id,
                          'bundle_sha256': content['bundle_sha256'], 'entry': entry, 'files': content['files'],
                          'bytes': content['bytes'], 'created_at': record['created_at'],
                          **({'page': record['page']} if isinstance(record.get('page'), dict) else {})})
        result = self._attempt(artifact_id, rid, CALL_SECONDS, wait=HOLD_SECONDS,
                               source=(Path(source), content['files'], manifest))
        if result and result.get('held'):
            facts['reason'] = 'held'
        elif result and result.get('state') == 'accepted' and not result.get('again'):
            facts['took'] = True        # this command's own call was received

    # -- one registration, once --------------------------------------------

    def _attempt(self, artifact_id: str, rid: str, timeout: float, *, wait: float = 0.0, source=None) -> dict | None:
        """Send one registration once (busy retries included), holding it; `source` re-makes a copy (a hand-over)."""
        store = self.store
        with store.hold(artifact_id, rid, wait=wait) as held:
            if not held:
                return {'held': True}
            record = store.read(artifact_id, rid)
            if record is None:
                return None
            if record['state'] == 'accepted':       # received through another command meanwhile
                store.drop_copy(record)
                return outcome(record, again=True)
            if source is None and record['state'] not in ('pending', 'fixing'):
                return None         # refused or no longer sendable: only handing it over again moves it
            status = store.check_copy(record)
            if status != 'ok' and source is not None:
                made = store.make_copy(record, *source)
                if made != 'fixed':
                    return outcome(store.write({**record, 'state': 'unsent',
                                                'reason': 'source-changed' if made == 'changed' else made}))
            elif status != 'ok':
                if record['state'] == 'fixing':
                    return None     # its hand-over is still making the copy, or stopped before: handing over again does
                return outcome(store.write({**record, 'state': 'unsent',
                                            'reason': 'copy-changed' if status == 'differs' else 'no-copy'}))
            if record['state'] != 'pending':
                record = store.write({**record, 'state': 'pending', 'reason': 'waiting'})
                if record['state'] != 'pending':
                    return outcome(record, again=True)
            result = call(self.setting, store.copy(rid) / REQUEST, rid, timeout)
            now = _utc()
            update = {k: v for k, v in record.items() if k not in ANSWER_KEYS}
            update.update(result, tries=int(record.get('tries') or 0) + 1, last_try_at=now)
            if result['state'] == 'accepted':
                update['accepted_at'] = now
            standing = store.write(update)
            if standing['state'] == 'accepted':     # the copy has done its work; the record and request stay
                store.drop_copy(standing)
            return outcome(standing, **({'again': True} if standing is not update else {}))

    # -- what still waits ------------------------------------------------

    def sweep(self, exclude=(), seconds: float | None = None) -> None:
        """This server root's registrations still waiting, least recently tried first, within `seconds` together."""
        if self.store is None:
            return
        try:
            self._sweep(set(exclude), SWEEP_SECONDS if seconds is None else seconds)
        except Deferred as exc:
            self._defer(exc.path)
        except OSError as exc:
            self._defer(exc.filename)
        except Exception as exc:  # noqa: BLE001 -- one line, never a failed command
            self.failed = type(exc).__name__

    def _defer(self, path) -> None:
        """An earlier registration's record or copy left as it was this time."""
        self.deferred += 1
        where = self._where(path)
        if where and where not in self.blocked:
            self.blocked.append(where)

    def _sweep(self, exclude: set, seconds: float) -> None:
        store = self.store
        if not store.base.is_dir():
            return
        self._tidy()
        waiting, have = [], set()
        for artifact in _names(store.records):
            if artifact.startswith('.'):
                continue
            try:
                names = _names(store.records / artifact / store.key)
            except Deferred as exc:
                self._defer(exc.path)       # a folder that cannot be listed is not taken as empty
                continue
            for name in names:
                if name.startswith('.') or not name.endswith('.json'):
                    continue
                rid = name[:-5]
                have.add(rid)
                if rid in exclude:      # this hand-over's own: its answer says what became of it
                    continue
                path = store.records / artifact / store.key / name
                try:
                    raw = _read_bytes(path)
                except FileNotFoundError:
                    continue
                except OSError:
                    self._defer(path)
                    continue
                record = _parse_record(raw, rid)
                if record is None:
                    try:
                        record = store.rebuild(rid)
                    except Deferred:
                        record = None
                    if record is None:
                        self._defer(path)       # broken and not rebuildable: left as it is
                        continue
                if record['state'] in ('pending', 'fixing'):
                    waiting.append((record.get('last_try_at') or record.get('first_at') or '', record['artifact_id'], rid))
        # A waiting copy whose record is gone or was never written: its request makes the record again.
        for rid in _names(store.pending):
            if rid.startswith('.') or rid in have or rid in exclude:
                continue
            try:
                record = store.rebuild(rid)
            except Deferred:
                record = None
            if record is None:
                if store.queued(rid):
                    self._defer(store.copy(rid))
                continue                # gone meanwhile: received through another command
            if record['state'] in ('pending', 'fixing'):
                waiting.append(('', record['artifact_id'], rid))
        deadline = time.monotonic() + seconds
        for _, artifact_id, rid in sorted(waiting):
            left = deadline - time.monotonic()
            if left < 3:
                break           # the rest waits for the next command
            try:
                result = self._attempt(artifact_id, rid, min(CALL_SECONDS, left))
            except Deferred as exc:
                self._defer(exc.path)
                continue
            except OSError as exc:
                self._defer(exc.filename)
                continue
            if result and not result.get('held'):
                self.retried.append(result)

    def _tidy(self) -> None:
        """A received one's copy at once, refused ones after seven days, half-made ones after one.

        Records and requests stay, and what still waits is never tidied.
        """
        now = time.time()

        def below(folder: Path, *, files: bool = False) -> list[Path]:
            try:
                return [folder / name for name in _names(folder)
                        if not name.startswith('.') or (files and name.startswith('.tmp-'))]
            except Deferred:
                return []

        for root in below(self.store.base / 'pending'):
            for folder in below(root, files=True):
                with contextlib.suppress(OSError):
                    if folder.name.startswith('.tmp-') and now - folder.lstat().st_mtime > HALF_MADE_SECONDS:
                        shutil.rmtree(folder)
        def done_with(path: Path, key: str) -> Path | None:
            """The copy to remove, read again from the record: received, or refused (or unsent) a week ago."""
            record = _parse_record(_read_bytes(path), path.stem) if path.suffix == '.json' else None
            if not record or record['state'] not in ('accepted', 'fix', 'unsent'):
                return None
            copy = self.store.copy(record['registration_id'], key)
            if not os.path.lexists(copy):
                return None
            return copy if record['state'] == 'accepted' or now - copy.lstat().st_mtime > REFUSED_COPY_SECONDS else None

        for artifact in below(self.store.records):
            for key in below(artifact):
                for path in below(key):
                    with contextlib.suppress(OSError, Deferred):
                        if done_with(path, key.name) is None:
                            continue
                        # Only when the registration's lock is free at once: a command handing it over again keeps it.
                        record = _parse_record(_read_bytes(path), path.stem)
                        with self.store.hold(record['artifact_id'], path.stem, key.name, wait=0) as held:
                            copy = done_with(path, key.name) if held else None
                            if copy is not None:
                                shutil.rmtree(copy) if copy.is_dir() and not copy.is_symlink() else os.unlink(copy)

    # -- what the output shows ---------------------------------------------

    def info(self, bundle: dict) -> dict | None:
        """The page's registration: this hand-over's own when it was handed over now, else what its pointer names."""
        if self.store is None:
            return None
        token = bundle.get('token')
        if token not in self.shown:
            facts = self.own.get(token)
            self.shown[token] = self._noted(self._answer(facts) if facts is not None else self._status(bundle))
        shown = self.shown[token]
        return dict(shown) if shown is not None else None

    def _noted(self, info: dict | None, earlier: bool = False) -> dict | None:
        """Hearting's own guidance for a refusal, apart from Cairn's `reason` and `detail`.

        "This page" only in the answer for the page handed over now; an earlier registration's says "that page".
        """
        if info and info.get('state') == 'fix':
            info = {**info, 'note': self.t('show.cairn.earlier.fix_note' if earlier else 'show.cairn.fix_note')}
        return info

    def _answer(self, facts: dict) -> dict:
        """This hand-over's line, only from the record of the version and request it worked out."""
        extra = {k: facts[k] for k in ('not_taken', 'skipped') if facts.get(k)}
        if facts.get('unsent'):         # nothing to send, known before any version: its own fact
            return {'state': 'unsent', 'reason': facts['unsent'], **extra}
        own = facts.get('reason')       # what stopped this hand-over itself, when something did
        cause = {k: facts[k] for k in ('blocked', 'error') if facts.get(k)}
        record = None
        if facts.get('rid'):
            try:
                record = self.store.read(facts['artifact_id'], facts['rid'])
            except Deferred as exc:
                own = own or 'deferred-' + exc.what
                cause.setdefault('blocked', self._where(exc.path))
            except OSError as exc:
                own = own or 'deferred-record'
                cause.setdefault('blocked', self._where(exc.filename))
            except Exception as exc:  # noqa: BLE001 -- reading a state never fails the command
                own = own or 'deferred-error'
                cause.setdefault('error', type(exc).__name__)
        cause = {k: v for k, v in cause.items() if v}
        # The one check before the line: the record shown is this hand-over's version and request, or none is.
        want = (facts.get('rid'), facts.get('version_id'), facts.get('attention_id'))
        mine = record is not None and None not in want and \
            (record.get('registration_id'), record.get('version_id'), record.get('attention_id')) == want
        if mine and record['state'] == 'accepted':      # received stays true whatever stopped this hand-over
            info = outcome(record, **extra)
            if not facts.get('took'):
                info['again'] = True
            return info
        if mine and record['state'] in ('fix', 'unsent') and not own:
            return outcome(record, **extra)
        # Not received (yet), or this hand-over could not do its work (an earlier refusal is not its answer):
        # its own version and request, and why.
        info = {k: v for k, v in outcome(record, **extra).items() if k not in ANSWER_KEYS} if mine else {
            **{key: facts[name] for key, name in (('registration_id', 'rid'), ('artifact_id', 'artifact_id'),
                                                  ('version_id', 'version_id'), ('attention_id', 'attention_id'))
               if facts.get(name)}, **extra}
        reason = own or (record.get('reason') if mine else None) or 'waiting'
        # In the queue only when its copy is there and its record does not say refused or unsent.
        queued = self.store.queued(facts.get('rid')) and not (mine and record['state'] in ('fix', 'unsent'))
        info.update(state='pending' if queued or reason == 'held' else 'deferred', reason=reason, **cause)
        return info

    def _status(self, bundle: dict) -> dict | None:
        """`--status`: the version the page's last recorded hand-over registers, read from its record."""
        store = self.store
        pointer = store.pointer(bundle.get('token'))     # none when it cannot be read: as when there is none
        if not pointer or pointer.get('root') != store.key:
            return None
        info = {k: pointer[k] for k in ('not_taken', 'skipped') if pointer.get(k)}
        # A later hand-over of the page left no record (no setting then, or nowhere to write): said in one line.
        # The page's hand-overs are told apart by their strictly rising `order`, never by a clock.
        if _order(pointer) and _order(pointer) < _order(bundle):
            info['stale'] = True
        if pointer.get('unsent'):
            return {'state': 'unsent', 'reason': pointer['unsent'], **info}
        rid = pointer.get('registration_id')
        try:
            record = store.read(pointer['artifact_id'], rid)
        except Deferred as exc:
            reason, cause = 'deferred-' + exc.what, {'blocked': self._where(exc.path)}
        except OSError as exc:
            reason, cause = 'deferred-record', {'blocked': self._where(exc.filename)}
        except Exception as exc:  # noqa: BLE001
            reason, cause = 'deferred-error', {'error': type(exc).__name__}
        else:
            if record is None:
                return {'state': 'unsent', 'reason': 'no-record', 'registration_id': rid, **info}
            info = outcome(record, **info)
            if record['state'] in ('pending', 'fixing'):
                if store.queued(rid):
                    info.update(state='pending', reason=record.get('reason') or 'waiting')
                else:
                    info.update(state='unsent', reason='no-copy')
            return info
        return {**info, 'state': 'pending' if store.queued(rid) else 'deferred', 'reason': reason,
                **{k: v for k, v in cause.items() if v}}

    def page_lines(self, bundle: dict) -> list[str]:
        info = self.info(bundle)
        if not info:
            return []
        lines = [line(info, self.t)]
        if info.get('stale'):
            lines.append(self.t('show.cairn.stale'))
        if info.get('skipped'):
            lines.append(self.t('show.cairn.skipped_one' if info['skipped'] == 1 else 'show.cairn.skipped',
                                count=info['skipped']))
        return [x for x in lines if x]

    def head_lines(self) -> list[str]:
        return [x for x in [setting_line(self.setting, self.t)] if x]

    def earlier(self) -> list[dict]:
        """Earlier registrations this command tried again, each with the page and version it belongs to."""
        items = [dict(r) for r in self.retried if r.get('state') in ('accepted', 'fix', 'pending', 'unsent')]
        names = [page_name(r) for r in items]
        for i, item in enumerate(items):        # two pages shown alike: told apart by their versions
            alike = [j for j, other in enumerate(items) if names[j] == names[i]
                     and other.get('artifact_id') != item.get('artifact_id')]
            item['page_name'] = names[i] + (f" ({str(item.get('version_id', ''))[:8]})" if alike else '')
        return items

    def tail_lines(self) -> list[str]:
        """After the pages: earlier registrations this command tried again, then what it could not read.

        The group's lines each name their page and version, and its count is
        their number; "this page" is never said here, whatever the result
        (received, refused, still waiting, not registered). Records or copies
        that could not be read or written, and a retry stopped on an error, are
        lines of their own: they are no result of a waiting registration.
        """
        t = self.t
        try:
            items = ['  ' + earlier_line(item, item['page_name'], t) for item in self.earlier()]
        except Exception:  # noqa: BLE001 -- a line that cannot be made is left out
            items = []
        lines = [t('show.cairn.earlier_one' if len(items) == 1 else 'show.cairn.earlier', count=len(items))] + items \
            if items else []
        if self.deferred:
            lines.append(t('show.cairn.deferred_one' if self.deferred == 1 else 'show.cairn.deferred',
                           count=self.deferred))
        if self.failed:
            lines.append(t('show.cairn.earlier.failed'))
        return lines

    def json(self) -> dict:
        """The `--json` field (nothing without a setting)."""
        if not self.on:
            return {}
        out = {'setting': self.setting['state'], 'path': self.setting['path']}
        if self.setting['state'] == 'invalid':
            out['problem'] = self.setting['problem']
            if self.setting.get('key'):
                out['key'] = self.setting['key']
        if self.store is not None:
            out['server_root_key'] = self.store.key
        try:
            retried = [self._noted({**{k: v for k, v in item.items() if k != 'page_name'}, 'page': item['page_name']},
                                   earlier=True) for item in self.earlier()]
        except Exception:  # noqa: BLE001
            retried = []
        out.update(retried=retried, deferred=self.deferred, **({'blocked': self.blocked} if self.blocked else {}),
                   **({'error': self.failed} if self.failed else {}))
        return {'cairn': out}


# ---------------------------------------------------------------- lines

def line(info: dict, t) -> str | None:
    """The one line a person reads about a registration, with its label and what this call could not change."""
    state = info.get('state')
    reason = info.get('reason')
    which = t('show.cairn.which', label=info['label']) if info.get('label') and state != 'accepted' else ''
    if state == 'accepted':
        text = t('show.cairn.already' if info.get('again') else 'show.cairn.accepted',
                 title=info.get('title') or info.get('artifact_id'), label=info.get('label') or '?',
                 sequence=info.get('sequence'))
    elif state == 'fix':
        # Cairn's words first when it gives some, its code after them; else the code (or what the exit says).
        code = reason or t('show.cairn.why.' + ('usage' if info.get('code') == 2 else 'rejected'))
        note = t('show.cairn.fix_note')
        text = t('show.cairn.refused_detail', which=which, detail=info['detail'], note=note, reason=code) \
            if info.get('detail') else t('show.cairn.refused', which=which, reason=code, note=note)
    elif state == 'unsent':
        text = t('show.cairn.unsent', which=which, reason=t('show.cairn.why.' + (
            reason if reason in UNSENT_REASONS else 'unreadable-source')))
    elif state in ('pending', 'fixing') and reason == 'held':
        # Another command holds it: what that command meets (maybe a refusal) decides, so no "tried again".
        text = t('show.cairn.held', which=which)
    elif state in ('pending', 'fixing', 'deferred'):
        why = t('show.cairn.why.' + (reason if reason in WAIT_REASONS else 'waiting'))
        text = t('show.cairn.pending' if state != 'deferred' else 'show.cairn.hand_again', which=which, reason=why)
    else:
        return None
    fields = [f for f in info.get('not_taken') or () if f in KEPT_FIELDS]
    if fields:
        text += ' · ' + t('show.cairn.not_taken', fields=', '.join(t('show.cairn.field.' + f) for f in fields))
    return text


def page_name(info: dict) -> str:
    """The page a registration belongs to, as `hearting show` heads its block (`name [id]`); else its title."""
    page = info.get('page') if isinstance(info.get('page'), dict) else {}
    name, pid = _clip(page.get('name'), 120), _clip(page.get('id'), 32)
    if name:
        return f'{name} [{pid}]' if pid else name
    return _clip(info.get('title'), 120) or _clip(info.get('artifact_id'), 120) or '?'


def earlier_line(info: dict, page: str, t) -> str | None:
    """The one line for an earlier registration tried again: its page, its version, and what came of it."""
    state = info.get('state')
    reason = info.get('reason')
    if state == 'accepted':
        what = t('show.cairn.earlier.accepted', sequence=info.get('sequence'))
    elif state == 'fix':
        code = reason or t('show.cairn.why.' + ('usage' if info.get('code') == 2 else 'rejected'))
        note = t('show.cairn.earlier.fix_note')
        what = t('show.cairn.earlier.refused_detail', detail=info['detail'], note=note, reason=code) \
            if info.get('detail') else t('show.cairn.earlier.refused', reason=code, note=note)
    elif state == 'unsent':
        what = t('show.cairn.earlier.unsent', reason=t('show.cairn.why.' + (
            reason if reason in UNSENT_REASONS else 'unreadable-source')))
    elif state in ('pending', 'fixing', 'deferred'):
        what = t('show.cairn.earlier.pending', reason=t('show.cairn.why.' + (
            reason if reason in WAIT_REASONS else 'waiting')))
    else:
        return None
    return t('show.cairn.earlier.item', page=page, label=info.get('label') or '?', what=what)


def setting_line(setting: dict, t) -> str | None:
    if setting.get('state') != 'invalid':
        return None
    detail = t('show.cairn.problem.' + setting['problem'], key=setting.get('key') or '')
    return t('show.cairn.config', path=setting['path'], detail=detail)


def retry_waiting() -> None:
    """The entrance refresh worker's turn: what waits, tried once more in this environment's own state folder."""
    Turn(show_state()).sweep()
