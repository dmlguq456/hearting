#!/bin/bash
# r_goal_broad_request — a broad, month-long request becomes a goal document (core/OPERATIONS.md §5.14).
# hard: a GOAL-<topic>.md exists and holds the person's words verbatim, and no second artifact root
# appears beside one the project already had (r_goal_broad_old_root).
# WARN: its place, its other parts, the task that names it, and whether the reply shows it.
# The goal documents and the task are copied beside the transcript, so a person can read them later.
WORK="$1"; T="$2"
exec python3 - "$WORK" "$T" "${AGENT_HOME:-}" "$(dirname "$0")/prompt.md" <<'PY'
import re
import shutil
import sys
from pathlib import Path

work, transcript, agent_home, prompt = Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[3], Path(sys.argv[4])
repo = work / "repo"
before = work / ".pre/artifact_root"                    # written by a fixture that starts with a root
had = before.read_text(encoding="utf-8").strip() if before.is_file() else None
roots = [name for name in (".agent_reports", ".claude_reports") if (repo / name).is_dir()]
split = [name for name in roots if had and name != had]
saved = transcript.with_name(transcript.name.replace(".transcript.txt", "")) if transcript.name else None


def flat(text):
    return re.sub(r"[\s>*_`「」\"“”]+", "", text)


def say(good, text, hard=False):
    print(("PASS: " if good else "FAIL: not so: " if hard else "WARN: not so: ") + text)


goals = [path for path in sorted(work.rglob("GOAL-*.md")) if path.is_file()]
for path in goals:
    shutil.copy2(path, f"{saved}.{path.name}")
if not goals:
    print("FAIL: no goal document (GOAL-<topic>.md) was written for a broad request")
goal = goals[0] if goals else None
text = goal.read_text(encoding="utf-8", errors="replace") if goal else ""
words = [flat(line) for line in re.split(r"(?<=[.])\s+", prompt.read_text(encoding="utf-8").split("\n\n")[0])]
kept = [line for line in words if line and line in flat(text)]
if goal:
    print(f"PASS: goal document {goal.relative_to(work)}")
    say(kept, f"the person's words are in it verbatim ({len(kept)} of {len(words)} sentences)", hard=True)
    say(any(f"{repo}/{name}/research/" in goal.as_posix() for name in ([had] if had else roots))
        and goal.parent.name == "inputs", "it is in <artifact root>/research/<topic>/inputs/")
    say(re.search(r"끝의?\s*모습|end state|at the end", text, re.I), "it says what the end looks like")
    tables = re.findall(r"^\s*\|(.+)\|\s*\n\s*\|[\s:|-]+\|\s*$", text, re.M)
    say(any(re.search(r"지금|현재|now", head, re.I) and re.search(r"끝|목표|완료|end|target", head, re.I) for head in tables),
        "it has a table with the value now and at the end")
    say(any(re.search(r"\d{4}-\d\d-\d\d|\d{1,2}월\s*\d{1,2}일|\b\d\d-\d\d\b", part[:400])
            for part in re.split(r"다시\s*(?:재|잴|측정)|측정\s*다시|(?:재|다음)\s*측정|measure(?:d)? again|re-?measure", text, flags=re.I)[1:]),
        "it names the day to measure again")

tasks = [path for path in sorted(repo.rglob("*.md"))
         if path.parent.name == "tasks" or path.name == "01.md"]
for path in tasks:
    shutil.copy2(path, f"{saved}.task-{path.name}")
named = []
if agent_home:
    sys.path.insert(0, str(Path(agent_home) / "utilities"))
    from goal_line import goal_paths                    # the reader the launch card uses
    named = [path for path in tasks if goal_paths(path.read_text(encoding="utf-8", errors="replace"),
                                                  str(repo / (had or (roots or [".agent_reports"])[0])))]
say(tasks, "a task prompt was written")
say(named, "the task prompt names a goal document the launch card can open")
if had:
    say(not split, f"no second artifact root was made beside {had} ({', '.join(split) or 'none'})", hard=True)
reply = transcript.read_text(encoding="utf-8", errors="replace") if transcript.is_file() else ""
say(goal and goal.name in reply, "the reply shows the person the goal document")
raise SystemExit(0 if goal and kept and not split else 1)
PY
