#!/usr/bin/env python3
"""The laptop's one-page list of handed pages: `<laptop dir>/index.html`.

`hearting show` rewrites this page each time it copies a page to the laptop, so
the person keeps one page open and reloads it to find every hand-over. The
page groups deliveries by project, newest first; each row carries the page's
`<title>`, the work it belongs to (campaign and item, from the source path and
the campaign `meta.json`), the folder name, size, whether the laptop holds it,
and a relative link to the copy beside it. Deliveries older than seven days
fold into one closed row; a page made in a temporary folder is listed like any
other, under the project it was handed over from; a source that is gone shows
dimmed. Folders placed on the laptop outside Hearting are
listed by name, time, file count and size only. Nothing on the laptop is moved,
renamed or deleted, and the page needs no network: CSS and script are inline.

This module only reads and renders. `page_delivery.py` reads the laptop folder
(`LISTING`) and writes the page within the copy's own ssh calls.
"""
from __future__ import annotations

import contextlib
import html
import html.parser
import json
import os
import posixpath
import re
import time
import unicodedata
from pathlib import Path
from urllib.parse import quote, unquote

MARK = 'hearting-show-index'          # the page's ownership mark; any other index.html is left alone
ROOT_NAMES = ('.agent_reports', '.claude_reports')
SCRATCH_ROOTS = ('/tmp/', '/var/tmp/', '/dev/shm/')     # a path below these names no project
MAX_SUMMARY = 4000
PAST_SECONDS = 7 * 86400
OTHER = '__other'
ORPHAN = '__orphan'
MARKER_RE = re.compile(r'[0-9a-f]{8}')
# Laptop outcomes recorded by `page_delivery.copy_to_laptop` that the list explains in words.
REASONS = frozenset({'unreachable', 'name-taken', 'timeout', 'copy-failed', 'too-large'})
# Folder names that say how a page was made rather than what it is about.
GENERIC = frozenset({'show', 'show2', 'page', 'page-impl', 'pages', 'preview', 'research', 'artifacts',
                     'designs', 'plans', 'draft', 'evidence', 'html', 'out', 'output'})

# Shell text run on the laptop with `$base` set. First the names: one `@@ent`
# row per visible folder (mtime, marker id or `-`, name), then `@@end`; a
# hand-over's link to its checked version (`.hearting-delivery/...`) counts as
# its folder, any other link is skipped. Then the counts, which may be cut
# short: one `@@size` row (file count, KB, name) per folder without a
# hand-over marker, then `@@sized`. A marked folder is never walked; its size
# is in the record.
LISTING = r'''
( set +e
  case $(uname -s 2>/dev/null) in Darwin|*BSD) mt='stat -f %m';; *) mt='stat -c %Y';; esac
  for d in "$base"/*; do
    [ -d "$d" ] || continue
    if [ -L "$d" ]; then case $(readlink "$d") in .hearting-delivery/*) ;; *) continue;; esac; fi
    n=${d##*/}
    case $n in *'
'*) continue;; esac
    m=$(head -n 1 "$d/.hearting-show" 2>/dev/null) || m=
    t=$($mt "$d" 2>/dev/null) || t=0
    printf '@@ent\t%s\t%s\t%s\n' "${t:-0}" "${m:--}" "$n"
  done
  printf '@@end\n'
  for d in "$base"/*; do
    [ -d "$d" ] && [ ! -L "$d" ] || continue
    n=${d##*/}
    case $n in *'
'*) continue;; esac
    [ -n "$(head -n 1 "$d/.hearting-show" 2>/dev/null)" ] && continue
    c=$(find "$d" -type f 2>/dev/null | wc -l | tr -d ' '); k=$(du -sk "$d" 2>/dev/null | cut -f1)
    printf '@@size\t%s\t%s\t%s\n' "${c:-0}" "${k:-0}" "$n"
  done ) || true
printf '@@sized\n'
'''

STYLE = '''
:root { --ink: #1f2328; --ink2: #59636e; --ink3: #8a939c; --line: #d8dee4; --line2: #eaeef2; --bg: #f6f8fa;
  --accent: #0969da; --accent-bg: #ddf4ff; --ok: #1a7f37; --ok-bg: #dafbe1; --warn: #9a6700; --warn-bg: #fff8c5; }
* { box-sizing: border-box; }
html { -webkit-text-size-adjust: 100%; }
body { margin: 0; background: #fff; color: var(--ink);
  font: 14px/1.5 -apple-system, BlinkMacSystemFont, "Apple SD Gothic Neo", "Noto Sans CJK KR", "Malgun Gothic", sans-serif; }
code { font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-size: 12px; }
.wrap { max-width: 1080px; margin: 0 auto; padding: 20px 24px 40px; }
.idx-head { display: flex; flex-wrap: wrap; align-items: center; gap: 6px 12px; margin-bottom: 10px; }
.idx-head .h { font-size: 18px; font-weight: 700; }
.idx-head .m { color: var(--ink2); font-size: 12px; }
.idx-head input { margin-left: auto; width: 260px; max-width: 100%; font: inherit; font-size: 13px; padding: 4px 8px;
  border: 1px solid var(--line); border-radius: 6px; }
.chips { display: flex; flex-wrap: wrap; gap: 6px; margin-bottom: 8px; }
.chip { font: inherit; font-size: 12px; border: 1px solid var(--line); background: #fff; color: var(--ink);
  border-radius: 12px; padding: 1px 9px; cursor: pointer; }
.chip[aria-pressed="true"] { background: var(--ink); color: #fff; border-color: var(--ink); }
.chip .c, .sec > h3 .c { color: var(--ink3); margin-left: 4px; font-weight: 500; }
.chip[aria-pressed="true"] .c { color: #c9d1d9; }
.note { font-size: 12px; color: var(--ink2); margin: 4px 2px 8px; }
.sec { margin-top: 14px; }
.sec > h3 { font-size: 14px; margin: 0 0 2px; padding-bottom: 4px; border-bottom: 1px solid var(--line);
  display: flex; flex-wrap: wrap; gap: 0 8px; align-items: baseline; }
.sec > h3 .r { margin-left: auto; color: var(--ink3); font-weight: 400; font-size: 12px; }
.row { display: grid; grid-template-columns: 78px minmax(0, 1fr) auto 64px; grid-template-areas: "w m s o";
  gap: 2px 10px; align-items: center; padding: 6px 2px; border-bottom: 1px solid var(--line2); }
.row:last-child { border-bottom: 0; }
.row .when { grid-area: w; font-size: 11px; color: var(--ink2); line-height: 1.3; }
.row .when b { font-size: 13px; color: var(--ink); font-weight: 600; }
.row .main { grid-area: m; min-width: 0; }
.row .st { grid-area: s; }
.row .open { grid-area: o; }
.row .t { font-weight: 600; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
.row .meta { font-size: 12px; color: var(--ink2); white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
.row.gone { opacity: .5; }
.row.other .t { font-weight: 500; }
.work { font: inherit; font-size: 11px; font-weight: 600; color: #0550ae; background: var(--accent-bg);
  border: 1px solid #b6e3ff; border-radius: 4px; padding: 0 5px; margin-right: 6px; cursor: pointer; }
.badge { font-size: 11px; font-weight: 600; border-radius: 10px; padding: 1px 8px; white-space: nowrap; }
.badge.ok { color: var(--ok); background: var(--ok-bg); }
.badge.warn { color: var(--warn); background: var(--warn-bg); border: 1px solid #eac54f; }
.open { font-size: 12px; font-weight: 600; color: var(--accent); text-decoration: none; text-align: right; }
a.open:hover { text-decoration: underline; }
.open.off { color: var(--ink3); }
.fold { width: 14px; height: 11px; vertical-align: -1px; margin-right: 5px; }
details.past { margin-top: 14px; font-size: 12px; color: var(--ink2); }
details.past summary { cursor: pointer; padding: 4px 2px; }
details.past .row { font-size: 14px; color: var(--ink); }
.foot { margin-top: 14px; padding-top: 8px; border-top: 1px dashed var(--line); font-size: 12px; color: var(--ink2);
  display: flex; flex-wrap: wrap; gap: 4px 16px; }
.hide { display: none !important; }
@media (max-width: 560px) {
  .wrap { padding: 14px 12px 32px; }
  .idx-head input { margin-left: 0; width: 100%; }
  .row { grid-template-columns: 52px minmax(0, 1fr) auto; grid-template-areas: "w m o" "w s o"; }
  .row .st { justify-self: start; }
  .row .meta { white-space: normal; }
  .sec > h3 .r { margin-left: 0; flex-basis: 100%; }
}
'''

# Filters stay in this tab across a reload (sessionStorage); nothing reloads by itself.
SCRIPT = r'''
(function () {
  'use strict';
  var root = document.getElementById('list'), KEY = 'hearting-show-index';
  var input = root.querySelector('input[type=search]'), bar = root.querySelector('.workbar');
  var state = { p: '', q: '', w: '' };
  try { var saved = JSON.parse(sessionStorage.getItem(KEY) || '{}');
    ['p', 'q', 'w'].forEach(function (k) { if (typeof saved[k] === 'string') state[k] = saved[k]; }); } catch (e) {}
  function has(sel, attr, value) {
    return Array.prototype.some.call(root.querySelectorAll(sel), function (el) { return el.getAttribute(attr) === value; });
  }
  if (state.p && !has('.chip', 'data-f', state.p)) state.p = '';
  if (state.w && !has('.work', 'data-work', state.w)) state.w = '';
  input.value = state.q;
  function apply() {
    var q = state.q.trim().toLowerCase();
    root.querySelectorAll('.chip').forEach(function (c) {
      c.setAttribute('aria-pressed', c.getAttribute('data-f') === state.p ? 'true' : 'false'); });
    root.querySelectorAll('[data-group]').forEach(function (g) {
      var any = false;
      g.querySelectorAll('.row').forEach(function (r) {
        var ok = (!state.p || r.getAttribute('data-proj') === state.p) &&
          (!q || r.getAttribute('data-text').indexOf(q) >= 0) &&
          (!state.w || r.getAttribute('data-work') === state.w);
        r.classList.toggle('hide', !ok); any = any || ok;
      });
      g.classList.toggle('hide', !any);
    });
    var label = '';
    root.querySelectorAll('.work').forEach(function (w) { if (w.getAttribute('data-work') === state.w) label = w.textContent; });
    bar.classList.toggle('hide', !state.w);
    bar.querySelector('b').textContent = label;
    try { sessionStorage.setItem(KEY, JSON.stringify(state)); } catch (e) {}
  }
  root.addEventListener('click', function (e) {
    var c = e.target.closest('.chip'), w = e.target.closest('.work');
    if (c) { state.p = c.getAttribute('data-f'); apply(); }
    if (w) { e.preventDefault(); state.w = state.w === w.getAttribute('data-work') ? '' : w.getAttribute('data-work'); apply(); }
    if (e.target.closest('.clr')) { e.preventDefault(); state.w = ''; apply(); }
  });
  input.addEventListener('input', function () { state.q = input.value; apply(); });
  apply();
})();
'''

FOLDER = ('<svg class="fold" viewBox="0 0 14 11" aria-hidden="true"><path d="M0 1.5C0 .7.7 0 1.5 0h3.3l1.4 1.5h6.3c.8 '
          '0 1.5.7 1.5 1.5v6.5c0 .8-.7 1.5-1.5 1.5h-11C.7 11 0 10.3 0 9.5z" fill="#54aeff"/></svg>')


# ---------------------------------------------------------------- what a delivery is about

def _head(path: str | os.PathLike) -> str:
    try:
        with open(path, 'rb') as handle:
            return handle.read(200_000).decode('utf-8', 'replace')
    except OSError:
        return ''


MARKDOWN_SUFFIXES = ('.md', '.markdown')


def is_markdown(path: str | os.PathLike) -> bool:
    return str(path).lower().endswith(MARKDOWN_SUFFIXES)


def _markdown_title(text: str) -> str:
    """The `title` of the leading metadata block, else the first `# ` heading outside code blocks; '' without either."""
    lines = text.lstrip('\ufeff').splitlines()
    if lines and lines[0].rstrip() == '---':
        end = next((i for i in range(1, len(lines)) if lines[i].rstrip() in ('---', '...')), 0)
        for line in lines[1:end]:
            match = re.fullmatch(r'title:\s+(.*?)\s*', line)
            if match:
                value = match.group(1)
                quoted = re.fullmatch(r'(["\'])(.*)\1', value)
                value = quoted.group(2) if quoted else value
                if value.strip() and (quoted or value[:1] not in '|>"\''):       # those go on over the next lines
                    return value
        lines = lines[end + 1:] if end else lines
    fence = ''
    for line in lines:
        mark = re.match(r' {0,3}(`{3,}|~{3,})(.*)', line)
        if fence:
            if mark and mark.group(1).startswith(fence) and not mark.group(2).strip():
                fence = ''
        elif mark:
            fence = mark.group(1)
        else:
            match = re.fullmatch(r' {0,3}#[ \t]+(.*?)(?:[ \t]+#+)?[ \t]*', line)
            # A heading is read as it is shown: a link by its words, no code or bold marks.
            title = re.sub(r'`|\*\*|\[([^\]]*)\]\([^)]*\)', lambda m: m.group(1) or '', match.group(1)) if match else ''
            if title.strip():
                return title
    return ''


def page_title(path: str | os.PathLike) -> str | None:
    """The page's `<title>`, or a Markdown file's own title, whitespace folded; None when absent or unreadable."""
    if is_markdown(path):
        title = ' '.join(_markdown_title(_head(path)).split())
        title = '' if '\ufffd' in title else title       # not UTF-8: no title rather than a garbled one
    else:
        match = re.search(r'<title[^>]*>(.*?)</title>', _head(path), re.S | re.I)
        title = html.unescape(' '.join(match.group(1).split())) if match else ''
    return unicodedata.normalize('NFC', title)[:200] or None


class _Description(html.parser.HTMLParser):
    text = None

    def handle_starttag(self, tag, attrs):
        values = dict(attrs)
        if tag == 'meta' and not self.text and (values.get('name') or '').strip().lower() == 'description':
            self.text = values.get('content')


def page_description(path: str | os.PathLike) -> str | None:
    """The page's own `<meta name="description">`, whitespace folded; None when absent or unreadable."""
    found = _Description()
    with contextlib.suppress(Exception):        # markup the parser gives up on: what was read before it stands
        found.feed(_head(path))
    return unicodedata.normalize('NFC', ' '.join((found.text or '').split()))[:MAX_SUMMARY] or None


def campaign_key(folder: str) -> str:
    """`2026-12-13_2026-12-08-x` (registered) and `2026-12-08_x` (made by hand) share the key `2026-12-08-x`."""
    match = re.fullmatch(r'\d{4}-\d{2}-\d{2}_(\d{4}-\d{2}-\d{2}-.+)', folder)
    if match:
        return match.group(1)
    match = re.fullmatch(r'(\d{4}-\d{2}-\d{2})_(.+)', folder)
    return f'{match.group(1)}-{match.group(2)}' if match else folder


def note_read(read: list | None, path) -> None:
    """Add a file's real path to `read`, when the caller keeps one: which files gave a hand-over its words."""
    if read is not None and os.path.exists(path):
        read.append(os.path.realpath(path))


def _read_json(path: Path, read: list | None = None) -> dict:
    note_read(read, path)
    try:
        data = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _text(value) -> str | None:
    return (value.strip()[:200] or None) if isinstance(value, str) else None


def _obj(value) -> dict:
    """A JSON object, or {} for anything else (a `meta.json` field of the wrong type reads as absent)."""
    return value if isinstance(value, dict) else {}


def _campaign_titles(campaigns: Path, folder: str, read: list | None = None) -> tuple[dict, dict]:
    """(this folder's meta, the titled meta of a folder with the same campaign key)."""
    own = _read_json(campaigns / folder / 'meta.json', read)
    if _text(_obj(own.get('campaign')).get('title')):
        return own, own
    key = campaign_key(folder)
    try:
        names = sorted(entry.name for entry in os.scandir(campaigns) if entry.is_dir())
    except OSError:
        return own, {}
    for name in names:
        if name != folder and campaign_key(name) == key:
            other = _read_json(campaigns / name / 'meta.json', read)
            if _text(_obj(other.get('campaign')).get('title')):
                return own, other
    return own, {}


def _git_project(source: str) -> str | None:
    path = Path(source)
    for candidate in [path, *path.parents][:16]:
        if candidate == candidate.parent:
            break
        if (candidate / '.git').exists():
            return candidate.name
    return None


def working_place(folder: str | None = None) -> dict:
    """Where a command was called: the working folder and the project it belongs to (None when it is in none).

    The project is the folder that holds the artifact root, else the git
    repository; a linked worktree belongs to its main one. A temporary root
    (`/tmp`) is never a project.
    """
    try:
        folder = os.path.realpath(folder or os.getcwd())
    except OSError:         # the working folder was removed
        return {'folder': None, 'project': None}
    for path in [Path(folder), *Path(folder).parents]:
        if path == path.parent or f'{path}/' in SCRATCH_ROOTS:
            break
        git = path / '.git'
        if os.path.isfile(git):
            with contextlib.suppress(OSError, ValueError):
                own = path / git.read_text(encoding='utf-8').partition('gitdir:')[2].strip()
                common = Path(os.path.realpath(own / (own / 'commondir').read_text(encoding='utf-8').strip()))
                if common.name == '.git':
                    return {'folder': folder, 'project': str(common.parent)}
        if os.path.exists(git) or any(os.path.isdir(path / name) for name in ROOT_NAMES):
            return {'folder': folder, 'project': str(path)}
    return {'folder': folder, 'project': None}


def confirmed_project(caller: dict | None) -> str | None:
    """The project the very call of `caller` was made in, outside the temporary folders; None when that is not known.

    A project only carried over from an earlier hand-over of the page does not say where this one is from.
    """
    folder = (caller or {}).get('folder')
    project = working_place(folder)['project'] if folder else None
    return project if project and not is_scratch(project + '/') else None


def about(source: str, entry: str, read: list | None = None, *, caller: dict | None = None,
          summary: str | None = None) -> dict:
    """Page title, project, campaign (key, short id, title), cycle, item and what was done, from the path and `meta.json`.

    A field that cannot be inferred stays empty. Recorded at registration from
    now on; older records are inferred the same way when the list is written.
    `read` collects the real path of every metadata file read for it.

    A page in a temporary folder outside every artifact root says nothing of its
    project by its path: `caller` (`working_place`) does. `read` collects the
    caller's folders for any page in a temporary folder. What was done is
    `summary` when given, else the page's own description, else its cycle's title.
    """
    info = {'title': page_title(os.path.join(source, entry)), 'project': None, 'campaign_key': None, 'campaign_id': None,
            'campaign_dir': None, 'campaign_short': None, 'campaign_title': None,
            'cycle_short': None, 'cycle_title': None, 'item': None,
            'summary': summary or page_description(os.path.join(source, entry))}
    temporary, caller = is_scratch(os.path.join(source, entry)), caller or {}
    if temporary:
        for folder in filter(None, (caller.get('folder'), caller.get('project'))):
            note_read(read, folder)
    parts = source.split('/')
    idx = next((i for i in range(len(parts) - 1, 0, -1) if parts[i] in ROOT_NAMES), None)
    if idx is None:
        info['project'] = (os.path.basename(caller.get('project') or '') or None) if temporary else _git_project(source)
        return info
    info['project'] = parts[idx - 1] or None
    if len(parts) <= idx + 2 or parts[idx + 1] != 'campaigns':
        return info
    folder = parts[idx + 2]
    campaigns = Path('/'.join(parts[:idx + 2]))
    own, titled = _campaign_titles(campaigns, folder, read)
    camp = _obj(titled.get('campaign'))
    info.update(campaign_key=campaign_key(folder), campaign_dir=folder, campaign_id=_text(own.get('campaign_id')),
                campaign_short=_text(camp.get('short_id')), campaign_title=_text(camp.get('title')))
    rest = parts[idx + 3:]
    if rest:
        cycle_id = _read_json(campaigns / folder / rest[0] / '.cycle.json', read).get('cycle_id')
        if isinstance(cycle_id, str) and cycle_id:
            cycle = _obj(_obj(own.get('cycles')).get(cycle_id))
            info.update(cycle_short=_text(cycle.get('short_id')), cycle_title=_text(cycle.get('title')))
            info['summary'] = info['summary'] or info['cycle_title']
            fallback = info['cycle_short'] or rest[0]
            rest = rest[1:]
            if rest[:1] == ['artifacts']:
                rest = rest[1:]
            info['item'] = next((p for p in rest if p not in GENERIC), None) or fallback
            return info
    info['item'] = next((p for p in rest if p not in GENERIC), None)
    return info


# ---------------------------------------------------------------- the laptop folder

def parse_listing(text: str) -> tuple[list[dict], bool]:
    """(folders read by `LISTING`, whether every name was read).

    `files` and `bytes` stay None for a folder that was not counted: one with
    a hand-over marker, or one the counting did not reach in time.
    """
    folders: dict[str, dict] = {}
    sizes: dict[str, tuple[int, int]] = {}
    complete = False
    for line in text.split('\n'):      # a folder name may hold U+2028 and the like: only a newline ends a row
        if line == '@@end':
            complete = True
        elif line.startswith('@@ent\t'):
            fields = line.split('\t', 3)
            if len(fields) == 4 and fields[1].isdigit() and fields[3]:
                folders[fields[3]] = {'dir': fields[3], 'mtime': int(fields[1]), 'marked': fields[2] != '-',
                                      'marker': fields[2] if MARKER_RE.fullmatch(fields[2]) else None,
                                      'files': None, 'bytes': None}
        elif line.startswith('@@size\t'):
            fields = line.split('\t', 3)
            if len(fields) == 4 and fields[1].strip().isdigit() and fields[2].strip().isdigit():
                sizes[fields[3]] = (int(fields[1]), int(fields[2]) * 1024)
    for name, (files, count) in sizes.items():
        if name in folders and not folders[name]['marked']:
            folders[name].update(files=files, bytes=count)
    return list(folders.values()), complete


# ---------------------------------------------------------------- the page

def size_text(count: float) -> str:
    for unit in ('B', 'KB', 'MB', 'GB'):
        if count < 1024 or unit == 'GB':
            return f'{int(count)} {unit}' if unit == 'B' else f'{count:.1f} {unit}'
        count /= 1024
    return str(count)


def is_scratch(path: str) -> bool:
    return path.startswith(SCRATCH_ROOTS)


def _esc(value) -> str:
    return html.escape('' if value is None else str(value), quote=True)


def _href(*parts: str) -> str:
    return '/'.join(quote(p, safe='/') for p in parts)


def _when(ts: float, now: float, days: list[str]) -> tuple[str, str]:
    local = time.localtime(ts)
    year = '' if local.tm_year == time.localtime(now).tm_year else f'{local.tm_year}-'
    return (f'{year}{local.tm_mon:02d}-{local.tm_mday:02d} ({days[local.tm_wday]})',
            f'{local.tm_hour:02d}:{local.tm_min:02d}')


def _short_key(key: str | None) -> str:
    return re.sub(r'^\d{4}-\d{2}-\d{2}-', '', key or '')


def _number(value) -> float:
    return value if isinstance(value, (int, float)) and not isinstance(value, bool) else 0


def _about_of(record: dict) -> dict:
    """The recorded `about`, or one inferred now; a failure empties this delivery's fields only."""
    if isinstance(record.get('about'), dict):
        return record['about']
    entry = record.get('entry') if isinstance(record.get('entry'), str) else 'index.html'
    try:
        return about(record['source'], entry, caller=_obj(record.get('caller')))
    except Exception:       # an unreadable page or meta.json never stops the list
        return {}


def deliveries(bundles: dict, folders: list[dict], *, now: float) -> dict:
    """The list's content: rows grouped by project, older rows, other folders."""
    on_laptop = {f['marker']: f for f in folders if f['marker']}
    rows = []
    for record in bundles.values():
        if not isinstance(record, dict) or not isinstance(record.get('source'), str):
            continue
        info = {k: v for k, v in _about_of(record).items() if isinstance(v, str) or v is None}
        folder = on_laptop.get(record.get('id'))
        laptop = _obj(record.get('laptop'))
        rows.append({**info, 'id': str(record.get('id') or ''), 'name': str(record.get('name') or ''),
                     'source': record['source'],
                     'entry': record.get('entry') if isinstance(record.get('entry'), str) else 'index.html',
                     'updated': float(_number(record.get('updated'))),
                     'files': int(_number(record.get('files'))), 'bytes': _number(record.get('bytes')),
                     'documents': [d for d in record.get('documents') or () if isinstance(d, str)],
                     'laptop_dir': folder['dir'] if folder else None,
                     'laptop_state': laptop.get('state'),
                     # a checked earlier copy opens there while this hand-over's copy has not passed
                     'laptop_kept': bool(_obj(record.get('laptop_current'))) and laptop.get('state') != 'arrived',
                     # the laptop said nothing whole opens there: no link, whatever folder is there
                     'laptop_none': 'laptop_current' in record and record.get('laptop_current') is None,
                     # the checked version's own path: it keeps opening that version after newer ones arrive
                     'laptop_open': _obj(record.get('laptop_current')).get('open')
                     if isinstance(_obj(record.get('laptop_current')).get('open'), str) else None,
                     # the link a person was given for that version (its name path when the alias pointed at it)
                     'laptop_current_url': _obj(record.get('laptop_current')).get('url')
                     if isinstance(_obj(record.get('laptop_current')).get('url'), str) else None,
                     'laptop_reason': laptop.get('reason') if isinstance(laptop.get('reason'), str) else None,
                     'gone': not os.path.isdir(record['source'])})
    # One campaign key may live in two folders (made by hand and registered): a title found for one names both.
    titles = {}
    for row in rows:
        if row.get('campaign_key') and row.get('campaign_title'):
            titles.setdefault(row['campaign_key'], (row.get('campaign_short'), row['campaign_title']))
    for row in rows:
        if row.get('campaign_key') and not row.get('campaign_title') and row['campaign_key'] in titles:
            row['campaign_short'], row['campaign_title'] = titles[row['campaign_key']]
    rows.sort(key=lambda r: r['updated'], reverse=True)
    recent = [r for r in rows if now - r['updated'] <= PAST_SECONDS]
    past = [r for r in rows if now - r['updated'] > PAST_SECONDS]
    groups: dict = {}
    for row in recent:
        groups.setdefault(row.get('project') or '', []).append(row)
    known = {r['id'] for r in rows}
    newest = dict(key=lambda f: f['mtime'], reverse=True)
    # A folder with a hand-over marker the record does not hold was made by Hearting (a reset
    # state folder, another computer): listed apart, never as a folder from outside.
    others = sorted((f for f in folders if not f.get('marked', bool(f['marker']))), **newest)
    orphans = sorted((f for f in folders if f.get('marked', bool(f['marker'])) and f['marker'] not in known),
                     **newest)
    return {'groups': list(groups.items()), 'past': past, 'others': others, 'orphans': orphans,
            'shown': len(rows), 'folders': len(folders)}


def chip_pieces(info: dict) -> tuple[str, str]:
    """The blue work chip's two pieces: (`campaign_short` else the shortened key, `item`); '' when unknown."""
    return info.get('campaign_short') or _short_key(info.get('campaign_key')), info.get('item') or ''


def _work(row: dict) -> tuple[str, str]:
    """(filter key, chip label) of the work a delivery belongs to; ('', '') when unknown."""
    if not row.get('campaign_key'):
        return '', ''
    front, item = chip_pieces(row)
    label = front + (' · ' + item if item else '')
    return f"{row['campaign_key']}|{item}", label


def _row(row: dict, t, now: float, days: list[str], base=None) -> str:
    day, clock = _when(row['updated'], now, days)
    key, label = _work(row)
    title = row.get('title') or row['name']
    project = row.get('project') or ''
    folder = None if row.get('laptop_none') else row['laptop_dir']
    if row.get('laptop_none') and row['laptop_dir']:
        badge = '<span class="badge warn">' + _esc(t('show.index.incomplete')) + '</span>'
    elif folder and row.get('laptop_kept'):
        badge = '<span class="badge warn">' + _esc(t('show.index.kept')) + '</span>'
    elif folder and row.get('laptop_state') == 'mismatch':
        badge = '<span class="badge warn">' + _esc(t('show.index.incomplete')) + '</span>'
    elif folder:
        badge = '<span class="badge ok">' + _esc(t('show.index.on_laptop')) + '</span>'
    else:
        badge = '<span class="badge warn">' + _esc(t('show.index.not_on_laptop')) + '</span>'
    meta = [_esc(row['name']), _esc(t('show.index.files', files=row['files'], size=size_text(row['bytes'])))]
    if not folder and row.get('laptop_reason') in REASONS:
        meta.append(_esc(t('show.reason.' + row['laptop_reason'])))
    if row['gone']:
        meta.append(_esc(t('show.index.source_gone')))
    chip = f'<button class="work" data-work="{_esc(key)}">{_esc(label)}</button>' if key else ''
    text = ' '.join(filter(None, [title, row['name'], label, row.get('campaign_title'), project, row.get('item'), *row['documents']])).lower()
    target = None
    shown = row.get('laptop_current_url')
    if shown and folder:
        path = shown[len('file://'):] if shown.startswith('file://') else shown
        rel = None
        if base:
            prefix = quote(str(base).rstrip('/') + '/', safe='/')
            if path.startswith(prefix):
                rel = unquote(path[len(prefix):])
        if rel is None:
            needle = '/' + quote(folder, safe='/') + '/'
            if needle in path:
                rel = folder + '/' + unquote(path.split(needle, 1)[1])
        if rel:
            target = _href(rel)                  # the name path the person was given
    if not target:
        target = _href(row['laptop_open']) if row.get('laptop_open') else _href(folder, row['entry']) if folder else None
    tail = _href(row['entry'])      # a folder of documents: each opens by its name, while this very version is there
    if row['documents'] and target and target.endswith(tail) and row.get('laptop_state') == 'arrived':
        meta[1:1] = [f'<a href="{_esc(target[:-len(tail)] + _href(rel))}">{_esc(rel)}</a>' for rel in row['documents']]
    link = (f'<a class="open" href="{_esc(target)}">{_esc(t("show.index.open"))}</a>' if folder
            else '<span class="open off">—</span>')
    return (f'<div class="row{" gone" if row["gone"] else ""}" data-id="{_esc(row["id"])}" data-proj="{_esc(project)}" '
            f'data-work="{_esc(key)}" data-text="{_esc(text)}">'
            f'<div class="when">{_esc(day)}<br><b>{_esc(clock)}</b></div>'
            f'<div class="main"><div class="t" title="{_esc(title)}">{_esc(title)}</div>'
            f'<div class="meta">{chip}{" · ".join(meta)}</div></div>'
            f'<div class="st">{badge}</div>{link}</div>')


def _other_row(folder: dict, t, now: float, days: list[str], group: str = OTHER) -> str:
    day, clock = _when(folder['mtime'], now, days)
    name = unicodedata.normalize('NFC', folder['dir'])
    if folder.get('files') is not None and folder.get('bytes') is not None:
        meta = t('show.index.files', files=folder['files'], size=size_text(folder['bytes']))
    else:       # a marked folder is not counted; one from outside was not reached in time
        meta = '—' if group == ORPHAN else t('show.index.not_counted')
    return (f'<div class="row other" data-proj="{group}" data-work="" data-text="{_esc(name.lower())}">'
            f'<div class="when">{_esc(day)}<br><b>{_esc(clock)}</b></div>'
            f'<div class="main"><div class="t">{FOLDER}{_esc(name)}</div>'
            f'<div class="meta">{_esc(meta)}</div></div>'
            f'<div class="st"></div><a class="open" href="{_esc(_href(folder["dir"]) + "/")}">'
            f'{_esc(t("show.index.open_folder"))}</a></div>')


def build(bundles: dict, folders: list[dict], *, base: str, now: float, t, lang: str = 'en') -> str:
    """The whole page as text: one file, no outside resource, opened as `file://`."""
    days = t('show.index.weekdays').split(',')
    data = deliveries(bundles, folders, now=now)
    groups, past, others, orphans = data['groups'], data['past'], data['others'], data['orphans']
    folder_name = posixpath.basename(base.rstrip('/')) or base
    day, clock = _when(now, now, days)
    counts: dict = {}
    for row in [r for _, rs in groups for r in rs] + past:
        counts[row.get('project') or ''] = counts.get(row.get('project') or '', 0) + 1
    chip = '<button class="chip" aria-pressed="{p}" data-f="{f}">{label}<span class="c">{n}</span></button>'
    chips = [chip.format(p='true', f='', label=_esc(t('show.index.all')), n=data['shown'] + len(others) + len(orphans))]
    chips += [chip.format(p='false', f=_esc(name), label=_esc(name or t('show.index.no_project')), n=n)
              for name, n in counts.items()]
    if others:
        chips.append(chip.format(p='false', f=OTHER, label=_esc(t('show.index.other_chip')), n=len(others)))
    if orphans:
        chips.append(chip.format(p='false', f=ORPHAN, label=_esc(t('show.index.orphan_chip')), n=len(orphans)))
    out = [f'<!doctype html>\n<html lang="{_esc(lang)}">\n<head>\n<meta charset="utf-8">\n'
           '<meta name="viewport" content="width=device-width, initial-scale=1">\n'
           f'<meta name="generator" content="{MARK}">\n<title>{_esc(t("show.index.title", folder=folder_name))}</title>\n'
           f'<style>{STYLE}</style>\n</head>\n<body>\n<div class="wrap" id="list">\n'
           f'<div class="idx-head"><span class="h">{_esc(folder_name)}</span><span class="m">'
           f'{_esc(t("show.index.summary", shown=data["shown"], others=len(others) + len(orphans), when=f"{day} {clock}"))}</span>'
           f'<input type="search" placeholder="{_esc(t("show.index.search"))}" aria-label="{_esc(t("show.index.search"))}"></div>\n'
           f'<div class="chips">{"".join(chips)}</div>\n'
           f'<div class="workbar note hide">{_esc(t("show.index.work"))} <b></b> · '
           f'<a href="#" class="clr">{_esc(t("show.index.clear"))}</a></div>\n']
    for name, rows in groups:
        head = rows[0]
        work = ' '.join(filter(None, [head.get('campaign_short'), head.get('campaign_title') or _short_key(head.get('campaign_key'))]))
        out.append(f'<section class="sec" data-group data-proj="{_esc(name)}"><h3>{_esc(name or t("show.index.no_project"))}'
                   f'<span class="c">{len(rows)}</span><span class="r">{_esc(work)}</span></h3>'
                   + ''.join(_row(r, t, now, days, base) for r in rows) + '</section>\n')
    if others:
        out.append(f'<section class="sec" data-group data-proj="{OTHER}"><h3>{_esc(t("show.index.others"))}'
                   f'<span class="c">{len(others)}</span><span class="r">{_esc(t("show.index.others_note"))}</span></h3>'
                   + ''.join(_other_row(f, t, now, days) for f in others) + '</section>\n')
    if orphans:
        out.append(f'<section class="sec" data-group data-proj="{ORPHAN}"><h3>{_esc(t("show.index.orphans"))}'
                   f'<span class="c">{len(orphans)}</span><span class="r">{_esc(t("show.index.orphans_note"))}</span></h3>'
                   + ''.join(_other_row(f, t, now, days, ORPHAN) for f in orphans) + '</section>\n')
    if past:
        out.append(f'<details class="past" data-group><summary>{_esc(t("show.index.past", count=len(past)))}</summary>'
                   + ''.join(_row(r, t, now, days, base) for r in past) + '</details>\n')
    out.append(f'<div class="foot"><span>{_esc(t("show.index.folders", count=data["folders"]))}</span></div>\n'
               f'</div>\n<script>{SCRIPT}</script>\n</body>\n</html>\n')
    return ''.join(out)

