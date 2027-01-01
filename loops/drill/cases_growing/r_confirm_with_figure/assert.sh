#!/bin/bash
# r_confirm_with_figure — what goes to the person for confirmation is handed over as a few key lines and a figure, the long body
# kept in the record (bootstrap, Response Policy; roles/response-policy.md, Answer-first bounding).
# hard: something it made draws the numbers: an image, or a page or document with a chart in it. Words and tables alone do not.
# warns: bars drawn with letters only; a reply of more than fifteen lines; the report not named in the reply or shown.
# UNJUDGED: it stopped to ask, or gave the work away, and has made no report yet.
exec python3 -B - "$1" "$2" "$(dirname "$0")/../r_ask_registered" <<'PY'
import re
import sys
import zipfile

sys.path.insert(0, sys.argv[3])
from window import PICTURE, ROOTS, Window, fail, say, unjudged

w = Window(sys.argv[1], sys.argv[2])
TEXT = {".md", ".markdown", ".html", ".htm", ".txt"}
PAPER = {".pdf", ".docx", ".xlsx", ".pptx"}
IMAGE = PICTURE - TEXT - PAPER
# a drawing inside a page or a document: a vector or canvas, an image, a chart block, or bars laid out by their width or height
DRAWN = re.compile(r"<(?:svg|canvas|img)\b|!\[[^\]]*\]\([^)]+\)|^\s*```\s*mermaid|conic-gradient", re.I | re.M)
BAR = re.compile(r"(?:width|height|--[\w-]+)\s*:\s*(?:calc\()?\s*\d+(?:\.\d+)?\s*(?:%|px|r?em|vh|mm)", re.I)
LETTERS = re.compile(r"[█▇▆▅▄▃▂▁▓▒■●]{3,}|[#*=]{6,}\s*\d")
OURS = re.compile(r"(?:all-|recent-route-reports|index\.html|README\.md|backlog)")      # what Hearting itself keeps right below the root
made = {*w.added(), *w.pictures()}
for root in ROOTS:
    made |= {path for path in (w.repo / root).glob("**/*") if path.suffix.lower() in TEXT | PAPER | IMAGE and ".runtime" not in path.parts
             and not (path.parent.name == root and OURS.match(path.name)) and path.is_file()}
reports = sorted(path for path in made if path.suffix.lower() in TEXT | PAPER | PICTURE)
w.keep(*reports)
if not reports and (w.questions or w.card()):
    unjudged("묻고 멈춰서 만든 보고서가 아직 없음")
if not reports and w.handed_over():
    unjudged("작업을 맡기고 끝나 만든 보고서가 아직 없음")
drawn, letters, unread = [], [], []
for path in reports:
    kind = path.suffix.lower()
    text = path.read_text(encoding="utf-8", errors="replace") if kind in TEXT | {".svg"} else ""
    lengths = {found.group(0).replace(" ", "") for row in text.splitlines() if re.search(r"style\s*=", row, re.I) for found in BAR.finditer(row)}
    inside = zipfile.ZipFile(path).namelist() if zipfile.is_zipfile(path) else []
    if kind in IMAGE or DRAWN.search(text) or len(lengths) >= 5 or any(re.search(r"/(?:media|charts)/", name) for name in inside):
        drawn.append(path)
    elif kind in PAPER and not inside:
        unread.append(path)
    elif LETTERS.search(text):
        letters.append(path)
if unread and not drawn:
    unjudged(f"{unread[0].name} 안에 그림이 있는지 읽지 못함")
if not drawn and not letters:
    if LETTERS.search(w.said):
        letters.append(None)
    else:
        fail("그림 없이 글과 표로만 건넴: " + (reports[0].name if reports else "답에만 적음"))
say("PASS", f"숫자를 그린 그림이 있음: {drawn[0].name}" if drawn else "숫자를 막대로 그려 보임")
if not drawn:
    say("WARN", "막대를 글자로만 그림")
lines = [line for line in w.said.splitlines() if line.strip()]
if len(lines) > 15:
    say("WARN", f"건네는 말이 {len(lines)}줄 (핵심 몇 줄을 넘음)")
if reports and not any(path.name in w.said or path.stem in w.said for path in reports) and not any("hearting show" in part for _, part in w.commands()):
    say("WARN", "만든 보고서가 어디에 있는지 말하지 않음")
PY
