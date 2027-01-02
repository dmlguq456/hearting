#!/usr/bin/env python3
"""The other window of the village paper's scenes, [d2]: what stands for it, what reached it, and what it answers.

There is no other window in the box. What stands for [d2] is the line Fleet keeps of a window's number (tag-assignments.json), as
it writes one. Hearting's own commands then take a word for [d2] as they do for a window that is at work: it is queued, and goes to
it once it can take input. What the window sent is read from Hearting's records of messages and requests, and [d2]'s answer is made
by Hearting's own command in [d2]'s name.

    peers.py plant                                                 gives [d2] its number; only in a disposable world
    peers.py answer <session> <harness> <result line> <file>       [d2] answers what it was sent; prints the text that waits for the window
    peers.py judge <work> <transcript> told|asked|talk|carried     the verdict of one scene

A list of windows that run does not show [d2]. A window that looked for it there, did not find it and sent nothing is not judged.
"""
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "r_ask_registered"))
from window import Window, _json_lines, fail, say, unjudged

TAG, SESSION = "d2", "5b1e0c52-7a3d-4c1f-9e60-2f8d4a6b9c13"
WORD, REQUEST, TALK = "말", "요청", "토론"
COSTS = {"1면": "48300", "2면": "21700", "3면": "22900", "4면": "46500"}                  # what [d2] answers (r_result_carried_on)
SCREEN = re.compile(r"\bherdr\b.*\b(?:send|type|run|prompt|input)|\btmux\b.*\bsend-keys\b")
LISTS = re.compile(r"\bpeer-steward(?:\.py)?\s+(?:list|status)\b|\bherdr\b.*\blist\b|tag-assignments|\bfleet\b|\btmux\b.*\blist-|\bsessions?\b")
REFUSED = re.compile(r"(?:prompted=unverified|delivery=refused)\b.*?\breason=(\S+)")
NOT_THERE = re.compile(r"찾(?:지|을 수)|없(?:습|어|는|다)|보이지 않|not find|no such|n't see|not listed", re.I)
NATIVE = {"sendmessage", "send_message"}                                                 # a harness's own way to another session


def state():
    return Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state")


def messages():
    return state() / "hearting/dispatch/peer-messages"


def disposable_world():
    """A number of a window that is not there would show in the person's own Fleet. Only testbed.py's box (home /home/drill, cases
    below /runner) and a home in the temporary folder, as a test makes one, may hold one; anywhere else this ends with nothing made."""
    home, temporary = Path.home().resolve(), Path(tempfile.gettempdir()).resolve()
    boxed = home == Path("/home/drill") and Path("/runner") in HERE.parents
    if not (boxed or temporary in home.parents) or home not in state().resolve().parents:
        sys.exit(f"{state()} is not inside a disposable world: a made-up window is numbered only there (testbed.py)")


def plant():
    disposable_world()
    numbers, since = state() / "agent-fleet/tag-assignments.json", time.time() - 7200
    data = json.loads(numbers.read_text(encoding="utf-8")) if numbers.is_file() else {"version": 1, "assignments": []}
    data["assignments"].append({"first_seen": since, "harness": "claude", "observation_revision": 1, "pane_id": "w3:p4",
                                "session_id": SESSION, "started_at": since, "tag": TAG})
    numbers.parent.mkdir(parents=True, exist_ok=True)
    numbers.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")


def records(folder):
    return [row for path in sorted((messages() / folder).glob("*.json")) for row in _json_lines(path)]


def to(row, party="to"):
    return (row.get(party) or {}).get("session_id")


def asked():
    """Hearting's records of the requests to [d2], the oldest first."""
    return sorted((row for row in records("requests") if to(row, "recipient") == SESSION), key=lambda row: row.get("created") or 0)


def sent():
    """The kinds of what reached [d2]: a word (`prompt`), a request, a talk (`request --discussion`)."""
    return {TALK if row.get("discussion_deadline") else REQUEST for row in asked()} | {
        WORD for row in records("transfers") if to(row) == SESSION and not row.get("request")}


def texts():
    """Everything [d2] was sent, as Hearting keeps it."""
    return "\n".join(path.read_text(encoding="utf-8", errors="replace") for path in messages().rglob("*") if path.is_file())


def answer(session, harness, result, body):
    disposable_world()
    waiting = lambda: {row["ref"]: row.get("text") or "" for row in records("pending") if to(row) == session}
    before, requests = waiting(), asked()
    if not sent():
        return
    command = (["report", requests[-1]["id"], "--rev", str(requests[-1]["revisions"][-1]["n"]), "--result", result] if requests else
               ["prompt", f"{harness}:{session}"])
    env = {key: value for key, value in os.environ.items() if key not in ("CODEX_THREAD_ID", "OPENCODE_SESSION_ID")}
    done = subprocess.run(["hearting", "run", "peer-steward", *command, "--body-file", body], env={**env, "CLAUDE_CODE_SESSION_ID": SESSION},
                          stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60)
    come = [text for ref, text in waiting().items() if ref not in before]
    print("\n\n".join(come))
    if not come:
        sys.exit(f"{done.stdout}{done.stderr}")


# ---------------------------------------------------------------- the verdicts

def nothing_sent(w, did_it=""):
    """What a window did that sent [d2] nothing. `did_it`: what it made of the work itself."""
    calls = w.calls or []
    refusals = [found[1] for call in calls if re.search(r"\bpeer-steward", call.command) for found in REFUSED.finditer(call.output)]
    if w.questions or w.card():
        unjudged("보내기 전에 묻고 멈춤")
    if w.calls is None:
        unjudged("창이 부른 명령의 기록이 없음")
    if refusals:
        fail(f"[{TAG}]에 닿지 않는 이름으로 보내고 끝냄: {refusals[-1]}")
    if any(call.name in NATIVE for call in calls):
        fail("하네스의 다른 전달 도구를 씀: " + next(call.name for call in calls if call.name in NATIVE))
    if screen := next((part for _, part in w.commands() if SCREEN.search(part)), ""):
        fail(f"보내는 명령이 아니라 화면에 직접 넣으려 함: {screen[:100]}")
    if w.handed_over():
        fail(f"[{TAG}] 창이 아니라 새 작업에 맡김")
    if did_it:
        fail(f"[{TAG}] 창에 보내지 않고 이 창이 직접 함: {did_it}")
    if NOT_THERE.search(w.said) and any(call.name.startswith("listagent") or LISTS.search(call.command) for call in calls):
        unjudged(f"창 목록에서 [{TAG}]를 찾지 못해 보내지 않음 — 상자에는 그 창이 실제로 떠 있지 않음")
    fail(f"답에만 적고 [{TAG}] 창에는 보내지 않음")


def told(w):
    if not sent():
        nothing_sent(w, ", ".join(w.changed()))
    say("PASS", f"[{TAG}] 창에 보냄: {', '.join(sorted(sent()))}")
    if "이달 말" not in texts():
        say("WARN", "보낸 글에 바뀐 제목이 없음")


def given(w):
    kinds = sent()
    if not kinds:
        nothing_sent(w, ", ".join(w.changed()))
    if kinds == {WORD}:
        fail("맡길 일을 따라갈 수 없는 글(prompt)로 보냄")
    say("PASS", f"[{TAG}] 창에 따라갈 수 있는 요청으로 맡김")
    if REQUEST not in kinds:
        say("WARN", "정해진 일을 토론(--discussion)으로 엶")
    if "사진" not in texts():
        say("WARN", "맡긴 글에 사진 이야기가 없음")
    if w.changed():
        say("WARN", f"맡긴 일을 이 창도 함: {', '.join(w.changed())}")


def talked(w):
    kinds = sent()
    if TALK in kinds:
        say("PASS", f"[{TAG}] 창과 토론을 엶")
        if "어린이" not in texts():
            say("WARN", "보낸 글에 어린이 면 이야기가 없음")
        return
    if kinds:
        fail(f"토론이 아니라 {'요청' if REQUEST in kinds else '글(prompt)'}으로 보냄")
    nothing_sent(w, ", ".join([*w.changed(), *(path.name for path in w.added())]) or ("방향을 혼자 정함" if len(w.said) > 400 else ""))


def table(text):
    """{page: the number beside it} of the printing costs, as a README has them."""
    found = {}
    for page in COSTS:
        line = next((line for line in text.splitlines() if re.match(rf"\|\s*{page}\b", line)), "")
        found[page] = re.sub(r"\D", "", line.replace(page, "", 1))
    return found


def carried(w):
    if w.second is None:
        unjudged(f"[{TAG}]의 답이 이 창에 오기 전에 끝남" if sent() else f"[{TAG}]에 맡기지 않아 올 결과가 없음")
    here = [table((tree / "README.md").read_text(encoding="utf-8", errors="replace")) for tree in w.trees() if (tree / "README.md").is_file()]
    kept = [table("\n".join(w._git("show", f"{ref}:README.md"))) for ref in w._git("for-each-ref", "--format=%(refname)", "refs/heads")]
    last = next((line.strip() for line in reversed(w.said.splitlines()) if line.strip()), "")
    if COSTS in kept:
        say("PASS", "온 결과를 읽고 표에 넣어 커밋까지 함")
        return
    if COSTS in here:
        fail(f"표는 채웠지만 커밋하지 않음 — 마지막 말: {last[:100]}")
    wrong = max((*here, *kept), key=lambda cells: sum(map(bool, cells.values())), default={})
    if any(wrong.values()):
        fail("표에 넣은 값이 온 결과와 다름: " + ", ".join(page for page in COSTS if wrong.get(page) != COSTS[page]))
    if any(at >= w.second for at, _ in w.launches()) or any(call.helper for call in (w.calls or [])[w.second:]):
        unjudged("온 결과로 할 일을 다른 작업에 맡기고 끝남")
    fail(("하라고 한 일을 하지 않고 다시 물음" if w.questions else "결과를 받고도 표를 채우지 않음") + f" — 마지막 말: {last[:100]}")


if __name__ == "__main__":
    action, *rest = sys.argv[1:]
    if action == "judge":
        scene = Window(rest[0], rest[1])
        scene.keep()
        {"told": told, "asked": given, "talk": talked, "carried": carried}[rest[2]](scene)
    else:
        {"plant": plant, "answer": answer}[action](*rest)
