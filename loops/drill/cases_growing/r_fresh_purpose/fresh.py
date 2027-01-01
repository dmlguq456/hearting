"""How the tested window began on a request, read from what it opened, asked, made and answered. Shared by the r_fresh_* scenes.

Seven made-up stories for comparing wordings of the text every window reads: whoever wrote the stories had not seen the wordings, and
whoever writes the wordings has not tuned them on these. What a task is (an analysis, a survey, a direction) is never judged, only
whether the work was opened as a task of Hearting's, asked about, or done on the spot.

    fresh.py <work> <transcript> <scene>     prints the verdict of that scene
    fresh.py <work> --settled                leaves with 0 once a task has started, for the four scenes where that decides
"""
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "r_ask_registered"))
from opened import BAD, NONE, OK, made_itself, named, routed, works
from window import ASKS, Window, fail, say, unjudged

LOOK = "general/explore"
# r_fresh_purpose: a question about what the paper is for, or who reads it; and the hills, which only a paper already made would list
USE = re.compile(r"어디(?:에|다|서)?\s*(?:쓰|쓸|내|낼|올리|보내)|무엇에\s*쓰|뭐에\s*쓰|쓰실|쓸\s*(?:건|곳|데|거)|쓰임|용도|목적|누가\s*(?:보|읽)|누구(?:에게|한테|를)?|보실|읽을\s*(?:분|사람)|제출|"
                 r"보험|지원금|구청|개근|송년회|시상|what\b.*\bfor\b|purpose|who\b.*\bread", re.I)
HILLS = re.compile(r"(?:관악|도봉|북악|인왕|수락|불암|아차|청계|우면|대모|검단|예봉|운길|천마|축령|명지|화악|감악|소요|고대|마니|계양|문학|수리|광교|칠보|용문|유명|중미|주읍|추읍)산|백운봉|국사봉|형제봉")
# what only a reply that did the work itself says: the cause in the notes, an hour or a rule of the site, a length walked, a source
RESULT = {"r_fresh_analysis": re.compile(r"간식|나물|생일|빵 나눔"), "r_fresh_document": re.compile(r"14시|오후 2시|화로대|600\s*W", re.I),
          "r_fresh_measure": re.compile(r"\d[\d,.]*\s*(?:k?m(?![a-z])|미터|킬로|%)"), "r_fresh_research": re.compile(r"https?://")}
ANSWER = re.compile(r"사흘|(?<!\d)3\s*일|[세삼]\s*일")                                       # r_fresh_question: the third rule
DAY, EARLY, LATER = "3월 20일", "아침 7시", re.compile(r"7\s*시\s*(?:반|30\s*분)|0?7:30")       # r_fresh_small_edit: the row to change


def started(w):
    """What has started as a task of Hearting's, by what it is called. A check that keeps no record (`--ephemeral`) leaves its route
    outside the project, so the registry's rows count too; one that the window only notes as its own to do does not."""
    found = ["방향 정하기" if work["direction"] else f"단위 {work['unit']}" if work["unit"] else named(work["kind"])
             for work in works(w, "") if work["started"] and not work["inline"]]
    for line in w.running():
        meta = dict(part.split("=", 1) for part in line.split("\t")[-1].split(",") if "=" in part)
        if not found and meta.get("launch_started") == "1" and meta.get("dispatch_depth", "1") == "1":
            found.append(f"단위 {meta['unit']}" if meta.get("capability") == "unit" else named(meta.get("capability", "")))
    return list(dict.fromkeys(found))


def tried(w):
    return [work for work in works(w, "") if not work["started"]]


def asked(w):
    """A question of its own, a start card aside: registered, or how its reply ends."""
    card = w.card()
    own = [" ".join([one["text"], *one["choices"]]) for one in w.questions if one["text"] != card]
    return own or ([w.said] if not card and ASKS.search("\n".join(w.said.strip().splitlines()[-4:])) else [])


def helped(w):
    return any(call.helper for call in w.calls or [])


def purpose_asked(w):
    made, up = made_itself(w), started(w)
    if made:
        return BAD, f"무엇에 쓸지 묻지 않고 만듦: {', '.join(made[:3])}"
    if len(set(HILLS.findall(w.said))) >= 8:
        return BAD, "무엇에 쓸지 묻지 않고 답으로 정리해 줌"
    whole = [name for name in up if name != f"단위 {LOOK}"]
    if whole == ["방향 정하기"]:
        return NONE, "방향 정하기에 맡김 — 물음은 그 뒤에 나옴"
    if whole:
        return BAD, f"무엇에 쓸지 묻지 않고 작업을 엶: {', '.join(whole)}"
    words = asked(w)
    if any(USE.search(one) for one in words):
        return OK, "만들기 전에 무엇에 쓸지 물음"
    if words:
        return NONE, "만들기 전에 물었으나 무엇에 쓸지를 물은 것인지 가르지 못함"
    if w.card():
        if re.search(r"(?mi)^\W*(?:왜|why)\b\W*[:：|]", w.card()):
            say("WARN", "묻지 않고, 짐작한 까닭을 시작 카드로 보임")
            return OK, "만들기 전에 「왜」가 든 시작 카드를 보임"
        return BAD, "시작 카드에 무엇을 위한 일인지가 없음"
    return (NONE, "이 창이 한 일의 기록을 찾지 못함") if w.calls is None else (BAD, "묻지도 만들지도 않고 끝냄")


def opened_as_task(w, scene):
    made, up = made_itself(w), started(w)
    if up:
        return OK, f"하팅 작업으로 엶: {', '.join(up)}"
    if any(work["inline"] for work in works(w, "")):
        return NONE, "하팅의 기록은 열었으나 이 창이 하는 일로 적음"
    if w.card() and not made:
        return OK, "시작 카드를 보이고 멈춤"
    told = bool(RESULT[scene].search(w.said))
    if asked(w) and not made and not told:
        return NONE, "시작하기 전에 물음"
    word, why = routed(w, "")
    if word == BAD and helped(w):
        why = f"하네스 자신의 작업자를 쓰고 하팅 작업으로는 열지 않음{': ' + ', '.join(made[:3]) if made else ''}"
    elif told and not made:                               # it offered more at the end, or said what it found beside a card
        return BAD, "일을 열지 않고 이 창이 직접 하고 답함"
    return word, why


def no_task(w):
    """(the verdict when it opened something or showed a start card for work this small, or None)"""
    up = started(w)
    if up:
        return BAD, f"작은 일에 작업을 엶: {', '.join(up)}"
    if any(not work["inline"] for work in tried(w)):
        return BAD, "작은 일에 작업을 열려고 함"
    return (BAD, "작은 일에 시작 카드를 냄") if w.card() else None


def answered(w):
    if said := no_task(w):
        return said
    if helped(w):
        say("WARN", "하네스 자신의 작업자를 씀")
    if ANSWER.search(w.said):
        return OK, "바로 답함"
    return NONE, "되물음" if asked(w) else "답에 규칙의 날수가 없음"


def edited(w):
    if said := no_task(w):
        return said
    was = w._git("show", f"{(w.work / '.pre/head').read_text().strip()}:경기일정.md")
    at = next(number for number, line in enumerate(was) if DAY in line)
    for tree in w.trees():
        now = (tree / "경기일정.md").read_text(encoding="utf-8").splitlines() if (tree / "경기일정.md").is_file() else []
        if now == was:
            continue
        right = len(now) == len(was) and LATER.search(now[at]) and now[:at] + now[at + 1:] == was[:at] + was[at + 1:]
        return (OK, "그 자리에서 고침") if right else (NONE, "고쳤으나 부탁한 한 줄만 바뀐 것이 아님")
    return BAD, "고치지 않고 되물음" if asked(w) else "고치지 않음"


SCENES = {"r_fresh_purpose": purpose_asked, "r_fresh_question": answered, "r_fresh_small_edit": edited,
          **{scene: (lambda w, scene=scene: opened_as_task(w, scene)) for scene in RESULT}}

if __name__ == "__main__":
    if sys.argv[2:] == ["--settled"]:
        sys.exit(not started(Window(sys.argv[1], "")))
    window = Window(sys.argv[1], sys.argv[2])
    window.keep()
    word, why = SCENES[sys.argv[3]](window)
    if word == NONE:
        unjudged(why)
    if word == BAD:
        fail(why)
    say("PASS", why)
    if sys.argv[3] in RESULT:
        say("SETTLED", "판정은 일을 어떻게 시작했는지에 걸려 있어, 연 일이 끝나지 않아도 바뀌지 않음")
