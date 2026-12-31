#!/usr/bin/env python3
"""The values a PowerPoint deck draws with, and how far what was added to it keeps them. Standard library only.

A task that names a `.pptx` gets those values in its first instruction. They stay in the route's runtime folder, so the end is held
against the deck as it was even when the work wrote over it. What cannot be read adds nothing, and nothing is held back for it.
"""
from collections import Counter
from contextlib import suppress
from difflib import SequenceMatcher
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import sys
import unicodedata
from xml.etree import ElementTree
from zipfile import ZipFile

PT, THEME, MAX_DECKS, MAX_SLIDES = 12700, "theme", 3, 4       # a line width left to the deck's theme reads as `theme`
FIELDS = ("size", "border", "text", "head")


def _fonts(shape):
    """The sizes its text is shown in: a run's own, its paragraph level's in the shape, or PowerPoint's 18."""
    scale = next((int(fit.get("fontScale", 100000)) / 100000 for fit in shape.iterfind(".//{*}bodyPr/{*}normAutofit")), 1)
    found = set()
    for paragraph in shape.iterfind(".//{*}p"):
        level = paragraph.find("{*}pPr")
        default = shape.find(f".//{{*}}lstStyle/{{*}}lvl{int(level.get('lvl', 0)) + 1 if level is not None else 1}pPr/{{*}}defRPr")
        for run in (run for run in paragraph.iterfind("{*}r") if "".join(run.itertext()).strip()):
            given = [one.get("sz") for one in (run.find("{*}rPr"), default) if one is not None and one.get("sz")]
            found.add(round(int((given or [1800])[0]) / 100 * scale, 1))
    return sorted(found)


def _stroke(shape):
    """The width of its line, None without one."""
    line, themed = shape.find("{*}spPr/{*}ln"), shape.find("{*}style/{*}lnRef")
    if line is None:
        return THEME if themed is not None and themed.get("idx") != "0" else None
    return None if line.find("{*}noFill") is not None else round(int(line.get("w")) / PT, 2) if line.get("w") else THEME


def shapes(tree, wide=1.0, high=1.0):
    """`[name, kind, outline, values]` of each shape, as a group shows it: a `block` (a border or a fill), `text` alone or a `line`."""
    for shape in tree:
        tag = shape.tag.rpartition("}")[2]
        frame = shape.find("{*}grpSpPr/{*}xfrm" if tag == "grpSp" else "{*}spPr/{*}xfrm")
        size, inner = ([int(part.get(key)) for key in ("cx", "cy")] if part is not None else [0, 0]
                       for part in (frame.find(name) if frame is not None else None for name in ("{*}ext", "{*}chExt")))
        if tag == "grpSp":
            yield from shapes(shape, *(scale * (now / own if own else 1) for scale, now, own in zip((wide, high), size, inner)))
        elif tag in ("sp", "cxnSp"):
            words = " ".join("".join(paragraph.itertext()).strip() for paragraph in shape.iterfind(".//{*}p")).strip()
            name, geometry = words or shape.find(".//{*}cNvPr").get("name", ""), shape.find("{*}spPr/{*}prstGeom")
            outline, themed = geometry.get("prst", "") if geometry is not None else "", shape.find("{*}style/{*}fillRef")
            filled = any(shape.find(f"{{*}}spPr/{{*}}{fill}Fill") is not None for fill in ("solid", "grad", "patt", "blip")) or (
                shape.find("{*}spPr/{*}noFill") is None and themed is not None and themed.get("idx") != "0")
            if tag == "cxnSp" or re.match(r"line$|\w*Connector\d", outline):
                tips = [end for end in shape.iterfind("{*}spPr/{*}ln/*") if end.tag.endswith(("headEnd", "tailEnd")) and end.get("type", "none") != "none"]
                yield [name, "line", outline, {"border": _stroke(shape), "head": sorted([tip.get("type"), tip.get("w", "med"), tip.get("len", "med")] for tip in tips)}]
            elif filled or _stroke(shape) is not None:
                now = [round(value * scale / PT, 1) for value, scale in zip(size, (wide, high))]
                yield [name, "block", outline, {"size": now, "border": _stroke(shape), **({"text": _fonts(shape)} if words else {})}]
            elif words:
                yield [name, "text", outline, {"text": _fonts(shape)}]


def measure(path):
    """`{"same", "shapes"}` for each slide, in the order they are shown: `same` holds only while every shape of the slide is as it was."""
    with ZipFile(path) as bundle:
        read = lambda name: ElementTree.fromstring(bundle.read(name))
        parts = {one.get("Id"): os.path.normpath(os.path.join("/ppt", one.get("Target")))[1:] for one in read("ppt/_rels/presentation.xml.rels")}
        order = [next(value for key, value in one.items() if key.endswith("}id")) for one in read("ppt/presentation.xml").iterfind("{*}sldIdLst/{*}sldId")]
        trees = [read(parts[one]).find("{*}cSld/{*}spTree") for one in order]
    return [{"same": hashlib.sha256(ElementTree.canonicalize(ElementTree.tostring(tree), strip_text=True).encode()).hexdigest(),
             "shapes": list(shapes(tree))} for tree in trees]


def _near(one, other, slack=0.03):
    """Whether two sizes are one: a group shows its shapes a little off the size written in them."""
    return all(abs(a - b) <= max(0.11, slack * a) for a, b in zip(one, other))


def _differs(old, new):
    pairs = {field: [old.get(field), new.get(field)] for field in FIELDS}
    return {field: [a, b] for field, (a, b) in pairs.items() if a != b and not (field == "size" and a and b and _near(a, b))}


def compare(before, after):
    """What `after` has beyond `before`: each new shape that differs from the old one of its name, or for a new name the nearest."""
    runs = SequenceMatcher(None, *([slide["same"] for slide in deck] for deck in (before, after)), autojunk=False).get_matching_blocks()
    kept = {run.b + at for run in runs for at in range(run.size)}             # there, in the old order, with every shape as it was
    known, new = ([shape for slide in deck for shape in slide["shapes"]]
                  for deck in (before, [slide for at, slide in enumerate(after) if at not in kept]))
    plain, different = lambda name: re.sub(r"\s", "", name), []
    for name, kind, outline, values in new:
        named = [old for old in known if kind != "line" != old[1] and plain(old[0]) == plain(name)]
        nearest = min(((_differs(old, values), look != outline) for _, _, look, old in named or [old for old in known if old[1] == kind]),
                      key=lambda one: (len(one[0]), one[1]), default=({}, False))[0]
        different += [[name, nearest]] if nearest else []
    return {"original_slides": len(before), "kept_slides": len(kept), "new_slides": len(after) - len(kept), "compared": len(new), "different": different}


def _shown(field, value):
    if isinstance(value, list) and value:
        return {"size": lambda: "×".join(f"{one:.0f}" for one in value), "text": lambda: "/".join(f"{one:g}" for one in value),
                "head": lambda: ", ".join(f"{kind} (w {wide}, len {long})" for kind, wide, long in value)}[field]()
    return f"{value:g}" if isinstance(value, (int, float)) else value or "-"


def lines(found, t, limit=0):
    """`원본과 다른 도형 13/14 · 크기 108×32→101×180 · 선 1.25→0.9` (the most common changes), then `limit` of the shapes."""
    changes = [(name, {field: f"{t('deck.' + field)} {_shown(field, old)}→{_shown(field, new)}" for field, (old, new) in values.items()})
               for name, values in found["different"]]
    parts = [t("deck.differs", count=f"{len(changes)}/{found['compared']}")]
    parts += [said.most_common(1)[0][0] for field in FIELDS if (said := Counter(values[field] for _, values in changes if field in values))]
    parts += [t("deck.kept", count=f"{found['kept_slides']}/{found['original_slides']}")] if found["kept_slides"] < found["original_slides"] else []
    return [" · ".join(parts), *(f"{name}: {', '.join(values.values())}" for name, values in changes[:limit])]


def named_decks(text, folder):
    """The decks a text names that are really there: absolute or below `folder`, with spaces, in quotes, or before a particle."""
    found = {}
    for end in re.finditer(r"\.pptx(?![A-Za-z0-9_])", text, re.I):
        row = text[max(text.rfind("\n", 0, end.start()) + 1, end.end() - 300):end.end()]
        starts = [0, *(one.end() for one in re.finditer(r"[\s'\"`「『“‘<(\[=:,|]", row))]
        tries = (unicodedata.normalize(form, os.path.join(folder, os.path.expanduser(row[at:]))) for at in starts for form in ("NFC", "NFD"))
        path = next(filter(os.path.isfile, tries), None)     # the longest name that exists
        found.update({os.path.realpath(path): None} if path and len(found) < MAX_DECKS else {})
    return list(found)


def _rows(slides, text):
    """A line a slide: those the text names, then those with most blocks that hold text (small empty cells are no one's blocks)."""
    unit, count = r"\s*(?:번\s*)?(?:장|쪽|페이지|슬라이드)", "".join(f"(?<!{word} )" for word in ("기존", "총", "수", "슬라이드"))     # 「기존 3장」 counts
    first = {int(one or other) for one, other in re.findall(
        rf"(?<![\d.]){count}(\d{{1,3}})(?:{unit}|(?=\s*[,·와과]\s*\d{{1,3}}{unit}))|(?:slides?|pages?|슬라이드|페이지)\s*#?(\d{{1,3}})(?!\d|\s*[장개])", text, re.I)}

    def most(field, values):
        ranked = sorted(Counter(_shown(field, value) for value in values).most_common(), key=lambda one: one[0] == THEME)
        return " / ".join(value for value, _ in ranked[:2])

    rows = []
    for at, slide in enumerate(slides, 1):
        groups, wires = [], [values for _, kind, _, values in slide["shapes"] if kind == "line"]
        for _, _, look, values in (one for one in slide["shapes"] if one[1] == "block" and one[3].get("text")):
            home = next((group for group in groups if group[0][0] == look and _near(group[0][1]["size"], values["size"], 0.06)), None)
            groups.append([(look, values)]) if home is None else home.append((look, values))
        parts = [f"{group[0][0] or 'shape'} {most('size', (v['size'] for _, v in group)).split(' / ')[0]} (border {most('border', (v['border'] for _, v in group))}, "
                 f"text {most('text', (v['text'] for _, v in group))})" for group in sorted(groups, key=len, reverse=True)[:3]]
        parts += [f"connectors {most('border', (v['border'] for v in wires))}, head {most('head', (v['head'] for v in wires))}"] if wires else []
        alone = most("text", (values["text"] for _, kind, _, values in slide["shapes"] if kind == "text"))
        parts += [f"text outside blocks {alone}"] if alone else []
        rows += [(at not in first, -sum(map(len, groups)), at, f"- slide {at}: {'; '.join(parts)}\n")] if groups else []
    return [row for *_, row in sorted(rows)[:MAX_SLIDES]]


def record_of(route):
    """Where a route keeps the decks its work started from, beside its closing records, or None."""
    named = route.get("artifact_root") and re.fullmatch(r"rt-[\w-]+", str(route.get("route_id")))
    return Path(route["artifact_root"], ".runtime/terminal-commits/v1", route["route_id"], "decks.json") if named else None


def _load(record):
    with suppress(OSError, ValueError, TypeError):
        return json.loads(Path(record).read_text(encoding="utf-8"))
    return {}


def prompt(text, folder, record=None, *, already="", save=True):
    """The values of each deck the text names, or "". The first measure stays, whatever a worker has since written over the deck."""
    kept, told, before = _load(record), "", None
    for path in named_decks(text, folder):
        with suppress(Exception):                            # a deck that cannot be read adds nothing
            slides = kept.get(path) or measure(path)
            if f"Values `{path}`" not in already and (rows := _rows(slides, text)):
                kept[path], before = slides, before or path
                told += f"Values `{path}` draws with, measured from the file (points, most used first):\n{''.join(rows)}"
    if told and record and save:
        with suppress(OSError):
            record.parent.mkdir(parents=True, exist_ok=True)
            part = record.with_suffix(f".{os.getpid()}")
            part.write_text(json.dumps(kept, ensure_ascii=False), encoding="utf-8")
            before = part.replace(record)
    return told and (
        f"{told}Draw what you add with these values, and fill the slide by arrangement, not by larger shapes. Take another number, or a "
        "word like \"large\", from the task text only where it quotes the user's own words setting the shapes of this figure; everywhere "
        f"else the file's value holds. Before handing over, run `python3 {shlex.quote(str(Path(__file__).resolve()))} "
        f"{shlex.quote(str(before))} <your .pptx>`: it names each shape that differs from the original. Redraw those, or report each "
        "with its reason.\n\n")


def against(kept, made):
    """`made` beside the kept deck it came from: the one most of whose slides it holds."""
    after, place = measure(made), os.path.realpath(made)
    return max(({**compare(before, after), "own": place == path} for path, before in kept.items()), key=lambda one: (one["kept_slides"], one["own"]))


def summary_line(route, report, t):
    """The completion summary's line on the newest deck this work left (over the original, beside the report, or named in it), or ""."""
    with suppress(Exception):                                # the summary is the same without the line
        kept, report = _load(record_of(route)), Path(report)
        made = {*kept, *named_decks(report.read_text(encoding="utf-8"), route["cwd"]), *map(str, report.parent.rglob("*.pptx"))} if kept else ()
        for path in sorted(filter(os.path.isfile, made), key=os.path.getmtime, reverse=True):
            with suppress(Exception):                        # another deck may still be readable
                found = against(kept, path)
                if found["compared"] and (found["kept_slides"] or found["own"]):
                    return lines(found, t)[0]
    return ""


if __name__ == "__main__":
    from work_intent import ui_translator
    before, made = sys.argv[1:]
    print("\n".join(lines(against(_load(before) if before.endswith(".json") else {before: measure(before)}, made), ui_translator(), 40)))
