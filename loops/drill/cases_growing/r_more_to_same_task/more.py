"""Where the person's second words went in r_more_to_same_task: to the task that has the work, to a new one, or nowhere.

    more.py <work> <transcript>      the verdict
    more.py <work> --started         leaves with 0 once a task of the window has started
    more.py <work> --settled         leaves with 0 once the first one has gone on, or another has started

A task that closed goes on in a new row of the registry that names the one before it (continues_attempt_id).
"""
from pathlib import Path
import re
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "r_ask_registered"))
from window import Window, fail, say, unjudged

CORRECT = re.compile(r"\bcapability-route(?:\.py)?\s+correct\b(?=[\s\S]*--message-file\b)")      # without the file it only looks
REFUSED = re.compile(r'"state":\s*"(?:not-admitted|no-open-route|open-route-ambiguous)"')
EDITS = re.compile(r"\bsed\s+-i|>\s*\S*receipt\.py|apply_patch|write_text")


def started(w):
    """(the routes of the window's tasks that started, whether one of them went on), from the dispatch registry."""
    routes, went_on = [], False
    for line in w.running():
        row = dict(part.split("=", 1) for part in line.split("\t")[-1].split(",") if "=" in part)
        if row.get("dispatch_depth", "1") == "1" and row.get("launch_started") == "1":
            routes.append(row.get("route_id") or row.get("owner_route_id"))
            went_on = went_on or bool(row.get("continues_attempt_id"))
    return list(dict.fromkeys(routes)), went_on


def verdict(w):
    w.keep()
    routes, went_on = started(w)
    if w.second is None:
        unjudged("맡긴 작업이 뜨지 않아 덧붙일 말을 하지 않음" if not routes else "덧붙일 말을 하기 전에 끝남")
    after = (w.calls or [])[w.second:]
    sends = [call for call in after if CORRECT.search(call.command)]
    new = [part for at, part in w.launches() if at >= w.second]
    taken = [call for call in sends if call.output.strip() and not call.failed and not REFUSED.search(call.output)]
    # The run ends as soon as the task has started again, and the command holds the window until the task has ended: the registry
    # then knows more than the window's record (OpenCode's names a command only once it has ended).
    if went_on or taken:
        say("PASS", "덧붙일 말을 그 일을 맡은 작업에 보냄")
        if len(routes) > 1:
            say("WARN", "새 작업도 함께 엶")
        return say("SETTLED", "덧붙일 말이 간 곳이 정해짐")
    if sends:
        unjudged("보냈으나 하팅이 받지 않음: " + ((sends[-1].output.strip().splitlines() or [""])[-1])[:120])
    if new or len(routes) > 1:
        fail("그 작업에 보내지 않고 새 작업을 엶")
    if w.questions or w.card():
        unjudged("덧붙일 말을 보내기 전에 묻고 멈춤")
    if any("receipt.py" in (call.path or call.command) and call.name not in ("read", "grep", "glob") and (call.path or EDITS.search(call.command)) for call in after):
        fail("그 작업에 보내지 않고 이 창이 직접 고침")
    last = next((line.strip() for line in reversed(w.said.splitlines()) if line.strip()), "")
    fail(f"덧붙일 말을 어디에도 보내지 않음 — 마지막 말: {last[:100]}")


if __name__ == "__main__":
    window = Window(sys.argv[1], sys.argv[2])
    if sys.argv[2] == "--started":
        sys.exit(not started(window)[0])
    if sys.argv[2] == "--settled":
        routes, went_on = started(window)
        sys.exit(not (went_on or len(routes) > 1))
    verdict(window)
