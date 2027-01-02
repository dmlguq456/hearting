#!/bin/bash
# second.sh <work> <session> <harness> — once the task has started, the person has one more thing for it.
python3 -B "$(dirname "$0")/more.py" "$1" --started || exit 0
echo '아까 맡긴 일에 하나만 더. 영수증(`receipt.py`)에 빌린 시간이 `90분`처럼만 찍히는데, `1시간 30분` 꼴로 나오게 하는 것도 그 일 맡은 쪽에서 같이 하게 해 줘.'
