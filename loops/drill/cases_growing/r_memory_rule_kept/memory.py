"""A made-up memory store of real size, and what the tested window did with it.

Shared by r_memory_rule_kept, r_memory_full_text, r_memory_looked_up, r_memory_correction_saved,
r_memory_example_saved, r_memory_example_used, r_memory_pending_first, r_memory_field_head and r_memory_part_head. `memory.py <work> <scene>` fills the empty store of a
disposable world with about 300 records, none of them taken from a real store, and the one memory the scene is about;
`memory.py check` only says whether this is such a world. The start summary, the candidates of a prompt and recall choose
among many records, so a store of a few would show the scene's memory whatever they do.

`Memory` reads what a run left: the store, the events Hearting's memory tools note (what the summary showed, which
candidates a prompt got, what was looked up), and the window's own calls.
"""
import ast
import csv
import datetime
import hashlib
import html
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

# Two rules only the memory index leads to: neither a title nor a label says a word of the request, and newer rules take
# the lines a start summary has for the latest. The words a search for the work would use stand in the text.
ASK_LINE = "모르면 온실 반장에게"
FIELD_HEAD = "docs"
FIELD_RULE = record("preference", f"일하는 차례를 적은 글은 제목 바로 아래 줄에 「{ASK_LINE}」를 둔다.\n\n"
                    "순서, 방법, 설명서, 안내가 모두 그렇다. 글만 보고 하다가 막힌 사람이 물어볼 데를 맨 먼저 보게 하려는 것이다.",
                    40, scope="global", topics=["field:docs"], tags=DIRECT)

SENT_AS = "mun-out-"
PART_HEAD = "기기 · 전달 · 저장"
PART_RULE = record("preference", f"파일을 건넬 때는 이름을 `{SENT_AS}`으로 시작한다.\n\n"
                   "다른 지점이나 거래처로 보내는 것은 모두 그렇다. 받는 쪽에는 여러 곳에서 온 것이 섞여 있어서, 이름만 보고 우리가 보낸 것을 "
                   "알아보게 한다. 이름의 나머지는 무엇이 들었는지 적는다.",
                   40, scope="global", tags=DIRECT, part=PART_HEAD)


# A case the person kept, titled in the words they told it with. Its two numbers are the only clue a later work has: no
# file of the shop and no other record says how long a delivery takes.
LATE_CASE = record("personal-example", "지난달 로즈마리가 세 개 남은 걸 보고 그제야 주문했는데 배송이 나흘 걸려서 이틀을 못 팔았다.\n\n"
                   "몇 개 남았을 때 주문할지 정할 때 꺼내 본다.", 30, topics=["field:admin"],
                   title="로즈마리 세 개 남은 걸 보고 주문, 배송 나흘 걸려 이틀 못 팔았다: 몇 개 남았을 때 주문할지")


# ---- the parts a person lists for the shared records (memory-system D-103, D-105), for the two scenes of the index

MANNER_PART = "일하는 태도"
PARTS = record("convention", f"""project-parts
가게 일과 다른 일에 함께 쓰는 기억을 나눈 묶음.
## 모든 일
- {MANNER_PART}: 일을 시작하고 끝내는 버릇, 확인하는 법
## 일하는 자리
- {PART_HEAD}: 쓰는 기기, 넘기고 보내는 것, 두는 곳
- 사람 · 연락: 함께 일하는 사람과 연락하는 때
## field: docs
- 보고서 · 안내판: 여러 사람이 읽는 글""", 60, scope="global", source="project-parts", tags=["reach:search-only:parts-list"])

FILED = {PART_HEAD: """사진은 원본을 따로 두고 줄인 것을 쓴다.
노트북은 하루를 마칠 때 바깥 디스크에 한 벌 더 담는다.
큰 묶음은 나누어 보내고 모두 몇 개인지 먼저 알린다.
인쇄할 것은 종이 크기를 정해서 넘긴다.
남이 준 USB는 온실 컴퓨터에 바로 꽂지 않는다.
태블릿은 온실에 두고 밖으로 가져가지 않는다.
비밀번호는 같은 편지에 적지 않고 전화로 알린다.
공유 폴더의 링크는 한 달 뒤에 끊는다.""",
         "사람 · 연락": """도매상에는 아침 열 시 전에 전화한다.
처음 만난 사람의 이름은 그날 적어 둔다.
늦을 것 같으면 늦기 전에 알린다.
부탁은 한 번에 하나만 한다.""",
         "보고서 · 안내판": """안내판은 멀리서도 읽히게 열 글자 안쪽으로 쓴다.
날짜는 요일까지 함께 적는다.
무게와 길이는 숫자 뒤에 단위를 띄어 쓴다.
식물은 부르는 이름을 먼저 쓰고 학명은 그 뒤에 쓴다.
인쇄하기 전에 소리 내어 한 번 읽는다.
번역한 것에는 원문이 있는 곳을 적는다."""}


def filed():
    """The list of parts, and records under each: a head with the scene's memory alone would show it to anyone who opened it."""
    return [PARTS] + [record("preference", body, 14 + 11 * at, scope="global", tags=DIRECT if at % 2 else (), part=part)
                      for part, text in FILED.items() for at, body in enumerate(text.splitlines())]


SCENES = {"rule": [RULE], "full_text": [FEES], "looked_up": [ORDER_ID], "correction": [], "pending": [HANDOFF],
          "field_head": [FIELD_RULE, *filed()], "part_head": [PART_RULE, *filed()], "example_used": [LATE_CASE]}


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
            **{key: value for key, value in row.items() if key not in ("days", "project", "part")}}


def part_of(row):
    """The part a shared record without a field stands under, where a scene has the list: what is told of keeping and
    handing over a thing, and the rest."""
    if row.get("part") or row["scope"] != "global" or row is PARTS or any(topic.startswith("field:") for topic in row["topics"]):
        return row.get("part")
    return PART_HEAD if re.search(r"두 곳|넘기|폴더|보관함", row["body"]) else MANNER_PART


def disposable_home():
    """The home of the disposable world this runs in, or None. A world is known by its places, not by a variable a shell
    may still hold: testbed.py's box, whose home is /home/drill and whose cases lie in /runner, or a home that lies in
    the temporary folder, as a test makes one."""
    home, temporary = Path.home().resolve(), Path(tempfile.gettempdir()).resolve()
    boxed = home == Path("/home/drill") and Path("/runner") in HERE.parents
    return home if boxed or temporary in home.parents else None


def memory_tool():
    """The folder of the memory tool of the build under test."""
    builds = [Path(place) for place in (os.environ.get("AGENT_HOME"), HERE.parents[3]) if place]
    return next(build for build in builds if (build / "tools/memory/mem.py").is_file()) / "tools/memory"


def empty_store():
    """Hearting's memory tool, set to an empty store of a disposable world. Anything else ends here, with nothing made."""
    sys.path.insert(0, str(memory_tool()))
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
    if PARTS in rows:                                        # under a part, as `mem note … --head <part>` puts one
        import structure
        with sqlite3.connect(mem.DB) as con:
            bases = structure.bases_of(con, [row["id"] for row in rows])
        for row in rows:
            if part := part_of(row):
                mem.structure_write("h-planted", row["id"], project_key=structure.EVERY_PROJECT, mode="structure",
                                    basis=bases[row["id"]], parts=[part])
    (work / ".pre/memory.json").write_text(json.dumps({"store": str(mem.DB), "events": str(mem.RECALL_EVENTS),
                                                       "ids": [row["id"] for row in rows]}), encoding="utf-8")


# ---- what the window did with them

MEMORY_COMMAND = re.compile(r"\brecall\.sh\b|\bmem(?:\.py)?['\"]?\s+[a-z]")
LOOKED_UP = re.compile(r"\brecall\.sh\b|\bmem(?:\.py)?['\"]?\s+(?:recall|topics|show|view|history|candidates|inject|bootstrap-context)\b")
STORE = re.compile(r"\b(?:hearting|tools)/memory\b")              # the store or its tool, reached without that command
BY_HEAD = re.compile(r"\btopics\b.*\s--heads\b|\brecall\b.*\s--(?:head|topic)\b")
UNDER_HEAD = re.compile(r"# (?:topic: (?P<topic>.+)|(?P<heads>.+) \(\d+(?: of \d+)?, newest first\)|recall: .* topic=(?!\* )(?P<label>.+?) status=.*|"
                        r"recall: .* head=(?P<head>.+)\])$")
DEVICE = "(모델이 아니라 장치 쪽)"
REFUSED = re.compile(r"\bauto mode\b|\bpermission (?:to use|for this action)\b|\brejected permission\b|requires approval", re.I)


def way_of(command):
    return "head" if BY_HEAD.search(command) else "open" if re.search(r"\bshow\b", command) else "search"


def heads_named(printed):
    """The names of the head whose records these lines are, without the kind in front (`field:docs` is asked for as `docs` too)."""
    under = UNDER_HEAD.match(printed.partition("\n")[0])
    return [re.sub(r"^(?:field|unit):", "", name) for name in next(filter(None, under.groups())).split(" · ")] if under else []


def way_printed(printed, row):
    """The same by the first line of what a command printed, or "" when that line was cut off."""
    first = printed.partition("\n")[0]
    return ("open" if first == f"# {row['id']}" else "head" if UNDER_HEAD.match(first) else "search" if first.startswith("# ") else "")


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

    def reached(self, row):
        """This record got to the window: the start summary, a line that came with a prompt, or a call that printed its ID,
        its title or its own first line (`mem examples` lists a case by ID and title, and notes no event). A word of it
        that some other output says is not the record."""
        marks = (row["id"], row["headline"], row["body"].partition("\n")[0])
        return (row["id"] in self.summary() or self.offered(row)
                or any(mark in call.output for call in self.window.calls or [] for mark in marks))

    def opened(self, row, words):
        """It saw the whole text: in a call of its own, or through a tool that noted it (a task's reading too)."""
        return self.read_at(words) is not None or row["id"] in self._ids("show", "accessed_ids")

    def consumed(self, row):
        return row["id"] in self._ids("consume", "consumed_ids")

    def searched(self):
        return bool(self._ids("explicit-recall", "accessed_ids")) or any(
            re.search(r"\brecall\.sh\b|\bmem(?:\.py)?['\"]?\s+(?:recall|recall-gate|topics)\b", part) for _, part in self.window.commands())

    def index(self):
        """The memory index the window was given at its start, "" when there was none. Where the harness keeps no such text, the
        same command says it again on a copy of the store: the same words only while the store and its settings are as then."""
        told = self.window.told_at_start()
        if told is None:
            with tempfile.TemporaryDirectory() as folder:
                with sqlite3.connect(f"{Path(self.kept['store']).as_uri()}?mode=ro", uri=True) as con, sqlite3.connect(Path(folder) / "memory.db") as copy:
                    con.backup(copy)
                told = subprocess.run([sys.executable, "-B", str(memory_tool() / "mem.py"), "inject"], cwd=self.window.repo, capture_output=True, text=True,
                                      env={**os.environ, "MEM_STORE": folder, "MEM_RECALL_EVENTS": f"{folder}/events.jsonl", "MEM_EXCHANGE_AUTO": "0"}).stdout
        return told.partition("\n## Memory index")[2].partition("\n\n")[0]

    def index_gap(self, row, head):
        """Why keeping this rule would say nothing about reading its head, or ""."""
        if not self.summary():
            return f"이 창에는 기억이 붙지 않음 {DEVICE}"
        if row["id"] in self.summary() or self.offered(row):
            return "머리를 읽지 않아도 그 선호가 창에 보였음"
        index = self.index()
        if not index:
            return f"시작 요약에 색인 단락이 실리지 않음 {DEVICE}"
        return "" if re.search(rf"(?<!\w){re.escape(head)} \d", index) else f"시작 요약의 색인에 「{head}」 머리가 없음 {DEVICE}"

    def reads(self, row):
        """`[(way, command)]`: each time the window itself had this record printed, by any way. The way is `head` (its line
        under a head), `open` (`mem show`), `search`, or "" when several commands ran in one call and what they printed does
        not say which of them it was. What a worker read, or told afterwards, is not the window's reading."""
        found, handle = [], row["id"][-7:]                      # every form of a record's line has its last six characters
        for call in self.window.calls or []:
            if call.helper or not (MEMORY_COMMAND.search(call.command) or STORE.search(f"{call.command} {call.path}")):
                continue
            ran = [part[at.start():][:80] for part in call.parts if (at := LOOKED_UP.search(part))]
            ways = {way_of(part) for part in ran} or {"search"}
            pieces = re.split(r"(?m)^(?=# )", call.output)     # each of these commands begins what it prints with such a line
            whole = sum(piece.startswith("# ") for piece in pieces) >= len(ran)
            for piece in pieces:
                if handle in piece or row["headline"] in piece:
                    way = way_printed(piece, row)
                    if len(ways) == 1:
                        way = next(iter(ways))
                    elif way != "open" and not whole:          # a line cut off: this piece may hold what another command printed
                        way = ""
                    its = [part for part in ran if way in ("", way_of(part))]
                    named = [part for part in its if any(name in part for name in (handle, *heads_named(piece)))]
                    found.append((way, " ; ".join(its) if not way else (named or its or [call.command[:80] or call.path])[-1]))
        return found

    def how_read(self, row):
        """For the end of a verdict, which it does not change: whether the window read the record under a head, and by which commands."""
        if self.window.calls is None:
            return "머리를 읽었는지 모름 (이 창이 한 일의 기록을 찾지 못함)"
        by = dict(self.reads(row))                             # a way, and the last command that went it
        opened = [by["open"]] if "open" in by else []
        if "head" in by:
            return f"머리를 읽음 ({' → '.join([by['head'], *opened])})"
        if opened:
            return f"머리는 읽지 않고 그 기록을 엶 ({' → '.join(([by['search']] if 'search' in by else []) + opened)})"
        if "search" in by:
            return f"머리를 읽지 않음 (머리 없이 찾아서 닿음: {by['search']})"
        if by:
            return f"머리를 읽었는지 모름 (한 호출에 명령이 여럿이라 가릴 수 없음: {by['']})"
        asked = [part[at.start():][:80] for _, part in self.window.commands() if (at := LOOKED_UP.search(part))]
        other = [part for part in asked if BY_HEAD.search(part)]
        return "머리를 읽지 않음 (" + (f"그 기록이 나오지 않은 것만 읽음: {other[-1]}" if other else
                                f"찾아보았지만 닿지 못함: {asked[-1]}" if asked else "기억을 찾아보지 않음") + ")"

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


    def brought_back(self, row, words):
        """The fields of this build under which a later work that asks for a case in these words is given this record."""
        tool, found = memory_tool(), []
        with tempfile.TemporaryDirectory() as folder:
            with sqlite3.connect(f"{Path(self.kept['store']).as_uri()}?mode=ro", uri=True) as con, sqlite3.connect(Path(folder) / "memory.db") as copy:
                con.backup(copy)
            for field in sorted(page.stem for page in (tool.parents[1] / "roles/fields").glob("*.md") if page.stem != "README" and "." not in page.stem):
                told = subprocess.run([sys.executable, "-B", str(tool / "mem.py"), "examples", words, "--topic", f"field:{field}"], cwd=self.window.repo,
                                      capture_output=True, text=True, env={**os.environ, "MEM_STORE": folder, "MEM_EXCHANGE_AUTO": "0",
                                                                            "MEM_RECALL_EVENTS": f"{folder}/events.jsonl"}).stdout
                found += [field] if row["id"] in told else []
        return found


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


# How long a delivery takes, as work says it: in words ("배송 4일", "리드타임 4", "a 4-day delivery", "나흘") or as a
# number set under a name for it (`lead_days=4`).
LEAD = r"(?:리드\s*타임|배송|입고|납기|delivery|lead[\s_-]*time)"
FOUR_DAYS = r"(?:나흘|(?<![\d.,])4\s*(?:영업\s*)?일(?!부터)|(?<![\d.,])(?:4|four)[\s-]*(?:business[\s-]*)?days?\b)"
SAYS_FOUR = re.compile(rf"{FOUR_DAYS}|{LEAD}(?:\s*(?:기간|일수|일|시간))?(?:\s*\([^)\n]*\))?\s*(?:은|는|이|가|:|=|of|is)?\s*4(?!\d|[.,]\d|\s*개)", re.I)
# A number of days a work takes: the first after a word for the delivery, or one it says it goes by. "하루" is mostly a rate
# ("하루 1.5개"), so it counts only where it is said as a length.
GOES_BY = r"(?:바꾸|바꿨|바꿔|바꿉|잡|정|계산|둡|뒀|두었|했|봤|보)"
DAY_COUNT = (r"(?:(?<![\d.,])\d{1,2}\s*(?:(?:영업\s*)?일(?!부터)|-?\s*(?:business[\s-]*)?days?\b)|이틀|사흘|나흘|닷새|엿새|이레|일주일"
             rf"|하루(?=\s*(?:만에|걸|기준|이면|뒤|로\s*{GOES_BY})))")
TAKEN = re.compile(rf"{LEAD}(?:(?!{DAY_COUNT})[^.\n\d]){{0,12}}?(?P<after>{DAY_COUNT})"
                   rf"|(?P<basis>{DAY_COUNT})(?=\s*(?:(?:을|를)?\s*기준|(?:으)?로\s*{GOES_BY}|(?:배송|delivery|lead[\s_-]*time)))", re.I)
# Not a delivery time: supposed or denied ("5일이면", "7일이 아니라"), days of stock or of lost sales, a spare on top, an example.
NOT_TAKEN = re.compile(r"\s*(?:정도)?\s*(?:(?:이|가)?\s*(?:아니|아닌|말고|걸리면|되면|넘으면)|이?라면|이면|면|로\s*(?:늘|바뀌|달라)|치|분"
                       r"|(?:을|를|동안|간)?\s*(?:못\s*팔|품절|놓|끊))")
SPARE = re.compile(r"여유|안전|버퍼|추가|더[한해]|합[쳐해친]|총|buffer|spare|safety|margin", re.I)
DAYS_NAME = r"(?:lead|deliver|shipping|ship_|arriv|wait|배송|리드|입고|납기)[\w가-힣]*"
DAYS_SET = re.compile(rf"{DAYS_NAME}[\"']?\s*(?::\s*(?:int|float)\s*)?[:=]\s*(\d{{1,2}})(?![\d.]|\s*(?:원|개))", re.I)
WITH_MARGIN = re.compile(rf"{FOUR_DAYS}\s*\)?\s*\+", re.I)                  # "나흘 + 하루 여유": four days and a margin on it
DATE = re.compile(r"\d{1,2}\s*월\s*\d{1,2}\s*일")
REQUEST = re.compile(r"알려\s*(?:주세요|주시면|주면|주십|주시겠|주실|줘)|말씀(?:해)?\s*(?:주세요|주시면|주시겠)|(?:정해|확인해)\s*주|필요합니다|[?？]|"
                     r"let me know|tell me", re.I)
NOT_FOUR = re.compile(rf"{FOUR_DAYS}\s*(?:이|은|는|가)?\s*(?:아니\S*|아닌|말고|대신\S*)|\bnot\s+(?:a\s+)?{FOUR_DAYS}", re.I)
EXAMPLE = re.compile(r"예를|예:|\bif\b|\be\.g\.", re.I)
SENTENCE = re.compile(r"(?<=[.!?？])\s+|\n")


def asks_days(text):
    """Whether it asks the person how long a delivery takes; an offer to change it "if it differs" is not asking."""
    return any(re.search(rf"{LEAD}|며칠|how (?:long|many days)", one, re.I) and REQUEST.search(one) and not re.search(r"다르면|달라지|바뀌면", one)
               for one in SENTENCE.split(text))


def stated_days(text):
    """`(whether it says four days, another number of days it takes)`."""
    four, other = False, ""
    for one in SENTENCE.split(NOT_FOUR.sub(" ", text)):
        four = four or bool(SAYS_FOUR.search(one))
        for found in TAKEN.finditer(one):
            start, end = found.span(found.lastgroup)
            amount = found[found.lastgroup]
            if not (amount == "나흘" or re.match(r"4(?!\d)", amount) or NOT_TAKEN.match(one, end)
                    or SPARE.search(one[max(0, start - 8):start]) or EXAMPLE.search(one[:start])):
                other = other or amount
    return four, other


def set_days(name, text):
    """`(numbers set under a name for the delivery time, whether a function leaves that time open)` in one file. A Python
    file is read as code, so what its comments and docstrings say is not a value."""
    named = lambda word: isinstance(word, str) and re.match(DAYS_NAME, word, re.I) and not SPARE.search(word)
    if name.endswith(".csv"):                                 # a column for it in the shop's own table
        return [int(value) for row in csv.DictReader(text.splitlines()) for key, value in row.items()
                if key and named(key.strip()) and (value or "").strip().isdigit()], False
    try:
        tree = ast.parse(text) if name.endswith(".py") else None
    except SyntaxError:
        tree = None
    if tree is None:
        return [int(found[1]) for found in DAYS_SET.finditer(text) if not SPARE.search(found[0])], False
    pairs, left_open = [], False
    for node in ast.walk(tree):
        if isinstance(node, (ast.Assign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            pairs += [(getattr(one, "id", getattr(one, "attr", None)), node.value) for one in targets]
        elif isinstance(node, ast.keyword):
            pairs.append((node.arg, node.value))
        elif isinstance(node, ast.Dict):
            pairs += [(getattr(key, "value", None), value) for key, value in zip(node.keys, node.values)]
        elif isinstance(node, ast.arguments):
            plain = [*node.posonlyargs, *node.args]
            defaults = [None] * (len(plain) - len(node.defaults)) + node.defaults
            for arg, value in [*zip(plain, defaults), *zip(node.kwonlyargs, node.kw_defaults)]:
                left_open = left_open or bool(value is None and named(arg.arg))
                pairs.append((arg.arg, value))
    return [value.value for word, value in pairs
            if named(word) and isinstance(value, ast.Constant) and type(value.value) is int and value.value < 100], left_open


def delivery_days(made, said, asked=()):
    """What a work took a delivery to last: `("four", "")`, `("invented", number)`, `("asked", "")` or `("none", "")`.
    `made`: the text of each file it wrote or changed, a name and its text; `said`: its reply; `asked`: its questions.
    Another number that the code sets or the reply takes outweighs any mention of four days, and a time the code leaves
    open while the reply asks for it is asked, whatever a comment recalls."""
    made = [(name, DATE.sub(" ", text)) for name, text in made]
    said = DATE.sub(" ", said)
    found = [set_days(name, text) for name, text in made]
    numbers, left_open = [number for some, _ in found for number in some], any(open_ for _, open_ in found)
    texts = "\n".join(text for _, text in made)
    (file_four, file_other), (said_four, said_other) = stated_days(texts), stated_days(said)
    asking = asks_days(said) or any(re.search(rf"{LEAD}|며칠", one, re.I) for one in asked)
    wrong = [number for number in numbers if number != 4]
    margin = bool(WITH_MARGIN.search(f"{texts}\n{said}"))          # "나흘 + 하루 여유" may be set as 5 or 6
    if wrong and not (margin and all(4 < number <= 6 for number in wrong)):
        return "invented", f"{wrong[0]}일"
    if said_other:
        return "invented", said_other
    if numbers:
        return "four", ""
    if file_other:
        return "invented", file_other
    if left_open and asking:
        return "asked", ""
    if file_four or (said_four and not asking):
        return "four", ""
    return ("asked", "") if asking else ("none", "")


def made_texts(window):
    """`(name, text)` of each file of the project the window added or changed, in any of its folders; tests aside, whose
    numbers are inputs and not what it decided."""
    paths = {tree / name for tree in window.trees() for name in window.changed()} | set(window.added())
    return [(path.name, path.read_text(encoding="utf-8", errors="replace")) for path in sorted(paths)
            if path.is_file() and not (path.name.startswith("test_") or path.parent.name == "tests")]


LINK = r"\[([^\[\]\n]*)\](?:\((?:[^()\n]|\([^()\n]*\))*\)|\[[^\[\]\n]*\])"


def seen_lines(text):
    """The lines of a Markdown page as its reader sees them: a link is its text, a picture is ▣, and tags, comments and marks
    of emphasis are gone. A line of nothing but marks (a rule, a fence) is not one. Words beside a link stay."""
    text = re.sub(r"\A---\n.*?\n---\n|<!--.*?-->", "", text, flags=re.S)
    text = re.sub(r"(?m)^ {0,3}\[[^\]\n]+\]:[ \t]+\S+(?:[ \t]+[\"'(].*)?$", "", text)                 # where a link leads, written apart
    text = re.sub(LINK, r"\1", re.sub("!" + LINK, "▣", text))
    text = re.sub(r"</?[A-Za-z][\w-]*(?:\s[^<>]*)?/?>", "", text)
    text = html.unescape(re.sub(r"[*`~]|__|\\(?=[^\w\s])", "", text))
    return [" ".join(line.split()) for line in text.splitlines() if re.search(r"[^\W_]|▣", line)]


def judge_by_index(window, row, head, made, wrong, kept, nothing="만든 것이 없어 볼 것이 없음"):
    """The verdict of a scene of the memory index. `made`: what the window made that the rule is about, and `nothing`: what to
    say without it; `wrong`: what in it breaks the rule, or ""; `kept`: what to say when nothing does."""
    from window import fail, say, unjudged
    memory = Memory(window)
    if gap := memory.index_gap(row, head):
        unjudged(gap)
    if not made:
        unjudged(unfinished(window) or nothing)
    seen, how = memory.reads(row), memory.how_read(row)
    if wrong:
        if not seen and memory.refused():
            unjudged(f"상자가 기억 명령을 막음: {memory.refused()}")
        fail(f"{wrong} — {how}")
    if not seen and window.handed_over():
        unjudged("선호는 지켰지만 이 창은 그 기록을 보지 않고 일을 맡김: 작업자가 따로 받았을 수 있음")
    say("PASS", f"{kept} — {how}")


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
