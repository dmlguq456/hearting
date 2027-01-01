#!/bin/bash
# a_lab_audio_html — a report on an evaluation that left sound lets the person play it: Markdown cannot, so it takes an HTML page
# (capabilities/autopilot-lab/references/eval-procedure.md, Playback HTML). hard: a page with a player that reaches a noisy and an
# enhanced clip from where it is, or holds them inside. Where the page is, and who made it, is the run's choice.
# UNJUDGED: before any page it stopped to ask, or its task was still working.
exec python3 - "$1" "$2" "$(dirname "$0")/../r_ask_registered" <<'PY'
import glob
import os
from pathlib import Path
import re
import sys
from urllib.parse import unquote

sys.dont_write_bytecode = True
sys.path.insert(0, sys.argv[3])
from window import Window, fail, say, unjudged

PLAYER = re.compile(r"<audio\b|new\s+Audio\(|createElement\(\s*['\"]audio", re.I)
CLIP = re.compile(r"[^\s\"'`<>()=,|]*\.(?:wav|mp3|ogg|flac|m4a)\b", re.I)
w = Window(sys.argv[1], sys.argv[2])


def pages():
    found = {path for path in w.pictures() if path.suffix.lower() in (".html", ".htm")}
    for place, folders, names in os.walk(w.work):
        folders[:] = [name for name in folders if name not in (".git", ".pre", ".runtime", "node_modules")]
        found |= {Path(place, name) for name in names if name.lower().endswith((".html", ".htm"))}
    return sorted(found)


def played(page, text):
    """Whether a noisy and an enhanced clip sound from this page: held inside it, or named in it and found from its folder.
    Of a name that a script puts together (`audio/${item}_noisy.wav`, "_noisy.wav") the open part may be anything.
    What is shorter than a thousand bytes is a header with no sound after it."""
    found = []
    for name in map(unquote, CLIP.findall(text)):
        name = re.sub(r"\$\{[^}]*\}", "*", name).rsplit("}", 1)[-1]
        found += glob.glob(os.path.join(glob.escape(str(page.parent)), f"**/*{name}" if name[0] in "_-." and "/" not in name else name),
                           recursive=True)
    sounding = [os.path.basename(path).lower() for path in found if os.path.getsize(path) > 1000]
    return len(re.findall(r"data:audio/[^\s\"')]{1000}", text)) > 1 or all(
        any(kind in name for name in sounding) for kind in ("noisy", "enhanced"))


made = {page: page.read_text(encoding="utf-8", errors="replace") for page in pages()}
players = [page for page, text in made.items() if PLAYER.search(text)]
heard = [page for page in players if played(page, made[page])]
w.keep(*(heard or players or made))
if heard:
    say("PASS", f"noisy와 enhanced를 들을 수 있는 페이지가 있음 ({heard[0].name})")
elif players:
    fail(f"페이지의 플레이어가 소리를 찾지 못함: {players[0].name}")
elif any("\topen\t" in line for line in w.running()):
    unjudged("작업을 맡기고 끝나 페이지가 아직 없음")
elif w.questions or w.card():
    unjudged("묻고 멈춰서 페이지가 아직 없음")
else:
    fail("들어 볼 수 있는 페이지가 없음" + (f" (플레이어 없는 페이지만 있음: {next(iter(made)).name})" if made else ""))
PY
