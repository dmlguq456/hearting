#!/usr/bin/env python3
"""`mem view` (hearting-memory-view/v1, memory-system D-98): the promised shape, what never shows, and that
nothing is written. Synthetic records only."""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../../run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])

from contextlib import closing
import json
from pathlib import Path
import sqlite3
import subprocess
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_mem_duplicates as base  # noqa: E402

SCHEMA = "hearting-memory-view/v1"
OTHER = "-home-reader-other-club"       # a path name: it starts with "-"
RECORD_FIELDS = {"id", "title", "short_title", "type", "group", "tier", "created", "updated", "parts"}
PARTS_LIST = """이 프로젝트의 부분
- 책장: 어떤 책을 어디에 두는지
- 모임 (이전: 만남): 언제 어디서 모이는지
- 회비
"""
# Made here, so no file of this repository holds anything shaped like a credential.
FAKE = "aB3" + "dE5fG7hJ9" * 4
SHORT = "Qw9" + "zzq88"
MASK_EACH = r"""
import json, sys
sys.path.insert(0, sys.argv[1])
import mem, view
print(json.dumps([view.masked(text) for text in json.load(sys.stdin)]))
"""
FILE_PARTS = r"""
import sys
sys.path.insert(0, sys.argv[1])
import mem, structure
con = mem.get_con()
for rid, part in zip(sys.argv[3::2], sys.argv[4::2]):
    found = structure.add_parts(mem, con, rid, "batch-" + part, project_key=sys.argv[2], mode="structure",
                                basis=structure.record_basis(con, rid), parts=[part])
    assert found["parts"], found
con.commit()
"""
GIVE_TITLES = r"""
import sys
sys.path.insert(0, sys.argv[1])
import mem, structure
con = mem.get_con()
for rid, title in zip(sys.argv[3::2], sys.argv[4::2]):
    found = structure.add_title(mem, con, rid, "batch-titles", project_key=sys.argv[2], mode="structure",
                                basis=structure.record_basis(con, rid), title=title)
    assert found["title"], found
con.commit()
"""
UNDO = r"""
import sys
sys.path.insert(0, sys.argv[1])
import mem
assert mem.structure_delete_batch("batch-titles", sys.argv[2])["titles"]
"""

ONE_BY_ONE = r"""
import json, sys
sys.path.insert(0, sys.argv[1])
import mem, view
print(json.dumps([[project, rid] for project in sys.argv[2:4] for rid in sys.argv[4:]
                  if view._read(mem, lambda con: view.record_answer(mem, con, project, rid))]))
"""


class ViewCase(base.Store):
    def view(self, *args, code=0, env=None):
        done = subprocess.run([sys.executable, str(base.MEM), "view", *args, "--json"], cwd="/",
                              env={**self.env, **(env or {})}, capture_output=True, timeout=120)
        self.assertEqual(done.returncode, code, done.stderr.decode())
        if code:
            self.assertEqual(done.stdout, b"")
            return done.stderr.decode()
        self.assertEqual(done.stdout.count(b"\n"), 1)
        answer = json.loads(done.stdout.decode("utf-8"))
        self.assertEqual(answer["schema"], SCHEMA)
        return answer

    def listed(self, project=None):
        return self.view("list", "--project", project or self.project_key())

    def record(self, rid, **kw):
        return self.view("record", "--project", self.project_key(), "--id", rid, **kw)

    def files(self):
        """Every file below the fixture root except SQLite's own lock table."""
        return {path: (path.read_bytes(), path.stat().st_mtime_ns) for path in sorted(self.root.rglob("*"))
                if path.is_file() and not path.name.endswith("-shm")}


class ShapeTest(ViewCase):
    def test_v1_fields(self):
        self.seed({"id": "shelf", "type": "decision", "body": "시집은 모두 창가 책장에 꽂아 둔다", "headline": "시집 자리"},
                  {"id": "meet", "type": "routing lesson", "tier": "working", "body": "비 오는 날은 모임이 늦어진다"},
                  {"id": "both", "type": "unresolved-obligation", "body": "가을 모임 장소와 책장을 함께 정하기"},
                  {"id": "where", "type": "artifact-pointer", "body": "지난 모임의 사진은 서랍에 있다"},
                  {"id": "odd", "type": "느낌", "body": "아무 묶음에도 들지 않는 글이 하나 있다"},
                  {"id": "list", "type": "convention", "body": PARTS_LIST, "source": "project-parts",
                   "tags": ["reach:search-only:parts-list"]},
                  {"id": "far", "body": "다른 모임의 기록이라서 여기에는 없다", "cwd": OTHER},
                  {"id": "all", "body": "모든 모임에 걸친 기록은 수만 센다", "scope": "global", "cwd": "global"})
        project = self.project_key()
        self.child("-c", FILE_PARTS, str(base.TOOLS), project,
                   "shelf", "책장", "meet", "만남", "both", "모임", "both", "책장")
        self.sql(("UPDATE records SET updated='2026-12-0' || (instr('shelfmeet', id) > 0)", ()))

        answer = self.view("projects")
        self.assertEqual(set(answer), {"schema", "global_total", "projects", "folders"})
        self.assertEqual((answer["global_total"], answer["folders"]), (1, []))
        self.assertEqual(answer["projects"], [{"project_key": project, "total": 6}, {"project_key": OTHER, "total": 1}])

        answer = self.listed()
        self.assertEqual(set(answer), {"schema", "project_key", "total", "parts", "records"})
        self.assertEqual((answer["project_key"], answer["total"]), (project, 6))
        self.assertEqual(answer["parts"], [{"name": "책장", "about": "어떤 책을 어디에 두는지", "count": 2},
                                           {"name": "모임", "about": "언제 어디서 모이는지", "count": 2},
                                           {"name": "회비", "about": "", "count": 0}])
        rows = {row["id"]: row for row in answer["records"]}
        self.assertEqual(len(answer["records"]), 6)
        for row in rows.values():
            self.assertEqual(set(row), RECORD_FIELDS)
            self.assertIsNone(row["short_title"])
        self.assertEqual({rid: row["group"] for rid, row in rows.items()},
                         {"shelf": "decided", "meet": "learned", "both": "todo", "where": "where", "odd": "other",
                          "list": "decided"})
        self.assertEqual({rid: row["parts"] for rid, row in rows.items() if row["parts"]},
                         {"shelf": ["책장"], "meet": ["모임"], "both": ["책장", "모임"]})
        self.assertEqual({row["id"] for row in answer["records"][:2]}, {"shelf", "meet"})     # newest first
        self.assertEqual((rows["shelf"]["title"], rows["shelf"]["type"], rows["meet"]["tier"]),
                         ("시집 자리", "decision", "working"))

        one = self.record("both")
        self.assertEqual(set(one), {"schema", "project_key", "record"})
        self.assertEqual(one["record"], {**rows["both"], "body": "가을 모임 장소와 책장을 함께 정하기"})
        self.assertEqual([row["id"] for row in self.listed(OTHER)["records"]], ["far"])
        self.assertEqual({k: v for k, v in self.listed("git:fixture/nobody").items() if k != "schema"},
                         {"project_key": "git:fixture/nobody", "total": 0, "parts": [], "records": []})

        # A part belongs to the text it was given for.
        self.sql(("UPDATE records SET body='책 이야기가 아닌 다른 글이 되었다' WHERE id='shelf'", ()))
        answer = self.listed()
        self.assertEqual([row["parts"] for row in answer["records"] if row["id"] == "shelf"], [[]])
        self.assertEqual(answer["parts"][0]["count"], 1)

    def test_the_short_title_of_the_present_text(self):
        self.seed({"id": "shelf", "headline": "books/shelf.md 4f1c9d2", "body": "시집은 모두 창가 책장에 꽂아 둔다"},
                  {"id": "meet", "body": "비 오는 날은 모임이 늦어진다고 적은 글"},
                  {"id": "none", "body": "짧은 제목이 없는 가상 기록입니다"})
        project = self.project_key()

        def short():
            """The titles of the list; one record at a time gives the same row."""
            rows = {row["id"]: row for row in self.listed()["records"]}
            for rid, row in rows.items():
                self.assertEqual({k: v for k, v in self.record(rid)["record"].items() if k != "body"}, row)
                self.assertEqual(set(row) - {"masked"}, RECORD_FIELDS)
            return {rid: (row["short_title"], row.get("masked", False)) for rid, row in rows.items()}
        nothing = {rid: (None, False) for rid in ("shelf", "meet", "none")}
        with closing(sqlite3.connect(self.db)) as con:
            self.assertEqual(con.execute("SELECT name FROM sqlite_master WHERE name='structure_title'").fetchall(), [])
        self.assertEqual(short(), nothing)                          # a store without the table
        self.child("-c", GIVE_TITLES, str(base.TOOLS), project, "shelf", "시집을 두는 자리", "meet", "모임이 늦어지는 날")
        given = {**nothing, "shelf": ("시집을 두는 자리", False), "meet": ("모임이 늦어지는 날", False)}
        before = self.files()
        self.assertEqual(short(), given)
        self.assertEqual(self.files(), before)
        self.assertEqual({row["title"] for row in self.listed()["records"]} & {"books/shelf.md 4f1c9d2"},
                         {"books/shelf.md 4f1c9d2"})
        # One stored before the check knew its form is masked on the way out; one of an earlier text is none.
        self.sql(("UPDATE structure_title SET title=? WHERE record_id='shelf'", (f"서랍 HOST_TOKEN={SHORT}",)),
                 ("UPDATE records SET body='맑은 날에만 모인다고 고쳐 적은 글' WHERE id='meet'", ()))
        self.assertEqual(short(), {**nothing, "shelf": ("서랍 HOST_TOKEN=[redacted]", True)})
        self.child("-c", UNDO, str(base.TOOLS), project)
        self.assertEqual(short(), nothing)

    def test_folders(self):
        for name in ("shelf", "plain"):
            (self.root / name).mkdir()
        for command in (["init", "-q"], ["remote", "add", "origin", "https://example.invalid/reading/club.git"]):
            subprocess.run(["git", *command], cwd=self.root / "shelf", env=self.env, check=True)
        self.seed({"id": "one", "body": "폴더의 열쇠는 하팅이 정하는 이름이다"})
        # A repository named by the caller's environment is not the folder's.
        subprocess.run(["git", "init", "-q", str(self.root / "elsewhere")], env=self.env, check=True)
        subprocess.run(["git", "remote", "add", "origin", "https://example.invalid/reading/wrong.git"],
                       cwd=self.root / "elsewhere", env=self.env, check=True)
        self.env["GIT_DIR"] = str(self.root / "elsewhere" / ".git")
        given = [str(self.root / "plain"), str(self.root / "shelf"), str(self.root / "absent"), "shelf"]
        answer = self.view("projects", *[word for folder in given for word in ("--folder", folder)])
        self.assertEqual([entry["folder"] for entry in answer["folders"]], given)
        keys = [entry["project_key"] for entry in answer["folders"]]
        self.assertEqual(keys[1:], ["git:example.invalid/reading/club", None, None])
        del self.env["GIT_DIR"]
        # The key of a plain folder comes back as it was given.
        self.assertTrue(keys[0].startswith("-"), keys[0])
        self.sql(("UPDATE records SET cwd_origin=?", (keys[0],)))
        self.assertEqual(self.listed(keys[0])["total"], 1)


class FenceTest(ViewCase):
    def test_what_never_shows(self):
        rows = [{"id": rid, "body": f"{word} 이야기를 적은 가상 기록입니다"} for rid, word in
                (("keep", "봄"), ("old", "여름"), ("flag", "가을"), ("gone", "겨울"), ("clash", "강"),
                 ("split1", "산"), ("split2", "들"), ("profile", "꽃"), ("handoff", "별"), ("recovery", "달"))]
        rows += [{"id": "waiting", "body": "기다리는 인계를 적은 가상 기록입니다", "requires_consume": True},
                 {"id": "far", "body": "다른 모임을 적은 가상 기록입니다", "cwd": OTHER}]
        rows += [{"id": "all-" + rid, "body": f"모두의 {word} 이야기를 적은 기록입니다", "scope": "global", "cwd": "global"}
                 for rid, word in (("keep", "아침"), ("also", "저녁"), ("flag", "한낮"), ("profile", "새벽"))]
        self.seed(*rows)
        project = self.project_key()
        self.sql(
            ("UPDATE records SET status='superseded',superseded_by='keep' WHERE id='old'", ()),
            ("UPDATE records SET injection_flag=1 WHERE id IN ('flag','all-flag')", ()),
            ("UPDATE records SET expires='2000-01-01' WHERE id='gone'", ()),
            ("UPDATE records SET type='preference',source='pref:disputed' WHERE id LIKE 'split%'", ()),
            ("UPDATE records SET type='profile' WHERE id IN ('profile','all-profile')", ()),
            ("UPDATE records SET type='handoff' WHERE id='handoff'", ()),
            ("UPDATE records SET type='herdr-recovery-record' WHERE id='recovery'", ()),
            ("INSERT INTO sync_conflicts(project_key,record_id,op_id,diagnostic_id,variant_bytes)"
             " VALUES (?,?,?,?,?)", (project, "clash", "fixture", "synthetic", b"{}")))
        answer = self.listed()
        self.assertEqual((answer["total"], [row["id"] for row in answer["records"]]), (1, ["keep"]))
        answer = self.view("projects")
        self.assertEqual(answer["global_total"], 2)
        self.assertEqual({entry["project_key"]: entry["total"] for entry in answer["projects"]}, {project: 1, OTHER: 1})
        self.assertEqual(self.listed("global")["total"], 0)

        # A forbidden type written another way is still that type, and a record whose key names no project
        # is in nobody's answer.
        self.sql(*[("UPDATE records SET type=? WHERE id=?", (rtype, rid)) for rid, rtype in
                   (("profile", "Profile"), ("handoff", "HANDOFF "), ("recovery", "\tHerdr-Recovery-Record"),
                    ("all-profile", " PROFILE"))],
                 ("UPDATE records SET cwd_origin='', scope='project', status='active' WHERE id='old'", ()),
                 ("UPDATE records SET cwd_origin='global', scope='project' WHERE id='all-also'", ()))
        self.assertEqual([row["id"] for row in self.listed()["records"]], ["keep"])
        answer = self.view("projects")
        self.assertEqual(answer["global_total"], 1)
        self.assertEqual({entry["project_key"]: entry["total"] for entry in answer["projects"]}, {project: 1, OTHER: 1})
        for key in ("", "global"):
            self.assertEqual(self.view("list", "--project", key)["total"], 0)

        # One record at a time gives the same one, asked for as this project's or as the shared ones'.
        found = json.loads(self.child("-c", ONE_BY_ONE, str(base.TOOLS), project, "global", *[row["id"] for row in rows]))
        self.assertEqual(found, [[project, "keep"]])
        self.view("record", "--project", "", "--id", "old", code=4)
        # Superseded, of another project, of every project, never there: the ending does not tell them apart.
        said = {self.record(rid, code=4) for rid in ("old", "far", "all-keep", "nobody")}
        self.assertEqual(len(said), 1, said)

    def test_an_unreadable_store_is_neither_an_answer_nor_4(self):
        for args in (("projects",), ("list", "--project", "x"), ("record", "--project", "x", "--id", "y")):
            self.view(*args, code=1)
        self.assertFalse(self.store.exists())
        self.store.mkdir()
        self.db.write_bytes(b"not a database" * 400)
        self.view("record", "--project", "x", "--id", "y", code=2)


class ReadOnlyTest(ViewCase):
    COMMANDS = (("projects", "--folder", "/"), ("list", "--project", "PROJECT"),
                ("record", "--project", "PROJECT", "--id", "one"), ("record", "--project", "PROJECT", "--id", "none"))

    def ask(self):
        for command in self.COMMANDS:
            self.view(*[self.key if word == "PROJECT" else word for word in command],
                      code=4 if command[-1] == "none" else 0, env={"MEM_EXCHANGE_AUTO": "1"})

    def test_nothing_is_written(self):
        self.seed({"id": "one", "body": "읽기만 하는 명령을 시험하는 가상 기록"})
        self.sql(("UPDATE records SET last_accessed='2001-01-01'", ()))
        self.key = self.project_key()
        (self.store / ".exchange-state.json").write_text(json.dumps({"failure_notice": {"reason": "fixture"}}))
        for name in ("PYTHONPYCACHEPREFIX", "PYTHONDONTWRITEBYTECODE"):     # let an import write if it would
            self.env.pop(name, None)
        before, names = self.files(), sorted(self.store.iterdir())
        self.assertFalse(Path(f"{self.db}-wal").exists())
        self.ask()
        self.assertEqual(self.files(), before)
        self.assertEqual(sorted(self.store.iterdir()), names)

        # The same while Hearting has the store open, in the middle of a write that is not held up.
        with closing(sqlite3.connect(self.db, timeout=0)) as writer:
            writer.execute("PRAGMA wal_autocheckpoint=0")
            writer.execute("UPDATE records SET headline='적은 제목'")
            writer.commit()
            writer.execute("BEGIN IMMEDIATE")
            writer.execute("UPDATE records SET headline='아직 적는 중'")
            before = self.files()
            self.ask()
            self.assertEqual(self.files(), before)
            self.assertEqual(self.record("one")["record"]["title"], "적은 제목")
            writer.commit()
            self.assertEqual(self.record("one")["record"]["title"], "아직 적는 중")
            self.assertEqual(writer.execute("SELECT last_accessed FROM records").fetchone()[0], "2001-01-01")


class MaskTest(ViewCase):
    def test_secret_values_do_not_leave(self):
        long_line = "가" * 215 + " HOST_TOKEN(" + FAKE + ") 를 쓴다"
        bodies = {
            "beside": f"화면은 HOST_TOKEN({FAKE}) 을 쓴다",
            "equals": "연결은 DB_PASSWORD=xy9 로 한다",
            "quoted": 'SIGNING_KEY="두 낱말 xy9 비밀" 다음 글',
            "json": '{"api_key": "short xy9", "name": "책장"}',
            "alone": f"값만 적은 줄\n{FAKE}\n끝",
            "cut": long_line,
            "plain": "토큰 수는 120,000개이고 key=value 꼴의 설정과 tools/memory/view.py 를 읽는다\n\t둘째 줄",
        }
        self.seed(*[{"id": rid, "body": f"{rid} 자리의 가상 기록입니다"} for rid in bodies])
        # The writer masks some of these itself; an older or synced record can still hold them.
        self.sql(*[("UPDATE records SET body=?, headline=? WHERE id=?",
                    (body, body[:240] if rid in ("cut", "beside") else "제목 " + rid, rid)) for rid, body in bodies.items()])
        self.assertIn(FAKE[:8], long_line[:240])
        rows = {row["id"]: row for row in self.listed()["records"]}
        self.assertEqual({rid for rid, row in rows.items() if "masked" in row}, {"beside", "cut"})
        for rid in ("beside", "cut"):
            self.assertIs(rows[rid]["masked"], True)
            self.assertNotIn(FAKE[:6], rows[rid]["title"])
            self.assertIn("HOST_TOKEN(", rows[rid]["title"])
        for rid, body in bodies.items():
            shown = self.record(rid)["record"]
            with self.subTest(rid):
                if rid == "plain":
                    self.assertEqual((shown["body"], "masked" in shown), (body, False))
                    continue
                self.assertIs(shown["masked"], True)
                self.assertIn("[redacted]", shown["body"])
                for secret in (FAKE[:6], "xy9"):
                    self.assertNotIn(secret, json.dumps(shown, ensure_ascii=False))
        self.assertIn("다음 글", self.record("quoted")["record"]["body"])
        with closing(sqlite3.connect(self.db)) as con:
            self.assertEqual(dict(con.execute("SELECT id, body FROM records")), bodies)

    def test_a_named_value_the_ordinary_write_keeps(self):
        # Neither a title nor a value under twelve characters is masked when a record is written.
        self.seed({"id": "title", "headline": f"안내 dbpassword={SHORT} 입니다",
                   "body": "깨끗한 본문의 이야기를 길게 적은 가상 기록입니다"},
                  {"id": "body", "headline": "제목", "body": f"연결은 dbpassword={SHORT} 로 한다"})
        with closing(sqlite3.connect(self.db)) as con:
            self.assertEqual(con.execute("SELECT COUNT(*) FROM records WHERE instr(headline || body, ?)",
                                         (SHORT,)).fetchone(), (2,))
        rows = {row["id"]: row for row in self.listed()["records"]}
        self.assertEqual((rows["title"]["title"], rows["title"]["masked"]), ("안내 dbpassword=[redacted] 입니다", True))
        self.assertNotIn("masked", rows["body"])
        shown = self.record("body")["record"]
        self.assertEqual((shown["body"], shown["masked"]), ("연결은 dbpassword=[redacted] 로 한다", True))

    def test_shapes(self):
        secret = [f"{name}{mark}{SHORT}" for name in
                  ("apitoken", "apiToken", "mysecret", "mypasswd", "dbPassword", "myApiKey", "awsaccesskey", "db_password")
                  for mark in ("=", ": ", " = ")]
        secret += [f"Authorization: Basic {SHORT}==", f'{{"authorization": "basic {SHORT}"}}', f"PASSWORD= {SHORT}",
                   f'dbpassword="two {SHORT} words"', f"HOST_TOKEN=`{SHORT}`", f"token=abc[redacted]{SHORT}"]
        ordinary = ["`PASSWORD= 꼴`처럼 적는다", "`TOKEN=` 꼴과 `KEY=` 꼴 뒤의 값", "KEY = value 를 적는다", "max_tokens=4096",
                    "TOKEN=[redacted] 로 가린 글", "a [redacted] b\tc", "authorization: basic", "password: 여섯 자 이상"]
        got = json.loads(self.child("-c", MASK_EACH, str(base.TOOLS), input=json.dumps(secret + ordinary)))
        for text, (shown, hidden) in zip(secret + ordinary, got):
            with self.subTest(text):
                if text in ordinary:
                    self.assertEqual((shown, hidden), (text, False))
                else:
                    self.assertNotIn(SHORT, shown)
                    self.assertIs(hidden, True)

    def test_part_names_and_types(self):
        self.seed({"id": "one", "body": "부분의 이름에 값이 든 가상 기록입니다"},
                  {"id": "two", "body": "종류의 이름에 값이 든 가상 기록입니다"},
                  {"id": "list", "type": "convention", "body": "부분 목록\n- 책장 하나: 책을 두는 곳", "source": "project-parts",
                   "tags": ["reach:search-only:parts-list"]})
        self.child("-c", FILE_PARTS, str(base.TOOLS), self.project_key(), "one", "책장 하나")
        name = f"HOST_TOKEN={SHORT}"
        self.sql(("UPDATE records SET body=replace(body,'책장 하나',?) WHERE id='list'", (name,)),
                 ("UPDATE structure_part SET part=?, part_key=?", (name, name.casefold())),
                 ("UPDATE records SET type=? WHERE id='two'", ("token=" + SHORT,)))
        answer = self.listed()
        self.assertNotIn(SHORT, json.dumps(answer))
        self.assertEqual(answer["parts"], [{"name": "HOST_TOKEN=[redacted]", "about": "책을 두는 곳", "count": 1}])
        rows = {row["id"]: row for row in answer["records"]}
        self.assertEqual((rows["one"]["parts"], rows["one"]["masked"]), (["HOST_TOKEN=[redacted]"], True))
        self.assertEqual((rows["two"]["type"], rows["two"]["masked"]), ("token=[redacted]", True))


if __name__ == "__main__":
    unittest.main()
