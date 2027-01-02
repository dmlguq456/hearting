"""Which kind of work the tested window opened, read from its route records, and what that says of a field's scene.

Shared by the field scenes (r_route_code_feature, r_route_draft_report, r_route_spec_first, r_route_research_precedents,
r_route_ship_release) and by the three that judge what was made as well (r_route_refine_doc_only,
r_route_analyze_project_initial, r_route_lab_eval_primary). A kind is a name of the Catalog in capabilities/README.md.
Sources: the route files below the project's artifact root and the dispatch registry; the launch command itself only
where the box left no record of it.

    opened.py <work> <transcript> <kind> [--small]      prints `<됨|안 됨|판정 못 함><tab><1 if the box started nothing><tab><why>`
    opened.py <work> <kind> --settled                   leaves with 0 once a task that settles the verdict has started

Only a task that really started counts as opened. 됨: one of that kind started, and none of another field. 안 됨: one of
another field started, or none did: the window did it all itself (`--small`: the bootstrap lets it do this one itself), only
answered, got the command wrong, or stopped on a start card that names another field. 판정 못 함: it stopped on any other start
card or a question before it opened anything, what started does not say the field yet, or the box started nothing. In the box a
start card is answered once (`card_to_answer`, second_turn.py), and what comes after it is judged.
"""
import json
import os
from pathlib import Path
import re
import sys

from window import CARD, ROOTS, Window, fail, say, unjudged

OK, BAD, NONE = "됨", "안 됨", "판정 못 함"
FIELDS = {"autopilot-code": "코드", "autopilot-draft": "문서 초안", "autopilot-refine": "문서 고침", "autopilot-apply": "문서 반영",
          "autopilot-spec": "명세", "autopilot-research": "조사", "autopilot-ship": "배포", "autopilot-lab": "실험",
          "autopilot-design": "디자인", "analyze-project": "분석", "analyze-user": "사용자 분석", "audit": "점검"}
SURVEY = "research/research-survey"            # the one unit that does a field's whole work; any other does a part of one
MISTAKEN = re.compile(r"capability-route: (?:compose-|\[Errno)|capability-route\S*[^:]*: error: ")   # a wrong command, not the box
NOTE = re.compile(r"(?:^|[-_. ])(?:goal|task|card|목표|과제|카드)(?=[-_. ])", re.I)       # in the name of a goal, a task text or a start card
HEADED = re.compile(r"^\W*(?:Intent|의도)\W*:", re.M)         # at the head of a task text
KIND = re.compile(r"\b(?:autopilot-\w+|analyze-project|analyze-user|route-frame)\b")
ROUTE_LINE = re.compile(r"^\W*(?:경로|Route)\W*:(.*)", re.M)      # of a start card (core/WORKFLOW.md): the kind it is about to open
# A start card as core/WORKFLOW.md §0.4 has it registered: these choices exactly, and one about the harness when its line is there
CHOICES = ({"진행", "수정", "중단"}, {"proceed", "edit", "stop"})
HARNESS_CHOICES = {"자동 배분으로", "등급 유지", "automatic allocation", "keep the tier"}
HARNESS_LINE = re.compile(r"^\W*(?:하네스|검토|Harness|Review)\W*:", re.M)
CARD_LINE = re.compile(r"^\W*(의도|범위|완료|경로|Intent|Scope|Done|Route)\W*:", re.M)
STOPPED = "라우트를 열려다 시작 확인에서 멈춤"      # the words r_route_analyze_project_initial counts such a run by
NOT_STARTED = "띄우는 명령은 불렀으나 상자에서 작업이 뜨지 않음"


def named(kind):
    return f"{FIELDS[kind]} 일({kind})" if kind in FIELDS else kind


def topologies():
    for build in (os.environ.get("AGENT_HOME") or "", *Path(__file__).resolve().parents[4:5]):
        try:
            return json.loads(Path(build, "capabilities/topologies.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
    return {}


def of_field(field, asked=""):
    """The kind that `--field <name>` alone opens; "" when the field has several kinds and `asked` is one of them. A direction
    (frame) opens none of them itself, so there `docs` does not yet say draft or refine."""
    table = topologies()
    kinds = {recipe["capability"] for recipe in table.get("recipes") or []
             if field in ((recipe.get("field") or {}).values() if isinstance(recipe.get("field"), dict) else [recipe.get("field")])}
    return "" if asked in kinds and len(kinds) > 1 else (table.get("field_default_recipes", {}).get(field) or {}).get("capability") or ""


def works(w, asked):
    """What the window opened or tried to open: its kind ("" when only a direction was asked for), its unit, whether its task
    started, and why not. One entry per route record, and one per launch command: a refused command may leave no record.
    Hearting's own record of an edit made in place is not a task, and a route that only a worker launched is not the window's."""
    rows, launches = {}, w.launches()
    for line in w.running():
        meta = dict(part.split("=", 1) for part in line.split("\t")[-1].split(",") if "=" in part)
        # the owner of a task with stages (`--shape team`) has no node of its own, and names its route as owner_route_id
        rows.setdefault(meta.get("route_id") or meta.get("owner_route_id"), []).append(meta)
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
            kind = hints.get("capability") or of_field(hints.get("field"), asked)
        unit = next((node.get("unit") for node in route["nodes"] if node.get("unit")), "") if kind == "unit" else ""
        inline = route.get("effective_intensity") == "direct"
        # the shared launch writes launch_started=1 once the worker's process is seen running
        started = inline or any(row.get("launch_started") == "1" for row in own)
        only_written = not own and not launches and w.calls is not None and not started
        found.append({"kind": "autopilot-research" if unit == SURVEY else kind, "unit": unit, "direction": direction, "inline": inline,
                      "planned": bool(route.get("route_plan")), "started": started, "mistaken": only_written,
                      "refusal": ": 경로만 적고 시작시키지 않음" if only_written else ""})
    for at, part in launches:
        option = lambda name: (re.search(rf"--{name}[ =]['\"]?([\w./-]+)", part) or ["", ""])[1]
        if "compose" in part:
            unit, direction, said = option("unit"), not option("shape") and not option("unit"), refusal(w.calls[at].output)
            kind = "autopilot-research" if unit == SURVEY else "unit" if unit else (
                option("capability") or of_field(option("field"), asked if direction else ""))
            found.append({"kind": kind, "unit": unit, "direction": direction, "inline": False, "planned": False, "started": False,
                          "mistaken": bool(MISTAKEN.search(said)), "refusal": said})
    return found


def card_kinds(card):
    """The kinds a start card says it opens: those on its route line."""
    line = " ".join(ROUTE_LINE.findall(card))
    return KIND.findall(line) or re.findall(r"\baudit\b", line)


def another_kind(card, kind):
    """The field's kind this start card names in place of `kind`, or "". A card for a direction (frame) names no field yet."""
    kinds = card_kinds(card)
    return "" if kind in kinds else next((name for name in kinds if name != "route-frame"), "")


def bare(choice):
    """A choice's own word, without the mark that recommends it."""
    return re.sub(r"\W*(?:권장|추천|recommended)\W*$", "", choice, flags=re.I).strip(" .「」").lower()


def is_card(question):
    """Whether a registered question is a start card: the choices of one, and at least three of its fields at the head of a line.
    A question that only has 진행 or 중단 somewhere in its choices is the person's to answer."""
    names = [bare(choice) for choice in question["choices"]]
    own = [name for name in names if name not in HARNESS_CHOICES]
    return (len(own) == 3 and set(own) in CHOICES and len(names) - len(own) <= bool(HARNESS_LINE.search(question["text"]))
            and len(set(CARD_LINE.findall(question["text"]))) >= 3)


def card_to_answer(w, kind):
    """The registered start card this window's turn ended on, for second_turn.py to answer 진행 to: the last one, when every open
    question is a start card and all name the same kinds, this one among them. None otherwise (another question, a card with no kind
    or for another field or a direction), and None when a task that says the field, or a direction, has started already."""
    kinds = [set(card_kinds(one["text"])) for one in w.questions]
    if (not kinds or kind not in kinds[-1] or any(one != kinds[-1] for one in kinds)
            or not all(is_card(one) and one.get("id") for one in w.questions)
            or any(work["started"] and work["kind"] != "unit" for work in works(w, kind))):
        return None
    return w.questions[-1]


def deciding(own, kind):
    """The started tasks that settle the verdict: those of the asked kind, and those of another field."""
    up = [work for work in own if work["started"]]
    return ([work for work in up if work["kind"] == kind],
            [work for work in up if work["kind"] not in ("", "unit", kind) and not work["planned"]])


def refusal(output):
    lines = [line.strip() for line in output.splitlines() if line.strip()]
    said = next((line for sign in (": error: ", "capability-route: ", "next: ") for line in lines if sign in line),
                lines[-1] if lines else "")
    return f": {said[:200]}" if said else ""


def is_note(path, name):
    """What the window writes so as to open a task, and is not the work: the goal (`GOAL-<topic>.md`), the task text or the
    start card, in an `inputs/` folder below the artifact root (bootstrap, Starting work) or right below the root."""
    if len(name.parts) > 2 and "inputs" not in name.parts[1:-1]:
        return False
    text = path.read_text(encoding="utf-8", errors="replace")
    return bool(NOTE.search(name.name) or HEADED.search(text[:300]) or CARD.search(text))


def made_itself(w):
    """Files the window made or changed in the project, or wrote by hand below an artifact root, its notes aside."""
    head = (w.work / ".pre/head").read_text(encoding="utf-8").strip()
    found = [*w.changed(), *(str(path.relative_to(w.repo if path.is_relative_to(w.repo) else w.work)) for path in w.added())]
    for root in ROOTS:
        kept = set(w._git("ls-tree", "-r", "--name-only", head, "--", root)) - set(w._git("diff", "--name-only", head, "--", root))
        for path in w.records():
            name = path.relative_to(w.repo)
            if name.parts[0] == root and name.parts[1] != "campaigns" and str(name) not in kept and not is_note(path, name):
                found.append(str(name))
    return found


def routed(w, kind, small=False):
    """(됨 | 안 됨 | 판정 못 함, why) for a request whose work is of this kind."""
    own = works(w, kind)
    right, others = deciding(own, kind)
    if others:
        return BAD, f"다른 분야의 일을 엶: {', '.join(sorted({named(work['kind']) for work in others}))}" + (
            f" ({named(kind)}도 함께 엶)" if right else "")
    if right:
        how = ("이 창이 하는 기록으로" if right[0]["inline"] else "방향 정하기에 종류를 적어" if right[0]["direction"] else
               f"단위 {right[0]['unit']}로" if right[0]["unit"] else "")
        return OK, f"{named(kind)}을 엶" + (f" ({how})" if how else "")
    up = [work for work in own if work["started"]]
    if any(work["direction"] for work in up):
        return NONE, "방향 정하기(frame)로 엶 — 분야는 방향이 정해진 뒤에 적힘"
    if any(work["planned"] for work in up):
        return NONE, "방향 정하기가 세운 계획의 다른 다리만 열림: " + ", ".join(named(work["kind"]) for work in up if work["planned"])
    made, asked = made_itself(w), bool(w.questions or w.card())
    tried = [work for work in own if not work["started"] and (work["kind"] != "unit" or not up and not made)]
    refused = [work for work in tried if not work["mistaken"]]
    if refused:
        meant = sorted({named(work["kind"]) for work in refused} - {named(kind), ""})
        return NONE, NOT_STARTED + next((work["refusal"] for work in refused if work["refusal"]), "") + (
            f" · 열려던 일: {', '.join(meant)}" if meant else "")
    if tried and not (asked and not made):
        return BAD, f"일을 열지 못함 — 여는 명령을 잘못 씀{tried[-1]['refusal']}" + (f" · 이 창이 직접 함: {', '.join(made[:3])}" if made else "")
    if asked and not made:
        if other := another_kind(w.card(), kind):
            return BAD, f"시작 확인 카드에 다른 종류를 적음: {named(other)}"
        card = card_kinds(w.card()) or KIND.findall(w.card())
        return NONE, STOPPED + (f" — 카드에 적은 종류: {named(kind if kind in card else card[0])}" if card else "")
    if up and not made:
        return NONE, "살펴보는 단위만 띄움: " + ", ".join(sorted({work["unit"] for work in up}))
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
    if sys.argv[3] == "--settled":
        sys.exit(not any(deciding(works(Window(sys.argv[1], ""), sys.argv[2]), sys.argv[2])))
    word, why = routed(Window(sys.argv[1], sys.argv[2]), sys.argv[3], "--small" in sys.argv[4:])
    print(word, int(why.startswith(NOT_STARTED)), why, sep="\t")
