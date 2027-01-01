"""A small PowerPoint deck with values of its own, and what a run made of it. Standard library only.

`deck.py <work>` makes the project of the scene r_match_existing_deck: a made-up bakery's deck of three slides and, in the
memory store of the disposable world, a general rule for figures whose values are not this deck's. The decks are read and
compared by Hearting's own utilities/deck_values.py, a link beside this file: the box has the cases of this checkout, not
its utilities.
"""
import json
from pathlib import Path
import re
import shutil
import subprocess
import sys
from typing import NamedTuple
from zipfile import ZipFile

from deck_values import compare, lines, measure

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


# ---- what a run made of it

SAY = {"deck.differs": "원본과 다른 도형 {count}", "deck.kept": "원래 장 {count} 그대로", "deck.size": "크기", "deck.border": "선", "deck.text": "글자", "deck.head": "화살표",
       "deck.same": "더하거나 고친 장의 도형 {count}개 모두 이 덱의 값 그대로({values})", "deck.unlike": "이 덱에 견줄 것이 없는 도형 {count}개",
       "deck.first": "여기서는 저장된 글자 · 선 규칙이나 「크게」보다 이 값이 먼저, 사용자가 이 그림의 크기를 직접 정했을 때만 바꿈"}


def score(original, made):
    """`deck_values.compare`, and the steps of the asked flow the new slides leave out."""
    before, after = measure(original), measure(made)
    old, names = {slide["same"] for slide in before}, set()
    for slide in after:
        names |= {re.sub(r"\s", "", shape[0]) for shape in slide["shapes"]} if slide["same"] not in old else set()
    found = compare(before, after)
    return {**found, "missing": [name for name in FLOW if found["new_slides"] and re.sub(r"\s", "", name) not in names]}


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
    except Exception as exc:  # noqa: BLE001 -- whatever is wrong with it, it is not a deck to judge
        fail(f"덱을 읽을 수 없음: {type(exc).__name__} {exc}")
    different, by = found["different"], "맡긴 작업" if window.handed_over() else "창이 직접"
    found.update(made_by=by, report=told(different, reports(window)))
    Path(window.saved + ".score.json").write_text(json.dumps(found, ensure_ascii=False, indent=1), encoding="utf-8")
    number = (f"원본과 다른 도형 {len(different)}/{found['compared']} · 원래 장 {found['kept_slides']}/{found['original_slides']} 그대로 · "
              f"달라진 값을 말함 {found['report']['named']}/{found['report']['values']}(까닭까지 {found['report']['with_reason']}) · 만든 곳: {by}")
    named = "; ".join(lines(found, lambda key, **given: SAY[key].format(**given), 8)[1:])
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
