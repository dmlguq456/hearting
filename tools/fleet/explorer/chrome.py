"""Header, navigation rail, feed, key legend and status rows."""
import datetime
import math
from collections.abc import Mapping
from ..config import ui_text
from .grid import CellGrid, cell_width, clip_cells
from .state import MENU_VIEWS, UTILITY_VIEWS
from .tables import ROUTE_WORD, answer_wait_word, answer_waits, repo_label, route_count_label, route_tally
from .style import steward_flag_key
from ..palette import harness_spin

NAV_WIDTH = 32


class _TreeRow:
    def __init__(self, grid, y):
        self.grid, self.y = grid, y

    def __getitem__(self, column):
        row = self.grid._row(self.y)
        if row is None:
            if isinstance(column, slice):
                return [(" ", None, None)] * len(range(*column.indices(self.grid.cols)))
            return (" ", None, None)
        return row[column]

    def __setitem__(self, column, value):
        row = self.grid._row(self.y)
        if row is not None:
            row[column] = value


class _TreeRows:
    def __init__(self, grid):
        self.grid = grid

    def __getitem__(self, y):
        return _TreeRow(self.grid, y)

    def __setitem__(self, y, value):
        row = self.grid._row(y)
        if row is not None:
            row[:] = value


class _TreeViewport:
    """Map logical tree rows into the visible session viewport without dropping identities."""

    def __init__(self, grid, top, bottom, offset, total):
        self.base = grid
        self.top, self.bottom = int(top), int(bottom)
        self.offset, self.total = int(offset), int(total)
        self.rows, self.cols = grid.rows, grid.cols
        self.cells = _TreeRows(self)

    def _screen_y(self, y):
        y = int(y)
        if y < self.top or y >= self.top + self.total:
            return None
        screen_y = y - self.offset
        return screen_y if self.top <= screen_y < self.bottom else None

    def _row(self, y):
        screen_y = self._screen_y(y)
        return self.base.cells[screen_y] if screen_y is not None else None

    def put(self, x, y, *args, **kwargs):
        screen_y = self._screen_y(y)
        return x if screen_y is None else self.base.put(x, screen_y, *args, **kwargs)

    def fill(self, x0, x1, y, *args, **kwargs):
        screen_y = self._screen_y(y)
        if screen_y is not None:
            self.base.fill(x0, x1, screen_y, *args, **kwargs)

    def add_hit(self, y, x0, x1, action):
        screen_y = self._screen_y(y)
        if screen_y is not None:
            self.base.add_hit(screen_y, x0, x1, action)


def _usage_level(percent):
    return "lvl_r_flat" if percent >= 80 else "lvl_y" if percent >= 50 else "lvl_g"


def usage_fragment(item):
    """``claude  5h 12%(↻ 2h) │ 7d 66%(↻ 5d)``: one harness's quota, in the Claude statusline's words.

    A window that is not observed is left out (no ``?``); a third (model or monthly) window
    joins only when it is high. Returns ``(segments, annotation)``; ``segments`` is None when
    the harness has no observed window (its own status text stands instead)."""
    text, annotation = str(item.get("text", "")), ""
    windows = [window for window in item.get("windows", ()) if window]
    if item.get("key") == "hb_claude" and windows:
        text, _, annotation = text.partition(" ")
    shown = []
    for index, window in enumerate(item.get("windows", ())):
        if not window:
            continue
        name, percent, reset = window
        percent = int(percent)
        if index > 1 and percent < 80:
            continue
        label = "7d" if name == "week" else str(name)
        piece = [(label + " ", "dim"), (f"{percent}%", _usage_level(percent))]
        if reset not in (None, "", "·"):
            piece.append((f"(↻ {reset})", "dim"))
        shown.append(piece)
    if not shown:
        return None, annotation
    fragment = [(text, item.get("key", "dim")), ("  ", "dim")]
    for index, piece in enumerate(shown):
        if index:
            fragment.append((" │ ", "dim"))
        fragment.extend(piece)
    return fragment, annotation


def count_word(count, word, plural=None):
    """``1 question`` / ``2 questions``: the reference's ``nof`` for every count word on the screen."""
    return f"{count} {word if count == 1 else (plural or word + 's')}"


def _sync_alert_text(alert):
    """The pinned one-line sync warning: what is wrong, when it began, the last time it was seen."""
    kind, reason = alert.get("kind"), str(alert.get("reason") or "")
    observed = alert.get("observed")
    seen = ui_text("fleet.sync.observed", when=observed) if observed else ui_text("fleet.sync.never_observed")
    if kind == "config":
        return ui_text("fleet.sync.config_invalid")
    if kind == "read_failed":
        return ui_text("fleet.sync.read_failed", seen=seen)
    parts = [ui_text("fleet.sync.job_" + reason, job=alert.get("job", "?"))]
    if alert.get("started"):
        parts.append(ui_text("fleet.sync.started", when=alert["started"]))
    publish = alert.get("publish")
    if publish in ("failed", "pending", "clear_failed"):
        parts.append(ui_text("fleet.sync.publish_" + publish))
    parts.append(seen)
    text = " · ".join(parts)
    others = alert.get("others")
    if isinstance(others, int) and others > 0:
        text += f" (+{others})"
    return "⚠ " + text


def _sync_status_suffix(system):
    """``· sync ok 2 / running 1 / ...`` for the SYSTEM row; empty when no sync setting exists."""
    sync = system.get("sync") if isinstance(system, Mapping) else None
    counts = sync.get("counts") if isinstance(sync, Mapping) else None
    if not isinstance(counts, Mapping):
        return ""
    parts = []
    for name in ("ok", "running", "warn", "unobserved", "paused"):
        if isinstance(counts.get(name), int) and counts.get(name) > 0:
            text = ui_text("fleet.sync.count_" + name, count=counts.get(name))
            if name == "paused":
                # A switched-off job is not a quiet one: say when it was last seen, or that it never was.
                seen = sync.get("paused_observed")
                text += " (" + (ui_text("fleet.sync.observed", when=seen) if seen
                                else ui_text("fleet.sync.never_observed")) + ")"
            parts.append(text)
    if isinstance(sync.get("mismatch"), int) and sync["mismatch"] > 0:
        # Switched off in the setting yet still refreshing its status file: really running.
        parts.append(ui_text("fleet.sync.count_mismatch", count=sync["mismatch"]))
    if isinstance(sync.get("truncated"), int) and sync["truncated"] > 0:
        parts.append(ui_text("fleet.sync.count_truncated", count=sync["truncated"]))
    if sync.get("state") != "success":
        parts.append(ui_text("fleet.sync.count_read_failed"))
    return (" · " + ui_text("fleet.sync.label") + " " + " / ".join(parts)) if parts else ""


def _view_label(view):
    return "RESOURCES" if view == "COMPUTE" else str(view)


def _answer_wait_summary(vm):
    system = vm.system if isinstance(vm.system, Mapping) else {}
    summary = system.get("answer_waits")
    if isinstance(summary, Mapping):
        return summary
    # Scrubbed viewer fixtures predate the live safe-cache summary.
    return {"state": "complete", "total": len(vm.questions or ()), "older": 0}


def answer_wait_count(vm):
    """The one current question count every surface shows, or None while it is not observed."""
    waits = _answer_wait_summary(vm)
    total = waits.get("total") if waits.get("state") == "complete" else None
    return total if isinstance(total, int) and not isinstance(total, bool) else None


def older_waits_text(waits):
    """`` · older waits 6 (no session to take it 1)``: folded waits stay counted, never dropped."""
    if waits.get("state") != "complete":
        return ""
    older, ownerless = waits.get("older"), waits.get("ownerless")
    if not isinstance(older, int) or isinstance(older, bool) or older <= 0:
        return ""
    note = (f" (no session to take it {ownerless})"
            if isinstance(ownerless, int) and not isinstance(ownerless, bool) and ownerless > 0 else "")
    return f" · older waits {older}{note}"


def _peer_observation_summary(vm):
    system = vm.system if isinstance(vm.system, Mapping) else {}
    summary = system.get("peer_observation")
    if isinstance(summary, Mapping):
        return summary
    return {"state": "success", "last_good": False}


def _clip(text, width):
    from .output import clip
    return clip(str(text), max(0, int(width)))


def _compact_census_parts(parts):
    """Normalize only fragment separators and dedicated padding fragments."""
    compacted = []
    for text, key in parts:
        text = str(text)
        if not text.strip(" "):
            continue
        text = text.lstrip(" ")
        separator = " " if compacted and not text.startswith("●") else ""
        compacted.append((separator + text, key))
    return compacted


def _host_parts(hosts, *, compact=False):
    if not hosts:
        return []
    selected = hosts[:1] if compact else hosts
    parts = [] if compact else [("hosts ", "label")]
    for host in selected:
        if isinstance(host, Mapping):
            mark, name = host.get("mark", "◇"), host.get("name") or "·"
        else:
            mark, name = (tuple(host) + ("◇", "·"))[:2]
        parts += [(f"{mark} ", "dim" if mark == "◇" else "work"),
                  (str(name), "soft" if mark == "◇" else "work")]
        if not compact:
            parts.append(("  ", "branch_s"))
    if compact and len(hosts) > 1:
        parts.append((f" +{len(hosts) - 1}", "dim"))
    elif not compact:
        parts[-1] = (f" {len(hosts)}/{len(hosts)}", "dim")
    return parts


def _parts_width(parts):
    return sum(cell_width(text) for text, _key in parts)


def _clock_freshness(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        if not math.isfinite(float(value)):
            return None
        return datetime.datetime.fromtimestamp(value).strftime("%H:%M")
    except (OverflowError, OSError, TypeError, ValueError):
        return None


_SPINNER_GLYPHS = frozenset("⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏⠯⠷⠻")
_CENSUS_STATUS_KEYS = {
    "spin": "spin", "g_spin": "spin",
    "idle": "idle", "g_work_off": "idle",
    "blocked": "blocked", "g_blocked": "blocked",
}
_CENSUS_LABELS = frozenset({"working", "idle", "answer needed", "답 필요"})


def connected_sessions(vm):
    """The live sessions at either end of a PEERS link: what the PEERS tab's count counts."""
    edges = vm.peer_edges if isinstance(vm.peer_edges, Mapping) else {}
    live = {str(item.get("tag")) for item in vm.sessions or ()}
    return {str(end[0]) for link in tuple(edges.get("links", ())) for end in tuple(link)[:2]
            if isinstance(end, (list, tuple)) and end and str(end[0]) in live}


def _compact_status_parts(parts):
    """Keep each existing colored state glyph and its observed count; shed only its repeated word."""
    compacted, count_indexes, extra_indexes = [], [], []
    found_status = False
    for text, key in parts:
        text = str(text)
        token = text.strip(" ")
        if not token or token.lower() in _CENSUS_LABELS:
            continue
        if token == "hearting" and key == "hearting":
            # The canonical validated identity is appended below; do not trust a duplicate census label.
            continue
        status = _CENSUS_STATUS_KEYS.get(key)
        marker = token[:1]
        if ((status == "spin" and marker in _SPINNER_GLYPHS) or
                (status == "idle" and marker == "●") or (status == "blocked" and marker == "◑")):
            found_status = True
            if compacted:
                compacted.append((" ", None))
            compacted.append((marker, key))
            value = token[1:].strip(" ")
            if value:
                count_indexes.append(len(compacted))
                compacted.append((" " + value, key))
            continue
        if compacted:
            compacted.append((" ", None))
        extra_indexes.append(len(compacted))
        compacted.append((token, key))
    if not found_status:
        compacted = _compact_census_parts(parts)
        count_indexes, extra_indexes = [], list(range(len(compacted)))
    return compacted, count_indexes, extra_indexes


def _clip_part(parts, index, width):
    if index is None or not 0 <= index < len(parts):
        return
    text, key = parts[index]
    parts[index] = (_clip(text, max(0, width)), key)


def _minimum_compact_width(parts, version_index, count_indexes, extra_indexes,
                           method_index, freshness_index):
    minimum = list(parts)
    _clip_part(minimum, version_index, 2)       # keep the version separator and a visible ellipsis
    for index in (*count_indexes, *extra_indexes):
        _clip_part(minimum, index, 1)           # keep each observed marker and mark a clipped value
    _clip_part(minimum, method_index, 1)
    if freshness_index is not None and 0 <= freshness_index < len(minimum):
        text, key = minimum[freshness_index]
        raw = str(text).lstrip(" ")
        if len(raw) >= 5 and raw[2] == ":" and raw[:2].isdigit() and raw[3:5].isdigit():
            minimum[freshness_index] = (" " + raw[:5], key)
        else:
            minimum[freshness_index] = (_clip(text, 1), key)
    return _parts_width(minimum)


def _clip_freshness(text, width):
    raw = str(text).lstrip(" ")
    if len(raw) < 5 or raw[2] != ":" or not raw[:2].isdigit() or not raw[3:5].isdigit():
        return _clip(text, width)
    clock = raw[:5]
    tail = raw[5:].lstrip(" ")
    if not tail:
        return _clip(" " + clock, width)
    if width >= 8:
        room = width - 7
        suffix = _clip(tail, room)
        return " " + clock + " " + suffix
    if width >= 6:
        return clock + "…"
    return _clip(clock, width)


def _join_compact_groups(groups):
    parts, starts = [], []
    for group in groups:
        if not group:
            starts.append(None)
            continue
        if parts and not str(group[0][0]).startswith(" "):
            parts.append((" ", None))
        starts.append(len(parts))
        parts.extend(group)
    return parts, starts


def _fit_compact_host(hosts, width):
    """Bound only the header token; the original host record remains in the VM/Compute data."""
    parts = _host_parts(hosts, compact=True)
    if _parts_width(parts) <= width:
        return parts
    if not parts or width <= 0:
        return []
    if len(parts) < 2:
        return [(_clip("".join(text for text, _key in parts), width), parts[0][1])]
    prefix, name = parts[0], parts[1]
    suffix = parts[2] if len(parts) > 2 else None
    prefix_width = cell_width(prefix[0])
    if width < prefix_width + 1:
        return [(_clip("".join(text for text, _key in parts), width), prefix[1])]
    suffix_width = cell_width(suffix[0]) if suffix else 0
    name_width = max(0, width - prefix_width - suffix_width)
    fitted_name = (_clip(name[0], name_width), name[1]) if name_width else ("", name[1])
    fitted = [prefix, fitted_name]
    if suffix:
        fitted.append(suffix)
    while _parts_width(fitted) > width and suffix:
        suffix_width = max(0, width - prefix_width - cell_width(fitted_name[0]))
        fitted[2] = (_clip(suffix[0], suffix_width), suffix[1])
        suffix = None
    if _parts_width(fitted) > width:
        fitted = [( _clip("".join(text for text, _key in fitted), width), prefix[1])]
    return fitted


def draw_chrome(grid: CellGrid, vm, state, beat=1):
    width, height = grid.cols, grid.rows
    if width <= 0:
        return
    hosts = tuple(vm.hosts or ())
    census_parts = []
    census = vm.census or {}
    if isinstance(census, Mapping) and census:
        census_parts = list(census.get("parts", ()))
    if not census_parts:
        sessions = tuple(vm.sessions or ())
        working = sum(1 for item in sessions if item.get("state") == "working")
        blocked = sum(1 for item in sessions if item.get("state") == "blocked")
        idle = sum(1 for item in sessions if item.get("state") == "idle")
        census_parts = [(f"⠏ {working}", "spin"), (" working", "dim"),
                        (f"  ● {idle}", "idle"), (" idle", "dim"),
                        (f"  ◑ {blocked}", "blocked"), (" " + ui_text("fleet.session_panel.answer"), "dim"),
                        ("   ", "branch_s")]
    # 11-27 (the eight marks): the answer wait's count reads ``◑`` at every width, an older census's ``●`` as well.
    census_parts = [(str(text).replace("●", "◑", 1), key) if key in ("blocked", "g_blocked") else (text, key)
                    for text, key in census_parts]
    system = vm.system or {}
    fallback_install = system.get("install", {}) if isinstance(system, Mapping) else {}
    if not isinstance(fallback_install, Mapping):
        fallback_install = {}
    install = vm.hearting if isinstance(getattr(vm, "hearting", None), Mapping) else fallback_install
    version = str(install.get("version") or fallback_install.get("version") or "unknown")
    method = str(install.get("install_method") or "unmanaged")
    freshness = (system.get("usage_api", {}).get("freshness")
                 if isinstance(system, Mapping) and isinstance(system.get("usage_api"), Mapping) else None)
    if not freshness:
        freshness = _clock_freshness(getattr(vm, "clock", None))
    identity_parts = [("hearting", "hearting"), (" " + version, "ver"),
                      (" · ", "dim"), (method, "version_method")]
    freshness_parts = [("  " + str(freshness), "dim")] if freshness else []
    full_census_parts = list(census_parts) + identity_parts + freshness_parts
    full_width = _parts_width(full_census_parts)
    full_hosts = _host_parts(hosts)
    right_edge = width - 1 if width > 1 else width
    host_start = 1 if hosts else 0
    host_end = host_start + _parts_width(full_hosts)
    full_start = max(host_end + 1, right_edge - full_width) if hosts else max(0, right_edge - full_width)
    full_fits = (full_width <= right_edge and full_start + full_width <= right_edge and
                 (not hosts or host_end + 1 <= full_start))
    if full_fits:
        x = host_start
        for text, key in full_hosts:
            x = grid.put(x, 0, text, key, limit=full_start - 1 if hosts else right_edge)
        x = full_start
        for text, key in full_census_parts:
            x = grid.put(x, 0, text, key, limit=right_edge)
    else:
        compact_status, count_indexes, extra_indexes = _compact_status_parts(census_parts)
        identity = list(identity_parts)
        right_parts, starts = _join_compact_groups((compact_status, identity, freshness_parts))
        status_start, identity_start, freshness_start = starts
        version_index = identity_start + 1 if identity_start is not None else None
        method_index = identity_start + 3 if identity_start is not None else None
        count_indexes = [status_start + index for index in count_indexes] if status_start is not None else []
        extra_indexes = [status_start + index for index in extra_indexes] if status_start is not None else []

        compact_host = _host_parts(hosts, compact=True)
        host_width = _parts_width(compact_host)
        right_width = _parts_width(right_parts)
        if compact_host and right_width <= width and host_width + right_width + 1 > width:
            compact_host = _fit_compact_host(hosts, max(0, width - right_width - 1))
            host_width = _parts_width(compact_host)
        if (compact_host and right_width > width and
                host_width + 1 + _minimum_compact_width(
                    right_parts, version_index, count_indexes, extra_indexes, method_index, freshness_start) > width):
            compact_host = _fit_compact_host(hosts, 2)
            host_width = _parts_width(compact_host)
        group_budget = max(0, width - host_width - (1 if compact_host else 0))

        overflow = _parts_width(right_parts) - group_budget
        if overflow > 0:
            current = cell_width(right_parts[version_index][0]) if version_index is not None else 0
            _clip_part(right_parts, version_index, max(2, current - overflow))
        for index in count_indexes:
            overflow = _parts_width(right_parts) - group_budget
            if overflow <= 0:
                break
            current = cell_width(right_parts[index][0])
            _clip_part(right_parts, index, max(1, current - overflow))
        for index in extra_indexes:
            overflow = _parts_width(right_parts) - group_budget
            if overflow <= 0:
                break
            current = cell_width(right_parts[index][0])
            _clip_part(right_parts, index, max(1, current - overflow))
        if _parts_width(right_parts) > group_budget and method_index is not None:
            overflow = _parts_width(right_parts) - group_budget
            current = cell_width(right_parts[method_index][0])
            _clip_part(right_parts, method_index, max(1, current - overflow))
        if _parts_width(right_parts) > group_budget and freshness_start is not None:
            clock_index = freshness_start
            overflow = _parts_width(right_parts) - group_budget
            current = cell_width(right_parts[clock_index][0])
            fitted = _clip_freshness(right_parts[clock_index][0], max(1, current - overflow))
            right_parts[clock_index] = (fitted, right_parts[clock_index][1])
        if _parts_width(right_parts) > group_budget:
            right_parts = [(_clip("".join(text for text, _key in right_parts), group_budget), "dim")]

        right_width = _parts_width(right_parts)
        host_budget = max(0, width - right_width - (1 if compact_host else 0))
        if _parts_width(compact_host) > host_budget:
            compact_host = _fit_compact_host(hosts, host_budget)
        group_start = width - right_width
        x = 0
        for text, key in compact_host:
            x = grid.put(x, 0, text, key, limit=max(0, group_start - 1))
        x = group_start
        for text, key in right_parts:
            x = grid.put(x, 0, text, key, limit=width)
    usage = tuple(vm.usage or ())
    if not state.usage_open:
        more_x = width - 9
        grid.put(more_x, 1, "u", "hearting", limit=width - 1)
        grid.put(more_x + 1, 1, " more ›", "dim", limit=width - 1)
        x = 1
        limit = width - 12
        annotations = []
        later = sum(cell_width(item["notes"][-1]) + 3 for item in usage if item.get("notes"))  # a refused login's room
        for item in usage:
            fragment, annotation = usage_fragment(item)
            notes = item.get("notes")
            own = cell_width(notes[-1]) + 3 if notes else 0
            later -= own
            room = limit - later
            if fragment is None and not notes:
                if item.get("key") == "hb_claude" or item.get("harness") == "claude" or annotation:
                    status = _clip(str(item.get("text", "")), room - x)
                    x = grid.put(x, 1, status, item.get("key", "dim"), limit=limit) + 3
                continue
            if fragment is not None and x + sum(cell_width(text) for text, _key in fragment) + own <= room:
                for text, key in fragment:
                    x = grid.put(x, 1, text, key, limit=limit)
                x += 3
                if annotation:
                    annotations.append(annotation)
            if notes:
                note = next((text for text in notes if x + cell_width(text) <= room), notes[-1])
                x = grid.put(x, 1, _clip(note, room - x), "dim" if fragment else item["key"], limit=limit) + 3
        if annotations:
            grid.put(x, 1, _clip(" · ".join(annotations), limit - x), "dim", limit=limit)
    else:
        for index, item in enumerate(usage[:3]):
            y = 1 + index
            usage_limit = width - 9 if y == 1 else width - 1
            windows = list(item.get("windows", ()))
            text, annotation = str(item.get("text", "")), ""
            if item.get("key") == "hb_claude" and any(windows):
                text, _, annotation = text.partition(" ")
            grid.put(1, y, text, item.get("key", "dim"), limit=usage_limit)
            credit = item.get("credits") if item.get("text") == "codex" else None
            if credit:
                if windows and windows[0]:
                    name, percent, _reset = windows[0]
                    credit = f"{name} {int(percent)}% " + credit
                    windows[0] = None
                grid.put(14, y, credit, "dim", limit=min(54, usage_limit))

            def window_end(slot, window):
                return 14 + slot * 40 + 5 + 1 + 1 + 12 + 5 + 1 + (
                    2 + len(str(window[2])) + 1 if window[2] else 0)
            for win_index, window in enumerate(windows):
                if not window:
                    continue
                name, percent, reset = window
                x = 14 + win_index * 40
                if window_end(win_index, window) > usage_limit:
                    # No room for this window's gauge: its value and reset in the header's own
                    # words (``7d 41%(↻ 4d 0h)``) at the same place, so nothing is cut at the edge.
                    x = grid.put(x, y, ("7d" if name == "week" else str(name)) + " ", "dim", limit=usage_limit)
                    x = grid.put(x, y, f"{int(percent)}%", _usage_level(int(percent)), limit=usage_limit)
                    if reset not in (None, "", "·"):
                        grid.put(x, y, f"(↻ {reset})", "dim", limit=usage_limit)
                    continue
                x = grid.put(x, y, str(name).rjust(5), "label", limit=usage_limit)
                x = grid.put(x + 1, y, "[", "dim", limit=usage_limit)
                # The shell panel's gauge (``session_line.gauge_parts``) at twelve cells.
                from ..session_line import gauge_parts
                bar, rest, _space, value = gauge_parts(int(percent), cells=12)
                gauge_key = value[1]
                x = grid.put(x, y, bar[0], bar[1], limit=usage_limit)
                track = "·" if annotation.startswith("stale") else "─"
                x = grid.put(x, y, track * len(rest[0]), "dim", limit=usage_limit)
                x = grid.put(x, y, f"{int(percent):4d}%", gauge_key, limit=usage_limit)
                x = grid.put(x, y, "]", "dim", limit=usage_limit)
                if reset:
                    grid.put(x + 1, y, "↻ " + str(reset), "dim", limit=usage_limit)
            if item.get("notes") and any(windows):   # a refused login: age and reason, below when the row is last
                below = index == len(usage[:3]) - 1 and y < 4
                nx = 14 if below else max(window_end(slot, w) for slot, w in enumerate(windows) if w) + 2
                note = next((t for t in item["notes"] if nx + cell_width(t) <= usage_limit), item["notes"][-1])
                grid.put(nx, y + below, _clip(note, usage_limit - nx), "dim", limit=usage_limit)
            if annotation:
                end = max(window_end(slot, window) for slot, window in enumerate(windows) if window) + 2
                grid.put(end, y, _clip(annotation, usage_limit - end), "dim", limit=usage_limit)
        grid.put(width - 9, 1, "u", "hearting", limit=width - 1)
        grid.put(width - 8, 1, " less ▾", "dim", limit=width - 1)
    if height >= 3:
        title_y = 5 if state.usage_open else 3
        grid.fill(0, NAV_WIDTH, title_y, " ", "dim", tint=234)
        grid.put(0, title_y, " ", "dim", tint=234)
        grid.put(1, title_y, "VIEWS    ", "title_dim", tint=234)
        grid.put(NAV_WIDTH - 1, title_y, " ", None, tint=234)
        grid.put(NAV_WIDTH, title_y, "┌", "line")
        grid.put(NAV_WIDTH + 1, title_y, "─", "line")
        grid.put(NAV_WIDTH + 2, title_y, " { ", "dim")
        title_text = _view_label(state.title or state.view)
        grid.put(NAV_WIDTH + 5, title_y, title_text, "head", limit=width - 1)
        title_end = NAV_WIDTH + 5 + cell_width(title_text)
        grid.put(title_end, title_y, " ", "dim", limit=width - 1)
        grid.put(title_end + 1, title_y, "} ", "dim", limit=width - 1)
        grid.put(title_end + 3, title_y, "─" * max(0, width - title_end - 3), "line", limit=width)
        for row in range(title_y + 1, max(title_y + 1, height - 4)):
            grid.put(NAV_WIDTH, row, "│", "line")
        if height > 9:
            grid.put(NAV_WIDTH, 12 if state.usage_open else 10, "│", "line")
        if height > 34:
            grid.put(NAV_WIDTH, 34, "│", "line")
        grid.fill(0, width, height - 4, "─", "line")
        grid.put(NAV_WIDTH, height - 4, "┴", "line")
    if height >= 1:
        sessions = tuple(vm.sessions or ())
        routes = tuple(vm.routes or ())
        questions = tuple(vm.questions or ())
        scope_kind, _, scope_id = str(state.scope or "-").partition(":")
        if state.status:
            status = state.status
        elif scope_kind == "repo":
            mine = tuple(item for item in sessions
                         if item.get("repo_id", item.get("repo")) == scope_id)
            mine_routes = tuple(item for item in routes if str(item.get("repo") or "") == scope_id)
            _open, no_response, _stopped, done, _mark = route_tally(mine_routes)
            status = (f"{count_word(len(mine), 'session')} · {route_count_label(mine_routes)} · "
                      + (f"no response {no_response} · " if no_response else "")
                      + f"{done} done")
        elif scope_kind in ("session", "route"):
            status = "esc: back up"
        elif state.view == "OVERVIEW" and state.scope == "-":
            # The same current count as the QUESTIONS tab: older waits are not counted here.
            current = answer_wait_count(vm)
            _open, no_response, _stopped, _done, _mark = route_tally(routes)
            status = (f"{count_word(len(sessions), 'session')} │ "
                      f"{ROUTE_WORD} {route_count_label(routes, word='')} │ "
                      + (f"no response {no_response} │ " if no_response else "")
                      + f"{answer_wait_word()} {current if current is not None else '?'}")
        elif state.view == "ROUTES":
            _open, no_response, stopped, _done, _mark = route_tally(routes)
            status = (f"{route_count_label(routes)} · "
                      + (f"no response {no_response} · " if no_response else "")
                      + f"{stopped} stopped")
        elif state.view == "QUESTIONS":
            total = (system.get("answered_total") if isinstance(system, Mapping) else None)
            waits = _answer_wait_summary(vm)
            current = waits.get("total") if waits.get("state") == "complete" else None
            waiting = str(current) if current is not None else "?"
            older_text = older_waits_text(waits)
            records = total if total is not None else len(questions)
            suffix = "" if waits.get("state") == "complete" else " · observation " + str(waits.get("state"))
            status = f"{answer_wait_word()} {waiting}{older_text} · {count_word(records, 'decision record')} today{suffix}"
        elif state.view == "HISTORY":
            seats = tuple(vm.seats or ())
            status = (f"{count_word(len(seats), 'seat')} · "
                      f"{count_word(sum(int(seat[2]) for seat in seats if len(seat) > 2), 'generation')}")
        elif state.view == "PEERS":
            edges = tuple(vm.peer_edges.get("links", ())) if isinstance(vm.peer_edges, Mapping) else ()
            observation = _peer_observation_summary(vm)
            if observation.get("state") == "success":
                linked = len(connected_sessions(vm))
                status = (ui_text("fleet.peers.connected" if linked != 1 else "fleet.peers.connected_one",
                                  count=linked) + " · "
                          f"{count_word(len(edges), 'link')} · "
                          f"{count_word(sum(1 for item in sessions if item.get('steward')), 'steward')} · "
                          f"{count_word(sum(1 for edge in edges if len(edge) > 2 and edge[2] == 'handover'), 'handover')}")
            else:
                links = count_word(len(edges), "link") if observation.get("last_good") else "? links"
                freshness = "last good · " if observation.get("last_good") else ""
                status = f"{links} · {freshness}observation {observation.get('state', 'unknown')}"
        elif state.view == "COMPUTE":
            hosts = tuple(vm.compute or ())
            busy = sum(1 for host in hosts for gpu in (host[5] if len(host) > 5 else ())
                       if len(gpu) > 1 and gpu[1] == "working")
            total = sum(len(host[5]) for host in hosts if len(host) > 5)
            status = f"{count_word(len(hosts), 'host')} · GPU {busy}/{total}"
        elif state.view == "MEMORY":
            from .resources import memory_status
            status = memory_status(vm)
        elif state.view == "MODELS":
            models = vm.models if isinstance(vm.models, Mapping) else {}
            profile_count = len(models.get("profiles", ()))
            profile_map = models.get("profile_map", {})
            harness_count = len(profile_map) if isinstance(profile_map, Mapping) else 0
            fields = tuple((models.get("allocation") or {}).get("fields", ()))
            strategy = next((str(parts[0][0]) for label, parts in fields
                             if label == "strategy:" and parts), "balanced")
            status = (f"{count_word(profile_count, 'profile')} × "
                      f"{count_word(harness_count, 'harness', 'harnesses')} · {strategy} allocation")
        elif state.view == "SYSTEM":
            install = system.get("install", {}) if isinstance(system, Mapping) else {}
            delivery = system.get("peer_delivery", {}) if isinstance(system, Mapping) else {}
            pending = delivery.get("pending", "·")
            waiting = (count_word(pending, "delivery", "deliveries") if isinstance(pending, int)
                       else f"{pending} deliveries")
            status = f"{install.get('version', '·')} · {waiting} pending"
            no_recipient = delivery.get("no_recipient")
            if isinstance(no_recipient, int) and not isinstance(no_recipient, bool):
                status += ui_text("fleet.delivery.no_recipient", count=no_recipient)
            status += _sync_status_suffix(system)
        else:
            status = ""
        grid.fill(0, width, height - 1, " ")
        cursor = grid.put(1, height - 1, "hearting ›", "dim", limit=width - 1)
        cursor = grid.put(cursor, height - 1, " " + _view_label(state.title or state.view),
                          "title_dim", limit=width - 1)
        grid.put(cursor, height - 1, "  " + str(status), "dim", limit=width - 1)
    if height >= 3:
        grid.fill(0, width, height - 3, " ")
        events = tuple(vm.events or ())
        sync_alert = vm.system.get("sync_alert") if isinstance(vm.system, Mapping) else None
        if isinstance(sync_alert, Mapping) and sync_alert:
            # A stalled sync stays here until it recovers; a newer feed item never pushes it off.
            key = "lvl_r" if sync_alert.get("level") in ("alert", "unobserved") else "lvl_y"
            grid.put(1, height - 3, _sync_alert_text(sync_alert), key, limit=width - 1)
        elif events:
            entry = events[0]
            if isinstance(entry, Mapping):
                time, tag, source, kind, key, text = (entry.get(k, "") for k in
                                                       ("time", "tag", "source", "kind", "key", "text"))
            else:
                time, tag, source, kind, key, text = (tuple(entry) + ("",) * 6)[:6]
            cursor = grid.put(1, height - 3, f"≋ {time} [", "dim", limit=width - 1)
            cursor = grid.put(cursor, height - 3, str(tag), "soft", limit=width - 1)
            cursor = grid.put(cursor, height - 3, f"] {source}  {kind}", "dim", limit=width - 1)
            cursor = grid.put(cursor, height - 3, " · ", "soft", limit=width - 1)
            grid.put(cursor, height - 3, str(text), "soft", limit=width - 1)
    if height >= 2:
        grid.fill(0, width, height - 2, " ")
    x = 1
    legend = [("↑↓", "move"), ("←→", "focus"), ("PgUp/Dn·Home/End·wheel", "scroll"),
              ("⏎", "pane"), ("Tab", "view"), ("u", "usage"), ("q", "quit")]
    overlay = state.question_overlay if isinstance(state.question_overlay, Mapping) else {}
    if state.view == "QUESTIONS" and state.scope == "-" and overlay.get("editing"):
        from .state import _question_secret, _question_text_draft
        answer_keys = [("⏎", "send")]
        if not _question_secret(overlay):
            answer_keys.append((r"\⏎", "newline"))
        legend = [item for key, label in legend
                  for item in (answer_keys if key == "⏎" else ((key, label),))]
        if _question_text_draft(overlay):
            # 11-22: while an answer with text is typed these keys move inside it, so the legend says so
            # (Tab still switches the view).
            legend = [("←→·Home/End", "cursor") if key == "←→" else
                      ("PgUp/Dn·wheel", label) if key.startswith("PgUp") else (key, label)
                      for key, label in legend]
    for key, label in legend:
        if x > 1:
            x = grid.put(x, height - 2, " · ", "line", limit=width - 1)
        x = grid.put(x, height - 2, key, "hearting", limit=width - 1)
        x = grid.put(x + 1, height - 2, label, "dim", limit=width - 1)
    return grid


def _tree_row_count(vm, sessions):
    """Rows the session tree needs when nothing is cut: repos, their sessions, open routes, workers."""
    total = 0
    for repo in vm.repos:
        repo_id = repo.get("id", repo.get("name", "·"))
        if not any(session.get("repo_id", session.get("repo")) == repo_id for session in sessions):
            continue                                    # a repo with no session has no row in the tree
        total += 1 if repo_label(repo.get("name", "·")) else 0     # the nameless group has no repo row
        for session in sessions:
            if session.get("repo_id", session.get("repo")) != repo_id:
                continue
            total += 1
            tag = session.get("tag")
            for route in vm.routes:
                if route.get("session_tag") == tag and route.get("state") not in ("done", "dead"):
                    total += 2 if route.get("subworker") else 1
    return total


def _faint_rule(grid, y, width):
    for xx in range(1, width - 1):
        grid.put(xx, y, "┈", "line")


def _draw_utility_row(grid, state, y, width, page_scope):
    """``MODELS · MEMORY · SYSTEM  ›``: the settings and machine views, one row at the column's foot.

    Each name opens its view; the ``›`` (and the blank before it) goes on to the next of the three."""
    selected = state.view if state.view in UTILITY_VIEWS and not page_scope else None
    grid.fill(0, width, y, " ")
    x = 1
    for view in UTILITY_VIEWS:
        if x > 1:
            grid.put(x - 2, y, "·", "dim", limit=width - 1)
        tint = 236 if view == selected else None
        if tint:
            grid.fill(x - 1, x + len(view) + 1, y, " ", tint=tint)
        grid.add_hit(y, x - 1, x + len(view) + 1, ("tab", view))
        grid.put(x, y, view, "head" if tint else "dim", tint=tint, limit=width - 1)
        x += len(view) + 3
    after = UTILITY_VIEWS[(UTILITY_VIEWS.index(selected) + 1) % len(UTILITY_VIEWS)] if selected else UTILITY_VIEWS[0]
    grid.add_hit(y, x - 2, width, ("tab", after))
    grid.put(width - 2, y, "›", "dim", limit=width - 1)


def draw_explorer(grid: CellGrid, vm, state):
    lit = bool(getattr(grid, "beat", 1))  # retain the phase across the tree viewport wrapper
    width, height = min(NAV_WIDTH, grid.cols), grid.rows - 3
    if width <= 0 or height <= 0:
        return
    scope_kind, _, scope_id = str(getattr(state, "scope", "-") or "-").partition(":")
    question_count = answer_wait_count(vm)
    peers = _peer_observation_summary(vm)
    # PEERS counts the sessions its LINKS join (not the LINKS rows).
    peer_count = len(connected_sessions(vm)) if peers.get("state") == "success" else None
    counts = {"PEERS": peer_count,
              "ROUTES": route_count_label(vm.routes, word="", mark_text="?"),
              "QUESTIONS": question_count, "HISTORY": len(vm.seats or ())}
    page_scope = getattr(state, "scope", "-") != "-"
    y = 6 if getattr(state, "usage_open", False) else 4
    for view in MENU_VIEWS:
        selected = not page_scope and getattr(state, "view", "OVERVIEW") == view
        grid.add_hit(y, 0, width, ("tab", view))
        if selected:
            grid.fill(0, width, y, " ", tint=236)
        key = "head" if selected else "loc_repo" if page_scope and view == "OVERVIEW" else "soft"
        grid.put(1, y, _view_label(view), key, tint=236 if selected else None,
                 limit=width - 1)
        count = counts.get(view, 0)
        if view == "QUESTIONS" and count is None:
            shown_count, count_key = "?", "dim"
        elif view == "QUESTIONS":
            shown_count, count_key = str(count), "blocked" if count else "dim"
        elif view == "PEERS" and count is None:
            shown_count, count_key = "?", "dim"
        elif view == "ROUTES":
            # The known count and the routes-not-known mark (``route_tally``), as every place reads it.
            shown_count, count_key = (count, "dim") if count != "0" else (None, "dim")
        elif count:
            shown_count, count_key = str(count), "dim"
        else:
            shown_count = None
        if view != "OVERVIEW" and shown_count is not None:
            grid.put(width - len(shown_count) - 1, y, shown_count, count_key,
                     limit=width - 1)
        if selected:
            for xx in range(width):
                glyph, key, _tint = grid.cells[y][xx]
                grid.cells[y][xx] = (glyph, key, 236)
        y += 1
    views_end = y
    sessions = tuple(vm.sessions or ())
    hosts = tuple(vm.compute or ())
    shown_hosts = hosts[:5]
    footer_start = max(0, grid.rows - 4)
    utility_y = max(0, footer_start - 1)
    compute_y = max(0, utility_y - 2 - len(shown_hosts))
    # One faint rule between the VIEWS list and the SESSIONS band, so the fixed menu
    # reads apart from the scrolling session tree.
    if y < compute_y:
        _faint_rule(grid, y, width)
    y += 1
    working = sum(1 for item in sessions if item.get("state") == "working")
    idle = sum(1 for item in sessions if item.get("state") == "idle")
    blocked = sum(1 for item in sessions if item.get("state") == "blocked")
    if y < compute_y:
        grid.fill(0, width, y, " ", "dim", tint=234)
        grid.put(1, y, "SESSIONS ", "title_dim", tint=234)
        count_x = max(1, width - 12)
        grid.put(count_x, y, " ", "branch_s", tint=234)
        grid.put(count_x + 1, y, "  ", None, tint=234)
        grid.put(count_x + 3, y, f"⠏{working}", "g_spin", tint=234)
        grid.put(count_x + 5, y, " ", "g_work_off", tint=234)
        grid.put(count_x + 6, y, f"●{idle}", "g_work_off", tint=234)
        grid.put(count_x + 8, y, " ", "g_blocked", tint=234)
        grid.put(count_x + 9, y, f"◑{blocked}", "g_blocked", tint=234)
        grid.put(width - 1, y, " ", None, tint=234)
        if grid.cols < 100:
            # Narrow screens truncate the overview summary clause, so the
            # old-shell / number-mismatch counts also ride this header line.
            chips = []
            old_count = sum(1 for item in sessions if item.get("old_shell"))
            if old_count:
                chips.append(ui_text("fleet.overview.old_chip", count=old_count))
            mismatched = sum(1 for item in sessions if item.get("number_mismatch"))
            if mismatched:
                chips.append(ui_text("fleet.overview.number_chip", count=mismatched))
            if chips:
                grid.put(10, y, " ".join(chips), "g_idle", tint=234, limit=count_x - 1)
        y += 1
        tree_top = y
    else:
        # At the shortest usage-open geometry the complete COMPUTE block owns
        # the remaining rows, so the sessions caption and tree yield space.
        tree_top = compute_y
    # A second faint rule closes the tree above the anchored RESOURCES block when a tree
    # row is left for it; the tree viewport, its wheel region and its hits end above it.
    rule_y = compute_y - 1 if tree_top < compute_y - 1 else None
    tree_bottom = compute_y if rule_y is None else rule_y
    tree_total = _tree_row_count(vm, sessions)
    tree_visible = max(0, tree_bottom - tree_top)
    tree_max = max(0, tree_total - tree_visible)
    offsets = dict(getattr(state, "scroll", ()) or ())
    tree_offset = max(0, min(tree_max, int(offsets.get("tree", 0))))
    cut = tree_top + tree_total
    route_scope = (next((item for item in vm.routes if str(item.get("id")) == scope_id), None)
                   if scope_kind == "route" else None)
    listed = {str(route.get("id")) for session in sessions for route in vm.routes
              if route.get("session_tag") == session.get("tag") and route.get("state") not in ("done", "dead")}
    # An ended route is not in the tree: light the session that ran it, or its repo.
    hidden = route_scope is not None and str(route_scope.get("id")) not in listed
    lit_tag = str((route_scope or {}).get("session_tag") or "")
    tree_repos = [repo for repo in vm.repos
                  if any(session.get("repo_id", session.get("repo")) == repo.get("id", repo.get("name", "·"))
                         for session in sessions)]
    base_grid = grid
    grid = _TreeViewport(base_grid, tree_top, tree_bottom, tree_offset, tree_total)
    tree_indices = {}
    for repo_index, repo in enumerate(tree_repos):
        name = repo_label(repo.get("name", "·"))
        repo_id = repo.get("id", repo.get("name", "·"))
        children = [session for session in sessions
                    if session.get("repo_id", session.get("repo")) == repo_id]
        last_repo = repo_index == len(tree_repos) - 1
        if y >= cut:
            break
        # The nameless group draws no repo row: its sessions sit at the repo level (three cells left).
        flat = not name
        shift = 3 if flat else 0
        if not flat:
            tree_indices["repo:" + str(repo_id)] = y - tree_top
            grid.add_hit(y, 0, width, ("scope", "repo:" + str(repo_id)))
            repo_lit = ((scope_kind == "repo" and str(repo_id) == scope_id) or
                        (hidden and not lit_tag and str(repo_id) == str((route_scope or {}).get("repo"))))
            if repo_lit:
                grid.fill(0, width, y, " ", tint=236)
            grid.put(1, y, "└─ " if last_repo else "├─ ", "line")
            grid.put(4, y, _clip(name + "/", width - 6), "soft", limit=width - 1)
            if repo_lit:
                for col in range(width):
                    glyph, key, _tint = grid.cells[y][col]
                    grid.cells[y][col] = (glyph, key, 236)
            drag = tuple(getattr(state, "drag", ()) or ())
            if len(drag) >= 9 and drag[0] == "tree" and drag[1] == "repo" and drag[8]:
                if drag[2] == str(repo_id):
                    for col in range(width):
                        glyph, key, _tint = grid.cells[y][col]
                        grid.cells[y][col] = (glyph, key, 236)
                if drag[7] and drag[6] == str(repo_id):
                    grid.put(1, y, "↳", "accent", limit=width - 1)
            y += 1
        for session_index, session in enumerate(children):
            if y >= cut:
                break
            tag = str(session.get("tag") or "·")
            tree_indices[tag] = y - tree_top
            tree_indices["session:" + tag] = y - tree_top
            last_session = session_index == len(children) - 1
            stem = "   " if last_repo else "│  "
            grid.add_hit(y, 0, width, ("scope", tag))
            session_lit = (scope_kind == "session" and tag == scope_id) or (hidden and tag == lit_tag)
            if session_lit:
                grid.fill(0, width, y, " ", tint=236)
            if flat:
                last_session = last_session and last_repo
                stem = "   " if last_session else "│  "
                grid.put(1, y, "└─ " if last_session else "├─ ", "line")
            else:
                grid.put(1, y, stem, "line")
                grid.put(4, y, "└─ " if last_session else "├─ ", "line")
            grid.put(7 - shift, y, "[", "dim")
            grid.put(8 - shift, y, tag, "steward" if session.get("steward") else "soft")
            grid.put(8 - shift + len(tag), y, "]", "dim")
            harness = str(session.get("harness") or "·")
            hx = grid.put(12 - shift, y, harness, "hb_" + harness)
            if session.get("steward"):
                hx = grid.put(hx + 1, y, "⚑", steward_flag_key(session, lit=lit))
            status = session.get("state")
            marker, marker_key = {"working": ("⠏", "g_spin_dim"), "blocked": ("◑", "lvl_r_dim"),
                                  "dead": ("✕", "dead"), "done": ("✓", "done")}.get(
                                      status, ("●", "idle"))
            if answer_waits(session):                                # 11-27: the session table's own judgment
                marker, marker_key = "◑", "lvl_r_dim"
            grid.put(hx + 1, y, marker, harness_spin(marker_key, harness))      # 11-18: a working spinner in its harness's color
            if session_lit:
                for col in range(width):
                    glyph, key, _tint = grid.cells[y][col]
                    grid.cells[y][col] = (glyph, key, 236)
            drag = tuple(getattr(state, "drag", ()) or ())
            if len(drag) >= 9 and drag[0] == "tree" and drag[1] == "session" and drag[8]:
                if drag[2] == tag:
                    for col in range(width):
                        glyph, key, _tint = grid.cells[y][col]
                        grid.cells[y][col] = (glyph, key, 236)
                if drag[7] and drag[6] == tag:
                    grid.put(1, y, "↳", "accent", limit=width - 1)
            y += 1
            session_routes = sorted(
                (route for route in vm.routes if route.get("session_tag") == tag
                 and route.get("state") not in ("done", "dead")),
                key=lambda route: route.get("state") != "working")
            for route_index, route in enumerate(session_routes):
                if y >= cut:
                    break
                tree_indices.setdefault("route:" + str(route.get("id")), y - tree_top)
                grid.add_hit(y, 0, width, ("route", route.get("id"), tag))
                if scope_kind == "route" and str(route.get("id")) == scope_id:
                    grid.fill(0, width, y, " ", tint=236)
                grid.put(1, y, stem, "line")
                if flat:
                    branch_x = 9 - shift
                elif last_session:
                    grid.put(4, y, "   ", "line")
                    grid.put(7, y, "  ", None)
                    branch_x = 9
                else:
                    grid.put(4, y, "│  ", "line")
                    grid.put(7, y, "  ", None)
                    branch_x = 9
                grid.put(branch_x, y, "└─ " if route_index == len(session_routes) - 1 else "├─ ", "line")
                label = route.get("tree_label") or route.get("title") or "·"
                rh = route.get("harness") or "·"
                label_x = branch_x + 3
                # 11-27 (the eight marks): a route that waits on the person's answer reads `◑` whatever its
                # activity word says (a live one that does not run reads `ended` there).
                status = ("stale" if route.get("state") == "stale" else
                          "blocked" if route.get("state") == "blocked" and route.get("activity") != "running" else
                          route.get("activity", route.get("state")))
                mark, mark_key = {"running": ("⠏", "g_spin_dim"), "working": ("⠏", "g_spin_dim"),
                                  "blocked": ("◑", "lvl_r_dim"), "stale": ("◌", "dim"),
                                  "wait": ("·", "dim")}.get(status, ("●", "idle"))
                route_suffix = ": " + str(rh) + " " + mark
                name_room = max(1, width - 1 - label_x - cell_width(route_suffix))
                route_name = clip_cells(str(label), name_room)
                route_label = route_name + ": "
                grid.put(label_x, y, route_name, "dim", limit=width - 1)
                grid.put(label_x + cell_width(route_name), y, ": ", "dim", limit=width - 1)
                harness_x = label_x + cell_width(route_label)
                grid.put(harness_x, y, str(rh), "h_" + str(rh), limit=width - 1)
                grid.put(harness_x + cell_width(str(rh)) + 1, y, mark, harness_spin(mark_key, str(rh)),
                         limit=width - 1)
                if scope_kind == "route" and str(route.get("id")) == scope_id:
                    for col in range(width):
                        glyph, key, _tint = grid.cells[y][col]
                        grid.cells[y][col] = (glyph, key, 236)
                y += 1
                subworker = route.get("subworker")
                if subworker and y < cut:
                    name, who, activity = subworker
                    grid.add_hit(y, 0, width, ("route", route.get("id"), tag))
                    grid.put(1, y, stem, "line")
                    if not flat:
                        grid.put(4, y, "   " if last_session else "│  ", "line")
                    grid.put(9 - shift, y, "   ", "line")
                    grid.put(12 - shift, y, "└─ ", "line")
                    sub_label = str(name) + ": "
                    grid.put(15 - shift, y, sub_label, "dim", limit=width - 1)
                    grid.put(15 - shift + len(sub_label), y, str(who), "h_" + str(who), limit=width - 1)
                    sub_mark = harness_spin("g_spin_dim", str(who)) if activity == "running" else "g_work_off"
                    grid.put(15 - shift + len(sub_label) + len(str(who)) + 1, y, "⠏" if activity == "running" else "●", sub_mark)
                    y += 1
    drag = tuple(getattr(state, "drag", ()) or ())
    if y < cut and len(drag) >= 9 and drag[0] == "tree" and drag[8] and drag[7] and drag[6] == "end":
        grid.put(1, y, "↳", "accent", limit=width - 1)
    grid = base_grid
    if rule_y is not None:
        _faint_rule(grid, rule_y, width)
        if tree_offset < tree_max:                  # more session rows wait below the viewport
            grid.put(width - 9, rule_y, " ↓ more ", "dim", limit=width - 1)

    # The whole COMPUTE summary is anchored near the shared footer; a press anywhere on the
    # block opens the RESOURCES view, which has no row of its own in the VIEWS list.
    if compute_y < utility_y:
        for hit_y in range(compute_y, utility_y):
            grid.add_hit(hit_y, 0, width, ("root", "COMPUTE"))
        lit_box = state.view == "COMPUTE" and not page_scope
        band = 236 if lit_box else 234
        grid.fill(0, width, compute_y, " ", "dim", tint=band)
        grid.put(1, compute_y, "RESOURCES ", "head" if lit_box else "title_dim", tint=band)
        compute_count = f"{len(hosts)}/{len(hosts)}"
        grid.put(width - 1 - len(compute_count), compute_y, compute_count, "dim", tint=band,
                 limit=width - 1)
        grid.put(width - 5, compute_y, " ", None, tint=band)
        grid.put(width - 1, compute_y, " ", None, tint=band)
        grid.put(14, compute_y + 1, "cpu", "dim")
        grid.put(20, compute_y + 1, "gpu0", "dim")
        grid.put(27, compute_y + 1, "gpu1", "dim")
        host_labels = tuple(vm.hosts or ())
        for offset, host in enumerate(shown_hosts):
            row_y = compute_y + 2 + offset
            if row_y >= utility_y:
                break
            _name, base, cpu, _memory, _disk, gpus = (tuple(host) + (None,) * 6)[:6]
            gpus = tuple(gpus or ())
            host_record = host_labels[offset] if offset < len(host_labels) else {}
            name = host_record.get("name", _name) if isinstance(host_record, Mapping) else _name
            cpu_pct = None
            if cpu and len(cpu) > 1 and cpu[0] is not None and cpu[1]:
                cpu_pct = round(100 * float(cpu[0]) / max(1, float(cpu[1])))
            cpu_key = ("dim" if cpu_pct is None else "g_blocked" if cpu_pct >= 80
                       else "g_idle" if cpu_pct >= 50 else "grp_live")
            busy = any(gpu[1] == "working" for gpu in gpus)
            grid.put(1, row_y, str(name), "work" if base else "soft", limit=12)
            grid.put(13, row_y, "  ·" if cpu_pct is None else f" {cpu_pct:2d}%", cpu_key)
            grid.put(18, row_y, "●", "spin" if busy else "idle")
            for gpu_index, gpu in enumerate(gpus[:2]):
                _, gpu_state, _model, _gpu_key, _util, used, total, _sessions = (tuple(gpu) + (None,) * 8)[:8]
                gx = 20 + gpu_index * 7
                if used is None or not total:
                    grid.put(gx, row_y, "  ·", "dim")
                else:
                    pct = round(100 * float(used) / max(1, float(total)))
                    key = ("dim" if pct == 0 else "lvl_r" if pct >= 80
                           else "g_idle" if pct >= 50 else "grp_live")
                    grid.put(gx, row_y, f" {pct:2d}%", key)
                if gpu_index == 0:
                    grid.put(gx + 5, row_y, "●", "spin" if gpu_state == "working" else "idle")
    if utility_y >= views_end:                # a window this short keeps the VIEWS rows; Tab still reaches the three
        _draw_utility_row(grid, state, utility_y, width, page_scope)
    return (0, tree_top, width, tree_bottom, tree_offset, tree_max,
            tree_total, tree_visible, tree_indices)
