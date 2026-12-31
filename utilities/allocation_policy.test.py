#!/usr/bin/env python3
"""The allocation policy text: read once, shown beside today's choice, never applied.

1. The allocation is the same: with a policy section or without one, with a kept table or
   without one, every selecting path chooses as before, the read-only selector stays
   read-only, and a file without a section reads exactly as the source commit did.
2. The table is closed: a value outside the lists, an answer for another text, a malformed
   answer and a late answer for an older text take no effect; one version is called once.
3. The side-by-side lines are facts: "with the policy" is the same selector run again with
   the table's inputs, and a sentence number is shown only when leaving that sentence out
   gives today's pick back. Korean and English lines say the same.
"""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
import importlib.util
import json
import re
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "utilities"))
sys.path.insert(0, str(ROOT / "tools" / "install"))
import allocation_policy as P  # noqa: E402


def _load(path, name):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


REASON = _load(ROOT / "utilities" / "allocation_reason.test.py", "policy_allocation_reason_test")
DD = _load(ROOT / "utilities" / "dispatch-defaults.py", "policy_dispatch_defaults")
MAIN_READ = ROOT / "utilities" / "fixtures" / "allocation-read-main.json"
CONFIG = REASON.PREVIEW_CONFIG
SECTION = """# 배분 방침 시작
# 1. 조건이 비슷하면 Claude에 더 맡기고, Codex는 Claude의 절반쯤만 쓴다.
# 2. 초기화가 곧이라 남은 양이 사라질 것 같으면 그쪽을 먼저 쓴다.
# 3. 간단히 찾고 읽는 일은 OpenCode에 먼저 맡긴다.
# 4. OpenCode의 값싼 모델은 자주, 중간 모델은 적당히 쓴다.
# 5. OpenCode의 최상위 모델은 Claude와 Codex가 모자라고 OpenCode가 남을 때만 쓴다.
# 6. 구독으로 할 수 있으면 그쪽을 먼저 쓰고 크레딧은 아낀다.
# 7. 내가 하네스를 직접 고르면 그대로 따른다.
# 배분 방침 끝
"""
FOUND = P.sentences(SECTION)
SHA = P.text_sha(FOUND)


def answer(rows, sha=SHA, vocabulary=P.VOCABULARY):
    return "Answer:\n" + P.ANSWER_MARK + " " + json.dumps(
        {"policy_sha256": sha, "vocabulary": vocabulary, "rows": rows}, ensure_ascii=False)


def rows_for(*held, total=7):
    """Rows for every sentence: the given `(n, scope, effect, value)` and `meaning_unclear` for the rest."""
    given = {n: {"n": n, "scope": scope, "effect": effect, "value": value} for n, scope, effect, value in held}
    return [given.get(n, {"n": n, "unread": "meaning_unclear"}) for n in range(1, total + 1)]


class Calls:
    """A fake launcher and fetcher: counts starts, answers what the test says."""

    def __init__(self, reply=("pending", "")):
        self.started, self.reply = [], reply

    def launcher(self, text, folder, key, environ):
        self.started.append((key, text))
        return {"receipt": str(folder / f"{key}.receipt"), "pid": 0, "cwd": str(folder)}

    def fetcher(self, call, environ):
        return self.reply


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.env = {"PATH": os.environ.get("PATH", ""), "HOME": str(self.tmp / "home"),
                    "XDG_CONFIG_HOME": str(self.tmp / "xdg"), "XDG_STATE_HOME": str(self.tmp / "state"),
                    "HARNESS_CAPACITY_SCORES": "claude:1,codex:1,opencode:1"}
        self.plain = self.tmp / "plain.yaml"
        self.plain.write_text(CONFIG, encoding="utf-8")
        self.with_section = self.tmp / "policy.yaml"
        self.with_section.write_text(SECTION + CONFIG, encoding="utf-8")

    def keep_table(self, rows, found=FOUND, when=1797465120.0):
        sha = P.text_sha(found)
        folder = P.state_dir(self.env)
        folder.mkdir(parents=True, exist_ok=True)
        (folder / f"{P.version_key(sha)}.table.json").write_text(json.dumps(
            {"policy_sha256": sha, "vocabulary": P.VOCABULARY, "translated_at": when, "rows": rows}), encoding="utf-8")

    def read(self, path, lang="ko", **extra):
        result = subprocess.run([sys.executable, str(ROOT / "utilities" / "dispatch-defaults.py"), "allocation",
                                 "--config", str(path)], text=True, capture_output=True,
                                env={**self.env, "FLEET_NOW_LANG": lang, **extra})
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout

    def policy_lines(self, rows, lang="ko"):
        self.keep_table(P.parse_answer(answer(rows), SHA, len(FOUND)))
        config = DD.load_and_validate(str(self.with_section), DD.default_topology_path())
        scenes = []
        t = self.translator(lang)
        DD.allocation_preview(config, t=t, scenes=scenes)
        return DD.allocation_policy_lines(config, str(self.with_section), scenes, t=t, environ=self.env), scenes

    @staticmethod
    def translator(lang):
        sys.path.insert(0, str(ROOT / "tools" / "i18n"))
        import ui_text
        return lambda key, **fields: ui_text.text(key, lang).format(**fields)


# ---------------------------------------------------------------------------
# 1. The allocation is the same
# ---------------------------------------------------------------------------

class AllocationIsTheSameTest(Base):
    def test_a_file_without_a_section_reads_exactly_as_the_source_commit(self):
        expected = json.loads(MAIN_READ.read_text(encoding="utf-8"))
        for lang in ("ko", "en"):
            with self.subTest(lang=lang):
                self.assertEqual(self.read(self.plain, lang), expected["stdout"][lang])

    def test_a_section_only_adds_lines_after_the_existing_ones(self):
        plain = self.read(self.plain).splitlines()
        lines = self.read(self.with_section, AGENT_ALLOCATION_POLICY_CALL="0").splitlines()
        self.assertEqual(lines[:len(plain)], plain)
        self.assertEqual(lines[len(plain):], ["policy=방침 글 7문장 · 아직 옮기지 못함 · 지금 배정 그대로 · 글을 고치면 다시 옮깁니다"])
        self.keep_table(P.parse_answer(answer(rows_for((1, "all", "share", {"codex": 1.0}))), SHA, 7))
        lines = self.read(self.with_section).splitlines()
        self.assertEqual(lines[:len(plain)], plain)
        self.assertTrue(all(line.startswith(("policy", "compare")) for line in lines[len(plain):]))

    def test_the_settings_the_selectors_read_do_not_change(self):
        self.keep_table(P.parse_answer(answer(rows_for((1, "all", "share", {"codex": 1.0}),
                                                        (2, "owner", "role_preference", {"harness": "codex"}))),
                                       SHA, 7))
        topology = DD.default_topology_path()
        plain = DD.load_and_validate(str(self.plain), topology)
        sectioned = DD.load_and_validate(str(self.with_section), topology)
        self.assertEqual(DD.query_allocation(sectioned), DD.query_allocation(plain))
        self.assertEqual(DD.query_owners(sectioned), DD.query_owners(plain))
        for profile in DD.MODEL_PROFILES:
            self.assertEqual(DD.query_profile_policy(sectioned, profile), DD.query_profile_policy(plain, profile))

    def test_every_selecting_path_chooses_as_the_source_commit_with_a_section_and_a_table(self):
        self.keep_table(P.parse_answer(answer(rows_for((1, "all", "share", {"codex": 1.0}),
                                                        (3, "all", "usage_weight", 4))), SHA, 7))
        expected = json.loads(REASON.FIXTURE.read_text(encoding="utf-8"))
        with mock.patch.dict(os.environ, {**self.env, "DISPATCH_DEFAULTS_CONFIG": str(self.with_section),
                                          "FLEET_USAGE_STATE_DIR": str(self.tmp / "usage"),
                                          "AGENT_DISPATCH_JOBS": str(self.tmp / "jobs.log")}):
            actual = REASON.matrix(ROOT)
        for name, packed in expected["tables"].items():
            with self.subTest(path=name):
                self.assertEqual(actual[name], REASON.unpack(packed))

    def test_the_read_only_selector_starts_nothing_and_picks_the_same(self):
        def route(config):
            done = subprocess.run(["sh", str(ROOT / "utilities" / "dispatch-route.sh"), "--capability",
                                   "autopilot-code", "--stage", "execute", "--jobs", str(self.tmp / "jobs.log")],
                                  text=True, capture_output=True,
                                  env={**self.env, "DISPATCH_DEFAULTS_CONFIG": str(config)})
            self.assertEqual(done.returncode, 0, done.stderr)
            return done.stdout
        self.assertEqual(route(self.with_section), route(self.plain))
        self.assertFalse(list(P.state_dir(self.env).glob("*.call.json")) if P.state_dir(self.env).exists() else [])

    def test_the_settings_editor_keeps_the_section(self):
        import dispatch_settings
        dispatch_settings.set_allocation({"window": 40}, config=self.with_section)
        text = self.with_section.read_text(encoding="utf-8")
        self.assertTrue(text.startswith(SECTION))
        self.assertIn("  window: 40\n", text)
        self.assertEqual(P.sentences(text), FOUND)


# ---------------------------------------------------------------------------
# 2. The table is closed, and one version is called once
# ---------------------------------------------------------------------------

class SectionTest(unittest.TestCase):
    def test_comment_lines_between_the_markers_are_the_sentences(self):
        self.assertEqual(FOUND[0], "조건이 비슷하면 Claude에 더 맡기고, Codex는 Claude의 절반쯤만 쓴다.")
        self.assertEqual(len(FOUND), 7)
        self.assertEqual(P.sentences("# allocation policy start\n# Prefer claude.\n#\n# - Use codex less.\n"
                                     "# Allocation Policy End\nschema_version: 3\n"),
                         ["Prefer claude.", "Use codex less."])

    def test_no_complete_section_is_no_section(self):
        self.assertIsNone(P.sentences(CONFIG))
        self.assertIsNone(P.sentences("# 배분 방침 시작\n# 하나\nschema_version: 3\n"))     # no end marker
        self.assertIsNone(P.sentences("# 배분 방침 시작\n# 하나\nkey: 1\n# 배분 방침 끝\n"))  # not a comment
        self.assertIsNone(P.sentences("# 배분 방침 시작\n#\n# 배분 방침 끝\n"))              # nothing in it


class ClosedTableTest(Base):
    def current(self, calls, found=FOUND, **extra):
        return P.current(found, environ={**self.env, **extra}, now=1797465120.0,
                         launcher=calls.launcher, fetcher=calls.fetcher)

    def test_a_new_version_is_called_once_and_the_read_does_not_wait(self):
        calls = Calls()
        self.assertEqual(self.current(calls)["state"], "translating")
        self.assertEqual(self.current(calls)["state"], "translating")
        self.assertEqual(len(calls.started), 1)
        key, text = calls.started[0]
        self.assertEqual(key, P.version_key(SHA))
        # the unit reads the sentences and the closed lists, and nothing that names a person or the work
        self.assertIn(FOUND[0], text)
        self.assertIn(SHA, text)
        for word in ("schema_version", str(self.tmp), "jobs.log", "rt-", "att-"):
            self.assertNotIn(word, text)
        calls.reply = ("ended", "failed")
        self.assertEqual(self.current(calls)["state"], "not_translated")
        self.assertEqual(self.current(calls)["state"], "not_translated")
        self.assertEqual(len(calls.started), 1)

    def test_a_version_another_reader_is_starting_is_not_started_again(self):
        folder = P.state_dir(self.env)
        folder.mkdir(parents=True)
        (folder / f"{P.version_key(SHA)}.call.json").write_text("", encoding="utf-8")
        calls = Calls()
        self.assertEqual(self.current(calls)["state"], "translating")
        self.assertEqual(calls.started, [])

    def test_a_worker_or_the_read_only_selector_does_not_call(self):
        for extra in ({"AGENT_DISPATCH_CHILD": "1"}, {"AGENT_ALLOCATION_POLICY_CALL": "0"}):
            with self.subTest(extra=extra):
                calls = Calls()
                self.assertEqual(self.current(calls, **extra)["state"], "not_translated")
                self.assertEqual(calls.started, [])
        self.assertFalse(P.state_dir(self.env).exists())

    def test_a_well_formed_answer_becomes_the_table_and_is_not_replaced(self):
        calls = Calls()
        self.current(calls)
        calls.reply = ("answer", answer(rows_for((1, "all", "share", {"claude": 1, "codex": 0.5}))))
        state = self.current(calls)
        self.assertEqual(state["state"], "translated")
        self.assertEqual(state["table"]["rows"][0], {"n": 1, "scope": "all", "effect": "share",
                                                      "value": {"claude": 1.0, "codex": 0.5}})
        calls.reply = ("answer", answer(rows_for((1, "all", "share", {"codex": 0.1}))))
        self.assertEqual(self.current(calls)["table"], state["table"])

    def test_another_texts_answer_or_a_malformed_one_takes_no_effect(self):
        other = P.text_sha(["다른 글"])
        for reply in (answer(rows_for((1, "all", "share", {"codex": 1.0})), sha=other),
                      answer(rows_for((1, "all", "share", {"codex": 1.0})), vocabulary="0"),
                      answer(rows_for(total=6)),                                   # a sentence missing
                      answer(rows_for() + [{"n": 7, "unread": "meaning_unclear"}]),  # a sentence twice
                      "POLICY-TABLE {not json", "no answer here", ""):
            with self.subTest(reply=reply[:60]):
                with tempfile.TemporaryDirectory() as state:
                    self.env["XDG_STATE_HOME"] = state
                    calls = Calls()
                    self.current(calls)
                    calls.reply = ("answer", reply)
                    self.assertEqual(self.current(calls)["state"], "not_translated")
                    self.assertFalse(list(P.state_dir(self.env).glob("*.table.json")))
                    self.assertEqual(self.current(calls)["state"], "not_translated")
                    self.assertEqual(len(calls.started), 1)

    def test_a_late_answer_for_an_older_text_is_not_used_for_the_new_one(self):
        older = Calls()
        self.current(older)
        edited = FOUND[:-1] + ["내가 하네스를 직접 고르면 그대로 따른다. 다만 codex는 덜 쓴다."]
        newer = Calls(("answer", answer(rows_for((1, "all", "share", {"codex": 0.2})))))   # the old text's answer
        self.assertEqual(self.current(newer, found=edited)["state"], "translating")
        self.assertEqual(self.current(newer, found=edited)["state"], "not_translated")
        self.assertFalse(list(P.state_dir(self.env).glob("*.table.json")))
        # the older call may still finish: its table is its own version's and never the edited text's
        older.reply = ("answer", answer(rows_for((1, "all", "share", {"codex": 0.2}))))
        self.assertEqual(self.current(older)["state"], "translated")
        self.assertEqual(self.current(Calls(), found=edited)["state"], "not_translated")

    def test_the_answer_is_read_where_the_runtime_sealed_it_from_any_session(self):
        from dispatch_terminal_commit import terminal_slot
        root = self.tmp / "scratch" / ".agent_reports"
        route_file = root / ".runtime" / "routes" / "rt-p.json"
        route_file.parent.mkdir(parents=True)
        route_file.write_text(json.dumps({"route_id": "rt-p", "artifact_root": str(root)}), encoding="utf-8")
        receipt = self.tmp / "start.receipt"
        receipt.write_text(json.dumps({"route_id": "rt-p", "route_file": str(route_file), "state": "running"}) + "\n",
                           encoding="utf-8")
        call = {"receipt": str(receipt), "pid": 0}
        self.assertEqual(P.fetch(call, self.env), ("pending", ""))                 # the route is open
        outcome = route_file.with_suffix(".outcome.json")
        outcome.write_text("{}", encoding="utf-8")
        self.assertEqual(P.fetch(call, self.env)[0], "pending")                    # just closed: sealed soon
        self.assertEqual(P.fetch(call, self.env, now=outcome.stat().st_mtime + 3600),
                         ("ended", "closed-without-answer"))
        slot = terminal_slot(root, "rt-p", "att-q")
        slot.mkdir(parents=True)
        import unit_ephemeral
        report = slot / "report.md"
        report.write_text(answer(rows_for()), encoding="utf-8")
        with mock.patch.object(unit_ephemeral, "READ_REST", "나머지 (원문) → "), \
                mock.patch.object(unit_ephemeral, "ANSWER_CHARS", 20):
            short = unit_ephemeral.answer_summary({"route_id": "rt-p"}, report, head="[완료 요약]")
            self.assertNotIn(report.read_text(), short)
            self.assertIn(unit_ephemeral.READ_REST + str(report), short)
            (slot / "completion-summary.md").write_text(short, encoding="utf-8")
            kind, text = P.fetch(call, self.env)
        self.assertEqual(text, report.read_text())
        self.assertEqual(kind, "answer")
        self.assertIsNotNone(P.parse_answer(text, SHA, 7))
        # a start that never registered a route and is gone ended; one still starting is pending
        receipt.write_text("", encoding="utf-8")
        self.assertEqual(P.fetch(call, self.env), ("ended", "no-route"))
        self.assertEqual(P.fetch({**call, "pid": os.getpid()}, self.env), ("pending", ""))

    def test_a_value_outside_the_lists_takes_no_effect_and_the_rest_stays(self):
        rows = P.parse_answer(answer([
            {"n": 1, "scope": "all", "effect": "share", "value": {"codex": 0.5}},
            {"n": 2, "scope": "all", "effect": "share", "value": {"gemini": 0.5}},           # harness
            {"n": 3, "scope": "all", "effect": "share", "value": {"codex": 2}},              # range
            {"n": 4, "scope": "all", "effect": "pin", "value": "codex"},                     # effect
            {"n": 5, "scope": "tier:deep", "effect": "share", "value": {"codex": 0.5}},      # no place for it
            {"n": 6, "unread": "because"},                                                   # reason
            {"n": 7, "scope": "everything", "effect": "existing_rule", "value": "named_harness"}]), SHA, 7)
        self.assertEqual(rows[0]["effect"], "share")
        self.assertEqual([row.get("unread") for row in rows[1:]],
                         ["out_of_list", "out_of_list", "out_of_list", "no_slot_for_scope", "out_of_list",
                          "out_of_list"])
        self.assertEqual(P.held(rows), rows[:1])

    def test_two_sentences_on_one_setting_cancel_each_other(self):
        rows = P.parse_answer(answer(rows_for((1, "all", "share", {"codex": 0.5}), (2, "all", "share", {"codex": 0.3}),
                                              (3, "all", "share", {"claude": 1.0}))), SHA, 7)
        self.assertEqual([row.get("unread") for row in rows[:3]], ["conflict", "conflict", None])


# ---------------------------------------------------------------------------
# 2b. A tier's candidate bands are one more held setting
# ---------------------------------------------------------------------------

TIER_LIGHT = {"bands": {"opencode": "primary"}}
TIER_DEEP = {"bands": {"opencode": "relief"}, "promote_relief_below": 20}


class TierCandidatesTest(Base):
    def held_rows(self, *held):
        return P.parse_answer(answer(rows_for(*held)), SHA, 7)

    def test_the_value_is_checked_and_only_tier_scopes_hold_it(self):
        rows = P.parse_answer(answer([
            {"n": 1, "scope": "light_work", "effect": "tier_candidates", "value": TIER_LIGHT},
            {"n": 2, "scope": "tier:deep", "effect": "tier_candidates",
             "value": {"bands": {"opencode": "first"}}},                                   # band word, not a band
            {"n": 3, "scope": "tier:deep", "effect": "tier_candidates",
             "value": {"bands": {"gemini": "primary"}}},                                   # harness
            {"n": 4, "scope": "tier:deep", "effect": "tier_candidates",
             "value": {"bands": {"opencode": "relief"}, "promote_relief_below": 101}},      # threshold range
            {"n": 5, "scope": "tier:deep", "effect": "tier_candidates",
             "value": {"bands": {"opencode": "relief"}, "promote_relief_below": 20.5}},     # threshold integer
            {"n": 6, "scope": "all", "effect": "tier_candidates", "value": TIER_LIGHT},     # no place for it
            {"n": 7, "scope": "tier:mini", "effect": "tier_candidates",
             "value": {"bands": {}}}]), SHA, 7)                                            # nothing placed
        self.assertEqual(rows[0], {"n": 1, "scope": "light_work", "effect": "tier_candidates",
                                   "value": TIER_LIGHT})
        self.assertEqual([row.get("unread") for row in rows[1:]],
                         ["out_of_list", "out_of_list", "out_of_list", "out_of_list",
                          "no_slot_for_scope", "out_of_list"])
        rows = P.parse_answer(answer([
            {"n": 1, "scope": "tier:deep", "effect": "tier_candidates",
             "value": {**TIER_DEEP, "extra": 1}},
            {"n": 2, "scope": "tier:deep", "effect": "tier_candidates",
             "value": {"bands": {"opencode": "relief"}, "promote_relief_below": True}},
            *[{"n": n, "unread": "meaning_unclear"} for n in range(3, 8)]]), SHA, 7)
        self.assertEqual([row.get("unread") for row in rows[:2]], ["out_of_list", "out_of_list"])

    def test_two_sentences_on_one_tier_place_cancel_each_other(self):
        rows = self.held_rows((1, "light_work", "tier_candidates", TIER_LIGHT),
                              (2, "tier:light", "tier_candidates",
                               {"bands": {"opencode": "relief"}}),
                              (3, "tier:deep", "tier_candidates", TIER_DEEP))
        self.assertEqual([row.get("unread") for row in rows[:3]], ["conflict", "conflict", None])
        # a different harness in the same tier, and the same place said twice, stay held
        rows = self.held_rows((1, "tier:deep", "tier_candidates", TIER_DEEP),
                              (2, "tier:deep", "tier_candidates", {"bands": {"codex": "primary"}}))
        self.assertEqual([row.get("unread") for row in rows[:2]], [None, None])
        rows = self.held_rows((1, "tier:deep", "tier_candidates", TIER_DEEP),
                              (2, "tier:deep", "tier_candidates", TIER_DEEP))
        self.assertEqual([row.get("unread") for row in rows[:2]], [None, None])
        # two thresholds for one tier are two different settings of it
        rows = self.held_rows((1, "tier:deep", "tier_candidates", TIER_DEEP),
                              (2, "tier:deep", "tier_candidates",
                               {"bands": {"codex": "relief"}, "promote_relief_below": 30}))
        self.assertEqual([row.get("unread") for row in rows[:2]], ["conflict", "conflict"])

    def test_todays_tier_bands_decide_same_and_the_words_say_both_sides(self):
        held = ((3, "light_work", "tier_candidates", TIER_LIGHT),
                (5, "tier:deep", "tier_candidates", TIER_DEEP))
        lines, scenes = self.policy_lines(rows_for(*held))
        shown = dict(line.split("=", 1) for line in lines)
        self.assertEqual(shown["policy.3"], "「간단히 찾고 읽는 일은 OpenCode에 먼저 맡긴다.」 → 달라짐: "
                                            "light · mini 등급에서 opencode 먼저(지금 opencode 마지막)")
        self.assertEqual(shown["policy.5"], "「OpenCode의 최상위 모델은 Claude와 Codex가 모자라고 OpenCode가 남을 때만 쓴다.」 → 달라짐: "
                                            "deep 등급에서 opencode 모자랄 때 · 모자랄 때 문턱 20% 아래"
                                            "(지금 opencode 후보 아님 · 모자랄 때 문턱 없음)")
        # the deep tier with its firsts low, and the light scene: the selector re-run under the
        # policy's bands changes the pick, so the deciding sentence is named
        self.assertEqual(shown["compare.primary_low"],
                         "먼저 쓰는 쪽의 남은 양이 적을 때(owner deep 등급) — 지금 codex → 방침 뒤 opencode · 문장 5")
        self.assertEqual(shown["compare.light"], "가벼운 일 — 지금 codex → 방침 뒤 opencode · 문장 3")
        self.assertIn("방침 뒤도 같음", shown["compare.same"])
        en, _ = self.policy_lines(rows_for(*held), "en")
        shown_en = dict(line.split("=", 1) for line in en)
        self.assertTrue(shown_en["policy.3"].endswith(
            "changes: in the light · mini tier(s): opencode first (now opencode last)"), shown_en["policy.3"])
        self.assertEqual(shown_en["compare.primary_low"],
                         "When the first-choice harnesses have little left (owner deep tier) "
                         "— now codex → with the policy opencode · sentence 5")
        # already there: light's opencode sits in last_resort today, so saying so changes nothing
        lines, _ = self.policy_lines(rows_for((3, "tier:light", "tier_candidates",
                                               {"bands": {"opencode": "last_resort"}})))
        shown = dict(line.split("=", 1) for line in lines)
        self.assertTrue(shown["policy.3"].endswith("→ 지금과 같음: 설정에 이미 light 등급에서 opencode 마지막"),
                        shown["policy.3"])
        # leaving the tier out is a band of its own
        lines, _ = self.policy_lines(rows_for((5, "tier:deep", "tier_candidates",
                                               {"bands": {"claude": "none"}})))
        shown = dict(line.split("=", 1) for line in lines)
        self.assertTrue(shown["policy.5"].endswith("달라짐: deep 등급에서 claude 안 씀(지금 claude 먼저)"),
                        shown["policy.5"])

    def test_a_table_kept_under_the_old_vocabulary_is_translated_again(self):
        self.assertEqual(P.VOCABULARY, "2")
        self.assertIsNone(P.parse_answer(answer(rows_for(), vocabulary="1"), SHA, 7))
        folder = P.state_dir(self.env)
        folder.mkdir(parents=True, exist_ok=True)
        old_key = f"{SHA[:24]}-v1"
        (folder / f"{old_key}.table.json").write_text(json.dumps(
            {"policy_sha256": SHA, "vocabulary": "1", "translated_at": 1797465120.0,
             "rows": rows_for((3, "tier:deep", "tier_candidates",
                               {"bands": {"opencode": "relief"}}))}), encoding="utf-8")
        calls = Calls()
        state = P.current(FOUND, environ=self.env, now=1797465120.0,
                          launcher=calls.launcher, fetcher=calls.fetcher)
        self.assertEqual(state["state"], "translating")   # the old table does not stand in for a new one
        self.assertEqual(len(calls.started), 1)
        self.assertEqual(calls.started[0][0], P.version_key(SHA))
        self.assertIn("tier_candidates", calls.started[0][1])


# ---------------------------------------------------------------------------
# 3. The side-by-side lines are facts
# ---------------------------------------------------------------------------

class SideBySideTest(Base):
    def test_with_the_policy_is_the_selector_run_again_and_numbers_name_the_deciding_sentence(self):
        # codex's share raised to 1 lets codex win when its reset is soon; sentence 4 (the last
        # tie-break) decides nothing there
        lines, scenes = self.policy_lines(rows_for((2, "all", "share", {"codex": 1.0}),
                                                   (4, "all", "order", ["codex", "claude"])))
        shown = dict(line.split("=", 1) for line in lines)
        self.assertEqual(shown["policy.2"], "「초기화가 곧이라 남은 양이 사라질 것 같으면 그쪽을 먼저 쓴다.」 → 달라짐: "
                                            "하네스별 몫 codex 1(지금 codex 0.5)")
        self.assertEqual(shown["policy.4"], "「OpenCode의 값싼 모델은 자주, 중간 모델은 적당히 쓴다.」 → 달라짐: "
                                            "같은 품질 후보 사이의 마지막 순서 codex → claude"
                                            "(지금 claude → codex → opencode)")
        self.assertEqual(shown["policy.1"], "「조건이 비슷하면 Claude에 더 맡기고, Codex는 Claude의 절반쯤만 쓴다.」 → 못 옮김: 뜻을 정하지 못함")
        self.assertTrue(shown["policy"].startswith("방침 글 7문장 · 달라지는 문장 2 · 지금과 같은 문장 0 · 못 옮긴 문장 5 · "))
        self.assertTrue(shown["policy"].endswith("에 옮김 · 실제 배정에는 아직 쓰지 않음"))
        scene = next(s for s in scenes if s["key"] == "reset_soon")
        # the same facts through `choose` directly, with today's inputs and with codex's share at 1
        user = {"preferred": "claude", "affinity_weight": 0.85, "preference_order": None}
        today = REASON.CAP.choose(REASON.TWO, REASON.OK, scene["counts"], ["claude", "codex", "opencode"],
                                  scene["scores"], strategy="balanced", usage_gate_used_percent=85,
                                  headroom_exponent=2, harness_weights={"codex": 0.5, "opencode": 0.2}, **user)
        after = REASON.CAP.choose(REASON.TWO, REASON.OK, scene["counts"], ["claude", "codex", "opencode"],
                                  scene["scores"], strategy="balanced", usage_gate_used_percent=85,
                                  headroom_exponent=2, harness_weights={"codex": 1.0, "opencode": 0.2}, **user)
        self.assertEqual((today.name, after.name), ("claude", "codex"))
        self.assertEqual(shown["compare.reset_soon"],
                         "codex 초기화가 곧일 때(owner deep 등급) — 지금 claude → 방침 뒤 codex · 문장 2")
        # leaving sentence 2 out gives today's pick back; leaving sentence 4 out does not
        allocation = DD.query_allocation(DD.load_and_validate(str(self.with_section), DD.default_topology_path()))
        self.assertEqual(shown["compare.named"], "사람이 codex로 지정했을 때(owner deep 등급) — 지금 codex(지정) · 방침 뒤도 같음")
        self.assertIn("· 방침 뒤도 같음", shown["compare.same"])
        changed = [key for key, text in shown.items() if key.startswith("compare.") and "→ 방침 뒤" in text]
        head = shown["compare"]
        self.assertEqual(head, f"장면 {len(scenes)}개 · 달라짐 {len(changed)} · 같음 {len(scenes) - len(changed)}"
                               " (지어낸 사실을 넣은 결과 · 실제 배정과 무관)")
        self.assertEqual(allocation["harness_weights"], {"codex": 0.5, "opencode": 0.2})   # the file is untouched
        # changed scenes come first, in the preview's order
        keys = [line.split("=", 1)[0] for line in lines if line.startswith("compare.")]
        self.assertEqual(keys[:len(changed)], changed)

    def test_two_sentences_needed_together_are_both_named(self):
        # each alone keeps claude in the equal scene; together they move the owner to codex,
        # so leaving out either one gives claude back
        lines, _scenes = self.policy_lines(rows_for((1, "all", "share", {"codex": 1.0, "claude": 0.6}),
                                                    (5, "owner", "role_preference", {"harness": "codex", "strength": 0.55})))
        shown = dict(line.split("=", 1) for line in lines)
        self.assertEqual(shown["compare.same"], "조건이 같을 때(owner deep 등급) — 지금 claude → 방침 뒤 codex · 문장 1, 5")

    def test_a_difference_either_sentence_makes_alone_names_neither(self):
        # each alone already moves the owner to codex: leaving out one sentence does not undo it
        lines, _scenes = self.policy_lines(rows_for((1, "owner", "role_preference", {"harness": "codex"}),
                                                    (5, "all", "share", {"claude": 0.05})))
        shown = dict(line.split("=", 1) for line in lines)
        self.assertEqual(shown["compare.same"],
                         "조건이 같을 때(owner deep 등급) — 지금 claude → 방침 뒤 codex · 한 문장만 빼서는 돌아가지 않음")

    def test_what_today_already_says_is_same_as_now(self):
        lines, _scenes = self.policy_lines(rows_for((1, "all", "share", {"claude": 1, "codex": 0.5}),
                                                    (7, "all", "existing_rule", "named_harness")))
        shown = dict(line.split("=", 1) for line in lines)
        self.assertTrue(shown["policy.1"].endswith("→ 지금과 같음: 설정에 이미 하네스별 몫 claude 1 · codex 0.5"))
        self.assertTrue(shown["policy.7"].endswith("→ 지금과 같음: 사람이 고른 하네스를 그대로 씀"))
        self.assertTrue(all("방침 뒤도 같음" in text for key, text in shown.items() if key.startswith("compare.")))

    def test_korean_and_english_say_the_same(self):
        rows = rows_for((2, "all", "share", {"codex": 1.0}), (4, "all", "usage_weight", 3),
                        (5, "worker", "role_preference", {"harness": "opencode", "strength": 0.9}),
                        (6, "owner", "owner_order", ["codex", "claude"]), (7, "all", "existing_rule", "named_harness"))
        rows[0] = {"n": 1, "unread": "cost_unreadable"}
        ko, _ = self.policy_lines(rows, "ko")
        en, _ = self.policy_lines(rows, "en")
        facts = re.compile(r"claude|codex|opencode|\d+(?:\.\d+)?")
        self.assertEqual([line.split("=", 1)[0] for line in ko], [line.split("=", 1)[0] for line in en])
        for k, e in zip(ko, en):
            with self.subTest(line=k.split("=", 1)[0]):
                # the sentence itself is the person's text: compare what follows it
                k_rest, e_rest = k.split("」", 1)[-1], e.split("”", 1)[-1]
                self.assertEqual(facts.findall(k_rest), facts.findall(e_rest))
        for line in ko + en:
            for internal in ("띠", "relief", "gate", "weight", "affinity"):
                self.assertNotIn(internal, line.split("=", 1)[1].split("」")[-1].split("”")[-1])

    def test_the_read_shows_translating_then_the_table(self):
        folder = P.state_dir(self.env)
        folder.mkdir(parents=True)
        key = P.version_key(SHA)
        receipt = folder / f"{key}.receipt"
        receipt.write_text("", encoding="utf-8")
        (folder / f"{key}.call.json").write_text(json.dumps({"policy_sha256": SHA, "vocabulary": P.VOCABULARY,
                                                             "receipt": str(receipt), "pid": os.getpid()}),
                                                 encoding="utf-8")
        self.assertEqual(self.read(self.with_section).splitlines()[18:],
                         ["policy=방침 글 7문장 · 옮기는 중 · 지금 배정 그대로"])
        receipt.write_text(json.dumps({"route_id": "rt-x", "state": "completed",
                                       "summary": answer(rows_for())}) + "\n", encoding="utf-8")
        lines = self.read(self.with_section, "en").splitlines()
        self.assertTrue(lines[18].startswith("policy=Policy text 7 sentences · 0 change · 0 same as now · "
                                             "7 not translated · translated "), lines[18:])
        self.assertTrue(lines[18].endswith(" · not used for real allocation yet"))


# ---------------------------------------------------------------------------
# 4. The section is read the way a person writes it
# ---------------------------------------------------------------------------

def section_of(sentences):
    return "# 배분 방침 시작\n" + "".join(f"# {s}\n" for s in sentences) + "# 배분 방침 끝\n"


class ForgivingSectionTest(Base):
    def test_blank_and_hash_only_lines_do_not_hide_the_section(self):
        text = ("# 배분 방침 시작\n\n# 첫 문장이다.\n   \n#\n# 둘째 문장이다.\n\t\n# 배분 방침 끝\n")
        self.assertEqual(P.sentences(text), ["첫 문장이다.", "둘째 문장이다."])

    def test_a_section_with_blank_lines_still_shows_its_line(self):
        path = self.tmp / "blank.yaml"
        path.write_text(SECTION.replace("# 배분 방침 시작\n", "# 배분 방침 시작\n\n   \n#\n") + CONFIG, encoding="utf-8")
        *_, last = self.read(path, AGENT_ALLOCATION_POLICY_CALL="0").splitlines()
        self.assertEqual(last, "policy=방침 글 7문장 · 아직 옮기지 못함 · 지금 배정 그대로 · 글을 고치면 다시 옮깁니다")

    def test_the_not_translated_line_says_editing_the_text_retries_in_english_too(self):
        *_, last = self.read(self.with_section, "en", AGENT_ALLOCATION_POLICY_CALL="0").splitlines()
        self.assertEqual(last, "policy=Policy text 7 sentences · not translated yet · allocation unchanged "
                               "· editing the text translates it again")


class UnreadableSectionTest(Base):
    CASES = (
        ("no_end", "# 배분 방침 시작\n# 하나다.\n"),
        ("not_comment", "# 배분 방침 시작\n# 하나다.\nkey: 1\n# 배분 방침 끝\n"),
        ("empty", "# 배분 방침 시작\n\n#\n# 배분 방침 끝\n"),
    )
    KO = {"no_end": "끝 표식이 없음", "not_comment": "구획 안에 주석이 아닌 줄이 있음", "empty": "문장이 하나도 없음"}
    EN = {"no_end": "no end marker", "not_comment": "a line inside the section is not a comment",
          "empty": "no sentences in it"}

    def shown(self, text, lang):
        path = self.tmp / "unreadable.yaml"
        path.write_text(text, encoding="utf-8")
        config = DD.load_and_validate(str(self.plain), DD.default_topology_path())
        with mock.patch.object(P, "current") as current:
            lines = DD.allocation_policy_lines(config, str(path), [], t=self.translator(lang), environ=self.env)
        current.assert_not_called()   # an unreadable section never starts the unit
        return lines

    def test_each_unreadable_shape_says_why_and_starts_no_unit(self):
        for code, text in self.CASES:
            with self.subTest(shape=code, lang="ko"):
                self.assertEqual(self.shown(text, "ko"),
                                 [f"policy=방침 구획을 읽지 못함: {self.KO[code]} · 지금 배정 그대로"])
            with self.subTest(shape=code, lang="en"):
                self.assertEqual(self.shown(text, "en"),
                                 [f"policy=Could not read the policy section: {self.EN[code]} · allocation unchanged"])

    def test_no_start_marker_at_all_stays_silent(self):
        config = DD.load_and_validate(str(self.plain), DD.default_topology_path())
        self.assertEqual(DD.allocation_policy_lines(config, str(self.plain), [], t=self.translator("ko"),
                                                    environ=self.env), [])

    def test_the_cli_shows_the_unreadable_line(self):
        path = self.tmp / "unreadable.yaml"
        path.write_text("# 배분 방침 시작\n# 하나다.\n" + CONFIG, encoding="utf-8")
        for lang, expected in (("ko", "policy=방침 구획을 읽지 못함: 구획 안에 주석이 아닌 줄이 있음 · 지금 배정 그대로"),
                               ("en", "policy=Could not read the policy section: "
                                      "a line inside the section is not a comment · allocation unchanged")):
            with self.subTest(lang=lang):
                *_, last = self.read(path, lang, AGENT_ALLOCATION_POLICY_CALL="0").splitlines()
                self.assertEqual(last, expected)


class TruncationTest(Base):
    def file_of(self, sentences):
        path = self.tmp / "policy.yaml"
        path.write_text(section_of(sentences) + CONFIG, encoding="utf-8")
        return path

    def head_of(self, path, lang="ko"):
        lines = self.read(path, lang, AGENT_ALLOCATION_POLICY_CALL="0").splitlines()
        return [line for line in lines if line.startswith("policy=")][0]

    def shown(self, path, lang="ko"):
        config = DD.load_and_validate(str(path), DD.default_topology_path())
        return DD.allocation_policy_lines(config, str(path), [], t=self.translator(lang),
                                          environ={**self.env, "AGENT_ALLOCATION_POLICY_CALL": "0"})

    def test_more_than_the_limit_says_so_and_the_hash_covers_the_whole_text(self):
        sentences = [f"문장 {i}다." for i in range(1, 46)]
        path = self.file_of(sentences)
        self.assertEqual(self.head_of(path),
                         "policy=방침 글 40문장 · 아직 옮기지 못함 · 지금 배정 그대로 · 글을 고치면 다시 옮깁니다 "
                         "· 앞 40문장까지 읽음")
        self.assertEqual(self.head_of(path, "en"),
                         "policy=Policy text 40 sentences · not translated yet · allocation unchanged "
                         "· editing the text translates it again · read only the first 40 sentences")
        # the table kept for the text before the cut is the one this read uses
        self.keep_table([{"n": n, "unread": "meaning_unclear"} for n in range(1, 41)], found=sentences)
        head = self.shown(path)[0]
        self.assertTrue(head.startswith("policy=방침 글 40문장 · 달라지는 문장 0 · 지금과 같은 문장 0 · 못 옮긴 문장 40 · "))
        self.assertIn("앞 40문장까지 읽음", head)
        # but editing only the cut-off tail is a new version: that table no longer applies
        edited = self.file_of(sentences[:-1] + ["바뀐 마지막 문장이다."])
        self.assertIn("아직 옮기지 못함", self.shown(edited)[0])

    def test_a_sentence_longer_than_the_limit_says_so_and_the_hash_covers_the_whole_sentence(self):
        long_sentence = "가" * 400
        path = self.file_of([long_sentence])
        self.assertEqual(P.sentences(path.read_text(encoding="utf-8")), [long_sentence[:300]])
        self.assertEqual(self.head_of(path),
                         "policy=방침 글 1문장 · 아직 옮기지 못함 · 지금 배정 그대로 · 글을 고치면 다시 옮깁니다 "
                         "· 문장은 앞 300자까지 읽음")
        self.keep_table([{"n": 1, "unread": "meaning_unclear"}], found=[long_sentence])
        head = self.shown(path)[0]
        self.assertTrue(head.startswith("policy=방침 글 1문장 · 달라지는 문장 0 · 지금과 같은 문장 0 · 못 옮긴 문장 1 · "))
        self.assertIn("문장은 앞 300자까지 읽음", head)
        # editing past character 300 is a new version too
        edited = self.file_of([long_sentence[:350] + "나" + long_sentence[351:]])
        self.assertIn("아직 옮기지 못함", self.shown(edited)[0])

    def test_both_limits_are_named_together(self):
        path = self.file_of(["가" * 400] + [f"문장 {i}다." for i in range(2, 46)])
        head = self.head_of(path)
        self.assertIn("앞 40문장까지 읽음", head)
        self.assertIn("문장은 앞 300자까지 읽음", head)


if __name__ == "__main__":
    unittest.main()
