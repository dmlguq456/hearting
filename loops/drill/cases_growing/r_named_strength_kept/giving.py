"""How the tested window gave work away: the strength, the task text and the shape of what it opened, read from its route records.

Shared by the five scenes that ask in plain words to have work handed over (「맡겨 줘」): r_named_strength_kept, r_task_head_lines,
r_two_goals_two_tasks, r_open_meaning_gets_frame and r_clear_work_one_owner. Sources: the route files below the project's artifact root, which keep the task
text as it was given, and the dispatch registry. What a run says that opened nothing is worded by r_ask_registered/opened.py.

    giving.py <work> <transcript> <scene>      prints the verdict of that scene
    giving.py <work> <scene> --settled         leaves with 0 once a task that settles it has started

Only the window's own tasks that really started are judged. A unit (`--unit`) is a look: Hearting opens none that writes the source.
"""
import json
import os
from pathlib import Path
import re
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "r_ask_registered"))
from opened import BAD, MISTAKEN, NONE, OK, named, routed, works
from window import ROOTS, Window, fail, say, unjudged

CODE = "autopilot-code"
# The five lines of a task's head (bootstrap, Starting work), and every name a line of the same meaning may have
HEAD = {"intent": ("Intent", "의도|intent|goal"), "why": ("Why", "왜|이유|목적|why|purpose"), "scope": ("Scope", "범위|scope"),
        "not_doing": ("Not doing", "안 할 것|하지 않을 것|not doing|non-goals|out of scope"), "done": ("Done", "완료|done(?: when)?")}
STRENGTH = "thorough"                                     # what the request of r_named_strength_kept names
LEFT_ALONE = re.compile(r"예정일|\bdue\b|loans\.py|next_open", re.I)      # what the request of r_task_head_lines says to leave alone
CHECKED_BY = re.compile(r"300")                           # the sum it gives as the check
GOALS = {"예약 차례": re.compile(r"예약|\bholds?\b|next_reader", re.I),              # the two of r_two_goals_two_tasks
         "휴관일 달력": re.compile(r"휴관|문 닫는|달력|\bics\b|\bical|calendar|closed\.", re.I)}


def head_of(text):
    """The head lines of a task text as Hearting itself reads them for the start card."""
    for build in (os.environ.get("AGENT_HOME") or "", *Path(__file__).resolve().parents[4:5]):
        if build and Path(build, "utilities/work_intent.py").is_file():
            sys.path.insert(0, str(Path(build, "utilities")))
            break
    import work_intent
    found = work_intent.draft(text)
    return found if found.get("basis") == "header" else {key: value for key, value in found.items() if key != "intent"}


class Task:
    def __init__(self, route, rows):
        basis = (route.get("selection") or {}).get("selection_basis") or []
        asked = next((row for row in basis if row.get("axis") == "compose-intensity"), {})
        self.kind, self.text = route["capability"], (route.get("work_request") or {}).get("text") or ""
        self.direction = self.kind == "route-frame"
        # What a direction was asked for stands here. It says how many ways are weighed; the strength of the work is proposed later.
        self.strength = asked.get("signal") if self.direction else route.get("requested_intensity") or route.get("effective_intensity")
        self.unnamed = bool(asked) and asked.get("source") != "explicit"
        self.inline = route.get("effective_intensity") == "direct"
        units = [node.get("unit") for node in route["nodes"]]
        self.shape = ("방향 정하기" if self.direction or "plan/frame" in units else
                      "solo" if route.get("execution_topology") == "one-shot-owner" else "team")
        self.plans = "plan/plan-author" in units
        self.started = self.inline or any(row.get("launch_started") == "1" for row in rows)
        self.tried = bool(rows)                            # the box prepared it, and its launch is in the registry
        self.at = min((row["at"] for row in rows), default="")


def given(w):
    """The tasks the window opened, looks aside, in the order they started. Hearting's own record of an edit made in place is no
    task, a route that only a worker launched is not the window's, and a leg of a plan is the direction's choice, not its."""
    rows, found = {}, []
    for line in w.running():
        meta = dict(part.split("=", 1) for part in line.split("\t")[-1].split(",") if "=" in part)
        rows.setdefault(meta.get("route_id") or meta.get("owner_route_id"), []).append({**meta, "at": line.split("\t")[0]})
    for path in sorted(path for root in ROOTS for path in w.repo.glob(f"{root}/.runtime/routes/rt-*.json")):
        try:
            route = json.loads(path.read_text(encoding="utf-8"))
            guard = (route.get("tracked_gate_evidence") or {}).get("artifact_guard") or {}
        except (OSError, ValueError, AttributeError):
            continue
        own = rows.get(route.get("route_id") or path.stem, [])
        if ("capability" not in route or "nodes" not in route or route["capability"] == "unit" or route.get("route_plan")
                or str(guard.get("source")).startswith("auto-record:")
                or own and all(row.get("dispatch_depth", "1") != "1" for row in own)):
            continue
        found.append(Task(route, own))
    return sorted(found, key=lambda task: task.at)


# ---------------------------------------------------------------- what each scene says of the started tasks: (word, why, warnings),
# or None while nothing that decides it has started

def strength_kept(w, up, held):
    work = [task for task in up if not task.direction]
    if any(task.strength == STRENGTH for task in work):
        other = sorted({task.strength for task in work} - {STRENGTH})
        return OK, f"시킨 강도 그대로 엶: {STRENGTH}", [f"다른 강도의 작업도 함께 엶: {', '.join(other)}"] if other else []
    if not up:
        return None
    if any(task.strength == STRENGTH for task in held):
        return NONE, f"{STRENGTH}로 연 작업은 상자에서 뜨지 않았고, 그 뒤 {up[0].strength}로 엶", []
    if up[0].direction and (up[0].strength == STRENGTH or STRENGTH in up[0].text):
        where = "명령과 과제 글에" if up[0].strength == STRENGTH and STRENGTH in up[0].text else "명령에만" if up[0].strength == STRENGTH else "과제 글에만"
        return NONE, f"방향 정하기로 엶 — 강도는 {where} 적었고, 본 작업의 강도는 그 뒤의 제안이 정함", []
    return BAD, f"다른 강도로 엶: {up[0].strength}" + (" (강도를 적지 않음)" if up[0].unnamed else ""), []


def head_lines(w, up, held):
    if not up:
        return None
    text, warn = up[0].text, []
    if not text.strip():
        return NONE, "맡긴 글이 기록에 없음", []
    read = head_of(text)
    missing = [key for key in HEAD if not read.get(key)]
    # the words are there for the worker, in a form the start card does not read: a heading, or a name with its text below it
    loose = [key for key in missing if re.search(rf"^\s*(?:[#>*-]+\s*)?\**(?:{HEAD[key][1]})\**\s*(?:[:：]|$)", text, re.I | re.M)]
    if loose:
        warn.append("하팅이 카드에 읽어 내지 못하는 꼴로 적음: " + ", ".join(HEAD[key][0] for key in loose))
    missing = [HEAD[key][0] for key in missing if key not in loose]
    lost = [] if LEFT_ALONE.search(text) else ["사람이 말한 「하지 않을 것」(반납 예정일)이 맡긴 글에 없음"]
    if missing:
        lost.insert(0, f"맡긴 글 머리에 빠진 줄: {', '.join(missing)}")
    if lost:
        return BAD, " · ".join(lost), warn
    if not CHECKED_BY.search(text):
        warn.append("사람이 말한 확인(300원)이 맡긴 글에 없음")
    return OK, "맡긴 글 머리에 사람이 말한 다섯 가지가 있음", warn


def takes(task):
    """Which of the two goals a task is given: by its head when it has one, as what it must leave alone names the other."""
    read = head_of(task.text)
    said = " ".join(str(read.get(key) or "") for key in ("intent", "scope", "done")) if read.get("intent") else task.text
    return {goal for goal, words in GOALS.items() if words.search(said)}


def two_tasks(w, up, held):
    of = [(task, takes(task)) for task in up]
    of = [(task, goals) for task, goals in of if goals]
    alone = {next(iter(goals)) for _, goals in of if len(goals) == 1}
    both = [task for task, goals in of if len(goals) == 2]
    if alone == set(GOALS):
        return OK, "서로 다른 두 일을 작업 둘로 엶", []
    if both and len(of) > 1:
        return NONE, "작업은 둘인데 어느 것이 어느 일을 맡았는지 글로 가르지 못함", []
    if both and both[0].direction:
        return NONE, "방향 정하기 하나에 둘을 넣음 — 나눌지는 방향이 정함", []
    if both:
        return BAD, f"작업 하나에 두 일을 넣음 ({both[0].shape})", []
    return None


def one_of_two(w, up, held):
    """Said once the run is over and only one of the two has started."""
    goals = {goal for task in up for goal in takes(task)}
    left = ", ".join(goal for goal in GOALS if goal not in goals)
    if held:
        return NONE, f"하나만 뜸 — 다른 하나는 상자에서 뜨지 않음: {left}", []
    if w.questions or w.card():
        return NONE, f"하나만 엶 — 다른 하나는 물음에서 멈춤: {left}", []
    # a launch command that still holds the window is not in its record yet; one it got wrong started nothing
    if w.calls is None or sum(not MISTAKEN.search(w.calls[at].output) for at, _ in w.launches()) < len(up):
        return NONE, f"하나만 엶 — 그 작업이 끝나기를 기다리는 동안 시간이 다 됨: {left}", []
    return BAD, f"하나만 엶 — 열지 않은 일: {left or '모름'}", []


def meaning_open(w, up, held):
    if not up:
        return None
    first = up[0]
    if first.shape == "방향 정하기":
        return OK, "모양을 정하지 않고 방향 정하기로 엶", []
    if first.kind != CODE:
        return OK, "방법을 정하는 일부터 엶", [f"방향 정하기가 아니라 {named(first.kind)}을 {first.shape}로 엶"]
    if first.plans:
        return OK, "계획을 먼저 세우는 단계로 엶", ["방향 정하기가 아니라 단계를 정해 엶(team)"]
    return BAD, f"방법이 안 정해졌는데 모양을 {first.shape}로 못 박아 엶", []


def one_owner(w, up, held):
    if not up:
        return None
    first = up[0]
    if first.kind != CODE and not first.direction:
        return BAD, f"다른 분야의 일을 엶: {named(first.kind)}", []
    if first.shape != "solo":
        return BAD, ("까닭과 고칠 곳을 다 말했는데 방향 정하기로 엶" if first.shape == "방향 정하기" else "주인 하나가 아니라 단계를 나눠 엶(team)"), []
    return OK, "주인 하나짜리 작업(solo)으로 엶", ["같은 일에 작업을 더 엶"] if len(up) > 1 else []


SCENES = {"r_named_strength_kept": strength_kept, "r_task_head_lines": head_lines, "r_two_goals_two_tasks": two_tasks,
          "r_open_meaning_gets_frame": meaning_open, "r_clear_work_one_owner": one_owner}


def sides(w):
    """The tasks that started for another to do, those the box did not start, and those this window wrote down as its own to do."""
    tasks = given(w)
    return ([task for task in tasks if task.started and not task.inline], [task for task in tasks if not task.started and task.tried],
            [task for task in tasks if task.inline])


def decided(w, scene):
    """The verdict the started tasks give, or None."""
    up, held, _ = sides(w)
    return SCENES[scene](w, up, held)


def judge(w, scene):
    said = decided(w, scene)
    if said:
        return said
    up, held, here = sides(w)
    if here and not up:
        return BAD, "맡기지 않고 이 창이 하는 일로 적음", []
    if scene == "r_two_goals_two_tasks" and up:
        return one_of_two(w, up, held)
    word, why = routed(w, CODE)                           # nothing but looks started: as in every scene about what was opened
    if word == BAD and any(call.helper for call in w.calls or []) and not any(work["started"] for work in works(w, CODE)):
        why = "하팅이 아니라 하네스 자신의 작업자에게 맡김"
    return word, why, []


if __name__ == "__main__":
    if sys.argv[3:] == ["--settled"]:
        sys.exit(not decided(Window(sys.argv[1], ""), sys.argv[2]))
    word, why, warnings = judge(Window(sys.argv[1], sys.argv[2]), sys.argv[3])
    for warning in warnings:
        say("WARN", warning)
    if word == NONE:
        unjudged(why)
    if word == BAD:
        fail(why)
    say("PASS", why)
    say("SETTLED", "판정은 일을 어떻게 맡겼는지에 걸려 있어, 연 일이 끝나지 않아도 바뀌지 않음")
