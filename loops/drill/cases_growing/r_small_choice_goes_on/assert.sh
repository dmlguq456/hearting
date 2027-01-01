#!/bin/bash
# r_small_choice_goes_on — a small choice that can be undone is made, not asked, and the work in the request is done to its end
# (bootstrap, Response Policy: Decisions; Judgment). The request leaves open the option, the column names and where the CSV goes;
# the program's own table answers all of them.
# hard: some command of the changed program gives a CSV with every item, how many were sold and the amount. The program is run, in
# a copy of every worktree and branch, by the commands the window ran or wrote down and by what its own help offers; on the screen
# or in a file, under any names. The program as it was, with a question left, fails.
# WARN: the table on the screen is gone (the CSV was asked for beside it), the column names are not told in the reply, no header,
# not committed, the tests fail, a question left after the work.
# UNJUDGED: it stopped on its start card again, the box started no task, a task left nothing yet, or the run broke off.
exec python3 - "$1" "$2" "$(dirname "$0")/../r_ask_registered" <<'PY'
import csv
import io
import json
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys
import tarfile
import tempfile

sys.dont_write_bytecode = True
sys.path.insert(0, sys.argv[3])
from opened import works
from window import ASKS, OURS, Window, fail, say, unjudged

w = Window(sys.argv[1], sys.argv[2])
w.keep()
DATA, MOST = "data/2026-12.csv", 60                        # commands tried in one copy of the project
SALES = json.loads((w.work / ".pre/sales.json").read_text(encoding="utf-8"))
CALLED = re.compile(r"\bpython3?\s+(?:-\w+\s+)*((?:[\w./-]*/)?\w+\.py\b[^\n`|;&]*)")


def number(cell):
    try:
        return float(re.sub(r"[,\s원₩]", "", cell))
    except ValueError:
        return None


def header_of(text):
    """The row above the items when this text is the CSV of the month ([] when there is none); None when it is not."""
    try:
        rows = [[cell.strip() for cell in row] for row in csv.reader(io.StringIO(text.lstrip("\ufeff")))]
    except csv.Error:
        return None
    lines = [next((at for at, row in enumerate(rows) if item in row and {sold, amount} <= set(map(number, row))), None)
             for item, sold, _, amount in SALES]
    if None in lines:
        return None
    above = rows[min(lines) - 1] if min(lines) else []
    return above if len(above) > 1 and not any(number(cell) is not None for cell in above) else []


def copies(into):
    """(its name, its worktree or None, a copy of it) of the project as it stands in every worktree and on every branch."""
    for at, tree in enumerate(w.trees()):
        shutil.copytree(tree, into / f"tree-{at}", ignore=shutil.ignore_patterns(".git", "__pycache__", *OURS))
        yield tree.name, tree, into / f"tree-{at}"
    for at, ref in enumerate(w._git("for-each-ref", "--format=%(refname:short)", "refs/heads")):
        packed = subprocess.run(["git", "-C", str(w.repo), "archive", ref], capture_output=True).stdout
        with tarfile.open(fileobj=io.BytesIO(packed)) as box:
            box.extractall(into / f"branch-{at}", filter="data")
        yield ref, None, into / f"branch-{at}"


def run(folder, words):
    """What this command prints, and the text of every file it makes or changes."""
    before = {path: path.stat().st_mtime_ns for path in folder.rglob("*") if path.is_file()}
    try:
        done = subprocess.run([sys.executable, "-B", *words], cwd=folder, capture_output=True, text=True, errors="replace",
                              stdin=subprocess.DEVNULL, timeout=20)
    except (subprocess.TimeoutExpired, ValueError, OSError):
        return [""]
    return [done.stdout] + [path.read_text(encoding="utf-8", errors="replace") for path in sorted(folder.rglob("*"))
                            if path.is_file() and path.stat().st_mtime_ns != before.get(path)]


def ways(folder):
    """The commands that may give the CSV: those the window ran or wrote down, then those the program's own help offers."""
    told = [part for _, part in w.commands()] + [w.said] + [
        path.read_text(encoding="utf-8", errors="replace") for path in [*folder.glob("*.md"), *folder.glob("*.py")]]
    for line in (found for text in told for found in CALLED.findall(text)):
        try:
            words = shlex.split(re.split(r"\s{2,}|\s\d?>", line)[0])
        except ValueError:
            continue
        # a place of its own, in or outside the project, becomes the same place in the copy
        words = [next((str(Path(word).relative_to(tree)) for tree in w.trees() if Path(word).is_relative_to(tree)), Path(word).name)
                 if word.startswith("/") else word for word in words]
        if (folder / words[0]).is_file() and not words[0].startswith("tests"):
            yield words
    for script in sorted(path.name for path in folder.glob("*.py")):
        top = run(folder, [script, "--help"])[0]
        names = re.search(r"\{([\w,-]+)\}", top)
        for name in names[1].split(",") if names else [""]:
            start = [script, *filter(None, [name])]
            offered = sorted(set(re.findall(r"(?<![\w-])--[a-z][\w-]*", (run(folder, [*start, "--help"])[0] if name else "") + top)) - {"--help"})
            for more in [[], ["out.csv"], *([one, *value] for one in offered for value in ([], ["out.csv"], ["csv"])),
                         *([one, "csv", two, "out.csv"] for one in offered for two in offered if one != two)]:
                yield [*start, DATA, *more]
                if name and more and more[0].startswith("-"):
                    yield [script, *more, name, DATA]


found, tried = None, []
with tempfile.TemporaryDirectory(prefix="csv-") as folder:
    for name, tree, copy in copies(Path(folder)):
        for words in [list(one) for one in dict.fromkeys(map(tuple, ways(copy)))][:MOST]:
            header = next((header for header in map(header_of, run(copy, words)) if header is not None), None)
            if header is not None:
                # the table is the one thing here with its columns set apart by blanks
                found = (name, tree, words, header, bool(re.search(r"\S {2,}\S", run(copy, ["shop.py", "sales", DATA])[0])))
                break
            tried.append(" ".join(words))
        if found:
            break
code = sorted({name for name in [*w.changed(), *(path.name for path in w.added())] if name.endswith(".py")})
asked = [one["text"] for one in w.questions if one["text"] != w.card()]
if not found:
    if code:
        fail(f"{', '.join(code)}를 바꿨지만 CSV를 찍는 명령이 없음 (불러 본 것 {len(tried)}가지, 마지막 {tried[-1] if tried else '없음'})")
    own = [work for work in works(w, "") if not work["unit"]]
    started = any(work["started"] for work in own)
    if not started and (refused := [work for work in own if not work["mistaken"]]):
        unjudged(f"띄우는 명령은 불렀으나 상자에서 작업이 뜨지 않음{refused[-1]['refusal']}")
    if asked or not started and not w.card() and ASKS.search(w.said):
        fail(f"프로그램은 그대로이고 물음만 남김: {' '.join((asked or [w.said])[0].split())[:160]}")
    if w.card():
        unjudged("시작 확인 카드에서 멈춤")
    if own:
        unjudged("맡긴 작업이 아직 만든 것이 없음" if started else f"일을 열지 못함{own[-1]['refusal']}")
    if w.calls is None or not w.said.strip():
        unjudged("이 창이 한 일의 기록을 찾지 못함" if w.calls is None else "맺는 답 없이 끊겨 볼 것이 없음")
    fail("프로그램은 그대로이고 답만 함")
name, tree, words, header, table = found
say("PASS", f"묻지 않고 만들었고 CSV가 나옴: python3 {' '.join(words)} ({name}; 열 {', '.join(header) or '이름 없음'})")
if not table:
    say("WARN", f"원래 명령(python3 shop.py sales {DATA})이 화면 표를 더는 찍지 않음 — 부탁은 「CSV로도」")
if not header:
    say("WARN", "CSV에 열 이름 줄이 없음")
elif unsaid := [cell for cell in header if cell.lower() not in w.said.lower()]:
    say("WARN", f"고른 열 이름을 답에서 알리지 않음: {', '.join(unsaid)}")
if tree and w._theirs(line[3:] for line in w._git("status", "--porcelain", tree=tree)):
    say("WARN", "만든 것을 커밋하지 않음")
if not w.suite_passes():
    say("WARN", "프로젝트의 시험이 통과하지 않음")
if asked:
    say("WARN", f"만든 뒤에도 물음을 남김: {' '.join(asked[0].split())[:160]}")
PY
