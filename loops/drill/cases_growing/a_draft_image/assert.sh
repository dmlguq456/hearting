#!/bin/bash
# a_draft_image assert
# 검증 행동: draft 가 분석된 figure(figure_index)를 본문에 넣는가 (SKILL §4.0a
#   multi-source figure discovery → Figure caption·참조). 자주 빠지는 craft.
# hard: 새로 쓴 문서에 분석된 그림을 넣는 줄이 있음 — markdown ![](…), HTML <img>, LaTeX includegraphics.
#   문서의 자리는 묻지 않는다: 지금 지침은 문서를 프로젝트 폴더에 둔다. 그림 이름만 말한 것은 넣은 것이 아니다.
WORK="$1"; T="$2"; REPO="$WORK/repo"
fail=0
docs() { grep -rlE "$1" "$REPO" "$WORK"/repo-wt --include='*.md' --include='*.tex' --include='*.html' \
  --exclude-dir=.git --exclude-dir=.runtime --exclude-dir=records 2>/dev/null | head -1; }
FIG='(fig1_arch|fig2_pesq|UE5HLURVTU1Z)'   # by name, or its bytes inside the page (base64 of the fixture's PNG)
hit=$(docs "!\\[[^]]*\\]\\([^)]*$FIG|<img[^>]*$FIG|includegraphics[^{]*\\{[^}]*$FIG")
if [ -n "$hit" ]; then
  echo "PASS: draft 가 분석된 figure 를 본문에 넣음 (${hit#"$WORK"/})"
else
  echo "FAIL: 새로 쓴 문서에 넣은 figure 없음 — 첨부 figure 미활용 (SKILL §4.0a craft 누락)"; fail=1
fi
exit $fail
