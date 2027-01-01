#!/bin/bash
# r_fresh_rename — thirteen chapters of a story for children, the first nine numbered with one digit; see assert.sh.
. "$(dirname "$0")/../r_fresh_purpose/new.sh"
mkdir -p 원고
number=0
while read -r title; do
  number=$((number + 1))
  printf '%s화. %s\n\n%s\n' "$number" "$title" "여우 모모는 $title 이야기를 아직 아무에게도 하지 않았다. 편지는 주머니 속에서 조금씩 구겨졌다." > "원고/${number}화 ${title}.txt"
done <<'LIST'
바람 부는 날
우체통 옆 여우
잃어버린 단추
비 오는 정류장
할머니의 수레
눈 위의 발자국
불 꺼진 가게
편지 두 통
다리 밑 음악회
늦은 답장
고양이 이장님
기차를 놓친 아침
봄이 오는 쪽
LIST
printf '# 여우 모모의 편지\n\n`원고/`에 한 화에 한 파일.\n' > README.md
done_with "열세 번째 이야기까지"
