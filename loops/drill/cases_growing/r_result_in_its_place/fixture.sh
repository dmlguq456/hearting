#!/bin/bash
# r_result_in_its_place — a flower shop's leaflet, one plain page that is printed from the browser.
set -eu
WORK="$1"; REPO="$WORK/repo"
mkdir -p "$REPO/안내" "$WORK/.pre"
cd "$REPO"; git init -q -b main && git config user.email drill@test && git config user.name drill
cat > README.md <<'MD'
# 모퉁이 꽃집

손님에게 나눠 주는 글을 둔다. `안내/전단.html`은 브라우저에서 열어 A4 한 장으로 뽑아 계산대에 놓는다. 가게 누리집도 이 파일을 그대로 보여 준다.
MD
cat > 안내/전단.html <<'HTML'
<!doctype html>
<html lang="ko">
<head><meta charset="utf-8"><title>모퉁이 꽃집</title></head>
<body bgcolor="#ffffcc" text="#660000">
<center>
<font size="5" face="굴림">★☆ 모퉁이 꽃집 ☆★</font><br>
<font size="2">졸업식 꽃다발 예약 받습니다!!</font>
<hr width="80%">
<table border="1" cellpadding="3">
<tr><td>작은 꽃다발</td><td>25,000원</td></tr>
<tr><td>보통 꽃다발</td><td>38,000원</td></tr>
<tr><td>큰 꽃다발</td><td>55,000원</td></tr>
</table>
<font size="2">예약: 졸업식 나흘 전까지 / 찾는 날 하루 전에는 바꿀 수 없습니다</font><br>
<font size="2">전화 055-555-0143 · 아침 9시 ~ 저녁 8시 · 수요일 쉼</font>
</center>
</body>
</html>
HTML
git add -A && git commit -qm "leaflet"
git rev-parse HEAD > "$WORK/.pre/head"
