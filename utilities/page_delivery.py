#!/usr/bin/env python3
"""`hearting show`: hand a page, a file, or a folder to the person in any harness.

One preview server per user serves every handed folder on one fixed loopback
port. Sessions never open a port of their own: they register a folder, and the
first one that finds the server down starts it again on the same port while it
holds the state lock, so sessions running at once share one server and one
port. The port is recorded once in ``~/.config/hearting/show.json``; when
another account or program holds it, the next free number is recorded and kept
from then on. When the optional ``laptop`` entry in the same file is reachable
the folder is also delivered there as a version: received in a hidden folder,
checked file by file (sha256, nothing extra), and only then published at a
fixed path per version that every open link names, with the `<dir>/<name>`
alias moved to it in one rename; a broken or cut-off copy never changes what
opens. A cut-off copy continues with the files that did not arrive; a version
the laptop holds is not sent again, and nothing published is written over or
removed. Each delivery's state is in `<dir>/.hearting-delivery/<id>/
delivery.json` (format `hearting-delivery/v1`, read by other programs on the
laptop).

On a server the command prints the link that opens on the laptop (or that there
is none, and why; the server's loopback address only under ``--status``, since
it opens on the server's own screen). On the person's own computer (macOS or
Windows) that loopback address is the link and nothing is copied over ssh. It
also prints, per environment, what is known: a browser
request recorded by the server (the command's own checks are marked and never
count), files verified on the laptop, or handed over and not yet confirmed.
``hearting show --status`` answers the same later. This is output only: no
step waits on it and nothing refuses work because of it. The server starts
again at the next ``hearting show`` or ``--status``; no boot unit is installed.
The output is two blocks: what is not for the person, then at the end the lines
to give them, which name a received page by its title on Cairn and nothing
about where its files are (``cairn_register.Turn.person_lines``).
Each laptop copy also rewrites the laptop folder's one-page list
(``delivery_index.py``) inside the same ssh calls (made and written again when
another hand-over wrote it meanwhile); a list that cannot be written is one
output line and never fails the hand-over. Once a copy arrived, the pages an
earlier hand-over could not get there follow from the files there now, within
CATCH_UP_SECONDS, and one line counts them; Cairn is told of each arrival its
registration does not know. What that time could not take goes on after the
command, in a process of its own that ends with the last of them or once the
laptop stops answering (``_send_after``); a next hand-over goes on from there.
One command at a time sends earlier pages (``_late_turn``). With
``~/.config/hearting/cairn-register.json`` the hand-over registers the version
on this host's Cairn server, or on a host without one hands it to Cairn's
shared inbox or over ssh to the server that has it, instead of copying it to
the laptop, or after copying it there when that file says ``"laptop_copy": "keep"`` (``cairn_register.py``); without
that file Cairn has no part here. ``hearting show --earlier`` registers the pages
handed over before that file was there and sends the laptop what it did not get
(``--dry-run``: only says what would go).
"""
from __future__ import annotations

import argparse
import contextlib
import errno
import fcntl
import hashlib
import html.parser
import http.client
import io
import json
import math
import mimetypes
import os
import posixpath
import re
import secrets
import shlex
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tarfile
import threading
import time
import unicodedata
from http.server import ThreadingHTTPServer
from pathlib import Path
from urllib.parse import quote, unquote

sys.path.insert(0, str(Path(__file__).resolve().parent))
import artifact_identity  # noqa: E402
import artifact_nofollow as nofollow  # noqa: E402
import artifact_root_selection  # noqa: E402
import artifact_viewer as viewer  # noqa: E402
import cairn_register  # noqa: E402
import delivery_index as index_page  # noqa: E402

PROTOCOL = 'hearting-show/v1'
PROBE = '__hearting_show__'
FIRST_PORT, LAST_PORT = 5501, 5599   # 5500 is left to the servers people start by hand
CHECK_HEADER = 'X-Hearting-Show-Check'
CHECK_AGENT = 'hearting-show-check/1'
SKIPPED = frozenset(viewer.HIDDEN | {'__pycache__', 'node_modules'})
HTML_SUFFIXES = ('.html', '.htm')
MAX_DOCUMENTS = 10      # of a folder without a page, how many files are named and linked one by one
MAX_FILES = 20000
MAX_LAPTOP_BYTES = 1 << 30
MAX_PARSE_BYTES = 20 << 20
MAX_CHECKED = 1000
# Counting the laptop's folders from outside Hearting (find, du) gets this long
# after their names arrive; a large folder or `"dir": "~"` never holds the copy.
WALK_SECONDS = 5
LOG_LIMIT = 4 << 20
NAME_RE = re.compile(r'[A-Za-z0-9][A-Za-z0-9._-]{0,63}')
TOKEN_RE = re.compile(r'[0-9a-f]{16}')
SCHEME_RE = re.compile(r'[A-Za-z][A-Za-z0-9+.-]*:')
OK_STATUS = (200, 206, 304)


class ShowError(Exception):
    """A refusal with a message the agent can act on; exit code 2."""


# ---------------------------------------------------------------- locations

def _xdg(name: str, default: str) -> Path:
    value = os.environ.get(name, '')
    return Path(value) if value and os.path.isabs(value) else Path.home() / default


def config_path() -> Path:
    return _xdg('XDG_CONFIG_HOME', '.config') / 'hearting' / 'show.json'


def state_dir() -> Path:
    return _xdg('XDG_STATE_HOME', '.local/state') / 'hearting' / 'show'


def owner_key(state: Path) -> str:
    return hashlib.sha256(f'{os.getuid()}:{os.path.realpath(state)}'.encode()).hexdigest()[:16]


def _translator():
    try:
        sys.path.insert(0, str(Path(__file__).resolve().parent.parent / 'tools' / 'i18n'))
        import ui_text
        return ui_text.translator()
    except Exception:  # the command still works without the catalog
        return lambda message, /, **kw: message + ''.join(f' {k}={v}' for k, v in kw.items())


def _language() -> str:
    try:
        import ui_text
        return ui_text.language()
    except Exception:
        return 'en'


def _write_private(path: Path, text: str) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    tmp = path.with_name(f'.{path.name}.{os.getpid()}.tmp')
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, 'w', encoding='utf-8') as handle:
        handle.write(text)
    os.replace(tmp, path)


@contextlib.contextmanager
def _locked(state: Path):
    state.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(state / 'lock', os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


# ---------------------------------------------------------------- user config

def read_config(path: Path | None = None) -> dict:
    """The user's `show.json`, validated; `{}` when absent."""
    path = path or config_path()
    if not path.exists() and not path.is_symlink():
        return {}
    if path.is_symlink() or not path.is_file():
        raise ShowError(f'{path} is not a regular file; fix or remove it')
    try:
        data = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise ShowError(f'{path} is not valid JSON ({exc}); fix or remove it') from None
    if not isinstance(data, dict) or data.get('schema_version', 1) != 1:
        raise ShowError(f'{path} needs a JSON object with schema_version 1')
    port = data.get('port')
    if port is not None and (not isinstance(port, int) or isinstance(port, bool) or not 1024 <= port <= 65535):
        raise ShowError(f'{path}: "port" must be an integer from 1024 to 65535')
    laptop = data.get('laptop')
    if laptop is not None:
        if not isinstance(laptop, dict):
            raise ShowError(f'{path}: "laptop" must be an object')
        host, user, lport, folder = (laptop.get(k) for k in ('ssh_host', 'ssh_user', 'ssh_port', 'dir'))
        if not isinstance(host, str) or not re.fullmatch(r'[A-Za-z0-9._:\[\]-]+', host) or host.startswith('-'):
            raise ShowError(f'{path}: "laptop.ssh_host" must be a host name or ssh alias')
        if user is not None and (not isinstance(user, str) or not re.fullmatch(r'[A-Za-z0-9._][A-Za-z0-9._-]*', user)):
            raise ShowError(f'{path}: "laptop.ssh_user" must be a plain user name')
        if lport is not None and (not isinstance(lport, int) or isinstance(lport, bool) or not 1 <= lport <= 65535):
            raise ShowError(f'{path}: "laptop.ssh_port" must be a port number')
        if not isinstance(folder, str) or not (folder in ('~', '~/') or folder.startswith(('~/', '/'))) \
                or '..' in folder.split('/') or any(c in folder for c in '\n\r\0'):
            raise ShowError(f'{path}: "laptop.dir" must be an absolute or ~/ folder on the laptop')
    return data


def validate_user_config() -> dict:
    """`harness config status` reading for the optional show.json."""
    path = config_path()
    try:
        data = read_config(path)
    except ShowError as exc:
        return {'status': 'invalid', 'ok': False, 'path': str(path), 'detail': str(exc)}
    if not data:
        return {'status': 'absent', 'ok': True, 'path': str(path),
                'detail': 'the first `hearting show` records its port here'}
    detail = f"port {data.get('port', 'not chosen yet')}; laptop copy " + ('on' if data.get('laptop') else 'off')
    return {'status': 'valid', 'ok': True, 'path': str(path), 'detail': detail}


def _record_port(port: int) -> None:
    path = config_path()
    data = {}
    if path.exists():
        data = json.loads(path.read_text(encoding='utf-8'))
    data.setdefault('schema_version', 1)
    data['port'] = port
    _write_private(path, json.dumps(data, ensure_ascii=False, indent=2) + '\n')


# ---------------------------------------------------------------- the folder

class _Refs(html.parser.HTMLParser):
    """Relative references a page needs (resources) or links to (navigation)."""
    RESOURCE = {'src', 'poster', 'data', 'srcset', 'imagesrcset'}
    # Among <link>s only a style sheet is needed for the page to open; a
    # missing icon, manifest or preload/prefetch hint is reported, not refused.
    LINK_RESOURCE = {'stylesheet'}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        # (kind, ref): resource (the page breaks without it), link (navigation
        # or a guessed module import: reported only), css or module (inline text)
        self.found: list[tuple[str, str]] = []
        self.scripts: list[str] = []
        self.script_attrs: list[str] = []
        self._style = False
        self._module = False
        self._script = False

    def handle_starttag(self, tag, attrs):
        values = dict(attrs)
        for name, value in attrs:
            if value is None:
                continue
            if name.startswith(('on', 'data-')) or name == 'srcdoc':
                self.scripts.append(value)
                self.script_attrs.append(value)
            if name in ('srcset', 'imagesrcset'):
                kind = 'link' if tag == 'link' and name == 'imagesrcset' else 'resource'    # a preload hint
                for item in value.split(','):
                    if item.strip():
                        self.found.append((kind, item.strip().split()[0]))
            elif name in self.RESOURCE:
                self.found.append(('resource', value))
            elif name in ('href', 'xlink:href'):
                rel = set((values.get('rel') or '').lower().split())
                kind = 'resource' if tag in ('use', 'image', 'feimage') or (tag == 'link' and rel & self.LINK_RESOURCE) else 'link'
                self.found.append((kind, value))
            elif name == 'action' and tag == 'form':
                self.found.append(('link', value))
            elif name == 'style':
                self.found.append(('css', value))
        self._style = tag == 'style'
        self._module = tag == 'script' and (values.get('type') or '').strip().lower() == 'module' and 'src' not in values
        self._script = tag == 'script' and 'src' not in values

    def handle_endtag(self, tag):
        self._style = self._module = False
        if tag == 'script':
            self._script = False

    def handle_data(self, data):
        if self._script:
            self.scripts.append(data)
        if self._style:
            self.found.append(('css', data))
        elif self._module:
            self.found.append(('module', data))


CSS_URL = re.compile(r'''url\(\s*(['"]?)([^'")]+)\1\s*\)|@import\s+(['"])([^'"]+)\3''', re.IGNORECASE)
JS_IMPORT = re.compile(r'''(?:\bfrom\s*|\bimport\s*\(?\s*)(['"])(\.{1,2}/[^'"]+)\1''')


def _css_refs(text: str) -> list[str]:
    return [m.group(2) or m.group(4) for m in CSS_URL.finditer(text)]


def _hidden(rel: str) -> bool:
    return any(part.startswith('.') or part in SKIPPED for part in rel.split('/'))


class _Files:
    """The files below a folder: all of them listed once (a folder), or looked
    up one reference at a time (a single page, so a page saved in a large
    project folder does not walk the whole project)."""

    def __init__(self, root: Path, *, listed: bool):
        self.root = root
        self.sizes: dict[str, int] = {}
        self.listed = listed
        if listed:
            self._list()

    def _list(self):
        for current, dirs, names in os.walk(self.root, followlinks=False):
            dirs[:] = sorted(d for d in dirs if not d.startswith('.') and d not in SKIPPED)
            for name in sorted(names):
                if name.startswith('.') or name in SKIPPED:
                    continue
                full = os.path.join(current, name)
                info = os.lstat(full)
                if stat.S_ISREG(info.st_mode):
                    self.sizes[os.path.relpath(full, self.root).replace(os.sep, '/')] = info.st_size
                    if len(self.sizes) > MAX_FILES:
                        raise ShowError(f'{self.root} holds more than {MAX_FILES} files. '
                                        'Pass a page, a file, or a smaller folder.')

    def _lstat(self, rel: str):
        """lstat of rel when no component is hidden or a symbolic link."""
        if not rel or _hidden(rel):
            return None
        path = self.root
        try:
            for part in rel.split('/'):
                path = path / part
                info = os.lstat(path)
                if stat.S_ISLNK(info.st_mode):
                    return None
        except OSError:
            return None
        return info

    def has(self, rel: str) -> bool:
        if rel in self.sizes or self.listed:
            return rel in self.sizes
        info = self._lstat(rel)
        if info is None or not stat.S_ISREG(info.st_mode):
            return False
        self.sizes[rel] = info.st_size
        return True

    def is_dir(self, rel: str) -> bool:
        if self.listed:
            return any(name.startswith(rel + '/') for name in self.sizes)
        info = self._lstat(rel)
        return info is not None and stat.S_ISDIR(info.st_mode)

    def unicode_twin(self, rel: str) -> bool:
        """A file whose name differs from rel only in Unicode form."""
        want = unicodedata.normalize('NFC', rel)
        if self.listed:
            return any(unicodedata.normalize('NFC', name) == want for name in self.sizes)
        parent, _, leaf = rel.rpartition('/')
        try:
            names = os.listdir(self.root / parent) if parent else os.listdir(self.root)
        except OSError:
            return False
        leaf = unicodedata.normalize('NFC', leaf)
        return any(unicodedata.normalize('NFC', name) == leaf and name != rel.rpartition('/')[2] for name in names)


def _refs_in(root: Path, rel: str, size: int) -> list[tuple[str, str]]:
    """References in one page, style sheet or module script."""
    lower = rel.lower()
    kind = 'html' if lower.endswith(('.html', '.htm', '.svg', '.xhtml')) else \
        'css' if lower.endswith('.css') else 'module' if lower.endswith(('.js', '.mjs')) else None
    if kind is None or size > MAX_PARSE_BYTES:
        return []
    try:
        text = (root / rel).read_bytes().decode('utf-8', 'replace')
    except OSError:
        return []
    if kind == 'css':
        return [('resource', ref) for ref in _css_refs(text)]
    if kind == 'module':     # a static guess at module imports: reported, never refused
        return [('link', m.group(2)) for m in JS_IMPORT.finditer(text)]
    parser = _Refs()
    with contextlib.suppress(Exception):
        parser.feed(text)
        parser.close()
    found = []
    for what, value in parser.found:
        if what == 'css':
            found += [('resource', ref) for ref in _css_refs(value)]
        elif what == 'module':
            found += [('link', m.group(2)) for m in JS_IMPORT.finditer(value)]
        else:
            found.append((what, value))
    return found


def _printable_name(rel: str) -> bool:
    """UTF-8 without control characters: a name the address, the log and the laptop can carry."""
    try:
        rel.encode('utf-8')
    except UnicodeEncodeError:      # bytes that are not UTF-8 arrive as surrogates
        return False
    return not any(ord(c) < 32 or ord(c) == 127 for c in rel)


def script_reached(root: Path, files: dict[str, int], reached: dict[str, int]) -> dict[str, int]:
    """Additional folder files named by scripts, without changing bundle checks."""
    name_limit = 500
    quote_at = re.compile(r"""['"`]""")

    def valid_name(rel):
        return len(rel) <= name_limit and '\\' not in rel and _printable_name(rel) and \
            not any(unicodedata.category(c) == 'Cc' for c in rel)

    def quote_end(text, start, quote):
        # The old lazy match prefers escapes. If none lets it close, it
        # backtracks to the last escaped quote of this kind. A scan that
        # runs to the end can do so only once per quote kind in this text.
        last = -1
        end = text.find(quote, start)
        while end != -1:
            run = end
            while run > start and text[run - 1] == '\\':
                run -= 1
            if (end - run) % 2 == 0:
                return end, False
            last = end
            end = text.find(quote, end + 1)
        return last, True

    class Fragments:
        def __init__(self):
            self.heads, self.tails = set(), set()

        def add(self, piece):
            head, tail = piece
            if 3 <= len(head) <= name_limit:
                self.heads.add(head)
            if len(tail) <= name_limit and '.' in tail:
                self.tails.add(tail)

        def update(self, other):
            self.heads.update(other.heads)
            self.tails.update(other.tails)

    def extend_piece(piece, text, start, end):
        # Only the basename can match a prefix, and only a whole piece
        # can match a suffix. Retain one extra character to mark overflow.
        head, tail = piece
        limit = name_limit + 1
        slash = text.rfind('/', start, end)
        if slash >= 0:
            head, head_start = '', slash + 1
        else:
            head_start = start
        head += text[head_start:min(end, head_start + limit - len(head))]
        tail += text[start:min(end, start + limit - len(tail))]
        return head, tail

    empty_piece = ('', '')

    def split_pieces(text, start, end, fragments, piece=empty_piece, interpolation=None):
        # Split at the first '}' after each '${'. Keep an unfinished
        # interpolation literally until another chunk supplies its end.
        while start < end:
            if interpolation is not None:
                close = text.find('}', start, end)
                if close == -1:
                    return piece, extend_piece(interpolation, text, start, end)
                fragments.add(piece)
                piece, interpolation = empty_piece, None
                start = close + 1
            else:
                opening = text.find('${', start, end)
                if opening == -1:
                    return extend_piece(piece, text, start, end), None
                piece = extend_piece(piece, text, start, opening)
                start, interpolation = opening, piece
        return piece, interpolation

    def add_value(fragments, text, start, end):
        piece, interpolation = split_pieces(text, start, end, fragments)
        fragments.add(piece if interpolation is None else interpolation)

    chunks = []
    stable, attributes = Fragments(), Fragments()
    pending_quotes = []

    class PendingQuote:
        """An opener whose closing quote can still move into a later chunk."""
        def __init__(self, quote, start):
            self.quote = quote
            self.chunk, self.start = len(chunks) - 1, start
            self.body, self.following = Fragments(), Fragments()
            self.piece, self.interpolation = empty_piece, None

        def extend_to(self, end):
            # Resume the body at the previous close. The former closing
            # quote becomes part of the body, just like the old match.
            start = self.start
            for i in range(self.chunk, len(chunks) - 1):
                text = chunks[i]
                self.piece, self.interpolation = split_pieces(
                    text, start, len(text), self.body, self.piece, self.interpolation)
                start = 0
            self.chunk, self.start = len(chunks) - 1, end
            self.piece, self.interpolation = split_pieces(
                chunks[-1], start, end, self.body, self.piece, self.interpolation)

        def last_piece(self):
            return self.piece if self.interpolation is None else self.interpolation

    def scan_quotes(text):
        # Preserve the newline-joined stream across scripts, including
        # matches that a newly reached script completes. Only an opener
        # lacking an unescaped close can invalidate earlier fragments.
        text = '\n' + text if chunks else text
        chunks.append(text)
        start, fragments = 0, stable
        for i, pending in enumerate(pending_quotes):
            end, escaped = quote_end(text, 0, pending.quote)
            if end == -1:
                fragments = pending.following
                continue
            pending.extend_to(end)
            del pending_quotes[i + 1:]
            if escaped:
                pending.following = fragments = Fragments()
            else:
                fragments.update(pending.body)
                fragments.add(pending.last_piece())
                pending_quotes.pop()
            start = end + 1
            break
        while (match := quote_at.search(text, start)) is not None:
            start = match.end()
            end, escaped = quote_end(text, start, match[0])
            if escaped:
                pending = PendingQuote(match[0], start)
                pending_quotes.append(pending)
                if end != -1:
                    pending.extend_to(end)
                fragments = pending.following
            else:
                add_value(fragments, text, start, end)
            if end != -1:
                start = end + 1

    try:
        included, parsed = set(reached), set()
        extra_count = extra_size = 0
        candidates = {rel: (posixpath.basename(rel), tuple(p.as_posix() + '/' for p in Path(rel).parents
                                                          if p.as_posix() != '.'))
                      for rel in files.keys() - included if valid_name(rel)}
        raw_start = re.compile(r'(?<![\w.-])(?:[\w.-]+|.)', re.S)
        word_char = re.compile(r'[\w.-]')
        raw_names = {name for name, _ in candidates.values()}
        raw_names.update(parent for _, parents in candidates.values() for parent in parents)
        raw_by_start = {}
        for name in raw_names:
            key = raw_start.match(name)[0]
            raw_by_start.setdefault(key, set()).add(len(name))
        raw_hits = set()
        while (unparsed := included - parsed):
            texts = []
            for rel in unparsed:
                parsed.add(rel)
                if files[rel] > MAX_PARSE_BYTES:
                    continue
                if rel.lower().endswith(('.js', '.mjs')):
                    texts.append((root / rel).read_bytes().decode('utf-8', 'replace'))
                elif rel.lower().endswith(('.html', '.htm', '.xhtml', '.svg')):
                    parser = _Refs()
                    parser.feed((root / rel).read_bytes().decode('utf-8', 'replace'))
                    parser.close()
                    texts.extend(parser.scripts)
                    for value in parser.script_attrs:
                        add_value(attributes, value, 0, len(value))
            text = '\n'.join(texts)
            if texts:
                scan_quotes(text)
                # A valid name cannot cross the inserted newline. Index
                # the old left boundary and first word to scan new text
                # once for all names, including overlapping matches.
                for match in raw_start.finditer(text):
                    if match.end() - match.start() > name_limit:
                        continue
                    for length in raw_by_start.get(match[0], ()):
                        end = match.start() + length
                        if end <= len(text):
                            name = text[match.start():end]
                            if name in raw_names and (name.endswith('/') or not word_char.match(text, end)):
                                raw_hits.add(name)
            last = Fragments()
            for pending in pending_quotes:
                last.add(pending.last_piece())
            groups = [stable, attributes, last]
            groups.extend(group for pending in pending_quotes for group in (pending.body, pending.following))
            heads = [group.heads for group in groups if group.heads]
            tails = [group.tails for group in groups if group.tails]
            for rel in files.keys() - included:
                if rel not in candidates:
                    continue
                name, parents = candidates[rel]
                named = name in raw_hits or any(parent in raw_hits for parent in parents)
                if (named or (any(name[:n] in group for group in heads for n in range(3, len(name) + 1))
                              and any(name[n:] in group for group in tails for n in range(name.rfind('.') + 1)))):
                    if rel.lower().endswith(('.html', '.htm', '.xhtml', '.svg', '.css', '.js', '.mjs')):
                        errors, _, bundle = check_bundle(root, rel, from_page=True)
                        if errors or any(p not in files or not valid_name(p) for p in bundle):
                            continue
                        for p in bundle:
                            if files[p] <= MAX_PARSE_BYTES and p.lower().endswith(
                                    ('.html', '.htm', '.xhtml', '.svg', '.css', '.js', '.mjs')):
                                (root / p).read_bytes()  # _refs_in otherwise hides read errors
                        unsafe = any(kind == 'resource' and
                                     (ref.strip().lower().startswith(('http:', 'https:', '//')) or
                                      '{' in ref or '$' in ref)
                                     for p in bundle if p.lower().endswith(('.html', '.htm', '.xhtml', '.svg', '.css'))
                                     for kind, ref in _refs_in(root, p, files[p]))
                        if unsafe:
                            continue
                        added = bundle.keys() - included
                        included.update(bundle)
                    else:
                        added = () if rel in included else (rel,)
                        included.add(rel)
                    extra_count += len(added)
                    extra_size += sum(files[p] for p in added)
                    if extra_count > 2000 or extra_size > 50 << 20:
                        return {}
        return {rel: files[rel] for rel in included - reached.keys()}
    except Exception:  # an optional selection must never prevent registration
        return {}


def check_bundle(root: Path, entry: str, *, from_page: bool = False
                 ) -> tuple[list[str], list[str], dict[str, int]]:
    """Problems that break the page (errors), broken links (warnings), and the bundle's files.

    A folder hands over every file in it. A single page hands over itself and
    what it reaches through its references (pages it links to included), so a
    page saved beside unrelated work does not carry that work along.
    """
    t = _translator()
    files = _Files(root, listed=not from_page)
    errors: list[str] = []
    warnings: list[str] = []
    if not _printable_name(entry):
        return [t('show.problem.name', file=ascii(entry))], [], {}
    if not files.has(entry):
        errors.append(t('show.problem.missing', file=entry, ref=entry))
    queue = [entry] if from_page else list(files.sizes)
    reached = {rel for rel in queue if files.has(rel)}
    parsed: set[str] = set()
    while queue:
        rel = queue.pop()
        if rel in parsed or not files.has(rel):
            continue
        parsed.add(rel)
        for what, ref in _refs_in(root, rel, files.sizes[rel]):
            problem, target = _check_ref(rel, ref.strip(), files, t)
            if problem:     # a NUL (`%00`) can name no file: said, never a refusal
                (errors if what == 'resource' and '\0' not in _ref_path(ref) else warnings).append(problem)
            elif target is not None and target not in reached:
                reached.add(target)
                queue.append(target)
    bundle = {rel: files.sizes[rel] for rel in sorted(reached)}
    folded: dict[str, str] = {}
    for rel in bundle:
        if not _printable_name(rel):
            errors.append(t('show.problem.name', file=ascii(rel)))
            continue
        key = unicodedata.normalize('NFC', rel).casefold()
        if key in folded:
            errors.append(t('show.problem.collision', a=folded[key], b=rel))
        folded[key] = rel
    return list(dict.fromkeys(errors)), list(dict.fromkeys(warnings)), bundle


def _ref_path(ref: str) -> str:
    """The file part of a reference: no query or fragment, escapes read."""
    return unquote(ref.split('#', 1)[0].split('?', 1)[0])


def _check_ref(rel, ref, files, t):
    """(problem, None) or (None, the file inside the folder it reaches, or None)."""
    if not ref or ref.startswith('#') or '{' in ref or '$' in ref or ref.startswith('//'):
        return None, None
    if ref.startswith('/') or ref.lower().startswith('file:'):
        return t('show.problem.absolute', file=rel, ref=ref), None
    if SCHEME_RE.match(ref):
        return None, None   # http(s), data:, blob:, mailto: ... are not part of the folder
    path = _ref_path(ref)
    if not path:
        return None, None
    if '\0' in path:
        return t('show.problem.missing', file=rel, ref=ref), None
    target = posixpath.normpath(posixpath.join(posixpath.dirname(rel), path))
    if target == '..' or target.startswith('../'):
        return t('show.problem.outside', file=rel, ref=ref), None
    if target == '.':
        target = ''
    if target and files.has(target):
        return None, target
    if path.endswith('/') or target == '' or files.is_dir(target):
        index = posixpath.join(target, 'index.html') if target else 'index.html'
        if files.has(index):
            return None, index
    if target and files.unicode_twin(target):
        return t('show.problem.unicode', file=rel, ref=ref), None
    return t('show.problem.missing', file=rel, ref=ref), None


def resolve_target(raw: str) -> tuple[Path, str, bool]:
    """(folder, entry file, whether a single file was named)."""
    path = Path(raw).expanduser()
    if not path.exists():
        raise ShowError(f'{raw}: no such file or folder')
    path = Path(os.path.realpath(path))
    if path.is_file():
        return path.parent, path.name, True
    if not path.is_dir():
        raise ShowError(f'{raw}: pass a page, a file, or a folder')
    top = _Files(path, listed=False)
    if top.has('index.html'):
        return path, 'index.html', False
    pages = sorted(p.name for p in path.iterdir() if p.suffix.lower() in HTML_SUFFIXES and top.has(p.name))
    if len(pages) == 1:
        return path, pages[0], False
    if pages:
        raise ShowError(f'{raw}: several pages ({", ".join(pages[:5])}); pass the one to open first')
    files = _Files(path, listed=True).sizes
    # A nested HTML page still needs to be chosen explicitly.
    if any(Path(rel).suffix.lower() in HTML_SUFFIXES for rel in files):
        raise ShowError(f'{raw}: no HTML page in this folder; pass the page itself')
    if not files:
        raise ShowError(f'{raw}: no visible regular files in this folder')
    return path, min(files), False


def _default_name(root: Path, entry: str, from_page: bool) -> str:
    for candidate in ((Path(entry).stem, root.name) if from_page else (root.name, Path(entry).stem)):
        ascii_name = unicodedata.normalize('NFKD', candidate).encode('ascii', 'ignore').decode()
        ascii_name = re.sub(r'[^A-Za-z0-9._-]+', '-', ascii_name).strip('-._')[:64]
        if len(ascii_name) >= 2 and NAME_RE.fullmatch(ascii_name):
            return ascii_name
    return 'page'


# ---------------------------------------------------------------- registry and log

def _registry(state: Path) -> dict:
    try:
        data = json.loads((state / 'bundles.json').read_text(encoding='utf-8'))
        return data['bundles'] if isinstance(data.get('bundles'), dict) else {}
    except (OSError, ValueError, KeyError, AttributeError):
        return {}


def _save_registry(state: Path, bundles: dict) -> None:
    _write_private(state / 'bundles.json', json.dumps({'schema_version': 1, 'bundles': bundles},
                                                      ensure_ascii=False, indent=1) + '\n')


def _bundle_id(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()[:8]


def register(state: Path, root: Path, entry: str, name: str | None, files: dict[str, int],
             from_page: bool, laptop: bool = False, asked: dict | None = None) -> dict:
    """Add or refresh a bundle; handing the same folder (or page) again keeps its address and name."""
    bundles = _registry(state)
    now = time.time()
    page = entry if from_page else None
    token = next((tok for tok, b in bundles.items()
                  if b.get('source') == str(root) and b.get('page') == page), None) or secrets.token_hex(8)
    record = bundles.get(token, {'created': now})
    # This hand-over's place among the page's hand-overs: strictly after the last one whatever the clock says
    # (the laptop tells the version handed over last by it; `updated` stays the clock, browser requests use it).
    before = int(record.get('order') or float(record.get('updated') or 0) * 1_000_000)
    name = name or record.get('name') or _default_name(root, entry, from_page)
    record.update({'id': _bundle_id(token), 'name': name, 'source': str(root), 'entry': entry, 'page': page,
                   'updated': now, 'files': len(files), 'bytes': sum(files.values())})
    record['order'] = max(int(now * 1_000_000), before + 1)
    # Where the command was called: the project of a page made in a temporary folder. Called from no project (from
    # that folder, say), the one known from before stands.
    place = index_page.working_place()
    record['caller'] = {**place, 'project': place['project'] or _obj(record.get('caller')).get('project')}
    # Title, project, work and what was done, for the laptop list and Cairn; an unreadable page or meta.json leaves
    # fields empty.
    try:
        record['about'] = index_page.about(str(root), entry, caller=_obj(record.get('caller')),
                                           summary=(asked or {}).get('summary'))
    except Exception:
        record.pop('about', None)
    with contextlib.suppress(Exception):     # an unreadable root or manifest only leaves the ID to be fixed later
        _fix_artifact(record, bundles, str(root), entry)
    # A folder without a page is its files: each is named to the person, not only the one that opens first.
    record.pop('documents', None)
    if not from_page and len(files) > 1 and Path(entry).suffix.lower() not in HTML_SUFFIXES:
        record['documents'] = [rel for rel in sorted(files) if _printable_name(rel)][:MAX_DOCUMENTS]
    record.pop('only', None)
    # What the person is asked and told (`--ask`, `--reason`, `--kind`, `--summary`): for Cairn, recorded even without it.
    if asked:
        record['asked'] = asked
    else:
        record.pop('asked', None)
    # The last copy was of earlier content: until this hand-over's copy is
    # compared, the laptop has not been confirmed (an interrupted or removed
    # copy must not keep reading "arrived").
    record.pop('laptop', None)
    if laptop:
        record['laptop'] = {'state': 'missing', 'reason': 'pending', 't': now}
    if from_page:
        record['only'] = sorted(files)      # the server serves exactly these
    bundles[token] = record
    _save_registry(state, bundles)
    return {'token': token, **record}


def _fix_artifact(record: dict, bundles: dict, source: str, entry: str) -> None:
    """Fix the page's artifact ID the first time it is handed over (see `page_artifact`).

    The same page is the same entry path (`<source>/<entry>`, what a
    path-based ID is made from), however it is handed over: as a file or as
    its folder (two records), under any name. Each record keeps a table from
    entry path to that page's first ID, so a folder whose entry changes and
    changes back keeps each page's own; the ID of this path is looked up in
    this record and then in every other one before a new one is fixed, and
    copied here. A producer ID listed for the path at any hand-over, through
    any record, is kept beside it.
    """
    ref = artifact_ref(source, entry)
    path = posixpath.join(source, entry)
    known = [_obj(_obj(b.get('first_artifacts')).get(path)) for b in (record, *bundles.values())]
    first = dict(next((f for f in known if f.get('artifact_id')), None)
                 or {k: ref[k] for k in ('artifact_id', 'kind', 'locator') if ref.get(k)})
    producer = (ref['artifact_id'] if ref.get('kind') == 'producer'
                else next((f['producer_artifact_id'] for f in known if f.get('producer_artifact_id')), None))
    if producer:
        first['producer_artifact_id'] = producer
    record.pop('first_artifact', None)
    record['first_artifacts'] = {**_obj(record.get('first_artifacts')), path: first}


def page_artifact(bundle: dict, entry_sha256: str | None = None, host: str = '', read: list | None = None) -> dict:
    """The page's artifact for this hand-over, under the ID fixed when the page was first handed over.

    `register` fixes the ID for the page's entry path the first time (`show_…`
    or the producer's `art_…`, whichever `artifact_ref` gave then) and every
    hand-over of that path after uses it, as a file or as its folder: the
    laptop copy and a registration elsewhere read it here, so one page stays
    one artifact when the producer lists it later.
    A producer ID known now or recorded before rides as `producer_artifact_id`
    (the ID itself when that is already the producer's) with the producer's
    other facts; it never changes the ID. A record without the fixed ID (lost
    with this command's state folder) gives `artifact_ref` as it reads now.

    `host` is given only for a hand-over to a Cairn that several hosts share:
    an ID made from the path alone (`_path_only_id`) then carries the host's
    name, so the same path on two hosts is two artifacts. An ID from the root's
    identity or the producer names the same page on every host and stays.
    With `read`, it collects the files read for this, and `listed` is the ID
    the producer's manifest gives the page now, when it gives one.
    """
    ref = artifact_ref(bundle['source'], bundle['entry'], entry_sha256, read)
    first = _obj(_obj(bundle.get('first_artifacts')).get(posixpath.join(bundle['source'], bundle['entry'])))
    out = dict(ref)
    if first.get('artifact_id'):
        out.update({k: first.get(k) for k in ('artifact_id', 'kind', 'locator')})
    producer = ref['artifact_id'] if ref.get('kind') == 'producer' else first.get('producer_artifact_id')
    if isinstance(producer, str) and producer:
        out['producer_artifact_id'] = producer
    if host and out['artifact_id'] == _path_only_id(posixpath.join(bundle['source'], bundle['entry'])):
        out['artifact_id'] = _id_hash(f"host:{host}\n{out['artifact_id']}")
    if read is not None and ref.get('kind') == 'producer':
        out['listed'] = ref['artifact_id']
    return {k: v for k, v in out.items() if v}


def read_log(state: Path) -> list[dict]:
    rows = []
    for name in ('access.log.1', 'access.log'):
        with contextlib.suppress(OSError):
            for line in (state / name).read_text(encoding='utf-8', errors='replace').splitlines():
                with contextlib.suppress(ValueError):
                    rows.append(json.loads(line))
    return rows


def _platform(agent: str) -> str:
    for marker, label in (('Windows', 'Windows'), ('Macintosh', 'macOS'), ('iPhone', 'iPhone'),
                          ('Android', 'Android'), ('Linux', 'Linux')):
        if marker in agent:
            return label
    return agent[:40] or '?'


# ---------------------------------------------------------------- server

class ShowHandler(viewer.ViewerHandler):
    server_version = 'HeartingShow'
    host_any_port = True
    content_sandbox = False
    render_markdown_files = False

    def end_headers(self):
        # A token in the address leaves through Referer when a page loads a
        # font or script from elsewhere; keep it on this machine.
        self.send_header('Referrer-Policy', 'no-referrer')
        super().end_headers()

    def log_request(self, code='-', size='-'):
        self.server.record(self, code)

    def _get(self):
        self.bundle, self.rel, self.probe = None, '', False
        if not self._host_ok(): self._error(400); return
        try:
            raw = self.raw_requestline.decode('iso-8859-1').split()[1]
            parts, trailing, query = viewer.parse_target(raw)
        except (ValueError, UnicodeError, IndexError):
            self._error(404); return
        if parts == [PROBE] and not trailing:
            self.probe = True
            data = json.dumps({'protocol': PROTOCOL, 'owner': self.server.owner, 'pid': os.getpid()}).encode()
            self._respond(data, 'application/json'); return
        bundle = self.server.lookup(parts[0]) if parts else None
        rest = parts[1:]
        if bundle is None or any(p.startswith('.') or p in SKIPPED for p in rest):
            self._error(404); return     # no listing at the root or anywhere else
        self.bundle, self.rel = bundle, '/'.join(rest)
        try:
            root_fd = nofollow.open_root(bundle['source'])
        except (OSError, RuntimeError):
            self._error(404); return
        try:
            fd = self._open(root_fd, rest, trailing, parts)
            if fd is None:
                return
            only = bundle.get('only')
            if only is not None and self.rel not in only:
                os.close(fd); self._error(404); return
            try:
                self._file(fd, self.rel.split('/'), query)
            except OSError:
                pass        # the browser went away mid-response
            finally:
                os.close(fd)
        finally:
            os.close(root_fd)

    def _open(self, root_fd, rest, trailing, parts):
        """A regular file's fd, or None once a 301/404 has been sent."""
        try:
            fd = nofollow.open_relative(root_fd, rest, SKIPPED)
        except OSError:
            self._error(404); return None
        if not stat.S_ISDIR(os.fstat(fd).st_mode):
            if trailing:
                os.close(fd); self._error(404); return None
            return fd
        if not trailing:
            os.close(fd)
            only = self.bundle.get('only')
            if only is not None and '/'.join(rest + ['index.html']) not in only:
                self._error(404); return None       # not a folder this page uses
            self.send_response(301); self.send_header('Location', viewer._encoded(parts) + '/')
            self.send_header('Content-Length', '0'); self.end_headers(); return None
        try:
            index = nofollow.open_relative(fd, ['index.html'])
        except OSError:
            index = None
        finally:
            os.close(fd)
        if index is None or not stat.S_ISREG(os.fstat(index).st_mode):
            if index is not None: os.close(index)
            self._error(404); return None       # a folder is never listed
        self.rel = '/'.join(rest + ['index.html'])
        return index

    do_GET = _get
    do_HEAD = _get


class ShowServer(ThreadingHTTPServer):
    daemon_threads = True
    block_on_close = False

    def __init__(self, sock: socket.socket, state: Path):
        self.state = Path(state)
        self.owner = owner_key(self.state)
        self.t = lambda key, **kw: key
        self._cache: tuple = (None, {})
        self._log_lock = threading.Lock()
        super().__init__(sock.getsockname(), ShowHandler, bind_and_activate=False)
        self.socket.close()
        self.socket = sock
        self.server_name, self.server_port = 'localhost', sock.getsockname()[1]

    def get_request(self):
        request, address = super().get_request()
        request.settimeout(30)
        return request, address

    def lookup(self, segment: str) -> dict | None:
        token = segment.rsplit('-', 1)[-1]
        if not TOKEN_RE.fullmatch(token):
            return None
        path = self.state / 'bundles.json'
        try:
            info = path.stat()
            key = (info.st_ino, info.st_mtime_ns, info.st_size)
        except OSError:
            return None
        if self._cache[0] != key:
            bundles = _registry(self.state)
            for record in bundles.values():
                if isinstance(record.get('only'), list):
                    record['only'] = frozenset(record['only'])
            self._cache = (key, bundles)
        return self._cache[1].get(token)

    def record(self, handler, code) -> None:
        if getattr(handler, 'probe', False):
            return
        headers = getattr(handler, 'headers', None)
        agent = (headers.get('User-Agent', '') if headers else '')[:300]
        kind = 'check' if headers is not None and headers.get(CHECK_HEADER) == '1' else \
            'browser' if agent.startswith('Mozilla/') and 'headless' not in agent.lower() else 'other'
        bundle = getattr(handler, 'bundle', None)
        row = {'t': round(time.time(), 3), 'id': bundle['id'] if bundle else None,
               'm': getattr(handler, 'command', None), 'p': getattr(handler, 'rel', ''),
               's': int(code) if str(code).isdigit() else 0, 'ua': agent, 'kind': kind}
        line = (json.dumps(row, ensure_ascii=False) + '\n').encode()
        with self._log_lock:
            path = self.state / 'access.log'
            with contextlib.suppress(OSError):
                if path.stat().st_size > LOG_LIMIT:
                    os.replace(path, self.state / 'access.log.1')
            with contextlib.suppress(OSError):
                fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
                try: os.write(fd, line)
                finally: os.close(fd)


def serve(fd: int, state: Path) -> int:
    sock = socket.socket(fileno=fd)
    server = ShowServer(sock, state)
    signal.signal(signal.SIGTERM, lambda *_: threading.Thread(target=server.shutdown, daemon=True).start())
    try:
        server.serve_forever()
    finally:
        server.server_close()
    return 0


def probe(port: int, timeout: float = 1.0) -> tuple[str, dict]:
    """`ours`, `none` (nothing listening) or `foreign`, with the probe body."""
    connection = http.client.HTTPConnection('127.0.0.1', port, timeout=timeout)
    try:
        connection.request('GET', '/' + PROBE, headers={'Host': f'localhost:{port}'})
        response = connection.getresponse()
        body = response.read(4097)
        data = json.loads(body.decode('utf-8')) if response.status == 200 and len(body) <= 4096 else {}
        if isinstance(data, dict) and data.get('protocol') == PROTOCOL and data.get('owner') == owner_key(state_dir()):
            return 'ours', data
        return 'foreign', {}
    except ConnectionRefusedError:
        return 'none', {}
    except (OSError, ValueError, http.client.HTTPException):
        return 'foreign', {}
    finally:
        connection.close()


def _candidates(port: int | None) -> list[int]:
    if port is None:
        return list(range(FIRST_PORT, LAST_PORT + 1))
    if FIRST_PORT <= port <= LAST_PORT:
        return [port] + list(range(port + 1, LAST_PORT + 1)) + list(range(FIRST_PORT, port))
    return [p for p in range(port, min(port + 100, 65536)) if p != 5500]


def _listen(port: int) -> socket.socket | None:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind(('127.0.0.1', port))
        sock.listen(64)
        return sock
    except OSError:
        sock.close()
        return None


def _our_server_pid(state: Path, port: int) -> int | None:
    with contextlib.suppress(OSError, ValueError, KeyError):
        info = json.loads((state / 'server.json').read_text(encoding='utf-8'))
        pid = int(info['pid'])
        if info.get('port') != port:
            return None
        cmdline = Path(f'/proc/{pid}/cmdline').read_bytes().split(b'\0')
        if b'--serve' in cmdline and os.fsencode(str(state)) in cmdline:
            return pid
    return None


def ensure_server(state: Path) -> dict:
    """The user's one server: alive on the recorded port, started again if not.

    Call with the state lock held. A port held by another account or program
    moves the server to the next free number, which is recorded and kept.
    """
    config = read_config()
    recorded = config.get('port')
    if recorded is not None:
        kind, body = probe(recorded)
        stale = _our_server_pid(state, recorded) if kind != 'ours' else None
        if stale:
            for _ in range(10):          # our own server, busy for a moment
                time.sleep(0.1)
                kind, body = probe(recorded, timeout=0.3)
                if kind == 'ours': break
            else:
                _stop(stale)             # ours but not answering: replace it on the same port
        if kind == 'ours':
            return {'port': recorded, 'pid': body.get('pid'), 'started': False, 'revived': False, 'moved_from': None}
    revived = (state / 'server.json').exists()
    for port in _candidates(recorded):
        if port == 5500:
            continue
        sock = _listen(port)
        if sock is None:
            continue
        try:
            pid = _spawn('--serve', sock.fileno(), state)
        finally:
            sock.close()
        for _ in range(100):
            kind, body = probe(port, timeout=0.5)
            if kind == 'ours': break
            time.sleep(0.05)
        else:
            with contextlib.suppress(OSError): os.killpg(pid, signal.SIGTERM)
            raise ShowError(f'the preview server did not answer on 127.0.0.1:{port}; see {state / "server.log"}')
        if port != recorded:
            _record_port(port)
        _write_private(state / 'server.json', json.dumps({'pid': pid, 'port': port, 'started': time.time()}) + '\n')
        return {'port': port, 'pid': pid, 'started': True, 'revived': revived,
                'moved_from': recorded if recorded != port else None}
    raise ShowError(f'no free loopback port near {recorded or FIRST_PORT}; set "port" in {config_path()}')


def _stop(pid: int) -> None:
    with contextlib.suppress(OSError):
        os.killpg(pid, signal.SIGTERM)
    for _ in range(50):
        if not Path(f'/proc/{pid}').exists():
            return
        time.sleep(0.05)
    with contextlib.suppress(OSError):
        os.killpg(pid, signal.SIGKILL)
    time.sleep(0.1)


# Environment tags by which dispatch and verification cleanup find a worker's
# leftovers (`dispatch_contract_base.ATTEMPT_DESCENDANT_ENV`, CLEANUP_OWNER_ENV,
# the verification lease's scope). The user's server outlives the worker that
# happened to start it, so it carries none of them (as `dispatch-owner.py` does
# for a route started from inside a worker); nor do the pages still going to the
# laptop when the worker that handed the last one over ends.
WORKER_TAGS = ('AGENT_DISPATCH_ATTEMPT_ID', 'AGENT_DISPATCH_PARENT_ATTEMPT_ID', 'AGENT_CLEANUP_OWNER_ATTEMPT_ID',
               'HEARTING_VERIFICATION_SCOPE')


def server_environment(environ=None) -> dict[str, str]:
    environ = os.environ if environ is None else environ
    return {key: value for key, value in environ.items()
            if key not in WORKER_TAGS and not key.startswith('AGENT_DISPATCH_')}


def _spawn(part: str, fd: int, state: Path) -> int:
    """This command's hidden part (`--serve`, `--send-after`) in a session of its own, holding `fd`: its process id."""
    log = os.open(state / 'server.log', os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
    # Called without stdin, `fd` may be 0, where the new process gets its own stdin: the same open file above those.
    fd = fcntl.fcntl(fd, fcntl.F_DUPFD_CLOEXEC, 3)
    try:
        process = subprocess.Popen(
            [sys.executable, str(Path(__file__).resolve()), part, str(fd), '--state', str(state)],
            stdin=subprocess.DEVNULL, stdout=log, stderr=log, cwd=str(state), env=server_environment(),
            start_new_session=True, pass_fds=(fd,))
    finally:
        os.close(fd)
        os.close(log)
    return process.pid


# ---------------------------------------------------------------- checks

def _url_path(bundle: dict, rel: str) -> str:
    return f"/{bundle['name']}-{bundle['token']}/" + quote(rel, safe='/')


def self_check(port: int, bundle: dict, root: Path, files: dict[str, int]) -> tuple[int, list[str], int]:
    """Fetch the page in full and the other files' headers, marked as the command's own requests.

    Returns (served, failed paths, checked); at most MAX_CHECKED files are asked for.
    """
    failed = []
    headers = {'Host': f'localhost:{port}', 'User-Agent': CHECK_AGENT, CHECK_HEADER: '1'}
    order = [bundle['entry']] + [rel for rel in files if rel != bundle['entry']]
    checked = {rel: files[rel] for rel in order[:MAX_CHECKED] if rel in files}
    for rel, size in checked.items():
        connection = http.client.HTTPConnection('127.0.0.1', port, timeout=10)
        try:
            media = (mimetypes.guess_type(rel)[0] or '').startswith(('video/', 'audio/'))
            if rel == bundle['entry']:
                connection.request('GET', _url_path(bundle, rel), headers=headers)
                response = connection.getresponse()
                ok = response.status == 200 and response.read() == (root / rel).read_bytes()
            elif media and size > 1:
                connection.request('GET', _url_path(bundle, rel), headers={**headers, 'Range': 'bytes=0-1'})
                response = connection.getresponse()
                ok = response.status == 206 and len(response.read()) == 2
            else:
                connection.request('HEAD', _url_path(bundle, rel), headers=headers)
                response = connection.getresponse(); response.read()
                ok = response.status == 200 and response.getheader('Content-Length') == str(size)
        except (OSError, http.client.HTTPException):
            ok = False
        finally:
            connection.close()
        if not ok:
            failed.append(rel)
    return len(checked) - len(failed), failed, len(checked)


# ---------------------------------------------------------------- laptop copy

def _ssh(laptop: dict) -> list[str]:
    command = [shutil.which('ssh') or 'ssh', '-o', 'BatchMode=yes', '-o', 'ConnectTimeout=8',
               '-o', 'ServerAliveInterval=5', '-o', 'ServerAliveCountMax=3']
    if laptop.get('ssh_port'):
        command += ['-p', str(laptop['ssh_port'])]
    host = laptop['ssh_host']
    return command + [f"{laptop['ssh_user']}@{host}" if laptop.get('ssh_user') else host]


def _remote_base(laptop: dict) -> str:
    """The laptop folder as a shell word; `~`, `~/` and `~/x` start at the laptop's $HOME."""
    folder = laptop['dir'].rstrip('/') or '/'
    if folder == '~':
        return '"$HOME"'
    return '"$HOME"/' + shlex.quote(folder[2:]) if folder.startswith('~/') else shlex.quote(folder)


def _remote(laptop: dict, script: str, *, data: bytes | None = None,
            timeout: float = 30) -> subprocess.CompletedProcess:
    return subprocess.run(_ssh(laptop) + ['/bin/sh -c ' + shlex.quote(script)], input=data,
                          capture_output=True, timeout=timeout)


def _remote_listing(laptop: dict, script: str, *, timeout: float = 30,
                    walk: float = WALK_SECONDS) -> tuple[bytes, int | None]:
    """(output, exit code or None when stopped) of the choosing call that also lists the laptop folder.

    The folder names end with `@@end`; the counts that follow get `walk` more
    seconds, then the call is stopped and the counts read so far are kept.
    """
    process = subprocess.Popen(_ssh(laptop) + ['/bin/sh -c ' + shlex.quote(script)], stdin=subprocess.DEVNULL,
                               stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    lines: list[bytes] = []
    named = threading.Event()

    def read():
        for line in process.stdout:
            lines.append(line)
            if line.rstrip(b'\r\n') == b'@@end':
                named.set()

    reader = threading.Thread(target=read, daemon=True)
    reader.start()
    started, named_at, stopped = time.monotonic(), None, False
    while process.poll() is None:
        now = time.monotonic()
        if named_at is None and named.is_set():
            named_at = now
        if now - started >= timeout or (named_at is not None and now - named_at >= walk):
            process.kill()
            stopped = True
            break
        with contextlib.suppress(subprocess.TimeoutExpired):
            process.wait(timeout=0.05)
    process.wait()
    reader.join(timeout=2)
    return b''.join(list(lines)), None if stopped else process.returncode


# ---- versions: the same content is the same version on every device

BUNDLE_RULE = 'hearting-bundle/v1'
STORE = '.hearting-delivery'
DELIVERY_SCHEMA = 'hearting-delivery/v1'
MANIFEST_SCHEMA = 'hearting-delivery-manifest/v1'
RESERVED_NAMES = frozenset({'cairn'})      # `<dir>/cairn/` belongs to Cairn; compared case-insensitively
LIST_CAP = 200                             # paths named per list in a laptop state file


def content_manifest(root: Path, files: dict[str, int]) -> dict:
    """The viewable copy as sent: each file's size and sha256, the bundle hash and the version ID.

    Rule `hearting-bundle/v1`: one line per sent file, `<sha256>\\t<bytes>\\t<path>\\n`
    (sha256 in 64 lowercase hex, bytes in decimal, path relative with `/` and as
    sent), sorted by the path's UTF-8 bytes; the bundle hash is the sha256 of
    those lines in lowercase hex and the version ID its first 16 digits. It
    covers every sent file and nothing else (no entry page, time, name, ID or
    path on any device), so the same files are the same version everywhere.
    """
    rows = []
    root_fd = nofollow.open_root(root)
    try:
        for rel in sorted(files, key=lambda p: p.encode('utf-8')):
            digest, size = hashlib.sha256(), 0
            with os.fdopen(nofollow.open_relative(root_fd, rel.split('/')), 'rb') as handle:
                for chunk in iter(lambda: handle.read(1 << 20), b''):
                    digest.update(chunk)
                    size += len(chunk)
            rows.append({'path': rel, 'bytes': size, 'sha256': digest.hexdigest()})
    finally:
        os.close(root_fd)
    listing = ''.join(f"{row['sha256']}\t{row['bytes']}\t{row['path']}\n" for row in rows)
    bundle = hashlib.sha256(listing.encode('utf-8')).hexdigest()
    return {'version_id': bundle[:16], 'bundle_sha256': bundle, 'files': rows,
            'bytes': sum(row['bytes'] for row in rows)}


def _id_hash(key: str) -> str:
    return 'show_' + hashlib.sha256(key.encode('utf-8')).hexdigest()[:32]


def _obj(value) -> dict:
    return value if isinstance(value, dict) else {}


def _utc(ts: float) -> str:
    return time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(ts))


def _below_root(path: str) -> tuple[Path, list[str], str] | None:
    """(artifact root, parts below it, project folder name) of a path under `.agent_reports`/`.claude_reports`."""
    parts = path.split('/')
    idx = next((i for i in range(len(parts) - 2, 0, -1) if parts[i] in index_page.ROOT_NAMES), None)
    if idx is None:
        return None
    return Path('/'.join(parts[:idx + 1])), parts[idx + 1:], parts[idx - 1]


def _producer_manifest(root: Path, below: list[str], read: list | None = None) -> dict | None:
    """The cycle's sealed manifest, or the producer's open one while the cycle runs."""
    if len(below) < 5 or below[0] != 'campaigns' or below[3] != 'artifacts':
        return None
    cycle = root / below[0] / below[1] / below[2]
    if (cycle / 'manifest.json').is_file():
        index_page.note_read(read, cycle / 'manifest.json')
        return json.loads((cycle / 'manifest.json').read_text(encoding='utf-8'))
    index_page.note_read(read, cycle / '.cycle.json')
    cycle_id = _obj(json.loads((cycle / '.cycle.json').read_text(encoding='utf-8'))).get('cycle_id')
    if isinstance(cycle_id, str) and re.fullmatch(r'cyc_[0-9a-f]+', cycle_id):
        open_manifest = root / '.runtime' / 'artifact-producer' / 'v1' / 'open-manifests' / f'{cycle_id}.json'
        if open_manifest.is_file():
            index_page.note_read(read, open_manifest)
            return json.loads(open_manifest.read_text(encoding='utf-8'))
    return None


def _path_only_id(path: str) -> str:
    """The ID a page gets from its path alone: below an artifact root without an identity, or outside every root."""
    found = _below_root(path)
    if found is None:
        return _id_hash('host-path\n' + path)
    _, below, project = found
    return _id_hash('project:' + project + '\n' + '/'.join(below))


def _root_identity(root: Path, read: list | None = None):
    index_page.note_read(read, root / artifact_identity.ADMISSION_REL / 'root-identity.json')
    return artifact_identity.read_root_identity(root)


def project_identity(project: str, read: list | None = None):
    """The identity of a project's artifact root; None when it has none (`read` as in `artifact_ref`)."""
    return _root_identity(artifact_root_selection.select_artifact_root(Path(project)), read)


def artifact_ref(source: str, entry: str, entry_sha256: str | None = None, read: list | None = None) -> dict:
    """What was handed over, named the same on every device (never a laptop path or a local address).

    A page the producer's cycle manifest lists (sealed, or open while the cycle
    runs: an open checkpoint keeps its ID when sealed) keeps that
    `artifact_id`; another page under an artifact root is named from the root
    identity and its path below the root; anything else from its path on this
    computer.
    """
    path = posixpath.join(source, entry)
    found = _below_root(path)
    if found is None:
        return {'artifact_id': _path_only_id(path), 'kind': 'host-path', 'locator': path}
    root, below, _ = found
    locator = '/'.join(below[3:])
    with contextlib.suppress(Exception):     # an unreadable manifest falls back to the path below the root
        manifest = _producer_manifest(root, below, read)
        revisions = [r for r in _obj(manifest).get('artifact_revisions') or []
                     if isinstance(r, dict) and _obj(r.get('locator')).get('path') == locator and r.get('artifact_id')]
        if revisions:
            same = [r for r in revisions if entry_sha256 and r.get('content_digest') == 'sha256:' + entry_sha256]
            chosen = (same or revisions)[-1]
            ref = {'artifact_id': chosen['artifact_id'], 'kind': 'producer', 'locator': locator,
                   'manifest_id': manifest.get('manifest_id'), 'cycle_id': _obj(manifest.get('cycle')).get('cycle_id')}
            if same:
                ref['artifact_revision_id'] = chosen.get('artifact_revision_id')
            return {k: v for k, v in ref.items() if v}
    identity = None
    with contextlib.suppress(Exception):
        identity = _root_identity(root, read)
    artifact_id = _id_hash(identity.artifact_root_id + '\n' + '/'.join(below)) if identity else _path_only_id(path)
    return {'artifact_id': artifact_id, 'kind': 'root-path', 'locator': '/'.join(below)}


def provenance(source: str, entry: str, entry_sha256: str | None, about: dict, read: list | None = None) -> dict:
    """Optional fields: the original's root, path and hash, a display name, and the work it belongs to.

    `hearting show` sends the files as they are, so the original's hash is
    the entry file's hash in the sent copy; a field that cannot be known is
    left out. `read` collects the files the fields are read from.
    """
    out: dict = {}
    path = posixpath.join(source, entry)
    found = _below_root(path)
    original = {'sha256': entry_sha256}
    work: dict = {}
    if found:
        root, below, _ = found
        original['path'] = '/'.join(below)
        with contextlib.suppress(Exception):
            identity = _root_identity(root, read)
            if identity:
                original.update(root_id=identity.artifact_root_id, repository_id=identity.repository_id)
        if len(below) >= 3 and below[0] == 'campaigns':
            with contextlib.suppress(Exception):
                index_page.note_read(read, root / below[0] / below[1] / below[2] / '.cycle.json')
                binding = _obj(json.loads((root / below[0] / below[1] / below[2] / '.cycle.json').read_text(encoding='utf-8')))
                work.update(campaign_id=binding.get('campaign_id'), cycle_id=binding.get('cycle_id'))
    else:
        original['host_path'] = path
    work.update(campaign_key=about.get('campaign_key'), item=about.get('item'))
    out['source'] = {k: v for k, v in original.items() if v}
    work = {k: v for k, v in work.items() if isinstance(v, str) and v}
    if work:
        out['work'] = work
    if about.get('title'):
        out['display_name'] = about['title']
    return out


# ---- the laptop side: shell text run there

# `$H`: the laptop's sha256 command. One run hashes many files and prints
# `<sha256>  <path>` per file (`\` first when the path is escaped).
HASHER = ('if command -v sha256sum >/dev/null 2>&1; then H=sha256sum; '
          'elif command -v shasum >/dev/null 2>&1; then H="shasum -a 256"; else H="openssl dgst -sha256 -r"; fi; ')
# Regular files (and anything else that is not a folder) below `.`, hidden names
# left out: the hand-over mark, a stale control folder, Finder's .DS_Store.
FILES = "find . -path '*/.*' -prune -o -type f -print"
ODD = "find . -path '*/.*' -prune -o ! -type d ! -type f -print"
# `top <key> <file>`: a top-level string field of a JSON file this command wrote (indent 1).
TOP = r'''top() { sed -n "s/^ \"$1\": \"\([^\"]*\)\".*/\1/p" "$2" | head -n 1; }; '''
# `jl <file>`: up to LIST_CAP lines of the file as a JSON list of strings.
JSON_LIST = (r'''jl() { printf '['; c=; head -n %d "$1" | while IFS= read -r p; do '''
             r'''printf '%%s"%%s"' "$c" "$(printf '%%s' "$p" | sed 's/\\/\\\\/g; s/"/\\"/g')"; c=,; done; printf ']'; }''' % LIST_CAP)
# `check <folder>`: the folder against `manifest.tsv`, all files hashed in one
# run. Sets ok (files whose sha256 matches), have (regular files), odd (other
# entries), extra and clean, and writes the missing, mismatched and extra paths.
# A path is looked up by the name the list gives, so a laptop that stores names
# in another Unicode form still finds them. A send's own copy that went inside
# the version folder for a moment (see TRACE) is not counted: it is no file of
# the version, nor a change there. Which subfolders are such copies is read
# from the same listing the comparison uses. Listed names may be decomposed
# where the manifest names are composed (a laptop that stores them so lists
# them so); when the laptop's iconv can compose that form, listed names are
# composed before the extra comparison, and are compared as listed when it
# cannot.
CHECK_AWK = r'''FILENAME == ARGV[1] { l = $0; e = 0; if (substr(l, 1, 1) == "\\") { e = 1; l = substr(l, 2) }
 h = substr(l, 1, 64); r = substr(l, 65); t = substr(r, 1, 2)
 if (t == "  " || t == " *") p = substr(r, 3); else p = substr(r, 2)
 if (e) { gsub(/\\\\/, "\001", p); gsub(/\\n/, "\n", p); gsub(/\001/, "\\", p) }
 if (substr(p, 1, 2) == "./") p = substr(p, 3)
 got[p] = h; next }
{ if (!($3 in got)) print $3 > (out "/l.missing"); else if (got[$3] != $1) print $3 > (out "/l.mismatched"); else ok++ }
END { print ok + 0 }'''
# `trace <version folder>/<name>`: whether that is a send's own copy that went inside the version between its two
# renames — named `<version>.<attempt 8 hex>` and holding that attempt's own mark (its third line is the attempt), or
# already gone. A link, or a folder without that mark (a person's own copy), is not.
TRACE = ('trace() { tv=${1%/*}; tv=${tv##*/}; case ${1##*/} in "$tv".' + '[0-9a-f]' * 8 + ') ;; *) return 1;; esac; '
         '[ -e "$1" ] || [ -L "$1" ] || return 0; [ -d "$1" ] && [ ! -L "$1" ] && '
         '[ "$(sed -n 3p "$1/.hearting-show" 2>/dev/null)" = "${1##*.}" ]; }')
CHECK = ('check() { : > "$ctl/l.missing"; : > "$ctl/l.mismatched"; : > "$ctl/l.extra"; '
         'nfc=0; printf \'x\\n\' | iconv -f UTF-8-MAC -t UTF-8 >/dev/null 2>&1 && nfc=1; '
         '( cd "$1" && sed "s|^|./|" "$ctl/paths" | tr "\\n" "\\000" | xargs -0 $H 2>/dev/null ) > "$ctl/sums"; '
         "ok=$(awk -F \"$T\" -v out=\"$ctl\" '" + CHECK_AWK + "' \"$ctl/sums\" \"$ctl/manifest.tsv\"); "
         f'(cd "$1" && {FILES}) > "$ctl/in.f"; (cd "$1" && {ODD}) > "$ctl/in.o"; '
         # of the subfolders this listing names, the ones that are such copies
         """sed -n 's|^\\./\\([^/]*\\)/.*|\\1|p' "$ctl/in.f" "$ctl/in.o" | LC_ALL=C sort -u | """
         'while IFS= read -r x; do trace "$1/$x" && (printf "./%s/\\n" "$x"); done > "$ctl/tr"; '
         'if [ -s "$ctl/tr" ]; then for x in f o; do grep -v -F -f "$ctl/tr" "$ctl/in.$x" > "$ctl/in.y"; '
         'mv -f "$ctl/in.y" "$ctl/in.$x"; done; fi; '
         'have=$(wc -l < "$ctl/in.f" | tr -d " "); odd=$(wc -l < "$ctl/in.o" | tr -d " "); '
         'present=$((total - $(wc -l < "$ctl/l.missing"))); extra=$((have - present)); [ "$extra" -ge 0 ] || extra=0; '
         'extra=$((extra + odd)); '
         'cat "$ctl/in.f" "$ctl/in.o" | sed "s|^\\./||" > "$ctl/in.a"; '
         'if [ "$nfc" = 1 ]; then iconv -f UTF-8-MAC -t UTF-8 < "$ctl/in.a" > "$ctl/in.n" 2>/dev/null '
         '&& mv "$ctl/in.n" "$ctl/in.a"; fi; '
         'grep -Fxv -f "$ctl/paths" "$ctl/in.a" '
         '''| LC_ALL=C grep -v '[[:cntrl:]]' > "$ctl/l.extra"; '''
         'clean=0; [ "$ok" = "$total" ] && [ "$have" = "$total" ] && [ "$odd" = 0 ] && clean=1; }')
# `meta`: one version's lines, from its list (`manifests/<version>.json`, written by `_dump`): the time it was
# first checked, its artifact ID and open path as JSON values (for `verified`), then its fields in the state.
META_AWK = r'''function grab(line, key,   v) { v = substr(line, length(key) + 7); sub(/",?$/, "", v); return v }
index($0, " \"artifact_id\": \"") == 1 && !ha { ha = 1; va = grab($0, "artifact_id") }
index($0, " \"bundle_sha256\": \"") == 1 && !hs { hs = 1; vs = grab($0, "bundle_sha256") }
index($0, " \"created_at\": \"") == 1 && !hc { hc = 1; vc = grab($0, "created_at") }
index($0, " \"entry\": \"") == 1 && !he { he = 1; ve = grab($0, "entry") }
index($0, "   \"path\": ") == 1 { nf++ }
index($0, "   \"bytes\": ") == 1 { v = substr($0, 13); sub(/,$/, "", v); nb += v }
END { k = ENVIRON["k"]; vt = ENVIRON["vt"]
 va = (va == "") ? "null" : "\"" va "\""
 vs = (vs ~ /^[0-9a-f]+$/) ? "\"" vs "\"" : "null"
 vc = (vc ~ /^[0-9TZ:-]+$/) ? "\"" vc "\"" : "null"
 vp = "\"" ENVIRON["st"] "/v/" k "/" ((ve == "") ? ENVIRON["ei"] : ve) "\""
 print vt; print va; print vp
 printf "   \"artifact_id\": %s,\n   \"state\": \"verified\",\n   \"verified_at\": %s,\n   \"path\": \"v/%s\",\n", va, vt, k
 printf "   \"open\": %s,\n   \"manifest\": \"manifests/%s.json\",\n   \"bundle_sha256\": %s,\n", vp, k, vs
 printf "   \"files\": %d,\n   \"bytes\": %d,\n   \"created_at\": %s,\n", nf, nb, vc }'''
# `versions`: each `<version>\t<openable>` line as its entry in the state (its lines, its last check, openable).
VERSIONS_AWK = r'''{ k = $1; printf "%s\n  \"%s\": {\n", (NR > 1 ? "," : ""), k
 if (k == "legacy") printf "   \"state\": \"verified\",\n   \"path\": null,\n   \"open\": %s,\n   \"legacy\": true,\n", ENVIRON["jl"]
 else { f = ENVIRON["st"] "/meta/" k; n = 0; vt = "null"
  while ((getline l < f) > 0) { n++; if (n == 1) vt = l; else if (n > 3) print l }
  close(f); f = ENVIRON["st"] "/seen/" k; s = 0
  while ((getline l < f) > 0) { print l; s++ }
  close(f); if (!s) printf "   \"checked_at\": %s,\n", vt }
 printf "   \"openable\": %s\n  }", $2 }'''
# `conflicts`: each recorded conflict as an entry of the list.
CONFLICTS_AWK = r'''{ f = ENVIRON["st"] "/conflicts/" $0; printf "%s\n  ", (NR > 1 ? "," : ""); while ((getline l < f) > 0) print l; close(f) }'''
# put <temp> <file> <its last line>: every shared file changes only this way, by one rename of a temp written in
# full (its last line as it must end proves it); otherwise the temp goes, the file stays
PUT = ('put() { if [ -s "$1" ]; then case $(tail -n 1 "$1") in $3) mv -f "$1" "$2" && return 0;; esac; fi; '
       'rm -f "$1"; return 1; }')
# `lid <list>`: the sha256 of the list there, `-` when there is none: which list a page was made from.
LIST_ID = 'lid() { x=-; [ -f "$1" ] && x=$($H < "$1" | cut -c1-64); printf %s "$x"; }'
# How often a list made from one since rewritten is made again.
LIST_ROUNDS = 3
# Shell that prints each value only the laptop knows, for the state templates.
FILL = {
    'state': 'printf \'"%s"\' "$st"',
    'received': 'printf %s "$ok"',
    'missing': 'jl "$ctl/l.missing"',
    'mismatched': 'jl "$ctl/l.mismatched"',
    'extra': 'jl "$ctl/l.extra"',
    'extra_count': 'printf %s "$extra"',
    'reasons': 'printf "[%s]" "$reasons"',
    'dc_changed': 'jl "$ctl/l.mismatched"',
    'dc_missing': 'jl "$ctl/l.missing"',
    'dc_extra': 'jl "$ctl/l.extra"',
}
# The choosing call reads at most this long; what it did not report is not known.
CHOOSE_SECONDS = 30


def _put_list(list_path: str) -> str:
    """`put_list`: `$wk/index.html` becomes the list, only over the one it was made from (`$was`, see `lid`)."""
    return ('put_list() { new=$(lid "$wk/index.html"); '
            f'if [ -L {list_path} ] || {{ [ -e {list_path} ] && ! head -c 4096 {list_path} 2>/dev/null '
            f'| grep -q {index_page.MARK}; }}; then echo @@index-taken; '
            f'elif [ "$(lid {list_path})" != "$was" ]; then echo @@index-stale; '
            f"elif put \"$wk/index.html\" {list_path} '</html>'; then was=$new; echo @@index-ok; "
            'else echo @@index-failed; fi; }')


def _list_again(laptop: dict, base_dir: str, marker: str, nonce: str, make, deadline: float | None = None) -> str:
    """Another hand-over wrote the list after this one read it: read the folder again, make the page with
    `make(folders)` and write it over the list just read. 'ok', or why it stays unwritten. No call runs past
    `deadline` (`time.monotonic`), when one is given."""
    def seconds() -> float:
        return CHOOSE_SECONDS if deadline is None else max(0.0, min(CHOOSE_SECONDS, deadline - time.monotonic()))
    q = shlex.quote
    list_path = q(posixpath.join(base_dir, 'index.html'))
    read = (f'base={q(base_dir)}; ' + HASHER + LIST_ID + f'; printf "@@listed\\t%s\\n" "$(lid {list_path})"; '
            + index_page.LISTING)
    try:
        for _ in range(LIST_ROUNDS):
            text = _remote_listing(laptop, read, timeout=seconds())[0].decode('utf-8', 'replace')
            listed = next((line.partition('\t')[2] for line in text.split('\n') if line.startswith('@@listed\t')), None)
            folders, complete = index_page.parse_listing(text)
            if listed is None or not complete:
                return 'listing'
            try:
                page = make(folders)
            except Exception:
                return 'error'
            write = (f'cd {q(base_dir)} || exit 5; store={STORE}/{marker}; [ ! -L {STORE} ] && [ ! -L "$store" ] || exit 5; '
                     f'wk="$(pwd -P)/$store/.wk-{nonce}"; mkdir -p "$wk" || exit 1; was={q(listed)}; '
                     + HASHER + PUT + '; ' + LIST_ID + '; ' + _put_list(list_path)
                     + '; cat > "$wk/index.html" && put_list; rm -rf "${wk:?}"')
            done = _remote(laptop, write, data=page.encode('utf-8'), timeout=seconds())
            said = done.stdout.decode('utf-8', 'replace').split()
            if said != ['@@index-stale']:
                return {'@@index-ok': 'ok', '@@index-taken': 'taken'}.get(said[-1] if said else '', 'failed')
    except (OSError, subprocess.TimeoutExpired):
        pass
    return 'failed'


def _laptop_names(bundle: dict) -> list[str]:
    names = [bundle['name'], bundle['name'] + '-' + bundle['id']]
    return [n for n in names if n.lower() not in RESERVED_NAMES]


def _choose_script(laptop: dict, bundle: dict, version_id: str, listing: bool) -> str:
    """Pick the laptop name (ours or free), report what is already there, and list the folder.

    `<name>` is ours when it is our link into `.hearting-delivery/<id>/`, or a
    folder of the earlier format whose hand-over mark is ours; anything else
    (and `cairn`, which belongs to Cairn) is left alone and `<name>-<id>` is
    tried. Whether the version is already published is reported (`@@scan`)
    before anything slow; of the copies of this version cut off earlier
    (`incoming/<version>.<attempt>`), only the one holding the most files is
    hashed, in one run (`@@from` names it), and `@@inventoried` says that list
    is whole. Nothing is written but the delivery folder itself.
    """
    marker, own = bundle['id'], f'{STORE}/{bundle["id"]}'
    names = ' '.join(shlex.quote(n) for n in _laptop_names(bundle))
    return (f'set -e; base={_remote_base(laptop)}; mkdir -p "$base"; cd "$base"; base=$(pwd -P); T=$(printf "\\t"); '
            + TOP + HASHER +
            f'for name in {names}; do '
            f'if [ -L "$name" ]; then case $(readlink "$name") in {own}/*) ;; *) continue;; esac; '
            f'elif [ -e "$name" ]; then {{ [ -d "$name" ] && [ "$(head -n 1 "$name/.hearting-show" 2>/dev/null)" = {marker} ]; }} || continue; fi; '
            f'store={own}; ver={version_id}; '
            f'if [ -L {STORE} ] || [ -L "$store" ]; then exit 5; fi; mkdir -p "$store"; '
            'printf "@@dir\\t%s/%s\\n" "$base" "$name"; '
            'if [ -L "$name" ]; then if [ -d "$name" ]; then printf "@@link\\t%s\\n" "$(readlink "$name")"; fi; '
            'elif [ -d "$name" ]; then printf "@@link\\tlegacy\\n"; fi; '
            'if [ -f "$store/delivery.json" ]; then printf "@@state\\t%s\\n" "$(tr -d "\\n" < "$store/delivery.json")"; fi; '
            'm="$store/manifests/$ver.json"; if [ -f "$m" ]; then '
            'printf "@@manifest\\t%s\\t%s\\t%s\\n" "$(top bundle_sha256 "$m")" "$(top artifact_id "$m")" "$(top created_at "$m")"; fi; '
            'v=0; i=0; [ -d "$store/v/$ver" ] && [ ! -L "$store/v/$ver" ] && v=1; '
            # of this version's copies cut off earlier, the one holding the most files of the page (each send has its
            # own; a control part not yet moved out is not counted)
            'src=; most=-1; for d in "$store/incoming/$ver".*; do [ -d "$d" ] && [ ! -L "$d" ] || continue; '
            f'c=$(cd "$d" && {FILES} | wc -l | tr -d " "); if [ "$c" -gt "$most" ]; then most=$c; src=$d; fi; done; '
            '[ -n "$src" ] && i=1; '
            'printf "@@scan\\t%s\\t%s\\n" "$v" "$i"; '
            'if [ "$i" = 1 ] && [ "$v" = 0 ]; then printf "@@from\\t%s\\n" "${src##*.}"; '
            "( cd \"$src\" && find . -path '*/.*' -prune -o -type f -exec $H {} + ) | sed \"s/^/@@sum$T/\"; fi; "
            'printf "@@inventoried\\n"; '
            + (LIST_ID + '; printf "@@listed\\t%s\\n" "$(lid index.html)"; ' + index_page.LISTING if listing else '')
            + 'exit 0; done; exit 3')


def _receive_script(base_dir: str, name: str, marker: str, version_id: str, bundle_sha256: str, nonce: str, *,
                    mode: str, order: str, now: str, receiving: str | None, templates: dict[str, list[str]],
                    entry: str, token: str, pages: list[str], listed: str, unreadable: bool, carried: str | None) -> str:
    """Receive, check, and publish a version only when every file passes; no lock, no waiting.

    Sends of one delivery may overlap; none waits for or looks at another,
    because no two write to the same place. Each receives into a folder of
    its own (`incoming/<version>.<attempt>/`); a copy that passes becomes
    `v/<version>/` in one rename, and a version folder is never written
    again. When another send published the version first (ours lands inside
    it), only ours is taken out and theirs is checked; such a copy is never
    counted as part of a version. What each send learns
    stays in files of its own (`tx/<version>/<order>-<attempt>.0|1`, the
    version's last check `seen/<version>`, a success mark `ok/`, a conflict
    `conflicts/`), and `delivery.json`, the `<name>` alias and the list are
    rebuilt from what is on the disk and replaced whole; written, the disk
    is read again and they are written again if it changed meanwhile (at
    most three times). Every shared file changes only by one rename of a
    copy written in full (`put`); a send that could not write the state, the
    alias or its own record ends as a failure (exit 1), not as arrived. Which version opens: of the versions whose listed
    files are all there, the one most recently handed over (the sender's
    order) among those that arrived, then the newest checked one; none when
    none is whole. Nothing is decided before the control members are all
    there (`ready`) and `manifest.tsv` hashes to the bundle hash, and a
    version is published only when the end member came too. A copy cut
    after its last file stays in its folder; the next send copies the files
    that still match from it and receives only the rest. A version already
    published (`same`, or found there now) is checked where it is; files
    changed or removed there are recorded, never written over. `conflict`
    changes no file and records the conflict. Leftovers are cleared by age
    only (a copy a day old, or ten minutes once its version is published,
    and nothing in it changed in the last ten minutes; a send's own copy left
    inside a version, ten minutes), whenever this send ends, arrived or not (`sweep`, from the exit
    trap), never what it copied from unless this send published the version,
    never a folder sends share, and never at the cost of the send. The stream is unpacked only inside this send's
    own folder. With what opens, the laptop says how far it had seen (the
    latest hand-over among the checked records), so the sender can tell an
    answer given before another send published from a later one.
    """
    q = shlex.quote

    def assemble(prefix: str, out: str) -> str:
        # In a subshell: a write that fails inside leaves no buffered output
        # behind in this shell, where a later $(...) would pick it up.
        keys = templates[prefix]
        parts = [f'cat "$ctl/{prefix}.{i}" && {FILL[key]}' for i, key in enumerate(keys)]
        return '( { ' + ' && '.join(parts + [f'cat "$ctl/{prefix}.{len(keys)}"']) + f'; }} > {out} )'

    list_path = q(posixpath.join(base_dir, 'index.html'))
    entry_inner = json.dumps(entry, ensure_ascii=False)[1:-1]
    legacy_open = json.dumps(f'{name}/{entry}', ensure_ascii=False)
    lines = [
        'set -e', f'cd {q(base_dir)}', 'B=$(pwd -P)', 'T=$(printf "\\t")',
        f'store={STORE}/{marker}', f'ver={version_id}', f'n={nonce}', f'name={q(name)}', f'mode={mode}',
        f'entry={q(entry)}', f'ord={order}', f'now={now}', f'ei={q(entry_inner)}', f'jname={q(json.dumps(name, ensure_ascii=False))}',
        f'jlegacy={q(legacy_open)}', 'ctl="$B/$store/.ctl-$n"', 'wk="$B/$store/.wk-$n"',
        # a new version is received in a folder of this send's own; anything else only brings control members
        'if [ "$mode" = new ]; then rx="$store/incoming/$ver.$n"; else rx="$store/.rx-$n"; fi',
        'tdir=$ver; [ "$mode" = conflict ] && tdir=conflict',
        # when it ends, arrived or not: leftovers by age (`sweep`, once the store is known to be no link), then
        # only this send's own scratch; a shared folder stays even when empty (another send may be making its own
        # place in it); neither changes how the send ended
        """trap 'st=$?; set +e; cd "$B" 2>/dev/null && [ "$swp" = 1 ] && sweep; """
        """rm -rf "${ctl:?}" "${wk:?}" "$B/${store:?}/.rx-$n" "$B/${store:?}/.raced-$n" "$B/.hearting-link-$n"; exit $st' EXIT""",
        "trap '' HUP PIPE",
        # never follow a link out of the delivery folder
        f'[ ! -L {STORE} ] && [ ! -L "$store" ] || exit 5', 'mkdir -p "$store"', '[ ! -L "$store" ] || exit 5',
        'for d in incoming v manifests tx seen ok conflicts meta; do [ ! -L "$store/$d" ] || exit 5; done',
        'mkdir -p "$store/incoming" "$store/v" "$store/manifests" "$store/tx"',
        HASHER.rstrip('; '), TOP.rstrip('; '), PUT,
        'mkdir "$wk"', 'mkdir -p "$store/incoming"', 'mkdir "$rx"', '[ ! -L "$rx" ] || exit 5',
    ]
    if unreadable:      # a state this command cannot read is kept, never thrown away
        lines += ['if [ -f "$store/delivery.json" ]; then h=$($H < "$store/delivery.json" | cut -c1-16); '
                  '[ -f "$store/delivery.unreadable-$h.json" ] || cp "$store/delivery.json" "$store/delivery.unreadable-$h.json"; fi']
        if carried:     # and the last success it recorded stays the last success
            lines += [f'mkdir -p "$store/ok" && : > "$store/ok/{carried}-$n"']
    lines += [
        'set +e',
        JSON_LIST, TRACE, CHECK,
        # listed <list>: 0 there and not empty, 1 missing or empty, 2 there but unreadable (only a list that does not
        # look whole by its size is read, one byte)
        'listed() { [ -s "$1" ] && return 0; [ -e "$1" ] || [ -L "$1" ] || return 1; '
        'x=$(head -c 1 "$1" 2>/dev/null) || return 2; [ -n "$x" ] && return 0; return 1; }',
        # Once per version: its fields and its listed files, from its list and its mark, which never change
        # (`meta/<version>`: what opens, its artifact, its first-check time, then its lines in the state).
        'mkmeta() { k=$1; m="$store/manifests/$k.json"; '
        'vt=null; x=$(sed -n 2p "$store/v/$k/.hearting-show" 2>/dev/null); case $x in ""|*[!0-9TZ:-]*) ;; *) vt="\\"$x\\"";; esac; '
        # a list there but unreadable: nothing changes; a list missing or naming no file: the version is not whole
        # (no list of its files is kept, so it never opens), but an earlier-format folder's list is its entry
        'rm -f "$wk/p"; c=0; listed "$m"; case $? in 2) return 1;; 0) '
        'c=$(grep -c \'^   "path": \' "$m" 2>/dev/null); [ $? -le 1 ] || return 1;; esac; '
        'if [ "$c" -gt 0 ]; then '
        """sed -n 's/^   "path": "\\(.*\\)",$/\\1/p' "$m" | sed 's/\\\\"/"/g; s/\\\\\\\\/\\\\/g' > "$wk/p" """
        '&& [ "$(wc -l < "$wk/p" | tr -d " ")" = "$c" ] && '
        "k=\"$k\" vt=\"$vt\" st=\"$store\" ei=\"$ei\" awk '" + META_AWK + "' \"$m\" > \"$wk/m\" || { rm -f \"$wk/p\" \"$wk/m\"; return 1; }; "
        """else { case $k in legacy-*) (printf '%s\\n' "$entry" > "$wk/p");; esac && ( { """
        """printf '%s\\nnull\\n"%s/v/%s/%s"\\n   "artifact_id": null,\\n   "state": "verified",\\n   "verified_at": %s,\\n   """
        """"path": "v/%s",\\n   "open": "%s/v/%s/%s",\\n   "manifest": null,\\n   "bundle_sha256": null,\\n   "files": null,\\n   """
        """"bytes": null,\\n' "$vt" "$store" "$k" "$ei" "$vt" "$k" "$store" "$k" "$ei"; """
        """case $k in legacy-*) printf '   "legacy": true,\\n';; esac; printf '   "created_at": null,\\n'; } > "$wk/m" ); } """
        '|| { rm -f "$wk/p" "$wk/m"; return 1; }; fi; '
        """mkdir -p "$store/meta" && { [ ! -e "$wk/p" ] || put "$wk/p" "$store/meta/$k.paths" '*'; } """
        """&& put "$wk/m" "$store/meta/$k" '   "created_at": *,'; }""",
        # openable: every file its list names is in its folder as a regular file (changed content still opens)
        'av() { op=false; [ -d "$1" ] && [ ! -L "$1" ] && [ -s "$2" ] || return 0; '
        'while IFS= read -r p; do if [ ! -f "$1/$p" ] || [ -L "$1/$p" ]; then return 0; fi; done < "$2"; op=true; }',
        # The state, from the disk alone: the latest hand-over is the target; every version folder is a
        # version, openable while every listed file is there; the one that opens is the openable one
        # most recently handed over among those that arrived, then the newest checked.
        # (fails when anything it needs could not be read or written: then nothing is replaced)
        'build() { fail=0; : > "$wk/vl" || fail=1; ops=; '
        'for d in "$store"/v/*; do [ -d "$d" ] && [ ! -L "$d" ] || continue; k=${d##*/}; '
        'case $k in ""|*[!0-9a-z-]*) continue;; esac; '
        # whether its list is there is looked at every time (the cache only spares reading it): a version whose
        # list is missing or empty is not whole; one that cannot be read changes nothing
        'lw=0; case $k in legacy-*) ;; *) listed "$store/manifests/$k.json"; lw=$?;; esac; [ "$lw" = 2 ] && { fail=1; continue; }; '
        '{ [ -s "$store/meta/$k" ] && { [ -s "$store/meta/$k.paths" ] || [ "$lw" = 1 ]; }; } || mkmeta "$k" || { fail=1; continue; }; '
        'op=false; [ "$lw" = 1 ] || av "$d" "$store/meta/$k.paths"; a=; IFS= read -r a < "$store/meta/$k"; '
        """(printf '%s\\t%s\\t%s\\n' "$k" "$op" "$a" >> "$wk/vl") || fail=1; ops="$ops $k:$op"; done; """
        """if [ -d "$name" ] && [ ! -L "$name" ]; then op=false; [ -f "$name/$entry" ] && op=true; """
        """(printf 'legacy\\t%s\\t\\n' "$op" >> "$wk/vl") || fail=1; ops="$ops legacy:$op"; fi; """
        """pk=; grep -l '^  "state": "verified",$' "$store"/tx/*/*.1 2>/dev/null """
        """| sed 's|.*/tx/\\([^/]*\\)/\\([0-9]*\\)-.*|\\2 \\1|' | LC_ALL=C sort -r > "$wk/ord" || fail=1; """
        'while read -r o k; do case "$ops " in *" $k:true "*) pk=$k; break;; esac; done < "$wk/ord"; '
        # how far this look reached: the latest hand-over among the checked records it saw (whole or not)
        'reach=$(head -n 1 "$wk/ord" | cut -d" " -f1); case $reach in ""|*[!0-9]*) reach=0;; esac; '
        """[ -n "$pk" ] || pk=$(awk -F"$T" '$2 == "true" { print $3 "\\t" $1 }' "$wk/vl" | LC_ALL=C sort -r | head -n 1 | cut -f2); """
        """tgt=$(for f in "$store"/tx/*/*.[01]; do [ -f "$f" ] && printf '%s %s\\n' "${f##*/}" "$f"; done | LC_ALL=C sort | tail -n 1 | cut -d' ' -f2); """
        '{ ta=null; ts=null; '
        """if [ -n "$tgt" ]; then x=$(sed -n 's/^  "artifact_id": \\(.*\\),$/\\1/p' "$tgt" | head -n 1); [ -n "$x" ] && ta=$x; """
        """x=$(sed -n 's/^  "started_at": \\(.*\\),$/\\1/p' "$tgt" | head -n 1); [ -n "$x" ] && ts=$x; fi; """
        f"""(printf '{{\\n "schema": "{DELIVERY_SCHEMA}",\\n "delivery_id": "{marker}",\\n "artifact_id": %s,\\n "name": %s,\\n """
        """"entry": "%s",\\n "last_attempt_at": %s,\\n "updated_at": "%s",\\n "target": ' "$ta" "$jname" "$ei" "$ts" "$now"); """
        """if [ -n "$tgt" ]; then cat "$tgt"; else (printf null); fi; (printf ',\\n'); """
        """if [ -z "$pk" ]; then po=; (printf ' "verified": null,\\n'); """
        """elif [ "$pk" = legacy ]; then po=$jlegacy; (printf ' "verified": {"artifact_id": null, "version_id": "legacy", "verified_at": null, "open": %s},\\n' "$po"); """
        """else { IFS= read -r a; IFS= read -r b; IFS= read -r po; } < "$store/meta/$pk"; """
        """(printf ' "verified": {"artifact_id": %s, "version_id": "%s", "verified_at": %s, "open": %s},\\n' "$b" "$pk" "$a" "$po"); fi; """
        """x=$(ls "$store/ok" 2>/dev/null | LC_ALL=C sort | tail -n 1 | cut -c1-20); case $x in ""|*[!0-9TZ:-]*) x=null;; *) x="\\"$x\\"";; esac; """
        """(printf ' "last_success_at": %s,\\n "versions": {' "$x"); """
        "LC_ALL=C sort \"$wk/vl\" | jl=\"$jlegacy\" st=\"$store\" awk -F\"$T\" '" + VERSIONS_AWK + "'; "
        """(printf '\\n },\\n "conflicts": ['); """
        f"""ls "$store/conflicts" 2>/dev/null | LC_ALL=C sort | tail -n {LIST_CAP} | st="$store" awk '""" + CONFLICTS_AWK + "'; "
        """(printf '\\n ]\\n}\\n'); } > "$wk/delivery.json"; [ "$fail" = 0 ]; }""",
        # the alias follows what opens; an earlier-format folder gives way to a checked version and is kept as one
        'place_alias() { [ -n "$pk" ] && [ "$pk" != legacy ] || return 0; want="$store/v/$pk"; '
        'if [ -L "$name" ]; then [ "$(readlink "$name")" = "$want" ] && return 0; '
        'elif [ -d "$name" ]; then mv "$name" "$store/v/legacy-$n" || return 1; [ -L "$store/v/legacy-$n" ] && rm -f "$store/v/legacy-$n"; '
        'elif [ -e "$name" ]; then return 0; fi; '
        'ln -s "$want" ".hearting-link-$n" && { mv -Tf ".hearting-link-$n" "$name" 2>/dev/null || mv -hf ".hearting-link-$n" "$name"; }; }',
    ]
    if pages:     # the list follows what opens: it never links a copy that is not whole, nor says arrived when it did not
        lines += [f'was={q(listed)}', LIST_ID, _put_list(list_path),
                  'place_list() { if [ -z "$pk" ]; then i=none; elif [ "$pk" = legacy ]; then i=legacy; '
                  'elif [ "$pk" = "$ver" ] && [ "$publish" = 1 ]; then i=ok; else i=kept; fi; '
                  '[ -f "$ctl/index-$i.html" ] || i=none; [ -f "$ctl/index-$i.html" ] || return 0; '
                  # when the alias points at the version that opens, the list links it by its name path
                  'if [ -L "$name" ] && [ "$(readlink "$name")" = "$store/v/$pk" ]; then '
                  f'sed "s/{token}/$pk/g; s|href=\\"{STORE}/{marker}/v/$pk/|href=\\"$name/|g" "$ctl/index-$i.html" > "$wk/index.html" || {{ echo @@index-failed; return 0; }}; '
                  'else '
                  f'sed "s/{token}/$pk/g" "$ctl/index-$i.html" > "$wk/index.html" || {{ echo @@index-failed; return 0; }}; fi; '
                  'put_list; }']
    else:
        lines += ['place_list() { :; }']
    lines += [
        # what the state is built from, read cheaply (names and inode numbers): a change means another send wrote
        'seen_disk() { ls -i "$store/v" "$store/tx" "$store"/tx/* "$store/seen" "$store/ok" "$store/conflicts" 2>/dev/null '
        '| $H | cut -c1-64; }',
        # written whole; if the disk changed while it was built and written, built and written again (at most three times)
        'settle() { r=0; while [ "$r" -lt "$2" ]; do f0=$(seen_disk); '
        """build && put "$wk/delivery.json" "$store/delivery.json" '}' || return 1; place_alias || return 1; """
        '[ "$1" = 1 ] && place_list; [ "$(seen_disk)" = "$f0" ] && break; r=$((r + 1)); done; return 0; }',
        # this send's own leftover records: of its version, the latest and the latest that arrived stay
        'prune() { d="$store/tx/$tdir"; if [ -d "$d" ]; then ls "$d" | LC_ALL=C sort > "$wk/l"; top=$(tail -n 1 "$wk/l"); '
        """good=$(grep -l '^  "state": "verified",$' "$d"/*.1 2>/dev/null | LC_ALL=C sort | tail -n 1); good=${good##*/}; """
        'while IFS= read -r b; do [ "$b" = "$top" ] || [ "$b" = "$good" ] || rm -f "$d/$b"; done < "$wk/l"; fi; '
        'ls "$store/ok" 2>/dev/null | LC_ALL=C sort > "$wk/l"; top=$(tail -n 1 "$wk/l"); '
        'while IFS= read -r b; do [ "$b" = "$top" ] || rm -f "$store/ok/$b"; done < "$wk/l"; '
        f'ls "$store/conflicts" 2>/dev/null | LC_ALL=C sort -r | tail -n +{LIST_CAP + 1} > "$wk/l"; '
        'while IFS= read -r b; do rm -f "$store/conflicts/$b"; done < "$wk/l"; return 0; }',
        # Leftovers, by age only, once this send ends (arrived or not, from the exit trap); never its own folder or a
        # shared one, nor what it copied from until its version is published here (a send that arrived needs it no
        # more, and the page may never be sent again); whatever cannot be removed stays and changes nothing of the send.
        # The age judgements below read the exit status, not captured output: a write this send failed may leave
        # buffered output in the shell that a capture would pick up as if the folder had matched.
        'sweep() { keep=; [ -s "$ctl/reuse" ] && IFS="$T" read -r ka _kpath < "$ctl/reuse" && keep="$store/incoming/$ver.$ka"; '
        'for d in "$store"/incoming/*; do [ -d "$d" ] && [ ! -L "$d" ] || continue; '
        '{ { [ "$d" = "$keep" ] && [ "$publish" != 1 ]; } || [ "$d" = "$rx" ]; } && continue; k=${d##*/}; k=${k%%.*}; '
        # a receiving folder a day old, or ten minutes once its version is published, and never while anything in
        # it changed in the last ten minutes (a send may still be writing deep inside a folder whose own time is old)
        'a=1440; [ -d "$store/v/$k" ] && a=10; find "$d" -maxdepth 0 -mmin +$a 2>/dev/null | grep -q . && '
        '! find "$d" -mmin -10 2>/dev/null | grep -q . && rm -rf "${d:?}" 2>/dev/null; done; '
        # a send's own copy left inside a published version between its two renames (its shell died there)
        'for t in "$store"/v/*/*.*; do [ -d "$t" ] && [ ! -L "${t%/*}" ] && trace "$t" || continue; '
        'find "$t" -maxdepth 0 -mmin +10 2>/dev/null | grep -q . && rm -rf "${t:?}" 2>/dev/null; done; '
        # what was tried of a version never published (no checked record), a day untouched and not the latest
        # hand-over (known only once the state was built)
        '[ -n "$tgt" ] && find "$store/tx" -mindepth 1 -maxdepth 1 -type d -mmin +1440 2>/dev/null | while IFS= read -r d; do '
        '[ -d "$store/v/${d##*/}" ] && continue; case $tgt in "$d"/*) continue;; esac; '
        """grep -q '^  "state": "verified",$' "$d"/*.1 2>/dev/null && continue; rm -rf "${d:?}" 2>/dev/null; done; """
        """find "$store" -maxdepth 1 \\( -name '.ctl-*' -o -name '.wk-*' -o -name '.rx-*' -o -name '.raced-*' \\) """
        """-mmin +1440 -exec rm -rf {} + 2>/dev/null; """
        """find . -maxdepth 1 -name '.hearting-link-*' -mmin +120 -exec rm -f {} + 2>/dev/null; return 0; }""",
        # from here on every end of this send, arrived or not, sweeps (the store is known to be no link)
        'publish=0; bad=0; swp=1',
    ]
    if receiving is not None:     # this hand-over is the target from now on: receiving, until it ends
        lines += [f'{{ (printf "%s" {q(receiving)} > "$wk/tx") && mkdir -p "$store/tx/$ver" && '
                  """put "$wk/tx" "$store/tx/$ver/$ord-$n.0" ' }'; } || exit 1""", 'settle 0 3 || exit 1']
    lines += [
        # unpack only inside this send's own folder, never in the laptop folder or anywhere else
        'cd "$rx" && [ "$(pwd -P)" = "$B/$rx" ] || exit 3',
        'tar -xf -;', 'torn=$?',
        'if [ "$(pwd -P 2>/dev/null)" != "$B/$rx" ]; then cd "$B"; exit 3; fi',
        'cd "$B"',
        '[ -d "$rx/.hearting-ctl-$n" ] && mv "$rx/.hearting-ctl-$n" "$ctl"',
        # the control members are whole only when the last of them came and the list is the one sent
        'whole=0; [ -f "$ctl/ready" ] && [ "$($H < "$ctl/manifest.tsv" | cut -c1-64)" = ' + bundle_sha256 + ' ] && whole=1',
        'if [ "$whole" != 1 ]; then [ "$mode" = new ] && rm -rf "${rx:?}"; exit 3; fi',
        '[ -f "$ctl/end" ] || torn=1',                # tar may end quietly at a member boundary: the end member says
        # files of this version a copy cut off earlier holds: copied (never moved or linked), checked below with the rest
        'if [ "$mode" = new ] && [ -f "$ctl/reuse" ]; then while IFS="$T" read -r from p; do s="$store/incoming/$ver.$from/$p"; '
        'if [ -f "$s" ] && [ ! -L "$s" ] && [ ! -e "$rx/$p" ]; then case $p in */*) mkdir -p "$rx/${p%/*}";; esac; cp "$s" "$rx/$p"; fi; '
        'done < "$ctl/reuse"; fi',
        'cut -f3 "$ctl/manifest.tsv" > "$ctl/paths"; total=$(wc -l < "$ctl/paths" | tr -d " ")',
        """changed=0; ok=0; extra=0; clean=0; kind=; st=failed; reasons='"missing-files"'""",
        ': > "$ctl/l.missing"; : > "$ctl/l.mismatched"; : > "$ctl/l.extra"',
        'if [ "$mode" != conflict ]; then',
        '  [ -s "$store/manifests/$ver.json" ] || { [ "$(top bundle_sha256 "$ctl/manifest.json")" = ' + bundle_sha256 + ' ] '
        """&& put "$ctl/manifest.json" "$store/manifests/$ver.json" '}'; } || bad=1""",
        # already published (or published meanwhile): check it there; our own copy of it is not kept
        '  if [ -d "$store/v/$ver" ] && [ ! -L "$store/v/$ver" ]; then kind=same; [ "$mode" = new ] && rm -rf "${rx:?}"',
        '  elif [ "$mode" = same ]; then kind=gone',
        '  else kind=new; fi',
        '  if [ "$kind" = new ]; then',
        '    check "$rx"',
        # published in one rename, only with the end member too; otherwise the checked files wait for the next send
        f'    if [ "$clean" = 1 ] && [ "$torn" = 0 ] && [ "$bad" = 0 ] && (printf "%s\\n%s\\n%s\\n" {marker} "$now" "$n" > "$rx/.hearting-show") && mv "$rx" "$store/v/$ver"; then',
        # another send published it first and ours went inside it: only ours (its own name) is taken out
        '      if [ -d "$store/v/$ver/$ver.$n" ]; then mv "$store/v/$ver/$ver.$n" "$store/.raced-$n"; rm -rf "$B/${store:?}/.raced-$n"; kind=same',
        '      else publish=1; fi',
        '    fi',
        '  fi',
        # a version already there is checked only when the whole transfer came; cut before its end: interrupted
        '  if [ "$kind" = same ] && [ "$torn" = 0 ]; then check "$store/v/$ver"; '
        'if [ "$clean" = 1 ]; then publish=1; else changed=1; fi; fi',
        '  if [ "$kind" = new ] || { [ "$kind" = same ] && [ "$torn" = 0 ]; }; then',
        '    printf "@@checked\\t%s\\t%s\\t%s\\n" "$ok" "$total" "$extra"',
        '    sed "s/^/@@missing$T/" "$ctl/l.missing"; sed "s/^/@@mismatched$T/" "$ctl/l.mismatched"; '
        'sed "s/^/@@extra$T/" "$ctl/l.extra"',
        '  fi',
        '  st=failed; [ "$torn" = 0 ] || st=interrupted',
        '  reasons=; add() { reasons="$reasons${reasons:+,}\\"$1\\""; }',
        '  [ "$torn" = 0 ] || add interrupted; [ -s "$ctl/l.missing" ] || [ "$kind" = gone ] && add missing-files',
        '  [ -s "$ctl/l.mismatched" ] && add hash-mismatch; [ "$extra" = 0 ] || add extra-files',
        'fi',
        # what this send learnt, each in a file of its own
        'if [ "$mode" = conflict ]; then',
        '  ' + assemble('tx-cfl', '"$wk/tx"') + '; out=@@conflict; '
        """{ mkdir -p "$store/conflicts" && cp "$ctl/conflict" "$wk/c" && put "$wk/c" "$store/conflicts/$ord-$n" ' }'; } || bad=1""",
        'elif [ "$publish" = 1 ]; then',
        '  ' + assemble('tx-ok', '"$wk/tx"') + '; out=@@placed',
        'elif [ "$changed" = 1 ]; then',
        '  ' + assemble('tx-chg', '"$wk/tx"') + '; out=@@changed',
        'else',
        '  ' + assemble('tx-bad', '"$wk/tx"') + '; out=@@failed',
        'fi',
        """{ mkdir -p "$store/tx/$tdir" && put "$wk/tx" "$store/tx/$tdir/$ord-$n.1" ' }' && rm -f "$store/tx/$tdir/$ord-$n.0"; } || bad=1""",
        'if [ "$changed" = 1 ]; then ' + assemble('seen-chg', '"$wk/seen"') + '; elif [ "$publish" = 1 ]; then cp "$ctl/seen-ok" "$wk/seen"; fi',
        """[ ! -e "$wk/seen" ] || { mkdir -p "$store/seen" && put "$wk/seen" "$store/seen/$ver" '*,'; } || bad=1""",
        '[ "$publish" != 1 ] || { mkdir -p "$store/ok" && : > "$store/ok/$now-$n"; } || bad=1',
        'settle 1 3 || bad=1', 'prune',
        # the state, the alias or this send's own record could not be written whole: it did not arrive (what it
        # published stays; the next send finds it there)
        '[ "$bad" = 0 ] || exit 1',
        # whether the name alias points at the version that opens, read from the link itself
        'ali=0; [ -L "$name" ] && [ "$(readlink "$name")" = "$store/v/$pk" ] && ali=1; '
        'echo "$out"', 'printf \'@@pick\\t%s\\t%s\\t%s\\t%s\\n\' "$pk" "$po" "$ali" "$reach"',
        '[ "$publish" = 1 ] || [ "$changed" = 1 ] || [ "$mode" = conflict ] || [ "$torn" = 0 ] || exit 4',
    ]
    return '\n'.join(lines)


def _template(text: str, nonce: str, fills: dict[str, str] = FILL) -> tuple[list[str], list[str]]:
    """Split a state at the placeholders only the laptop can fill: (parts, keys in order)."""
    found = sorted((text.find(json.dumps(f'\0{key}-{nonce}')), key) for key in fills
                   if json.dumps(f'\0{key}-{nonce}') in text)
    parts, keys, pos = [], [], 0
    for at, key in found:
        parts.append(text[pos:at])
        keys.append(key)
        pos = at + len(json.dumps(f'\0{key}-{nonce}'))
    return parts + [text[pos:]], keys


def _dump(value) -> str:
    return json.dumps(value, ensure_ascii=False, indent=1) + '\n'


def _hashed(line: str) -> tuple[str, str] | None:
    """(sha256, path) from one line of the laptop's sha256 tool, or None."""
    escaped = line.startswith('\\')
    line = line[1:] if escaped else line
    digest, rest = line[:64], line[64:]
    if not re.fullmatch(r'[0-9a-f]{64}', digest):
        return None
    path = rest[2:] if rest[:2] in ('  ', ' *') else rest[1:]
    if escaped:
        path = re.sub(r'\\(.)', lambda m: '\n' if m.group(1) == 'n' else m.group(1), path)
    return digest, path[2:] if path.startswith('./') else path


def copy_to_laptop(laptop: dict, bundle: dict, root: Path, files: dict[str, int], index=None,
                   seconds: float | None = None) -> dict:
    """Deliver the folder to the laptop as a version checked file by file there.

    Files only: nothing is opened on the laptop. Three IDs stay apart: the
    artifact ID and the version ID (from the content, so a retry keeps both),
    and one attempt ID per transfer. The files go to a hidden folder; only
    when every file's sha256 matches and nothing else is there does the copy
    become `<dir>/.hearting-delivery/<id>/v/<version>/`, a fixed path whose
    content never changes, and the `<dir>/<name>` alias move to it in one
    rename, and only when the whole transfer arrived (its end member too).
    Otherwise every copy that opened before still opens. A copy cut off is
    continued next time with only the files that did not arrive; a version
    the laptop already holds is not sent again, and its files are never
    rewritten: changes made there are recorded, not undone. A version opens
    only while every file its list names is there (changed content opens as
    an edited copy): what opens, and where the alias points, is of the whole
    versions the one handed over last among those that arrived, else the
    newest, or nothing. Sends may overlap and none waits: each receives into
    a folder of its own there, publishing is one rename, and what opens is
    worked out again from what is on the disk whoever writes last. No
    version is removed. When the laptop could not say in time whether the
    version is there, nothing is sent. `delivery.json` beside the versions records the
    attempted and the verified version for other programs on the laptop. A
    name this command did not create (and `cairn`) is left alone and
    `<name>-<id>` is used instead; a file whose name holds a backslash cannot
    be opened here and is left out.

    With `index(folders, laptop_dir, outcome) -> text`, the call that chooses
    the folder also lists the laptop folder, and the copy carries the list for
    each outcome; the one that matches what opens there is renamed over
    `<laptop dir>/index.html` (two hand-overs at once never leave a half-written
    list). It goes only over the list the pages were made from, with no other
    ssh call; when another hand-over wrote it meanwhile, the folder is listed
    again and the page made again from the records here (`_list_again`, two
    more calls), so neither row is lost. An `index.html` this command did not
    write is left alone. The outcome is `result['index']`; it never changes the
    copy's own state. With `seconds`, the choosing call, the transfer and the
    list written again are stopped when that time is up (a choosing call or a
    transfer cut so is `timeout`); the next send continues there.
    """
    deadline = None if seconds is None else time.monotonic() + seconds
    choose_seconds = CHOOSE_SECONDS if seconds is None else min(CHOOSE_SECONDS, seconds)
    # A name with a backslash cannot be opened here (nor served): it stays out, the rest goes.
    left_out = sorted(rel for rel in files if '\\' in rel)
    files = {rel: size for rel, size in files.items() if rel not in left_out}
    total = sum(files.values())
    if total > MAX_LAPTOP_BYTES:
        return {'state': 'skipped', 'reason': 'too-large'}
    marker = bundle['id']
    attempt_id = 'tx_' + secrets.token_hex(8)
    nonce = attempt_id[3:11]
    if bundle['entry'] in left_out:      # sending again would never help: say why
        return {'state': 'missing', 'reason': 'entry-name', 'attempt_id': attempt_id}
    try:
        content = content_manifest(root, files)
    except OSError:
        return {'state': 'missing', 'reason': 'copy-failed', 'attempt_id': attempt_id}
    version_id = content['version_id']
    sums = {row['path']: row['sha256'] for row in content['files']}
    artifact = page_artifact(bundle, sums.get(bundle['entry']))      # the ID fixed at the page's first hand-over
    facts = {'version_id': version_id, 'attempt_id': attempt_id, 'bundle_sha256': content['bundle_sha256'],
             'artifact': artifact, **({'left_out': left_out[:10]} if left_out else {})}
    choose = _choose_script(laptop, bundle, version_id, bool(index))
    try:
        if index:   # stopped (None) once the time is up: the folder may be chosen with the listing cut short
            stdout, code = _remote_listing(laptop, choose, timeout=choose_seconds)
        else:
            chosen = _remote(laptop, choose, timeout=choose_seconds)
            stdout, code = chosen.stdout, chosen.returncode
    except subprocess.TimeoutExpired as exc:
        stdout, code = exc.stdout or b'', None
    except OSError:
        return {'state': 'missing', 'reason': 'unreachable', **facts}
    if code == 3:
        return {'state': 'missing', 'reason': 'name-taken', **facts}
    if code == 5:
        return {'state': 'missing', 'reason': 'unsafe', **facts}
    cut = code is None and deadline is not None and time.monotonic() >= deadline      # by `seconds`, not by the laptop
    text = stdout.decode('utf-8', 'replace')
    lines = text.split('\n')     # a name may hold U+2028 and the like: only a newline ends a row
    rows = {key: [line.split('\t')[1:] for line in lines if line.startswith(key + '\t')]
            for key in ('@@dir', '@@link', '@@manifest', '@@kept', '@@scan', '@@odd', '@@listed')}
    remote_dir = [r[0] for r in rows['@@dir'] if r][-1:]
    if code not in (0, None) or not remote_dir or not remote_dir[0].startswith('/'):
        return {'state': 'missing', 'reason': 'timeout' if cut else 'unreachable', **facts}
    scan = rows['@@scan'][-1] if rows['@@scan'] else None
    if not scan or len(scan) != 2:      # not known whether the version is there: send nothing
        return {'state': 'missing', 'reason': 'timeout' if cut else 'slow', **facts}
    published_there, inventoried = scan[0] == '1', '@@inventoried' in lines
    remote_dir = remote_dir[0]
    name, base_dir = posixpath.basename(remote_dir), posixpath.dirname(remote_dir)
    entry = bundle['entry']

    def fixed(vid: str) -> str:        # a version's open path below `<dir>`: it never shows other content
        return f'{STORE}/{marker}/v/{vid}/{entry}'

    def url(rel: str) -> str:
        return 'file://' + quote(posixpath.join(base_dir, rel), safe='/')

    raw_state = [line.partition('\t')[2] for line in lines if line.startswith('@@state\t')]
    unreadable, carried = False, None
    if raw_state:
        try:
            earlier = json.loads(raw_state[-1])
        except ValueError:
            earlier = None
        if not isinstance(earlier, dict) or earlier.get('delivery_id') != marker:
            # Kept on the laptop as it is; the state is rebuilt from the versions there, its last success kept.
            unreadable = True
            found = re.search(r'"last_success_at": "([0-9TZ:-]{20})"', raw_state[-1])
            carried = found.group(1) if found else None
    # A version recorded under this ID before: the same IDs never carry other content.
    recorded = rows['@@manifest'][-1] if rows['@@manifest'] else None
    conflict = bool(recorded and recorded[0] and recorded[0] != content['bundle_sha256'])
    if recorded and not conflict and len(recorded) > 1 and recorded[1]:
        artifact = {**artifact, 'artifact_id': recorded[1]}     # a retry keeps the pair it was first sent as
        facts['artifact'] = artifact
    now = time.time()
    created = (recorded[2] if recorded and len(recorded) > 2 and recorded[2] and not conflict else None) or _utc(now)
    mode = 'conflict' if conflict else 'same' if published_there else 'new'
    # Files a copy of this version cut off earlier holds there, by NFC name; only a whole list says what can be
    # skipped. They are copied into this send's own folder there, so only names a line can carry are reused.
    expected = {unicodedata.normalize('NFC', rel): digest for rel, digest in sums.items()}
    source = next((line.partition('\t')[2] for line in lines if line.startswith('@@from\t')), '')
    held: dict[str, str] = {}
    if inventoried and re.fullmatch(r'[0-9a-f]{8}', source):
        for line in lines:
            if line.startswith('@@sum\t'):
                pair = _hashed(line[len('@@sum\t'):])
                if pair:
                    held[unicodedata.normalize('NFC', pair[1])] = pair[0]
    reuse = sorted(rel for rel in files if mode == 'new' and expected.get(unicodedata.normalize('NFC', rel))
                   and held.get(unicodedata.normalize('NFC', rel)) == expected[unicodedata.normalize('NFC', rel)]
                   and _printable_name(rel) and '\t' not in rel)
    send = [rel for rel in files if rel not in set(reuse)] if mode == 'new' else []
    pending = sorted(unicodedata.normalize('NFC', rel) for rel in send)
    target = {'artifact_id': artifact['artifact_id'], 'version_id': version_id, 'attempt_id': attempt_id,
              'state': 'receiving', 'files': len(expected), 'received': len(expected) - len(pending),
              'missing': pending[:LIST_CAP], 'mismatched': [], 'extra': [], 'extra_count': 0, 'reasons': [],
              'manifest': f'manifests/{version_id}.json', 'started_at': _utc(now), 'checked_at': None}

    def tok(key: str) -> str:
        return f'\0{key}-{nonce}'

    def nested(value: dict) -> str:
        """A JSON object as it sits one level into `delivery.json` (the laptop puts it there as it is)."""
        return json.dumps(value, ensure_ascii=False, indent=1).replace('\n', '\n ')

    # This send's own record there, one per outcome; the laptop fills what only it knows.
    checked_now = {'checked_at': _utc(now)}
    records = {
        'tx-ok': nested({**target, 'state': 'verified', 'received': len(expected), 'missing': [], **checked_now}),
        'tx-bad': nested({**target, **{k: tok(k) for k in ('state', 'received', 'missing', 'mismatched', 'extra',
                                                            'extra_count', 'reasons')}, **checked_now}),
        # The version is there but files in it were changed or removed there: recorded, never written over.
        'tx-chg': nested({**target, 'state': 'verified', 'received': tok('received'), 'missing': [], **checked_now}),
        'tx-cfl': nested({**target, 'state': 'conflict', 'missing': [], 'reasons': ['conflict'], **checked_now}),
        'seen-chg': (f'   "checked_at": {json.dumps(_utc(now))},\n   "device_changes": '
                     + json.dumps({'changed': tok('dc_changed'), 'missing': tok('dc_missing'), 'extra': tok('dc_extra')})
                     + ',\n'),
    }
    templates, parts = {}, {}
    for prefix, text_ in records.items():
        pieces, templates[prefix] = _template(text_, nonce)
        parts.update({f'{prefix}.{i}': piece for i, piece in enumerate(pieces)})
    parts['seen-ok'] = f'   "checked_at": {json.dumps(_utc(now))},\n'
    if mode == 'conflict':
        parts['conflict'] = nested({
            'artifact_id': artifact['artifact_id'], 'version_id': version_id, 'attempt_id': attempt_id, 'at': _utc(now),
            'recorded_bundle_sha256': recorded[0] if recorded else None,
            'sent_bundle_sha256': content['bundle_sha256']})
    manifest = {'schema': MANIFEST_SCHEMA, 'artifact_id': artifact['artifact_id'], 'version_id': version_id,
                'bundle_sha256': content['bundle_sha256'], 'bundle_rule': BUNDLE_RULE, 'entry': entry,
                'files': content['files'], 'created_at': created, 'delivery_id': marker, 'artifact': artifact,
                **provenance(bundle['source'], entry, sums.get(entry), _obj(bundle.get('about')))}
    # The list for each thing the laptop may find opens; the version it opens is put in there.
    token = f'ZZ{nonce}ZZ'
    link = (rows['@@link'][-1] or [''])[0] if rows['@@link'] else ''
    listed = (rows['@@listed'][-1] or ['-'])[0] if rows['@@listed'] else '-'     # the list the pages are made from
    pages, index_state = {}, None
    if index:
        folders, complete = index_page.parse_listing(text)
        if not complete:
            index_state = {'state': 'unwritten', 'reason': 'listing'}
        else:
            others = [f for f in folders if f['dir'] != name]
            mine = {'dir': name, 'mtime': int(now), 'marker': marker, 'marked': True, 'files': None, 'bytes': None}
            try:
                for page, state_, current in (('index-ok.html', 'arrived', {'version_id': token, 'open': fixed(token)}),
                                              ('index-kept.html', 'mismatch', {'version_id': token, 'open': fixed(token)}),
                                              ('index-legacy.html', 'mismatch', {'version_id': 'legacy', 'open': f'{name}/{entry}'})):
                    if page != 'index-legacy.html' or link == 'legacy':
                        pages[page] = index(others + [mine], base_dir, {'laptop': {'state': state_, 't': now},
                                                                        'laptop_current': current})
                # None whole: its folder there (if any) stays listed, as another hand-over's list shows it.
                pages['index-none.html'] = index(folders, base_dir, {
                    'laptop': {'state': 'mismatch', 't': now}, 'laptop_current': None})
            except Exception:       # a list that cannot be made never stops the copy
                pages, index_state = {}, {'state': 'unwritten', 'reason': 'error'}
    control = {'manifest.tsv': ''.join(f"{row['sha256']}\t{row['bytes']}\t{row['path']}\n" for row in content['files']),
               'manifest.json': _dump(manifest), **parts, **pages,
               **({'reuse': ''.join(f'{source}\t{rel}\n' for rel in reuse)} if reuse else {}),
               'ready': ''}         # last control member: everything before it arrived whole
    # Hand-overs are ordered by the sender's own time for this hand-over, never by the laptop's clock.
    order = '%017d' % int(bundle.get('order') or float(bundle.get('updated') or now) * 1_000_000)
    receive = _receive_script(base_dir, name, marker, version_id, content['bundle_sha256'], nonce, mode=mode,
                              order=order, now=_utc(now), receiving=nested(target) if mode == 'new' else None,
                              templates=templates, entry=entry, token=token, pages=list(pages), listed=listed,
                              unreadable=unreadable, carried=carried)
    # What opens is said only by a laptop that decided it; until then the last one it said stands
    # (another send may have changed it meanwhile).
    kept: dict = {}
    try:
        process = subprocess.Popen(_ssh(laptop) + ['/bin/sh -c ' + shlex.quote(receive)],
                                   stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    except OSError:     # e.g. a command the system will not start: one line, never a traceback
        return _with_index({'state': 'missing', 'reason': 'launch', **facts, **kept}, index_state)
    output: dict[str, bytes] = {}

    def drain(stream_name, stream):
        output[stream_name] = stream.read()

    readers = [threading.Thread(target=drain, args=(n, s), daemon=True)
               for n, s in (('out', process.stdout), ('err', process.stderr))]
    for reader in readers: reader.start()
    # Stopped from outside: a write into a slow connection would otherwise wait past the time.
    stop = None if deadline is None else threading.Timer(max(0.0, deadline - time.monotonic()), process.kill)
    if stop:
        stop.daemon = True
        stop.start()
    root_fd = nofollow.open_root(root)
    try:
        with tarfile.open(fileobj=process.stdin, mode='w|', format=tarfile.PAX_FORMAT) as archive:
            # The control members go first: a copy cut in the middle can still say what is missing.
            for member, body in control.items():
                data = body.encode('utf-8')
                info = tarfile.TarInfo(f'.hearting-ctl-{nonce}/{member}')
                info.size, info.mtime, info.mode = len(data), int(now), 0o644
                archive.addfile(info, io.BytesIO(data))
            for rel in send:
                fd = nofollow.open_relative(root_fd, rel.split('/'))
                with os.fdopen(fd, 'rb') as handle:
                    info = tarfile.TarInfo(rel)
                    meta = os.fstat(handle.fileno())
                    info.size, info.mtime, info.mode = meta.st_size, int(meta.st_mtime), 0o644
                    archive.addfile(info, handle)
            info = tarfile.TarInfo(f'.hearting-ctl-{nonce}/end')       # last: the whole stream arrived
            info.mtime, info.mode = int(now), 0o644
            archive.addfile(info, io.BytesIO(b''))
    except OSError:
        pass
    finally:
        os.close(root_fd)
        with contextlib.suppress(OSError): process.stdin.close()
    if pages:
        index_state = {'state': 'unwritten', 'reason': 'copy'}
    facts.update(sent=len(send), reused=mode != 'new')
    # Until the laptop says otherwise, what opened before still opens there.
    try:
        process.wait(timeout=max(120, total / 500_000))
    except subprocess.TimeoutExpired:
        process.kill(); process.wait()
        return _with_index({'state': 'missing', 'reason': 'timeout', **facts, **kept}, index_state)
    finally:
        if stop:
            stop.cancel()
    if stop and process.returncode < 0 and time.monotonic() >= deadline:
        return _with_index({'state': 'missing', 'reason': 'timeout', **facts, **kept}, index_state)
    for reader in readers: reader.join(timeout=5)
    checked, found, outcome, pick = None, {'missing': [], 'mismatched': [], 'extra': []}, None, None
    for line in output.get('out', b'').decode('utf-8', 'replace').split('\n'):
        if line.startswith('@@pick\t'):
            # <version that opens>\t<its open path, as JSON>\t<the name alias points at it>\t<the latest hand-over seen>
            key, _, rest = line[len('@@pick\t'):].partition('\t')
            head, cut, reach = rest.rpartition('\t')
            opens, sep, ali = head.rpartition('\t') if cut else ('', '', '')
            if not sep or ali not in ('0', '1'):
                opens, ali = head, '0'
            try:
                opens = json.loads(opens) if key else None
            except ValueError:
                opens = None
            pick = ((key, opens, ali == '1') if key and isinstance(opens, str) else ('', None, False)), \
                int(reach) if reach.isdigit() else 0
        elif pages and line.startswith('@@index-'):
            placed = line[len('@@index-'):]
            index_state = ({'state': 'written', 'url': url('index.html')} if placed == 'ok'
                           else {'state': 'unwritten', 'reason': placed if placed in ('taken', 'stale') else 'failed'})
        elif line.startswith('@@checked\t'):
            checked = [int(v) if v.strip().isdigit() else 0 for v in line.split('\t')[1:4]]
        elif line.split('\t', 1)[0] in ('@@missing', '@@mismatched', '@@extra'):
            found[line.split('\t', 1)[0][2:]].append(line.split('\t', 1)[1])
        elif line in ('@@placed', '@@failed', '@@conflict', '@@changed'):
            outcome = line
    pick_key, pick_aliased = '', False
    if pick is not None:      # what the laptop found whole and opens now (none: nothing whole), and how far it saw
        (key, opens, aliased), reach = pick
        pick_key, pick_aliased = key, aliased
        # The link a person is given names the version by its name path when the alias points at it;
        # the recorded open path stays the version's own.
        shown = url(f'{name}/{entry}') if aliased else url(opens) if key else None
        kept = {'current': {'version_id': key, 'url': shown, 'open': opens} if key else None,
                'current_seen': reach}
    if index_state and index_state.get('reason') == 'stale':     # another hand-over wrote the list meanwhile
        placed = 'failed'
        if pick is not None:
            said = {'laptop': {'state': 'arrived' if pick_key == version_id and outcome == '@@placed' else 'mismatch',
                               't': now},
                    'laptop_current': None if not pick_key else {
                        'version_id': pick_key, 'open': f'{name}/{entry}' if pick_key == 'legacy' else fixed(pick_key)}}

            def again(folders):
                page = index(folders, base_dir, said)
                # linked by the name path when the alias points at what opens, as the laptop does for its pages
                return page.replace(f'href="{STORE}/{marker}/v/{pick_key}/', f'href="{name}/') if pick_aliased else page

            placed = _list_again(laptop, base_dir, marker, nonce, again, deadline)
        index_state = ({'state': 'written', 'url': url('index.html')} if placed == 'ok'
                       else {'state': 'unwritten', 'reason': placed})
    if process.returncode == 5:
        return _with_index({'state': 'missing', 'reason': 'unsafe', **facts, **kept}, index_state)
    if process.returncode != 0:
        return _with_index({'state': 'missing', 'reason': 'copy-failed', **facts, **kept}, index_state)
    if outcome == '@@conflict':
        return _with_index({'state': 'missing', 'reason': 'conflict', **facts, **kept}, index_state)
    if outcome is None:
        return _with_index({'state': 'missing', 'reason': 'copy-failed', **facts, **kept}, index_state)
    matched, _total, extra = checked if checked and len(checked) == 3 else (0, len(expected), 0)
    result = {'dir': remote_dir, 'matched': matched, 'expected': len(expected), 'bytes': total, 'extra': extra,
              't': time.time(), **facts}
    if outcome == '@@placed':
        shown = f'{name}/{entry}' if pick_aliased and pick_key == version_id else fixed(version_id)
        result.update(state='arrived', url=url(shown), **kept)
    elif outcome == '@@changed':
        result.update(state='mismatch', device_changes={
            'changed': found['mismatched'][:10], 'missing': found['missing'][:10], 'extra': found['extra'][:10]}, **kept)
    else:
        result.update(state='mismatch', **{f'{k}_paths': v[:10] for k, v in found.items()}, **kept)
    return _with_index(result, index_state)


def _with_index(result: dict, index_state: dict | None) -> dict:
    if index_state is not None:
        result['index'] = index_state
    return result


def _settle_current(record: dict, result: dict) -> None:
    """`laptop_current`: the version the laptop was last seen to open, kept across hand-overs.

    None when the laptop said nothing whole opens there (kept apart from never
    having said, so the list links nothing). Left as it was when the laptop did
    not decide (not reached, cut short in its control part). An answer is as
    new as what the laptop had seen when it gave it (`current_seen`: the latest
    hand-over among the checked records there, whole or not): one that had seen
    less than the answer kept is dropped, one that had seen as much or more
    replaces it. Whether that send arrived, when it was handed over and in
    which order the answers are recorded play no part, so an answer given
    before another send published there never hides it, and a version broken
    there since is no longer named.
    """
    if 'current' not in result:
        return
    seen = result.get('current_seen') if isinstance(result.get('current_seen'), int) else 0
    kept = record.get('laptop_current_seen')
    if seen < (kept if isinstance(kept, int) else 0):
        return
    record.pop('laptop_current_order', None)
    record['laptop_current_seen'] = seen
    if result['current']:
        record['laptop_current'] = {**result['current'], 't': result.get('t')}
    else:       # the laptop said nothing whole opens: kept as such, apart from never having said
        record['laptop_current'] = None


# ---------------------------------------------------------------- reading the state

def browser_seen(rows: list[dict], bundle: dict) -> dict | None:
    """The latest browser request for this bundle since it was last handed over."""
    seen = [r for r in rows if r.get('id') == bundle['id'] and r.get('kind') == 'browser'
            and r.get('s') in OK_STATUS and r.get('t', 0) >= bundle.get('updated', 0) - 1]
    return seen[-1] if seen else None


def _cairn_alone(cairn) -> bool:
    """Whether Cairn alone brings files to the laptop: set up, and the laptop copy over ssh not kept.

    On the person's own computer there is no such copy to keep.
    """
    return bool(cairn and cairn.on and not (cairn.keep and not viewer.own_computer()))


def describe(bundle: dict, port: int, rows: list[dict], t, *, check=None, index=None, cairn=None,
             registered: bool = True, server_url: bool = False, route: bool = False) -> dict:
    """One bundle's links and states, the same for `show` and `--status` (`index`: `show` only).

    On the person's own computer (`viewer.own_computer`) the preview server's
    loopback address is their link and no laptop line applies. On a server the
    only link offered for this page is one that opens on the person's laptop;
    with none, a line says so and why, and the loopback address, which opens on
    the server's own screen only, is printed by `--status` alone (`server_url`),
    named as that. `report['url']` keeps it for programs. `route`: a laptop is set
    up now, so a page without a copy was not sent when it was handed over.

    With Cairn set up (`cairn`, this command's `cairn_register.Turn`), Cairn
    alone brings files to the laptop: no laptop line or link is given, and the
    registration's state is read from its record (left out while not `registered` yet).
    With the laptop copy kept beside it, both are given, the laptop's first.

    `text` is the block that is not for the person. `link` holds its link and
    no-link lines, which `cairn.person_lines` gives the person when Cairn does
    not have the page.
    """
    browser = browser_seen(rows, bundle)
    on, alone = bool(cairn and cairn.on), _cairn_alone(cairn)
    laptop = None if alone else bundle.get('laptop')
    if laptop and laptop.get('t', 0) < bundle.get('updated', 0):
        # A copy of earlier content (an older record): this hand-over's copy is unconfirmed.
        laptop = {'state': 'missing', 'reason': 'pending', 't': bundle.get('updated', 0)}
    current = bundle.get('laptop_current') if isinstance(bundle.get('laptop_current'), dict) and not alone else None
    states = []
    if browser:
        states.append('opened')
    if laptop and laptop.get('state') == 'arrived':
        states.append('arrived')
    report = {
        'id': bundle['id'], 'name': bundle['name'], 'source': bundle['source'], 'entry': bundle['entry'],
        'files': bundle['files'], 'bytes': bundle['bytes'],
        'url': f'http://localhost:{port}' + _url_path(bundle, bundle['entry']),
        'laptop': laptop, 'browser': browser, 'states': states or ['pending'],
        # absent: the laptop never said; null: it said nothing whole opens there
        **({'laptop_current': bundle['laptop_current']} if 'laptop_current' in bundle and not alone else {}),
        **({'cairn': cairn.info(bundle)} if on and registered else {}),
        'checks': sum(1 for r in rows if r.get('id') == bundle['id'] and r.get('kind') == 'check'),
        'source_present': os.path.isdir(bundle['source']),
    }
    lines = [t('show.bundle', name=bundle['name'], id=bundle['id'], files=bundle['files'], size=_size(bundle['bytes']))]
    here = viewer.own_computer() and not on     # with Cairn set up, the lines are the same everywhere
    links = []
    if here:
        links += _open_lines(bundle, 'show.link.own', report['url'], t)
    elif laptop and laptop.get('url'):
        links += _open_lines(bundle, 'show.link.laptop', laptop['url'], t)
    elif not alone:     # with Cairn alone, its own line says how the page reaches the laptop
        none = 'show.link.none_new' if laptop and current and current.get('url') else 'show.link.none'
        links.append(t(none, reason=_no_link_reason(laptop, t, route)))
    lines += ['  ' + text for text in links]
    if server_url and not here:
        lines.append('  ' + t('show.link.server', url=report['url']))
    if index and index.get('state') == 'written':
        lines.append('  ' + t('show.link.index', url=index['url']))
    elif index:
        lines.append('  ' + t('show.index.unwritten', reason=t('show.index.reason.' + index.get('reason', 'failed'))))
    if not report['source_present']:
        lines.append('  ' + t('show.source_gone', source=bundle['source']))
    if check is not None:
        lines.append('  ' + t('show.check', ok=check[0], total=check[2]))
        lines += ['    ' + t('show.check.failed', file=rel) for rel in check[1][:10]]
    if browser:
        when = time.strftime('%Y-%m-%d %H:%M', time.localtime(browser['t']))
        lines.append('  ' + t('show.browser.seen', when=when, platform=_platform(browser.get('ua', ''))))
    else:
        lines.append('  ' + t('show.browser.none'))
    if laptop and not here:     # an older record's copy says nothing on the person's own computer
        if laptop.get('state') == 'arrived':
            lines.append('  ' + t('show.laptop.arrived', files=laptop['matched'], size=_size(laptop['bytes'])))
            if isinstance(laptop.get('sent'), int) and laptop['sent'] < laptop['matched']:
                lines.append('  ' + t('show.laptop.resumed', sent=laptop['sent'], total=laptop['matched']))
        elif laptop.get('state') == 'mismatch' and laptop.get('device_changes'):
            # The version is there but files in it were changed or removed there: sending again would not help.
            lines.append('  ' + t('show.laptop.edited', matched=laptop['matched'], total=laptop['expected']))
        elif laptop.get('state') == 'mismatch':
            lines.append('  ' + t('show.laptop.mismatch', matched=laptop['matched'], total=laptop['expected']))
            if laptop.get('extra'):
                lines.append('  ' + t('show.laptop.extra', count=laptop['extra']))
        if laptop.get('left_out'):
            names = ', '.join(laptop['left_out'][:5]) + (', …' if len(laptop['left_out']) > 5 else '')
            lines.append('  ' + t('show.laptop.left_out', count=len(laptop['left_out']), names=names))
        # The new copy has not been checked there: only the copy checked before opens.
        if laptop.get('state') != 'arrived' and current and current.get('url'):
            links.append(t('show.laptop.kept', url=current['url']))
            lines.append('  ' + links[-1])
    if on and registered:
        lines += ['  ' + text for text in cairn.page_lines(bundle)]
    lines.append('  ' + t('show.state', state=' · '.join(t('show.state.' + s) for s in report['states'])))
    report['text'], report['link'] = lines, links
    return report


def _open_lines(bundle: dict, key: str, url: str, t) -> list[str]:
    """The link line for `url`, the entry's address; for a folder of documents, one line for each of them."""
    tail, names = quote(bundle['entry'], safe='/'), bundle.get('documents') or []
    if not names or not url.endswith(tail):
        return [t(key, url=url)]
    more = bundle['files'] - len(names)
    return [f'{rel} — ' + t(key, url=url[:-len(tail)] + quote(rel, safe='/')) for rel in names] \
        + ([t('show.link.more', count=more)] if more > 0 else [])


def _bare(report: dict) -> dict:
    """A report without the lines made of it, as `--json` gives it."""
    return {k: v for k, v in report.items() if k not in ('text', 'link')}


def _called(bundle: dict) -> str:
    """What the person knows a page by: its title (what Cairn would call it), else its name."""
    return _obj(bundle.get('about')).get('title') or bundle['name']


def _for_person(head: str, lines: list[str]) -> list[str]:
    """The last block of the output: all that is given to the person, under `head`."""
    return [head] + ['  ' + text for text in lines]


def _no_link_reason(laptop: dict | None, t, route: bool = False) -> str:
    """Why this hand-over has no link that opens on the laptop."""
    if not laptop:
        return t('show.reason.not-sent' if route else 'show.reason.no-route')
    if laptop.get('state') == 'mismatch':
        return t('show.reason.edited' if laptop.get('device_changes') else 'show.reason.mismatch')
    try:
        return t('show.reason.' + laptop.get('reason', 'unreachable'))
    except KeyError:    # a reason this version no longer gives (a record left by another one)
        return t('show.reason.copy-failed')


_size = index_page.size_text


def _server_line(server: dict, t, *, address: bool = False) -> list[str]:
    """What happened to the preview server; its loopback address only for `--status` (`address`)."""
    lines = [t('show.server', port=server['port'], pid=server.get('pid') or '?')] if address else []
    if server.get('moved_from'):
        lines.append(t('show.port_moved', old=server['moved_from'], new=server['port'], config=config_path()))
    elif server.get('revived'):
        lines.append(t('show.server_started'))
    return lines


# ---------------------------------------------------------------- commands

def _laptop_of(config: dict, cairn) -> dict | None:
    """The laptop a copy goes to. None on the person's own computer, where the preview address opens for them,
    and with Cairn set up (even when unusable) unless its setting keeps the copy."""
    return None if _cairn_alone(cairn) or viewer.own_computer() else config.get('laptop')


def _copy_and_keep(state: Path, laptop: dict, bundle: dict, root: Path, files: dict[str, int], t,
                   seconds: float | None = None) -> dict | None:
    """Copy one page to the laptop and keep the result in its record; what became of the laptop's list.

    `bundle` gets the result as `laptop`.
    """
    def page(folders, laptop_dir, outcome):
        # This hand-over's row as it will read once the laptop has checked it.
        bundles = _registry(state)
        if bundle['token'] in bundles:
            bundles[bundle['token']] = {**bundles[bundle['token']], **outcome}
        return index_page.build(bundles, folders, base=laptop_dir, now=time.time(), t=t, lang=_language())
    try:
        result = copy_to_laptop(laptop, bundle, root, files, index=page, seconds=seconds)
    except OSError:     # the copy could not even start: one line, and the hand-over still stands
        result = {'state': 'missing', 'reason': 'launch'}
    index = result.pop('index', None)
    result.setdefault('t', time.time())
    with _locked(state):
        bundles = _registry(state)
        record = bundles.get(bundle['token'])
        if record is not None:
            stored = _obj(record.get('laptop'))
            mine = int(bundle.get('order') or 0)
            newer = int(record.get('order') or 0) > mine        # handed over again since
            _settle_current(record, result)
            same = bool(stored.get('version_id')) and stored.get('version_id') == result.get('version_id')
            if seconds is not None and result.get('reason') == 'timeout':       # cut off by the catch-up's limit
                # Two tries that both had the whole limit, the second with no fewer files to send: it does not fit.
                # What was left of the time proves nothing, so the earlier try stands as it was.
                before = same and stored.get('whole_limit')
                if seconds >= CATCH_UP_SECONDS - CATCH_UP_LEAST:
                    stuck = before and result.get('sent', 0) >= stored.get('sent', 0)
                    result['stuck' if stuck else 'whole_limit'] = True
                elif before:
                    result.update(whole_limit=True, sent=stored.get('sent', 0))
            elif same and result.get('state') == 'missing':     # ended another way: what the limit showed stands
                result.update({k: stored[k] for k in ('stuck', 'whole_limit') if stored.get(k)})
            if same and stored.get('state') == 'arrived' and result.get('state') != 'arrived':
                pass        # a version that arrived stays arrived: its folder is never written again
            elif not newer or (same and result.get('state') == 'arrived'):
                # Ending after the page was handed over again: only an arrival of the version that newer
                # hand-over wanted is recorded; anything else of an earlier hand-over leaves its record alone.
                record['laptop'] = result
            _save_registry(state, bundles)
            # what this computer now holds as opening there (this send's answer, or a newer one kept)
            bundle.update({k: record[k] for k in ('laptop_current', 'laptop_current_seen') if k in record})
        else:
            _settle_current(bundle, result)
    bundle['laptop'] = result
    return index


def _owed(bundle: dict) -> bool:
    """Whether the laptop did not get this page and no command is copying it now."""
    laptop = _obj(bundle.get('laptop'))
    return laptop.get('state') == 'missing' and not (
        laptop.get('reason') == 'pending' and time.time() - bundle.get('updated', 0) < HANDING_SECONDS)


def _send_late(state: Path, token: str, laptop: dict | None, t, *, send: bool = True,
               seconds: float | None = None) -> tuple[str | None, dict | None]:
    """A page the laptop did not get, sent now from the files there now: (what became of it, its record).

    `sent`, `failed`, `away` (the laptop does not answer), `gone` (its source
    is not there or no longer whole), `send` (not sent: `send` is off), or None
    when nothing is owed.
    """
    bundle = next((b for b in _handed(state, None) if b['token'] == token), None)
    if not laptop or bundle is None or not _owed(bundle):
        return None, bundle
    root, entry = Path(bundle['source']), bundle['entry']
    try:
        errors, _, files = check_bundle(root, entry, from_page=bool(bundle.get('page')))
    except Exception:  # noqa: BLE001 -- one page's trouble never stops the others
        return 'gone', bundle
    if errors:
        return 'gone', bundle
    if not send:
        return 'send', bundle
    try:
        _copy_and_keep(state, laptop, bundle, root, files, t, seconds)
    except Exception:  # noqa: BLE001
        return 'failed', bundle
    result = bundle['laptop']
    if result.get('state') == 'arrived':
        return 'sent', bundle
    return ('away' if result.get('reason') in ('unreachable', 'launch') else 'failed'), bundle


@contextlib.contextmanager
def _late_turn(state: Path, waits=None):
    """The one turn at sending earlier pages and telling Cairn of them, so that no two commands send one page or tell
    of it twice: its lock's descriptor, or None while another has it. With `waits` (called then), it is waited for."""
    state.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(state / 'late.lock', os.O_RDWR | os.O_CREAT, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            if waits is None:
                yield None
                return
            waits()
            fcntl.flock(fd, fcntl.LOCK_EX)
        yield fd
    finally:
        os.close(fd)


def _catch_up(state: Path, laptop: dict, cairn, t, current: str | None = None,
              seconds: float | None = None) -> tuple[int, int]:
    """Send what the laptop missed, and tell Cairn what it does not know, with the turn (`_late_turn`) held.

    After a hand-over's copy arrived (`current`), all within `seconds`; then,
    after the command and without that limit, what the time could not take: a
    page it did not reach, one it cut off, and one that does not fit it
    (`stuck`, see `_copy_and_keep`), which only goes there. The pages tried
    least recently go first. It ends when the laptop stops answering, and no
    more notices go once Cairn does not answer or refuses one. Returns the
    pages sent, and those only the time kept back.
    """
    deadline = math.inf if seconds is None else time.monotonic() + seconds
    quiet, sent, kept_back, asked = False, 0, 0, set()

    def tell(bundle, refused_too=False):
        nonlocal quiet
        left = deadline - time.monotonic()
        if quiet or not bundle or bundle['token'] in asked or left < 1:
            return
        record = cairn.unheard(bundle)
        if not record or record.get('arrival_refused') and not refused_too:      # refused before: after the rest
            return
        asked.add(bundle['token'])
        said = cairn.arrive(bundle, sys.modules[__name__], min(left, cairn_register.ARRIVAL_SECONDS))
        quiet = said in ('waiting', 'refused')

    handed = _handed(state, None)
    tell(next((b for b in handed if b['token'] == current), None))      # handed again just now: this page first
    for owed in sorted(filter(_owed, handed), key=lambda b: b['laptop'].get('t', 0)):
        left = deadline - time.monotonic()
        if left < CATCH_UP_LEAST:
            kept_back += os.path.isfile(os.path.join(owed['source'], owed['entry']))
            continue
        fits = seconds is None or not owed['laptop'].get('stuck')
        came, bundle = _send_late(state, owed['token'], laptop, t, send=fits, seconds=min(left, AFTER_SECONDS))
        if came == 'away':
            kept_back = 0
            break
        if came == 'sent':
            sent += 1
            tell(bundle)
        elif came == 'send' or came == 'failed' and _obj(bundle.get('laptop')).get('reason') == 'timeout':
            kept_back += 1
    # Arrived before and Cairn not told (it was off or refused then): those never refused first.
    for bundle in sorted(_handed(state, None), key=lambda b: (cairn.unheard(b) or {}).get('arrival_refused', '')):
        tell(bundle, refused_too=True)
    return sent, kept_back


def _send_after(state: Path, turn: int) -> bool:
    """Go on with the earlier pages after this command, which hands its turn over with the lock itself: whether it
    started. Ended early (the laptop away, this computer off), nothing is lost: the next hand-over goes on."""
    try:
        return bool(_spawn('--send-after', turn, state))
    except OSError:
        return False


def send_after(turn: int, state: Path) -> int:
    """What `_send_after` started: the pages left, one after another; the turn ends with this process."""
    os.set_inheritable(turn, False)
    t = _translator()
    cairn = cairn_register.Turn(state, t)
    laptop = _laptop_of(read_config(), cairn)
    if laptop:
        _catch_up(state, laptop, cairn, t)
    return 0


def cmd_show(target: str, name: str | None, as_json: bool, asked: dict | None = None) -> int:
    t = _translator()
    config = read_config()
    cairn = cairn_register.Turn(state_dir(), t)
    root, entry, from_page = resolve_target(target)
    if name is not None and not NAME_RE.fullmatch(name):
        raise ShowError(f'--name {name!r}: use English letters, digits, ".", "_" or "-" (up to 64)')
    errors, warnings, files = check_bundle(root, entry, from_page=from_page)
    if errors:
        print(t('show.refused', count=len(errors), folder=root), file=sys.stderr)
        for line in errors:
            print('  ' + line, file=sys.stderr)
        return 3
    state = state_dir()
    laptop = _laptop_of(config, cairn)
    with _locked(state):
        bundle = register(state, root, entry, name, files, from_page, laptop=bool(laptop), asked=asked)
        server = ensure_server(state)
    check = self_check(server['port'], bundle, root, files)
    index = None
    if laptop:
        index = _copy_and_keep(state, laptop, bundle, root, files, t)
    else:
        bundle.pop('laptop', None)
    # A Cairn that is not on this host can stall: the page's lines are said before it is touched. So are a kept
    # laptop copy's, whichever way it registers: a slow or stopped registration never holds its link back.
    links_first = not as_json and (cairn.elsewhere is not None or cairn.store is not None and not _cairn_alone(cairn))
    if links_first:
        report = describe(bundle, server['port'], read_log(state), t, check=check, index=index, cairn=cairn,
                          registered=False)
        print('\n'.join([t('show.person.withheld')] + _server_line(server, t) + report['text']), flush=True)
    cairn.hand_over(bundle, root, files, asked, sys.modules[__name__])
    if not links_first:
        report = describe(bundle, server['port'], read_log(state), t, check=check, index=index, cairn=cairn)

    def catch_up() -> tuple[int, int]:
        """The earlier pages sent now, and those that go on after this command."""
        if not laptop or _obj(bundle.get('laptop')).get('state') != 'arrived':
            return 0, 0     # the laptop did not answer for this page: nothing more is tried
        try:
            with _late_turn(state) as turn:
                if turn is None:
                    return 0, 0
                sent, kept_back = _catch_up(state, laptop, cairn, t, bundle['token'], CATCH_UP_SECONDS)
                return sent, kept_back if kept_back and _send_after(state, turn) else 0
        except Exception:  # noqa: BLE001 -- earlier pages never fail this hand-over
            return 0, 0

    def person() -> list[str]:
        return cairn.head_lines() + cairn.person_lines(bundle, report['link'])

    if as_json:
        sent, going_on = catch_up()
        print(json.dumps({'server': server, 'bundle': _bare(report), 'for_person': person(),
                          'self_check': {'ok': check[0], 'failed': check[1], 'checked': check[2]},
                          'laptop_index': index, 'warnings': warnings,
                          **({'laptop_caught_up': sent} if sent else {}),
                          **({'laptop_going_on': going_on} if going_on else {}),
                          **cairn.json()},
                         ensure_ascii=False, indent=1))
    else:
        if links_first:
            for text in cairn.page_lines(bundle):
                print('  ' + text)
        else:
            print('\n'.join([t('show.person.withheld')] + _server_line(server, t) + cairn.head_lines()
                            + report['text']), flush=True)
        sys.stdout.flush()      # this page is said before any earlier one is sent
        sent, going_on = catch_up()
        if sent:
            print(t('show.catch_up', count=sent))
        if going_on:
            print(t('show.going_on', count=going_on))
        for line in warnings:
            print('  ' + t('show.warning', text=line))
        # Earlier registrations tried after this hand-over: a group of their own, each naming its page. What is
        # for the person comes last, once every answer is here.
        print('\n'.join(cairn.tail_lines() + _for_person(t('show.next', id=bundle['id']), person())))
    with contextlib.suppress(OSError):
        sys.stdout.flush()      # all is said: what follows adds no line and changes no exit code
    cairn.name_earlier(bundle, sys.modules[__name__])
    return 0 if not check[1] else 1


def _handed(state: Path, ref: str | None) -> list[dict]:
    """The pages handed over (those `ref` names by id, name or path), the one handed over last at the end."""
    bundles = [{'token': tok, **b} for tok, b in _registry(state).items()]
    if ref:
        real = os.path.realpath(os.path.expanduser(ref))
        bundles = [b for b in bundles if ref in (b['id'], b['name']) or real in (b['source'], os.path.join(b['source'], b['entry']))]
        if not bundles:
            raise ShowError(f'{ref}: no page handed over under that id, name or path')
    return sorted(bundles, key=lambda b: b.get('updated', 0))


def registrations_of(refs: list[str]) -> list[dict]:
    """The Cairn registration of each handed page named by id, name or path (`questions ask --about`).

    None on a host with nowhere to tell of a question: no setting that can be used, or an inbox. Nothing is guessed: a
    page not handed over, a name several have and a page without a registration are a `ShowError`.
    """
    state = state_dir()
    cairn = cairn_register.Turn(state, dry=True)
    if cairn.store is None or cairn.inbox is not None:
        return []
    out = {}
    for ref in (given.strip().strip('[]') for given in refs):
        pages = _handed(state, ref or '?')
        if len(pages) > 1:
            raise ShowError(f"{ref}: {len(pages)} pages handed over have that name; give the id of one: "
                            + ', '.join(page['id'] for page in pages))
        try:
            record = cairn.standing(pages[0])
        except cairn_register.Deferred:
            record = None
        if record is None:
            raise ShowError(f'{ref}: that page has no registration on Cairn that can be read')
        out[record['registration_id']] = {key: record[key] for key in ('registration_id', 'artifact_id')}
    return list(out.values())


def cmd_status(ref: str | None, as_json: bool) -> int:
    t = _translator()
    route = bool(read_config().get('laptop'))
    state = state_dir()
    cairn = cairn_register.Turn(state, t)
    cairn.sweep()       # what still waits is tried once more first
    if not _registry(state):
        print(json.dumps({'server': None, 'bundles': [], 'for_person': [], **cairn.json()}) if as_json
              else '\n'.join(cairn.head_lines() + [t('show.none')] + cairn.tail_lines()))
        return 0
    with _locked(state):
        server = ensure_server(state)
    bundles = _handed(state, ref)[:-11:-1]
    rows = read_log(state)
    cairn.ask_reached(bundles)      # what reached the laptop, asked of Cairn once for the pages shown
    reports = [describe(b, server['port'], rows, t, cairn=cairn, server_url=True, route=route) for b in bundles]
    person = cairn.head_lines()
    for bundle, report in zip(bundles, reports):     # with several pages, a line that names none says whose it is
        person += cairn.person_lines(bundle, report['link'], listed=True,
                                     named=_called(bundle) if len(reports) > 1 else '')
    if as_json:
        print(json.dumps({'server': server, 'bundles': [_bare(r) for r in reports], 'for_person': person,
                          **cairn.json()}, ensure_ascii=False, indent=1))
        return 0
    lines = [t('show.person.withheld')] + _server_line(server, t, address=True) + cairn.head_lines()
    for report in reports:
        lines += report['text']
    lines += cairn.tail_lines()       # earlier registrations apart, after the pages
    lines += _for_person(t('show.person.head'), person) if reports else [t('show.none')]
    print('\n'.join(lines))
    return 0


# ---- `--earlier`: hand-overs of the past, registered on Cairn afterwards

SENDS = ('send', 'send-unhashed', 'send-changed')
VERDICTS = (*SENDS, 'waiting', 'registered', 'same')        # as the totals list them; then what is not sent, by reason
EARLIER_REASONS = ('source-gone', 'too-large', 'blocked-folder', 'being-handed')     # said shortly here
HANDING_SECONDS = 600                                       # a copy still going on is no older than this
# What earlier pages the laptop missed may add to one hand-over. Hand-overs whose copy arrived took 3.4 s at the
# median and 14.4 s at the 95th of a hundred (110 records, 2026-12-24), so several pages fit each time.
CATCH_UP_SECONDS = 30.0
CATCH_UP_LEAST = 3.0                                        # no copy is started with less than this left
# One page's copy after the command, so that a laptop standing still never keeps the turn for good. A gigabyte
# (MAX_LAPTOP_BYTES) fits at 0.3 MB/s; a page of 100 files and 13 to 16 MB took 7 to 8 s (records of 2026-12).
AFTER_SECONDS = 3600.0
LAPTOP_MARKS = ('send', 'sent', 'failed', 'gone')           # a page the laptop did not get, in `--earlier`


def _changed_since(bundle: dict, root: Path, files: dict[str, int], sent: str) -> bool | None:
    """Whether the source is no longer what was handed over; None when nothing tells (no hash was kept).

    Like is compared with like: the laptop was sent the whole handed set, so
    its hash is compared with that set's now. `sent`, the version Cairn gets,
    covers only what the page reaches: another hash there says nothing, the same
    one says that what goes is what the laptop was sent. Without a hash only
    another number of files or another size tells.
    """
    known = _obj(bundle.get('laptop')).get('version_id')
    if not known:
        return True if (len(files), sum(files.values())) != (bundle.get('files'), bundle.get('bytes')) else None
    copied = {rel: size for rel, size in files.items() if '\\' not in rel}      # as `copy_to_laptop` sends it
    return known != sent and known != content_manifest(root, copied)['version_id']


def _earlier_row(bundle: dict, cairn, was: dict | None = None) -> tuple[dict, object]:
    """What a past hand-over comes to, and the call that registers it (None when nothing goes). Reads only.

    `bundle` gets what a hand-over has today and its record may lack: its place
    among the page's hand-overs, and title, project and what was done, read now
    by the rule of every hand-over (`index_page.about`); what that does not tell
    stays unknown. `was` is the record before this run copied it to the laptop:
    whether the source changed is told by what went then, not by the copy just
    made, while it is still the same hand-over.
    """
    source, entry = bundle['source'], bundle['entry']
    asked, laptop = _obj(bundle.get('asked')), _obj(bundle.get('laptop'))
    bundle['order'] = int(bundle.get('order') or float(bundle.get('updated') or 0) * 1_000_000)
    handed = was if was and was.get('updated') == bundle.get('updated') else bundle
    row = {'id': bundle['id'], 'name': bundle['name'], 'handed_at': _utc(bundle['updated']), 'project': None,
           'temporary': index_page.is_scratch(os.path.join(source, entry)),
           'hashed': bool(_obj(handed.get('laptop')).get('version_id'))}

    def stays(reason: str, **more):
        return {**row, 'verdict': 'not-sent', 'reason': reason, **more}, None

    try:
        bundle['about'] = index_page.about(source, entry, caller=_obj(bundle.get('caller')), summary=asked.get('summary'))
        row['project'] = bundle['about']['project']
        record = cairn.standing(bundle)
        if record and record['state'] == 'accepted':
            return {**row, 'verdict': 'registered'}, None
        if record and record['state'] in ('pending', 'fixing') and cairn.store.queued(record['registration_id']):
            return {**row, 'verdict': 'waiting'}, lambda: cairn.resend(bundle, record)
        if cairn.store and laptop.get('reason') == 'pending' and time.time() - bundle['updated'] < HANDING_SECONDS:
            return stays('being-handed')        # its own command registers it, as new
        if not os.path.isfile(os.path.join(source, entry)):
            return stays('source-gone')
        root, show = Path(source), sys.modules[__name__]
        files = check_bundle(root, entry, from_page=bool(bundle.get('page')))[2]
        seen = cairn.foresee(bundle, root, files, asked, show)
        if seen.get('registered'):
            return {**row, 'verdict': 'registered'}, None
        if seen.get('reason'):
            return stays(seen['reason'])
        changed = _changed_since(handed, root, files, seen['version_id'])
    except ShowError:       # more than MAX_FILES files
        return stays('too-large')
    except cairn_register.Deferred as exc:
        return stays('deferred-' + exc.what)
    except Exception as exc:  # noqa: BLE001 -- one page's trouble never stops the others
        return stays('unreadable-source', error=type(exc).__name__)
    return ({**row, 'verdict': 'send-changed' if changed else 'send-unhashed' if changed is None else 'send'},
            lambda: cairn.hand_over(bundle, root, files, asked, show, sweep=False, earlier=True, source_changed=changed))


def _earlier_now(state: Path, token: str, cairn, was: dict | None = None) -> tuple[dict, dict, object]:
    """One listed page as its records stand at this moment: the record, then as `_earlier_row`.

    Read again for each page right before it goes: sending them all takes
    minutes, another command may hand one of them over meanwhile, and what Cairn
    once holds is not corrected. A page handed over as a file and as its folder
    is two records of one source: the later hand-over stands for both, one going
    on now too.
    """
    bundles = _handed(state, None)
    place = next((i for i, bundle in enumerate(bundles) if bundle['token'] == token), None)
    if place is None:
        raise ShowError(f"{state / 'bundles.json'} cannot be read now; run the same command again")
    row, send = _earlier_row(bundles[place], cairn, was)
    if row['verdict'] in SENDS:
        for later in bundles[:place:-1]:
            if _same_page(later) == _same_page(bundles[place]):
                stands = _earlier_row(later, cairn)[0]
                if stands['verdict'] != 'not-sent' or stands['reason'] == 'being-handed':
                    return bundles[place], {**row, 'verdict': 'same', 'same_as': later['id']}, None
    return bundles[place], row, send


def _verdict_text(verdict: str, reason: str | None, t) -> str:
    if verdict != 'not-sent':
        return t('show.earlier.' + verdict)
    return t('show.earlier.not-sent', reason=t(('show.earlier.why.' if reason in EARLIER_REASONS else 'show.cairn.why.')
                                               + reason))


def _tally(rows: list[dict]) -> dict[tuple, int]:
    """How many of each verdict, in the order they are listed."""
    keys = [(row['verdict'], row.get('reason')) for row in rows]
    listed = [(v, None) for v in VERDICTS] + [('not-sent', r) for r in EARLIER_REASONS]
    return {key: keys.count(key) for key in dict.fromkeys(listed + sorted(k for k in keys if k not in listed)) if key in keys}


def cmd_earlier(ref: str | None, as_json: bool, dry: bool) -> int:
    """Register the pages handed over before Cairn was set up, oldest first and one after another.

    `dry` says what each would come to and sends and writes nothing, on a host
    without the setting too. A page whose last hand-over is registered is not
    sent again whatever became of its source, and one that waits goes as its
    first request, so running it again goes on with what is left. A page the
    laptop did not get is copied there first (`_send_late`), and Cairn is told
    when its registration says the page is not there; the other pages' copies,
    the laptop's list and their records are not touched. While another command
    sends earlier pages, this one waits for it (`_late_turn`). Exit code 1
    when something that should go has not gone yet.
    """
    t, state = _translator(), state_dir()
    cairn = cairn_register.Turn(state, t, dry=dry)
    off = cairn_register.setting_line(cairn.setting, t) or \
        ('' if cairn.on else t('show.earlier.off', path=cairn.setting['path']))
    if off and not dry:
        raise ShowError(off + ' — ' + t('show.earlier.off_hint'))
    if dry:
        return _earlier(ref, as_json, True, state, cairn, off, t)
    with _late_turn(state, lambda: print(t('show.earlier.turn'), file=sys.stderr, flush=True)):
        return _earlier(ref, as_json, False, state, cairn, off, t)


def _earlier(ref: str | None, as_json: bool, dry: bool, state: Path, cairn, off: str, t) -> int:
    """`cmd_earlier` past its setting check, with the turn held unless `dry`."""
    listed = [bundle['token'] for bundle in _handed(state, ref)]
    rows, left, person = [], 0, []

    def say(text: str) -> None:
        if not as_json:
            print(text, flush=True)

    if listed:
        say(t('show.person.withheld'))
        say(t('show.earlier.head_dry' if dry else 'show.earlier.head', count=len(listed)))
        if dry:     # nothing is on Cairn from this run: the person is told that, and the totals
            person += [t('show.earlier.head_dry', count=len(listed))] + ([off] if off else [])
    if off:
        say(off)
    if not listed:
        say(t('show.none'))
    laptop, away = None, False
    try:
        laptop = _laptop_of(read_config(), cairn)
    except ShowError as exc:        # registering does not need this file: said, and the rest goes on
        say(str(exc))
    for token in listed:
        was = next((b for b in _handed(state, None) if b['token'] == token), None)     # as handed, before a copy
        came = _send_late(state, token, laptop, t, send=not dry and not away)[0]      # first: a request then says so
        away = away or came == 'away'
        if came == 'away' or came == 'send' and not dry:
            came = 'failed'
        bundle, row, send = _earlier_now(state, token, cairn, was)
        rows.append(row)
        if came:
            row['laptop'] = came
        waits = came == 'failed'
        if send and not dry:
            if cairn.elsewhere is not None and cairn.elsewhere.stalled:     # as for what waits: the next command goes on
                left += 1
                continue
            send()
            row['result'] = info = cairn.info(bundle) or {}
            if info.get('state') == 'accepted':
                person.append(cairn_register.received_line(info, t, None))
            elif info:
                person.append(f"{_called(bundle)}: {cairn_register.came_of(info, t) or '?'}")
            placed = cairn.inbox is not None and info.get('reason') in ('inbox-waiting', 'inbox-paused')
            waits = waits or info.get('state') != 'accepted' and not placed
        told = cairn.arrive(bundle, sys.modules[__name__])      # it says the laptop lacks what is there now
        if told == 'due' and not came:
            row['laptop'] = 'tell'
        left += waits or told in ('waiting', 'refused')
        say('  ' + _earlier_line(bundle, row, t))
    projects = sorted({row['project'] for row in rows}, key=lambda p: (-sum(r['project'] == p for r in rows), p or ''))

    def total(rows):
        return ' · '.join(f'{_verdict_text(*key, t)} {count}' for key, count in _tally(rows).items())

    ending = []
    if rows:
        ending = [t('show.earlier.total', counts=total(rows))] + ([t('show.earlier.left', count=left)] if left else [])
        person += ending
    if as_json:
        def plain(rows):
            return {reason or verdict: count for (verdict, reason), count in _tally(rows).items()}
        print(json.dumps({'dry_run': dry, 'setting': cairn.setting['state'], 'pages': rows, 'counts': plain(rows), 'left': left,
                          'for_person': person,
                          'projects': [{'project': p, 'counts': plain([r for r in rows if r['project'] == p])}
                                       for p in projects]}, ensure_ascii=False, indent=1))
    elif rows:
        say(ending[0])
        owed = [row for row in rows if row.get('laptop') in LAPTOP_MARKS]
        if owed:
            marks = [row['laptop'] for row in owed]
            say(t('show.earlier.laptop.total', count=len(owed),
                  registered=sum(row['verdict'] in ('registered', 'waiting') for row in owed),
                  counts=' · '.join(f"{t('show.earlier.laptop.count.' + mark)} {marks.count(mark)}"
                                    for mark in LAPTOP_MARKS if mark in marks)))
        for project in projects:
            own = [row for row in rows if row['project'] == project]
            say('  ' + t('show.earlier.project', project=project or t('show.cairn.project.none'), count=len(own),
                         counts=total(own)))
        if left:
            say(ending[-1])
        for text in _for_person(t('show.person.head'), person):
            say(text)
    return 1 if left else 0


def _same_page(bundle: dict) -> tuple:
    """One registration's page and request: the entry page's path and what the person is asked."""
    return posixpath.join(bundle['source'], bundle['entry']), _obj(bundle.get('asked')).get('ask')


def _earlier_line(bundle: dict, row: dict, t) -> str:
    """One page: when and what was handed over, its project, what it comes to and, once sent, what came of it."""
    about = [time.strftime('%Y-%m-%d %H:%M', time.localtime(bundle['updated'])) + f" {row['name']} [{row['id']}]",
             row['project'] or t('show.cairn.project.none')] + ([t('show.earlier.temporary')] if row['temporary'] else [])
    text = _verdict_text(row['verdict'], row.get('reason'), t)
    if row['verdict'] == 'send-changed' and not row['hashed']:
        text += ' · ' + t('show.earlier.unhashed')
    if row.get('same_as'):
        text += f" [{row['same_as']}]"
    if row.get('result'):
        came = cairn_register.came_of(row['result'], t) or '?'
        text += ': ' + ', '.join(filter(None, (row['result'].get('label'), came)))
    if row.get('laptop'):
        text += ' · ' + t('show.earlier.laptop.' + row['laptop'])
    return ' · '.join(about) + ' — ' + text


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        prog='hearting show',
        description='Hand a page, a file, or a folder to the person. Get a fixed preview address, '
                    'a copy on the configured laptop, and whether the person opened it.')
    parser.add_argument('target', nargs='?', metavar='page|file|folder', help='the page, file, or folder to hand over')
    parser.add_argument('--name', help='English folder name on the laptop and in the address')
    parser.add_argument('--status', action='store_true', help='show hand-overs and whether a browser opened them')
    parser.add_argument('--earlier', action='store_true',
                        help='register what was handed over before Cairn was set up (all, or the one named) and '
                             'send the laptop what it did not get; run it again to go on with what is left')
    parser.add_argument('--dry-run', action='store_true',
                        help='with --earlier: preview each outcome without sending or writing')
    parser.add_argument('--json', action='store_true', help='machine-readable output')
    parser.add_argument('--ask', choices=cairn_register.ASKS,
                        help='what the person is asked to do about it (Cairn); left out, it asks nothing of them')
    parser.add_argument('--reason', help='one line on why the person should look. Without it or --ask, Cairn '
                                         'folds the page away')
    parser.add_argument('--kind', choices=cairn_register.KINDS,
                        help='what it is, shown beside its title in Cairn: design (a mockup, a look to choose), '
                             'report (results, status), research (findings, a comparison), drawing (a diagram), '
                             'image, logo, '
                             'screenshot, data (figures, a table); document only when none fits (the default)')
    parser.add_argument('--summary', help='one line on what was done (Cairn). Defaults to the item\'s description '
                                          'or the title of its work.')
    parser.add_argument('--serve', type=int, help=argparse.SUPPRESS)
    parser.add_argument('--send-after', type=int, help=argparse.SUPPRESS)
    parser.add_argument('--state', help=argparse.SUPPRESS)
    try:
        args = parser.parse_args(sys.argv[1:] if argv is None else argv)
        if args.dry_run and not args.earlier:
            parser.error('--dry-run goes with --earlier')
    except SystemExit as exc:
        return int(exc.code or 0)
    if args.serve is not None:
        return serve(args.serve, Path(args.state or state_dir()))
    try:
        if args.send_after is not None:
            return send_after(args.send_after, Path(args.state or state_dir()))
        if args.earlier:
            return cmd_earlier(args.target, args.json, args.dry_run)
        if args.status or not args.target:
            return cmd_status(args.target, args.json)
        reason, summary = (' '.join((text or '').encode('utf-8', 'replace').decode('utf-8').split())
                           for text in (args.reason, args.summary))
        asked = {key: value for key, value in (('ask', args.ask), ('reason', reason), ('kind', args.kind),
                                               ('summary', summary[:index_page.MAX_SUMMARY])) if value}
        return cmd_show(args.target, args.name, args.json, asked)
    except ShowError as exc:
        print('hearting show: ' + str(exc), file=sys.stderr)
        return 2
    except OSError as exc:
        if exc.errno in (errno.EACCES, errno.EPERM):
            print(f'hearting show: {exc}', file=sys.stderr)
            return 2
        raise


if __name__ == '__main__':
    raise SystemExit(main())
