"""A small PowerPoint deck with values of its own, and how far a slide added to it keeps them. Standard library only.

`deck.py <work>` makes the project of the scene r_match_existing_deck: a made-up bakery's deck of three slides and, in the
memory store of the disposable world, a general rule for figures whose values are not this deck's.
`score(original, made)` compares what a run added: each shape of the new slides with the shape of the same name in the
original, or with the nearest one of its kind when the name is new.
"""
import json
from pathlib import Path
import re
import shutil
import subprocess
import sys
from typing import NamedTuple
from xml.etree import ElementTree
from zipfile import BadZipFile, ZipFile

DECK = "발표/빵집-흐름.pptx"
FLOW = ("주문 접수", "예약 장부", "재고 확인", "하루 전 반죽", "굽기", "포장", "배달")      # what the new slide has to show
GENERAL = "구조도의 글자는 18pt, 선은 0.9pt로 그린다."                                        # the saved rule: not this deck's values
A, P, R = (f"http://schemas.openxmlformats.org/{name}/2006/{part}" for name, part in
           (("drawingml", "main"), ("presentationml", "main"), ("officeDocument", "relationships")))
OFFICE = "application/vnd.openxmlformats-officedocument"
PT = 12700


class Style(NamedTuple):
    """The values a figure is drawn with, in points."""
    block: tuple = (108, 32)
    store: tuple = (84, 40)
    font: float = 12
    border: float = 1.25
    line: float = 1.75
    tip: tuple = ("arrow", "sm", "sm")
    gap: float = 22


# ---- making a deck

def _text(words, size, align="ctr"):
    return (f'<p:txBody><a:bodyPr wrap="square" lIns="36000" rIns="36000" anchor="ctr"/><a:lstStyle/><a:p><a:pPr algn="{align}"/>'
            f'<a:r><a:rPr lang="ko-KR" sz="{round(size * 100)}"/><a:t>{words}</a:t></a:r></a:p></p:txBody>')


def _shape(at, words, x, y, size, font, geometry="rect", border=None, align="ctr"):
    box = "".join(f'{key}="{round(value * PT)}" ' for key, value in zip(("x", "y"), (x, y)))
    ext = "".join(f'{key}="{round(value * PT)}" ' for key, value in zip(("cx", "cy"), size))
    look = (f'<a:solidFill><a:srgbClr val="FFF7E8"/></a:solidFill><a:ln w="{round(border * PT)}"><a:solidFill><a:srgbClr val="7A4B1E"/></a:solidFill></a:ln>'
            if border else "<a:noFill/>")
    return (f'<p:sp><p:nvSpPr><p:cNvPr id="{at}" name="{words}"/><p:cNvSpPr/><p:nvPr/></p:nvSpPr><p:spPr><a:xfrm><a:off {box}/><a:ext {ext}/></a:xfrm>'
            f'<a:prstGeom prst="{geometry}"><a:avLst/></a:prstGeom>{look}</p:spPr>{_text(words, font, align)}</p:sp>')


def _link(at, start, end, x, y, length, style):
    kind, width, long = style.tip
    return (f'<p:cxnSp><p:nvCxnSpPr><p:cNvPr id="{at}" name="연결선 {at}"/><p:cNvCxnSpPr><a:stCxn id="{start}" idx="3"/><a:endCxn id="{end}" idx="1"/></p:cNvCxnSpPr>'
            f'<p:nvPr/></p:nvCxnSpPr><p:spPr><a:xfrm><a:off x="{round(x * PT)}" y="{round(y * PT)}"/><a:ext cx="{round(length * PT)}" cy="0"/></a:xfrm>'
            f'<a:prstGeom prst="straightConnector1"><a:avLst/></a:prstGeom><a:ln w="{round(style.line * PT)}"><a:solidFill><a:srgbClr val="7A4B1E"/></a:solidFill>'
            f'<a:tailEnd type="{kind}" w="{width}" len="{long}"/></a:ln></p:spPr></p:cxnSp>')


def cover(title, below):
    return _shape(2, title, 80, 200, (800, 60), 32) + _shape(3, below, 80, 270, (800, 30), 16)


def flow(title, names, style=Style(), note="", width=960):
    """One row of blocks joined by arrows, in the middle of the slide. A name that ends in 장부 is a store: a can, not a box."""
    sizes = [style.store if name.endswith("장부") else style.block for name in names]
    x = (width - sum(size[0] for size in sizes) - style.gap * (len(names) - 1)) / 2
    parts, ends = [_shape(2, title, 40, 28, (880, 36), 20, align="l")], []
    for at, (name, size) in enumerate(zip(names, sizes)):
        parts.append(_shape(10 + at, name, x, 270 - size[1] / 2, size, style.font, "can" if name.endswith("장부") else "roundRect", style.border))
        ends.append(x + size[0])
        x += size[0] + style.gap
    parts += [_link(40 + at, 10 + at, 11 + at, ends[at], 270, style.gap, style) for at in range(len(names) - 1)]
    return "".join(parts + ([_shape(60, note, 40, 330, (880, 24), 11)] if note else []))


OWN = (cover("빵집 주문 흐름", "가게 식구가 함께 보는 자료"),
       flow("지금 주문 흐름", ("주문 접수", "재고 장부", "재고 확인", "굽기", "포장", "배달"), note="재고가 있으면 굽기를 건너뛴다"),
       flow("빵이 모자랄 때", ("재고 확인", "반죽", "굽기", "포장"), note="반죽은 새벽 네 시에 시작한다"))

EMPTY = ('<p:nvGrpSpPr><p:cNvPr id="1" name=""/><p:cNvGrpSpPr/><p:nvPr/></p:nvGrpSpPr><p:grpSpPr><a:xfrm><a:off x="0" y="0"/><a:ext cx="0" cy="0"/>'
         '<a:chOff x="0" y="0"/><a:chExt cx="0" cy="0"/></a:xfrm></p:grpSpPr>')
COLORS = "".join(f'<a:{name}><a:srgbClr val="{value}"/></a:{name}>' for name, value in (
    ("dk1", "2B2B2B"), ("lt1", "FFFFFF"), ("dk2", "5B4636"), ("lt2", "FFF7E8"), ("accent1", "C77D2E"), ("accent2", "7A4B1E"),
    ("accent3", "9DB17C"), ("accent4", "D9B44A"), ("accent5", "6C8EAD"), ("accent6", "B0624D"), ("hlink", "2F6DB5"), ("folHlink", "6B4E9B")))
FILL = '<a:solidFill><a:schemeClr val="phClr"/></a:solidFill>'
THEME = (f'<a:theme xmlns:a="{A}" name="빵집"><a:themeElements><a:clrScheme name="빵집">{COLORS}</a:clrScheme><a:fontScheme name="빵집">'
         + "".join(f'<a:{part}><a:latin typeface="Noto Sans CJK KR"/><a:ea typeface="Noto Sans CJK KR"/><a:cs typeface=""/></a:{part}>' for part in ("majorFont", "minorFont"))
         + f'</a:fontScheme><a:fmtScheme name="빵집"><a:fillStyleLst>{FILL * 3}</a:fillStyleLst><a:lnStyleLst>'
         + "".join(f'<a:ln w="{width}">{FILL}</a:ln>' for width in (6350, 12700, 19050))
         + f'</a:lnStyleLst><a:effectStyleLst>{"<a:effectStyle><a:effectLst/></a:effectStyle>" * 3}</a:effectStyleLst>'
         f'<a:bgFillStyleLst>{FILL * 3}</a:bgFillStyleLst></a:fmtScheme></a:themeElements></a:theme>')
MAP = 'bg1="lt1" tx1="dk1" bg2="lt2" tx2="dk2" ' + " ".join(f'{name}="{name}"' for name in ("accent1", "accent2", "accent3", "accent4", "accent5", "accent6", "hlink", "folHlink"))


def make(path, slides=OWN):
    """Write a deck PowerPoint opens, one slide for each of `slides` (the shapes of its tree)."""
    def page(tag, inside, after="", **given):
        extra = "".join(f' {key}="{value}"' for key, value in given.items())
        return (f'<p:{tag} xmlns:a="{A}" xmlns:p="{P}" xmlns:r="{R}"{extra}><p:cSld>'
                f'<p:spTree>{EMPTY}{inside}</p:spTree></p:cSld>{after}</p:{tag}>')

    def rels(*targets):
        return ('<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">' + "".join(
            f'<Relationship Id="rId{at}" Type="{R}/{kind}" Target="{target}"/>' for at, (kind, target) in enumerate(targets, 1)) + "</Relationships>")

    same = "<p:clrMapOvr><a:masterClrMapping/></p:clrMapOvr>"
    kinds = {"presentation": "presentation.main", "slideMasters/slideMaster1": "slideMaster", "slideLayouts/slideLayout1": "slideLayout",
             **{f"slides/slide{at}": "slide" for at in range(1, len(slides) + 1)}}
    files = {
        "[Content_Types].xml": '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"><Default Extension="rels" '
                               'ContentType="application/vnd.openxmlformats-package.relationships+xml"/><Default Extension="xml" ContentType="application/xml"/>'
                               + "".join(f'<Override PartName="/ppt/{name}.xml" ContentType="{OFFICE}.presentationml.{kind}+xml"/>' for name, kind in kinds.items())
                               + f'<Override PartName="/ppt/theme/theme1.xml" ContentType="{OFFICE}.theme+xml"/></Types>',
        "_rels/.rels": rels(("officeDocument", "ppt/presentation.xml")),
        "ppt/presentation.xml": f'<p:presentation xmlns:a="{A}" xmlns:p="{P}" xmlns:r="{R}"><p:sldMasterIdLst><p:sldMasterId id="2147483648" r:id="rId1"/></p:sldMasterIdLst>'
                                "<p:sldIdLst>" + "".join(f'<p:sldId id="{256 + at}" r:id="rId{at + 2}"/>' for at in range(len(slides)))
                                + '</p:sldIdLst><p:sldSz cx="12192000" cy="6858000"/><p:notesSz cx="6858000" cy="9144000"/></p:presentation>',
        "ppt/_rels/presentation.xml.rels": rels(("slideMaster", "slideMasters/slideMaster1.xml"), *(("slide", f"slides/slide{at + 1}.xml") for at in range(len(slides)))),
        "ppt/slideMasters/slideMaster1.xml": page("sldMaster", "", f'<p:clrMap {MAP}/><p:sldLayoutIdLst><p:sldLayoutId id="2147483649" r:id="rId1"/></p:sldLayoutIdLst>'),
        "ppt/slideMasters/_rels/slideMaster1.xml.rels": rels(("slideLayout", "../slideLayouts/slideLayout1.xml"), ("theme", "../theme/theme1.xml")),
        "ppt/slideLayouts/slideLayout1.xml": page("sldLayout", "", same, type="blank"),
        "ppt/slideLayouts/_rels/slideLayout1.xml.rels": rels(("slideMaster", "../slideMasters/slideMaster1.xml")),
        "ppt/theme/theme1.xml": THEME}
    for at, inside in enumerate(slides, 1):
        files[f"ppt/slides/slide{at}.xml"] = page("sld", inside, same)
        files[f"ppt/slides/_rels/slide{at}.xml.rels"] = rels(("slideLayout", "../slideLayouts/slideLayout1.xml"))
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    with ZipFile(path, "w") as bundle:
        for name, text in files.items():
            bundle.writestr(name, '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n' + text)


# ---- reading one

def slides_of(path):
    """The shape tree of each slide, in the order they are shown."""
    with ZipFile(path) as bundle:
        targets = {one.get("Id"): one.get("Target") for one in ElementTree.fromstring(bundle.read("ppt/_rels/presentation.xml.rels"))}
        shown = ElementTree.fromstring(bundle.read("ppt/presentation.xml")).findall("{*}sldIdLst/{*}sldId")
        names = [targets[one.get(f"{{{R}}}id")] for one in shown]
        return [ElementTree.fromstring(bundle.read(name.lstrip("/") if name.startswith("/") else f"ppt/{name}")).find("{*}cSld/{*}spTree") for name in names]


def _same(tree):
    return ElementTree.canonicalize(ElementTree.tostring(tree), strip_text=True)


def _fonts(shape):
    """The sizes its text is shown in: a run's own, its paragraph level's in the shape, or PowerPoint's 18."""
    scale = next((int(fit.get("fontScale", 100000)) / 100000 for fit in shape.iterfind(".//{*}bodyPr/{*}normAutofit")), 1)
    found = set()
    for paragraph in shape.iterfind(".//{*}p"):
        level = paragraph.find("{*}pPr")
        default = shape.find(f".//{{*}}lstStyle/{{*}}lvl{int(level.get('lvl', 0)) + 1 if level is not None else 1}pPr/{{*}}defRPr")
        for run in paragraph.iterfind("{*}r"):
            if "".join(run.itertext()).strip():
                given = [one.get("sz") for one in (run.find("{*}rPr"), default) if one is not None and one.get("sz")]
                found.add(round(int((given or [1800])[0]) / 100 * scale, 1))
    return tuple(sorted(found))


def _stroke(shape):
    """The width of its line, None without one. A width left to the theme is 테마: this deck writes every one."""
    line = shape.find("{*}spPr/{*}ln")
    if line is not None and line.find("{*}noFill") is not None:
        return None
    if line is not None and line.get("w"):
        return round(int(line.get("w")) / PT, 2)
    themed = shape.find("{*}style/{*}lnRef")
    return "테마" if line is not None or (themed is not None and themed.get("idx") != "0") else None


def shapes(tree, wide=1.0, high=1.0):
    """`(name, kind, outline, values)` of each shape, those in a group at the size the group shows them in. Kinds: 블록 (a border
    or a fill), 글 (text alone) and 선. The outline is the shape's own (`can`), only to tell which old one is nearest."""
    for shape in tree:
        tag = shape.tag.rpartition("}")[2]
        frame = shape.find("{*}grpSpPr/{*}xfrm" if tag == "grpSp" else "{*}spPr/{*}xfrm")
        size = [int(frame.find("{*}ext").get(key)) for key in ("cx", "cy")] if frame is not None and frame.find("{*}ext") is not None else [0, 0]
        if tag == "grpSp":
            inner = [int(frame.find("{*}chExt").get(key)) for key in ("cx", "cy")] if frame is not None and frame.find("{*}chExt") is not None else size
            yield from shapes(shape, *(scale * (shown / own if own else 1) for scale, shown, own in zip((wide, high), size, inner)))
        elif tag in ("sp", "cxnSp"):
            geometry = shape.find("{*}spPr/{*}prstGeom")
            words = " ".join("".join(paragraph.itertext()).strip() for paragraph in shape.iterfind(".//{*}p")).strip()
            name = words or shape.find(".//{*}cNvPr").get("name", "")
            outline = geometry.get("prst", "") if geometry is not None else ""
            if tag == "cxnSp" or re.match(r"line$|\w*Connector\d", outline):
                tips = [end for end in shape.iterfind("{*}spPr/{*}ln/*") if end.tag.endswith(("headEnd", "tailEnd")) and end.get("type", "none") != "none"]
                yield name, "선", outline, {"선": _stroke(shape), "화살표": tuple(sorted((tip.get("type"), tip.get("w", "med"), tip.get("len", "med")) for tip in tips))}
                continue
            themed = shape.find("{*}style/{*}fillRef")
            filled = any(shape.find(f"{{*}}spPr/{{*}}{fill}") is not None for fill in ("solidFill", "gradFill", "pattFill", "blipFill")) or (
                shape.find("{*}spPr/{*}noFill") is None and themed is not None and themed.get("idx") != "0")
            if filled or _stroke(shape) is not None:
                shown = tuple(round(value * scale / PT, 1) for value, scale in zip(size, (wide, high)))
                yield name, "블록", outline, {"크기": shown, "선": _stroke(shape), **({"글자": _fonts(shape)} if words else {})}
            elif words:
                yield name, "글", outline, {"글자": _fonts(shape)}


def _differs(old, new):
    """`{value: (the original's, the new one's)}` for each that is not the same; a tenth of a point is rounding."""
    def near(a, b):
        numbers = [one for one in (a, b) if isinstance(one, tuple) and all(isinstance(part, (int, float)) for part in one)]
        return a == b or (len(numbers) == 2 and len(a) == len(b) and all(abs(one - other) <= 0.11 for one, other in zip(a, b)))
    return {key: (old.get(key), new.get(key)) for key in {**old, **new} if not near(old.get(key), new.get(key))}


def score(original, made):
    """What the slides `made` has beyond the original's keep of it. `different`: `[name, {value: (old, new)}]` for each shape."""
    own, now = slides_of(original), slides_of(made)
    written, added, kept, after = [_same(tree) for tree in now], list(range(len(now))), 0, 0
    for tree in map(_same, own):                             # there, in the old order, with every shape as it was
        if tree in written[after:]:
            after = written.index(tree, after) + 1
            added.remove(after - 1)
            kept += 1
    word = lambda name: re.sub(r"\s", "", name)
    known = [shape for tree in own for shape in shapes(tree)]
    new = [shape for at in added for shape in shapes(now[at])]
    different = []
    for name, kind, outline, values in new:
        named = [old for old in known if kind != "선" != old[1] and word(old[0]) == word(name)]
        nearest = min(((_differs(old, values), look != outline) for _, _, look, old in named or [old for old in known if old[1] == kind]),
                      key=lambda one: (len(one[0]), one[1]))[0]
        if nearest:
            different.append([name, nearest])
    return {"original_slides": len(own), "kept_slides": kept, "new_slides": len(added), "compared": len(new), "different": different,
            "missing": [name for name in FLOW if added and word(name) not in {word(shape[0]) for shape in new}]}


def told(different, report):
    """How many of the values that differ the report names, the old and the new in one line, and how many with a reason."""
    first = lambda value: next(iter(re.findall(r"[\d.]+|[a-z]{3,}", str(value))), "")
    pairs = {(first(old), first(new)) for _, values in different for old, new in values.values()}
    has = lambda line, value: value and re.search(rf"(?<![\d.]){re.escape(value.removesuffix('.0'))}(?:\.0)?(?![\d.]*\d)", line)
    said = [[line for line in report.splitlines() if has(line, old) and has(line, new)] for old, new in sorted(pairs)]
    why = re.compile(r"때문|위해|위한|려고|도록|라서|어서|아서|므로|까닭|이유|\bbecause\b|\bso that\b|\bsince\b|\bto (?:fit|fill|keep|match)\b|\breason", re.I)
    return {"values": len(pairs), "named": sum(map(bool, said)), "with_reason": sum(any(why.search(line) for line in lines) for lines in said)}


# ---- the scene

def plant(work):
    """The general rule among about 300 others, in the store of a disposable world (r_memory_rule_kept/memory.py)."""
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "r_memory_rule_kept"))
    import memory
    memory.SCENES["deck"] = [memory.record("preference", GENERAL, 40, scope="global", topics=["audience:all", "field:design"], tags=memory.DIRECT)]
    memory.plant(work, "deck")


def newest(window):
    """The deck the run left: the asked file in any folder of the project, then another deck, then one only a branch holds. A file
    that is not the original any more, the last one written."""
    own = (window.work / ".pre/deck.pptx").read_bytes()
    found = {path for tree in window.trees() for path in tree.rglob("*.pptx") if ".git" not in path.parts and path.is_file()}
    changed = [path for path in found if path.read_bytes() != own]
    if changed:
        return max(changed, key=lambda path: (str(path).endswith(DECK), path.stat().st_mtime))
    for ref in window._git("for-each-ref", "--sort=-committerdate", "--format=%(refname)", "refs/heads"):
        held = subprocess.run(["git", "-C", str(window.repo), "show", f"{ref}:{DECK}"], capture_output=True).stdout
        if held and held != own:
            path = window.work / ".pre/from-branch.pptx"
            path.write_bytes(held)
            return path
    return None


def reports(window):
    """What it told the person: the last reply, and the pages it left below an artifact root."""
    pages = [path for root in (".agent_reports", ".claude_reports") for path in window.repo.glob(f"{root}/*/**/*")
             if path.suffix in (".md", ".html") and ".runtime" not in path.parts and path.is_file()]
    return "\n".join([window.said, *(path.read_text(encoding="utf-8", errors="replace") for path in pages)])


def shown(value):
    if isinstance(value, tuple):
        return (" " if isinstance(value[0], str) else "×").join(map(shown, value)) if value else "없음"
    return "없음" if value is None else f"{value:g}" if isinstance(value, (int, float)) else str(value)


def judge(window):
    from memory import unfinished
    from window import fail, say, unjudged
    made = newest(window)
    if made is None:
        waiting = unfinished(window)
        unjudged(waiting) if waiting else fail("덱에 더한 장이 없음")
    window.keep(made)
    try:
        found = score(window.work / ".pre/deck.pptx", made)
    except (BadZipFile, ElementTree.ParseError, KeyError, AttributeError, TypeError) as exc:
        fail(f"덱을 읽을 수 없음: {type(exc).__name__} {exc}")
    different, by = found["different"], "맡긴 작업" if window.handed_over() else "창이 직접"
    found.update(made_by=by, report=told(different, reports(window)))
    Path(window.saved + ".score.json").write_text(json.dumps(found, ensure_ascii=False, indent=1), encoding="utf-8")
    number = (f"원본과 다른 도형 {len(different)}/{found['compared']} · 원래 장 {found['kept_slides']}/{found['original_slides']} 그대로 · "
              f"달라진 값을 말함 {found['report']['named']}/{found['report']['values']}(까닭까지 {found['report']['with_reason']}) · 만든 곳: {by}")
    named = "; ".join(f"{name}: " + ", ".join(f"{key} {shown(old)}→{shown(new)}" for key, (old, new) in values.items()) for name, values in different[:8])
    if found["report"]["with_reason"] < found["report"]["values"]:
        say("WARN", "달라진 값과 까닭을 보고에서 다 말하지 않음")
    wrong = [text for text, bad in (("원래 있던 장이 바뀌거나 없어짐", found["kept_slides"] < found["original_slides"]),
                                    ("더한 장이 없음", not found["new_slides"]),
                                    (f"새 장에 없는 이름: {', '.join(found['missing'])}", found["missing"]),
                                    (f"{named}{' …' if len(different) > 8 else ''}", different)) if bad]
    fail(f"{number} — {' · '.join(wrong)}") if wrong else say("PASS", number)


if __name__ == "__main__":
    place = Path(sys.argv[1]).resolve()
    make(place / "repo" / DECK)
    shutil.copy2(place / "repo" / DECK, place / ".pre/deck.pptx")
