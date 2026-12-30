"""Shared, display-only Markdown for a question, its choices, and its preview."""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
import re
import string
import unicodedata

from .grid import cell_width
from .style import CHOICE_DETAIL, RECOMMENDATION, question_style, question_style_parts
from .transcript import _table_end, clean, fit_table_columns, split_cells, table_aligns, table_records
from ..session_line import wrap_segments, wrap_words


_NAMED_RECOMMENDED = re.compile(r"\s*[(\[]\s*(?:권장|추천|recommended)\s*[)\]]\s*$", re.I)
_DIRECTION_MARKS = re.compile(r"[\u061c\u200e\u200f\u2028\u2029]")
_TICKS = re.compile(r"`+")
_DELIMITERS = re.compile(r"\*+|_+|~+")
_ADDRESS = re.compile(
    r"(?<![\w/])(?:https?://[^\s<>`\[\]]+|(?:~?/|\.{1,2}/|[\w.-]+/)[\w./~%+@-]+)", re.I)
_TOKEN_START = re.compile(r"[\\`*~_\[<]|" + _ADDRESS.pattern, re.I)
_PATH_SUFFIX = re.compile(r"\.[a-zA-Z0-9]+(?=(?:은|는|을|를|과|와|로|에서|에|이|가|입니다)$)")
_LINK = re.compile(r"\[((?:[^\[\]\\]|\\.)+)\]\(([^\s()<>]+(?:\([^\s()]*\)[^\s()<>]*)*)\)")
_FENCE = re.compile(r"^ {0,3}(`{3,}(?!`)|~{3,}(?!~))(.*)$")
_HEADING = re.compile(r"^ {0,3}(#{1,6})[ \t]+(.+?)\s*$")
_RULE = re.compile(r"^ {0,3}(?:\*(?: *\*){2,}|-(?: *-){2,}|_(?: *_){2,}) *$")
_QUOTE = re.compile(r"^((?: {0,3}> ?)+)(.*)$")
_LIST = re.compile(r"^( *)([-+*]|[0-9]{1,9}[.)]) +(.+)$")
_NUMBER = re.compile(r"[+−-]?[$€£]?(?:\d+(?:[.,]\d+)*|\.\d+)(?:\s?(?:%|°[CF]?|[A-Za-zµμ가-힣]+(?:/[A-Za-z]+)?))?")


def _safe(text):
    text = str(text).replace("\r\n", "\n").replace("\r", "\n")
    return _DIRECTION_MARKS.sub("", clean(text)).expandtabs(4)


def _key(base, flags="", hue=None):
    return question_style(base if base == CHOICE_DETAIL else hue or base, flags)


def _add(out, value, key):
    if not value:
        return
    if out and out[-1][1] == key:
        out[-1] = (out[-1][0] + value, key)
    else:
        out.append((value, key))


@dataclass
class _Delimiter:
    marker: str
    count: int
    opens: bool
    closes: bool
    start: list[str] = field(default_factory=list)
    end: list[str] = field(default_factory=list)


def _punct(char):
    return char in string.punctuation or unicodedata.category(char).startswith(("P", "S"))


def _delimiter(text, match, after_closer):
    marker = match[0][0]
    before = text[match.start() - 1] if match.start() else " "
    after = text[match.end()] if match.end() < len(text) else " "
    left = not after.isspace() and (not _punct(after) or before.isspace() or _punct(before))
    # A consumed inner marker ends in the inner text, even when a word is
    # attached to the outer marker (e.g. ``**~~옛 안~~**을``).
    right = not before.isspace() and (after_closer or not _punct(before) or after.isspace() or _punct(after))
    opens = left and (marker != "_" or not right or _punct(before))
    closes = right and (marker != "_" or not left or _punct(after))
    return _Delimiter(marker, len(match[0]), opens, closes)


def _pair(delimiter, pending):
    minimum = 2 if delimiter.marker == "~" else 1
    while delimiter.closes and delimiter.count >= minimum:
        for index in range(len(pending) - 1, -1, -1):
            opener = pending[index]
            if opener.marker != delimiter.marker:
                continue
            # A shared run can end an inner span and begin an outer one. In the
            # ambiguous intraword case, CommonMark's rule of three keeps it literal.
            if (delimiter.marker != "~" and (opener.closes or delimiter.opens) and
                    (opener.count + delimiter.count) % 3 == 0 and (opener.count % 3 or delimiter.count % 3)):
                continue
            break
        else:
            break
        size = min(2, opener.count, delimiter.count)
        flag = "s" if delimiter.marker == "~" else "b" if size == 2 else "i"
        opener.count -= size
        delimiter.count -= size
        opener.start.append(flag)
        delimiter.end.append(flag)
        # Later unmatched markers stay literal. Paired spans cannot cross.
        del pending[index + (opener.count >= minimum):]
    if delimiter.opens and delimiter.count >= minimum:
        pending.append(delimiter)


def _code_span(text, opening):
    for closing in _TICKS.finditer(text, opening.end()):
        if len(closing[0]) == len(opening[0]):
            value = text[opening.end():closing.start()]
            if value.startswith(" ") and value.endswith(" ") and value.strip():
                value = value[1:-1]
            return value, closing.end()
    return None


def _inline(text, base, initial="", *, links=True):
    """Pair delimiters before painting. Unpaired runs have their original text."""
    tokens, pending, pos = [], [], 0
    while start := _TOKEN_START.search(text, pos):
        gap = text[pos:start.start()]
        previous = tokens[-1] if tokens and not gap else None
        if gap:
            tokens.append(gap)
        pos = start.start()
        char = text[pos]
        if char == "\\" and text[pos + 1:pos + 2] and text[pos + 1] in string.punctuation:
            tokens.append(text[pos + 1])
            pos += 2
        elif opening := _TICKS.match(text, pos):
            code = _code_span(text, opening)
            if code is None:
                tokens.append(opening[0])
                pos = opening.end()
            else:
                value, pos = code
                tokens.append((value, "c", "fam_sonnet"))
        elif links and (link := _LINK.match(text, pos)):
            tokens.append((link[1], "u", "fam_opus", "label"))
            tokens.append((" (" + link[2] + ")", "u", "fam_opus"))
            pos = link.end()
        elif char == "<" and (url := _ADDRESS.match(text, pos + 1)) and text[url.end():url.end() + 1] == ">" and "://" in url[0]:
            tokens.append((url[0], "u", "fam_opus"))
            pos = url.end() + 1
        elif address := _ADDRESS.match(text, pos):
            value = address[0].rstrip(".,;:!?*_~")
            while value.endswith(")") and value.count(")") > value.count("("):
                value = value[:-1]
            url = "://" in value
            if not url and (suffix := _PATH_SUFFIX.search(value)):
                value = value[:suffix.end()]
            tokens.append((value, "u" if url else "c", "fam_opus" if url else "fam_sonnet"))
            pos += len(value)
        elif match := _DELIMITERS.match(text, pos):
            after_closer = isinstance(previous, _Delimiter) and bool(previous.end) and not previous.count
            delimiter = _delimiter(text, match, after_closer)
            _pair(delimiter, pending)
            tokens.append(delimiter)
            pos = match.end()
        else:
            tokens.append(char)
            pos += 1
    tokens.append(text[pos:])

    active, out = Counter(initial), []
    for token in tokens:
        if isinstance(token, _Delimiter):
            active.subtract(token.end)
            _add(out, token.marker * token.count, _key(base, +active))
            active.update(token.start)
        elif isinstance(token, tuple):
            value, flags, hue, *label = token
            spans = (_inline(value, base if base == CHOICE_DETAIL else hue, set(+active) | set(flags), links=False)
                     if label else [(value, _key(base, set(+active) | set(flags), hue))])
            for value, key in spans:
                _add(out, value, key)
        else:
            _add(out, token, _key(base, +active))
    return out


def _width(parts):
    return sum(cell_width(text) for text, _key in parts)


def _logical_lines(parts):
    row = []
    for text, key in parts:
        for at, line in enumerate(text.split("\n")):
            if at:
                yield row
                row = []
            _add(row, line, key)
    yield row


def _prefixed(parts, width, lead, key, *, literal=False):
    if width is None:
        yield ([(lead, key)] if lead else []) + parts
        return
    # Keep even a deeply nested item's content visible on a narrow terminal.
    lead = lead[-max(0, width - 2):] if width > 2 else ""
    room = max(1, width - cell_width(lead))
    wrap = wrap_segments if literal else wrap_words
    for at, row in enumerate(wrap(parts, room) or [[]]):
        yield ([(lead if not at else " " * cell_width(lead), key)] if lead else []) + row


def _table(block, width, base):
    headings = split_cells(block[0])
    count = len(headings)
    head = [_inline(value, base if base == CHOICE_DETAIL else "fam_opus", "b") for value in headings]
    rule = _key(base, hue="dim")
    if width is None:
        yield [part for index, cell in enumerate(head) for part in ([(" · ", rule)] if index else []) + cell]
        return

    records = list(table_records(map(split_cells, block[2:]), count))
    rows = [[_inline(value, base) for value in record] for record in records]
    aligns = table_aligns(block[1], count)
    natural, floors, numbers = [], [], []
    for at, marker in enumerate(split_cells(block[1])):
        column = [row[at] for row in rows]
        # Measure what draws, including numbers wrapped in emphasis or code.
        shown = ["".join(text for text, _key in part) for part in column]
        numeric = max((cell_width(value) for value in shown if _NUMBER.fullmatch(value)), default=0)
        if numeric and not marker.startswith(":") and all(not value or _NUMBER.fullmatch(value) for value in shown):
            aligns[at] = "right"
        ideal = max(2, _width(head[at]), *map(_width, column))
        natural.append(ideal)
        floors.append(min(ideal, max(4, min(_width(head[at]), 8), numeric)))
        numbers.append(numeric)

    kept, minimum = 0, 1
    for floor in floors:
        minimum += floor + 3
        if minimum > width:
            break
        kept += 1
    sizes = fit_table_columns(natural[:kept], floors[:kept], width - 3 * kept - 1) if kept else []

    def border(left, join, right):
        return [(left + join.join("─" * (size + 2) for size in sizes) + right, rule)]

    def cells(row):
        wrapped = [wrap_words(part, size) or [[]] for size, part in zip(sizes, row)]
        for line in range(max(map(len, wrapped))):
            out = [("│", rule)]
            for at, (size, pieces) in enumerate(zip(sizes, wrapped)):
                part = pieces[line] if line < len(pieces) else []
                spare = size - _width(part)
                left = spare if aligns[at] == "right" else spare // 2 if aligns[at] == "center" else 0
                out.extend(([(" " * (left + 1), rule)] + part + [(" " * (spare - left + 1) + "│", rule)]))
            yield out

    if kept:
        yield border("┌", "┬", "┐")
        yield from cells(head)
        yield border("├", "┼", "┤") if rows else border("└", "┴", "┘")
    elif not rows:
        for cell in head:
            yield from wrap_words(cell, width)
    for at, row in enumerate(rows):
        if kept:
            yield from cells(row)
            if kept < count or at == len(rows) - 1:
                yield border("└", "┴", "┘")
            else:
                yield border("├", "┼", "┤")
        identity = row[0] or [(str(at + 1), rule)]
        for col in range(kept, count):
            prefix = (identity + [(" · ", rule)] if col else []) + head[col] + [(": ", rule)]
            room = width - _width(prefix)
            if room >= max(4, numbers[col]):
                for line, part in enumerate(wrap_words(row[col], room) or [[]]):
                    yield (prefix if not line else [(" " * _width(prefix), rule)]) + part
            else:
                yield from wrap_words(prefix, width)
                indent = "  " if width - 2 >= max(2, numbers[col]) else ""
                yield from _prefixed(row[col], width, indent, rule)
        if kept < count and at + 1 < len(rows):
            yield border("┌", "┬", "┐") if kept else []


def _block(lines, at, list_indent):
    line = lines[at]
    indent = len(line) - len(line.lstrip(" "))
    if not list_indent and indent >= 4:
        return "code", None
    fence = _FENCE.match(line)
    if fence and not (fence[1].startswith("`") and "`" in fence[2]):
        return "fence", fence
    for kind, pattern in (("rule", _RULE), ("heading", _HEADING), ("quote", _QUOTE), ("list", _LIST)):
        if match := pattern.match(line):
            return kind, match
    if indent >= (list_indent or 0) + 4:
        return "code", None
    if end := _table_end(lines, at):
        return "table", end
    return "prose", None


def _rows(lines, width, base, decision):
    at, list_indent = 0, 0
    rule = _key(base, hue="dim")
    while at < len(lines):
        line = lines[at]
        if not line.strip():
            yield []
            at += 1
            continue
        kind, block = _block(lines, at, list_indent)
        if kind == "fence":
            closing = re.compile(r"^ {0,3}" + re.escape(block[1][0]) + "{" + str(len(block[1])) + r",} *$")
            end = next((i for i in range(at + 1, len(lines)) if closing.match(lines[i])), len(lines))
            # With no closing fence, keep the opening marker as well as the literal body.
            start = at + 1 if end < len(lines) else at
            for value in lines[start:end]:
                yield from _prefixed([(value, _key(base, "c", "fam_sonnet"))], width, "│ ", rule, literal=True)
            at = end + 1
        elif kind == "code":
            yield from _prefixed([(line[list_indent + 4:], _key(base, "c", "fam_sonnet"))], width, "│ ", rule,
                                 literal=True)
            at += 1
        elif kind == "rule":
            if width is not None:
                yield [("─" * width, rule)]
            at += 1
        elif kind == "table":
            yield from _table(lines[at:block], width, base)
            at = block
        elif kind == "heading":
            value = re.sub(r"\s+#+$", "", block[2])
            hue = "fam_opus" if len(block[1]) == 1 else "fam_sonnet"
            yield from _prefixed(_inline(value, base if base == CHOICE_DETAIL else hue, "b"), width, "", rule)
            at += 1
        elif kind == "quote":
            depth = block[1].count(">")
            gutter = "│ " * (depth if width is None else min(depth, max(0, (width - 2) // 2)))
            quoted = []
            while at < len(lines) and (match := _QUOTE.match(lines[at])) and match[1].count(">") == depth:
                quoted.append(match[2])
                at += 1
            room = None if width is None else width - cell_width(gutter)
            yield from ([(gutter, rule)] + row for row in _rows(quoted, room, base, False))
        elif kind == "list":
            depth = len(block[1]) // 2
            mark = ("•", "◦", "·")[min(depth, 2)] if block[2] in "-+*" else block[2]
            list_indent = len(block[1]) + len(block[2]) + 1
            yield from _prefixed(_inline(block[3], base), width, block[1] + mark + " ", rule)
            at += 1
        else:
            end = at + 1
            while end < len(lines) and lines[end].strip() and _block(lines, end, list_indent)[0] == "prose":
                end += 1
            for index, parts in enumerate(_logical_lines(_inline("\n".join(lines[at:end]), base)), at):
                bold = decision and "".join(text for text, _key in parts).rstrip().endswith(("?", "？"))
                if bold:
                    parts = [(text, question_style(hue, flags + "b"))
                             for text, key in parts for hue, flags in [question_style_parts(key)]]
                    decision = False
                yield from _prefixed(parts, width, "", rule)
                if bold and index + 1 < len(lines) and lines[index + 1].strip():
                    yield []
            at = end
            list_indent = 0


def question_rows(text, width, *, details=False):
    if details and not str(text).strip():
        return []
    base = CHOICE_DETAIL if details else "loc_repo"
    rows = list(_rows(_safe(text).splitlines(), max(1, width), base, not details))
    if details:
        # Even an authored blank between paragraphs belongs to the choice below its name.
        return [row or [("", _key(base))] for row in rows]
    return rows


def question_preview(text):
    for row in _rows(_safe(text).splitlines(), None, "loc_repo", True):
        if any(text.strip() for text, key in row if key != _key("loc_repo", hue="dim")):
            out, gap = [], False
            for text, key in row:
                if key == _key("loc_repo"):
                    key = "loc_repo"
                for word in re.split(r"(\s+)", text):
                    if word and not word.isspace():
                        _add(out, (" " if out and gap else "") + word, key)
                        gap = False
                    elif word:
                        gap = True
            return out
    return [("?", "loc_repo")]


def question_label(text, recommendation="", *, muted=False):
    base = "dim" if muted else "loc_repo"
    words = " ".join(_safe(text).splitlines())
    if recommendation:      # a name that ends with the same mark says it once
        words = _NAMED_RECOMMENDED.sub("", words) or words
    parts = [(value, base if key == _key(base) else key) for value, key in _inline(words, base)]
    if recommendation:
        parts.append((" (" + recommendation + ")", _key(RECOMMENDATION)))
    return parts


def clip_question_parts(parts, width, *, force=False):
    """Clip only a surface's preview, keeping style, order and a visible ellipsis."""
    if not force and _width(parts) <= width:
        return parts
    out, room = [], max(0, width - 1)
    for text, key in parts:
        for char in text:
            cells = cell_width(char)
            if cells > room:
                return out + [("…", "dim")]
            _add(out, char, key)
            room -= cells
    return out + [("…", "dim")]
