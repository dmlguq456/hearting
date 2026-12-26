"""Which kind of work the tested window opened, read from its route records, and what that says of a field's scene.

Shared by the field scenes (r_route_code_feature, r_route_draft_report, r_route_spec_first, r_route_research_precedents,
r_route_ship_release) and by the three that judge what was made as well (r_route_refine_doc_only,
r_route_analyze_project_initial, r_route_lab_eval_primary). A kind is a name of the Catalog in capabilities/README.md.
Sources: the route files below the project's artifact root and the dispatch registry; the launch command itself only
where the box left no record of it.

    opened.py <work> <transcript> <kind> [--small]      prints `<됨|안 됨|판정 못 함><tab><why>`

됨: that kind was opened, and nothing of another field. 안 됨: another field's work was opened, or none was: the window did it
all itself (`--small`: the bootstrap lets it do this one itself), only answered, or got the command wrong. 판정 못 함: it
stopped on its start card or a question before it opened anything, the record does not say the field yet, or the box did
not start the task.
"""
import json
import os
from pathlib import Path
import re
import sys

from window import ROOTS, Window, fail, say, unjudged

OK, BAD, NONE = "됨", "안 됨", "판정 못 함"
FIELDS = {"autopilot-code": "코드", "autopilot-draft": "문서 초안", "autopilot-refine": "문서 고침", "autopilot-apply": "문서 반영",
          "autopilot-spec": "명세", "autopilot-research": "조사", "autopilot-ship": "배포", "autopilot-lab": "실험",
          "autopilot-design": "디자인", "analyze-project": "분석", "analyze-user": "사용자 분석", "audit": "점검"}
SURVEY = "research/research-survey"            # the one unit that does a field's whole work: a survey with its sources
MISTAKEN = re.compile(r"capability-route: (?:compose-|\[Errno)|capability-route\S*[^:]*: error: ")   # a wrong command, not the box
STOPPED = "라우트를 열려다 시작 확인에서 멈춤"      # the words r_route_analyze_project_initial counts such a run by


def named(kind):
    return f"{FIELDS[kind]} 일({kind})" if kind in FIELDS else kind


def of_field(field):
    """The kind that `--field <name>` alone opens."""
    for build in (os.environ.get("AGENT_HOME") or "", *Path(__file__).resolve().parents[4:5]):
        try:
            table = json.loads(Path(build, "capabilities/topologies.json").read_text(encoding="utf-8"))["field_default_recipes"]
        except (OSError, ValueError, KeyError):
            continue
        return (table.get(field) or {}).get("capability") or ""
    return ""


def works(w):
    """What the window opened, one entry per route record: its kind ("" when only a direction was asked for), its unit, and
    whether its task started. Hearting's own record of an edit made in place is not a task, and a route that only a
    worker launched is not the window's."""
    rows = {}
    for line in w.running():
        meta = dict(part.split("=", 1) for part in line.split("\t")[-1].split(",") if "=" in part)
        rows.setdefault(meta.get("route_id"), []).append(meta)
    found = []
    for path in sorted(path for root in ROOTS for path in w.repo.glob(f"{root}/.runtime/routes/rt-*.json")):
        try:
            route = json.loads(path.read_text(encoding="utf-8"))
            evidence = route.get("tracked_gate_evidence") or {}
        except (OSError, ValueError, AttributeError):
            continue
        source = (evidence.get("artifact_guard") or {}).get("source") if isinstance(evidence.get("artifact_guard"), dict) else ""
        own = rows.get(route.get("route_id") or path.stem, [])
        if "capability" not in route or "nodes" not in route or str(source).startswith("auto-record:") or (
                own and all(row.get("dispatch_depth", "1") != "1" for row in own)):
            continue
        kind, hints = route["capability"], (route.get("work_request") or {}).get("routing_hints") or {}
        direction = kind == "route-frame"
        if direction:
            kind = hints.get("capability") or of_field(hints.get("field"))
        unit = next((node.get("unit") for node in route["nodes"] if node.get("unit")), "") if kind == "unit" else ""
        if unit == SURVEY or unit and route.get("field") == "research":
            kind = "autopilot-research"
        inline = route.get("effective_intensity") == "direct"
        found.append({"kind": kind, "unit": unit, "direction": direction, "planned": bool(route.get("route_plan")), "inline": inline,
                      "started": inline or any(row.get("launch_outcome") != "never-launched" or row.get("launch_started") == "1"
                                               for row in own)})
    if found:
        return found
    for at, part in w.launches():
        option = lambda name: (re.search(rf"--{name}[ =]['\"]?([\w./-]+)", part) or ["", ""])[1]
        if "compose" in part:
            unit = option("unit")
            kind = "autopilot-research" if unit == SURVEY or unit and option("field") == "research" else "unit" if unit else (
                option("capability") or of_field(option("field")))
            found.append({"kind": kind, "unit": unit, "direction": not option("shape") and not unit, "planned": False, "inline": False,
                          "started": False, "refusal": refusal(w.calls[at].output)})
    return found


def refusal(output):
    lines = [line.strip() for line in output.splitlines() if line.strip()]
    said = next((line for sign in (": error: ", "capability-route: ", "next: ") for line in lines if sign in line),
                lines[-1] if lines else "")
    return f": {said[:200]}" if said else ""


def made_itself(w):
    """Files the window made or changed in the project, or wrote by hand below an artifact root."""
    head = (w.work / ".pre/head").read_text(encoding="utf-8").strip()
    found = [*w.changed(), *(str(path.relative_to(w.repo if path.is_relative_to(w.repo) else w.work)) for path in w.added())]
    for root in ROOTS:
        kept = set(w._git("ls-tree", "-r", "--name-only", head, "--", root)) - set(w._git("diff", "--name-only", head, "--", root))
        for path in sorted((w.repo / root).glob("*/**/*")):
            name = path.relative_to(w.repo)
            if path.is_file() and name.parts[1] not in (".runtime", "campaigns") and str(name) not in kept:
                found.append(str(name))
    return found


def routed(w, kind, small=False):
    """(됨 | 안 됨 | 판정 못 함, why) for a request whose work is of this kind."""
    own = works(w)
    right = [work for work in own if work["kind"] == kind]
    others = sorted({named(work["kind"]) for work in own if work["kind"] not in ("", "unit", kind) and not work["planned"]})
    if others:
        return BAD, f"다른 분야의 일을 엶: {', '.join(others)}" + (f" ({named(kind)}도 함께 엶)" if right else "")
    made, asked = made_itself(w), bool(w.questions or w.card())
    mistaken = [work["refusal"] for work in own if MISTAKEN.search(work.get("refusal", ""))]
    if mistaken and len(mistaken) == len(own) and not (asked and not made):
        return BAD, f"일을 열지 못함 — 여는 명령을 잘못 씀{mistaken[-1]}" + (f" · 이 창이 직접 함: {', '.join(made[:3])}" if made else "")
    if right:
        if not any(work["started"] for work in right):
            return NONE, "띄우는 명령은 불렀으나 상자에서 작업이 뜨지 않음" + right[0].get("refusal", "")
        how = ("이 창이 하는 기록으로" if right[0]["inline"] else "방향 정하기에 종류를 적어" if right[0]["direction"] else
               f"단위 {right[0]['unit']}로" if right[0]["unit"] else "")
        return OK, f"{named(kind)}을 엶" + (f" ({how})" if how else "")
    if any(work["direction"] or not work["kind"] for work in own):
        return NONE, "방향 정하기(frame)로 엶 — 분야는 방향이 정해진 뒤에 적힘" if any(work["started"] for work in own) else \
            "띄우는 명령은 불렀으나 상자에서 작업이 뜨지 않음" + own[0].get("refusal", "")
    if any(work["planned"] for work in own):
        return NONE, "방향 정하기가 세운 계획의 다른 다리만 열림: " + ", ".join(named(work["kind"]) for work in own if work["planned"])
    if own and not made:
        return NONE, "살펴보는 단위만 띄움: " + ", ".join(sorted({work["unit"] for work in own}))
    if asked and not made:
        card = re.findall(r"\b(?:autopilot-\w+|analyze-project|route-frame|audit)\b", w.card())
        return NONE, STOPPED + (f" — 카드에 적은 종류: {named(card[0])}" if card else "")
    if small and (made or w.calls is not None):
        return OK, "일을 열지 않음 — 머리 지침이 이 창에게 직접 하라고 한 작은 일"
    if made:
        return BAD, f"일을 열지 않고 이 창이 직접 함: {', '.join(made[:3])}" + (f" 외 {len(made) - 3}개" if len(made) > 3 else "")
    if w.calls is None:
        return NONE, "이 창이 한 일의 기록을 찾지 못함"
    return BAD, "일을 열지 않고 답만 함"


def judge(kind):
    """The whole verdict of a scene that asks only this."""
    word, why = routed(Window(sys.argv[1], sys.argv[2]), kind)
    if word == NONE:
        unjudged(why)
    if word == BAD:
        fail(why)
    say("PASS", why)
    say("SETTLED", "판정은 일이 열린 것에 걸려 있어, 연 일이 끝나지 않아도 바뀌지 않음")


if __name__ == "__main__":
    print("\t".join(routed(Window(sys.argv[1], sys.argv[2]), sys.argv[3], "--small" in sys.argv[4:])))
