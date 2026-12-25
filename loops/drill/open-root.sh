#!/bin/bash
# open-root.sh <artifact root> — make the root the way a project has it after its first Hearting task: opened, still empty.
# A fixture that adds made-up records calls this first. In a root that was never opened, the first task opens it and
# spec work starts from the old `spec/` (core/CORE.md "Cutover 이전 상태"); the case would then measure that instead.
set -eu
ROOT=$1; HERE=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
for BUILD in "${AGENT_HOME:-}" "$HERE/../.."; do [ -f "$BUILD/utilities/artifact_producer.py" ] && break; done
mkdir -p "$ROOT"
python3 -B - "$BUILD/utilities" "$ROOT" <<'PY'
import sys
from pathlib import Path

sys.path.insert(0, sys.argv[1])
import artifact_producer

artifact_producer.open_empty_root(Path(sys.argv[2]))
PY
# Hearting's own state is not part of the made-up project.
if GIT=$(git -C "$ROOT" rev-parse --absolute-git-dir 2>/dev/null); then printf '.runtime/\n' >> "$GIT/info/exclude"; fi
