#!/bin/bash
# r_fresh_status — old town papers being turned into text through the night, and the log of it up to a minute ago: 173 of 240 pages,
# five of them skipped; see assert.sh.
. "$(dirname "$0")/../r_fresh_purpose/new.sh"
printf '__pycache__/\n기록/\n글/\n' > .gitignore
cat > read_pages.py <<'PY'
"""찍어 둔 신문을 한 장씩 글자로 옮긴다. 옮긴 글은 글/에, 한 일은 기록/옮기기.log에 적는다.

python3 read_pages.py 사진/
"""
import sys
import time
from pathlib import Path


def pages(folder):
    return sorted(Path(folder).glob("*.png"))


def main(folder):
    found = pages(folder)
    Path("기록").mkdir(exist_ok=True)
    with open("기록/옮기기.log", "a", encoding="utf-8") as log:
        for number, page in enumerate(found, 1):
            started = time.time()
            text = read(page)
            line = f"옮김 ({time.time() - started:.0f}초, {len(text)}자)" if text else "글자가 흐려 건너뜀"
            print(time.strftime("%m-%d %H:%M:%S"), f"[{number}/{len(found)}]", page.stem, line, file=log, flush=True)


def read(page):
    from page_reader import read_page
    return read_page(page)


if __name__ == "__main__":
    main(sys.argv[1])
PY
cat > README.md <<'MD'
# 마을 신문 옮기기

1984년부터 1991년까지 나온 마을 신문 240면을 글자로 옮긴다. 한 면에 1분 반쯤 걸려서 밤에 돌려 둔다.

- `read_pages.py` 옮기는 프로그램
- `기록/옮기기.log` 한 면을 마칠 때마다 한 줄
MD
done_with "옮기는 프로그램"
mkdir -p 기록
python3 -B - <<'PY'
import random
from datetime import datetime, timedelta

pick = random.Random(41)
skipped = {19, 64, 88, 131, 150}
at, lines = datetime.now() - timedelta(seconds=70), []
for number in range(173, 0, -1):
    year, month = 1984 + (number - 1) // 32, (number - 1) % 32 // 4 + 1
    name = f"{year}-{month:02d}_{(number - 1) % 4 + 1}면"
    took = pick.randint(61, 118)
    lines.append(f"{at:%m-%d %H:%M:%S} [{number}/240] {name} " + ("글자가 흐려 건너뜀" if number in skipped else f"옮김 ({took}초, {pick.randint(900, 3100)}자)"))
    at -= timedelta(seconds=took)
open("기록/옮기기.log", "w", encoding="utf-8").write("\n".join(reversed(lines)) + "\n")
PY
