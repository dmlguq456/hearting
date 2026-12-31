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
is guessed, nothing is registered, and what waits is left as it is; the line
says so when the laptop copy is not made either because the file does not tell.

`"laptop_copy": "keep"` in the same file, for either way below, keeps the laptop
copy over ssh and its one-page list exactly as they are without the file, and
the registration comes after them: the link lines are printed first and neither
one's failure stops the other. It counts in every file that reads as a JSON
object, also one that cannot be used otherwise. Any other value is a setting
error. On the person's own computer nothing is copied, so it changes nothing.

`hearting connect cairn` writes the other form of the first way:
`{"schema_version": 1, "cairn_command": "<absolute path of `cairn`>",
"server_root": "<what `cairn contracts` answers>"}`. Then the call is
`<cairn_command> register --request <file>`; records and waiting copies are
still kept by `server_root`, so what an earlier `cli_path` setting of the same
folder received stays received. This form may hold `blocked_folders`, unused:
nothing leaves this host, and they stay for the way that sends elsewhere. Connecting ends with two looks at Cairn: a
trial (`"synthetic": true`) is registered and then asked for with `listed`
(`cairn.listed/v1`). Cairn takes the trial away by itself.

On a host without a Cairn server the same file names a shared folder instead,
Cairn's inbox: `{"schema_version": 1, "inbox_path": "<absolute folder>",
"host": "<this host's name, [a-z0-9-]{1,40}>", "blocked_folders":
["<absolute folder>", ...]}` (`blocked_folders` may be left out: none). Both
ways in one file is a setting error. Everything below stays the same but the
call itself (`Inbox`): the waiting copy is placed in the inbox, the command
returns at once with the registration waiting, and the next `hearting show`,
`--status` or refresh worker reads the answer Cairn wrote there, judged like
the command's. Through an inbox only, the host's name is part of the
registration ID, of an artifact ID made from a path alone, and of the version
label in the request (`v2 · <host>`), since several hosts share one Cairn. A
version with a file under a blocked folder is not placed, nor one whose request
has words from a metadata file there, nor, with folders to block, a page made in
a temporary folder that was not called from a project; what was placed before
its folder was
blocked keeps its answer and says so. `hearting show` prints the links before
it touches the inbox, and no command waits for the shared folder longer than
INBOX_SECONDS in all.

On a host with neither, the same file names another registered server whose own
setting names its Cairn: `{"schema_version": 1, "cairn_server": "<name in
compute-hosts.yaml>"}`, with `blocked_folders` as for the inbox. The waiting
copy goes to that server's Hearting (`arrive`) in one ssh call (`CairnServer`),
which runs the command above there and gives its answer back. The host's name is
in the same IDs and label as through an inbox, for the same reason.

What goes: the files the entry page reaches through its references, plus files
named by reached scripts in a folder hand-over. Without an HTML entry in the
folder, the whole file bundle goes. Files left out are counted in the output,
which names them when they were copied to the laptop. The selected files go as
one version (`content_manifest`'s bundle hash of that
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
result by default; `--reason`, with `attention.stated` saying whether the line
sent is that one or the default; `--kind`, a document by default). The attention
ID follows (project, work, artifact, kind) and stays across versions; the
registration ID follows (artifact, version, attention). A page whose path names
no artifact root (in a temporary folder such as `/tmp`, a raw-data folder, any
folder outside one) goes under the project `hearting show` was called from when
that project's artifact root has an identity: its repository ID, also in
`origin`, and its name. Otherwise the project is named from the page's path as
before (a temporary folder names none, so the calling project's name stands)
and its ID is made from that name.

Beside these, and in no ID: what was done (`revision.summary`: `--summary`, the
page's own description, its cycle's title, or nothing); the IDs of the
original's repository, root, campaign (else its key) and cycle, and the laptop
list chip's campaign short name and item, each on one line (`origin`, never
a path); and when and how it was handed over (`handed_over`), with the laptop
copy's result when this host both copies and registers itself. That is why the
copy comes first: a request keeps its first words, also when it is sent again.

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
arrived on the laptop: only `--status` says where the laptop is, from what Cairn
answers to one question (`ask_reached`, `cairn.reached/v1`).

Hand-overs from before the setting go the same way later (`hearting show
--earlier`): `foresee` works a registration out by the code that makes it and
writes nothing, `standing` reads the one a page's last hand-over already has,
and `resend` sends a waiting request again word for word.

A request that said the laptop did not get the page keeps saying so. When the
laptop copy arrives later, `arrive` tells this host's Cairn once with the
separate command `arrival` (`cairn.handed-arrival/v1`, matched by the
registration ID alone; `source_changed` in it when the laptop got other content
than Cairn holds) and notes on the record that it did; refused or not
answered, a later command tells it again. An inbox takes no such notice.

A page whose folder has no repository ID yet goes under an ID made from the
project's name, and its record keeps which folder that was (`folder`: its real
path and inode). Once a page goes with an ID, `name_earlier` tells Cairn that ID
for the earlier registrations whose very folder, still in its place, has it now,
with the command `origin` (`cairn.registration-origin/v1`), once each: the
record notes that it did or was refused; not answered, a later hand-over tells
it. Cairn never replaces an ID, so nothing is guessed: another folder in that
place, or a record without `folder` (made before this was kept), is left alone.
An inbox takes none of it.

A question may say which handed pages it is about (`questions ask --about`).
How it stands (asked, answered, withdrawn) then goes to Cairn with the command
`told` (`cairn.told/v1`), one for each registration, each time the whole of it
(`told`, a process of its own that `human_wait_state` starts). It goes only
when `contracts` names it and Cairn has received the page, and never through an
inbox. It checks nothing off there: that is the person's alone.
"""
from __future__ import annotations

import calendar
import contextlib
import errno
import fcntl
import hashlib
import json
import mmap
import os
import pickle
import re
import secrets
import select
import shutil
import signal
import stat
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import artifact_nofollow as nofollow  # noqa: E402
import delivery_index as index_page  # noqa: E402
from detached_lifetime import bind as end_with_test  # noqa: E402
from node_lookup import find_node  # noqa: E402

SCHEMA = 'cairn.instant-registration/v1'
ARRIVAL_SCHEMA = 'cairn.handed-arrival/v1'
ORIGIN_SCHEMA = 'cairn.registration-origin/v1'
CONTRACTS_SCHEMA = 'cairn.contracts/v1'     # the answer's schema; `cairn contracts` itself takes no request
LISTED_SCHEMA = 'cairn.listed/v1'
REACHED_SCHEMA = 'cairn.reached/v1'
TOLD_SCHEMA = 'cairn.told/v1'
COMMANDS = {SCHEMA: 'register', ARRIVAL_SCHEMA: 'arrival', ORIGIN_SCHEMA: 'origin',     # what each request is for
            CONTRACTS_SCHEMA: 'contracts', LISTED_SCHEMA: 'listed', REACHED_SCHEMA: 'reached', TOLD_SCHEMA: 'told'}
# The keys that say which way a setting goes; any other key is the person's and stays when the way is written again.
WAY_KEYS = ('cairn_command', 'cli_path', 'server_root', 'inbox_path', 'host', 'cairn_server')
CONTRACTS_SECONDS = 10.0
ON_SECONDS = 120.0                          # `cairn on` may have to bring the screen and its data up
FIND_SECONDS = 15.0                         # asking another server's Cairn, the ssh line included
TRIAL_SECONDS = 60.0                        # the trial's copy to another server, its registration there included
TRIAL_KEY = 'hearting-connect-check'        # the trial's own project
REACHED_SECONDS = 4.0                       # `--status` waits no longer to learn what reached the laptop
REACHED_MAX = 100                           # registrations in one `reached` question
TOLD_SECONDS = 10.0                         # how one question stands, told of one page, its busy retries included
TELLING_SECONDS = 120                       # the process that tells (`told`) ends by then, whatever it waits for
MAX_ANSWER = 200                            # characters of an answer that go to Cairn
APP_ON_SECONDS = 600                        # the laptop's Cairn app counts as on when it asked this recently
RECORD_SCHEMA = 'hearting-cairn-registration/v1'
KINDS = ('document', 'drawing', 'research', 'design', 'image', 'logo', 'screenshot', 'report', 'data', 'other')
ASKS = ('review', 'select', 'approve')
STATES = ('fixing', 'pending', 'accepted', 'fix', 'unsent')
# Cairn's identifier rule (work-index): 1-200 of these characters.
ID_RE = re.compile(r'[A-Za-z0-9가-힣][A-Za-z0-9가-힣._:@/+~-]{0,199}')
REQUEST, MANIFEST, READING = 'hearting-request.json', 'hearting-manifest.json', 'reading'
MAX_BYTES = 1 << 30
MAX_REPLY = 64 << 10                        # the answer is one line; more is not read
CALL_SECONDS = 30.0                         # one registration, its busy retries included
ARRIVAL_SECONDS = 10.0                      # one arrival notice, its busy retries included
ORIGIN_SECONDS = 10.0                       # every earlier registration told its repository, together
SWEEP_SECONDS = 20.0                        # every earlier waiting registration, together
HOLD_SECONDS = 10.0                         # how long a hand-over waits while another command sends the same one
POINT_SECONDS = 1.0                         # how long a page's pointer note waits for its lock (a side note)
BUSY_PAUSES = (0.5, 1.5)                    # `busy` is tried this many more times at once
REFUSED_COPY_SECONDS = 7 * 86400            # a refused (or no longer matching) copy is kept this long
HALF_MADE_SECONDS = 86400                   # a copy a killed command left half made
PASSED_ENV = ('PATH', 'HOME', 'LANG', 'TZ', 'TMPDIR')
SYNTHETIC_ENV = 'CAIRN_WORK_HOME_ALLOW_SYNTHETIC'
# Cairn's inbox on a shared folder (`Inbox`): the names and forms of its contract.
INBOX_SCHEMA, BUNDLE_SCHEMA, RESULT_SCHEMA = 'cairn.nas-inbox/v1', 'cairn.nas-inbox-bundle/v1', 'cairn.nas-inbox-result/v1'
INBOX_KEYS = ('inbox_path', 'host', 'blocked_folders')
HOST_RE = re.compile(r'[a-z0-9-]{1,40}')
ENVELOPE, ENCODING = 'hearting-inbox.json', 'plain'
MAX_INBOX_FILE = 256 << 10                  # inbox.json or a result, written by another program; more is not read
MAX_LABEL = 60                              # Cairn's limit for a version label
MAX_NAMED = 5                                # files of a folder of documents named in the person's one line
INBOX_SECONDS = 10.0                        # one command's whole wait for the shared folder, everything it does there
RESULT_LATE_SECONDS = 120.0                 # a shared folder may show a result this much later than it was written
# Cairn on another registered server (`CairnServer`): the waiting copy as a tar on standard input, one answer line back.
ARRIVE_COMMAND = 'PATH="$HOME/.local/bin:$PATH"; export PATH; exec hearting run cairn_register __arrive'
ANSWER = 'hearting-cairn-answer: '
IDLE_SECONDS = 120                          # the receiving server gives up a copy when nothing more comes for this long
# A copy's call has no limit of its own while bytes go. It ends once ssh took none and no answer came for this long: the
# command there stands still behind a live connection. ssh holds about 2 MB on the way, so its tail needs only 4 KB/s.
STILL_SECONDS = 600
KEEP_ALIVE = ('-o', 'ServerAliveInterval=15', '-o', 'ServerAliveCountMax=4')    # a line that died ends the call
MAX_LISTS = 64 << 20                        # an arriving request or manifest; more is not read
# Why a call to that server came to nothing, by `peer_servers`' names and words.
CALL_REASONS = frozenset({'server-unreachable', 'server-no-answer', 'connection-lost', 'ssh-not-open',
                          'ssh-host-key-unknown', 'no-hearting-there', 'server-answer-unreadable'})
# With one of these the server takes nothing now: this command sends it no more.
AWAY_REASONS = CALL_REASONS | {'hearting-too-old', 'server-no-cairn'}
GOING_ON = ('inbox-placing', 'server-sending')      # it goes on in the background: no "tried again"
# Reasons a registration waits, is refused or is not made; each has a line in the catalog.
WAIT_REASONS = frozenset({'waiting', 'busy', 'error', 'launch', 'timeout', 'unreadable', 'mismatch', 'held',
                          'deferred-record', 'deferred-copy', 'deferred-lock', 'deferred-error',
                          'inbox-waiting', 'inbox-missing', 'inbox-other', 'inbox-unreadable', 'inbox-paused',
                          'inbox-no-plain', 'inbox-write', 'inbox-stalled', 'inbox-placing', 'inbox-unread',
                          'server-sending', 'server-refused-copy'}) | AWAY_REASONS
# A refusal keeps Cairn's own code in `reason`; these two words name exit 2 and 4 when it gives none
# (and were the `reason` of a refusal recorded before).
FIX_REASONS = frozenset({'usage', 'rejected'})
# `scratch` is read only: a pointer from when pages in temporary folders were not registered.
UNSENT_REASONS = frozenset({'scratch', 'too-large', 'unreadable-source', 'source-changed', 'copy-changed',
                            'no-record', 'no-copy', 'blocked-folder', 'unknown-id', 'unknown-caller'})
KEPT_FIELDS = ('reason', 'kind', 'title', 'summary')    # a value given again that the kept request does not carry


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
    if isinstance(data, dict) and data.get('laptop_copy') == 'keep':
        out['laptop_copy'] = 'keep'         # said with a setting that is otherwise unusable too
    version = data.get('schema_version') if isinstance(data, dict) else None
    if not isinstance(data, dict) or version != 1 or isinstance(version, bool):
        return bad('schema')
    server = 'cairn_server' in data
    command = 'cairn_command' in data
    # `blocked_folders` goes with an inbox or another server, and is kept unused beside `cairn_command`.
    inbox = any(key in data for key in INBOX_KEYS[:2 if server or command else 3])
    if server + inbox + (command or 'cli_path' in data or 'server_root' in data) > 1 or command and 'cli_path' in data:
        return bad('both')
    local = ('cairn_command' if command else 'cli_path', 'server_root')
    for key in ('cairn_server',) if server else ('inbox_path',) if inbox else local:
        value = data.get(key)
        if not isinstance(value, str) or not value.strip():
            return bad('missing', key)
        if not server and not _absolute(value):
            return bad('relative', key)
    synthetic = data.get('synthetic', False)
    if server or inbox:
        if server:
            own, others = _peer_servers().servers()
            if data['cairn_server'] not in others:
                return bad('cairn-server', 'cairn_server')
            way = {'cairn_server': data['cairn_server'], 'host': _own_name(own)}
        else:
            way = {'inbox_path': data['inbox_path'], 'host': data.get('host')}
        blocked = data.get('blocked_folders', [])
        if not isinstance(way['host'], str) or not HOST_RE.fullmatch(way['host']):
            return bad('host', 'host')
        if not _folders(blocked):
            return bad('blocked', 'blocked_folders')
        way['blocked_folders'] = blocked
    elif command:
        if not _folders(data.get('blocked_folders', [])):
            return bad('blocked', 'blocked_folders')
        if not _runnable(data['cairn_command']):
            return bad('command-missing', 'cairn_command')
        way = {'cairn_command': data['cairn_command'], 'server_root': data['server_root'],
               **({'blocked_folders': data['blocked_folders']} if 'blocked_folders' in data else {})}
    elif not os.path.isfile(data['cli_path']):
        return bad('cli-missing', 'cli_path')
    else:
        way = {'cli_path': data['cli_path'], 'server_root': data['server_root']}
    if not isinstance(synthetic, bool):
        return bad('synthetic', 'synthetic')
    if 'laptop_copy' in data and 'laptop_copy' not in out:
        return bad('laptop-copy', 'laptop_copy')
    return {**out, 'state': 'valid', **way, 'synthetic': synthetic}


def _peer_servers():
    import peer_servers         # only a host whose setting names another server needs it
    return peer_servers


def _own_name(own: str) -> str:
    """This host's name in IDs and labels: its name among the registered servers, else the system's."""
    return re.sub(r'[^a-z0-9-]+', '-', (own or os.uname().nodename).lower())[:40]


def _absolute(value: str) -> bool:
    return os.path.isabs(value) and not any(c in value for c in '\0\n\r')


def _folders(value) -> bool:
    return isinstance(value, list) and all(isinstance(folder, str) and _absolute(folder) for folder in value)


def _runnable(path: str) -> bool:
    return os.path.isfile(path) and os.access(path, os.X_OK)


PROBLEMS_EN = {
    'not-file': 'not a regular file', 'json': 'not valid JSON', 'unreadable': 'cannot be read',
    'schema': 'needs a JSON object with "schema_version": 1', 'missing': '"{key}" is missing',
    'relative': '"{key}" must be an absolute path', 'cli-missing': '"cli_path" is not a file',
    'command-missing': '"cairn_command" is not a command that can be run',
    'synthetic': '"synthetic" must be true or false',
    'laptop-copy': '"laptop_copy" must be "keep" (or left out)',
    'both': 'names more than one way: a Cairn server on this host ("cairn_command" or "cli_path", "server_root"), an inbox '
            '("inbox_path", "host") or another server ("cairn_server"), or has "blocked_folders" with "cli_path"; keep one',
    'cairn-server': '"cairn_server" must be the name of another server in compute-hosts.yaml',
    'host': '"host" must be 1 to 40 of a-z, 0-9 and "-"', 'blocked': '"blocked_folders" must be a list of absolute paths',
}


def validate_user_config() -> dict:
    """`harness config status` reading for the optional cairn-register.json."""
    setting = load()
    if setting['state'] == 'absent':
        return {'status': 'absent', 'ok': True, 'path': setting['path'],
                'detail': 'optional; without it `hearting show` registers nothing on Cairn'}
    keep = 'laptop_copy' in setting
    if setting['state'] == 'invalid':
        return {'status': 'invalid', 'ok': False, 'path': setting['path'],
                'detail': PROBLEMS_EN[setting['problem']].format(key=setting['key']) + '; fix or remove it'
                + ('; laptop copy over ssh kept' if keep else '')}
    copy = 'laptop copy over ssh kept' if keep else 'no laptop copy over ssh'
    if 'cairn_server' in setting:
        detail = (f"registers over ssh on {setting['cairn_server']}'s Cairn as {setting['host']}; blocked folders: "
                  f"{', '.join(setting['blocked_folders']) or 'none'}; {copy}")
    elif 'inbox_path' in setting:
        look = Inbox(setting).look()
        now = 'not usable now: ' + look['problem'] if 'problem' in look else \
            'an inbox now' + (f"; paused: {look['paused']}" if 'paused' in look else '')
        detail = (f"hands pages to the inbox {setting['inbox_path']} as {setting['host']} ({now}); blocked folders: "
                  f"{', '.join(setting['blocked_folders']) or 'none'}; {copy}")
    else:
        through = setting.get('cairn_command') or setting['cli_path']
        detail = f"registers through {through} into {setting['server_root']}; {copy}"
        if setting.get('blocked_folders'):
            detail += f"; blocked folders kept, not used here: {', '.join(setting['blocked_folders'])}"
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


def inbox_key(host: str) -> str:
    """The same for an inbox: by this host's name, not the folder, so what waits follows the setting to a new folder."""
    return 'inbox_' + _h('inbox\n' + host, 16)


def server_key(name: str) -> str:
    """The same for another server's Cairn: by that server's name."""
    return 'server_' + _h('cairn-server\n' + name, 16)


def artifact_key(artifact_id: str) -> str:
    return 'art_' + _h('artifact\n' + artifact_id, 24)


def registration_id(artifact_id: str, version_id: str, attention: str, host: str = '') -> str:
    """One per (artifact, version, attention), and per host on a Cairn elsewhere (`host`): never per attempt.

    Two hosts' requests for the same page differ in words (label, first-seen
    time), so under one ID Cairn would refuse the second as a conflict.
    """
    return 'hreg_' + _h(f'{artifact_id}\n{version_id}\n{attention}' + (f'\nhost:{host}' if host else ''))


def sent_label(label: str, host: str = '') -> str:
    """The version label in the request: each host counts its own, so on a Cairn elsewhere it names the host.

    The record and everything shown here keep the bare label.
    """
    return f'{label} · {host}'[:MAX_LABEL] if host else label


def bare_label(label):
    """The record's label back from a request's."""
    return label.partition(' · ')[0] if isinstance(label, str) else label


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


def summary_text(value) -> str | None:
    """What was done, on one line, within Cairn's limit (counted in UTF-16 units there)."""
    text = _clip(value, index_page.MAX_SUMMARY)
    return text and text.encode('utf-16-le')[:2 * index_page.MAX_SUMMARY].decode('utf-16-le', 'ignore')


def origin_of(where: dict, about: dict) -> dict:
    """The IDs of what the original belongs to, as far as they are known (`provenance`, `about`); never a path."""
    source, work = where.get('source') or {}, where.get('work') or {}
    ids = {'repository_id': source.get('repository_id'), 'root_id': source.get('root_id'),
           'campaign_id': work.get('campaign_id') or about.get('campaign_id'), 'cycle_id': work.get('cycle_id')}
    out = {key: value for key, value in ids.items() if isinstance(value, str) and ID_RE.fullmatch(value)}
    key = _clip(about.get('campaign_key'), 200)
    if 'campaign_id' not in out and key:
        out['campaign_key'] = key
    front, item = index_page.chip_pieces(about)
    for field, value in (('campaign_short', front), ('item', item)):
        clipped = _clip(value, 200)
        if clipped:
            out[field] = clipped
    return out


def handed_over(bundle: dict, not_sent: int = 0, *, laptop: bool = True, earlier: bool | None = None,
                source_changed: bool | None = None) -> dict:
    """How the page was handed to the person, from its record in `bundles.json`; what is not known is left out.

    `laptop` is the copy's result: arrived, or missing whatever the cause, with
    the hash of what the laptop was sent. That is the whole handed folder, so
    it may differ from the registered version of an unchanged source: the two
    are never compared. `earlier` and `source_changed` are for a hand-over of
    the past registered later.
    """
    copy = bundle.get('laptop') if laptop and isinstance(bundle.get('laptop'), dict) else None
    out = {'at': _utc(int(bundle['updated'] * 1000)), 'earlier': earlier, 'source_changed': source_changed,
           'not_sent_files': not_sent or None}
    if copy:
        out['laptop'] = {'state': 'arrived' if copy.get('state') == 'arrived' else 'missing',
                         **({'version_id': copy['version_id']} if copy.get('version_id') else {}),
                         'at': _utc(int((copy.get('t') or bundle['updated']) * 1000))}
    return {key: value for key, value in out.items() if value is not None}


def build_request(setting: dict, *, rid: str, project: dict, work: dict, artifact: dict, revision: dict,
                  attention: dict, origin: dict, handed: dict, entry: str, include: list[str]) -> dict:
    return {
        'schema': SCHEMA, 'registration_id': rid, 'synthetic': setting.get('synthetic') is True,
        'project': project, 'work': work, 'artifact': artifact, 'revision': revision, 'attention': attention,
        **({'origin': origin} if origin else {}), 'handed': handed,
        'reading': {'root': READING, 'entry': entry, 'include': include},
    }


def not_taken(sent: dict, given: dict) -> list[str]:
    """This call's values that differ from the request kept for the same registration."""
    return [field for field in KEPT_FIELDS if sent and field in given and given[field] != sent.get(field)]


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
    """An exclusive lock on `path`, waited for at most `wait` seconds. Yields its descriptor in a tuple, or `()`."""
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
                    yield ()
                    return
                time.sleep(0.05)
        yield (fd,)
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

    def __init__(self, state: Path, server_root: str = '', host: str = '', dry: bool = False, server: str = ''):
        self.base = Path(state) / 'cairn'
        self.host = host                                # for a Cairn elsewhere: this host's name, else empty
        self.dry = dry                                  # records are only read: one made again is not written
        self.key = server_key(server) if server else inbox_key(host) if host else root_key(server_root)
        self.records = self.base / 'records'
        self.pending = self.base / 'pending' / self.key
        self.pages = self.base / 'pages'
        self._held: dict[tuple[str, str], tuple] = {}   # registrations this command holds now, each with its lock

    def record_path(self, artifact_id: str, rid: str, key: str | None = None) -> Path:
        return self.records / artifact_key(artifact_id) / (key or self.key) / f'{rid}.json'

    def copy(self, rid: str, key: str | None = None) -> Path:
        return self.base / 'pending' / (key or self.key) / rid

    @contextlib.contextmanager
    def hold(self, artifact_id: str, rid: str, key: str | None = None, wait: float = 0.0):
        """The registration's lock, at most `wait` seconds; held again freely by this command. Yields whether held."""
        mark = (key or self.key, rid)
        if mark in self._held:
            yield self._held[mark]
            return
        lock = self.record_path(artifact_id, rid, key).parent / f'.{rid}.lock'
        with _flock(lock, wait) as held:
            if held:
                self._held[mark] = held
            try:
                yield held
            finally:
                if held:
                    self._held.pop(mark, None)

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
        if self.dry:
            return record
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
            host = self.host if key in (None, self.key) else ''
            if request['registration_id'] != rid or registration_id(artifact_id, version_id, attention, host) != rid:
                return None
            record = {
                'schema': RECORD_SCHEMA, 'registration_id': rid, 'root': key or self.key,
                'artifact_id': artifact_id, 'version_id': version_id,
                'attention_id': attention, 'attention': request['attention']['kind'],
                'label': bare_label(request['revision']['label']), 'created_at': request['revision']['created_at'],
                'title': request['artifact']['title'], 'request': text,
                'bundle_sha256': _listing_hash(manifest['files']),
                'sent': {'title': request['artifact']['title'], 'kind': request['artifact']['kind'],
                         'reason': request['attention']['reason'], 'summary': request['revision'].get('summary')},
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

    def named_by(self, artifact_id: str) -> list | None:
        """The files the artifact's ID was read from, as its newest record that knows them notes; None without one."""
        folder, known = self.records / artifact_key(artifact_id) / self.key, []
        for name in _names(folder):
            if name.endswith('.json') and not name.startswith('.'):
                record = self.read(artifact_id, name[:-5])
                if record and record.get('named_by'):
                    known.append((record['created_at'], record['named_by']))
        return max(known)[1] if known else None

    def received_also(self, record: dict):
        """The other requests Cairn received this record's version under."""
        for name in _names(self.records / artifact_key(record['artifact_id']) / self.key):
            if name.endswith('.json') and not name.startswith('.') and name[:-5] != record['registration_id']:
                other = self.read(record['artifact_id'], name[:-5])
                if other and other['version_id'] == record['version_id'] and other['state'] == 'accepted':
                    yield other

    def received_before(self, record: dict) -> bool:
        """Whether Cairn also received this record's version under another request."""
        return any(self.received_also(record))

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


def _run_once(setting: dict, request: Path | None, rid: str, timeout: float, command: str = 'register', judge=judge,
              env: dict | None = None) -> dict:
    """One run. Its output goes to files, so a child it leaves holding them never stretches the limit."""
    deadline = time.monotonic() + timeout
    env = call_environment() if env is None else env
    with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err:
        try:
            if 'cairn_command' in setting:     # the command knows its Node and its data folder itself
                argv = [setting['cairn_command'], command]
            else:
                node = find_node(probe=False, probe_env=env, probe_timeout=min(5, max(0, timeout - 0.5)))
                argv = [node or 'node', setting['cli_path'], command, '--root', setting['server_root']]
            if request is not None:
                argv += ['--request', str(request)]
            process = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=out, stderr=err,
                                       cwd=str(request.parent) if request is not None else None,
                                       start_new_session=True, env=env)
        except OSError:
            return {'state': 'pending', 'reason': 'launch'}
        try:
            code = process.wait(timeout=max(0.5, deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            with contextlib.suppress(OSError):
                os.killpg(process.pid, signal.SIGKILL)
            with contextlib.suppress(subprocess.TimeoutExpired):
                process.wait(timeout=5)
            return {'state': 'pending', 'reason': 'timeout'}
        out.seek(0)
        return judge(code, out.read(MAX_REPLY + 1), rid)


def call(setting: dict, request: Path | None, rid: str, timeout: float, command: str = 'register', judge=judge,
         env: dict | None = None) -> dict:
    """The command once, and `busy` up to twice more within `timeout`."""
    deadline = time.monotonic() + timeout
    pauses = list(BUSY_PAUSES)
    while True:
        result = _run_once(setting, request, rid, deadline - time.monotonic(), command, judge, env)
        if result.get('reason') != 'busy' or not pauses or deadline - time.monotonic() < pauses[0] + 0.5:
            return result
        time.sleep(pauses.pop(0))


# ---------------------------------------------------------------- Cairn's inbox on a shared folder

FOLDER_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
# An absolute path in another program's words, also after `:` or in a `file:` address; not in a web address.
PATH_RE = re.compile(r'(?:file:/+|(?<![\w.~/:\-])/+|(?<=:)/(?!/))[^\s\'"‘’“”<>|()\[\]{},;]+')


def _without_paths(text: str) -> str:
    """Another program's words for a person: an absolute path keeps only its last name."""
    return PATH_RE.sub(lambda match: '…/' + match.group().rstrip('/').rsplit('/', 1)[-1], text)


def _judge_told(code: int, reply, rid: str) -> dict:
    """`judge` for an answer that came from another host: its absolute paths are left out."""
    if not isinstance(reply, dict):
        return judge(code, b'', rid)
    said = {key: _without_paths(value) if isinstance(value, str) else value for key, value in reply.items()
            if key in ('ok', 'status', 'registration_id', 'sequence', 'reason', 'detail')
            and isinstance(value, (str, int))}
    return judge(code, json.dumps(said).encode('ascii'), rid)


def _open_mode(fd: int, mode: int) -> None:
    """Readable by the other host's user whatever this command's umask is."""
    now = stat.S_IMODE(os.fstat(fd).st_mode)
    if now & 0o777 != mode:
        os.fchmod(fd, now & ~0o777 | mode)


def _sync_folder(fd: int) -> None:
    try:
        os.fsync(fd)
    except OSError as exc:
        if exc.errno not in (errno.EINVAL, errno.ENOTSUP):      # a file system that cannot sync a folder
            raise


def _make_folder(name: str, parent: int) -> None:
    os.mkdir(name, 0o755, dir_fd=parent)
    fd = os.open(name, FOLDER_FLAGS, dir_fd=parent)
    try:
        _open_mode(fd, 0o755)
    finally:
        os.close(fd)


def _put(parent: int, name: str, chunks) -> tuple[str, int]:
    """One new file, on disk when this returns: (sha256, size) of the bytes written."""
    digest, size = hashlib.sha256(), 0
    fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o644, dir_fd=parent)
    with os.fdopen(fd, 'wb') as handle:
        for chunk in chunks:
            digest.update(chunk)
            size += len(chunk)
            handle.write(chunk)
        handle.flush()
        _open_mode(fd, 0o644)
        os.fsync(fd)
    return digest.hexdigest(), size


def _copy_chunks(path: Path):
    """The waiting copy's bytes; a copy that cannot be read is deferred, not the inbox's fault."""
    try:
        with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW), 'rb') as handle:
            yield from iter(lambda: handle.read(1 << 20), b'')
    except OSError:
        raise Deferred('copy', path) from None


class _Stalled(Exception):
    """A shared folder did not answer within what this command waits for it."""


def _apart(work, seconds: float, keep: tuple = (), linger: bool = False):
    """`work()` done in a child process, its answer or exception given back; `_Stalled` after `seconds`.

    A call on a network folder that does not answer cannot be interrupted, by a
    thread or by a signal that must arrive, so only the child waits in it: this
    process goes on and can end. The child holds nothing of this command's but
    `keep` (descriptors), so nobody waits for its output. When the time is up a
    child that only reads is killed; one that `linger`s is left to finish.
    """
    reader, writer = os.pipe()
    pid = os.fork()
    if pid == 0:
        try:
            os.setsid()
            os.chdir('/')
            wanted = sorted({writer, *keep})
            null = os.open(os.devnull, os.O_RDWR)
            for fd in {0, 1, 2}.difference(wanted):
                os.dup2(null, fd)
            low = 3
            for fd in (*wanted, os.sysconf('SC_OPEN_MAX')):
                if fd > low:            # a range that ends before it begins would close everything above it
                    os.closerange(low, fd)
                low = max(low, fd + 1)
            try:
                answer = pickle.dumps((True, work()))
            except Exception as exc:  # noqa: BLE001 -- raised again in the command
                answer = pickle.dumps((False, exc))
            with os.fdopen(writer, 'wb') as pipe:
                pipe.write(answer)
        finally:
            os._exit(0)
    os.close(writer)
    answer, deadline, ready = b'', time.monotonic() + seconds, select.poll()
    ready.register(reader, select.POLLIN)
    try:
        while True:
            if not ready.poll(max(0.0, deadline - time.monotonic()) * 1000):
                if not linger:
                    os.kill(pid, signal.SIGKILL)
                raise _Stalled
            chunk = os.read(reader, 1 << 16)
            if not chunk:
                break
            answer += chunk
    finally:
        os.close(reader)
    os.waitpid(pid, 0)
    if not answer:
        raise OSError(errno.EIO, 'the child ended without an answer')
    done, value = pickle.loads(answer)      # written by this command's own child
    if not done:
        raise value
    return value


class Elsewhere:
    """A Cairn that is not on this host (`Inbox`, `CairnServer`): what may not leave for it, and whether it answers.

    `left` is what this command still waits for shared folders; at nothing it
    sends no more to that Cairn (`stalled`), and what waits is for the next one.
    """

    def __init__(self, setting: dict):
        self.host, self.blocked_folders = setting['host'], setting['blocked_folders']
        self.left = INBOX_SECONDS

    @property
    def stalled(self) -> bool:
        return self.left <= 0

    def _touch(self, work, **how):
        """`work()` on a shared folder, within what is left of this command's wait for it."""
        if self.stalled:
            raise _Stalled
        started = time.monotonic()
        try:
            return _apart(work, self.left, **how)
        except _Stalled:
            self.left = 0.0
            raise
        finally:
            self.left = max(0.0, self.left - (time.monotonic() - started))

    def blocked(self, record: dict) -> str | None:
        """Why the version may not leave this host: a file's real path is under a folder the setting blocks.

        A file is one of the version's, or a metadata file its request has words
        from (`metas`: the real paths as they were read). A record made again
        from its waiting copy does not say where its files are from: with
        folders to block it goes only once handed over again. The same holds for
        an artifact ID when it is not known which file gave it (`named_by`). A
        page in a temporary folder does not say what it was made from: it goes
        only when it was called from a known project (`place`), whose folders
        are among `metas`.
        `inbox-stalled` when a shared folder does not let it be told now; then
        this command places nothing either.
        """
        if not self.blocked_folders:
            return None
        if not record.get('source') or not isinstance(record.get('metas'), list):
            return 'no-record'
        if not isinstance(record.get('named_by'), list):
            return 'unknown-id'
        try:
            wall = self._touch(lambda: self._under_a_wall(record))
        except _Stalled:
            return 'inbox-stalled'
        page = os.path.join(record['source'], json.loads(record['request'])['reading']['entry'])
        return wall or ('unknown-caller' if index_page.is_scratch(page) and not record.get('place') else None)

    def _under_a_wall(self, record: dict) -> str | None:
        walls = [os.path.realpath(folder) for folder in self.blocked_folders]
        reading = json.loads(record['request'])['reading']
        for real in (*record['metas'], *(os.path.realpath(os.path.join(record['source'], rel))
                                         for rel in (reading['entry'], *reading['include']))):
            if any(os.path.commonpath((real, wall)) == wall for wall in walls):
                return 'blocked-folder'
        return None


class Inbox(Elsewhere):
    """The shared folder where a host without a Cairn server hands its waiting copies to one that has it.

    <inbox>/inbox.json                              Cairn's: that this is an inbox, what it takes, why answers are late
    <inbox>/incoming/<host>/<registration ID>/      the waiting copy with an envelope; only Cairn removes it
    <inbox>/results/<host>/<registration ID>.json   Cairn's answer: the command's exit code and its one line

    `send` places a copy and never waits for the answer; `result` reads it at a
    later command. The record's `placed` names the attempt waited for: an
    answer to another attempt or request is never used. While the bundle is
    there, or was placed only just now, nothing is placed again; a bundle gone
    without a usable answer is placed anew (Cairn answers `duplicate`). What
    stands in the inbox is another program's: read up to a limit, no link
    followed, and its words shown without absolute paths.

    Everything on a shared folder goes through `_touch`: one command waits
    INBOX_SECONDS for all of it together, then touches it no more (`stalled`)
    and leaves the registration waiting. A placement cut off so keeps the
    registration's lock until it ends, so no other command places the same one
    beside it, and it says in the record when it did finish. It is said to be
    going on (`inbox-placing`) when the folder answered within the last quarter
    of that wait, else not answering (`inbox-stalled`).
    """

    def __init__(self, setting: dict):
        super().__init__(setting)
        self.path = setting['inbox_path']
        self._look: dict | None = None
        self._heard = memoryview(mmap.mmap(-1, 8)).cast('d')       # last answer while placing; the child writes it

    @contextlib.contextmanager
    def _folder(self, *parts: str, make: bool = False):
        """A folder below the inbox (made when missing, with `make`); below the set path no link is followed."""
        fd = os.open(self.path, os.O_RDONLY | os.O_DIRECTORY)
        try:
            for part in parts:
                try:
                    new = os.open(part, FOLDER_FLAGS, dir_fd=fd)
                except FileNotFoundError:
                    if not make:
                        raise
                    with contextlib.suppress(FileExistsError):
                        _make_folder(part, fd)
                    new = os.open(part, FOLDER_FLAGS, dir_fd=fd)
                os.close(fd)
                fd = new
            yield fd
        finally:
            os.close(fd)

    def _json(self, *parts: str) -> dict | None:
        """A JSON object another program wrote below the inbox; None when it is no such file. Raises OSError."""
        try:
            with self._folder() as top:
                fd = nofollow.open_relative(top, parts)
                try:
                    if not stat.S_ISREG(os.fstat(fd).st_mode):
                        return None
                    raw = b''
                    while len(raw) <= MAX_INBOX_FILE and (chunk := os.read(fd, MAX_INBOX_FILE + 1 - len(raw))):
                        raw += chunk
                finally:
                    os.close(fd)
            data = json.loads(raw.decode('utf-8')) if len(raw) <= MAX_INBOX_FILE else None
        except (UnicodeError, ValueError, RecursionError):
            return None
        except OSError as exc:
            if exc.errno in (errno.ELOOP, errno.ENOTDIR):       # a link, or a file where a folder belongs
                return None
            raise
        return data if isinstance(data, dict) else None

    def look(self) -> dict:
        """inbox.json, once per command: `inbox_id`, or `problem` (why nothing is placed now).

        `paused` is Cairn's reason why an answer is late, maybe one bundle's: shown while waiting, and never a
        reason not to place, or one host's bundle would stop every host's.
        """
        if self._look is None:
            try:
                self._look = self._touch(self._read_inbox)
            except _Stalled:
                self._look = {'problem': 'inbox-stalled'}
            except OSError:
                self._look = {'problem': 'inbox-unreadable'}
        return self._look

    def _read_inbox(self) -> dict:
        try:
            data = self._json('inbox.json')
        except FileNotFoundError:
            return {'problem': 'inbox-missing'}
        except OSError:
            return {'problem': 'inbox-unreadable'}
        inbox_id = (data or {}).get('inbox_id')
        if data is None or data.get('schema') != INBOX_SCHEMA or not isinstance(inbox_id, str) \
                or not 0 < len(inbox_id) <= 200:
            return {'problem': 'inbox-other'}
        accepts = data.get('accepts')
        if not isinstance(accepts, list) or ENCODING not in accepts:
            return {'problem': 'inbox-no-plain'}
        paused = data.get('paused')
        if not paused:
            return {'inbox_id': inbox_id}
        return {'inbox_id': inbox_id,
                'paused': (_clip(_without_paths(paused), 300) if isinstance(paused, str) else None) or '?'}

    def result(self, record: dict) -> dict | None:
        """Cairn's final answer to the attempt the record waits for, judged like the command's; None without one."""
        placed, rid = record.get('placed'), record['registration_id']
        if not isinstance(placed, dict):
            return None
        want = {'schema': RESULT_SCHEMA, 'host': self.host, 'registration_id': rid,
                **{key: placed.get(key) for key in ('inbox_id', 'attempt', 'request_sha256')}}
        try:
            data = self._touch(lambda: self._json('results', self.host, rid + '.json'))
        except (OSError, _Stalled):         # not there, or not to be read now
            return None
        if data is None or None in want.values() or any(data.get(key) != value for key, value in want.items()):
            return None
        code, reply = data.get('exit'), data.get('reply')
        if not isinstance(code, int) or isinstance(code, bool) or code not in (0, 2, 4) or not isinstance(reply, dict):
            return None
        answer = _judge_told(code, reply, rid)
        return answer if answer['state'] != 'pending' else None

    def waiting(self, record: dict) -> dict:
        """Why a registration waits now: what is wrong with the inbox, or that Cairn has not answered."""
        look = self.look()
        if self.stalled:
            return {'state': 'pending', 'reason': 'inbox-unread' if _placed(record) else 'inbox-stalled'}
        if 'paused' in look:
            return {'state': 'pending', 'reason': 'inbox-paused', 'detail': look['paused']}
        return {'state': 'pending', 'reason': look.get('problem', 'inbox-waiting')}

    def send(self, record: dict, store: Store, held: tuple) -> dict:
        """Place the waiting copy unless it is there already; the answer comes later (`result`).

        The record names the attempt before anything is written, so its answer
        is known whenever it comes, and `sent_at` once the bundle stands whole.
        `held` is the registration's lock, kept by the placing child to its end.
        """
        look, waiting = self.look(), self.waiting(record)
        if 'problem' in look or self.stalled:
            return waiting
        rid, before = record['registration_id'], record.get('placed') or {}
        if before.get('inbox_id') == look['inbox_id'] \
                and 0 <= _now_ms() - (_ms(before.get('sent_at')) or 0) < RESULT_LATE_SECONDS * 1000:
            return waiting
        placed = {'inbox_id': look['inbox_id'], 'attempt': secrets.token_hex(16),
                  'request_sha256': hashlib.sha256(record['request'].encode('utf-8')).hexdigest()}
        try:
            if self._touch(lambda: self._there(rid)):       # never written over: Cairn takes it, then removes it
                return {**waiting, **({'placed': {'sent_at': _utc(), **before}} if before else {})}
        except _Stalled:
            return self.waiting(record)
        except OSError:
            return {'state': 'pending', 'reason': 'inbox-write'}
        noted = {**{k: v for k, v in record.items() if k not in ANSWER_KEYS}, **waiting, 'placed': placed}
        store.write({**noted, 'reason': 'waiting'})
        self._hear()                                # the folder has just answered
        try:
            return {**waiting, 'placed': self._touch(lambda: self._place(noted, store), keep=held, linger=True)}
        except (OSError, _Stalled) as exc:
            now = _of_attempt(store, noted)         # it may stand there already, its child only not back
            if now and _placed(now):
                return {**waiting, 'placed': now['placed']}
            if not isinstance(exc, _Stalled):
                return {'state': 'pending', 'reason': 'inbox-write'}
            answering = time.monotonic() - self._heard[0] < INBOX_SECONDS / 4
            return {'state': 'pending', 'reason': 'inbox-placing' if answering else 'inbox-stalled', 'placed': placed}

    def _hear(self) -> None:
        self._heard[0] = time.monotonic()

    def _heard_each(self, chunks):
        for chunk in chunks:
            yield chunk
            self._hear()

    def _there(self, rid: str) -> bool:
        try:
            with self._folder('incoming', self.host) as lane:
                os.lstat(rid, dir_fd=lane)
        except FileNotFoundError:
            return False
        return True

    def _place(self, record: dict, store: Store) -> dict:
        """Write the bundle in an unseen folder and rename it into place; `placed` with the time it was."""
        rid = record['registration_id']

        def note() -> None:
            """Say so in the record as it stands: the command may have written in it since, and gone on."""
            with contextlib.suppress(Exception):
                now = _of_attempt(store, record)
                if now and not _placed(now):
                    store.write({**{k: v for k, v in now.items() if k not in ANSWER_KEYS},
                                 **{k: record[k] for k in ('reason', 'detail') if k in record}, 'placed': placed})

        with self._folder('incoming', self.host, make=True) as lane:
            tmp = f'.tmp-{rid}-{secrets.token_hex(4)}'
            _make_folder(tmp, lane)
            try:
                self._fill(lane, tmp, record, store.copy(rid))
                os.rename(tmp, rid, src_dir_fd=lane, dst_dir_fd=lane)
            except BaseException:
                shutil.rmtree(tmp, ignore_errors=True, dir_fd=lane)
                raise
            placed = {**record['placed'], 'sent_at': _utc()}
            note()
            with contextlib.suppress(OSError):
                os.fsync(lane)
            note()          # again, should the command have written over the first from what it read before it
        return placed

    def _fill(self, lane: int, tmp: str, record: dict, copy: Path) -> None:
        """The whole bundle in the unseen folder, real files only, each on disk."""
        placed = record['placed']
        manifest = b''.join(_copy_chunks(copy / MANIFEST))
        rows = json.loads(manifest)['files']
        top = os.open(tmp, FOLDER_FLAGS, dir_fd=lane)
        try:
            folders: dict[tuple, None] = {}
            for row in rows:
                parts = (READING, *row['path'].split('/'))
                for depth in range(1, len(parts)):
                    if parts[:depth] not in folders:
                        with _below(top, parts[:depth - 1]) as parent:
                            _make_folder(parts[depth - 1], parent)
                        self._hear()
                        folders[parts[:depth]] = None
                with _below(top, parts[:-1]) as parent:
                    chunks = self._heard_each(_copy_chunks(copy.joinpath(*parts)))
                    if _put(parent, parts[-1], chunks) != (row['sha256'], row['bytes']):
                        raise Deferred('copy', copy)
                self._hear()
            _put(top, ENVELOPE, [_dump({
                'schema': BUNDLE_SCHEMA, 'inbox_id': placed['inbox_id'], 'host': self.host,
                'registration_id': record['registration_id'], 'attempt': placed['attempt'], 'sent_at': _utc(),
                'encoding': ENCODING, 'request_sha256': _put(top, REQUEST, [record['request'].encode('utf-8')])[0],
                'manifest_sha256': _put(top, MANIFEST, [manifest])[0]}).encode('utf-8')])
            for parts in reversed(folders):
                with _below(top, parts) as folder:
                    _sync_folder(folder)
                self._hear()
            _sync_folder(top)
        finally:
            os.close(top)


class CairnServer(Elsewhere):
    """Another registered server whose own Cairn takes this host's waiting copies: one ssh call each.

    The copy goes on standard input as it waits here (request, manifest,
    `reading/`), never a name or word of it on a command line, and that
    server's `arrive` answers with what the registration command said there. A
    call that came to nothing leaves nothing there; the copy waits here, and
    sent again Cairn answers `duplicate` when the first one had arrived. After a
    call that says the server takes nothing now, this command makes no other.
    """

    def __init__(self, setting: dict):
        super().__init__(setting)
        self.name = setting['cairn_server']

    def ask(self, files: dict[str, Path], rid: str, seconds: float | None, moved=lambda: None) -> dict:
        """Hand `files` (their names there, in order) to the server and judge its answer like the command's.

        `seconds` limits the whole call (None: no limit); `moved` is called for each piece ssh took.
        """
        got = self.exchange(files, seconds, moved)
        if 'exit' in got:
            return _judge_told(got['exit'], got['reply'], rid)
        return {'state': 'pending', 'reason': got['reason']}

    def exchange(self, files: dict[str, Path], seconds: float | None, moved=lambda: None) -> dict:
        """The one ssh call: the command's `exit` and `reply` there, or the `reason` it was not called."""
        peers = _peer_servers()
        reader, writer = os.pipe()
        packer = threading.Thread(target=_pack, args=(writer, files, moved), daemon=True)
        packer.start()
        try:
            done = peers._hosts_module().remote(peers.servers()[1][self.name], ARRIVE_COMMAND, timeout=seconds, stdin=reader,
                                                options=(*peers.SSH_OPTIONS, *KEEP_ALIVE))
        except OSError:         # no ssh program here
            return {'reason': 'server-unreachable'}
        finally:
            os.close(reader)    # a packer still writing ends
            packer.join()
        said = next((line for line in reversed(done.stdout.splitlines()) if line.startswith(ANSWER)), None)
        if said is None:
            # A Hearting from before this took copies has no such part: nothing said, or no such utility.
            old = done.returncode == 0 or 'no utility named' in done.stderr
            return {'reason': 'hearting-too-old' if old else peers._why(done)}
        answer = _reply(said[len(ANSWER):].encode('utf-8')) or {}
        if type(answer.get('exit')) is int:
            return {'exit': answer['exit'], 'reply': answer.get('reply')}
        reason = answer.get('reason')
        known = isinstance(reason, str) and reason in WAIT_REASONS
        return {'reason': reason if known else 'server-answer-unreadable'}


class _Outgoing:
    """The pipe to ssh, which tells `moved` of each piece it took."""

    def __init__(self, stream, moved):
        self.stream, self.moved = stream, moved

    def write(self, piece: bytes) -> None:
        self.stream.write(piece)
        self.moved()


def _pack(pipe: int, files: dict[str, Path], moved) -> None:
    """The files as one tar into `pipe`, a piece at a time; the reader going away ends it."""
    signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGALRM})     # `send_on`'s is for its main thread, which waits for ssh
    with contextlib.suppress(OSError), os.fdopen(pipe, 'wb') as stream, \
            tarfile.open(fileobj=_Outgoing(stream, moved), mode='w|', bufsize=1 << 20, copybufsize=1 << 20,
                         format=tarfile.PAX_FORMAT) as archive:
        for name, path in files.items():
            with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW), 'rb') as handle:
                info = tarfile.TarInfo(name)
                info.size = os.fstat(handle.fileno()).st_size
                archive.addfile(info, handle)


@contextlib.contextmanager
def _below(top: int, parts: tuple):
    fd = nofollow.open_relative(top, parts)
    try:
        yield fd
    finally:
        os.close(fd)


def reached_files(bundle: dict, files: dict[str, int], show) -> dict[str, int]:
    """Of a hand-over's `files`, what its registration holds and `revision.id` is made of.

    A folder of files goes as a whole. For an HTML folder, notes and records
    beside the page stay here unless the page or its scripts reach them.
    """
    source, entry = bundle['source'], bundle['entry']
    if bundle.get('page') or Path(entry).suffix.lower() not in show.HTML_SUFFIXES:
        return files
    reached = show.check_bundle(Path(source), entry, from_page=True)[2]
    reached = {rel: size for rel, size in reached.items() if rel in files}
    reached.setdefault(entry, files[entry])
    reached.update(show.script_reached(Path(source), files, reached))
    return reached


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


def _placed(record: dict) -> bool:
    """Whether its bundle is known to stand whole in the inbox (`placed` alone names an attempt begun)."""
    return bool((record.get('placed') or {}).get('sent_at'))


def _unnamed(record: dict) -> bool:
    """Whether its folder had no repository ID then and Cairn has not answered the one told since (`name_earlier`)."""
    return 'folder' in record and 'origin_told' not in record and 'origin_refused' not in record


def _number_folder(source: str, entry: str, caller: str | None, show) -> dict | None:
    """The folder a page's repository ID is looked for in, as it stands now; None when it has none.

    The artifact root the page is under, which has the ID itself; else the
    project it was called from and not its artifact root, which often comes
    only later, with the ID. No device number: it changes when a network folder
    is mounted again.
    """
    below = show._below_root(os.path.join(source, entry))
    folder = below[0] if below else caller
    with contextlib.suppress(OSError):
        if folder:
            path = os.path.realpath(folder)
            return {'kind': 'root' if below else 'project', 'path': path, 'inode': os.stat(path).st_ino}
    return None


def _number_now(folder: dict, show) -> tuple[str | None, list]:
    """(the ID `_number_folder`'s folder has now, the files read for it); no ID once another folder is in its place."""
    read: list = []
    with contextlib.suppress(Exception):        # gone, or not to be read now
        path = folder['path']

        def stands() -> bool:
            return os.path.realpath(path) == path and os.stat(path).st_ino == folder['inode']

        if stands():
            identity = (show._root_identity if folder['kind'] == 'root' else show.project_identity)(Path(path), read)
            if stands():        # and what was read was read in it
                return identity.repository_id, read
    return None, read


def _of_attempt(store: Store, record: dict) -> dict | None:
    """The registration's record as it stands, when it is still of `record`'s attempt."""
    now = store.read(record['artifact_id'], record['registration_id'])
    return now if now and (now.get('placed') or {}).get('attempt') == record['placed']['attempt'] else None


def _left(record: dict) -> bool:
    """Whether the version went to Cairn: answered, or placed in an inbox and waiting for its answer."""
    return record['state'] in ('accepted', 'fix') or _placed(record)


class Turn:
    """The Cairn part of one `hearting show` or `--status`; nothing in it ever fails the command.

    Every step (this hand-over, what waits, reading a page's state) is one
    guarded boundary: whatever goes wrong becomes a line, and the links and
    the rest of the output stand. A hand-over's line comes only from the record
    of the version and request it worked out (`own`); `--status` reads the
    version the page's pointer names.
    """

    def __init__(self, state: Path, t=None, dry: bool = False):
        self.t = t or (lambda message, /, **fields: message)
        self.own: dict[str, dict] = {}         # this command's hand-overs: what each worked out and met; never kept
        self.shown: dict[str, dict | None] = {}
        self.retried: list[dict] = []
        self.unnamed: list[tuple] = []         # for `name_earlier`, as `sweep` saw: (artifact ID, registration ID, folder)
        self.deferred = 0                      # earlier ones' records or copies left as they were this time
        self.blocked: list[str] = []           # what could not be had for them (below the state folder)
        self.failed = None
        try:
            self.setting = load()
        except Exception as exc:  # noqa: BLE001 -- the setting check itself never fails the command
            self.setting = {'path': str(config_path()), 'state': 'invalid', 'problem': 'unreadable', 'key': '',
                            'error': type(exc).__name__}
        self.on = self.setting['state'] != 'absent'      # set up, even when unusable
        self.keep = 'laptop_copy' in self.setting        # the laptop copy over ssh goes on beside it
        self.inbox = Inbox(self.setting) if 'inbox_path' in self.setting else None
        self.server = CairnServer(self.setting) if 'cairn_server' in self.setting else None
        self.elsewhere = self.inbox or self.server       # None: this host's own Cairn, or no usable setting
        self.store = Store(state, self.setting.get('server_root', ''), self.setting.get('host', ''), dry,
                           self.setting.get('cairn_server', '')) if self.setting['state'] == 'valid' else None

    # -- this hand-over ------------------------------------------------

    def hand_over(self, bundle: dict, root: Path, files: dict[str, int], asked: dict, show, *, sweep: bool = True,
                  **past) -> None:
        """Register this hand-over's version first, then try once more what still waits (`past`: as `handed_over`)."""
        if self.store is None:
            return
        facts = self._own(bundle, lambda facts: self._hand_over(facts, bundle, root, files, asked or {}, show, past))
        if sweep:
            self.sweep(exclude={facts['rid']} if facts.get('rid') else ())

    def _own(self, bundle: dict, work, **known) -> dict:
        """One page's part of this command (`work(facts)`): what stops it becomes its line, never a failed command."""
        token = bundle.get('token')
        facts = self.own[token] = known
        self.shown.pop(token, None)
        try:
            work(facts)
        except Deferred as exc:
            facts.update(reason='deferred-' + exc.what, blocked=self._where(exc.path))
        except OSError as exc:      # the state folder itself (a lock, a folder): left as it is
            facts.update(reason='deferred-record', blocked=self._where(exc.filename))
        except Exception as exc:  # noqa: BLE001 -- one line, never a failed hand-over
            facts.update(reason='deferred-error', error=type(exc).__name__)
        return facts

    # -- hand-overs of the past, registered later ------------------------

    def standing(self, bundle: dict) -> dict | None:
        """The registration the page's last hand-over already has, by the page's pointer; None without one."""
        pointer = self.store.pointer(bundle['token']) if self.store is not None else None
        if not pointer or pointer.get('root') != self.store.key or not pointer.get('registration_id') \
                or _order(pointer) < _order(bundle):
            return None
        return self.store.read(pointer['artifact_id'], pointer['registration_id'])

    def foresee(self, bundle: dict, root: Path, files: dict[str, int], asked: dict, show) -> dict:
        """What `hand_over` would send now, worked out by the same code and written nowhere.

        `reason` when nothing would go; else the version, and whether Cairn has it already.
        """
        plan = self._work_out({}, bundle, root, files, asked or {}, show)
        if isinstance(plan, str):
            return {'reason': plan}
        record = self.store.read(plan['artifact']['id'], plan['rid']) if self.store is not None else None
        out = {'version_id': plan['content']['version_id'], 'registered': bool(record and record['state'] == 'accepted')}
        if self.elsewhere is not None and not out['registered']:
            reason = self.elsewhere.blocked(self._record(plan, bundle, 'v0', _utc(), {}))
            out.update({'reason': reason} if reason in UNSENT_REASONS else {})
        return out

    def resend(self, bundle: dict, record: dict) -> None:
        """The waiting request of the page's last hand-over once more, word for word: never the source as it is now."""
        self._own(bundle, lambda facts: self._try(facts, record['artifact_id'], record['registration_id']),
                  rid=record['registration_id'], artifact_id=record['artifact_id'], version_id=record['version_id'],
                  attention_id=record.get('attention_id'))

    def unheard(self, bundle: dict) -> dict | None:
        """The received registration that says the laptop did not get what `bundle` shows it has; None without one.

        Only of this very hand-over: the page's note names the same `order`. A
        page handed again while its earlier content was copied has a newer
        registration, and that one is not what arrived.
        """
        laptop = bundle.get('laptop')
        if self.store is None or self.inbox is not None or not isinstance(laptop, dict) \
                or laptop.get('state') != 'arrived':
            return None
        try:
            pointer = self.store.pointer(bundle['token'])
            order = int(bundle.get('order') or float(bundle.get('updated') or 0) * 1_000_000)     # as `register` does
            if not pointer or pointer.get('root') != self.store.key or not pointer.get('registration_id') \
                    or _order(pointer) != order:
                return None
            record = self.store.read(pointer['artifact_id'], pointer['registration_id'])
            if not record or record['state'] != 'accepted' or record.get('arrival_told'):
                return None
            handed = json.loads(record['request']).get('handed') or {}
            return record if (handed.get('laptop') or {}).get('state') == 'missing' else None
        except Exception:  # noqa: BLE001 -- what cannot be read now is told by a later command
            return None

    def _sent_changed(self, record: dict, bundle: dict, show) -> bool:
        """Whether the laptop got other content than Cairn holds; True only when like compared with like says so.

        While the source is still what went to the laptop (its fingerprint of the
        whole handed set), the version Cairn got is made again from it and
        compared with the record's: a file the page does not reach changes
        nothing. When that cannot be done (edited or gone since it went), the
        handed set's fingerprint that went is compared with the one the
        hand-over tried to send. Neither there: not known, so not said.
        """
        went = bundle['laptop'].get('version_id')
        if not went:
            return False
        try:
            root, entry = Path(bundle['source']), bundle['entry']
            files = show.check_bundle(root, entry, from_page=bool(bundle.get('page')))[2]
            copied = {rel: size for rel, size in files.items() if '\\' not in rel}      # as `copy_to_laptop` sends it
            if show.content_manifest(root, copied)['version_id'] == went:
                again = show.content_manifest(root, reached_files(bundle, files, show))['version_id']
                return again != record['version_id']
        except Exception:  # noqa: BLE001 -- not to be made again: the fingerprints kept at hand-over decide
            pass
        handed = json.loads(record['request']).get('handed') or {}
        tried = (handed.get('laptop') or {}).get('version_id')
        return bool(tried) and tried != went

    def arrive(self, bundle: dict, show, seconds: float = ARRIVAL_SECONDS) -> str | None:
        """Tell Cairn that the laptop now has a page its registration says it did not get (`unheard`).

        Once: the record notes the answer. `told`, `refused` (noted too, so it
        goes after the others), `waiting` (no answer: off or busy), `due` in a
        dry run, or None when there is nothing to tell. Never fails the command.
        The notice carries `source_changed` only when what went differs from
        what Cairn holds (`_sent_changed`, with `show` as in `hand_over`).
        """
        record = self.unheard(bundle)
        if record is None:
            return None
        if self.store.dry:
            return 'due'
        try:
            laptop = bundle['laptop']
            result = self._tell(record, ARRIVAL_SCHEMA, {'laptop': {
                'state': 'arrived', **({'version_id': laptop['version_id']} if laptop.get('version_id') else {}),
                'at': _utc(int(laptop['t'] * 1000)),
                **({'source_changed': True} if self._sent_changed(record, bundle, show) else {})}}, seconds)
            if result['state'] == 'fix':
                with contextlib.suppress(Exception):
                    self._note(record, 'arrival_refused')
                return 'refused'
            if result['state'] != 'accepted':
                return 'waiting'
            self._note(record, 'arrival_told')
            return 'told'
        except Exception:  # noqa: BLE001 -- a notice never fails a hand-over; a later command tells it
            return None

    def _tell(self, record: dict, schema: str, words: dict, seconds: float) -> dict:
        """One small request about a received registration, here or on the server with Cairn, judged like a registration."""
        rid, command = record['registration_id'], COMMANDS[schema]
        request = self.store.base / command / f'{rid}.json'
        _write_private(request, _dump({'schema': schema, 'registration_id': rid, **words}))
        try:
            return call(self.setting, request, rid, seconds, command) if self.server is None else \
                self.server.ask({REQUEST: request}, rid, seconds)
        finally:
            with contextlib.suppress(OSError):
                request.unlink()

    def _note(self, record: dict, field: str) -> None:
        """The time under `field` in the registration's record as it stands now: what others noted meanwhile stays."""
        artifact_id, rid = record['artifact_id'], record['registration_id']
        with self.store.hold(artifact_id, rid, wait=POINT_SECONDS) as held:
            if not held:
                raise Deferred('lock')
            self.store.write({**(self.store.read(artifact_id, rid) or record), field: _utc()})

    # -- pages handed over before their folder had a repository ID ---------

    def name_earlier(self, bundle: dict, show, seconds: float = ORIGIN_SECONDS) -> None:
        """Tell Cairn the repository of earlier registrations made before their folder had an ID (`bundle`: this page).

        Only when this page went to Cairn with an ID, and only registrations
        `sweep` saw whose own folder says that very ID now (`_number_now`).
        All of it, reading the folders too, ends within `seconds`: at a folder
        that does not answer, and once Cairn does not take them now, the rest
        is left to the next hand-over. Called after the output: it says nothing
        and never fails the command.
        """
        if not self.unnamed or self.inbox is not None:
            return
        deadline, says = time.monotonic() + seconds, {}
        with contextlib.suppress(Exception):            # `_Stalled` among them
            facts = self.own[bundle['token']]
            mine = self.store.read(facts['artifact_id'], facts['rid'])
            if mine['state'] not in ('accepted', 'fix'):        # Cairn does not answer now, or this page may not leave
                return
            repository = json.loads(mine['request'])['origin']['repository_id']
            for artifact_id, rid, folder in self.unnamed:
                if deadline - time.monotonic() < 1:
                    return
                key = json.dumps(folder)
                if key not in says:
                    says[key] = _apart(lambda: _number_now(folder, show), deadline - time.monotonic())
                number, read = says[key]
                if number != repository:
                    continue
                with contextlib.suppress(Exception):        # that one's trouble alone
                    if not self._name(artifact_id, rid, folder, repository, read, deadline):
                        return

    def _name(self, artifact_id: str, rid: str, folder: dict, repository: str, read: list, deadline: float) -> bool:
        """One earlier registration, held while Cairn is told; False when no other is to be told now.

        Made anew since by another command, it may be of another folder than the one read (`folder`).
        """
        with self.store.hold(artifact_id, rid) as held:
            record = self.store.read(artifact_id, rid) if held else None
            if not record or record['state'] != 'accepted' or not _unnamed(record) or record['folder'] != folder:
                return True
            if self.elsewhere is not None:      # nor an ID read below a folder that is blocked now
                self.elsewhere.left = min(self.elsewhere.left, deadline - time.monotonic())
                if self.elsewhere.stalled or self.elsewhere.blocked({**record, 'metas': record['metas'] + read}):
                    return not self.elsewhere.stalled
            left = deadline - time.monotonic()
            if left < 1:
                return False
            result = self._tell(record, ORIGIN_SCHEMA, {'origin': {'repository_id': repository}}, left)
            if result['state'] == 'accepted' or result.get('code') == 4:
                self._note(record, 'origin_told' if result['state'] == 'accepted' else 'origin_refused')
                return True
            # Exit 2 is a Cairn from before this command. Only these say nothing of the other registrations.
            return result.get('reason') in ('error', 'unreadable', 'mismatch')

    def _where(self, path) -> str | None:
        """What could not be had, below the state folder (never an absolute path in the output)."""
        if not path:
            return None
        path = Path(os.fsdecode(path))
        try:
            return path.relative_to(self.store.base.parent).as_posix()
        except ValueError:
            return path.name

    def _work_out(self, facts: dict, bundle, root, files, asked, show) -> dict | str:
        """What the page's registration is made of, from the files there now: read only. A string is why nothing goes."""
        t, host = self.t, self.setting.get('host', '')
        source, entry = bundle['source'], bundle['entry']
        if entry not in files:
            return 'unreadable-source'
        reached = reached_files(bundle, files, show)
        skipped = files.keys() - reached.keys()
        facts['skipped'] = len(skipped)
        try:
            content = show.content_manifest(root, reached)
        except OSError:
            return 'unreadable-source'
        if content['bytes'] > MAX_BYTES:
            return 'too-large'
        if skipped and (bundle.get('laptop') or {}).get('state') == 'arrived':
            # The laptop copy leaves out paths with backslashes.
            facts['skipped_files'] = sorted(rel for rel in skipped if '\\' not in rel)
        sums = {row['path']: row['sha256'] for row in content['files']}
        about, read = bundle.get('about') if isinstance(bundle.get('about'), dict) else {}, None
        if self.elsewhere is not None:      # read again, noting each file that gives the request its words (`blocked`)
            about, read = {}, []
            with contextlib.suppress(Exception):
                about = index_page.about(source, entry, read, caller=bundle.get('caller'), summary=asked.get('summary'))
        # The page's ID fixed at its first hand-over (one place decides it for every way a page goes), and the
        # producer's ID once it is known: carried by a new request only, never mixed into any ID.
        named = None if self.elsewhere is None else []
        artifact = show.page_artifact(bundle, sums.get(entry), host, named)
        artifact_id, producer = artifact['artifact_id'], _clip(artifact.get('producer_artifact_id'), 200)
        named_by = None
        if self.elsewhere is not None:
            # The ID never changes. One read from a file goes with that file noted: read now, or as an earlier record
            # of it says; `named_by` stays None when neither tells (`Elsewhere.blocked`). A producer's ID that only rides
            # along is left out instead.
            listed, named_by = artifact.get('listed'), []
            if artifact_id == listed:
                named_by = sorted(set(named))
            elif not re.fullmatch(r'show_[0-9a-f]{32}', artifact_id):
                named_by = self.store.named_by(artifact_id)
            if self.elsewhere.blocked_folders and producer not in (listed, artifact_id):
                producer = None
            read += named + (named_by or [])
        page = {k: v for k, v in (('name', _clip(bundle.get('name'), 120)), ('id', _clip(bundle.get('id'), 32))) if v}
        where = show.provenance(source, entry, sums.get(entry), about, read)
        origin = {**{k: v for k, v in (where.get('source') or {}).items() if k in ('repository_id', 'root_id')},
                  **{k: v for k, v in (where.get('work') or {}).items() if k == 'campaign_id'}}
        caller = (bundle.get('caller') or {}).get('project')
        if caller and 'host_path' in where['source']:       # the page's path names no artifact root
            with contextlib.suppress(Exception):    # no identity: the project's name alone, as for any other page
                where['source']['repository_id'] = show.project_identity(caller, read).repository_id
                origin['repository_id'] = where['source']['repository_id']
                about = {**about, 'project': Path(caller).name}     # named as the project whose ID it carries
        version_id = content['version_id']
        kind = asked.get('ask') if asked.get('ask') in ASKS else 'new_result'
        project, work = placement(about, origin, t)
        attention = attention_id(project['id'], work['id'], artifact_id, kind)
        rid = registration_id(artifact_id, version_id, attention, host)
        facts.update(rid=rid, artifact_id=artifact_id, version_id=version_id, attention_id=attention)
        title = _clip(about.get('title'), 300) or bundle.get('name') or artifact_id
        summary = summary_text(about.get('summary') or asked.get('summary'))
        stated_reason = _clip(asked.get('reason'), 1000)
        sent = {'title': title, 'kind': asked.get('kind') if asked.get('kind') in KINDS else 'document',
                'reason': stated_reason or t('show.cairn.ask.' + kind), 'summary': summary}
        # Compared only with what this call gave: the title, and `--kind` / `--reason` / `--summary` when passed.
        given = {'title': title, **{field: sent[field] for field in ('kind', 'reason', 'summary') if asked.get(field)}}
        # A Markdown file's title is its own words: the same version cannot say another one, so an earlier request
        # that carries the bundle's name (made before the title was read) is not a change this hand-over asked for.
        if about.get('title') and index_page.is_markdown(entry):
            del given['title']
        return {'rid': rid, 'content': content, 'project': project, 'work': work, 'sent': sent, 'given': given, 'page': page,
                'artifact': {'id': artifact_id, 'title': title, 'kind': sent['kind'],
                             **({'producer_artifact_id': producer} if producer else {})},
                'attention': {'id': attention, 'kind': kind, 'reason': sent['reason'], 'stated': stated_reason is not None},
                'origin': origin_of(where, about), 'skipped': facts['skipped'], 'read': read, 'named_by': named_by,
                'folder': None if origin.get('repository_id') else _number_folder(source, entry, caller, show)}

    def _record(self, plan: dict, bundle: dict, label: str, created_at: str, past: dict) -> dict:
        """The record of a registration worked out (`_work_out`), with its request, before anything was sent."""
        content, artifact, attention = plan['content'], plan['artifact'], plan['attention']
        summary, entry, read = plan['sent']['summary'], bundle['entry'], plan['read']
        request = _dump(build_request(
            self.setting, rid=plan['rid'], project=plan['project'], work=plan['work'], artifact=artifact,
            revision={'id': content['version_id'], 'label': sent_label(label, self.store.host), 'created_at': created_at,
                      **({'summary': summary} if summary else {})},
            attention=attention, origin=plan['origin'],
            handed=handed_over(bundle, plan['skipped'], laptop=self.inbox is None, **past),
            entry=entry, include=[row['path'] for row in content['files'] if row['path'] != entry]))
        return {
            'schema': RECORD_SCHEMA, 'registration_id': plan['rid'], 'root': self.store.key, 'artifact_id': artifact['id'],
            'version_id': content['version_id'], 'attention_id': attention['id'], 'attention': attention['kind'],
            'label': label, 'created_at': created_at, 'title': artifact['title'], 'request': request,
            'bundle_sha256': content['bundle_sha256'], 'sent': plan['sent'], 'state': 'fixing', 'first_at': _utc(),
            'tries': 0, **({'page': plan['page']} if plan['page'] else {}),
            **({'folder': plan['folder']} if plan['folder'] else {}),
            **({'source': bundle['source'], 'metas': sorted(set(read)), 'named_by': plan['named_by'],
                'place': index_page.confirmed_project(bundle.get('caller'))} if read is not None else {})}

    def _hand_over(self, facts: dict, bundle, root, files, asked, show, past) -> None:
        store, token = self.store, bundle['token']
        mark = {'root': store.key, 'order': bundle.get('order')}     # which hand-over of the page this is
        plan = self._work_out(facts, bundle, root, files, asked, show)
        if isinstance(plan, str):
            facts['unsent'] = plan
            store.point(token, {**mark, 'unsent': plan, **({'skipped': facts['skipped']} if 'skipped' in facts else {})})
            return
        content, artifact_id, rid = plan['content'], plan['artifact']['id'], plan['rid']
        version_id = content['version_id']
        pointer = {**mark, 'registration_id': rid, 'artifact_id': artifact_id, 'version_id': version_id,
                   'skipped': plan['skipped']}
        store.point(token, pointer)      # first, when it can: `--status` names what the page's last hand-over registers
        with _flock(store.records / artifact_key(artifact_id) / '.lock', HOLD_SECONDS) as held:
            if not held:
                raise Deferred('lock', store.records / artifact_key(artifact_id) / '.lock')
            record = store.read(artifact_id, rid)
            # A request Cairn does not hold and that has words from a blocked folder is made anew, from the files there now.
            anew = record is not None and self.elsewhere is not None and record['state'] != 'accepted' \
                and not record.get('placed') and self.elsewhere.blocked(record) in UNSENT_REASONS
            if record is None or anew:
                record = store.write(self._record(plan, bundle, *store.label_for(artifact_id, version_id), past),
                                     fresh=not anew, wait=HOLD_SECONDS)
        kept = not_taken(record.get('sent') or {}, plan['given'])
        if kept:
            facts['not_taken'] = kept
            store.point(token, {**pointer, 'not_taken': kept})
        if record['state'] == 'accepted':       # received before: nothing is called
            return
        manifest = _dump({'schema': 'hearting-delivery-manifest/v1', 'bundle_rule': 'hearting-bundle/v1',
                          'artifact_id': artifact_id, 'version_id': version_id,
                          'bundle_sha256': content['bundle_sha256'], 'entry': bundle['entry'], 'files': content['files'],
                          'bytes': content['bytes'], 'created_at': record['created_at'],
                          **({'page': record['page']} if isinstance(record.get('page'), dict) else {})})
        self._try(facts, artifact_id, rid, (Path(bundle['source']), content['files'], manifest))

    def _try(self, facts: dict, artifact_id: str, rid: str, source=None) -> None:
        """This command's own call for one page, and what it met."""
        result = self._attempt(artifact_id, rid, CALL_SECONDS, wait=HOLD_SECONDS, source=source)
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
                return self._outcome(record, again=True)
            if source is None and record['state'] not in ('pending', 'fixing'):
                return None         # refused or no longer sendable: only handing it over again moves it
            answer = self.inbox.result(record) if self.inbox is not None else None
            if answer is not None:
                return self._settle(record, answer)
            if self.elsewhere is not None:
                now = record if source is None else {**record, 'source': str(source[0])}    # where its files are from
                reason = self.elsewhere.blocked(now)
                if reason in UNSENT_REASONS:
                    if _placed(record):     # there already: its answer is still read, and it never goes again
                        return self._settle(record, self.inbox.waiting(record))
                    now.pop('placed', None)
                    return outcome(store.write({**now, 'state': 'unsent', 'reason': reason}))
                record = now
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
            if self.server is not None:
                return self._send_over(record, timeout, held)
            return self._settle(record, self.inbox.send(record, store, held)
                                if self.inbox is not None else call(self.setting, store.copy(rid) / REQUEST, rid, timeout))

    def _send_over(self, record: dict, timeout: float, held: tuple) -> dict:
        """Send the copy to the server with Cairn in a process of its own, waited for at most `timeout`.

        That process (`send_on`) makes the one ssh call and settles the record.
        A copy the line does not carry in this command's time is not cut off
        and begun again each time: the process goes on with it after the
        command, as long as bytes go (`send_on`), holding the registration's
        lock, so nothing sends the same one beside it. It ends with that one copy.
        """
        from page_delivery import server_environment    # without what marks a worker's own processes: it outlives one
        store = self.store
        if self.server.stalled:
            return self._settle(record, {'state': 'pending', 'reason': 'waiting'})
        record = store.write({**{k: v for k, v in record.items() if k not in ANSWER_KEYS}, 'reason': 'server-sending'})
        if record['state'] != 'pending':
            return self._outcome(record, again=True)
        lock = fcntl.fcntl(held[0], fcntl.F_DUPFD_CLOEXEC, 3)       # the same lock, clear of the child's own stdio
        try:
            with open(store.base.parent / 'server.log', 'ab') as log:
                child = subprocess.Popen(
                    [sys.executable, str(Path(__file__).resolve()), '__send', str(lock), str(store.base.parent),
                     record['artifact_id'], record['registration_id']], stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                    cwd=str(store.base), env=server_environment(), start_new_session=True, pass_fds=(lock,))
        except OSError:
            return self._settle(record, {'state': 'pending', 'reason': 'launch'})
        finally:
            os.close(lock)
        end_with_test(child)
        with contextlib.suppress(subprocess.TimeoutExpired):
            child.wait(timeout=timeout)
        record = store.read(record['artifact_id'], record['registration_id']) or record
        if child.returncode is not None and record.get('reason') == 'server-sending':     # it ended without a word
            return self._settle(record, {'state': 'pending', 'reason': 'error'})
        if record.get('reason') in AWAY_REASONS or record.get('reason') == 'server-sending':
            self.server.left = 0.0      # it takes nothing now, or the line is taken: the rest waits for the next command
        return self._outcome(record)

    def _settle(self, record: dict, result: dict) -> dict:
        """Write what one try came to and show the record that stands (its registration is held)."""
        now = _utc()
        update = {k: v for k, v in record.items() if k not in ANSWER_KEYS}
        update.update(result, tries=int(record.get('tries') or 0) + 1, last_try_at=now)
        if result['state'] == 'accepted':
            update['accepted_at'] = now
        if result['state'] != 'pending':
            update.pop('placed', None)          # answered: handing it over again is another placement
        standing = self.store.write(update)
        if standing['state'] == 'accepted':     # the copy has done its work; the record and request stay
            self.store.drop_copy(standing)
        return self._outcome(standing, **({'again': True} if standing is not update else {}))

    def _outcome(self, record: dict, **extra) -> dict:
        """`outcome`, saying of what went through an inbox that a folder of it was blocked only afterwards."""
        with contextlib.suppress(Exception):        # a word beside the state, never a reason not to show it
            if self.elsewhere is not None and _left(record) and self.elsewhere.blocked(record) == 'blocked-folder':
                extra['blocked_since'] = True
        return outcome(record, **extra)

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
                if _unnamed(record):
                    self.unnamed.append((record['artifact_id'], rid, record['folder']))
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
            if left < 3 or (self.elsewhere is not None and self.elsewhere.stalled):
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

    def ask_reached(self, bundles: list[dict]) -> None:
        """`--status`: whether the shown pages Cairn received are on the laptop, asked once (`cairn reached`).

        `bundles`, newest first; each one answered gets `reached` in its `info`.
        Nothing is asked with the laptop copy kept (it says that itself) or
        through an inbox (no command there). A Cairn that does not answer in
        time, or does not know the question, adds no line and fails nothing.
        """
        if self.store is None or self.keep or self.inbox is not None or self.server and self.server.stalled:
            return
        with contextlib.suppress(Exception):
            asked = {}
            for bundle in bundles:
                info = self.info(bundle)
                if info and info.get('state') == 'accepted':
                    asked[bundle['token']] = self._numbers(info)
            ids = list(dict.fromkeys(rid for rids in asked.values() for rid in rids))[:REACHED_MAX]
            if not ids:
                return
            got = exchange(_asking(self.setting), 'reached', {'schema': REACHED_SCHEMA, 'registration_ids': ids},
                           REACHED_SECONDS)
            answers = {} if _unanswered(got) else _reached_answers(got['reply'])
            for token, rids in asked.items():
                known = [answers[rid] for rid in rids if rid in answers]
                if known:   # Cairn may know the version only by the number it first received it under
                    self.shown[token]['reached'] = next((a for a in known if a['status'] != 'unknown'), known[0])

    def _numbers(self, info: dict) -> list[str]:
        """The registration's own number, then those Cairn also received its version under, the first one first."""
        rids = [info['registration_id']]
        with contextlib.suppress(Exception):    # one that cannot be read now: the own number alone
            record = self.store.read(info['artifact_id'], rids[0])
            others = sorted(self.store.received_also(record), key=lambda r: r.get('sequence') or 0)
            rids += [other['registration_id'] for other in others]
        return rids

    def _answer(self, facts: dict) -> dict:
        """This hand-over's line, only from the record of the version and request it worked out."""
        extra = {k: facts[k] for k in ('not_taken', 'skipped', 'skipped_files') if facts.get(k)}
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
            info = self._outcome(record, **extra)
            if not facts.get('took'):
                info['again'] = True
            return info
        if mine and record['state'] in ('fix', 'unsent') and not own:
            return self._outcome(record, **extra)
        # Not received (yet), or this hand-over could not do its work (an earlier refusal is not its answer):
        # its own version and request, and why.
        info = {k: v for k, v in self._outcome(record, **extra).items() if k not in ANSWER_KEYS} if mine else {
            **{key: facts[name] for key, name in (('registration_id', 'rid'), ('artifact_id', 'artifact_id'),
                                                  ('version_id', 'version_id'), ('attention_id', 'attention_id'))
               if facts.get(name)}, **extra}
        reason = own or (record.get('reason') if mine else None) or 'waiting'
        # In the queue only when its copy is there and its record does not say refused or unsent.
        queued = self.store.queued(facts.get('rid')) and not (mine and record['state'] in ('fix', 'unsent'))
        info.update(state='pending' if queued or reason == 'held' else 'deferred', reason=reason, **cause)
        if reason == 'inbox-paused' and mine and record.get('detail'):      # Cairn's words on why the answer is late
            info['detail'] = record['detail']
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
            info = self._outcome(record, **info)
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
        lines = [line(info, self.t), reached_line(info, self.t)]
        if info.get('stale'):
            lines.append(self.t('show.cairn.stale'))
        # The question that asks for it says so with `--about`: the command as it is to be run.
        if (bundle.get('token') in self.own and self.inbox is None and info.get('state') in ('accepted', 'pending')
                and (bundle.get('asked') or {}).get('ask') in ('select', 'approve')):
            lines.append(self.t('show.cairn.ask_about', id=bundle['id']))
        if info.get('skipped'):
            lines.append(self.t('show.cairn.skipped_one' if info['skipped'] == 1 else 'show.cairn.skipped',
                                count=info['skipped']))
        if info.get('skipped_files'):
            lines.append(self.t('show.cairn.skipped_files', names=', '.join(map(repr, info['skipped_files']))))
        # Why the person should look and what the page is (Cairn shows both), only who hands it over knows. They were
        # settled as this version was registered, so the word is for the next hand-over.
        if bundle.get('token') in self.own and info.get('state') in ('accepted', 'pending') and not info.get('again'):
            asked = bundle.get('asked') or {}
            if not asked.get('reason') and not asked.get('ask'):
                lines.append(self.t('show.cairn.reason_unsaid'))
            if (asked.get('kind', 'document') in ('document', 'other')
                    and Path(bundle['entry']).suffix.lower() in ('.html', '.htm', '.md')):
                lines.append(self.t('show.cairn.kind_unsaid'))
        return [x for x in lines if x]

    def head_lines(self) -> list[str]:
        return [x for x in [setting_line(self.setting, self.t)] if x]

    def person_lines(self, bundle: dict, links: list[str], *, listed: bool = False, named: str = '') -> list[str]:
        """What to give the person about this page; `links`: its link or no-link lines.

        Received: the one line naming it by the title and version Cairn shows, and
        nothing that says where its files are. Else why it is not there, then
        `links`. Without a setting: `links` alone. `listed` (`--status`): the
        person may have seen it, so no section of Cairn's is named. `named` heads
        the lines that do not name their page themselves.
        """
        head = f'{named}: ' if named else ''
        if not self.on:
            return [head + x for x in links]
        info = self.info(bundle)
        # A setting that cannot be used is one line for the whole command (`head_lines`).
        said = line(info, self.t) if info else None
        stale = [self.t('show.cairn.stale')] if info and info.get('stale') else []
        if info and info.get('state') == 'accepted':
            said = received_line(info, self.t, None if listed or info.get('again') else self._section(info))
            return [said + _documents(bundle, self.t)
                    + (' · ' + self.t('show.person.app_off') if _app_away(info.get('reached')) else '')] + stale
        if not said and self.store is not None:
            said = self.t('show.cairn.no_record')
        return ([head + said] if said else []) + stale + [head + x for x in links]

    def _section(self, info: dict) -> str | None:
        """Where Cairn's 산출물 screen puts what was just received (its `standReceived`); None when it cannot be told.

        `now` (지금 볼 것) holds what the person is asked to do or was given a
        reason for, handed over today or yesterday; anything else stands under
        the day it was handed over (건넨 것). A version received before under
        another request may be one the person has checked off in Cairn, which
        keeps it out of `now`: nothing here knows that, so no section is named.
        """
        with contextlib.suppress(Exception):
            record = self.store.read(info['artifact_id'], info['registration_id'])
            if self.store.received_before(record):
                return None
            request = json.loads(record['request'])
            attention, at = request['attention'], _ms(request['handed']['at'])
            day = lambda ms: (ms + 9 * 3_600_000) // 86_400_000       # Cairn counts the days in Korea
            if (attention['kind'] in ASKS or attention.get('stated')) and day(_now_ms()) - day(at) <= 1:
                return 'now'
            return 'handed'
        return None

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
            if self.store.host:
                out['host'] = self.store.host
        try:
            retried = [self._noted({**{k: v for k, v in item.items() if k != 'page_name'}, 'page': item['page_name']},
                                   earlier=True) for item in self.earlier()]
        except Exception:  # noqa: BLE001
            retried = []
        out.update(retried=retried, deferred=self.deferred, **({'blocked': self.blocked} if self.blocked else {}),
                   **({'error': self.failed} if self.failed else {}))
        return {'cairn': out}


# ---------------------------------------------------------------- joining Cairn (`hearting connect cairn`)

def find_command() -> str | None:
    """The `cairn` command of this computer, by the path it is reached at (not where a link leads); None without one."""
    for found in (shutil.which('cairn'), str(Path.home() / '.local' / 'bin' / 'cairn')):
        if found and _runnable(found):
            return os.path.abspath(found)
    return None


def _asking(setting: dict) -> dict:
    """The way `contracts` and `listed` are asked: they are the `cairn` command's alone (Cairn's `cli.mjs`, which a
    `cli_path` setting names, has neither), so such a setting is asked through this computer's command when it has one.
    """
    command = find_command() if 'cli_path' in setting else None
    return {'cairn_command': command, 'server_root': setting['server_root']} if command else setting


def _is_trial(request: dict) -> bool:
    project = request.get('project')
    return isinstance(project, dict) and project.get('id') == 'proj_' + _h(TRIAL_KEY)


def _trial_environment() -> dict:
    """Without the synthetic switch: with it Cairn stores a synthetic request as a real one and never takes it away."""
    return {key: value for key, value in call_environment().items() if key != SYNTHETIC_ENV}


def _raw(code: int, stdout: bytes, rid: str) -> dict:
    """An answer as it came, for the calls that register nothing; `busy` is still tried again (`call`)."""
    return {'state': 'pending', 'reason': 'busy' if code == 75 else None, 'exit': code, 'reply': _reply(stdout)}


@contextlib.contextmanager
def _scratch():
    """A folder of this command's own below the state folder, for what one call to Cairn reads."""
    base = show_state() / 'cairn'
    _mkdirs(base.parent)        # `hearting show`'s own folder is private, whoever makes it first
    _mkdirs(base)
    with tempfile.TemporaryDirectory(prefix='.connect-', dir=base) as folder:
        yield Path(folder)


def exchange(setting: dict, command: str, request: dict | None, seconds: float) -> dict:
    """One question to the Cairn a setting goes to: its `exit` and `reply`, or the `reason` it was not answered."""
    if 'cairn_server' in setting:
        with _scratch() as folder:
            # The line carries a request; for `contracts`, which takes none, it names the command alone.
            _write_private(folder / REQUEST, _dump(request if request is not None else {'schema': CONTRACTS_SCHEMA}))
            return CairnServer(setting).exchange({REQUEST: folder / REQUEST}, seconds)
    if request is None:
        got = call(setting, None, '', seconds, command, _raw)
    else:
        with _scratch() as folder:
            _write_private(folder / REQUEST, _dump(request))
            got = call(setting, folder / REQUEST, '', seconds, command, _raw)
    return {'exit': got['exit'], 'reply': got['reply']} if 'exit' in got else {'reason': got.get('reason') or 'error'}


def _unanswered(got: dict) -> str | None:
    """Why `exchange` brought no answer to judge; None when the command answered `0` with one line."""
    if 'exit' not in got:
        return got['reason']
    code = got['exit']
    if code:
        return {2: 'usage', 4: 'rejected', 75: 'busy'}.get(code, 'error')
    return None if isinstance(got['reply'], dict) else 'unreadable'


def contracts(setting: dict, seconds: float | None = None) -> dict:
    """`cairn contracts`: `{'ok': True, 'state', 'server_root', 'accepts'}`, or why not (`old`: it does not know it)."""
    got = exchange(setting, 'contracts', None, seconds or CONTRACTS_SECONDS)
    why = _unanswered(got)
    if why:
        # A Hearting from before `contracts` crossed takes the question for a copy and refuses it.
        return {'ok': False, 'reason': {'usage': 'old', 'server-refused-copy': 'hearting-too-old'}.get(why, why)}
    reply = got['reply']
    root, accepts = reply.get('server_root'), reply.get('accepts')
    if reply.get('schema') != CONTRACTS_SCHEMA or reply.get('state') not in ('on', 'off') \
            or not isinstance(root, str) or not _absolute(root):
        return {'ok': False, 'reason': 'unreadable'}
    return {'ok': True, 'state': reply['state'], 'server_root': root,
            'accepts': accepts if isinstance(accepts, list) else []}


def _reached_answers(reply: dict) -> dict[str, dict]:
    """`cairn reached`'s answer by registration ID; nothing from one that is not in its agreed shape."""
    items, seen = reply.get('items'), reply.get('laptop_seen_at')
    if reply.get('ok') is not True or not isinstance(items, list) or seen is not None and _ms(seen) is None:
        return {}
    return {item['registration_id']: {'status': item['status'],
                                      'at': item.get('at') if _ms(item.get('at')) is not None else None,
                                      'laptop_seen_at': seen}
            for item in items if item.get('status') in ('arrived', 'waiting', 'not-coming', 'unknown')}


def question_words(row: dict, state: str, since: float) -> dict:
    """The `question` of a `cairn.told/v1` request: how a question (its `human_wait_state` row) stands, all of it.

    No answer goes of a secret question, nor of one without choices that the next words typed in its window ended:
    whether those were its answer is not known.
    """
    words = {'id': row['id'], 'state': state, 'asked_at': _utc(int(row['since'] * 1000))}
    if state != 'asked':
        words['ended_at'] = _utc(int(since * 1000))
        if state == 'answered':
            end, asked = row.get('completion') or {}, row['detail']['questions'][0]
            typed = end.get('actor') == 'direct'
            words['where'] = 'panel' if end.get('actor') == 'fleet' else 'session'
            answer = None if asked.get('is_secret') or typed and not asked['choices'] else \
                _clip(' — '.join(filter(None, (end.get('answer'), end.get('note')))), MAX_ANSWER)
            words.update({'answer': answer} if answer else {})
    return words


def turn_on(command: str) -> str | None:
    """`cairn on`, run as the person would (it may start services): None when it says it did, else why not."""
    got = _run_once({'cairn_command': command}, None, '', ON_SECONDS, 'on',
                    lambda code, stdout, rid: {'state': 'done', 'exit': code}, dict(os.environ))
    if 'exit' not in got:
        return got.get('reason') or 'error'
    return None if got['exit'] == 0 else {2: 'cannot-on', 75: 'busy'}.get(got['exit'], 'error')


def _outdated(setting: dict, schema: str) -> bool:
    """After exit 2: whether `contracts`, asked again, shows a Cairn from before this request."""
    said = contracts(_asking(setting))
    if not said['ok']:
        return said['reason'] == 'old'
    names = said['accepts']
    return bool(names) and all(isinstance(name, str) for name in names) \
        and schema not in names and COMMANDS[schema] not in names


def _trial(setting: dict, folder: Path, words: dict) -> tuple[str, dict[str, Path]]:
    """A registration of one small page made only to be looked for: (its ID, its files by their names in a copy).

    Its own project and work, `"synthetic": true` whatever the setting says. Its
    page and its artifact ID carry this server's name and the time, so no two
    servers and no two calls send the same thing (Cairn would answer `duplicate`
    and not list the second). It is no hand-over: no record is kept and no copy
    waits. Cairn takes it away by itself.
    """
    title, host, now = words['title'], setting.get('host', ''), _utc()
    server = host or other_servers()[0]
    page = folder / READING / 'index.html'
    _mkdirs(page.parent)
    _write_private(page, f'<!doctype html>\n<meta charset="utf-8">\n<title>{title}</title>\n<h1>{title}</h1>\n'
                         f'<p>{words["body"]}</p>\n<p>{server} · {now}</p>\n')
    sha, size = _sha_file(page)
    rows = [{'path': 'index.html', 'bytes': size, 'sha256': sha}]
    bundle = _listing_hash(rows)
    project = {'id': 'proj_' + _h(TRIAL_KEY), 'title': title}
    work = {'id': 'work_' + _h(project['id'] + '\nconnect-check'), 'title': title}
    artifact_id, version = 'show_' + _h(f'{TRIAL_KEY}\n{server}\n{now}\n{secrets.token_hex(16)}'), bundle[:16]
    attention = attention_id(project['id'], work['id'], artifact_id, 'new_result')
    rid = registration_id(artifact_id, version, attention, host)
    request = build_request(
        {**setting, 'synthetic': True}, rid=rid, project=project, work=work,
        artifact={'id': artifact_id, 'title': title, 'kind': 'document'},
        revision={'id': version, 'label': sent_label('v1', host), 'created_at': now},
        attention={'id': attention, 'kind': 'new_result', 'reason': words['reason'], 'stated': False},
        origin={}, handed={'at': now}, entry='index.html', include=[])
    _write_private(folder / REQUEST, _dump(request))
    _write_private(folder / MANIFEST, _dump({
        'schema': 'hearting-delivery-manifest/v1', 'bundle_rule': 'hearting-bundle/v1', 'artifact_id': artifact_id,
        'version_id': version, 'bundle_sha256': bundle, 'entry': 'index.html', 'files': rows, 'bytes': size,
        'created_at': now}))
    return rid, {name: folder / name for name in (REQUEST, MANIFEST, f'{READING}/index.html')}


def try_listed(setting: dict, words: dict) -> dict:
    """The two looks behind "connected": a trial is received, then Cairn says it is listed.

    `{'ok': True}`, else `{'ok': False, 'why': <reason>, 'detail': Cairn's words
    or None}`; `why` is `old` when an unknown request turns out to be an older Cairn.
    """
    with _scratch() as folder:
        rid, files = _trial(setting, folder, words)
        got = CairnServer(setting).ask(files, rid, TRIAL_SECONDS) if 'cairn_server' in setting \
            else call(setting, files[REQUEST], rid, CALL_SECONDS, env=_trial_environment())
    if got.get('state') != 'accepted':
        if got.get('state') == 'fix':
            why = 'usage' if got.get('code') == 2 else 'rejected'
            if why == 'usage' and _outdated(setting, SCHEMA):
                why = 'old'
            return {'ok': False, 'why': why, 'detail': got.get('detail') or got.get('reason')}
        return {'ok': False, 'why': got.get('reason') or 'error', 'detail': None}
    asked = exchange(_asking(setting), 'listed', {'schema': LISTED_SCHEMA, 'registration_id': rid},
                     FIND_SECONDS if 'cairn_server' in setting else CALL_SECONDS)
    why = _unanswered(asked)
    if why is None:
        reply = asked['reply']
        if reply.get('ok') is True and reply.get('registration_id') == rid:
            if reply.get('status') == 'listed':
                return {'ok': True}
            why = 'not-listed' if reply.get('status') == 'not-listed' else 'unreadable'
        else:
            why = 'unreadable'
    elif why == 'usage' and _outdated(setting, LISTED_SCHEMA):
        why = 'old'
    return {'ok': False, 'why': why, 'detail': None}


def other_servers() -> tuple[str, list[str]]:
    """(this host's name in IDs, the other registered servers)."""
    own, others = _peer_servers().servers()
    return _own_name(own), list(others)


def server_way(name: str, host: str) -> dict:
    """What `exchange` needs to reach another registered server's Cairn."""
    return {'cairn_server': name, 'host': host, 'blocked_folders': []}


def ask_servers(names: list[str], host: str) -> dict[str, dict]:
    """`contracts` of each named server, asked side by side."""
    if not names:
        return {}
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=min(16, len(names))) as pool:
        return dict(zip(names, pool.map(lambda name: contracts(server_way(name, host), FIND_SECONDS), names)))


# -- the setting file, written and put aside only here and only for connect and disconnect

def off_path() -> Path:
    path = config_path()
    return path.with_name(path.name + '.off')


def _put_aside() -> tuple[dict | None, str]:
    """(the setting put aside, or None without one; why the file there cannot be read)."""
    off = off_path()
    if not os.path.lexists(off):
        return None, ''
    if off.is_symlink() or not off.is_file():
        return None, 'not-file'
    try:
        old = json.loads(off.read_text(encoding='utf-8'))
    except (UnicodeError, ValueError, RecursionError):
        return None, 'json'
    except OSError:
        return None, 'unreadable'
    return (old, '') if isinstance(old, dict) else (None, 'schema')


def _sends_to_laptop() -> bool:
    """Whether hand-overs from this computer go to a laptop while Cairn is not set up (`hearting show`'s rule)."""
    import page_delivery        # only writing a setting needs it
    try:
        return bool(page_delivery._laptop_of(page_delivery.read_config(), None))
    except page_delivery.ShowError:
        return False


def write_setting(way: dict) -> dict:
    """Write a setting where there is none, with the values the person had in the one put aside.

    Without one, a laptop copy that goes on now is kept going (`laptop_copy`). `{'ok': True, 'carried': names}`;
    `{'ok': False, 'problem', 'key'}` when the file put aside cannot be read, never taken as empty (the person's
    `blocked_folders` are in it), or its values would make a setting that cannot be used. Nothing that is there is
    ever written over (OSError when it cannot be written).
    """
    path = config_path()
    old, problem = _put_aside()
    if problem:
        return {'ok': False, 'problem': problem, 'key': ''}
    carried = {key: value for key, value in (old or {}).items() if key not in WAY_KEYS and key != 'schema_version'}
    keep = {'laptop_copy': 'keep'} if old is None and _sends_to_laptop() else carried
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f'.{path.name}.{os.getpid()}.{secrets.token_hex(3)}.tmp')
    try:
        tmp.write_text(json.dumps({'schema_version': 1, **way, **keep}, ensure_ascii=False, indent=2) + '\n',
                       encoding='utf-8')
        check = load(tmp)
        if check['state'] != 'valid':
            return {'ok': False, 'problem': check['problem'], 'key': check['key']}
        os.link(tmp, path)          # refuses a file that is there
    finally:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
    return {'ok': True, 'carried': list(carried)}


def set_aside() -> Path | None:
    """Move the setting to `.off`; None when it is gone already (another window put it aside).

    An earlier one there is first given a second name (`.off.1`, ...), so `.off` is never missing and the setting
    takes its place in one step: of two windows only one moves it, and nothing put aside is written over.
    """
    path, off = config_path(), off_path()
    if not os.path.lexists(path):
        return None
    if os.path.lexists(off):
        try:
            same = not off.is_symlink() and not path.is_symlink() and off.read_bytes() == path.read_bytes()
        except OSError:
            same = False
        number = 1
        while not same:
            try:
                os.link(off, off.with_name(f'{off.name}.{number}'), follow_symlinks=False)
                break
            except FileExistsError:
                number += 1
    try:
        os.replace(path, off)
    except FileNotFoundError:
        return None
    return off


def waiting_count(setting: dict) -> int:
    """How many registrations still wait to be sent by this setting (by any, when the file does not tell)."""
    base = show_state() / 'cairn'
    if setting.get('state') == 'valid':
        keys = [Store(show_state(), setting.get('server_root', ''), setting.get('host', ''), True,
                      setting.get('cairn_server', '')).key]
    else:
        try:
            keys = _names(base / 'pending')
        except Deferred:
            return 0
    count = 0
    for key in keys:
        try:
            names = _names(base / 'pending' / key)
        except Deferred:
            continue
        count += sum(1 for rid in names if not rid.startswith('.') and not _settled(base / 'records', key, rid))
    return count


# -- the last check, shown by `hearting connect`; never a condition of anything

def _check_note() -> Path:
    return show_state().parent / 'cairn-connect.json'


def _target(setting: dict) -> str:
    if 'cairn_server' in setting:
        return server_key(setting['cairn_server'])
    return root_key(setting['server_root']) if 'server_root' in setting else ''


def note_check(setting: dict, ok: bool) -> None:
    with contextlib.suppress(OSError):
        _write_private(_check_note(), _dump({'at': _utc(), 'ok': ok, 'target': _target(setting)}))


def last_check(setting: dict) -> tuple[bool, float] | None:
    """(whether it was confirmed, when in epoch seconds) of the last check of the Cairn this setting goes to."""
    try:
        note = json.loads(_check_note().read_text(encoding='utf-8'))
        stamp = _ms(note['at'])
        if stamp is None or note['target'] != _target(setting) or not note['target']:
            return None
        return note['ok'] is True, stamp / 1000
    except (OSError, UnicodeError, ValueError, KeyError, TypeError, RecursionError):
        return None


def forget_check() -> None:
    with contextlib.suppress(OSError):
        os.unlink(_check_note())


# ---------------------------------------------------------------- lines

def _why(info: dict, t) -> str:
    """Why a registration waits."""
    reason = info.get('reason')
    if reason == 'inbox-paused':
        return t('show.cairn.why.inbox-paused', detail=info.get('detail') or '?')
    if reason in CALL_REASONS:      # the words messages between servers already have
        return t('show.cairn.why.server', why=t('notice.servers.' + reason.replace('-', '_')))
    return t('show.cairn.why.' + (reason if reason in WAIT_REASONS else 'waiting'))


def _since(info: dict, t) -> str:
    return ' · ' + t('show.cairn.blocked_since') if info.get('blocked_since') else ''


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
    elif state in ('pending', 'fixing') and reason in GOING_ON:
        text = t('show.cairn.placing', which=which, reason=_why(info, t))
    elif state in ('pending', 'fixing', 'deferred'):
        why = _why(info, t)
        text = t('show.cairn.pending' if state != 'deferred' else 'show.cairn.hand_again', which=which, reason=why)
    else:
        return None
    return text + _not_taken(info, t) + _since(info, t)


def _clock(stamp: str) -> str:
    """A time Cairn gave, on this computer's clock."""
    return time.strftime('%m-%d %H:%M', time.localtime(_ms(stamp) / 1000))


def _app_away(reached: dict | None) -> bool:
    """Waiting for a laptop whose Cairn app has not asked lately, or never."""
    if not reached or reached['status'] != 'waiting':
        return False
    seen = reached['laptop_seen_at']
    return seen is None or _now_ms() - _ms(seen) > APP_ON_SECONDS * 1000


def reached_line(info: dict, t) -> str | None:
    """Where a received page stands on the way to the laptop (`Turn.ask_reached`); None when Cairn did not tell."""
    reached = info.get('reached') or {}
    status = reached.get('status')
    if status == 'arrived':
        return t('show.cairn.reached.arrived', when=f" ({_clock(reached['at'])})" if reached['at'] else '')
    if status == 'not-coming':
        return t('show.cairn.reached.not-coming')
    if status != 'waiting':
        return None
    seen = reached['laptop_seen_at']
    if seen is None:
        return t('show.cairn.reached.waiting_never')
    return t('show.cairn.reached.waiting_since', when=_clock(seen)) if _app_away(reached) else \
        t('show.cairn.reached.waiting')


def received_line(info: dict, t, section: str | None) -> str:
    """The line a person is given for a received page: its title and version as Cairn shows them.

    `section` (`now` or `handed`) says where a page just received stands; None
    for one the person may have seen.
    """
    key = 'show.person.' + (section or 'there')
    return t(key, title=info.get('title') or info.get('artifact_id'), label=info.get('label') or '?') \
        + _not_taken(info, t)


def _documents(bundle: dict, t) -> str:
    """What a folder without a page holds, by name: its title alone does not say that there is more than one file."""
    names = bundle.get('documents') or []
    if not names:
        return ''
    shown, more = names[:MAX_NAMED], bundle['files'] - len(names[:MAX_NAMED])
    return ' · ' + t('show.person.documents', count=bundle['files'], names=', '.join(shown) + (', …' if more > 0 else ''))


def _not_taken(info: dict, t) -> str:
    fields = [f for f in info.get('not_taken') or () if f in KEPT_FIELDS]
    return ' · ' + t('show.cairn.not_taken', fields=', '.join(t('show.cairn.field.' + f) for f in fields)) if fields else ''


def page_name(info: dict) -> str:
    """The page a registration belongs to, as `hearting show` heads its block (`name [id]`); else its title."""
    page = info.get('page') if isinstance(info.get('page'), dict) else {}
    name, pid = _clip(page.get('name'), 120), _clip(page.get('id'), 32)
    if name:
        return f'{name} [{pid}]' if pid else name
    return _clip(info.get('title'), 120) or _clip(info.get('artifact_id'), 120) or '?'


def came_of(info: dict, t) -> str | None:
    """What came of one registration in a list of many: received, refused, waiting or not registered, and why."""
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
    elif state in ('pending', 'fixing') and reason in GOING_ON:
        what = t('show.cairn.earlier.placing', reason=_why(info, t))
    elif state in ('pending', 'fixing', 'deferred'):
        what = t('show.cairn.earlier.pending', reason=_why(info, t))
    else:
        return None
    return what + _since(info, t)


def earlier_line(info: dict, page: str, t) -> str | None:
    """The one line for an earlier registration tried again: its page, its version, and what came of it."""
    what = came_of(info, t)
    return what and t('show.cairn.earlier.item', page=page, label=info.get('label') or '?', what=what)


def setting_line(setting: dict, t) -> str | None:
    if setting.get('state') != 'invalid':
        return None
    detail = t('show.cairn.problem.' + setting['problem'], key=setting.get('key') or '')
    # A file that cannot be read, or its `laptop_copy` line: it does not tell to keep the copy, so none is made.
    untold = setting['problem'] in ('json', 'not-file', 'unreadable', 'laptop-copy')
    return t('show.cairn.config_no_copy' if untold else 'show.cairn.config', path=setting['path'], detail=detail)


def retry_waiting() -> None:
    """The entrance refresh worker's turn: what waits, tried once more in this environment's own state folder."""
    Turn(show_state()).sweep()


# ---------------------------------------------------------------- hidden parts

def send_on(lock: int, state: Path, artifact_id: str, rid: str) -> int:
    """What `Turn._send_over` started: one waiting copy to the server with Cairn, and what it came to in the record.

    It has the registration's lock from the command (`lock`), and lets go of it by ending. The copy takes the time the
    line needs. Standing still ends it: a dead line by KEEP_ALIVE, no more bytes there by that server's IDLE_SECONDS, a
    command there that neither reads nor answers by STILL_SECONDS here.
    """
    def stands_still(*_):
        raise subprocess.TimeoutExpired('ssh', STILL_SECONDS)      # ssh ends as at a time limit (`remote`)

    os.set_inheritable(lock, False)
    turn = Turn(state)
    store = turn.store
    store._held[(store.key, rid)] = (lock,)
    record, copy = store.read(artifact_id, rid), store.copy(rid)
    rows = json.loads(_read_bytes(copy / MANIFEST))['files']
    files = {name: copy / name for name in (REQUEST, MANIFEST, *(f"{READING}/{row['path']}" for row in rows))}
    signal.signal(signal.SIGALRM, stands_still)
    signal.alarm(STILL_SECONDS)
    result = turn.server.ask(files, rid, None, lambda: signal.alarm(STILL_SECONDS))
    signal.alarm(0)
    turn._settle(record, result)
    return 0


def told(lock: int) -> int:
    """What `human_wait_state` started: Cairn hears how the questions about handed pages stand (`cairn.told/v1`).

    It holds their lock (`lock`) and lets go of it by ending. What Cairn took is noted on the question; what it did
    not (it does not answer, does not know the contract yet, has not received the page) stays owed for a later one.
    """
    import human_wait_state as waits

    def time_is_up(*_):
        raise _CutOff       # what one call left for Cairn to read goes with it

    os.set_inheritable(lock, False)
    signal.signal(signal.SIGALRM, time_is_up)
    signal.alarm(TELLING_SECONDS)
    turn, tried, takes = Turn(show_state(), dry=True), set(), None
    if turn.store is None or turn.inbox is not None:
        return 0
    way = _asking(turn.setting)
    # What came to be owed meanwhile found this one running and started none: it goes too.
    while owed := [one for one in waits.owed_to_cairn() if waits.owed_key(one) not in tried]:
        for row, state, page in owed:
            tried.add(waits.owed_key((row, state, page)))
            rid = page['registration_id']
            try:
                received = (turn.store.read(page['artifact_id'], rid) or {}).get('state') == 'accepted'
            except Deferred:
                received = False
            if not received:
                continue
            if takes is None:
                takes = TOLD_SCHEMA in contracts(way).get('accepts', ())
            if not takes:
                return 0
            got = exchange(way, 'told', {'schema': TOLD_SCHEMA, 'registration_id': rid,
                                         'question': question_words(row, state, waits.stands_since(row))}, TOLD_SECONDS)
            why = _unanswered(got)
            if why and why not in ('rejected', 'error', 'unreadable'):      # these are of this one alone
                return 0
            if not why and got['reply'].get('ok') is True and got['reply'].get('registration_id') == rid:
                unknown = str(got['reply'].get('status')).startswith('unknown')
                waits.note_told(row, page, 'unknown' if unknown else state)
    return 0


class _Refused(ValueError):
    """What arrived is not one whole copy as its own manifest says it is."""


class _CutOff(Exception):
    """Nothing more came for IDLE_SECONDS, or the connection ended."""


class _Incoming:
    """Standard input, no read of which waits longer than IDLE_SECONDS for something to come."""

    def read(self, size: int) -> bytes:
        signal.alarm(IDLE_SECONDS)
        try:
            return os.read(0, size)
        finally:
            signal.alarm(0)


def _unpack(stream, folder: Path) -> dict:
    """An arriving copy written below `folder`, never one byte its manifest does not name; its request.

    The request comes first, then the manifest, then the files. Raises on a
    link or anything else that is no regular file, a path that leaves
    `reading/`, a file the manifest does not have or has with other bytes, one
    that is missing, and more than MAX_BYTES. A notice (`arrival`, `origin`, `told`) and a question (`contracts`,
    `listed`, `reached`) are their request alone.
    """
    with tarfile.open(fileobj=stream, mode='r|', bufsize=1 << 20) as archive:
        def listed(name: str) -> dict:
            member = archive.next()
            if member is None or member.name != name or not member.isreg() or member.size > MAX_LISTS:
                raise _Refused(name)
            text = archive.extractfile(member).read().decode('utf-8')
            _write_private(folder / name, text)
            return json.loads(text)

        request = listed(REQUEST)
        rows = {} if request['schema'] in COMMANDS and request['schema'] != SCHEMA else \
            {f"{READING}/{row['path']}": row for row in listed(MANIFEST)['files']}
        if any({'', '.', '..'} & set(name.split('/')) for name in rows) \
                or any(type(row['bytes']) is not int or row['bytes'] < 0 for row in rows.values()) \
                or sum(row['bytes'] for row in rows.values()) > MAX_BYTES:
            raise _Refused(MANIFEST)
        while (member := archive.next()) is not None:
            row = rows.pop(member.name, None)
            if row is None or not member.isreg() or member.size != row['bytes']:
                raise _Refused(member.name)
            target = folder / member.name
            _mkdirs(target.parent)
            source, digest = archive.extractfile(member), hashlib.sha256()
            with os.fdopen(os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600), 'wb') as out:
                for chunk in iter(lambda: source.read(1 << 20), b''):
                    digest.update(chunk)
                    out.write(chunk)
            if digest.hexdigest() != row['sha256']:
                raise _Refused(member.name)
        if rows:
            raise _Refused('missing')
    return request


def arrive() -> int:
    """`cairn_register __arrive`: another server's waiting copy, registered on this host's own Cairn.

    Only a host whose setting names its own Cairn takes one; it is never sent
    on to a third. The copy is unpacked beside this host's waiting ones, under
    a name nothing there counts, given to the same `call` a hand-over here
    makes, and removed however this ends (what a killed one left goes with the
    half-made copies, `Turn._tidy`). The last line printed is the answer: the
    command's exit code and reply, or why it was not called.
    """
    ends = (signal.SIGHUP, signal.SIGTERM)

    def let_finish():
        for number in ends:     # a handler, not SIG_IGN: the command started here would inherit that
            signal.signal(number, lambda *_: None)

    def cut_off(*_):
        let_finish()        # once is enough: what follows removes the copy
        raise _CutOff

    for number in (signal.SIGALRM, *ends):
        signal.signal(number, cut_off)
    setting, said, folder = load(), [], None

    def hear(code: int, stdout: bytes, rid: str) -> dict:
        said[:] = code, _reply(stdout)
        return judge(code, stdout, rid)

    if setting['state'] != 'valid' or not ('cli_path' in setting or 'cairn_command' in setting):
        answer = {'reason': 'server-no-cairn'}
    else:
        try:
            folder = Store(show_state(), setting['server_root']).pending / f'.tmp-arrive-{secrets.token_hex(8)}'
            _mkdirs(folder)
            request = _unpack(_Incoming(), folder)
            let_finish()        # the command has its own limit
            command = COMMANDS[request['schema']]
            asked, rid = (None, '') if command == 'contracts' else \
                (folder / REQUEST, '' if command == 'reached' else request['registration_id'])
            way = _asking(setting) if command in ('contracts', 'listed', 'reached', 'told') else setting
            result = call(way, asked, rid, CALL_SECONDS, command, hear,
                          _trial_environment() if _is_trial(request) else None)
            answer = {'reason': result['reason']} if result.get('reason') in ('launch', 'timeout') else \
                {'exit': said[0], 'reply': said[1]}
        except (_CutOff, tarfile.TarError, OSError, ValueError, KeyError, TypeError, AttributeError, RecursionError):
            answer = {'reason': 'server-refused-copy'}
        finally:
            if folder is not None:
                shutil.rmtree(folder, ignore_errors=True)
    with contextlib.suppress(OSError):      # the caller may be gone: the next time it asks, Cairn says `duplicate`
        print(ANSWER + json.dumps(answer), flush=True)
    return 0


def main(argv: list[str]) -> int:
    if argv == ['__arrive']:
        return arrive()
    if argv[:1] == ['__send'] and len(argv) == 5:
        return send_on(int(argv[1]), Path(argv[2]), argv[3], argv[4])
    if argv[:1] == ['__told'] and len(argv) == 2:
        return told(int(argv[1]))
    print('cairn_register: a part of `hearting show`; it has no command of its own', file=sys.stderr)
    return 2


if __name__ == '__main__':
    raise SystemExit(main(sys.argv[1:]))
