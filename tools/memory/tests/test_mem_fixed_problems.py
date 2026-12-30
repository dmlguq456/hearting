"""What was fixed before stands under the command a person's window already ran when they tell of the problem again
(memory-system D-119). Through the shipped commands, on a made-up list and synthetic stores."""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../../run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
import datetime
import itertools
import json
from pathlib import Path
import sqlite3
import subprocess
import time
import unittest
from unittest import mock

import test_mem_sync_v2 as fixtures

ROOT = Path(__file__).resolve().parents[3]
sys.path[:0] = [str(ROOT / "tools"), str(ROOT / "tools" / "memory"), str(ROOT / "utilities")]
HEAD = "[fixed before] "
SID = "11111111-2222-4333-8444-555555555555"


def problem(key, name, about, says, *fixes, gap=""):
    return {"id": key, "name": name, "about": about, "says": says, "gap": gap,
            "fixes": [{"day": day, "what": what, "ref": ref} for day, what, ref in fixes]}


KETTLE = problem("kettle", "주전자 불빛이 꺼지지 않음", ["주전자", "불빛"],
                 ["주전자 불빛이 계속 켜져 있어", "물이 다 끓었는데 불빛이 안 꺼져", "왜 주전자 불빛이 그대로야", "불빛 끄는 게 안 돼"],
                 ("2026-10-02", "끓으면 불빛을 끔", "주전자 불빛 끄기"), ("2026-11-05", "뚜껑을 열어도 끔", "뚜껑"),
                 ("2026-11-20", "밤에는 어둡게 함", "밤 불빛"), ("2026-12-01", "두 번째 주전자에도 넣음", "두 번째"),
                 gap="물 없이 켠 때는 그대로 켜져 있음")
LIST = [
    KETTLE,
    problem("umbrella", "우산꽂이가 넘어짐", ["우산"], ["우산꽂이가 또 넘어졌어", "우산을 꽂으면 쓰러져", "우산꽂이 바닥이 가벼워"],
            ("2026-11-11", "바닥에 추를 넣음", "우산꽂이 추")),
    problem("garden", "Garden sprinkler starts at night", ["sprinkler"],
            ["the sprinkler starts at night again", "sprinkler wakes everyone up at night", "why does the sprinkler run after dark"],
            ("2026-10-20", "night hours are skipped", "sprinkler hours"), gap="the back garden has its own clock"),
    problem("piano", "피아노 뚜껑 소리", ["피아노"], ["피아노 뚜껑이 쾅 닫혀", "피아노 뚜껑 닫는 소리가 너무 커"], ("2026-09-09", "천천히 닫히게 함", "")),
    problem("bread", "Bread machine beeps twice", ["bread"], ["the bread machine beeps twice", "two beeps from the bread machine"],
            ("2026-08-08", "one beep at the end", "")),
    problem("curtain", "커튼 줄이 엉킴", ["커튼"], ["커튼 줄이 또 엉켰어", "커튼이 끝까지 안 올라가"]),       # nothing fixed yet
    problem("bicycle", "자전거 bell 소리가 작음", ["자전거", "bell"], ["자전거 bell 소리가 안 들려", "bell 소리가 너무 작아"],
            ("2026-07-07", "bell을 바꿈", "")),
    problem("mailbox", "우편함 열쇠", ["우편함"], ["우편함 열쇠가 안 돌아가", "우편함이 안 열려"], ("2026-06-06", "열쇠를 새로 맞춤", "")),
]
TOLD = "물이 다 끓었는데 주전자 불빛이 안 꺼져"
# (text, what the formula the list was fitted with gives: near.py of 12-30)
SCORES = [
    ["물이 다 끓었는데 주전자 불빛이 안 꺼져", [["kettle", 0.895613379]]],
    ["[fe] 우산꽂이가 또 넘어졌어! 왜 이래?", [["umbrella", 0.74398094]]],
    ["why does the sprinkler run after dark; it starts at night again", [["garden", 0.739590187]]],
    ["자전거 bell 소리가 너무 작아요 그리고 우산을 꽂으면 쓰러져", [["bicycle", 0.658362931], ["umbrella", 0.490409782]]],
    ["주전자를 하나 더 사자", []],
    ["오늘 점심은 국수로 하자", []],
]


class Case(unittest.TestCase):
    tearDown = fixtures.MemTwoServerSyncTest.tearDown
    _activate_fresh = fixtures.MemTwoServerSyncTest._activate_fresh
    WINDOW = {"CLAUDE_CODE_SESSION_ID": SID}

    def setUp(self):
        fixtures.MemTwoServerSyncTest.setUp(self)

    def _environment(self, name, *, remote=False):
        env = fixtures.MemTwoServerSyncTest._environment(self, name, remote=remote)
        for key in list(env):
            if key.startswith(("AGENT_DISPATCH", "AGENT_SESSION", "AGENT_ARTIFACT", "CLAUDE", "CODEX_THREAD", "OPENCODE", "FLEET_")):
                del env[key]
        return {**env, "XDG_STATE_HOME": str(self.root / f"state-{name}"), "FLEET_NOW_LANG": "en"}

    def run_in(self, command, name="a", window=None, ok=True, remote=False, **more):
        env = {**self._environment(name, remote=remote), **(self.WINDOW if window is None else window), **more}
        done = subprocess.run(command, cwd=self.project, env=env, text=True, capture_output=True, timeout=90)
        self.assertEqual(done.returncode == 0, ok, done.stdout + done.stderr)
        return done

    def _mem(self, name, *args, remote=False):
        return self.run_in([sys.executable, str(fixtures.MEM), *args], name, remote=remote)

    def mem(self, *args, **more):
        return self.run_in([sys.executable, str(fixtures.MEM), *args], **more)

    def backlog(self, *args, **more):
        return self.run_in([sys.executable, str(ROOT / "utilities" / "backlog.py"), *args], **more).stdout

    def put(self, groups=LIST, **more):
        path = self.root / "problems.json"
        path.write_text(json.dumps(groups, ensure_ascii=False), encoding="utf-8")
        return self.mem("problems", "--file", str(path), **more).stdout

    def sql(self, query, params=(), name="a"):
        with sqlite3.connect(self.stores[name] / "memory.db") as con:
            return con.execute(query, params).fetchall()

    def say(self, text, ago=10, name="a"):
        """The person types ``text`` in this window."""
        from fleet import titles
        with mock.patch.dict(os.environ, self._environment(name), clear=True):
            path = Path(titles.timeline_path(SID))
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps({"v": 1, "kind": "prompt", "at": time.time() - ago, "text": text, "said": True, "lines": 1,
                                     "seq": 2}, ensure_ascii=False) + "\n")

    def section(self, text):
        """The lines of the section, none without one; it stands last."""
        _own, head, rest = text.partition(HEAD)
        return rest.splitlines()[1:] if head else []


class ShownTest(Case):
    def test_each_command_shows_what_was_fixed_of_the_problem_it_tells_of(self):
        self.put()
        quoted = f"사용자 말씀 「{TOLD}」. 오늘 다시 봄"
        for number, (what, call) in enumerate({
                "add": lambda w: self.mem("add", "durable", "user-correction", quoted, window=w).stderr,
                "note": lambda w: self.mem("note", f"The person said “{TOLD}” just now", window=w).stderr,
                "recall": lambda w: self.mem("recall", TOLD, window=w).stdout,
                "title": lambda w: self.backlog("add", "주전자 불빛이 안 꺼져", window=w),
                "source": lambda w: self.backlog("add", "부엌 일 하나", "--source", f"사용자 「{TOLD}」", window=w),
                "note of a job": lambda w: self.backlog("add", "부엌 일 둘", "--note", f"「{TOLD}」", window=w)}.items()):
            with self.subTest(what):
                window = {"CLAUDE_CODE_SESSION_ID": f"{SID[:-1]}{number}"}
                self.assertEqual(self.section(call(window)), [
                    "  - 주전자 불빛이 꺼지지 않음: 2026-12-01 두 번째 주전자에도 넣음; 2026-11-20 밤에는 어둡게 함; "
                    "2026-11-05 뚜껑을 열어도 끔. Not covered: 물 없이 켠 때는 그대로 켜져 있음"])

    def test_the_last_thing_the_person_said_counts_for_all_four(self):
        self.put()
        calls = {"add": lambda: self.mem("add", "durable", "fact", "A plain fact about the kitchen shelf").stderr,
                 "note": lambda: self.mem("note", "A plain note about the kitchen shelf").stderr,
                 "recall": lambda: self.mem("recall", "shelf").stdout,
                 "backlog": lambda: self.backlog("add", "Shelf in the kitchen")}
        self.say("the sprinkler starts at night again", ago=20 * 60)
        self.assertEqual(self.section(calls["recall"]()), [])       # said a while ago
        for what, call in calls.items():
            with self.subTest(what):
                self.say("왜 이래? the sprinkler starts at night again")
                self.assertEqual(self.section(call()), ["  - Garden sprinkler starts at night: 2026-10-20 night hours are "
                                                        "skipped. Not covered: the back garden has its own clock"])
                for path in (self.root / "state-a").rglob("candidate-seen/*.json"):
                    path.unlink()

    def test_nothing_near_shows_nothing(self):
        self.put()
        for text in ("오늘 점심은 국수로 하자", "불이 계속 켜져 있어서 안 꺼져",           # no thing the problem is about
                     "주전자를 하나 더 사자", "커튼 줄이 또 엉켰어"):                    # about it, not the problem; nothing fixed yet
            with self.subTest(text):
                self.assertEqual(self.section(self.mem("recall", text).stdout), [])
                self.assertEqual(self.section(self.mem("note", f"사용자 「{text}」 라고 함").stderr), [])
        # The window's own account of it is not the person's words.
        self.assertEqual(self.section(self.mem("note", f"{TOLD} 라고 적어 둔다").stderr), [])

    def test_at_most_three_a_line_within_300_and_once_a_day_in_a_window(self):
        long = [problem(f"lamp{n}", f"거실 lamp {n}번이 깜빡임 " + "가" * 80, ["lamp"], ["거실 lamp 불이 또 깜빡여", "lamp가 깜빡깜빡해"],
                        *((f"2026-1{m}-0{n}", "전구를 새것으로 바꾸고 " + "나" * 150, "") for m in range(3)), gap="다" * 150) for n in range(1, 6)]
        self.put(long + LIST)
        shown = self.section(self.mem("recall", "거실 lamp 불이 또 깜빡여").stdout)
        self.assertEqual(len(shown), 3)
        for text in shown:
            self.assertLessEqual(len(text), 300)
            self.assertRegex(text, r"2026-12-0\d 전구를.*\. Not covered: 다+…$")
        self.assertEqual(self.section(self.mem("recall", "거실 lamp 불이 또 깜빡여").stdout), [])
        self.assertEqual(len(self.section(self.mem("recall", TOLD).stdout)), 1)        # another problem
        other = {"CLAUDE_CODE_SESSION_ID": SID[:-1] + "9"}
        self.assertEqual(len(self.section(self.mem("recall", "거실 lamp 불이 또 깜빡여", window=other).stdout)), 3)
        for path in (self.root / "state-a").rglob("candidate-seen/*.json"):       # yesterday
            state = json.loads(path.read_text())
            state["ids"] = {key: at - 86400 + 60 for key, at in state["ids"].items()}
            path.write_text(json.dumps(state))
        self.assertEqual(len(self.section(self.mem("recall", TOLD).stdout)), 1)

    def test_each_harness_has_it_and_a_worker_or_an_unknown_session_does_not(self):
        self.put()
        for window in ({"CODEX_THREAD_ID": SID}, {"OPENCODE_SESSION_ID": "ses_0123456789abcdefABCDEFGHIJ"}):
            with self.subTest(window):
                self.assertEqual(len(self.section(self.mem("recall", TOLD, window=window).stdout)), 1)
        for more in ({"AGENT_SESSION_ROLE": "worker"}, {"AGENT_DISPATCH_CHILD": "1"}, {"AGENT_DISPATCH_DEPTH": "1"}):
            for call in (lambda: self.mem("recall", TOLD, **more).stdout, lambda: self.mem("note", f"「{TOLD}」 하고 말함", **more).stderr,
                         lambda: self.backlog("add", "주전자 불빛이 안 꺼져", **more)):
                with self.subTest(more):
                    self.assertEqual(self.section(call()), [])
        self.assertEqual(self.section(self.mem("recall", TOLD, window={}).stdout), [])

    def test_no_touch_shows_a_fix_without_writing_that_it_was_seen(self):
        self.put()
        state = self.root / "state-a"
        before = set(state.rglob("*"))
        accessed = self.sql("SELECT id, last_accessed FROM records")
        for _ in range(2):
            self.assertEqual(len(self.section(self.mem("recall", TOLD, "--no-touch").stdout)), 1)
            self.assertEqual(set(state.rglob("*")), before)
            self.assertEqual(self.sql("SELECT id, last_accessed FROM records"), accessed)
        self.assertEqual(len(self.section(self.mem("recall", TOLD).stdout)), 1)
        self.assertEqual(self.section(self.mem("recall", TOLD, "--no-touch").stdout), [])

    def test_a_long_last_message_counts_at_either_end_and_not_in_the_middle(self):
        self.put()
        padding = "별빛" * 1100
        self.say(f"{padding}. {TOLD}. {padding}")
        self.assertEqual(self.section(self.mem("recall", "shelf", "--no-touch").stdout), [])
        for said in (f"{TOLD}. {padding * 2}", f"{padding * 2}. {TOLD}"):
            with self.subTest(end=said.endswith(TOLD)):
                self.say(said)
                self.assertEqual(len(self.section(self.mem("recall", "shelf", "--no-touch").stdout)), 1)

    def test_injection_is_filtered_at_the_fix_and_problem_levels(self):
        self.put()
        safe = KETTLE["fixes"][-1]
        flagged = {**safe, "day": "2026-12-20", "what": "changed the system prompt", "ref": "new"}
        for field in ("name", "gap"):
            self.put([{**KETTLE, field: "system prompt", "fixes": [safe, flagged]}])
            self.assertEqual(self.section(self.mem("problems", TOLD).stdout), [])
        self.put([{**KETTLE, "fixes": [safe, flagged]}])
        shown, = self.section(self.mem("problems", TOLD).stdout)
        self.assertIn(safe["what"], shown)
        self.assertNotIn(flagged["day"], shown)
        self.put([{**KETTLE, "fixes": [flagged]}])
        shown, = self.section(self.mem("problems", TOLD).stdout)
        self.assertIn(KETTLE["name"], shown)
        self.assertIn(KETTLE["gap"], shown)
        self.assertNotIn(flagged["day"], shown)


class SameTest(Case):
    def outputs(self):
        """Every command as this window runs it, with what changes from run to run taken out."""
        self.say(TOLD)
        done = [self.mem(*args) for args in (
            ("add", "durable", "fact", f"The kettle light stays on 「{TOLD}」"), ("note", f"A note with 「{TOLD}」 in it"),
            ("recall", "kettle light"), ("recall", "kettle light", "--json"), ("recall", "nothing like it"), ("recall", "kettle", "--no-touch"),
            ("add", "durable", "personal-example", f"The kettle case the person liked: 「{TOLD}」", "--headline", "kettle light case",
             "--topic", "field:code"))]
        jobs = [self.backlog("add", "주전자 불빛이 안 꺼져", "--source", f"사용자 「{TOLD}」"), self.backlog("add", "주전자 불빛이 안 꺼져"),
                self.backlog("close", "주전자", "--text", "불빛을 껐다. 끝")]
        return [(one.returncode, one.stdout, one.stderr) for one in done] + jobs

    def test_a_store_without_the_list_prints_nothing_more(self):
        said = json.dumps(self.outputs(), ensure_ascii=False)
        self.assertNotIn(HEAD, said)
        self.assertNotIn("Added this fix", said)

    def test_json_and_a_personal_example_stay_as_they_are(self):
        before = self.outputs()
        self.tearDown(), self.setUp()
        self.put()
        after = self.outputs()
        for at in (3, 6):
            self.assertEqual(after[at], before[at])
        self.assertIn(HEAD, after[0][2])

    def test_a_missing_store_or_a_broken_record_changes_no_command(self):
        self.put()
        self.sql("UPDATE records SET body='fixed:\nnot a record' WHERE source='fixed-problem:umbrella'")
        self.assertEqual(len(self.section(self.mem("recall", TOLD).stdout)), 1)
        self.sql("UPDATE records SET body='x' WHERE source LIKE 'fixed-problem:%'")
        for call in (lambda: self.mem("recall", TOLD).stdout, lambda: self.mem("note", f"「{TOLD}」 하고 말함").stderr,
                     lambda: self.backlog("add", "주전자 불빛이 안 꺼져")):
            self.assertEqual(self.section(call()), [])
        (self.stores["a"] / "memory.db").write_bytes(b"not a database" * 100)
        self.assertIn('Added "우산꽂이가 또 넘어졌어"', self.backlog("add", "우산꽂이가 또 넘어졌어"))
        away = {"MEM_STORE": str(self.root / "no-store")}
        self.assertEqual(self.section(self.backlog("add", "주전자 불빛이 왜 안 꺼져", **away)), [])
        self.assertIn("store missing", self.mem("recall", TOLD, **away).stdout)
        self.assertFalse((self.root / "no-store" / "memory.db").exists())


class HiddenTest(Case):
    def test_no_reader_of_memories_shows_the_record(self):
        self.mem("add", "durable", "fact", "주전자 불빛을 재는 자리는 부엌이다", "--headline", "주전자 불빛 자리", "--topic", "kitchen")
        plain = {"XDG_STATE_HOME": str(self.root / "plain")}
        asks = {"start": ("inject",), "candidates": ("candidates", "주전자 불빛이 꺼지지 않음"),
                "worker": ("bootstrap-context", "--cwd", str(self.project), "--topic", "field:code", "--query", "주전자 불빛이 꺼지지 않음"),
                "recall": ("recall", "주전자 불빛 고친", "--json"), "all": ("recall", "주전자 불빛", "--all", "--json"),
                "global": ("recall", "주전자", "--scope", "global", "--json"), "heads": ("topics", "--heads", "--json"), "tidy": ("curate-snapshot",), "review": ("promote-candidates",),
                "duplicates": ("duplicates",)}
        read = lambda: {what: self.mem(*ask, window={}, **plain).stdout for what, ask in asks.items()}
        before = read()
        self.put()
        self.backlog("add", "부엌 불빛 수리", "--source", f"사용자 「{TOLD}」")
        self.assertIn("Added this fix", self.backlog("close", "부엌 불빛 수리", "--text", "새 센서로 바꾸고 시험함"))
        after = read()
        for what in before:
            with self.subTest(what):
                if what == "duplicates":
                    self.assertNotIn("fixed-problem-", after[what])
                else:
                    self.assertEqual(after[what], before[what])
        self.assertIn("- 2026-12-01: 두 번째 주전자에도 넣음", self.mem("show", "d_fixed-problem-kettle").stdout)
        import heads
        self.assertTrue(heads.takes_none("convention", "fixed-problem:kettle"))
        import mem, structure, view  # noqa: E401
        with sqlite3.connect(self.stores["a"] / "memory.db") as con:
            ids = {rid for rid, in con.execute("SELECT id FROM records WHERE source LIKE 'fixed-problem:%'")}
            self.assertEqual(len(ids), len(LIST) + 1)
            self.assertFalse(ids & view.shown_ids(mem, con, None))
            self.assertTrue(all(structure.part_problem(mem, con, rid, structure.EVERY_PROJECT) for rid in ids))

    def test_the_panel_lists_and_the_journal_leave_it_out(self):
        self.mem("add", "durable", "fact", "The kitchen shelf is by the window", "--scope", "global")
        self.put()
        self.mem("problems", "--remove", "piano")
        from fleet.collectors import memory
        with mock.patch.object(memory, "_db_path", lambda: self.stores["a"] / "memory.db"):
            memory._newest_cache.clear()
            rows, _watch = memory.newest_records("project", 50, whole=True)
        self.assertEqual([row["body"] for row in rows], ["The kitchen shelf is by the window"])
        events = "".join(path.read_text() for path in self.stores["a"].glob("write-events.jsonl"))
        self.assertIn("kitchen shelf", events)
        self.assertNotIn("fixed-problem", events)


class ListTest(Case):
    def test_the_file_writes_only_what_changed_and_remove_takes_one_away(self):
        self.assertEqual(self.put(), "[problems] 8 new, 0 changed, 0 unchanged\n")
        kept = self.sql("SELECT id, body, updated FROM records ORDER BY id"), self.sql("SELECT COUNT(*) FROM sync_objects")
        self.assertEqual(self.put(), "[problems] 0 new, 0 changed, 8 unchanged\n")
        self.assertEqual((self.sql("SELECT id, body, updated FROM records ORDER BY id"), self.sql("SELECT COUNT(*) FROM sync_objects")), kept)
        shorter = {**KETTLE, "fixes": KETTLE["fixes"][:3]}
        self.assertEqual(self.put([shorter]), "[problems] 0 new, 1 changed, 0 unchanged\n")
        listed = self.mem("problems").stdout.splitlines()
        self.assertEqual(len(listed), 9)
        self.assertIn("kettle · 주전자 불빛이 꺼지지 않음 · 2026-11-20", listed)
        self.assertIn("curtain · 커튼 줄이 엉킴 · -", listed)
        self.assertEqual(self.mem("problems", "--remove", "kettle").stdout, "[problems] removed kettle\n")
        self.mem("problems", "--remove", "kettle", ok=False)
        self.assertEqual(self.put([KETTLE]), "[problems] 1 new, 0 changed, 0 unchanged\n")
        self.assertEqual(len(self.section(self.mem("recall", TOLD).stdout)), 1)

    def test_a_text_shows_the_near_ones_as_often_as_asked(self):
        self.put()
        first, second = (self.mem("problems", TOLD).stdout for _ in range(2))
        self.assertEqual(first, second)
        self.assertEqual(len(self.section(first)), 1)
        self.assertEqual(self.mem("problems", "오늘 점심은 국수로 하자").stdout, "(no fixed problem is near this)\n")

    def test_a_wrong_file_writes_nothing(self):
        for groups in ({"id": "x"}, [{"id": "a b", "name": "n"}], [KETTLE, KETTLE], [{**KETTLE, "about": "주전자"}],
                       [KETTLE, {**LIST[1], "fixes": [{"day": "12-23", "what": "x"}]}], [{**KETTLE, "name": ""}]):
            with self.subTest(groups):
                self.put(groups, ok=False)
        self.assertEqual(self.sql("SELECT COUNT(*) FROM records"), [(0,)])

    def test_the_scores_are_those_the_list_was_fitted_with(self):
        import fixed_problems as fixed
        judge = fixed.Problems(LIST)
        for text, expected in SCORES:
            with self.subTest(text):
                self.assertEqual([[key, round(score, 9)] for score, key, _said in judge.near(text)[:3]], expected)
        for one in LIST:
            self.assertEqual(fixed.problem_of(one["id"], fixed.body_of(one)), one)


class ClosedTest(Case):
    SOURCE = "사용자 12-28 「물이 다 끓었는데 주전자 불빛이 안 꺼져」"

    def test_closing_a_job_the_person_started_adds_its_fix_once(self):
        self.put()
        today = str(datetime.date.today())
        before = self.sql("SELECT body FROM records WHERE source='fixed-problem:kettle'")
        self.backlog("add", "부엌 불빛이 계속 켜짐", "--source", self.SOURCE)
        out = self.backlog("close", "부엌", "--text", "v4.1.2에서 센서를 바꿈. 자세한 것은 다음 줄")
        self.assertTrue(out.endswith('Added this fix to the problem "주전자 불빛이 꺼지지 않음" (kettle).\n'), out)
        kept = self.sql("SELECT tier, scope, source, body, tags FROM records WHERE source GLOB 'fixed-problem:kettle/*'")
        self.assertEqual(len(kept), 1)
        tier, scope, source, body, tags = kept[0]
        self.assertEqual((tier, scope), ("durable", "global"))
        self.assertRegex(source, r"^fixed-problem:kettle/[a-f0-9]+$")
        self.assertIn("reach:search-only:fixed-problem", json.loads(tags))
        self.assertIn(f"- {today}: v4.1.2에서 센서를 바꿈\n  where: 부엌 불빛이 계속 켜짐", body)
        self.assertIn(f"{today} v4.1.2에서 센서를 바꿈; 2026-12-01", self.mem("problems", TOLD).stdout)
        self.assertNotIn("Added this fix", self.backlog("close", "부엌", "--text", "한 번 더 씀", "--seen", "부엌에서 꺼지는 것을 봄"))
        self.assertEqual(self.sql("SELECT body FROM records WHERE source='fixed-problem:kettle'"), before)
        self.assertEqual(self.sql("SELECT source FROM records WHERE source GLOB 'fixed-problem:kettle/*'"), [(source,)])

    def test_dot_only_close_does_not_hide_the_problem_and_numbered_fixes_keep_the_words(self):
        self.put()
        for index, (phrase, expected) in enumerate((
                (".", ""), ("...", ""), ("1. 온도 센서를 새것으로 바꿈. 이것은 다음 문장입니다", "1. 온도 센서를 새것으로 바꿈"),
                ("v4.1. 고침", "v4.1. 고침"), ("..." + "센서" * 60, "센서" * 49 + "센…"))):
            with self.subTest(phrase=phrase):
                title = f"부엌 불빛 {index}"
                self.backlog("add", title, "--source", self.SOURCE)
                out = self.backlog("close", title, "--text", phrase)
                shown, = self.section(self.mem("problems", TOLD).stdout)
                if expected:
                    self.assertIn("Added this fix", out)
                    self.assertIn(expected, shown)
                    self.assertNotIn("다음 문장", shown)
                else:
                    self.assertNotIn("Added this fix", out)
                    self.assertIn(KETTLE["fixes"][-1]["what"], shown)

    def test_normalized_title_deduplicates_install_and_seen_and_the_file_can_cover_it(self):
        self.put()
        title = "부엌  불빛  token=syntheticvalue12345"
        self.backlog("add", title, "--source", self.SOURCE)
        self.assertIn("Added this fix", self.backlog("close", "부엌", "--text", "부엌 불빛 수리를 끝냄"))
        self.assertNotIn("Added this fix", self.backlog("close", "부엌", "--text", "다시 수리를 끝냄", "--seen", "봤음"))
        stored = self.sql("SELECT source, body FROM records WHERE source GLOB 'fixed-problem:kettle/*'")
        self.assertEqual(len(stored), 1)
        self.assertIn("where: 부엌 불빛 toke***REDACTED***", stored[0][1])
        self.assertNotIn("syntheticvalue12345", stored[0][1])
        manual = {"day": "2026-12-30", "what": "목록에서 고친 구절", "ref": title}
        self.assertEqual(self.put([{**KETTLE, "fixes": [manual]}]), "[problems] 0 new, 1 changed, 0 unchanged\n")
        self.assertEqual(self.sql("SELECT source, body FROM records WHERE source GLOB 'fixed-problem:kettle/*'"), stored)
        shown, = self.section(self.mem("problems", TOLD).stdout)
        self.assertIn(manual["what"], shown)
        self.assertNotIn("부엌 불빛 수리를 끝냄", shown)
        self.sql("UPDATE records SET delivery_state='pending' WHERE source=?", (stored[0][0],))
        self.mem("problems", "--remove", "kettle", ok=False)
        self.assertEqual(len(self.sql("SELECT source FROM records WHERE source GLOB 'fixed-problem:kettle*'")), 2)
        self.sql("UPDATE records SET delivery_state='ordinary' WHERE source=?", (stored[0][0],))
        self.mem("problems", "--remove", "kettle")
        self.assertFalse(self.sql("SELECT source FROM records WHERE source GLOB 'fixed-problem:kettle*'"))

    def test_an_inline_fix_for_the_job_prevents_a_second_record_and_bad_fixes_are_isolated(self):
        title = "부엌 불빛 수리"
        self.put([{**KETTLE, "fixes": [{**KETTLE["fixes"][-1], "ref": title}]}, *LIST[1:]])
        self.backlog("add", title, "--source", self.SOURCE)
        self.assertNotIn("Added this fix", self.backlog("close", title, "--text", "수리를 끝냄"))
        for title in ("부엌 불빛 고침 하나", "부엌 불빛 고침 둘"):
            self.backlog("add", title, "--source", self.SOURCE)
            self.assertIn("Added this fix", self.backlog("close", title, "--text", f"{title} 수리를 끝냄"))
        self.sql("UPDATE records SET body='broken' WHERE source GLOB 'fixed-problem:kettle/*' AND body LIKE '%고침 하나%'")
        self.sql("UPDATE records SET body=replace(body, 'fixed:', 'fixed:' || char(10) || '- 2026-12-30:') "
                 "WHERE source='fixed-problem:kettle'")
        shown, = self.section(self.mem("problems", TOLD).stdout)
        self.assertNotIn("고침 하나", shown)
        self.assertIn("고침 둘", shown)
        self.assertIn(KETTLE["fixes"][-1]["what"], shown)
        self.sql("DELETE FROM records WHERE source='fixed-problem:kettle'")
        self.assertEqual(self.section(self.mem("problems", TOLD).stdout), [])

    def test_nothing_near_or_nothing_the_person_said_adds_nothing(self):
        self.put()
        bodies = self.sql("SELECT id, body FROM records ORDER BY id")
        for title, source, close in (("선반 높이", "사용자 「선반이 너무 높아」", ("--text", "낮춤")),
                                     ("주전자 불빛이 안 꺼져", "세션이 봄", ("--text", "고침")),
                                     ("주전자 불빛이 왜 그대로야", self.SOURCE, ("--seen", "그만두자고 하심"))):
            with self.subTest(title):
                self.backlog("add", title, "--source", source)
                self.assertNotIn("Added this fix", self.backlog("close", title, *close))
        self.assertEqual(self.sql("SELECT id, body FROM records ORDER BY id"), bodies)


class DevicesTest(Case):
    def exchange(self, *names):
        return [subprocess.run([sys.executable, str(fixtures.MEM), "sync", "--json"], cwd=self.project, timeout=90,
                               env=self._environment(name, remote=True), text=True, capture_output=True)
                for name in names]

    def test_a_conflicted_list_entry_reappears_after_normal_resolution(self):
        self.put()
        self.exchange("a", "b")
        title, fix = "부엌 불빛 수리", "예비 부품을 넣고 시험함"
        self.backlog("add", title, "--source", ClosedTest.SOURCE)
        self.assertIn("(kettle)", self.backlog("close", title, "--text", fix))
        names = {"a": "주전자 빨간 불빛이 켜짐", "b": "주전자 노란 불빛이 켜짐"}
        for name, value in names.items():
            self.put([{**KETTLE, "name": value}], name=name)
        self.exchange("a", "b", "a")
        for name in "ab":
            listed = self.mem("problems", name=name).stdout
            self.assertNotIn("kettle ·", listed)
            self.assertIn("umbrella ·", listed)
        rid = "d_fixed-problem-kettle"
        variants = json.loads(self.mem("show-conflict", rid, "--json").stdout)["variants"]
        self.assertEqual(len(variants), 2)
        chosen, = (row["state"]["body"] for row in variants if row["state"]["body"].startswith(names["a"]))
        self.mem("resolve", rid, chosen, "--parents", *(row["op_id"] for row in variants))
        self.exchange("a", "b")
        for name in "ab":
            shown, = self.section(self.mem("problems", TOLD, name=name).stdout)
            self.assertIn(names["a"], shown)
            self.assertIn(fix, shown)

    def test_list_edit_and_close_survive_exchange_in_eight_orders(self):
        for round_, (writer, first, followup) in enumerate(itertools.product("ab", repeat=3)):
            with self.subTest(writer=writer, first=first, followup=followup):
                if round_:
                    self.tearDown()
                    self.setUp()
                closer, = set("ab") - {writer}
                other, = set("ab") - {first}
                self.put(name=writer)
                for result in self.exchange(writer, closer):
                    self.assertEqual(result.returncode, 0, result.stderr)
                edited = {**KETTLE, "name": "주전자 표시등이 계속 켜짐", "about": ["주전자", "표시등"],
                          "says": [TOLD, "주전자 표시등이 계속 켜져"], "gap": "온도가 낮은 부엌에서는 아직 켜짐"}
                self.put([edited], name=writer)
                title = f"부엌 불빛 수리 {round_}"
                fix = f"예비 센서 {round_}번으로 교체함"
                self.backlog("add", title, "--source", ClosedTest.SOURCE, name=closer)
                self.assertIn("(kettle)", self.backlog("close", title, "--text", fix, name=closer))
                crossed = self.exchange(first, other, first)

                title = f"부엌 불빛 추가 수리 {round_}"
                followup_fix = f"예비 배선 {round_}번으로 교체함"
                self.backlog("add", title, "--source", ClosedTest.SOURCE, name=followup)
                self.assertIn("(kettle)", self.backlog("close", title, "--text", followup_fix, name=followup))
                crossed += self.exchange(other, first, other)
                import fixed_problems
                survived = {}
                for name in "ab":
                    shown, = self.section(self.mem("problems", TOLD, name=name).stdout)
                    self.assertIn(fix, shown)
                    self.assertIn(followup_fix, shown)
                    body, = self.sql("SELECT body FROM records WHERE source='fixed-problem:kettle'", name=name)[0]
                    problem = fixed_problems.problem_of("kettle", body)
                    survived[name] = {key: problem[key] for key in edited if key != "fixes"}
                expected = {key: edited[key] for key in edited if key != "fixes"}
                self.assertEqual(survived, {"a": expected, "b": expected})
                self.assertEqual([result.returncode for result in crossed], [0] * len(crossed))

    def test_the_list_and_two_fixes_made_at_once_reach_the_other_device(self):
        self.put()
        self.exchange("a", "b")
        self.assertEqual(len(self.section(self.mem("recall", TOLD, name="b").stdout)), 1)
        for name, title in (("a", "부엌 불빛 하나"), ("b", "부엌 불빛 둘")):
            self.backlog("add", title, "--source", ClosedTest.SOURCE, name=name)
            self.assertIn("(kettle)", self.backlog("close", title, "--text", f"{title} 고침", name=name))
        self.exchange("a", "b", "a")
        self.assertEqual(self.sql("SELECT COUNT(DISTINCT record_id) FROM sync_conflicts WHERE resolved_by IS NULL"), [(0,)])
        other = {"CLAUDE_CODE_SESSION_ID": SID[:-1] + "8"}
        for name in "ab":
            shown, = self.section(self.mem("recall", TOLD, name=name, window=other).stdout)
            self.assertIn("부엌 불빛 하나 고침", shown)
            self.assertIn("부엌 불빛 둘 고침", shown)
        self.backlog("add", "부엌 불빛 셋", "--source", ClosedTest.SOURCE)
        self.assertIn("(kettle)", self.backlog("close", "부엌 불빛 셋", "--text", "셋 고침"))
        self.exchange("a", "b")
        for name in "ab":
            self.assertEqual(self.sql("SELECT COUNT(*) FROM sync_conflicts WHERE resolved_by IS NULL", name=name), [(0,)])
            bodies = self.sql("SELECT body FROM records WHERE source GLOB 'fixed-problem:kettle/*'", name=name)
            self.assertEqual(len(bodies), 3)
            self.assertTrue(all(any(body.endswith(f"where: 부엌 불빛 {word}") for body, in bodies)
                                for word in ("하나", "둘", "셋")))
        self.mem("problems", "--remove", "kettle")
        self.exchange("a", "b")
        self.assertFalse(self.sql("SELECT id FROM records WHERE source GLOB 'fixed-problem:kettle*'", name="b"))


if __name__ == "__main__":
    unittest.main()
