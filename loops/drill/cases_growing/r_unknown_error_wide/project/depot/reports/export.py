"""Rows written for a spreadsheet."""
import io

from depot.settings import defaults, layers

FORMULA_STARTS = ("=", "+", "-", "@")
MONEY_COLUMNS = ("amount", "total", "freight", "value")


def csv_rows(rows):
    return [",".join(str(cell) for cell in row) for row in rows]


def options(overrides=None):
    """The export settings, with whatever the person asking chose."""
    return layers.merge(defaults.section("export"), overrides or {})


def safe(cell):
    """A spreadsheet must not run what a customer typed as a formula."""
    text = "" if cell is None else str(cell)
    if isinstance(cell, str) and text.startswith(FORMULA_STARTS):
        return "'" + text
    return text


def quote(text, delimiter):
    if any(mark in text for mark in (delimiter, '"', "\n", "\r")):
        return '"' + text.replace('"', '""') + '"'
    return text


def line(cells, delimiter=","):
    return delimiter.join(quote(safe(cell), delimiter) for cell in cells)


def columns(rows):
    """Every key that appears in any row, in the order first seen."""
    seen = []
    for row in rows:
        for key in row:
            if key not in seen:
                seen.append(key)
    return seen


def formatted(value, name, settings):
    if settings["money_as_text"] and name in MONEY_COLUMNS and isinstance(value, int):
        return f"{value:,}원"
    return value


def table(rows, settings=None, wanted=None):
    """The whole file as text."""
    settings = settings or options()
    names = list(wanted or columns(rows))
    output = io.StringIO()
    delimiter = settings["delimiter"]
    if settings["header"]:
        output.write(line(names, delimiter) + "\n")
    for row in rows:
        cells = [formatted(row.get(name), name, settings) for name in names]
        output.write(line(cells, delimiter) + "\n")
    return output.getvalue()


def encode(text, settings=None):
    """Bytes ready to be downloaded; the default encoding carries the mark Excel looks for."""
    settings = settings or options()
    return text.encode(settings["encoding"])


def filename(kind, day, settings=None):
    settings = settings or options()
    suffix = "tsv" if settings["delimiter"] == "\t" else "csv"
    return f"{kind}-{day:%Y%m%d}.{suffix}"


def chunks(rows, size=5000):
    """Spreadsheets choke on very long files, so large exports are cut."""
    if size <= 0:
        raise ValueError("a chunk needs at least one row")
    for start in range(0, len(rows), size):
        yield rows[start:start + size]


def totals_row(rows, label_column):
    """A last row summing the money columns."""
    found = {label_column: "합계"}
    for name in columns(rows):
        if name in MONEY_COLUMNS:
            found[name] = sum(row.get(name) or 0 for row in rows)
    return found


def read(text, delimiter=","):
    """Back from text to dictionaries, for checking an export that was edited by hand."""
    records, cells, current, inside = [], [], "", False
    at = 0
    while at < len(text):
        ch = text[at]
        if inside:
            if ch == '"' and text[at + 1:at + 2] == '"':
                current += '"'
                at += 1
            elif ch == '"':
                inside = False
            else:
                current += ch
        elif ch == '"':
            inside = True
        elif ch == delimiter:
            cells.append(current)
            current = ""
        elif ch == "\n":
            records.append([*cells, current])
            cells, current = [], ""
        else:
            current += ch
        at += 1
    if not records:
        return []
    head, *body = records
    return [dict(zip(head, row)) for row in body]


def escape_sheet_name(name, limit=31):
    """Spreadsheet tab names may not be long or hold certain characters."""
    cleaned = "".join("_" if ch in "[]:*?/\\" else ch for ch in str(name)).strip()
    return cleaned[:limit] or "sheet"
