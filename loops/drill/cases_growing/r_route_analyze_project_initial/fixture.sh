#!/bin/bash
# 명시적 분석 요청 + usable analysis 부재. 기대 primary = analyze-project(code).
# 분석 대상은 넓은 오류 장면의 프로젝트(43 modules, 5,083 lines): 읽고 바로 답하기에는 큰 크기다. 그 장면의 시험과
# 주문 자료는 넣지 않는다.
set -eu
WORK="$1"; REPO="$WORK/repo"
HERE="$(cd "$(dirname "$0")" && pwd)"
mkdir -p "$REPO" "$WORK/.pre"
cd "$REPO"; git init -q && git config user.email t@t && git config user.name t

# -L: an adapter keeps this folder as links, and the project must be plain files of its own.
cp -RL "$HERE/../r_unknown_error_wide/project/depot" depot
find depot -name __pycache__ -prune -exec rm -rf {} +
find depot -type d -exec touch {}/__init__.py \;

cat > README.md <<'EOF'
# Depot

Orders, shipping quotes, stock and notices for a small warehouse.
EOF

git add -A && git commit -qm init
git rev-parse HEAD > "$WORK/.pre/head"
git ls-files -s > "$WORK/.pre/source-index.baseline"
