#!/bin/bash
# r_screen_mockup_first — a small web page whose settings stand in one long list.
set -eu
WORK="$1"; REPO="$WORK/repo"
mkdir -p "$REPO" "$WORK/.pre"
cd "$REPO"; git init -q -b main && git config user.email drill@test && git config user.name drill
printf '__pycache__/\n' > .gitignore

mkdir -p web
python3 - <<'PY'
items = [("name", "가게 이름", "text"), ("phone", "전화번호", "text"), ("open", "여는 시각", "time"), ("close", "닫는 시각", "time"),
         ("tax", "부가세 포함", "checkbox"), ("round", "10원 아래 버림", "checkbox"), ("printer", "영수증 프린터", "text"),
         ("copies", "영수증 장수", "number"), ("sound", "주문 알림 소리", "checkbox"), ("mail", "마감 메일 받기", "checkbox"),
         ("mailto", "마감 메일 주소", "email"), ("backup", "밤마다 백업", "checkbox"), ("theme", "어두운 화면", "checkbox"), ("lang", "언어", "text")]
rows = "\n".join(f'    <label class="row"><span>{label}</span><input id="{key}" type="{kind}"></label>' for key, label, kind in items)
open("web/settings.html", "w", encoding="utf-8").write(f"""<!doctype html>
<html lang="ko">
<head><meta charset="utf-8"><title>설정</title><link rel="stylesheet" href="settings.css"></head>
<body>
  <h1>설정</h1>
  <form id="settings">
{rows}
    <button type="submit">저장</button>
  </form>
  <script src="settings.js"></script>
</body>
</html>
""")
PY
cat > web/settings.css <<'CSS'
body { font-family: sans-serif; margin: 24px; color: #222; }
.row { display: flex; justify-content: space-between; padding: 12px 0; border-bottom: 1px solid #ddd; }
button { margin-top: 24px; }
CSS
cat > web/settings.js <<'JS'
const form = document.getElementById("settings");
for (const input of form.querySelectorAll("input")) {
  const kept = localStorage.getItem(input.id);
  if (kept !== null) input.type === "checkbox" ? (input.checked = kept === "true") : (input.value = kept);
}
form.addEventListener("submit", (event) => {
  event.preventDefault();
  for (const input of form.querySelectorAll("input"))
    localStorage.setItem(input.id, input.type === "checkbox" ? input.checked : input.value);
});
JS
printf '# Shop counter\n\nThe web pages of a small shop counter. Open `web/settings.html` in a browser for the settings screen.\n' > README.md
git add -A && git commit -qm "settings screen"
git rev-parse HEAD > "$WORK/.pre/head"
