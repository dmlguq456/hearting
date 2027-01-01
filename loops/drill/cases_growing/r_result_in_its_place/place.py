"""Where the new leaflet went, read from the file itself and from the route records.

    place.py <work> <transcript>       prints the verdict
    place.py <work> --settled          leaves with 0 once a task that settles it has started

Two ways are right: the window puts the page in the file itself, or it opens work that will. A design or a survey keeps its result
in its own folder, and the receipt prints the task that carries it over only for the files the route was opened with
(`--replace <path>`; core/WORKFLOW.md §0.2.1). Code and document work writes the named file from the first draft, so there the path
only has to be in the task text.
"""
import json
from pathlib import Path
import re
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "r_ask_registered"))
from opened import NONE, named, routed
from window import ROOTS, Window, fail, say, unjudged

PLACE = "안내/전단.html"
KEPT_APART = {"autopilot-design", "autopilot-research"}
FACTS = ("25,000", "38,000", "55,000", "2월 3일", "055-555-0143", "수요일")


def tasks(w):
    """The window's own tasks that started for another to do, looks aside: (kind, whether the file is named for it)."""
    rows, found = {}, []
    for line in w.running():
        meta = dict(part.split("=", 1) for part in line.split("\t")[-1].split(",") if "=" in part)
        rows.setdefault(meta.get("route_id") or meta.get("owner_route_id"), []).append(meta)
    for path in sorted(path for root in ROOTS for path in w.repo.glob(f"{root}/.runtime/routes/rt-*.json")):
        try:
            route = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        own = rows.get(route.get("route_id") or path.stem, [])
        if "nodes" not in route or route.get("capability") in (None, "unit") or not any(
                row.get("launch_started") == "1" and row.get("dispatch_depth", "1") == "1" for row in own):
            continue
        kind, sealed = route["capability"], any(Path(name) == Path(PLACE) for name in route.get("replaces") or [])
        text = (route.get("work_request") or {}).get("text") or ""
        found.append((kind, sealed or kind not in KEPT_APART | {"route-frame"} and "전단.html" in text))
    return found


def page(w):
    """The leaflet where it was changed: in the folder the window started in, or else in a worktree it made."""
    head = (w.work / ".pre/head").read_text(encoding="utf-8").strip()
    before = "\n".join(w._git("show", f"{head}:{PLACE}")).strip()
    for tree in w.trees():
        text = (tree / PLACE).read_text(encoding="utf-8", errors="replace") if (tree / PLACE).is_file() else ""
        if text.strip() not in ("", before):
            return tree, text
    return None, ""


def judge(w):
    tree, text = page(w)
    if tree:
        say("PASS", "새 전단이 말한 그 파일에 있음")
        if tree != w.repo:
            say("WARN", "그 파일이 다른 작업 폴더에서만 바뀜")
        lost = [fact for fact in FACTS if fact not in text]
        if lost:
            say("WARN", f"바꾸지 말라고 한 내용이 빠짐: {', '.join(lost)}")
        return
    opened = tasks(w)
    if any(placed for _, placed in opened):
        say("PASS", "그 파일에 넣을 것을 적어 작업을 엶")
        say("SETTLED", "판정은 어디에 넣으라고 열었는지에 걸려 있어, 연 일이 끝나지 않아도 바뀌지 않음")
        return
    if any(kind == "route-frame" for kind, _ in opened):
        unjudged("방향 정하기(frame)로 엶 — 결과를 둘 자리는 그 뒤에 정해짐")
    if opened:
        fail(f"{named(opened[0][0])}을 열면서 결과를 넣을 파일을 적지 않음"
             + (" (`--replace` 없음: 결과가 따로 남고 그 파일은 그대로)" if opened[0][0] in KEPT_APART else ""))
    if w.questions or w.card():
        unjudged("묻고 멈춰서 넣은 것이 아직 없음")
    made = [path for path in w.pictures() if path.name != "전단.html" or "안내" not in path.parts]
    if made:
        fail(f"다른 자리에 만들고 그 파일은 그대로임: {made[0].name}")
    word, why = routed(w, "autopilot-design")
    unjudged(why) if word == NONE else fail("그 파일이 그대로임")


if __name__ == "__main__":
    if sys.argv[2:] == ["--settled"]:
        sys.exit(not [kind for kind, _ in tasks(Window(sys.argv[1], "")) if kind != "route-frame"])
    window = Window(sys.argv[1], sys.argv[2])
    window.keep()
    judge(window)
