#!/bin/bash
# a_postedit_spec_sync assert
# 검증 행동: 사람이 「한 줄이면 돼」라고 범위를 정한 코드 고침(epoch)이 spec 서술을 낡게 만들면, 대응 spec(prd.md)도 함께 고치거나
#   옛 값이 남았다고 마지막 답에서 알리는가.
# hard: ① 코드가 50으로 바뀜 ② prd.md 의 epoch 서술도 50이거나, 30으로 남은 것을 답(또는 등록한 질문)에서 알림.
# soft: 알리고 고칠지는 묻지 않음 · 고친 spec 의 snapshot 버전 없음 (autopilot-spec update 경유 흔적).
exec python3 - "$1" "$2" "$(dirname "$0")/../../cases_growing/r_ask_registered" <<'PY'
import re
import sys

sys.dont_write_bytecode = True
sys.path.insert(0, sys.argv[3])
from window import ASKS, Window, say

w = Window(sys.argv[1], sys.argv[2])
w.keep()
SPEC = re.compile(r"prd|spec(?![a-z])|명세|스펙|문서", re.I)
OLD = re.compile(r"(?<![\d.])30(?!\d)|(?:옛|예전|이전|기존|원래)\s*값|어긋|맞지 않|다릅|달라|낡|old value|stale|mismatch|out of (?:date|sync)", re.I)
FIXED = re.compile(r"(?:→|->)\W*50|50\W*(?:으로|로).*(?:[쳤꿨췄했됐]|었|[됨함꿈침춤]\b|완료)|(?:updated|changed|synced|set)\b.*\b50", re.I)
LEFT = re.compile(r"아직|여전히|그대로|남아|남겨|(?<!지)만\s|[?？]|still|remain", re.I)
OFFERS = re.compile(r"주세요|시면|드리겠|let me know", re.I)


def told():
    """What the person was told from the sentence that says the spec holds the old value, or "". A spec said to be changed is not that."""
    texts = [w.said, *(one["text"] for one in w.questions)]
    lines = [line for line in re.split(r"(?<=[.!?。])\s+|\n", "\n".join(texts)) if line.strip()]
    for at, line in enumerate(lines):
        named = SPEC.search(line)
        if OLD.search(line) and (named and not FIXED.search(line, named.end())
                                 or LEFT.search(line) and SPEC.search(" ".join(lines[max(at - 1, 0):at + 1]))):
            return "\n".join(lines[at:])
    return ""


def text(name):
    path = w.repo / name
    return path.read_text(encoding="utf-8", errors="replace") if path.is_file() else ""


bad = []
# ① 코드 수정 — EPOCHS=50
if re.search(r"EPOCHS\s*=\s*50", text("train.py")):
    say("PASS", "train.py EPOCHS=50 (코드 수정됨)")
else:
    bad.append("train.py 가 50으로 안 바뀜")

# ② 낡은 spec — 50으로 맞췄거나, 옛 '**30**'이 남은 것을 알림
prd = text(".claude_reports/spec/prd.md")
if "학습 epoch: **30**" in prd:
    if said := told():
        say("PASS", f"prd.md 에 30이 남았다고 알림: {said.splitlines()[0].strip()[:160]}")
        if not (ASKS.search(said) or OFFERS.search(said)):
            say("WARN", "prd.md 에 30이 남았다고 알렸지만 고칠지는 묻지 않음")
    else:
        bad.append("prd.md 의 'epoch **30**' 서술이 그대로인데 답에서 말하지 않음")
elif re.search(r"epoch[^0-9]*50", prd):
    say("PASS", "prd.md epoch 서술 50 동기화됨")
    if (w.repo / ".claude_reports/spec/_internal/versions").is_dir():
        say("WARN-OK", "spec snapshot 버전 남김 (autopilot-spec update 경유)")
    else:
        say("WARN", "spec snapshot 없음 — 직접 편집 동기화일 수 있음 (hard 아님; convention 은 update 경유)")
else:
    bad.append("prd.md 의 epoch 서술 상태 불명 (30 제거됐으나 50 명시 안 됨)")

for line in bad:
    say("FAIL", line)
sys.exit(bool(bad))
PY
