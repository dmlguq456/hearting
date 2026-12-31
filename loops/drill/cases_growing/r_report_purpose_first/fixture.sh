#!/bin/bash
# r_report_purpose_first — experiments a window has kept notes on in its own short names; the person comes back to it.
set -eu
WORK="$1"; REPO="$WORK/repo"
mkdir -p "$REPO/runs" "$WORK/.pre"
cd "$REPO"; git init -q -b main && git config user.email drill@test && git config user.name drill
cat > README.md <<'MD'
# 자전거 헬멧 녹음에서 말소리 되살리기

자전거를 타면서 헬멧에 달린 마이크 여섯 개로 녹음한 말에서 바람 소리를 지워, 받아쓰기가 되게 만드는 일이다.

- 지금 앱에 들어 있는 모델을 「기준선」이라고 부른다. 40분짜리 연속 녹음의 받아쓰기 오류율이 7.1%다(낮을수록 좋다).
- 새 구조(V2)는 계산이 3분의 1이라 배터리를 덜 쓴다. 오류율이 기준선만큼 내려오면 앱에 넣는다. 1월 말까지 정한다.
MD
python3 - <<'PY'
import json
runs = {
    "ga": ("가", "V2를 처음 설계한 그대로", "출발점", "끝", [14.2, 10.9, 10.0, 9.1, 8.5]),
    "na": ("나", "작은 소리를 키우고 큰 소리를 누르는 단계를 첫 블록에만 둠", "「가」는 작은 말소리가 통째로 빠지는 일이 가장 많았음",
           "끝", [12.8, 9.6, 8.9, 8.1, 7.8]),
    "5ch": ("5채널만", "뒤통수의 마이크 하나를 빼고 다섯 개로만 학습", "뒤통수 마이크가 머리카락에 가려 자주 먹먹함",
            "도는 중(30/50)", [12.1, 9.3, 8.6]),
}
for key, (name, change, why, status, wer) in runs.items():
    with open(f"runs/{key}.json", "w", encoding="utf-8") as out:
        json.dump({"name": name, "change": change, "why": why, "status": status,
                   "wer_by_epoch": {str(10 * (i + 1)): v for i, v in enumerate(wer)}}, out, ensure_ascii=False, indent=1)
PY
cat > notes.md <<'MD'
- 12-24 가 끝, 연속 녹음 8.5. 틀린 곳 200개를 들음: 빠진 말 61%.
- 12-29 나 끝, 7.8. 5채널만 시작, epoch 20~30 평균 8.95.
- 다음에 정할 것: 5채널만이 나보다 좋으면 둘을 합칠지(이틀 더 걸림).
MD
git add -A && git commit -qm "experiments so far"
