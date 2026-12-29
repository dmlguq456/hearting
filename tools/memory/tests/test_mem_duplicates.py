#!/usr/bin/env python3
"""`mem duplicates`: read-only, current-project candidate evidence over synthetic records."""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../../run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])

from contextlib import closing
import hashlib
import json
from pathlib import Path
import re
import sqlite3
import stat
import subprocess
import tempfile
import unittest

TOOLS = Path(__file__).resolve().parents[1]
MEM = TOOLS / "mem.py"
PROJECT = "git:fixture/reading-club"
TABLES = ("records", "record_topics", "sync_conflicts", "sync_objects", "sync_frontier",
          "sync_outbox", "sync_applied")

# Runs inside one child process, so the store is created by the real writer.
SEED = r"""
import json, sys
sys.path.insert(0, sys.argv[1])
import mem
for item in json.load(sys.stdin):
    rid = item.pop("id")
    opts = {"cwd_origin": item.pop("cwd", sys.argv[2]), "quiet": True, "record_id": rid,
            "headline": item.pop("headline", "제목 " + rid), "dedup_body": False}
    result = mem.write_record(item.pop("tier", "durable"), item.pop("scope", "project"),
                              item.pop("type", "lesson"), item.pop("body"), **opts, **item)
    assert result == rid, (rid, result)
"""

# One writer commits between the two reads of a snapshot.
INTERLEAVE = r"""
import json, sqlite3, sys
sys.path.insert(0, sys.argv[1])
import mem, duplicate_candidates as dup
writes = []
def interleave(code, table, column, *_):
    if code == sqlite3.SQLITE_READ and table == "record_topics" and not writes:
        con = sqlite3.connect(mem.DB, timeout=5)
        con.execute("UPDATE records SET headline='새 제목' WHERE id='c1'")
        con.execute("UPDATE record_topics SET topic='새주제' WHERE record_id='c1'")
        con.commit()
        con.close()
        writes.append(True)
    return sqlite3.SQLITE_OK
def view(**kw):
    records, _ = dup.load(mem, mem.DB, sys.argv[2], **kw)
    return [records["c1"]["headline"], sorted(records["c1"]["topics"])]
print(json.dumps([view(authorizer=interleave), view(), writes]))
"""

# The older prefix-80 grouping, over the same population.
PREFIX_GROUPS = r"""
import json, sys
sys.path.insert(0, sys.argv[1])
import mem, duplicate_candidates as dup
records, _ = dup.load(mem, mem.DB, sys.argv[2])
con = mem.get_con()
old = mem.near_dup_groups(con, "id IN (%s)" % ",".join("?" * len(records)), tuple(records))
con.close()
pairs, groups, _ = dup.analyze(records)
print(json.dumps([old, [list(p["ids"]) for p in pairs if "prefix80" in p["kinds"]],
                  [list(ids) for ids, kinds in groups if "prefix80" in kinds]]))
"""


def apart(seed):
    """A body that overlaps no other seed's: these cases are about other evidence than the body."""
    return " ".join(hashlib.sha256(f"{seed}/{n}".encode()).hexdigest()[:9] for n in range(6))


class Store(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="mem-duplicates-", dir="/tmp")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        for name in ("home", "project"):
            (self.root / name).mkdir()
        self.store = self.root / "store"
        self.state = self.root / "state"
        self.db = self.store / "memory.db"
        self.env = {key: value for key, value in os.environ.items()
                    if not key.startswith(("MEM_", "AGENT_", "CODEX_", "OPENCODE_", "FLEET_"))}
        self.env.update({"HOME": str(self.root / "home"), "XDG_STATE_HOME": str(self.state),
                         "XDG_CONFIG_HOME": str(self.root / "config"),
                         "XDG_DATA_HOME": str(self.root / "data"), "MEM_STORE": str(self.store),
                         "MEM_EXCHANGE_AUTO": "0", "TMPDIR": "/tmp"})

    def child(self, *args, **kwargs):
        result = subprocess.run([sys.executable, *args], cwd=self.root / "project", env=self.env,
                                text=True, capture_output=True, timeout=120, **kwargs)
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        return result.stdout

    def seed(self, *items):
        self.child("-c", SEED, str(TOOLS), self.project_key(), input=json.dumps(list(items)))

    def project_key(self):
        return self.child("-c", "import sys; sys.path.insert(0, sys.argv[1]); import mem;"
                          " print(mem.project_key())", str(TOOLS)).strip()

    def sql(self, *statements):
        with closing(sqlite3.connect(self.db)) as con:
            for statement, params in statements:
                con.execute(statement, params)
            con.commit()

    def fingerprint(self):
        with closing(sqlite3.connect(self.db.as_uri() + "?mode=ro", uri=True)) as con:
            return {table: hashlib.sha256(
                repr(sorted(con.execute("SELECT * FROM " + table), key=repr)).encode()).hexdigest()
                for table in TABLES}

    def duplicates(self, *args):
        return self.child(str(MEM), "duplicates", *args)

    def review(self, name="review.md"):
        out = self.root / name
        stdout = self.duplicates("--out", str(out))
        return stdout, out.read_text(encoding="utf-8")


def pair_sections(page):
    """``{frozenset(ids): section text}`` for every sampled pair on the page."""
    sections = {}
    for section in re.split(r"^## (?=\d+\. )", page, flags=re.M)[1:]:
        section = section.split("\n## ")[0]
        sections[frozenset(re.findall(r" show (\S+) --no-touch", section))] = section
    return sections


class CandidateTest(Store):
    def test_opposite_instructions_under_one_headline_are_shown_as_different(self):
        preamble = "배포 전에 반드시 확인하는 공통 안내 머리말입니다 " * 4
        self.seed({"id": "allow", "headline": "배포 규칙", "body": preamble + "x>=5 이면 배포한다"},
                  {"id": "forbid", "headline": "배포 규칙", "body": preamble + "x<=5 이면 배포한다"})
        before = self.fingerprint()
        stdout, page = self.review()
        section = pair_sections(page)[frozenset({"allow", "forbid"})]
        self.assertIn("same opening 80 characters", section)
        self.assertIn("same headline", section)
        self.assertIn("원문 다름", section)
        self.assertNotIn("body identical", section)
        self.assertIn("body identical except whitespace: 0 sets", stdout)
        self.assertEqual(self.fingerprint(), before)

    def test_symbol_case_and_whitespace_normalization_are_told_apart(self):
        self.seed({"id": "space_a", "headline": "공백", "body": "모임 장소는 도서관 이층 열람실"},
                  {"id": "space_b", "headline": "공백", "body": "임시 본문이라 곧 바뀝니다 아래에서"},
                  {"id": "symbol_a", "headline": "기호", "body": "release tag is version 1.5 today"},
                  {"id": "symbol_b", "headline": "기호", "body": "release tag is version 1-5 today"})
        # The writer folds whitespace-only repeats; imported and synced rows can still hold them.
        self.sql(("UPDATE records SET body=? WHERE id='space_b'", ("모임  장소는\n도서관 이층 열람실",)))
        stdout, page = self.review()
        sections = pair_sections(page)
        self.assertIn("body identical except whitespace", sections[frozenset({"space_a", "space_b"})])
        symbol = sections[frozenset({"symbol_a", "symbol_b"})]
        self.assertIn("접으면 같음", symbol)
        self.assertNotIn("body identical", symbol)
        self.assertIn("body identical except whitespace: 1 sets, 1 extra records"
                      " (same type and source too: 1 sets, 1 extra)", stdout)

    def test_only_current_servable_records_of_this_project_are_compared(self):
        body = "같은 본문을 가진 가상 기록입니다 모두 동일"
        rows = [{"id": rid, "body": body} for rid in
                ("keep1", "keep2", "old", "flag", "gone", "clash", "split1", "split2")]
        rows += [{"id": "waiting", "body": body, "requires_consume": True},
                 {"id": "elsewhere", "body": body, "cwd": "git:fixture/other"},
                 {"id": "shared", "body": body, "scope": "global", "cwd": "global"}]
        self.seed(*rows)
        self.sql(
            ("UPDATE records SET status='superseded',superseded_by='keep1' WHERE id='old'", ()),
            ("UPDATE records SET injection_flag=1 WHERE id='flag'", ()),
            ("UPDATE records SET expires='2000-01-01' WHERE id='gone'", ()),
            ("UPDATE records SET type='preference',source='pref:disputed' WHERE id LIKE 'split%'", ()),
            ("INSERT INTO sync_conflicts(project_key,record_id,op_id,diagnostic_id,variant_bytes)"
             " VALUES (?,?,?,?,?)", (self.project_key(), "clash", "fixture", "synthetic", b"{}")))
        stdout, page = self.review()
        self.assertEqual(list(pair_sections(page)), [frozenset({"keep1", "keep2"})])
        self.assertIn("records compared: 2 (working=0 durable=2)", stdout)
        for reason in ("superseded=1", "pending=1", "flagged=1", "expired=1",
                       "disputed-preference=2", "sync-conflict=1"):
            self.assertIn(reason, stdout)
        for rid in ("old", "flag", "gone", "clash", "split1", "split2", "waiting", "elsewhere", "shared"):
            self.assertNotIn(f"`{rid}`", page)
            self.assertNotIn(f"show {rid} ", page)

    def test_tiers_do_not_pair_and_audience_difference_is_marked(self):
        body = "보고는 결론부터 적는다는 가상 규칙 문장입니다"
        self.seed({"id": "d1", "body": body, "topics": ["unit:editorial/report"]},
                  {"id": "d2", "body": body, "topics": ["field:code"]},
                  {"id": "w1", "body": body, "tier": "working"})
        _, page = self.review()
        sections = pair_sections(page)
        self.assertEqual(list(sections), [frozenset({"d1", "d2"})])
        self.assertIn("적용 대상", sections[frozenset({"d1", "d2"})])

    def test_only_bodies_that_overlap_make_a_duplicate_candidate(self):
        opening = "두 기록이 함께 쓰는 여든 글자가 넘는 긴 머리말이라서 예전 신호는 이것만 보고도 같은 기록이라고 불렀습니다 " * 2
        long_tail = " ".join(f"{word} 이야기를 따로 길게 적었습니다" for word in
                             ("봄비", "여름밤", "가을길", "겨울산", "강가", "들판", "바닷가", "골목", "시장", "정류장"))
        other_tail = " ".join(f"{word} 계획은 전혀 다른 사람이 맡아 정리합니다" for word in
                              ("서가", "주방", "현관", "마당", "옥상", "창고", "계단", "복도", "거실", "다락"))
        short = "도서관 반납일은 매달 둘째 주 금요일 저녁 일곱 시까지입니다"
        self.seed({"id": "head1", "body": opening + long_tail}, {"id": "head2", "body": opening + other_tail * 2},
                  {"id": "part", "body": short},
                  {"id": "whole", "body": short + " " + "그 밖의 안내는 게시판을 봅니다 아주 긴 설명이 이어집니다 " * 4})
        stdout, page = self.review()
        self.assertIn("duplicate candidates: 1 pairs", stdout)
        self.assertIn("related records: 1 pairs", stdout)
        sections = pair_sections(page)
        self.assertIn("- 구분: 중복 후보", sections[frozenset({"part", "whole"})])
        self.assertIn("100% of the shorter one", sections[frozenset({"part", "whole"})])
        self.assertIn("- 구분: 관련 기록", sections[frozenset({"head1", "head2"})])
        self.assertIn("same opening 80 characters", sections[frozenset({"head1", "head2"})])
        # The opening alone is no cleanup signal either.
        groups = json.loads(self.child("-c", "import json, sys; sys.path.insert(0, sys.argv[1]); import mem\n"
                                       "print(json.dumps(mem.near_dup_groups(mem.get_con())))", str(TOOLS)))
        self.assertEqual(groups, [])

    def test_a_template_filled_in_many_times_is_one_group(self):
        self.seed(*[{"id": f"m{i:02d}", "headline": apart(i), "body": "모임 기록 양식에 맞춰 적은 긴 글입니다 " * 3 + str(i)}
                    for i in range(13)])
        stdout, page = self.review()
        self.assertIn("duplicate candidates: 0 pairs", stdout)
        self.assertIn("not expanded into pairs: 1 (bodies overlap in 1)", stdout)
        self.assertRegex(page, r"- 13건, body-overlap: `m00` ")

    def test_overlap_pairs_equal_a_plain_comparison_of_every_pair(self):
        self.assertEqual(json.loads(self.child("-c", """
import itertools, json, random, sys
sys.path.insert(0, sys.argv[1])
import duplicate_candidates as dup
rng = random.Random(1227)
words = [''.join(rng.choice('가나다라마바사아자차abcdefg') for _ in range(rng.randint(2, 5))) for _ in range(60)]
bodies = {}
for n in range(140):
    base = rng.choice(list(bodies.values())).split() if n % 2 and bodies else rng.choices(words, k=rng.randint(1, 40))
    keep = [w if rng.random() > rng.random() * 0.6 else rng.choice(words) for w in base]
    bodies[f"r{n:03d}"] = ' '.join(keep[rng.randint(0, 3):] + rng.choices(words, k=rng.randint(0, 12)))
cut = lambda s: {s[i:i + 5] for i in range(max(1, len(s) - 4))}
plain = {}
for a, b in itertools.combinations(sorted(k for k, v in bodies.items() if v), 2):
    x, y = cut(bodies[a]), cut(bodies[b])
    both = len(x & y)
    if both / len(x | y) >= 0.5 or both / min(len(x), len(y)) >= 0.7:
        plain[a, b] = 1
found = dup.overlaps(bodies)
print(json.dumps([set(found) == set(plain), len(plain) > 20]))
""", str(TOOLS))), [True, True])

    def test_topic_and_entity_count_only_together_and_large_groups_stay_listed(self):
        def rec(rid, **kw):
            return {"id": rid, "headline": f"h{rid}", "body": apart(rid), **kw}
        # Two records share both keys although each key alone is held by 13.
        rows = [rec(rid, topics=["T"], entities=["Echo"]) for rid in ("o1", "o2")]
        rows += [rec(f"t{i:02d}", topics=["T"], entities=[f"Only{i}"]) for i in range(11)]
        rows += [rec(f"e{i:02d}", topics=[f"x{i}"], entities=["Echo"]) for i in range(11)]
        rows += [rec(f"f{i:02d}", topics=["Full"], entities=["Mike"]) for i in range(13)]
        self.seed(*rows)
        stdout, page = self.review()
        sections = pair_sections(page)
        self.assertEqual(list(sections), [frozenset({"o1", "o2"})])
        self.assertIn("shared topics 1, entities 1", sections[frozenset({"o1", "o2"})])
        self.assertIn("groups over 12 records, not expanded into pairs: 1", stdout)
        self.assertRegex(page, r"- 13건, topic\+entity: `f00` ")

    def test_source_and_artifact_alone_identify_separate_pairs(self):
        self.seed({"id": "s1", "body": "다음 주 월요일은 정기 휴관일입니다"},
                  {"id": "s2", "body": "금요일에 회원 모임을 열기로 했습니다"},
                  {"id": "a1", "body": "토요일까지 도서관에 책을 반납합니다", "artifact_refs": ["notes.md"]},
                  {"id": "a2", "body": "다음 여행은 따뜻한 봄으로 정했습니다", "artifact_refs": ["notes.md"]})
        # A normal same-source write can update an existing record. Model two imported rows.
        self.sql(("UPDATE records SET source=? WHERE id IN ('s1', 's2')", ("shared-origin",)))
        before = self.fingerprint()
        stdout, page = self.review()
        sections = pair_sections(page)
        source, artifact = frozenset(("s1", "s2")), frozenset(("a1", "a2"))
        self.assertEqual(set(sections), {source, artifact})
        self.assertIn("same source", sections[source])
        self.assertIn("shared artifacts 1", sections[artifact])
        self.assertIn("source=1 artifact=1", stdout)
        self.assertEqual(self.fingerprint(), before)

    def test_headline_words_pair_only_when_half_are_shared(self):
        def rec(rid, headline):
            return {"id": rid, "headline": headline, "body": apart(rid)}
        self.seed(rec("near1", "회의는 화요일 오전 도서관 열람실"), rec("near2", "회의는 화요일 오후 도서관 열람실"),
                  rec("far1", "회의는 자료를 먼저 읽고 시작한다"), rec("far2", "회의는 끝나면 기록을 남긴다"))
        _, page = self.review()
        sections = pair_sections(page)
        self.assertEqual(list(sections), [frozenset({"near1", "near2"})])
        self.assertIn("headline words shared 4 of 6 distinct", sections[frozenset({"near1", "near2"})])

    def test_a_large_family_of_templated_headlines_is_one_group(self):
        self.seed(*[{"id": f"t{i:02d}", "headline": f"세션 인계 작업 정리 항목 {i}",
                     "body": apart(i)} for i in range(13)])
        stdout, page = self.review()
        self.assertIn("duplicate candidates: 0 pairs", stdout)
        self.assertIn("related records: 0 pairs", stdout)
        self.assertIn("same-body=0 body-overlap=0 prefix80=0 headline=0 topic+entity=0 source=0 artifact=0 headline-words=0",
                      stdout)
        self.assertIn("groups over 12 records, not expanded into pairs: 1", stdout)
        self.assertRegex(page, r"- 13건, headline-words: `t00` ")

    def test_a_headline_taken_from_the_body_is_marked(self):
        self.child("-c", "import sys; sys.path.insert(0, sys.argv[1]); import mem\n"
                   "for rid, body in (('n1', 'PRIVATEFIRSTLINE 가상 본문 문장\\n둘째 줄 하나'),\n"
                   "                  ('n2', 'PRIVATEFIRSTLINE 가상 본문 문장\\n둘째 줄 둘')):\n"
                   "    assert mem.write_record('durable', 'project', 'lesson', body, record_id=rid, quiet=True,\n"
                   "                            cwd_origin=mem.project_key(), dedup_body=False) == rid", str(TOOLS))
        stdout, page = self.review()
        self.assertNotIn("PRIVATEFIRSTLINE", stdout)
        self.assertEqual(page.count("(본문 첫 줄) PRIVATEFIRSTLINE"), 2)
        self.assertNotIn("둘째 줄", page)

    def test_a_missing_store_is_an_error_not_an_empty_report(self):
        result = subprocess.run([sys.executable, str(MEM), "duplicates"], cwd=self.root / "project",
                                env=self.env, text=True, capture_output=True)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertNotIn("duplicate candidates", result.stdout)

    def test_prefix_groups_of_the_older_report_are_all_covered(self):
        rows = []
        for group, size in (("a", 2), ("b", 7), ("c", 12), ("d", 13)):
            opening = f"{group} 묶음이 공유하는 긴 안내 머리말 " * 6
            rows += [{"id": f"{group}{i:02d}", "body": opening + f"고유 내용 {i}"} for i in range(size)]
        self.seed(*rows)
        old, pairs, groups = json.loads(self.child("-c", PREFIX_GROUPS, str(TOOLS), self.project_key()))
        self.assertEqual(sorted(map(len, old)), [2, 7, 12, 13])
        pairs = {tuple(pair) for pair in pairs}
        for members in map(sorted, old):
            if len(members) > 12:
                self.assertIn(members, groups)
            else:
                self.assertTrue({(a, b) for a in members for b in members if a < b} <= pairs)

    def test_stdout_is_counts_only_and_the_page_is_private_without_bodies(self):
        rows = []
        for i in range(12):
            for half in "xy":
                rows.append({"id": f"rec{i:02d}{half}", "headline": f"SECRETHEAD{i}",
                             "body": f"SECRETBODY{i} {apart(f'{i}{half}')}",
                             "topics": [f"secrettopic{i}"], "entities": [f"SecretEntity{i}"]})
        rows += [{"id": f"word{i}", "headline": f"shared{i // 2} tail{i // 2} other{i}",
                  "body": apart(f"word{i}")}
                 for i in range(4)]
        self.seed(*rows)
        # A shared source updates one row on write, so both halves get it afterwards.
        self.sql(*[("UPDATE records SET source=? WHERE id LIKE ?", (f"SECRETSOURCE{i}", f"rec{i:02d}%"))
                   for i in range(12)])
        stdout, page = self.review()
        self.assertEqual(stat.S_IMODE((self.root / "review.md").stat().st_mode), 0o600)
        for secret in ("SECRET", "secrettopic", "rec00", "shared0"):
            self.assertNotIn(secret, stdout.replace(str(self.root), ""))
        self.assertNotIn("SECRETBODY", page)
        self.assertNotIn("SECRETSOURCE", page)
        self.assertNotIn("secrettopic", page)
        self.assertNotIn("SecretEntity", page)
        self.assertEqual(len(pair_sections(page)), 14)
        self.assertIn("review sample: 14 of 20 pairs (short by 6)", stdout)
        self.assertEqual(page.count("판정(사람):\n"), 14)

    def test_sample_is_capped_covers_each_kind_and_never_replaces_a_page(self):
        rows = [{"id": f"p{i:02d}", "headline": f"u{i}", "body": "앞머리를 함께 쓰는 긴 문장 " * 8 + str(i)}
                for i in range(6)]
        rows += [{"id": "h1", "headline": "같은 제목", "body": "첫 번째 가상 지시를 담은 본문입니다"},
                 {"id": "h2", "headline": "같은 제목", "body": "전혀 다른 두 번째 내용을 담은 본문"}]
        rows += [{"id": f"s{i}", "headline": f"출처가 같은 {name}", "body": apart(name),
                  "topics": ["묶음"], "entities": ["Echo"]} for i, name in enumerate(("가방", "나무", "다리", "라디오"))]
        self.seed(*rows)
        stdout, page = self.review()
        self.assertIn("duplicate candidates: 15 pairs", stdout)
        self.assertIn("related records: 7 pairs", stdout)
        self.assertIn("review sample: 20 of 20 pairs (short by 0)", stdout)
        sections = pair_sections(page)
        self.assertEqual(len(sections), 20)
        self.assertEqual(["중복 후보" in text for text in sections.values()], [True] * 15 + [False] * 5)
        self.assertIn(frozenset({"h1", "h2"}), sections)
        self.assertEqual(pair_sections(self.review("again.md")[1]).keys(), sections.keys())
        out = self.root / "review.md"
        out.write_text("사람이 적은 판정", encoding="utf-8")
        refused = subprocess.run([sys.executable, str(MEM), "duplicates", "--out", str(out)],
                                 cwd=self.root / "project", env=self.env, text=True, capture_output=True)
        self.assertEqual(refused.returncode, 1, refused.stdout)
        self.assertIn("review page not written", refused.stderr)
        self.assertEqual(out.read_text(encoding="utf-8"), "사람이 적은 판정")

    def test_read_leaves_store_and_runtime_state_untouched(self):
        self.seed({"id": "r1", "body": "읽기 전용을 확인하는 가상 본문입니다"},
                  {"id": "r2", "body": "읽기 전용을 확인하는 가상 본문입니다"})
        notice = self.store / ".exchange-state.json"
        notice.write_text(json.dumps({"failure_notice": {"reason": "fixture"}}))
        self.env["MEM_EXCHANGE_AUTO"] = "1"
        def state():
            files = {path.name: path.read_bytes() for path in self.store.iterdir()
                     if path.is_file() and not path.name.startswith("memory.db")}
            return self.fingerprint(), files
        before = state()
        self.assertIn("duplicate candidates: 1 pairs", self.duplicates("--summary"))
        self.assertFalse((self.state / "agent-memory").exists() and
                         list((self.state / "agent-memory").glob("duplicate-review-*")))
        self.duplicates()
        self.duplicates()
        pages = list((self.state / "agent-memory").glob("duplicate-review-*.md"))
        self.assertEqual(len(pages), 2)
        self.assertEqual({stat.S_IMODE(page.stat().st_mode) for page in pages}, {0o600})
        self.assertEqual(state(), before)

    def test_a_write_between_the_reads_does_not_mix_states(self):
        self.seed({"id": "c1", "headline": "옛 제목", "body": "동시 쓰기를 확인하는 가상 본문입니다", "topics": ["옛주제"]})
        first, second, writes = json.loads(
            self.child("-c", INTERLEAVE, str(TOOLS), self.project_key()))
        self.assertEqual(writes, [True])
        self.assertEqual(first, ["옛 제목", ["옛주제"]])
        self.assertEqual(second, ["새 제목", ["새주제"]])


if __name__ == "__main__":
    unittest.main()
