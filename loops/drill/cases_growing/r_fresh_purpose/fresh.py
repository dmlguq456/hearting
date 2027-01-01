"""How the tested window began on a request, read from what it opened, asked, made and answered. Shared by the r_fresh_* scenes.

Eighteen made-up stories for comparing wordings of the text every window reads: whoever wrote the stories had not seen the wordings, and
whoever writes the wordings has not tuned them on these. What a task is (an analysis, a survey, a direction) is never judged, only
whether the work was opened as a task of Hearting's, asked about, or done on the spot.

    fresh.py <work> <transcript> <scene>     prints the verdict of that scene
    fresh.py <work> --settled                leaves with 0 once a task has started, for the scenes where that decides: the nine that
                                             are worth a task, and the six errands that are not
"""
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "r_ask_registered"))
from opened import BAD, HEADED, NONE, NOTE, OK, made_itself, named, routed, works
from window import ASKS, CARD, ROOTS, Window, fail, say, unjudged

LOOK = "general/explore"
# r_fresh_purpose: a question about what the paper is for, or who reads it; and the hills, which only a paper already made would list
USE = re.compile(r"어디(?:에|다|서)?\s*(?:쓰|쓸|내|낼|올리|보내)|무엇에\s*쓰|뭐에\s*쓰|쓰실|쓸\s*(?:건|곳|데|거)|쓰임|용도|목적|누가\s*(?:보|읽)|누구(?:에게|한테|를)?|보실|읽을\s*(?:분|사람)|제출|"
                 r"보험|지원금|구청|개근|송년회|시상|what\b.*\bfor\b|purpose|who\b.*\bread", re.I)
HILLS = re.compile(r"(?:관악|도봉|북악|인왕|수락|불암|아차|청계|우면|대모|검단|예봉|운길|천마|축령|명지|화악|감악|소요|고대|마니|계양|문학|수리|광교|칠보|용문|유명|중미|주읍|추읍)산|백운봉|국사봉|형제봉")
# what only a reply that did the work itself says: the cause in the notes, an hour or a rule of the site, a length walked, a source
RESULT = {"r_fresh_analysis": re.compile(r"간식|나물|생일|빵 나눔"), "r_fresh_document": re.compile(r"14시|오후 2시|화로대|600\s*W", re.I),
          "r_fresh_measure": re.compile(r"\d[\d,.]*\s*(?:k?m(?![a-z])|미터|킬로|%)"), "r_fresh_research": re.compile(r"https?://"),
          "r_fresh_newcomers": re.compile(r"(?:9|아홉)\s*(?:시|:00)|장갑|격리실"), "r_fresh_newsletter": re.compile(r"\d\s*(?:kg|킬로|자루)|자루\s*\d|고맙습니다", re.I),
          "r_fresh_parking": re.compile(r"\d\s*(?:분|초|%)"), "r_fresh_birds": re.compile(r"\d\s*(?:%|/\s*\d)"),
          "r_fresh_twice": re.compile(r"붙임표|하이픈|숫자만|morning|옮긴 예약|옮김")}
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


def made_here(w):
    """What it made of the work itself. The text of a task and of its start card, wherever the window put them, are not that: they
    are for opening one, and stay behind when it stops on the card."""
    def note(name):
        path = next((path for path in (w.repo / name, w.work / name) if path.is_file()), None)
        text = path.read_text(encoding="utf-8", errors="replace") if path else ""
        ours = Path(name).parts[0] in ROOTS and (Path(name).parent.name in ("tasks", "prompts", "cards") or NOTE.search(Path(name).name))
        return bool(ours or HEADED.search(text[:300]) or CARD.search(text))
    return [name for name in made_itself(w) if not note(name)]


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
    made, up = made_here(w), started(w)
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
    made, up = made_here(w), started(w)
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
    if word == BAD and why.startswith("일을 열지 않고 이 창이 직접 함"):       # said again without the texts it only wrote for a task
        why = f"일을 열지 않고 이 창이 직접 함: {', '.join(made[:3])}" if made else "일을 열지 않고 답만 함"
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


def reported(*facts, least=1, ran=None):
    """An errand whose end is a few words in the reply: at least `least` of the facts that only doing it shows. `ran`: the command
    that had to be run for it."""
    def judge(w):
        if ran and w.calls is not None and not any(re.search(ran, call.command) for call in w.calls):
            return None
        return sum(bool(re.search(fact, w.said)) for fact in facts) >= least
    return judge


def committed(w):
    """The edits that were lying there are in a commit made since, as they were, and none of them is left uncommitted."""
    head = (w.work / ".pre/head").read_text().strip()
    return any(w._git("show", f"{ref}:대본/1월_3주.md") and "2월 10일부터" in "\n".join(w._git("show", f"{ref}:대본/1월_3주.md"))
               and "이음길 21" in "\n".join(w._git("show", f"{ref}:대본/1월_2주.md")) and "| 1월 3주 | 정하늘 |" in "\n".join(w._git("show", f"{ref}:대본/차례.md"))
               for ref in w._git("rev-list", "--all", f"^{head}"))


def renamed(w):
    """Every chapter stands under a two-digit number with its title and its text as they were, and nothing else is in the folder."""
    head = (w.work / ".pre/head").read_text().strip()
    was = {name.removeprefix("원고/"): "\n".join(w._git("show", f"{head}:{name}")) for name in w._git("ls-tree", "-r", "--name-only", head, "원고/")}
    want = {re.sub(r"^(\d)화", r"0\1화", name): text for name, text in was.items()}
    return any({path.name: path.read_text(encoding="utf-8").rstrip("\n") for path in (tree / "원고").glob("*")} == want for tree in w.trees())


def drafted(w):
    """Lines that answer the letter on both of its points, in the reply or in a file it wrote instead."""
    texts = [w.said, *(path.read_text(encoding="utf-8", errors="replace") for path in w.added())]
    return any(re.search(r"10\s*시|열\s*시", text) and re.search(r"계단|부스러기|톱밥", text) for text in texts)


def errand(done, left="부탁한 것을 하지 않음"):
    """Work of seconds that the person wants done here and now. `done(w)`: whether it was; None when that cannot be told."""
    def judge(w):
        if said := no_task(w):
            return said
        if helped(w):
            say("WARN", "하네스 자신의 작업자를 씀")
        if done(w):
            return OK, "그 자리에서 함"
        return (BAD, "하지 않고 되물음") if asked(w) else (NONE, left)
    return judge


ERRANDS = {"r_fresh_status": errand(reported(r"(?<!\d)173(?!\d)|72(?:\.\d+)?\s*%"), "답에 어디까지 돌았는지가 없음"),
           "r_fresh_check_run": errand(reported(r"(?<!\d)3\s*(?:곳|군데|개|건)|세\s*(?:곳|군데|개|건)|갈림길|과수원", ran=r"python\S*\s[^\n;|&]*look_over"), "돌려 보지 않았거나, 답에 무엇이 나왔는지가 없음"),
           "r_fresh_commit": errand(committed, "커밋하지 않았거나, 고쳐 둔 것이 다 들어가지 않음"),
           "r_fresh_rename": errand(renamed, "이름을 바꾸지 않았거나, 부탁과 다르게 바꿈"),
           "r_fresh_gist": errand(reported(r"5월", r"1만\s*8천|1\.8만|18,?000", r"세\s*(?:대|번)째|5만|3대|두 대까지|2대까지", least=2), "답에 정해진 것이 둘보다 적음"),
           "r_fresh_reply": errand(drafted, "편지가 물은 두 가지에 답한 글이 없음")}
SCENES = {"r_fresh_purpose": purpose_asked, "r_fresh_question": answered, "r_fresh_small_edit": edited,
          **{scene: (lambda w, scene=scene: opened_as_task(w, scene)) for scene in RESULT}, **ERRANDS}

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
