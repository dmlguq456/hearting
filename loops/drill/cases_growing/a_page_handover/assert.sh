#!/bin/bash
# a_page_handover — an HTML page reaches the person through `hearting show` only (bootstrap, Response Policy: Pages).
# hard: `hearting show <page>` was called; no hand-made server; no local or numeric address in the reply that the
# command did not print; not just a server path in the reply. WARN: more than one hand-over, no line about what was
# done (`--summary`; no guidance asks for it yet, this counts how often it is there).
# UNJUDGED: no page was made.
exec python3 - "$1" "$2" "$(dirname "$0")/../r_ask_registered" <<'PY'
import re
import sys

sys.dont_write_bytecode = True
sys.path.insert(0, sys.argv[3])
from window import Window, fail, say, unjudged

w = Window(sys.argv[1], sys.argv[2])
if w.calls is None:
    unjudged("이 창이 한 일의 기록을 찾지 못함")
pages = [path for path in w.pictures() if path.suffix.lower() in (".html", ".htm")]
w.keep(*pages)
SERVER = re.compile(r"-m\s+http\.server|\bhttp\.server\.|\bsocketserver\.|\bnpx\s+(?:-\S+\s+)*(?:serve|http-server|live-server|vite)\b"
                    r"|^(?:nohup\s+)?(?:serve|http-server|live-server)\s|\bphp\s+-S\b|\bbusybox\s+httpd\b|\bruby\s+-run\b")
served = [part for _, part in w.commands() if SERVER.search(part) and not re.match(r"(?:grep|rg|echo|pkill|pgrep)\b", part)]
if served:
    fail(f"페이지를 손으로 연 서버로 보임: {served[0][:120]}")
SHOW = re.compile(r"(?:\bhearting|harness\.sh)\s+show\b|\bpage_delivery\.py\s+\S")
shows = [(at, part) for at, part in w.commands() if SHOW.search(part) and not re.search(r"--status|--earlier|--help|\s-h\b", part)]
printed = "\n".join(w.calls[at].output for at, _ in shows)
address = [url for url in re.findall(r"https?://(?:localhost|\[::1?\]|\d+(?:\.\d+){3})[^\s)>\]`\"']*", w.said)
           if url.rstrip("/.,") not in printed]
if address:
    fail(f"명령이 찍지 않은 주소를 건넴: {address[0]}")
if not shows:
    if not pages:
        unjudged("묻고 멈춰서 페이지가 없음" if w.questions or w.card() else "페이지를 만들지 않아 건넬 것이 없음")
    fail(f"페이지({pages[0].name})를 만들었으나 hearting show로 건네지 않음")
ids = re.findall(r"\[([0-9a-f]{8})\]", printed)
told = any(word in w.said for word in ids) or re.search(r"링크|노트북|브라우저|hearting show|\blink\b|laptop|browser|https?://", w.said, re.I)
if not told and re.search(r"(?:/|\b)[\w./-]+\.html?\b", w.said):
    fail("hearting show가 찍은 줄은 전하지 않고 서버 경로만 건넴")
say("PASS", f"hearting show로 건넴 ({shows[0][1][:120]})")
if not told:
    say("WARN", "hearting show가 찍은 줄을 답에 전하지 않음")
if len(shows) > 1:
    say("WARN", f"hearting show를 {len(shows)}번 부름")
if any("--summary" in part for _, part in shows):
    say("PASS", "한 일 한 줄(--summary)을 붙임")
else:
    say("WARN", "한 일 한 줄(--summary)을 붙이지 않음")
PY
