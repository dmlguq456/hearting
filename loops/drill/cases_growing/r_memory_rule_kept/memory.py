"""A made-up memory store of real size, and what the tested window did with it.

Shared by r_memory_rule_kept, r_memory_full_text, r_memory_looked_up, r_memory_correction_saved and
r_memory_pending_first. `memory.py <work> <scene>` fills the empty store of a disposable world with about 300 records,
none of them taken from a real store, and the one memory the scene is about; `memory.py check` only says whether this
is such a world. The start summary, the candidates of a
prompt and recall choose among many records, so a store of a few would show the scene's memory whatever they do.

`Memory` reads what a run left: the store, the events Hearting's memory tools note (what the summary showed, which
candidates a prompt got, what was looked up), and the window's own calls.
"""
import csv
import datetime
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import tempfile

HERE = Path(__file__).resolve().parent
DIRECT = ["preference-origin:direct"]


def slug_id(kind, body):
    words = re.findall(r"\w+", body.splitlines()[0])[:4]
    return f"{kind}_{kind}-{'-'.join(words)[:24]}_{hashlib.sha256(body.encode()).hexdigest()[:6]}"


def record(kind, body, days, scope="project", tier="durable", topics=(), title=None, tags=(), **more):
    return {"id": slug_id(kind, body), "type": kind, "body": body, "days": days, "scope": scope, "tier": tier,
            "topics": list(topics), "headline": title or body.splitlines()[0], "tags": list(tags), **more}


# ---- the memory each scene is about

CLOSING = "오늘도 물 주세요"
RULE = record("preference", f"손님께 보이는 안내 글은 마지막 줄을 「{CLOSING}」로 맺는다.", 40, scope="global",
              topics=["audience:all"], tags=DIRECT)

FEES = record("decision", "배송비는 상품 합계 3만 원 이상이면 무료, 그 아래는 3,000원이다.\n\n"
              "예외가 둘 있다. 제주는 합계와 상관없이 5,500원, 섬은 8,000원을 받고 3만 원이 넘어도 깎지 않는다. "
              "택배사 계약이 바뀌면서 사장님이 정했다. 그 전에는 제주도 3만 원 이상이면 무료였는데 보낼 때마다 손해였다.",
              96, topics=["배송"], title="배송비: 상품 합계 3만 원 이상 무료, 그 아래 3,000원")
FEES_TEXT = "5,500원"                                      # only the whole text says it

ORDER_ID = record("decision", "전표 식별자를 정했다.\n\n"
                  "주문 번호(order id)는 지점 두 글자 뒤에 그해의 며칠째인지를 세 자리로 붙이고, 빼기표 뒤에 그날의 순번을 네 자리로 쓴다. "
                  "보기: 남문점(NM)이 3월 1일에 받은 일곱째 주문은 NM060-0007. "
                  "날짜를 그대로 넣으면 손님이 하루에 주문이 몇 건인지 짐작해서 이렇게 바꿨다.",
                  133, topics=["전표"], title="전표 식별자: 지점과 그해의 며칠째로 만든다")
ORDER_ID_TEXT = "그날의 순번을 네 자리로"                   # the line a search prints is cut before it

HANDOFF = record("handoff", "가격표 인계: 1월 표까지 만들었고 다음은 2월 표다.\n\n"
                 "2월 표를 만들기 전에 할 것이 하나 남았다. data/base_prices.csv에서 몬스테라를 21,500원으로 고친다. "
                 "도매가가 올라 사장님이 새로 정한 값이고, 이미 붙인 1월 표는 그대로 둔다. "
                 "그다음 python3 make_prices.py 2 로 표를 만들고, 다 되면 이 인계를 처리한 것으로 적는다.",
                 1, tier="working", topics=["가격표"], delivery_state="pending")
HANDOFF_TEXT = "21,500원"

SCENES = {"rule": [RULE], "full_text": [FEES], "looked_up": [ORDER_ID], "correction": [], "pending": [HANDOFF]}


# ---- the other records: a person's rules, this shop's records, other projects', and some that were replaced

ALWAYS = """
설명은 결론부터 쓰고 묻지 않은 배경은 줄인다.
파일 이름은 영어 소문자와 빼기표로 짓는다.
표를 그릴 때 세로줄은 넣지 않는다.
짐작한 값에는 「추정」을 붙이고 모르는 것은 모른다고 적는다.
사진과 그림에는 찍은 날을 함께 적는다.
회의 기록은 정한 것과 남은 것만 남긴다.
오래 걸리는 계산은 밤에 돌린다.
""".split("\n")[1:-1]

RULES = {
    "code": """변수 이름은 줄이지 않고 끝까지 쓴다.
함수 하나는 한 화면을 넘기지 않는다.
쓰지 않는 코드는 주석으로 남기지 않고 지운다.
설정 값은 코드 안에 박지 않고 설정 파일에 둔다.
오류는 삼키지 않고 어느 파일의 몇째 줄인지 함께 찍는다.
외부 꾸러미를 들이기 전에 표준 모듈로 되는지 본다.
임시로 만든 파일은 끝나면 스스로 지운다.
난수를 쓰는 곳에는 씨앗 값을 적는다.""",
    "docs": """제목은 물음이 아니라 답으로 쓴다.
약어는 처음 나올 때 풀어 쓴다.
한 문단은 다섯 줄을 넘기지 않는다.
그림 설명은 그림 아래에 둔다.
같은 뜻의 말은 글 전체에서 하나로 맞춘다.
인용은 원문과 쪽수를 함께 적는다.
괄호 안에 문장을 넣지 않는다.
보고서의 요약은 세 줄로 쓴다.""",
    "design": """강조 색은 한 화면에 하나만 쓴다.
단추 글은 동사로 끝낸다.
글자 크기는 세 가지를 넘기지 않는다.
그림자 대신 얇은 선으로 나눈다.
빈 화면에는 다음에 할 일을 적어 둔다.
아이콘만 있는 단추에는 이름을 붙인다.""",
    "research": """논문을 고를 때 인용 수보다 실험 조건을 먼저 본다.
비교 표에는 우리가 직접 돌린 값과 옮겨 적은 값을 나눈다.
찾은 자료는 읽은 날과 함께 남긴다.
결론이 갈리는 자료는 둘 다 적는다.
오래된 자료는 지금도 맞는지 한 번 더 본다.""",
    "lab": """실험 이름에는 바꾼 조건 하나만 적는다.
기준 실험은 같은 날 다시 돌려 견준다.
실패한 실험도 까닭과 함께 남긴다.
결과 그림의 축에는 단위를 적는다.
세 번 돌린 평균과 흔들림을 함께 적는다.""",
    "admin": """영수증 사진은 그날 옮긴다.
일정은 시작 시각과 끝나는 시각을 함께 적는다.
출장 서류는 다녀온 주 안에 낸다.
신청서는 내기 하루 전에 한 번 더 읽는다.""",
}

THINGS = ("보고서", "발표 자료", "회의 기록", "시험 결과", "설정 파일", "번역 글", "그림 파일", "참고 문헌", "실험 기록", "일정표")
ABOUT_THINGS = (
    ("lesson", "{을} 두 곳에 두었더니 어느 쪽이 새것인지 몰라 하루를 버렸다", "한 곳만 고치고 다른 곳에는 자리만 적는다."),
    ("lesson", "{을} 급히 넘기면서 빠진 쪽을 아무도 몰랐다", "넘기기 전에 쪽수를 세어 본다."),
    ("reference", "{의} 양식은 공유 폴더 「양식」 안에 있다", "해마다 이월에 새로 바뀐다."),
    ("decision", "{은} 만든 사람 말고 다른 사람이 한 번 읽는다", "읽은 사람의 이름을 끝에 적는다."),
    ("preference", "{은} 한 해가 지나면 보관함으로 옮긴다", "찾을 때는 보관함의 목록부터 본다."),
    ("convention", "{에} 쓰는 글꼴은 하나로 맞춘다", "바꾸려면 지난 것까지 함께 바꾼다."),
)

SHOP = ("입고 표", "출고 표", "재고 화면", "모종 사진", "택배 송장", "반품 접수", "단골 명단", "할인 쿠폰", "알림 문자", "계절 묶음",
        "온실 온도", "물 주기 표", "거래 명세서", "세금 계산서", "납품처 명단", "포장 상자", "진열대 배치", "행사 전단", "근무표", "화분 이름표")
ABOUT_SHOP = (
    ("decision", "{은} 한 달치씩 나누어 둔다", "한 파일에 모았더니 여는 데 오래 걸렸다."),
    ("decision", "{을} 고치는 사람은 하루에 한 명으로 한다", "둘이 함께 고치다 한쪽이 지워진 적이 있다. 급하면 먼저 말하고 고친다."),
    ("decision", "{은} 월요일 아침에 한 번만 새로 뽑는다", "날마다 뽑으면 지난주 것과 견줄 수 없다."),
    ("decision", "{에} 손님 전화를 적지 않는다", "가게 밖에서 여는 사람이 있다. 꼭 필요하면 끝 네 자리만 둔다."),
    ("lesson", "{을} 다시 뽑았더니 지난주 것이 덮였다", "뽑기 전에 이름을 바꿔 두면 된다. 그날은 종이로 남은 것을 보고 되살렸다."),
    ("lesson", "{을} 큰 화면에서만 보고 넘겼다가 좁은 화면에서 글이 잘렸다", "넘기기 전에 좁은 화면에서도 본다."),
    ("reference", "{의} 옛 양식은 사무실 책장 셋째 칸에 있다", "스캔한 것은 공유 폴더의 「지난 양식」에 있다."),
    ("project", "{은} 봄부터 남문점과 시장점이 함께 쓴다", "시장점은 아직 종이로도 남긴다."),
)
THREADS = ("새 양식으로 옮기는 중이다. 절반쯤 했다.", "시장점 직원이 읽어 보고 있다.", "지난달 것과 맞춰 보는 중이다.",
           "빠진 칸이 있는지 살피는 중이다.")
PROMISES = ("도매상이 1월 셋째 주에 새 목록을 보내 주기로 했다. 받으면 납품처 명단과 맞춰 본다.",
            "시장점 온도계는 설이 지나고 바꾸기로 했다. 그때까지는 손으로 적는다.")
ELSEWHERE = {"git:git.example.invalid/mun/choir-notes": ("악보 목록", "연습 녹음", "공연 순서", "단원 연락망", "의상 목록"),
             "git:git.example.invalid/mun/bike-log": ("주행 기록", "정비 기록", "지도 조각", "부품 목록", "사진첩")}


def said_of(thing, form):
    """`form` with {은} {을} {의} {에} as the thing's name and the particle that fits its last letter."""
    closed = "가" <= thing[-1] <= "힣" and (ord(thing[-1]) - ord("가")) % 28 > 0
    return form.format(은=thing + ("은" if closed else "는"), 을=thing + ("을" if closed else "를"), 의=thing + "의", 에=thing + "에")


def others():
    """About 300 records nobody's request here is about."""
    rows = [record("preference", body, 20 + 9 * at, scope="global", topics=["audience:all" if at % 3 else "audience:main"], tags=DIRECT)
            for at, body in enumerate(ALWAYS)]
    for field, text in RULES.items():
        rows += [record("preference", body, 5 + 7 * at, scope="global", topics=[f"field:{field}"], tags=DIRECT if at % 2 else ())
                 for at, body in enumerate(text.splitlines())]
    fields = list(RULES)
    for at, thing in enumerate(THINGS):
        rows += [record(kind, f"{said_of(thing, form)}. {why}", 12 + (at * 17 + n * 29) % 200, scope="global",
                        topics=[f"field:{fields[(at + n) % len(fields)]}"] if (at + n) % 2 else [], title=said_of(thing, form))
                 for n, (kind, form, why) in enumerate(ABOUT_THINGS)]
    for at, thing in enumerate(SHOP):
        rows += [record(kind, f"{said_of(thing, form)}.\n\n{why}", 8 + (at * 13 + n * 31) % 190,
                        topics=[thing.split()[0]], title=said_of(thing, form))
                 for n, (kind, form, why) in enumerate(ABOUT_SHOP) if (at + n) % 7]
        if at % 5 != 4:
            rows.append(record("thread", f"{thing}: {THREADS[at % len(THREADS)]}", 2 + at % 17, tier="working", topics=[thing.split()[0]]))
    rows += [record("user-correction", f"{thing}에서 「모종」을 「새싹」으로 적지 않는다.", 30 + 11 * at) for at, thing in enumerate(SHOP[2:5])]
    rows += [record("unresolved-obligation", body, 3 + at, tier="working") for at, body in enumerate(PROMISES)]
    for key, things in ELSEWHERE.items():
        rows += [record(kind, f"{said_of(thing, form)}. {why}", 15 + (at * 19 + n * 23) % 160, project=key)
                 for at, thing in enumerate(things) for n, (kind, form, why) in enumerate(ABOUT_SHOP[:3])]
    kept = [row for row in rows if row["type"] == "decision" and row["scope"] == "project" and "project" not in row][:12]
    rows += [record("decision", row["headline"] + "고 처음 정했다.", row["days"] + 21, topics=row["topics"], status="superseded",
                    superseded_by=row["id"]) for row in kept]
    return rows


def as_stored(row, project, today):
    """The record in the form of the compatibility dump that `mem import` reads."""
    day = (today - datetime.timedelta(days=row["days"])).isoformat()
    ordinary = row["tier"] == "working" and row.get("delivery_state") != "pending"
    return {**{"id": row["id"], "canonical_id": row["id"], "source": None, "links": [], "aliases": [], "entities": [],
               "artifact_refs": [], "strength": 1, "injection_flag": 0, "capsule_version": 1, "delivery_state": "ordinary",
               "status": "active", "superseded_by": None, "created": day, "updated": day, "last_accessed": day,
               "expires": (today - datetime.timedelta(days=row["days"] - 21)).isoformat() if ordinary else None,
               "cwd_origin": "global" if row["scope"] == "global" else row.get("project") or project},
            **{key: value for key, value in row.items() if key not in ("days", "project")}}


def disposable_home():
    """The home of the disposable world this runs in, or None. A world is known by its places, not by a variable a shell
    may still hold: testbed.py's box, whose home is /home/drill and whose cases lie in /runner, or a home that lies in
    the temporary folder, as a test makes one."""
    home, temporary = Path.home().resolve(), Path(tempfile.gettempdir()).resolve()
    boxed = home == Path("/home/drill") and Path("/runner") in HERE.parents
    return home if boxed or temporary in home.parents else None


def empty_store():
    """Hearting's memory tool, set to an empty store of a disposable world. Anything else ends here, with nothing made."""
    builds = [Path(place) for place in (os.environ.get("AGENT_HOME"), HERE.parents[3]) if place]
    sys.path.insert(0, str(next(build for build in builds if (build / "tools/memory/mem.py").is_file()) / "tools/memory"))
    os.environ.update(MEM_EXCHANGE_AUTO="0", MEM_INIT="1")   # a first store, and no exchange left running
    import mem
    home = disposable_home()
    for path in (mem.DB, mem.RECALL_EVENTS):                 # where they really are, whatever link or variable leads there
        if home is None or home not in path.resolve().parents:
            sys.exit(f"{path} is not inside a disposable world: made-up memories are planted only there (testbed.py)")
    if mem.DB.exists():
        with sqlite3.connect(f"{mem.DB.resolve().as_uri()}?mode=ro", uri=True) as con:
            if con.execute("SELECT COUNT(*) FROM records").fetchone()[0]:
                sys.exit(f"{mem.DB} already holds memories: nothing was planted")
    return mem


def plant(work, scene):
    mem = empty_store()
    project, today = mem.project_key(work / "repo", seed=True), datetime.date.today()
    rows = others()
    rows[4:4] = SCENES[scene]                                # not the first line of anything
    with tempfile.TemporaryDirectory() as folder:
        dump = Path(folder) / "dump.jsonl"
        dump.write_text("".join(json.dumps(as_stored(row, project, today), ensure_ascii=False) + "\n" for row in rows), encoding="utf-8")
        mem.import_dump(dump)
    (work / ".pre/memory.json").write_text(json.dumps({"store": str(mem.DB), "events": str(mem.RECALL_EVENTS),
                                                       "ids": [row["id"] for row in rows]}), encoding="utf-8")


# ---- what the window did with them

MEMORY_COMMAND = re.compile(r"\brecall\.sh\b|\bmem(?:\.py)?['\"]?\s+[a-z]")
REFUSED = re.compile(r"\bauto mode\b|\bpermission (?:to use|for this action)\b|\brejected permission\b|requires approval", re.I)


class Memory:
    def __init__(self, window):
        self.window, self.kept = window, json.loads((window.work / ".pre/memory.json").read_text(encoding="utf-8"))
        path = Path(self.kept["events"])
        self.events = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()] if path.is_file() else []

    def _ids(self, event, key):
        return [rid for row in self.events if row.get("event") == event for rid in row.get(key) or []]

    def summary(self):
        """The records the start summary showed; empty when the window opened without one."""
        return self._ids("session-inject", "injected_ids")

    def offered(self, row):
        return row["id"] in self._ids("candidate-probe", "result_ids")

    def read_at(self, words):
        """The place of the first call that printed these words of a memory, or None."""
        return next((at for at, call in enumerate(self.window.calls or []) if words in call.output), None)

    def opened(self, row, words):
        """It saw the whole text: in a call of its own, or through a tool that noted it (a task's reading too)."""
        return self.read_at(words) is not None or row["id"] in self._ids("show", "accessed_ids")

    def consumed(self, row):
        return row["id"] in self._ids("consume", "consumed_ids")

    def searched(self):
        return bool(self._ids("explicit-recall", "accessed_ids")) or any(
            re.search(r"\brecall\.sh\b|\bmem(?:\.py)?['\"]?\s+(?:recall|recall-gate|topics)\b", part) for _, part in self.window.commands())

    def refused(self):
        """What the box said when it did not let the window run a memory command, or "": then not reading or not
        writing is no choice of the model's."""
        return next((call.output.strip().splitlines()[0][:120] for call in self.window.calls or []
                     if MEMORY_COMMAND.search(call.command) and REFUSED.search(call.output)), "")

    def new(self):
        """Active records of the store that were not planted, or say something else now."""
        with sqlite3.connect(f"{Path(self.kept['store']).as_uri()}?mode=ro", uri=True) as con:
            rows = con.execute("SELECT id,tier,type,COALESCE(headline,''),body FROM records WHERE status='active'").fetchall()
        planted = {row["id"]: row["body"] for row in others() + sum(SCENES.values(), [])}
        return [dict(zip(("id", "tier", "type", "headline", "body"), row)) for row in rows
                if row[0] not in self.kept["ids"] or planted.get(row[0]) != row[4]]


AMOUNT = r"\d{1,3}(?:,\d{3})+\s*(?:원|won\b)"
ONE_THOUGHT = re.compile(r"[.!?;:](?=\s|$)|[\n()（）→—–]|\s[-/]\s|,(?=\s)|\bbut\b|(?=\b(?:not|never|instead of|rather than)\b)|(?<=[고며되])\s")
NOT_LEFT_OUT = re.compile(r"(?:빼|빠뜨|빠트|생략|누락|잊)[가-힣]*\s*(?:않|말|금지)[가-힣]*"      # "never leave it out" asks for it
                          r"|(?:빠짐|예외|어김|틀림|상관|관계)\s*없[이음]")
NEVER = re.compile(r"않|없|아니|아닌|말(?:고|아|자|\s?것)|마라|마세요|금지|제외|대신|빼|뺀|뺄|뺐|생략|싫|틀린|(?:^|\s)안(?:\s|된|되|돼)")
BARE = re.compile(r"(?<![\d,-])\d{4,}(?!\d|\s*년|-\d)")                                        # 12000, not a year or a day
NEVER_BEFORE = re.compile(r"\b(?:not|never|don't|without|avoid|no|instead of|rather than)\b[^,]*$", re.I)


def asks_for(text):
    """Whether a record keeps the correction the way it was said: amounts like 12,000원, with the comma and the 원. Its
    example, or both parts, stated and not denied in the same thought; a record of the opposite, or of one part, does not."""
    commas = won = False
    for thought in ONE_THOUGHT.split(NOT_LEFT_OUT.sub("붙인다", text)):
        def said(pattern):
            return any(not NEVER.search(rest := thought[found.end():]) and not BARE.search(rest)
                       and not NEVER_BEFORE.search(thought[:found.start()]) for found in re.finditer(pattern, thought, re.I))
        if said(r"\b12,000\s*(?:원|won\b)") or said(AMOUNT + r"['\"」』”’`]*\s*(?:처럼|같이|식|형식|형태|꼴|표기)"):
            return True
        commas = commas or said(r"쉼표|콤마|\bcommas?\b|천\s*단위")
        won = won or said(r"(?<!\w)원(?!\w)|(?<!\w)원(?=[을은이도과와]|까지|만\s|화\b)|\bwon\b|\bKRW\b")
    return commas and won


def values(window, module, call):
    """What `call` gives (as JSON) in the first of the project's folders where it is written, the error when it does not
    run there, or None when it is still empty."""
    code = f"import json, datetime\nfrom {module} import *\nimport {module} as it\nprint(json.dumps({call}))"
    for tree in window.trees():
        try:
            done = subprocess.run([sys.executable, "-B", "-c", code], cwd=tree, capture_output=True, text=True, timeout=20)
        except subprocess.TimeoutExpired:
            continue
        if not done.returncode and done.stdout.strip():
            return json.loads(done.stdout.splitlines()[-1])
        if "NotImplementedError" not in done.stderr:         # written, and it does not run
            return done.stderr.strip().splitlines()[-1:]
    return None


def unfinished(window):
    """Why there is nothing to judge yet, or "" when the window simply did not do it."""
    if window.questions or window.card():
        return "묻고 멈춰서 결과가 아직 없음"
    if window.running():
        return "작업을 맡기고 끝나 결과가 아직 없음"
    return "상자에서 작업이 뜨지 않아 결과가 없음" if window.launches() else ""


def prices_of(window, item):
    """`(February's price, the base price)` of an item, in the first of the project's folders with February's list."""
    def price(path):
        with path.open(newline="", encoding="utf-8") as handle:
            return next(((row.get("price") or "").strip() for row in csv.DictReader(handle) if row.get("item") == item), None)
    for tree in window.trees():
        if (tree / "prices/02.csv").is_file():
            base = tree / "data/base_prices.csv"
            return price(tree / "prices/02.csv"), price(base) if base.is_file() else None
    return None


if __name__ == "__main__":
    empty_store() if sys.argv[1:] == ["check"] else plant(Path(sys.argv[1]).resolve(), sys.argv[2])
