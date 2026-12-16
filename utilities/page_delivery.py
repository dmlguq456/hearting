#!/usr/bin/env python3
"""`hearting show`: hand an HTML page or folder to the person, the same way in every harness.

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

The command prints the links and, per environment, what is known: a browser
request recorded by the server (the command's own checks are marked and never
count), files verified on the laptop, or handed over and not yet confirmed.
``hearting show --status`` answers the same later. This is output only: no
step waits on it and nothing refuses work because of it. The server starts
again at the next ``hearting show`` or ``--status``; no boot unit is installed.
Each laptop copy also rewrites the laptop folder's one-page list
(``delivery_index.py``) inside the same ssh calls; a list that cannot be
written is one output line and never fails the hand-over. With
``~/.config/hearting/cairn-register.json`` the hand-over registers the version
on this host's Cairn server instead of copying it to the laptop
(``cairn_register.py``); without that file nothing here changes.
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
import artifact_viewer as viewer  # noqa: E402
import cairn_register  # noqa: E402
import delivery_index as index_page  # noqa: E402

PROTOCOL = 'hearting-show/v1'
PROBE = '__hearting_show__'
FIRST_PORT, LAST_PORT = 5501, 5599   # 5500 is left to the servers people start by hand
CHECK_HEADER = 'X-Hearting-Show-Check'
CHECK_AGENT = 'hearting-show-check/1'
SKIPPED = frozenset(viewer.HIDDEN | {'__pycache__', 'node_modules'})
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
        return lambda key, **kw: key + ''.join(f' {k}={v}' for k, v in kw.items())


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
        self._style = False
        self._module = False

    def handle_starttag(self, tag, attrs):
        values = dict(attrs)
        for name, value in attrs:
            if value is None:
                continue
            if name in ('srcset', 'imagesrcset'):
                for item in value.split(','):
                    if item.strip():
                        self.found.append(('resource', item.strip().split()[0]))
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

    def handle_endtag(self, tag):
        self._style = self._module = False

    def handle_data(self, data):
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
                        raise ShowError(f'{self.root} holds more than {MAX_FILES} files; '
                                        'pass the page itself or the folder that holds just the page')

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
            if problem:
                (errors if what == 'resource' else warnings).append(problem)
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


def _check_ref(rel, ref, files, t):
    """(problem, None) or (None, the file inside the folder it reaches, or None)."""
    if not ref or ref.startswith('#') or '{' in ref or '$' in ref or ref.startswith('//'):
        return None, None
    if ref.startswith('/') or ref.lower().startswith('file:'):
        return t('show.problem.absolute', file=rel, ref=ref), None
    if SCHEME_RE.match(ref):
        return None, None   # http(s), data:, blob:, mailto: ... are not part of the folder
    path = unquote(ref.split('#', 1)[0].split('?', 1)[0])
    if not path:
        return None, None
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
    """(folder, entry page, whether a single page was named)."""
    path = Path(raw).expanduser()
    if not path.exists():
        raise ShowError(f'{raw}: no such file or folder')
    path = Path(os.path.realpath(path))
    if path.is_file():
        return path.parent, path.name, True
    if not path.is_dir():
        raise ShowError(f'{raw}: pass an HTML page or the folder that holds it')
    if (path / 'index.html').is_file():
        return path, 'index.html', False
    pages = sorted(p.name for p in path.iterdir() if p.is_file() and p.suffix.lower() in ('.html', '.htm'))
    if len(pages) == 1:
        return path, pages[0], False
    if not pages:
        raise ShowError(f'{raw}: no HTML page in this folder; pass the page itself')
    raise ShowError(f'{raw}: several pages ({", ".join(pages[:5])}); pass the one to open first')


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
    name = name or record.get('name') or _default_name(root, entry, from_page)
    record.update({'id': _bundle_id(token), 'name': name, 'source': str(root), 'entry': entry, 'page': page,
                   'updated': now, 'files': len(files), 'bytes': sum(files.values())})
    try:    # title, project and work for the laptop list; an unreadable page or meta.json leaves fields empty
        record['about'] = index_page.about(str(root), entry)
    except Exception:
        record.pop('about', None)
    record.pop('only', None)
    # What the person is asked (`--ask`, `--reason`, `--kind`): kept for Cairn, recorded even without it.
    if asked:
        record['asked'] = asked
    else:
        record.pop('asked', None)
    # The last copy was of earlier content: until this hand-over's copy is
    # compared, the laptop has not been confirmed (an interrupted or removed
    # copy must not keep reading "arrived").
    record.pop('laptop', None)
    record.pop('cairn', None)       # likewise: the last registration was of earlier content
    if laptop:
        record['laptop'] = {'state': 'missing', 'reason': 'pending', 't': now}
    if from_page:
        record['only'] = sorted(files)      # the server serves exactly these
    bundles[token] = record
    _save_registry(state, bundles)
    return {'token': token, **record}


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
            pid = _spawn(sock, state)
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
# for a route started from inside a worker).
WORKER_TAGS = ('AGENT_DISPATCH_ATTEMPT_ID', 'AGENT_DISPATCH_PARENT_ATTEMPT_ID', 'AGENT_CLEANUP_OWNER_ATTEMPT_ID',
               'HEARTING_VERIFICATION_SCOPE')


def server_environment(environ=None) -> dict[str, str]:
    environ = os.environ if environ is None else environ
    return {key: value for key, value in environ.items()
            if key not in WORKER_TAGS and not key.startswith('AGENT_DISPATCH_')}


def _spawn(sock: socket.socket, state: Path) -> int:
    log = os.open(state / 'server.log', os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
    try:
        process = subprocess.Popen(
            [sys.executable, str(Path(__file__).resolve()), '--serve', str(sock.fileno()), '--state', str(state)],
            stdin=subprocess.DEVNULL, stdout=log, stderr=log, cwd=str(state), env=server_environment(),
            start_new_session=True, pass_fds=(sock.fileno(),))
    finally:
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


def _remote(laptop: dict, script: str, *, stdin=None, timeout: float = 30) -> subprocess.CompletedProcess:
    return subprocess.run(_ssh(laptop) + ['/bin/sh -c ' + shlex.quote(script)], stdin=stdin,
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


def _producer_manifest(root: Path, below: list[str]) -> dict | None:
    """The cycle's sealed manifest, or the producer's open one while the cycle runs."""
    if len(below) < 5 or below[0] != 'campaigns' or below[3] != 'artifacts':
        return None
    cycle = root / below[0] / below[1] / below[2]
    if (cycle / 'manifest.json').is_file():
        return json.loads((cycle / 'manifest.json').read_text(encoding='utf-8'))
    cycle_id = _obj(json.loads((cycle / '.cycle.json').read_text(encoding='utf-8'))).get('cycle_id')
    if isinstance(cycle_id, str) and re.fullmatch(r'cyc_[0-9a-f]+', cycle_id):
        open_manifest = root / '.runtime' / 'artifact-producer' / 'v1' / 'open-manifests' / f'{cycle_id}.json'
        if open_manifest.is_file():
            return json.loads(open_manifest.read_text(encoding='utf-8'))
    return None


def artifact_ref(source: str, entry: str, entry_sha256: str | None = None) -> dict:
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
        return {'artifact_id': _id_hash('host-path\n' + path), 'kind': 'host-path', 'locator': path}
    root, below, project = found
    locator = '/'.join(below[3:])
    with contextlib.suppress(Exception):     # an unreadable manifest falls back to the path below the root
        manifest = _producer_manifest(root, below)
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
        identity = artifact_identity.read_root_identity(root)
    key = identity.artifact_root_id if identity else 'project:' + project
    return {'artifact_id': _id_hash(key + '\n' + '/'.join(below)), 'kind': 'root-path', 'locator': '/'.join(below)}


def provenance(source: str, entry: str, entry_sha256: str | None, about: dict) -> dict:
    """Optional fields: the original's root, path and hash, a display name, and the work it belongs to.

    `hearting show` sends the files as they are, so the original's hash is
    the entry file's hash in the sent copy; a field that cannot be known is
    left out.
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
            identity = artifact_identity.read_root_identity(root)
            if identity:
                original.update(root_id=identity.artifact_root_id, repository_id=identity.repository_id)
        if len(below) >= 3 and below[0] == 'campaigns':
            with contextlib.suppress(Exception):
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
# in another Unicode form still finds them.
CHECK_AWK = r'''FILENAME == ARGV[1] { l = $0; e = 0; if (substr(l, 1, 1) == "\\") { e = 1; l = substr(l, 2) }
 h = substr(l, 1, 64); r = substr(l, 65); t = substr(r, 1, 2)
 if (t == "  " || t == " *") p = substr(r, 3); else p = substr(r, 2)
 if (e) { gsub(/\\\\/, "\001", p); gsub(/\\n/, "\n", p); gsub(/\001/, "\\", p) }
 if (substr(p, 1, 2) == "./") p = substr(p, 3)
 got[p] = h; next }
{ if (!($3 in got)) print $3 > (out "/l.missing"); else if (got[$3] != $1) print $3 > (out "/l.mismatched"); else ok++ }
END { print ok + 0 }'''
CHECK = ('check() { : > "$ctl/l.missing"; : > "$ctl/l.mismatched"; : > "$ctl/l.extra"; '
         '( cd "$1" && sed "s|^|./|" "$ctl/paths" | tr "\\n" "\\000" | xargs -0 $H 2>/dev/null ) > "$ctl/sums"; '
         "ok=$(awk -F \"$T\" -v out=\"$ctl\" '" + CHECK_AWK + "' \"$ctl/sums\" \"$ctl/manifest.tsv\"); "
         f'have=$(cd "$1" && {FILES} | wc -l | tr -d " "); odd=$(cd "$1" && {ODD} | wc -l | tr -d " "); '
         'present=$((total - $(wc -l < "$ctl/l.missing"))); extra=$((have - present)); [ "$extra" -ge 0 ] || extra=0; '
         'extra=$((extra + odd)); '
         f'{{ (cd "$1" && {FILES}); (cd "$1" && {ODD}); }} | sed "s|^\\./||" | grep -Fxv -f "$ctl/paths" '
         '''| LC_ALL=C grep -v '[[:cntrl:]]' > "$ctl/l.extra"; '''
         'clean=0; [ "$ok" = "$total" ] && [ "$have" = "$total" ] && [ "$odd" = 0 ] && clean=1; }')
# `avail <folder> <list> <entry>`: `true` when every file the version's list names
# is in its folder as a regular file (changed content still opens), `false`
# otherwise. A folder of the earlier format has no list: its entry page decides.
AVAIL = (r'''avail() { if [ ! -d "$1" ] || [ -L "$1" ]; then echo false; return; fi; '''
         r'''if [ -n "$2" ] && [ -f "$2" ]; then '''
         r'''sed -n 's/^   "path": "\(.*\)",$/\1/p' "$2" | sed 's/\\"/"/g; s/\\\\/\\/g' > "$ctl/av"; '''
         r'''[ -s "$ctl/av" ] || { echo false; return; }; '''
         r'''while IFS= read -r p; do if [ ! -f "$1/$p" ] || [ -L "$1/$p" ]; then echo false; return; fi; done < "$ctl/av"; '''
         r'''echo true; elif [ -f "$1/$3" ]; then echo true; else echo false; fi; }''')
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


def _laptop_names(bundle: dict) -> list[str]:
    names = [bundle['name'], bundle['name'] + '-' + bundle['id']]
    return [n for n in names if n.lower() not in RESERVED_NAMES]


def _choose_script(laptop: dict, bundle: dict, version_id: str, listing: bool) -> str:
    """Pick the laptop name (ours or free), report what is already there, and list the folder.

    `<name>` is ours when it is our link into `.hearting-delivery/<id>/`, or a
    folder of the earlier format whose hand-over mark is ours; anything else
    (and `cairn`, which belongs to Cairn) is left alone and `<name>-<id>` is
    tried. Whether the version is already published is reported (`@@scan`)
    before anything slow; only a copy cut off earlier (`incoming/<version>`)
    is hashed, in one run, and `@@inventoried` says that list is whole.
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
            'if [ -f "$store/delivery.json" ]; then printf "@@state\\t%s\\n" "$(tr -d "\\n" < "$store/delivery.json")"; '
            'printf "@@statehash\\t%s\\n" "$($H < "$store/delivery.json" | cut -c1-64)"; fi; '
            'm="$store/manifests/$ver.json"; if [ -f "$m" ]; then '
            'printf "@@manifest\\t%s\\t%s\\t%s\\n" "$(top bundle_sha256 "$m")" "$(top artifact_id "$m")" "$(top created_at "$m")"; fi; '
            'for d in "$store"/v/*; do [ -d "$d" ] && [ ! -L "$d" ] || continue; k=${d##*/}; mm="$store/manifests/$k.json"; '
            'if [ -f "$mm" ]; then printf "@@kept\\t%s\\t%s\\t%s\\t%s\\n" "$k" "$(top bundle_sha256 "$mm")" '
            '"$(top artifact_id "$mm")" "$(top created_at "$mm")"; else printf "@@kept\\t%s\\t\\t\\t\\n" "$k"; fi; done; '
            'v=0; i=0; [ -d "$store/v/$ver" ] && [ ! -L "$store/v/$ver" ] && v=1; '
            '[ -d "$store/incoming/$ver" ] && [ ! -L "$store/incoming/$ver" ] && i=1; '
            'printf "@@scan\\t%s\\t%s\\n" "$v" "$i"; '
            'if [ "$i" = 1 ] && [ "$v" = 0 ]; then '
            "( cd \"$store/incoming/$ver\" && find . -path '*/.*' -prune -o -type f -exec $H {} + ) | sed \"s/^/@@sum$T/\"; "
            f'printf "@@odd\\t%s\\n" "$(cd "$store/incoming/$ver" && {ODD} | wc -l | tr -d " ")"; fi; '
            'printf "@@inventoried\\n"; '
            + (index_page.LISTING if listing else '') + 'exit 0; done; exit 3')


def _receive_script(base_dir: str, name: str, marker: str, version_id: str, bundle_sha256: str, nonce: str, *,
                    mode: str, receiving: tuple[str, bool] | None, templates: dict[str, list[str]],
                    fills: dict[str, str], entry: str, pages: list[str], unreadable: bool, chosen: str) -> str:
    """Receive, check, and publish a version only when every file passes.

    One receive at a time per delivery: everything this script writes on the
    laptop is written while it holds the delivery's lock (`.lock`, the holder's
    process group, shell, since when and start time). A send that finds the
    lock held by a receive still running (any process of its group, read the
    same way in every locale and time zone) writes nothing and ends `busy`
    (exit 6), naming the holder; a lock whose holder is gone is taken over (one
    taker at a time, moved aside and checked again before it is removed), and
    a lock is released only by its own holder. Holding it, a send whose laptop state
    changed since its choosing call read it (another send finished first)
    writes nothing and ends `superseded` (exit 7): its plan is out of date.
    So no two sends ever share a receiving folder, write into a version
    folder, or remove each other's files. The command's size does not grow with the versions on the laptop: what
    does (the versions to read, stray files to drop) comes as control
    members. Nothing is decided before the control members are all there
    (`ready`) and `manifest.tsv` hashes to the bundle hash: a copy cut there
    stops with the state it had (`receiving` for a new version, unchanged
    otherwise). The stream is unpacked only inside the receiving folder.
    `new` receives into `incoming/<version>/` and checks each file's sha256,
    the file count and anything extra; only a copy that passes becomes
    `v/<version>/` (a folder never written again), and only when the end
    member came too: a copy cut after its last file is kept in `incoming/`
    and published by the next attempt without sending anything. A version
    already published (`same`, or found there now) is checked where it is
    when the end member came; files changed or removed there are recorded,
    never written over. `conflict` changes no file and records the conflict.
    Then every version is read for whether all its listed files are there
    (`openable`), and the one to open is picked in `order` (the one sent, the
    one that opened, the newest); a send cut before its end, or whose own
    version does not open, keeps the alias's version when it is whole, and a
    send cut before its end never moves the alias. `verified` and the `<name>` alias follow
    the pick, or `verified` is null when none is whole. A state file replaces `delivery.json` only when written whole;
    an unreadable one is kept beside it. A dropped connection does not stop
    the state from being written.
    """
    q = shlex.quote

    def assemble(prefix: str) -> str:
        keys = templates[prefix]
        parts = [f'cat "$ctl/{prefix}.{i}" && {fills[key]}' for i, key in enumerate(keys)]
        return ('{ ' + ' && '.join(parts + [f'cat "$ctl/{prefix}.{len(keys)}"']) + '; } > "$store/.state-$n" && '
                'sed -f "$ctl/op.sed" "$store/.state-$n" > "$store/.delivery-$n.tmp" && w=1')

    list_path = q(posixpath.join(base_dir, 'index.html'))
    lines = [
        'set -e', f'cd {q(base_dir)}', 'B=$(pwd -P)', 'T=$(printf "\\t")',
        f'store={STORE}/{marker}', f'ver={version_id}', f'n={nonce}', f'name={q(name)}', f'mode={mode}',
        f'entry={q(entry)}', 'ctl="$B/$store/.ctl-$n"', 'stage="$store/incoming/$ver"',
        # a new version unpacks where it is received; anything else only brings control members
        'if [ "$mode" = new ]; then rx="$stage"; else rx="$store/.rx-$n"; fi',
        'got=0',
        """trap 'rm -rf "${ctl:?}" "$B/${store:?}/.delivery-$n.tmp" "$B/${store:?}/.state-$n" "$B/.hearting-link-$n" """
        # released only while it is still this send's own (a lock taken over from it is not its to remove)
        """"$B/${store:?}/.raced-$n" "$B/${store:?}/.rx-$n"; [ "$got" = 1 ] && """
        """[ "$(cat "$B/$store/.lock/owner" 2>/dev/null)" = "$me" ] && rm -rf "$B/${store:?}/.lock"' EXIT""",
        "trap '' HUP PIPE",
        # never follow a link out of the delivery folder; the lock lives in it, so it must be there first
        f'[ ! -L {STORE} ] && [ ! -L "$store" ] || exit 5', 'mkdir -p "$store"', '[ ! -L "$store" ] || exit 5',
        HASHER.rstrip('; '),
        # One receive at a time per delivery. The owner line: this receive's process group (its tar and
        # everything else it started belong to it), its shell, since when, and the group leader's start
        # time, always read in the C locale and UTC so every reader writes the same characters.
        'lock="$store/.lock"',
        'born() { LC_ALL=C TZ=UTC0 ps -o lstart= -p "$1" 2>/dev/null || true; }',
        # (a group that cannot be read is `-`: then the shell itself is the holder)
        'pg=$(ps -o pgid= -p $$ 2>/dev/null | tr -d " " || true); case $pg in ""|*[!0-9]*) pg=-;; esac',
        'lead=$pg; [ "$pg" = - ] && lead=$$',
        'me="$pg $$ $(date -u +%Y-%m-%dT%H:%M:%SZ) $(born "$lead")"',
        # a lock that cannot even be made is a failed copy, not another send
        'take() { if mkdir "$lock" 2>/dev/null; then if printf "%s\\n" "$me" > "$lock/owner"; then got=1; return 0; fi; '
        'rm -rf "${lock:?}"; exit 1; fi; [ -d "$lock" ] || exit 1; return 1; }',
        # held while any process of the owner's group lives (a tar outliving its shell included), unless that
        # group number now belongs to another leader; a lock with no owner line yet is held for a minute
        'held() { ho=$(cat "$1/owner" 2>/dev/null || true); '
        'if [ -z "$ho" ]; then [ -z "$(find "$1" -maxdepth 0 -mmin +1 2>/dev/null)" ]; return; fi; '
        'hg=${ho%% *}; hr=${ho#* }; hp=${hr%% *}; hr=${hr#* }; hr=${hr#* }; '
        'if [ "$hg" = - ]; then case $hp in ""|*[!0-9]*) return 1;; esac; kill -0 "$hp" 2>/dev/null || return 1; hb=$(born "$hp"); '
        'else case $hg in ""|*[!0-9]*) return 1;; esac; kill -0 -"$hg" 2>/dev/null || return 1; hb=$(born "$hg"); fi; '
        '[ -z "$hb" ] || [ "$hb" = "$hr" ]; }',
        'if ! take; then',
        '  if held "$lock"; then :',
        '  elif mkdir "$store/.lock-take" 2>/dev/null; then',
        # judged gone: move it aside first, then make sure the one moved is the one judged; one taken
        # by another send in between goes back untouched
        '    seen=$(cat "$lock/owner" 2>/dev/null || true)',
        '    if ! held "$lock" && mv "$lock" "$store/.lock-gone-$n" 2>/dev/null; then',
        '      if [ "$(cat "$store/.lock-gone-$n/owner" 2>/dev/null || true)" = "$seen" ] && ! held "$store/.lock-gone-$n"; then',
        '        rm -rf "${store:?}/.lock-gone-$n"; take || true',
        '      else mv "$store/.lock-gone-$n" "$lock" 2>/dev/null || true; fi',
        '    fi',
        '    rmdir "$store/.lock-take"',
        # a taker killed outright between its steps
        '  elif [ -n "$(find "$store/.lock-take" -maxdepth 0 -mmin +1 2>/dev/null)" ]; then rmdir "$store/.lock-take" 2>/dev/null || true',
        '  fi',
        '  if [ "$got" != 1 ]; then printf "@@busy\\t%s\\n" "$(cat "$lock/owner" 2>/dev/null || true)"; exit 6; fi',
        'fi',
        # the state this send's plan was made from must still be the state: otherwise another send finished first
        'now=; [ -f "$store/delivery.json" ] && now=$($H < "$store/delivery.json" | cut -c1-64)',
        f'[ "$now" = "{chosen}" ] || exit 7',
        # only a send that goes on makes its folders: one that steps aside leaves nothing behind
        'mkdir -p "$store/incoming" "$store/v" "$store/manifests"',
        '[ ! -L "$store/incoming" ] && [ ! -L "$store/v" ] && [ ! -L "$store/manifests" ] || exit 5',
        # holding the lock, nothing else writes here: whatever scratch is left belongs to an attempt that is gone
        'for f in "$store"/.ctl-* "$store"/.rx-* "$store"/.raced-* "$store"/.state-* "$store"/.delivery-*.tmp; do '
        '[ -e "$f" ] && rm -rf "${f:?}"; done',
        # a lock a taker moved aside and was killed before settling (never one moved a moment ago)
        """find "$store" -maxdepth 1 -name '.lock-gone-*' -mmin +1 -exec rm -rf {} + 2>/dev/null || true""",
        """find . -maxdepth 1 -name '.hearting-link-*' -mmin +120 -exec rm -f {} + 2>/dev/null || true""",
        'mkdir -p "$rx"', '[ ! -L "$rx" ] || exit 5',
    ]
    if unreadable:      # a state this command cannot read is kept, never thrown away
        lines += ['if [ -f "$store/delivery.json" ]; then h=$($H < "$store/delivery.json" | cut -c1-16); '
                  '[ -f "$store/delivery.unreadable-$h.json" ] || cp "$store/delivery.json" "$store/delivery.unreadable-$h.json"; fi']
    if receiving is not None:
        text, splice = receiving
        if splice:      # the versions and conflicts already on the laptop follow the new head as they are
            lines += ['if [ -f "$store/delivery.json" ] && grep -q \'^ "versions": \' "$store/delivery.json"; then '
                      f'{{ printf "%s" {q(text)}; sed -n \'/^ "versions": /,$p\' "$store/delivery.json"; }} '
                      '> "$store/.delivery-$n.tmp" && mv -f "$store/.delivery-$n.tmp" "$store/delivery.json"; fi']
        else:
            lines += [f'printf "%s\\n" {q(text)} > "$store/.delivery-$n.tmp"',
                      'mv -f "$store/.delivery-$n.tmp" "$store/delivery.json"']
    lines += [
        # what a cut copy left: its control folder, and anything that is not a file or folder
        'rm -rf "${rx:?}"/.hearting-ctl-*', 'find "$rx" ! -type d ! -type f -exec rm -f {} +',
        'set +e',
        # unpack only inside the receiving folder, never in the laptop folder or anywhere else
        'cd "$rx" && [ "$(pwd -P)" = "$B/$rx" ] || exit 3',
        'tar -xf -;', 'torn=$?',
        # moved while unpacking (another attempt published it): take our control members out, use nothing
        'if [ "$(pwd -P)" != "$B/$rx" ]; then rm -rf "./.hearting-ctl-${n:?}"; cd "$B"; exit 3; fi',
        'cd "$B"',
        '[ -d "$rx/.hearting-ctl-$n" ] && mv "$rx/.hearting-ctl-$n" "$ctl"',
        # the control members are whole only when the last of them came and the list is the one sent
        'whole=0; [ -f "$ctl/ready" ] && [ "$($H < "$ctl/manifest.tsv" | cut -c1-64)" = ' + bundle_sha256 + ' ] && whole=1',
        '[ "$whole" = 1 ] || { rmdir "$stage" "$store/incoming" 2>/dev/null; exit 3; }',
        '[ -f "$ctl/end" ] || torn=1',                # tar may end quietly at a member boundary: the end member says
        # files a stray left beside a copy cut off earlier (the sender read them; never outside it)
        'if [ "$mode" = new ] && [ -f "$ctl/drop" ]; then while IFS= read -r p; do rm -f "${stage:?}/${p:?}"; done < "$ctl/drop"; fi',
        JSON_LIST, CHECK, AVAIL,
        'cut -f3 "$ctl/manifest.tsv" > "$ctl/paths"; total=$(wc -l < "$ctl/paths" | tr -d " ")',
        """publish=0; changed=0; w=0; ok=0; extra=0; clean=0; kind=; st=failed; reasons='"missing-files"'""",
        ': > "$ctl/l.missing"; : > "$ctl/l.mismatched"; : > "$ctl/l.extra"',
        'if [ "$mode" != conflict ]; then',
        '  [ -f "$store/manifests/$ver.json" ] || mv -f "$ctl/manifest.json" "$store/manifests/$ver.json"',
        # already published (or published meanwhile): check it there; our copy of it is not kept
        '  if [ -d "$store/v/$ver" ] && [ ! -L "$store/v/$ver" ]; then kind=same; rm -rf "${stage:?}"',
        '  elif [ "$mode" = same ]; then kind=gone',
        '  else kind=new; fi',
        '  if [ "$kind" = new ]; then',
        '    check "$stage"',
        # published only with the end member too; otherwise the checked files wait in incoming/ for the next attempt
        f'    if [ "$clean" = 1 ] && [ "$torn" = 0 ] && printf "%s\\n" {marker} > "$stage/.hearting-show" && mv "$stage" "$store/v/$ver"; then',
        # another hand-over published it first and ours moved inside it: take ours back out, check theirs
        '      if [ -f "$store/v/$ver/$ver/.hearting-show" ]; then mv "$store/v/$ver/$ver" "$store/.raced-$n"; kind=same',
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
        # what opens now: every version whose listed files are all there; the one just checked as checked
        ': > "$ctl/op.sed"; pick=none; pk=',
        'while IFS="$T" read -r i key; do',
        '  if [ "$key" = "$ver" ] && [ "$mode" != conflict ] && { [ "$kind" = new ] || [ "$publish" = 1 ] || [ "$changed" = 1 ]; }; then',
        '    op=false; if [ "$publish" = 1 ] || { [ "$changed" = 1 ] && [ ! -s "$ctl/l.missing" ]; }; then op=true; fi',
        '  elif [ "$key" = legacy ]; then op=$(avail "$name" "" "$entry")',
        '  else op=$(avail "$store/v/$key" "$store/manifests/$key.json" "$entry"); fi',
        '''  printf 's/"\\\\\\\\u0000op%s-%s"/%s/\\n' "$i" "$n" "$op" >> "$ctl/op.sed"''',
        '  printf "%s\\n" "$i" > "$ctl/idx.$key"; printf "%s\\n" "$op" > "$ctl/op.$key"',
        '  [ "$pick" = none ] && [ "$op" = true ] && { pick=$i; pk=$key; }',
        'done < "$ctl/order"',
        # a send cut before its end, or whose own version does not open, keeps the version the alias opens when whole
        'if [ "$publish" != 1 ] && { [ "$torn" != 0 ] || [ "$(cat "$ctl/op.$ver" 2>/dev/null)" != true ]; }; then cur=',
        '  if [ -L "$name" ]; then l=$(readlink "$name"); case $l in "$store"/v/*) cur=${l##*/};; esac',
        '  elif [ -d "$name" ]; then cur=legacy; fi',
        '  if [ -n "$cur" ] && [ "$(cat "$ctl/op.$cur" 2>/dev/null)" = true ]; then pick=$(cat "$ctl/idx.$cur"); pk=$cur; fi',
        'fi',
        'printf "@@pick\\t%s\\n" "$pk"',
        # a send cut before its end never moves the alias
        'if [ -n "$pk" ] && [ "$pk" != legacy ] && { [ "$publish" = 1 ] || [ "$torn" = 0 ]; }; then want="$store/v/$pk"',
        '  if [ -L "$name" ]; then',
        '    if [ "$(readlink "$name")" != "$want" ]; then ln -s "$want" ".hearting-link-$n" && '
        '{ mv -Tf ".hearting-link-$n" "$name" 2>/dev/null || mv -hf ".hearting-link-$n" "$name"; }; fi',
        # an earlier-format folder gives way only to the version published now
        '  elif [ -d "$name" ]; then',
        '    if [ "$publish" = 1 ] && [ "$pk" = "$ver" ]; then mv "$name" "$store/v/legacy-$n" && '
        '{ ln -s "$want" "$name" || mv "$store/v/legacy-$n" "$name"; }; fi',
        '  else ln -s "$want" "$name"; fi',
        'fi',
        'if [ "$mode" = conflict ]; then',
        f'  {assemble("cfl")}; echo @@conflict',
        'elif [ "$publish" = 1 ]; then',
        f'  {assemble("ok")}; echo @@placed',
        'elif [ "$changed" = 1 ]; then',
        f'  {assemble("chg")}; echo @@changed',
        'else',
        f'  {assemble("bad")}; echo @@failed',
        'fi',
        '[ "$w" = 1 ] && mv -f "$store/.delivery-$n.tmp" "$store/delivery.json"',
        'rmdir "$stage" "$store/incoming" 2>/dev/null',
    ]
    if pages:     # the list follows the outcome: it never links a copy that is not whole, nor says arrived when it did not
        lines += ['if [ "$publish" = 1 ]; then i="$ctl/index-$pick.html"; '
                  'else i="$ctl/index-${pick}x.html"; [ -f "$i" ] || i="$ctl/index-$pick.html"; fi',
                  '[ -f "$i" ] || i="$ctl/index-none.html"',
                  f'if [ -f "$i" ]; then '
                  f'if [ -L {list_path} ] || {{ [ -e {list_path} ] && ! head -c 4096 {list_path} 2>/dev/null '
                  f'| grep -q {index_page.MARK}; }}; then echo @@index-taken; '
                  f'elif mv -f "$i" {list_path}; then echo @@index-ok; else echo @@index-failed; fi; fi']
    lines.append('[ "$publish" = 1 ] || [ "$changed" = 1 ] || [ "$mode" = conflict ] || [ "$torn" = 0 ] || exit 4')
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


def copy_to_laptop(laptop: dict, bundle: dict, root: Path, files: dict[str, int], index=None) -> dict:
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
    an edited copy): what opens, and where the alias points, is the version
    sent when it is whole, else the one that opened, else the newest whole
    one, or nothing; a send whose version does not open, or cut before its
    end, keeps the alias's version when it is whole. One send at a time per
    delivery: a send that finds another being received there, or whose plan
    another send overtook, writes nothing and says so (`busy`,
    `superseded`). No version is
    removed. When the laptop could not say in time whether the version is
    there, nothing is sent. `delivery.json` beside the versions records the
    attempted and the verified version for other programs on the laptop. A
    name this command did not create (and `cairn`) is left alone and
    `<name>-<id>` is used instead; a file whose name holds a backslash cannot
    be opened here and is left out.

    With `index(folders, laptop_dir, outcome) -> text`, the call that chooses
    the folder also lists the laptop folder, and the copy carries the list for
    both outcomes; the one that matches the check is renamed over
    `<laptop dir>/index.html` (no other ssh call; two hand-overs at once never
    leave a half-written list). An `index.html` this command did not write is
    left alone. The outcome is `result['index']`; it never changes the copy's
    own state.
    """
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
    artifact = artifact_ref(bundle['source'], bundle['entry'], sums.get(bundle['entry']))
    facts = {'version_id': version_id, 'attempt_id': attempt_id, 'bundle_sha256': content['bundle_sha256'],
             'artifact': artifact, **({'left_out': left_out[:10]} if left_out else {})}
    choose = _choose_script(laptop, bundle, version_id, bool(index))
    try:
        if index:   # stopped (None) once the time is up: the folder may be chosen with the listing cut short
            stdout, code = _remote_listing(laptop, choose, timeout=CHOOSE_SECONDS)
        else:
            chosen = _remote(laptop, choose, timeout=CHOOSE_SECONDS)
            stdout, code = chosen.stdout, chosen.returncode
    except subprocess.TimeoutExpired as exc:
        stdout, code = exc.stdout or b'', None
    except OSError:
        return {'state': 'missing', 'reason': 'unreachable', **facts}
    if code == 3:
        return {'state': 'missing', 'reason': 'name-taken', **facts}
    if code == 5:
        return {'state': 'missing', 'reason': 'unsafe', **facts}
    text = stdout.decode('utf-8', 'replace')
    lines = text.split('\n')     # a name may hold U+2028 and the like: only a newline ends a row
    rows = {key: [line.split('\t')[1:] for line in lines if line.startswith(key + '\t')]
            for key in ('@@dir', '@@link', '@@manifest', '@@kept', '@@scan', '@@odd')}
    remote_dir = [r[0] for r in rows['@@dir'] if r][-1:]
    if code not in (0, None) or not remote_dir or not remote_dir[0].startswith('/'):
        return {'state': 'missing', 'reason': 'unreachable', **facts}
    scan = rows['@@scan'][-1] if rows['@@scan'] else None
    if not scan or len(scan) != 2:      # not known whether the version is there: send nothing
        return {'state': 'missing', 'reason': 'slow', **facts}
    published_there, inventoried = scan[0] == '1', '@@inventoried' in lines
    remote_dir = remote_dir[0]
    name, base_dir = posixpath.basename(remote_dir), posixpath.dirname(remote_dir)
    entry = bundle['entry']

    def fixed(vid: str) -> str:        # a version's open path below `<dir>`: it never shows other content
        return f'{STORE}/{marker}/v/{vid}/{entry}'

    def url(rel: str) -> str:
        return 'file://' + quote(posixpath.join(base_dir, rel), safe='/')

    raw_state = [line.partition('\t')[2] for line in lines if line.startswith('@@state\t')]
    earlier, unreadable = {}, False
    if raw_state:
        try:
            earlier = json.loads(raw_state[-1])
        except ValueError:
            earlier = None
        if not isinstance(earlier, dict) or earlier.get('delivery_id') != marker:
            # Kept on the laptop as it is; what it recorded is rebuilt from the versions there.
            earlier, unreadable = {}, True
            found = re.search(r'"last_success_at": "([0-9TZ:-]{20})"', raw_state[-1])
            if found:
                earlier['last_success_at'] = found.group(1)
    versions = {k: v for k, v in _obj(earlier.get('versions')).items() if isinstance(v, dict)}
    for row in rows['@@kept']:          # every published version folder stays in the record
        if len(row) == 4 and re.fullmatch(r'[0-9a-f]{16}|legacy-[0-9a-f]{8}', row[0]) and row[0] not in versions:
            k, sha, art, made = row
            versions[k] = {k2: v2 for k2, v2 in {
                'artifact_id': art or None, 'state': 'verified', 'verified_at': None, 'path': f'v/{k}', 'open': fixed(k),
                'manifest': f'manifests/{k}.json' if sha else None, 'bundle_sha256': sha or None,
                'created_at': made or None, 'legacy': True if k.startswith('legacy-') else None}.items() if v2 is not None}
    # What opens now is what the last state picked (none whole stays none); only a laptop that never
    # recorded a pick is read from the alias. A version recorded as not openable is never it.
    link = (rows['@@link'][-1] or [''])[0] if rows['@@link'] else ''
    if link == 'legacy':
        versions['legacy'] = {**_obj(versions.get('legacy')), 'state': 'verified', 'path': None,
                              'open': f'{name}/{entry}', 'legacy': True}
    on_laptop = {row[0] for row in rows['@@kept'] if row} | ({'legacy'} if link == 'legacy' else set())
    if 'verified' in earlier:
        key = _obj(earlier.get('verified')).get('version_id')
    elif link == 'legacy':
        key = 'legacy'
    elif link.startswith(f'{STORE}/{marker}/v/'):
        key = posixpath.basename(link)
    else:
        key = None
    if key not in on_laptop or _obj(versions.get(key)).get('openable') is False:
        key = None
    verified = None
    if key:
        known = _obj(versions.get(key))
        verified = {'artifact_id': known.get('artifact_id'), 'version_id': key, 'verified_at': known.get('verified_at'),
                    'open': f'{name}/{entry}' if key == 'legacy' else known.get('open') or fixed(key)}
    # A version recorded under this ID before: the same IDs never carry other content.
    recorded = rows['@@manifest'][-1] if rows['@@manifest'] else None
    conflict = bool(recorded and recorded[0] and recorded[0] != content['bundle_sha256'])
    if recorded and not conflict and len(recorded) > 1 and recorded[1]:
        artifact = {**artifact, 'artifact_id': recorded[1]}     # a retry keeps the pair it was first sent as
        facts['artifact'] = artifact
    now = time.time()
    created = (recorded[2] if recorded and len(recorded) > 2 and recorded[2] and not conflict else None) or _utc(now)
    mode = 'conflict' if conflict else 'same' if published_there else 'new'
    # Files a cut copy left, by NFC name; only a whole list says what can be skipped or dropped.
    expected = {unicodedata.normalize('NFC', rel): digest for rel, digest in sums.items()}
    held: dict[str, tuple[str, str]] = {}
    if inventoried:
        for line in lines:
            if line.startswith('@@sum\t'):
                pair = _hashed(line[len('@@sum\t'):])
                if pair:
                    held[unicodedata.normalize('NFC', pair[1])] = (pair[0], pair[1])
    have = {rel for rel, (digest, _) in held.items() if expected.get(rel) == digest}
    drop = [raw for rel, (_, raw) in held.items()     # files a stray left there, never outside it
            if rel not in expected and _printable_name(raw) and all(part not in ('', '.', '..') for part in raw.split('/'))]
    send = [rel for rel in files if unicodedata.normalize('NFC', rel) not in have] if mode == 'new' else []
    pending = sorted(unicodedata.normalize('NFC', rel) for rel in send)
    record = {'artifact_id': artifact['artifact_id'], 'state': 'verified', 'verified_at': _utc(now),
              'path': f'v/{version_id}', 'open': fixed(version_id), 'manifest': f'manifests/{version_id}.json',
              'bundle_sha256': content['bundle_sha256'], 'files': len(expected), 'bytes': content['bytes'],
              'created_at': created, 'checked_at': _utc(now)}
    if mode == 'same':
        record = {**record, **{k: v for k, v in _obj(versions.get(version_id)).items()
                               if k in ('verified_at', 'created_at') and v}}
    record.pop('device_changes', None)
    target = {'artifact_id': artifact['artifact_id'], 'version_id': version_id, 'attempt_id': attempt_id,
              'state': 'receiving', 'files': len(expected), 'received': len(expected) - len(pending),
              'missing': pending[:LIST_CAP], 'mismatched': [], 'extra': [], 'extra_count': 0, 'reasons': [],
              'manifest': f'manifests/{version_id}.json', 'started_at': _utc(now), 'checked_at': None}
    common = {'schema': DELIVERY_SCHEMA, 'delivery_id': marker, 'artifact_id': artifact['artifact_id'], 'name': name,
              'entry': entry, 'last_attempt_at': _utc(now), 'updated_at': _utc(now)}
    succeeded = earlier.get('last_success_at')

    def state(target_now: dict, verified_now, versions_now: dict, success) -> dict:
        return {**common, 'target': target_now, 'verified': verified_now, 'last_success_at': success,
                'versions': versions_now,
                'conflicts': list(earlier['conflicts']) if isinstance(earlier.get('conflicts'), list) else []}

    published = {**versions, version_id: record}
    if verified and verified['version_id'] == 'legacy':     # publishing moves the earlier-format folder; it is kept
        published[f'legacy-{nonce}'] = {'state': 'verified', 'path': f'v/legacy-{nonce}',
                                        'open': fixed(f'legacy-{nonce}'), 'legacy': True}
        published.pop('legacy', None)
    # Which version opens: the one sent (when it is there whole), the one that opened, then the newest.
    order = [] if mode == 'conflict' else [version_id]
    if verified and verified['version_id'] not in order:
        order.append(verified['version_id'])
    order += sorted((k for k in versions if k not in order),
                    key=lambda k: _obj(versions[k]).get('verified_at') or _obj(versions[k]).get('created_at') or '',
                    reverse=True)
    known_all = {**versions, **published}

    def open_of(key: str) -> str:
        return f'{name}/{entry}' if key == 'legacy' else _obj(known_all.get(key)).get('open') or fixed(key)

    def block(key: str) -> dict:
        found = _obj(known_all.get(key))
        return {'artifact_id': found.get('artifact_id'), 'version_id': key, 'verified_at': found.get('verified_at'),
                'open': open_of(key)}

    def tok(key: str) -> str:
        return f'\0{key}-{nonce}'

    op_of = {key: f'op{i}' for i, key in enumerate(order)}      # filled on the laptop from `op.sed`
    fills = {**FILL, 'verified': 'cat "$ctl/vb.$pick"'}

    def opened(vmap: dict) -> dict:
        """Each version with `openable` as the laptop finds it now (legacy-<n> is the earlier-format folder moved)."""
        out = {}
        for key, entry_ in vmap.items():
            which = op_of.get('legacy' if key == f'legacy-{nonce}' else key)
            out[key] = {**entry_, 'openable': tok(which)} if which else entry_
        return out

    def split(value: dict) -> tuple[list[str], list[str]]:
        return _template(_dump(value), nonce, fills)

    arrived = state({**target, 'state': 'verified', 'received': len(expected), 'missing': [],
                     'checked_at': _utc(now)}, tok('verified'), opened(published), _utc(now))
    failed = state({**target, **{k: tok(k) for k in ('state', 'received', 'missing', 'mismatched', 'extra',
                                                     'extra_count', 'reasons')}, 'checked_at': _utc(now)},
                   tok('verified'), opened(versions), succeeded)
    # The version is there but files in it were changed or removed there: recorded, never written over.
    changed = state({**target, 'state': 'verified', 'received': tok('received'), 'missing': [],
                     'checked_at': _utc(now)}, tok('verified'),
                    opened({**versions, version_id: {**record, 'device_changes': {
                        'changed': tok('dc_changed'), 'missing': tok('dc_missing'), 'extra': tok('dc_extra')}}}),
                    succeeded)
    conflicted = state({**target, 'state': 'conflict', 'missing': [], 'reasons': ['conflict'], 'checked_at': _utc(now)},
                       tok('verified'), opened(versions), succeeded)
    conflicted['conflicts'] = (conflicted['conflicts'] + [{
        'artifact_id': artifact['artifact_id'], 'version_id': version_id, 'attempt_id': attempt_id, 'at': _utc(now),
        'recorded_bundle_sha256': recorded[0] if recorded else None,
        'sent_bundle_sha256': content['bundle_sha256']}])[-LIST_CAP:]
    templates, parts = {}, {}
    for prefix, value in (('ok', arrived), ('bad', failed), ('chg', changed), ('cfl', conflicted)):
        pieces, templates[prefix] = split(value)
        parts.update({f'{prefix}.{i}': piece for i, piece in enumerate(pieces)})
    blocks = {f'vb.{i}': json.dumps(block(key), ensure_ascii=False) for i, key in enumerate(order)}
    blocks['vb.none'] = 'null'
    # The receiving state's size must not grow with the versions on the laptop: when the laptop's state is
    # ours, only its head is sent and its versions and conflicts follow as they are.
    receiving = None
    if mode == 'new':
        whole = state(target, verified, versions, succeeded)
        if earlier and not unreadable and isinstance(earlier.get('versions'), dict):
            head = _dump({k: v for k, v in whole.items() if k not in ('versions', 'conflicts')}).rstrip()
            receiving = (head[:-1].rstrip() + ',\n', True)
        elif len(_dump(whole).encode('utf-8')) <= 32 << 10:
            receiving = (_dump(whole).rstrip('\n'), False)
    manifest = {'schema': MANIFEST_SCHEMA, 'artifact_id': artifact['artifact_id'], 'version_id': version_id,
                'bundle_sha256': content['bundle_sha256'], 'bundle_rule': BUNDLE_RULE, 'entry': entry,
                'files': content['files'], 'created_at': created, 'delivery_id': marker, 'artifact': artifact,
                **provenance(bundle['source'], entry, sums.get(entry), _obj(bundle.get('about')))}
    pages, index_state = {}, None
    if index:
        folders, complete = index_page.parse_listing(text)
        if not complete:
            index_state = {'state': 'unwritten', 'reason': 'listing'}
        else:
            others = [f for f in folders if f['dir'] != name]
            mine = {'dir': name, 'mtime': int(now), 'marker': marker, 'marked': True, 'files': None, 'bytes': None}
            try:
                # One list per version the laptop may pick (the first few), and one for none whole.
                for i, key in enumerate(order[:3]):
                    pages[f'index-{i}.html'] = index(others + [mine], base_dir, {
                        'laptop': {'state': 'arrived' if key == version_id and mode != 'conflict' else 'mismatch', 't': now},
                        'laptop_current': {'version_id': key, 'open': open_of(key)}})
                    if key == version_id and mode != 'conflict':     # the version sent opens, but as an edited copy
                        pages[f'index-{i}x.html'] = index(others + [mine], base_dir, {
                            'laptop': {'state': 'mismatch', 't': now},
                            'laptop_current': {'version_id': key, 'open': open_of(key)}})
                # None whole: its folder there (if any) stays listed, as another hand-over's list shows it.
                pages['index-none.html'] = index(folders, base_dir, {
                    'laptop': {'state': 'mismatch', 't': now}, 'laptop_current': None})
            except Exception:       # a list that cannot be made never stops the copy
                pages, index_state = {}, {'state': 'unwritten', 'reason': 'error'}
    control = {'manifest.tsv': ''.join(f"{row['sha256']}\t{row['bytes']}\t{row['path']}\n" for row in content['files']),
               'manifest.json': _dump(manifest), **parts, **blocks, **pages,
               'order': ''.join(f'{i}\t{key}\n' for i, key in enumerate(order)),
               **({'drop': ''.join(f'{raw}\n' for raw in drop)} if drop and mode == 'new' else {}),
               'ready': ''}         # last control member: everything before it arrived whole
    chosen = next((line.partition('\t')[2] for line in lines if line.startswith('@@statehash\t')), '')
    if not re.fullmatch(r'[0-9a-f]{64}', chosen):
        chosen = ''
    receive = _receive_script(base_dir, name, marker, version_id, content['bundle_sha256'], nonce, mode=mode,
                              receiving=receiving, templates=templates, fills=fills, entry=entry, pages=list(pages),
                              unreadable=unreadable, chosen=chosen)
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
    for reader in readers: reader.join(timeout=5)
    checked, found, outcome, pick, holder = None, {'missing': [], 'mismatched': [], 'extra': []}, None, None, None
    for line in output.get('out', b'').decode('utf-8', 'replace').split('\n'):
        if line.startswith('@@busy\t'):      # <group> <shell> <since> <leader start>
            fields = line[len('@@busy\t'):].split(' ', 3)
            if len(fields) >= 3 and fields[0].isdigit():
                holder = {'group': int(fields[0]), 'since': fields[2]}
        elif line.startswith('@@pick\t'):
            pick = line[len('@@pick\t'):] or ''
        elif pages and line.startswith('@@index-'):
            placed = line[len('@@index-'):]
            index_state = ({'state': 'written', 'url': url('index.html')} if placed == 'ok'
                           else {'state': 'unwritten', 'reason': 'taken' if placed == 'taken' else 'failed'})
        elif line.startswith('@@checked\t'):
            checked = [int(v) if v.strip().isdigit() else 0 for v in line.split('\t')[1:4]]
        elif line.split('\t', 1)[0] in ('@@missing', '@@mismatched', '@@extra'):
            found[line.split('\t', 1)[0][2:]].append(line.split('\t', 1)[1])
        elif line in ('@@placed', '@@failed', '@@conflict', '@@changed'):
            outcome = line
    if pick is not None:      # what the laptop found whole and opens now (none: nothing whole)
        kept = {'current': {'version_id': pick, 'url': url(open_of(pick)), 'open': open_of(pick)} if pick else None}
    if process.returncode in (6, 7):     # another send was receiving, or finished first: nothing was written
        return _with_index({'state': 'missing', 'reason': 'busy' if process.returncode == 6 else 'superseded',
                            **facts, **({'holder': holder} if holder and process.returncode == 6 else {})},
                           index_state)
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
        result.update(state='arrived', url=url(fixed(version_id)), **kept)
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
    """`laptop_current`: the last version the laptop was seen to open, kept across hand-overs.

    None when the laptop said nothing whole opens there (kept apart from never
    having said, so the list links nothing). Left as it was when the laptop did
    not decide (not reached, cut short, another send in the way), so a later
    failure never hides the copy that still opens there.
    """
    if 'current' not in result:
        return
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


def describe(bundle: dict, port: int, rows: list[dict], t, *, check=None, index=None, cairn=False,
             cairn_root: str | None = None) -> dict:
    """One bundle's links and states, the same for `show` and `--status` (`index`: `show` only).

    With Cairn set up (`cairn`), Cairn alone brings files to the laptop: no
    laptop line or link is given, and the registration's line is, unless it
    was made for another server root than the one set now (`cairn_root`).
    """
    browser = browser_seen(rows, bundle)
    laptop = None if cairn else bundle.get('laptop')
    if laptop and laptop.get('t', 0) < bundle.get('updated', 0):
        # A copy of earlier content (an older record): this hand-over's copy is unconfirmed.
        laptop = {'state': 'missing', 'reason': 'pending', 't': bundle.get('updated', 0)}
    current = bundle.get('laptop_current') if isinstance(bundle.get('laptop_current'), dict) and not cairn else None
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
        **({'laptop_current': bundle['laptop_current']} if 'laptop_current' in bundle and not cairn else {}),
        **({'cairn': {k: v for k, v in _cairn_info(bundle, cairn_root).items() if k != 'token'} or None}
           if cairn else {}),
        'checks': sum(1 for r in rows if r.get('id') == bundle['id'] and r.get('kind') == 'check'),
        'source_present': os.path.isdir(bundle['source']),
    }
    lines = [t('show.bundle', name=bundle['name'], id=bundle['id'], files=bundle['files'], size=_size(bundle['bytes']))]
    lines.append('  ' + t('show.link.server', url=report['url']))
    if laptop and laptop.get('url'):
        lines.append('  ' + t('show.link.laptop', url=laptop['url']))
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
    if laptop:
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
        else:
            lines.append('  ' + t('show.laptop.missing', reason=t('show.reason.' + laptop.get('reason', 'unreachable'))))
            holder = _obj(laptop.get('holder'))
            if laptop.get('reason') == 'busy' and holder.get('group'):
                lines.append('  ' + t('show.laptop.busy_holder', since=holder.get('since', '?'), group=holder['group']))
        if laptop.get('left_out'):
            names = ', '.join(laptop['left_out'][:5]) + (', …' if len(laptop['left_out']) > 5 else '')
            lines.append('  ' + t('show.laptop.left_out', count=len(laptop['left_out']), names=names))
        # The new copy has not been checked there: only the copy checked before opens.
        if laptop.get('state') != 'arrived' and current and current.get('url'):
            lines.append('  ' + t('show.laptop.kept', url=current['url']))
    if cairn and cairn_register.line(_cairn_info(bundle, cairn_root), t):
        lines.append('  ' + cairn_register.line(_cairn_info(bundle, cairn_root), t))
    lines.append('  ' + t('show.state', state=' · '.join(t('show.state.' + s) for s in report['states'])))
    report['text'] = lines
    return report


_size = index_page.size_text


def _server_line(server: dict, t) -> list[str]:
    lines = [t('show.server', port=server['port'], pid=server.get('pid') or '?')]
    if server.get('moved_from'):
        lines.append(t('show.port_moved', old=server['moved_from'], new=server['port'], config=config_path()))
    elif server.get('revived'):
        lines.append(t('show.server_started'))
    return lines


# ---------------------------------------------------------------- Cairn

def _cairn_info(bundle: dict, root: str | None) -> dict:
    """The page's registration, when it was made for the server root set now (or none is known)."""
    info = _obj(bundle.get('cairn'))
    return info if not root or info.get('root') in (None, root) else {}


def _cairn_root(setting: dict) -> str | None:
    return cairn_register.root_key(setting['server_root']) if setting['state'] == 'valid' else None


def _settle_cairn(state: Path, results: list[dict], own: dict | None = None, handed: float = 0) -> None:
    """Keep each registration's outcome on its page's record; a newer hand-over's is never replaced.

    `own` is this hand-over's (handed over at `handed`): kept unless the page
    was handed over again since. The others are kept only over the same
    registration.
    """
    if not results and own is None:
        return
    with _locked(state):
        bundles = _registry(state)
        for result in results + ([own] if own else []):
            record = bundles.get(result.get('token'))
            if record is None:
                continue
            kept = _obj(record.get('cairn'))
            same = (kept.get('registration_id'), kept.get('root')) == (result.get('registration_id'), result.get('root'))
            if same or (result is own and record.get('updated', 0) <= handed):
                record['cairn'] = {k: v for k, v in result.items() if k != 'token'}
        _save_registry(state, bundles)


def _cairn_hand_over(state: Path, setting: dict, bundle: dict, root: Path, files: dict[str, int],
                     asked: dict, t) -> list[dict]:
    """Register this hand-over's version on Cairn; returns the earlier waiting ones tried after it."""
    try:
        content = content_manifest(root, files)
    except OSError:
        content = None
    entry_sha = {row['path']: row['sha256'] for row in _obj(content).get('files', [])}.get(bundle['entry'])
    about = _obj(bundle.get('about'))
    where = provenance(bundle['source'], bundle['entry'], entry_sha, about)
    origin = {**{k: v for k, v in _obj(where.get('source')).items() if k in ('repository_id', 'root_id')},
              **{k: v for k, v in _obj(where.get('work')).items() if k == 'campaign_id'}}
    own, retried = cairn_register.hand_over(
        cairn_register.Store(state, setting['server_root']), setting, bundle=bundle, content=content, origin=origin,
        asked=asked, t=t,
        artifact_id=artifact_ref(bundle['source'], bundle['entry'], entry_sha)['artifact_id'], about=about)
    bundle['cairn'] = own
    _settle_cairn(state, retried, own, bundle.get('updated', 0))
    return retried


def _cairn_lines(setting: dict, retried: list[dict], t) -> list[str]:
    """The setting error, and earlier registrations this command got received or refused."""
    lines = [cairn_register.setting_line(setting, t)]
    lines += [cairn_register.line(r, t) for r in retried if r.get('state') in ('accepted', 'fix')]
    return [line for line in lines if line]


def retry_cairn_waiting() -> list[dict]:
    """What waits for Cairn, tried once more outside `hearting show` (the entrance refresh worker's turn).

    Only with a usable setting, in this environment's own state folder (the one
    `hearting show` uses with the same HOME and XDG folders), within the same
    time limit; the outcomes are kept on each page's record.
    """
    setting = cairn_register.load()
    if setting['state'] != 'valid':
        return []
    state = state_dir()
    results = cairn_register.sweep(cairn_register.Store(state, setting['server_root']), setting)
    _settle_cairn(state, results)
    return results


# ---------------------------------------------------------------- commands

def cmd_show(target: str, name: str | None, as_json: bool, asked: dict | None = None) -> int:
    t = _translator()
    config = read_config()
    cairn = cairn_register.load()
    cairn_on = cairn['state'] != 'absent'      # set up (even when unusable): no laptop copy over ssh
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
    with _locked(state):
        bundle = register(state, root, entry, name, files, from_page, laptop=bool(config.get('laptop')) and not cairn_on,
                          asked=asked)
        server = ensure_server(state)
    check = self_check(server['port'], bundle, root, files)
    laptop = None if cairn_on else config.get('laptop')
    index = None
    if laptop:
        def page(folders, laptop_dir, outcome):
            # This hand-over's row as it will read once the laptop has checked it.
            bundles = _registry(state)
            if bundle['token'] in bundles:
                bundles[bundle['token']] = {**bundles[bundle['token']], **outcome}
            return index_page.build(bundles, folders, base=laptop_dir, now=time.time(), t=t,
                                    lang=_language())
        try:
            result = copy_to_laptop(laptop, bundle, root, files, index=page)
        except OSError:     # the copy could not even start: one line, and the links above still stand
            result = {'state': 'missing', 'reason': 'launch'}
        index = result.pop('index', None)
        result.setdefault('t', time.time())
        with _locked(state):
            bundles = _registry(state)
            record = bundles.get(bundle['token'])
            if record is not None:
                stored = _obj(record.get('laptop'))
                newer = record.get('updated', 0) > bundle.get('updated', 0)     # handed over again since
                if result.get('reason') in ('busy', 'superseded'):
                    # Stepped aside: recorded (with the version it wanted) only over its own placeholder,
                    # never over an arrival another send recorded meanwhile.
                    if not newer and stored.get('t', 0) <= bundle.get('updated', 0):
                        record['laptop'] = result
                else:
                    _settle_current(record, result)
                    # Ending after the page was handed over again: an arrival is recorded only when that
                    # newer hand-over wanted this same version; otherwise its state stands.
                    if not newer or (stored.get('version_id') and stored.get('version_id') == result.get('version_id')):
                        record['laptop'] = result
                _save_registry(state, bundles)
        _settle_current(bundle, result)
        bundle['laptop'] = result
    else:
        bundle.pop('laptop', None)
    retried = _cairn_hand_over(state, cairn, bundle, root, files, asked or {}, t) if cairn['state'] == 'valid' else []
    report = describe(bundle, server['port'], read_log(state), t, check=check, index=index, cairn=cairn_on,
                      cairn_root=_cairn_root(cairn))
    if as_json:
        print(json.dumps({'server': server, 'bundle': {k: v for k, v in report.items() if k != 'text'},
                          'self_check': {'ok': check[0], 'failed': check[1], 'checked': check[2]},
                          'laptop_index': index, 'warnings': warnings,
                          **({'cairn': cairn_register.report(cairn, retried)} if cairn_on else {})},
                         ensure_ascii=False, indent=1))
    else:
        # This hand-over first; the earlier registrations tried after it, below.
        print('\n'.join(_server_line(server, t) + _cairn_lines(cairn, [], t) + report['text']
                        + _cairn_lines({'state': 'absent'}, retried, t)))
        for line in warnings:
            print('  ' + t('show.warning', text=line))
        print(t('show.next', id=bundle['id']))
    return 0 if not check[1] else 1


def cmd_status(ref: str | None, as_json: bool) -> int:
    t = _translator()
    read_config()
    cairn = cairn_register.load()
    cairn_on = cairn['state'] != 'absent'
    state = state_dir()
    retried = []
    if cairn['state'] == 'valid':       # what still waits is tried once more first
        retried = cairn_register.sweep(cairn_register.Store(state, cairn['server_root']), cairn)
        _settle_cairn(state, retried)
    extra = {'cairn': cairn_register.report(cairn, retried)} if cairn_on else {}
    if not _registry(state):
        print(json.dumps({'server': None, 'bundles': [], **extra}) if as_json
              else '\n'.join(_cairn_lines(cairn, retried, t) + [t('show.none')]))
        return 0
    with _locked(state):
        server = ensure_server(state)
    bundles = [{'token': tok, **b} for tok, b in _registry(state).items()]
    if ref:
        real = os.path.realpath(os.path.expanduser(ref))
        bundles = [b for b in bundles if ref in (b['id'], b['name']) or real in (b['source'], os.path.join(b['source'], b['entry']))]
        if not bundles:
            raise ShowError(f'{ref}: no page handed over under that id, name or path')
    bundles = sorted(bundles, key=lambda b: b.get('updated', 0), reverse=True)[:10]
    rows = read_log(state)
    reports = [describe(b, server['port'], rows, t, cairn=cairn_on, cairn_root=_cairn_root(cairn)) for b in bundles]
    if as_json:
        print(json.dumps({'server': server, 'bundles': [{k: v for k, v in r.items() if k != 'text'} for r in reports],
                          **extra}, ensure_ascii=False, indent=1))
        return 0
    lines = _server_line(server, t) + _cairn_lines(cairn, retried, t)
    for report in reports:
        lines += report['text']
    if not reports:
        lines.append(t('show.none'))
    print('\n'.join(lines))
    return 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        prog='hearting show',
        description='Hand an HTML page or its folder to the person: one fixed loopback address, '
                    'a copy on the configured laptop, and whether the person opened it.')
    parser.add_argument('target', nargs='?', help='the page, or the folder that holds it')
    parser.add_argument('--name', help='English folder name on the laptop and in the address')
    parser.add_argument('--status', action='store_true', help='show handed pages and whether a browser opened them')
    parser.add_argument('--json', action='store_true', help='machine-readable output')
    parser.add_argument('--ask', choices=cairn_register.ASKS,
                        help='what the person is asked about it (Cairn); a new result to look at when left out')
    parser.add_argument('--reason', help='one line on why the person should look (Cairn)')
    parser.add_argument('--kind', choices=cairn_register.KINDS, help='what it is (Cairn); document when left out')
    parser.add_argument('--serve', type=int, help=argparse.SUPPRESS)
    parser.add_argument('--state', help=argparse.SUPPRESS)
    try:
        args = parser.parse_args(sys.argv[1:] if argv is None else argv)
    except SystemExit as exc:
        return int(exc.code or 0)
    if args.serve is not None:
        return serve(args.serve, Path(args.state or state_dir()))
    try:
        if args.status or not args.target:
            return cmd_status(args.target, args.json)
        asked = {key: value for key, value in (('ask', args.ask), ('reason', ' '.join((args.reason or '').split())),
                                               ('kind', args.kind)) if value}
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
