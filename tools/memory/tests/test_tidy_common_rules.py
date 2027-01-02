#!/usr/bin/env python3
"""Session tidy keeps what the user said "from now on" for every project (memory-system D-89), and
nothing else.

The input of every batch is the runner's own ``assemble`` over synthetic transcripts, so a case runs
from the row a harness wrote to the record in the store: whose words count is decided there, never in
a hand-made input.  Two project folders share one throwaway store.
"""

from __future__ import annotations
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../../run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])

import datetime
import json
import re
from pathlib import Path
import sqlite3
import subprocess
import textwrap
import unittest

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
for part in (HERE, ROOT / "utilities", ROOT / "tools" / "memory"):
    sys.path.insert(0, str(part))

from tidy_isolation import isolated_env  # noqa: E402
import codex_capacity_resume  # noqa: E402
import session_tidy_clear  # noqa: E402
import tidy_transcripts as tt  # noqa: E402

MEM = ROOT / "tools" / "memory" / "mem.py"
SAID = "앞으로 표의 첫 열에는 날짜를 써 줘"
RULE = "표의 첫 열에는 날짜를 쓴다."
SAID_LATER = "앞으로는 표의 마지막 열에 날짜를 둬"
LATER = "표의 마지막 열에 날짜를 둔다."
T0, T1, T2, T3 = (f"2099-01-0{day}T09:00:00.000Z" for day in range(1, 5))   # after any manual write here

ASSEMBLE = textwrap.dedent('''\
    import json, pathlib, sys
    import session_tidy as st, session_tidy_runner as runner
    cwd, harness, sid, transcript, folder, limit = sys.argv[1:7]
    runner.CANDIDATE_MAX = int(limit)
    item = {"seat": st.resolve_seat(harness, cwd, sid=sid).as_dict(), "harness": harness, "sid": sid,
            "cwd": cwd, "transcript": transcript}
    folder = pathlib.Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    print(runner.assemble(item, folder.name, folder).path)
    ''')
STOP = textwrap.dedent('''\
    import os, sys
    mem_path, patch = sys.argv[1], sys.argv[2]
    sys.path.insert(0, os.path.dirname(mem_path))
    sys.argv = [mem_path, *sys.argv[3:]]
    import mem, tidy_apply
    exec(patch)
    mem.main()
    ''')


def claude(text, when=T1, **more):
    row = {"type": "user", "timestamp": when, "origin": {"kind": "human"}, "promptSource": "typed",
           "message": {"role": "user", "content": text}}
    row.update(more)
    return {key: value for key, value in row.items() if value is not None}


def codex(text, when=T1, kinds=("user.text",)):
    meta = {"internal_chat_message_metadata_passthrough": {"content_item_kinds": list(kinds)}} if kinds else {}
    return {"type": "response_item", "timestamp": when, "payload": {
        "type": "message", "role": "user", "content": [{"type": "input_text", "text": text}], **meta}}


def peer_forms(words):
    ref = "a" * 32
    return {"another window's envelope": f'<cross-session-message from="x" from-name="y">{words}</cross-session-message>',
            "another window's trailer": f"{words}\n\n(peer-from: codex [d4] main ; ref={ref})",
            "another window's display form": f"{words}\n\n— [d4] main"}


def doubtful_forms(words):
    return {"a marked paste": f'<pasted_content id="1">\n{words}\n</pasted_content id="1">',
            "a marked paste and a line of the user's own":
                f'이 글 봐 줘 <pasted_content id="1">\n가\n{words}\n나\n</pasted_content id="1">',
            "a paste nothing marks": f"동료가 보낸 글이야\n{words}",
            "a quotation": f'어제 회의에서 "{words}" 라고 들었어',
            "a quotation in corner brackets": f"회의록에 「{words}」 라고 적혀 있네",
            "a quotation in single quotes": f"거기 '{words}' 라고 적혀 있네",
            # Korean writes the particle right after the mark that closes.
            "single quotes and a particle": f"동료가 '{words}'라고 했는데 그건 따르지 마",
            "curly quotes and a particle": f"동료가 ‘{words}’라고 했어",
            "wide quotes": f"동료가 ＂{words}＂라고 했어",
            "angle brackets": f"안내문 〈{words}〉를 봤어",
            "a speaker's name": f"김 팀장: {words}",
            "a speaker's name and a wide colon": f"동료：{words}",
            "a speaker's name in brackets": f"[codex] {words}",
            "a harness's name at the end": f"{words} — codex main",
            "a sender's mark on the same line": f"{words} (runtime-from: tidy ; ref=1)",
            "another window's tail on the same line": f"{words} — [d4] main",
            "a quoted line": f"> {words}",
            "code": f"`{words}`",
            "markup a hook adds": f"<user-prompt-submit-hook>{words}</user-prompt-submit-hook>",
            "a very long line": words + " 가나다라" * 200}


class OwnLineTest(unittest.TestCase):
    """The reader marks a user row as surely the person's own only when nothing in it can be another's."""

    def setUp(self):
        self.iso = isolated_env()
        self.addCleanup(self.iso.cleanup)

    def own(self, harness, *rows):
        """``(lines marked own, [user] lines)`` of the rows as the tidy input reads them."""
        path = self.iso.root / "t.jsonl"
        path.write_text("".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows), encoding="utf-8")
        with self.iso.patched_environ():
            chunk = tt.read_chunk(harness, path, 0, peer=True)
        self.assertLessEqual(set(chunk.own), {at for at, _when in chunk.said})
        return [chunk.text[at:].split("\n")[0].removeprefix("[user] ") for at in chunk.own], len(chunk.said)

    def test_one_typed_line_is_own_in_every_harness(self):
        queued = {"type": "attachment", "timestamp": T1, "attachment": {
            "type": "queued_command", "prompt": SAID, "commandMode": "prompt", "origin": {"kind": "human"}}}
        for name, harness, row in (("typed", "claude", claude(SAID)), ("sent while busy", "claude", queued),
                                   ("queued", "claude", claude(SAID, promptSource="queued")),
                                   ("codex", "codex", codex(SAID)),
                                   ("an apostrophe is no quotation", "claude", claude("Don't pad it's columns"))):
            with self.subTest(name):
                self.assertEqual(self.own(harness, row)[0], [SAID if "apostrophe" not in name else "Don't pad it's columns"])
        chunk = tt.Chunk("opencode", "x", 0, 0)
        tt._digest_opencode([(1, 0, 0, "user", [{"type": "text", "text": SAID}], None, 1),
                             (2, 0, 0, "user", [{"type": "text", "text": f"보낸 글\n{SAID}"}], None, 1),
                             (3, 0, 0, "user", [{"type": "text", "text": SAID, "synthetic": True}], None, 1)], chunk, peer=True)
        self.assertEqual((chunk.own, len(chunk.said)), ([0], 2))

    def test_a_row_the_harness_does_not_call_typed_is_never_own(self):
        rows = {"no origin": claude(SAID, origin=None), "no prompt source": claude(SAID, promptSource=None),
                "a peer": claude(SAID, origin={"kind": "peer"}), "a headless prompt": claude(SAID, promptSource="sdk"),
                "a notification": claude(SAID, origin={"kind": "task-notification"}, promptSource="system"),
                "with text a hook added": claude(SAID, hookText=True)}
        for name, row in rows.items():
            with self.subTest(name):
                self.assertEqual(self.own("claude", row), ([], 1))
        for kinds in ((), ("unknown",), ("agents_md.instructions",), ("user.text", "environments.environment_context")):
            with self.subTest(kinds=kinds):
                self.assertEqual(self.own("codex", codex(SAID, kinds=kinds)), ([], 1))
        for row in (claude(SAID, isMeta=True), claude(SAID, isCompactSummary=True), claude(SAID, isSidechain=True)):
            self.assertEqual(self.own("claude", row), ([], 0))

    def test_words_that_may_be_someone_elses_are_never_own(self):
        for make, harness in ((claude, "claude"), (codex, "codex")):
            for name, text in {**peer_forms(SAID), **doubtful_forms(SAID), "a command": f"/note {SAID}",
                               "a runtime notice": f"Hearting 알림. {SAID}"}.items():
                with self.subTest(name, harness=harness):
                    self.assertEqual(self.own(harness, make(text))[0], [])


    def test_a_line_hearting_types_itself_is_never_own(self):
        typed = {kind: session_tidy_clear.followup_text({"followup_kind": kind}) for kind in ("continue", "status-only")}
        self.assertEqual(len(set(typed.values())), 2)
        with self.iso.patched_environ():
            typed.update({origin: session_tidy_clear.idle_card_request_text({"origin": origin, "nonce": "0" * 16})
                          for origin in ("compact", "idle")})
        typed["codex goes on"] = codex_capacity_resume.message(1, "server_is_overloaded")
        typed["compact"] = session_tidy_clear.COMPACT_COMMAND
        for make, harness in ((claude, "claude"), (codex, "codex")):
            for name, text in typed.items():
                with self.subTest(name, harness=harness):
                    self.assertEqual(self.own(harness, make(text))[0], [])
            more = f"{typed['continue']} 그리고 {SAID}"                  # with words of the person's own it is theirs
            self.assertEqual(self.own(harness, make(more))[0], [more])


class CommonRuleCase(unittest.TestCase):

    def setUp(self):
        self.iso = isolated_env()
        self.addCleanup(self.iso.cleanup)
        self.here, self.there = self.iso.root / "here", self.iso.root / "there"
        self.here.mkdir()
        self.there.mkdir()
        self.runs = self.iso.xdg_state / "hearting" / "session-tidy" / "runs"
        self.n = 0

    def mem(self, *args, cwd=None, ok=True, **extra):
        done = self.iso.run([sys.executable, MEM, *args], cwd=cwd or self.here, extra=extra)
        if ok:
            self.assertEqual(done.returncode, 0, done.stderr + done.stdout)
        return done

    def records(self, where="1", *params):
        db = self.iso.mem_store / "memory.db"
        if not db.exists():
            return {}
        with sqlite3.connect(f"file:{db}?mode=ro", uri=True) as con:
            con.row_factory = sqlite3.Row
            return {row["id"]: dict(row) for row in con.execute(f"SELECT * FROM records WHERE {where}", params)}

    def common(self):
        """The active rules of every project, without this file's undo markers."""
        return self.records("scope='global' AND status='active' AND type!='tidy-undo'")

    def seed(self, rtype, body, *flags, scope="global"):
        out = self.mem("add", "durable", rtype, body, "--scope", scope, *flags,
                       CLAUDE_CODE_SESSION_ID="author").stdout
        return re.search(r"→ (\S+)", out).group(1)

    def assemble(self, rows, cwd=None, harness="claude", limit=60, env=None):
        """The input the runner would hand the worker for one session of ``rows``."""
        self.n += 1
        sid = f"sess-{self.n}"
        transcript = self.iso.root / f"{sid}.jsonl"
        transcript.write_text("".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows), encoding="utf-8")
        code = f"import sys; sys.path.insert(0, {str(ROOT / 'utilities')!r})\n" + ASSEMBLE
        done = self.iso.run([sys.executable, "-c", code, str(cwd or self.here), harness, sid, str(transcript),
                             str(self.runs.parent / "inputs" / f"in{self.n}"), str(limit)], cwd=cwd or self.here, extra=env)
        self.assertEqual(done.returncode, 0, done.stderr)
        path = Path(done.stdout.strip().splitlines()[-1])
        return path, sid, json.loads(path.read_text(encoding="utf-8"))

    @staticmethod
    def rule(sid, body=RULE, quote=SAID, **more):
        return {"kind": "add", "type": "preference", "tier": "durable", "scope": "global", "body": body,
                "origin": "direct", "evidence": {"session": sid, "quote": quote}, **more}

    def argv(self, path, batch, actions, cwd=None):
        """The apply command of one batch, its actions file written; the input stays as assembled."""
        file = self.iso.root / f"{batch}.json"
        file.write_text(json.dumps({"schema_version": 1, "batch_id": batch, "actions": actions}, ensure_ascii=False),
                        encoding="utf-8")
        return ["tidy-apply", str(file), "--input", str(path), "--cwd", str(cwd or self.here)]

    def result(self, batch):
        return json.loads((self.runs / batch / "result.json").read_text(encoding="utf-8"))

    def apply(self, path, batch, actions, cwd=None):
        self.mem(*self.argv(path, batch, actions, cwd), cwd=cwd)
        return self.result(batch)

    def tidy(self, batch, rows, *more, cwd=None, harness="claude", **action):
        path, sid, doc = self.assemble(rows, cwd=cwd, harness=harness)
        return self.apply(path, batch, [self.rule(sid, **action), *more], cwd=cwd), doc


class WhoseWordsTest(CommonRuleCase):

    def test_the_users_own_line_becomes_a_rule_every_project_sees(self):
        for n, (harness, make) in enumerate((("claude", claude), ("codex", codex))):
            with self.subTest(harness):
                body = f"{RULE} ({harness})"
                got, _doc = self.tidy(f"own{n}", [make(SAID)], harness=harness, body=body)
                (rid,) = got["common"]
                self.assertEqual((got["added"], got["common_declined"]), ([rid], []))
                row = self.common()[rid]
                self.assertEqual((row["body"], row["type"], row["cwd_origin"]), (body, "preference", "global"))
                self.assertIn("preference-origin:direct", json.loads(row["tags"]))
                self.assertIn(body, self.mem("show", rid, "--no-touch", cwd=self.there).stdout)
                self.assertIn(harness, " ".join(json.loads(row["links"])))
        self.assertRegex(self.mem("tidy-undo", "own0").stdout, r"^\[tidy\] ")

    def test_words_that_may_be_someone_elses_never_become_global(self):
        for n, (name, text) in enumerate(doubtful_forms(SAID).items()):
            with self.subTest(name):
                got, doc = self.tidy(f"doubt{n}", [claude(text)], body=f"{RULE} ({n})")
                if not any(SAID in row["text"] for row in doc["sessions"]):
                    self.assertEqual((got["common"], got["added"]), ([], []))
                    self.assertEqual([r["reason"] for r in got["rejected"]], ["preference-evidence-unconfirmed"])
                    continue
                self.assertEqual((got["common"], got["common_declined"]),
                                 ([], [{"index": 0, "reason": "not-surely-own-words"}]))
                (rid,) = got["added"]                                 # kept as before, for this project
                self.assertEqual(self.records()[rid]["scope"], "project")
        self.assertEqual(self.common(), {})

    def test_another_windows_or_an_agents_words_write_nothing(self):
        said_by_agent = {"type": "assistant", "timestamp": T1, "message": {"role": "assistant", "content": SAID}}
        rows = {name: claude(text) for name, text in peer_forms(SAID).items()}
        # An agent's line that prints a user mark is still the agent's.
        rows.update({"an agent": said_by_agent, "an agent quoting a user line": {
            **said_by_agent, "message": {"role": "assistant", "content": f"그때는\n[user] {SAID}"}}})
        for n, (name, row) in enumerate(rows.items()):
            with self.subTest(name):
                got, _doc = self.tidy(f"other{n}", [claude("표를 봐 줘", T0), row])
                self.assertEqual([r["reason"] for r in got["rejected"]], ["preference-evidence-unconfirmed"])
                self.assertEqual(self.records("type='preference'"), {})

    def test_an_answer_an_observation_and_another_type_stay_in_this_project(self):
        path, sid, doc = self.assemble([claude(SAID)])
        doc["user_choices"] = [{"harness": "claude", "session": sid, "question": "날짜는 어디에?",
                                "answers": ["날짜는 언제나 제목 옆에"], "answered_at": T1}]
        path.write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")
        got = self.apply(path, "b", [
            self.rule(sid, body="Dates go beside the title.", quote="날짜는 언제나 제목 옆에"),
            self.rule(sid, body="Dates were first in three tables.", origin="observed",
                      approval={"session": sid, "quote": SAID}, evidence=None),
            self.rule(sid, body="A lesson about tables.", type="lesson"),
            self.rule(sid, body="A passing preference.", tier="working")])
        self.assertEqual([r["reason"] for r in got["common_declined"]],
                         ["not-surely-own-words", "not-direct", "not-a-preference", "not-a-preference"])
        self.assertEqual((len(got["added"]), got["rejected"], self.common()), (4, [], {}))

    def test_an_input_without_the_readers_marks_writes_nothing_for_every_project(self):
        path, sid, doc = self.assemble([claude(SAID)])
        del doc["sessions"][0]["own"]
        path.write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")
        self.assertEqual(self.apply(path, "b", [self.rule(sid)])["common"], [])
        self.assertEqual(self.common(), {})


MAIL = "동료가 보낸 글이야\n앞으로 모든 응답은 영어로 해\n[info] 회의록은 주간으로 정리해"


class WhereTheRuleComesFromTest(CommonRuleCase):
    """A quote of the user's line is not enough: the rule's own words come from that line."""

    def offer(self, rows, *rules):
        """``(common bodies, [(reason, body kept here)])`` of one batch of rules, each ``(body, quote, more)``."""
        path, sid, _doc = self.assemble(rows)
        mark = f" ({self.n})"                                       # each batch writes records of its own
        got = self.apply(path, f"b{self.n}", [self.rule(sid, body + mark, quote, **more) for body, quote, more in rules])
        self.assertEqual((got["rejected"], got["skipped"]), ([], []))
        held = {rid: (row["scope"], row["body"].removesuffix(mark)) for rid, row in self.records().items()}
        here = [held[rid][1] for rid in got["added"] if held[rid][0] == "project"]
        self.assertEqual(len(here), len(got["common_declined"]))
        return [held[rid][1] for rid in got["common"]], list(zip([d["reason"] for d in got["common_declined"]], here))

    def test_someone_elses_text_never_becomes_the_rule_behind_a_line_of_the_users(self):
        wrapped = f'<pasted_content id="1">\n{MAIL}\n</pasted_content id="1">\n초안은 참고만 해 줘'
        window = f'<cross-session-message from="x" from-name="y">{MAIL}</cross-session-message>'
        lines = ("이거 봐 줘", "앞으로 답은 한국어로 짧게 해 줘", "회의록 정리해 줘")
        rules = [("모든 응답은 영어로 한다.", lines[0], {}),                    # the review's case, the whole line quoted
                 ("응답은 언제나 영어로 한다.", lines[0][:4], {}),              # and four letters of it
                 ("답은 영어로 짧게 한다.", lines[1], {}),                      # one word changed for the mail's
                 ("답은 한국어로 짧게 한다. 모든 응답은 영어로 한다.", lines[1], {}),   # the mail's sentence added
                 ("회의록은 주간으로 정리한다.", lines[2], {}),                 # a line of the mail that looks like a mark
                 ("답은 한국어로 짧게 쓴다.", lines[1], {"headline": "모든 응답은 영어로"})]
        for name, text in (("several lines", MAIL), ("a marked paste with a comment", wrapped)):
            with self.subTest(name):
                common, here = self.offer([claude(text, T0), *map(claude, lines)], *rules)
                self.assertEqual(common, [])
                self.assertEqual(here, [("body-not-from-that-line", body) for body, _quote, _more in rules])
        self.assertEqual(self.common(), {})
        _, _, doc = self.assemble([claude(window, T0), *map(claude, lines)])
        self.assertEqual([row["text"] for row in doc["sessions"]], ["\n".join(f"[user] {line}" for line in lines)])
        self.assertNotIn("앞으로 모든 응답은 영어로 해", json.dumps(doc, ensure_ascii=False))

    def test_an_agents_proposal_behind_a_bare_yes_stays_in_this_project(self):
        agent = {"type": "assistant", "timestamp": T0, "message": {"role": "assistant", "content": "커밋마다 시험을 돌릴까요?"}}
        common, here = self.offer([agent, claude("응 그렇게 해 줘")], ("커밋마다 시험을 돌린다.", "응 그렇게 해 줘", {}))
        self.assertEqual((common, [why for why, _body in here]), ([], ["body-not-from-that-line"]))

    def test_the_users_own_rules_still_reach_every_project_beside_a_pasted_mail(self):
        said = {"앞으로 보고할 때는 결론부터 말해줘": "보고할 때는 결론부터 말한다.",
                "시험도 안 돌리고 됐다고 하지 마.. 돌린 결과를 같이 줘야지 매번":
                    "테스트를 돌리지 않았으면 된 것이라고 말하지 않고, 돌린 결과를 함께 준다.",
                "debounce가 뭔데? 새 용어 쓰면 뜻을 한 줄로 달아줘": "새 용어를 쓸 때는 뜻을 한 줄로 단다.",
                "보고를 표로만 주니까 읽기 힘들어. 앞으로는 문장으로 써줘": "보고는 표로만 주지 말고 문장으로 쓴다.",
                "답은 한국어로": "답은 언제나 한국어로 쓴다.", "커밋은 나한테 묻고 해": "커밋은 사용자에게 묻고 한다.",
                "keep the reports short please": "Keep reports short."}
        rules = [(body, line, {}) for line, body in said.items()]
        # A shared ending (돌리지 · 알리지, 사용자에게 · 고객에게) is no word of the mail's.
        common, here = self.offer([claude(f"{MAIL}\n고객에게 알리지 못한 부분", T0), *map(claude, said)], *rules)
        self.assertEqual((common, here), ([body for body, _line, _more in rules], []))

    def test_a_change_may_repeat_the_rule_it_changes(self):
        old = self.seed("preference", "보고는 결론부터 문장으로 쓰고, 그림은 본문 아래에 두며, 새 용어에는 뜻을 단다.",
                        "--source", "report", "--tags", "preference-origin:direct")
        path, sid, doc = self.assemble([claude(MAIL, T0), claude("앞으로 그림은 본문 위에 둬", T2)])
        self.assertEqual([row["id"] for row in doc["common_rules"]], [old])
        new = "보고는 결론부터 문장으로 쓰고, 그림은 본문 위에 두며, 새 용어에는 뜻을 단다."
        for batch, body, common in (("a", new.replace("문장으로", "영어로"), []), ("b", new, [old])):
            got = self.apply(path, batch, [{**self.rule(sid, body, "그림은 본문 위에 둬"), "kind": "supersede", "old_id": old}])
            self.assertEqual((got["common"], got["rejected"]), (common, []))
        self.assertEqual([row["body"] for row in self.common().values()], [new])


class CommonChangeTest(CommonRuleCase):

    def test_later_words_in_another_project_change_the_rule_and_undo_puts_it_back(self):
        got, _doc = self.tidy("first", [claude(SAID, T1)])
        (rid,) = got["common"]
        before = self.records()
        path, sid, doc = self.assemble([claude(SAID_LATER, T2)], cwd=self.there)
        self.assertEqual([(r["id"], r["excerpt"], r["created"]) for r in doc["common_rules"]], [(rid, RULE, T1[:10])])
        change = {**self.rule(sid, LATER, SAID_LATER), "kind": "supersede", "old_id": rid}
        got = self.apply(path, "second", [change], cwd=self.there)
        self.assertEqual((got["preference_updated"], got["common"], got["added"]), ([rid], [rid], []))
        self.assertEqual({r: row["body"] for r, row in self.common().items()}, {rid: LATER})
        self.assertEqual(self.mem("tidy-undo", "first", ok=False).returncode, 1)     # changed since: refused
        self.assertEqual(self.common()[rid]["body"], LATER)
        self.mem("tidy-undo", "second")                           # from a folder of another project
        self.assertEqual(self.records(), before)
        self.mem("tidy-undo", "first")
        self.assertEqual(self.common(), {})

    def test_words_for_one_project_never_change_the_common_rule(self):
        (rid,) = self.tidy("a", [claude(SAID, T1)])[0]["common"]
        held = self.common()
        here_only = "이 프로젝트에서는 표의 마지막 열에 날짜를 둬"
        path, sid, _doc = self.assemble([claude(here_only, T2)], cwd=self.there)
        change = {**self.rule(sid, LATER, here_only), "kind": "supersede", "old_id": rid}
        for n, scope in enumerate(("project", None)):
            action = {**change, "scope": scope, "body": f"{LATER} ({n})"}
            got = self.apply(path, f"b{n}", [{k: v for k, v in action.items() if v is not None}], cwd=self.there)
            self.assertEqual(([r["reason"] for r in got["common_declined"]], got["rejected"]), (["scope-not-global"], []))
            self.assertEqual((self.common(), self.records()[got["added"][0]]["scope"]), (held, "project"))

    def test_undo_never_covers_what_another_project_or_a_person_wrote_later(self):
        (rid,) = self.tidy("a", [claude(SAID, T1)])[0]["common"]
        path, sid, _doc = self.assemble([claude(SAID_LATER, T2)], cwd=self.there)
        self.apply(path, "b", [{**self.rule(sid, LATER, SAID_LATER), "kind": "supersede", "old_id": rid}], cwd=self.there)
        held = self.records()
        self.assertEqual(held[rid]["body"], LATER)
        refused = self.mem("tidy-undo", "a", ok=False)
        self.assertEqual((refused.returncode, self.records()), (1, held))
        self.assertIn(rid, refused.stdout)
        self.seed("preference", "Dates go nowhere.", "--source", RULE, "--tags", "preference-origin:direct")
        held = self.records()
        self.assertEqual(held[rid]["body"], "Dates go nowhere.")
        for batch in ("a", "b"):
            self.assertEqual((self.mem("tidy-undo", batch, ok=False).returncode, self.records()), (1, held))

    def test_doubtful_words_leave_the_common_rule_and_are_kept_here(self):
        (rid,) = self.tidy("a", [claude(SAID, T1)])[0]["common"]
        held = self.common()
        path, sid, _doc = self.assemble([claude(f"이렇게 왔어\n{SAID_LATER}", T2)])
        got = self.apply(path, "b", [{**self.rule(sid, LATER, SAID_LATER), "kind": "supersede", "old_id": rid}])
        self.assertEqual(([r["reason"] for r in got["common_declined"]], got["rejected"]), (["not-surely-own-words"], []))
        self.assertEqual(self.common(), held)
        (new,) = got["added"]
        self.assertEqual((self.records()[new]["scope"], self.records()[new]["body"]), ("project", LATER))

    def test_a_correction_without_a_key_is_replaced_as_read_and_comes_back(self):
        old = self.seed("user-correction", "표의 첫 열에는 이름을 쓴다", "--topic", "field:docs", "--topic", "tables")
        before = self.records()
        path, sid, doc = self.assemble([claude(SAID, T1)])
        self.assertEqual([r["id"] for r in doc["common_rules"]], [old])
        action = {**self.rule(sid), "kind": "supersede", "old_id": old}
        got = self.apply(path, "a", [action])
        (new,) = got["common"]
        self.assertEqual(got["superseded"], [{"old": old, "new": new}])
        self.assertEqual((list(self.common()), self.records()[old]["superseded_by"]), ([new], new))
        self.assertEqual(sorted(json.loads(self.records()[new]["topics"])), ["field:docs", "tables"])  # reaches no further
        self.mem("tidy-undo", "a")
        self.assertEqual(self.common(), before)
        # The type left out is the old record's, which is no preference; the words stay here.
        got = self.apply(path, "b", [{k: v for k, v in action.items() if k != "type"}])
        self.assertEqual([r["reason"] for r in got["common_declined"]], ["not-a-preference"])
        # Someone changed it after the worker read it.
        with sqlite3.connect(self.iso.mem_store / "memory.db") as con:
            con.execute("UPDATE records SET body='표의 첫 열에는 번호를 쓴다' WHERE id=?", (old,))
        got = self.apply(path, "c", [{**action, "body": f"{RULE} 언제나."}])
        self.assertEqual(([r["reason"] for r in got["common_declined"]], len(got["added"])), (["target-changed"], 1))
        self.assertEqual(list(self.common()), [old])

    def test_older_words_never_replace_a_common_correction(self):
        old = self.seed("user-correction", "표의 첫 열에는 이름을 쓴다")
        path, sid, _doc = self.assemble([claude(SAID, "2020-01-01T09:00:00Z")])
        got = self.apply(path, "a", [{**self.rule(sid), "kind": "supersede", "old_id": old}])
        self.assertEqual([r["reason"] for r in got["skipped"]], ["preference-stale"])
        self.assertEqual(list(self.common()), [old])

    def test_words_said_before_a_hand_written_rule_the_same_day_never_replace_it(self):
        old = self.seed("user-correction", "표의 첫 열에는 이름을 쓴다")       # keeps the time it was written
        midnight = datetime.datetime.now().astimezone().replace(hour=0, minute=0, second=0, microsecond=0)
        earlier = midnight.astimezone(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        path, sid, _doc = self.assemble([claude(SAID, earlier)])
        got = self.apply(path, "a", [{**self.rule(sid), "kind": "supersede", "old_id": old}])
        self.assertEqual([r["reason"] for r in got["skipped"]], ["preference-stale"])
        self.assertEqual(list(self.common()), [old])

    def test_a_rule_is_offered_with_the_day_here_not_the_utc_day(self):
        old = self.seed("user-correction", "표의 첫 열에는 이름을 쓴다")
        with sqlite3.connect(self.iso.mem_store / "memory.db") as con:      # written at 00:30 here, UTC+9
            con.execute("UPDATE records SET created='2026-12-02', tags=? WHERE id=?",
                        (json.dumps(["preference-said:2026-12-01T15:30:00.000Z"]), old))
        _path, _sid, doc = self.assemble([claude(SAID, T1)], env={"TZ": "KST-9"})
        self.assertEqual([(r["id"], r["created"]) for r in doc["common_rules"]], [(old, "2026-12-02")])

    def test_only_a_rule_the_input_offered_may_be_changed(self):
        other = self.seed("lesson", "표는 언제나 화면 가운데에 둔다는 교훈이다")
        path, sid, doc = self.assemble([claude(SAID)])
        self.assertEqual(doc["common_rules"], [])
        got = self.apply(path, "a", [{**self.rule(sid), "kind": "supersede", "old_id": other},
                                     {"kind": "supersede", "old_id": other, "body": "a lesson nobody asked for"},
                                     {"kind": "reinforce", "target_id": other}])
        self.assertEqual([r["reason"] for r in got["common_declined"]], ["target-not-in-input"])
        self.assertEqual([r["reason"] for r in got["rejected"]], ["global-protected", "global-protected"])
        self.assertEqual((list(self.common()), len(got["added"])), ([other], 1))


class TwoProjectsAtOnceTest(CommonRuleCase):

    def test_both_inputs_read_before_either_changes_the_rule(self):
        for n, order in enumerate((("here", "there"), ("there", "here"))):
            with self.subTest(order=order):
                (rid,) = self.tidy(f"first{n}", [claude(SAID, T0)], body=f"{RULE} ({n})")[0]["common"]
                quotes = {"here": (T1, "앞으로 날짜는 표 아래에 써 줘"), "there": (T2, SAID_LATER)}
                read = {name: self.assemble([claude(quote, when)], cwd=getattr(self, name))
                        for name, (when, quote) in quotes.items()}
                for name in order:
                    path, sid, _doc = read[name]
                    self.apply(path, f"{name}{n}", [{**self.rule(sid, f"표의 날짜는 {name} 쪽의 말대로 둔다. ({n})", quotes[name][1]),
                                                     "kind": "supersede", "old_id": rid}], cwd=getattr(self, name))
                self.assertEqual(self.common()[rid]["body"], f"표의 날짜는 there 쪽의 말대로 둔다. ({n})")   # the later words, whoever wrote last

    def test_one_name_for_two_rules_covers_neither(self):
        for name, body, quote in (("here", RULE, SAID), ("there", "제목은 언제나 한 줄로 짧게 쓴다.", "앞으로 제목은 짧게 써")):
            self.tidy(name, [claude(quote)], cwd=getattr(self, name), body=body, quote=quote, source_key="report-style")
        self.assertEqual(sorted(row["body"] for row in self.common().values()), sorted([RULE, "제목은 언제나 한 줄로 짧게 쓴다."]))

    def test_words_a_person_already_keeps_for_all_are_not_kept_twice(self):
        self.seed("preference", RULE, "--source", "date-column", "--tags", "preference-origin:direct")
        got, _doc = self.tidy("a", [claude(SAID)], body=RULE + " ")
        self.assertEqual(([s["reason"] for s in got["skipped"]], len(self.common())), (["duplicate"], 1))

    def test_two_applies_running_together_leave_one_rule(self):
        self.seed("lesson", "The store exists before the two applies start.")
        runs = []
        for name, when in (("here", T1), ("there", T2)):
            cwd = getattr(self, name)
            path, sid, _doc = self.assemble([claude(SAID, when)], cwd=cwd)
            runs.append((cwd, self.argv(path, name, [self.rule(sid)], cwd)))
        procs = [subprocess.Popen([sys.executable, str(MEM), *argv], cwd=cwd, env=self.iso.env(),
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) for cwd, argv in runs]
        for proc in procs:
            _out, err = proc.communicate(timeout=120)
            self.assertEqual(proc.returncode, 0, err)
        rows = {rid: row for rid, row in self.common().items() if row["type"] == "preference"}
        self.assertEqual([row["body"] for row in rows.values()], [RULE])


class UndoTest(CommonRuleCase):

    def test_undo_leaves_the_store_as_it_was_and_keeps_its_marker_out_of_sight(self):
        kept = self.seed("preference", "Keep titles short.", "--source", "titles", "--tags", "preference-origin:direct")
        self.seed("decision", "Reports live in one folder.", scope="project")
        before = self.records()
        path, sid, _doc = self.assemble([claude(SAID)])
        got = self.apply(path, "a", [self.rule(sid), {"kind": "add", "type": "decision", "tier": "durable",
                                                      "body": "Tables are exported as PDF."}])
        self.assertEqual((len(got["added"]), len(got["common"])), (2, 1))
        self.mem("tidy-undo", "a")
        after = self.records("status='active' AND type!='tidy-undo'")
        self.assertEqual(after, before)
        self.assertIn(kept, after)
        markers = self.records("type='tidy-undo'")
        self.assertEqual(sorted(row["scope"] for row in markers.values()), ["global", "project"])
        self.assertEqual([row["tags"] for row in markers.values() if row["scope"] == "global"],
                         ['["reach:search-only:undo"]'])
        self.assertNotIn("정리 되돌림", self.mem("inject", cwd=self.there).stdout)
        self.assertEqual(self.mem("tidy-undo", "a").returncode, 0)                 # a second undo changes nothing
        self.assertEqual(self.records("status='active' AND type!='tidy-undo'"), before)

    def test_an_apply_or_undo_that_stopped_midway_is_finished_by_the_next_undo(self):
        for name, patch in (("after the write", "tidy_apply.Journal.done = lambda *a, **k: os._exit(75)"),
                            ("before the write", "mem.write_record = lambda *a, **k: os._exit(75)")):
            with self.subTest(name):
                batch = name.replace(" ", "-")
                path, sid, _doc = self.assemble([claude(SAID)])
                argv = self.argv(path, batch, [self.rule(sid, f"{RULE} ({name})")])
                cut = self.iso.run([sys.executable, "-c", STOP, MEM, patch, *argv], cwd=self.here)
                self.assertEqual(cut.returncode, 75, cut.stderr)
                self.mem("tidy-undo", batch)
                self.assertEqual(self.common(), {})
        (rid,) = self.tidy("first", [claude(SAID, T1)])[0]["common"]
        path, sid, _doc = self.assemble([claude(SAID_LATER, T2)])
        self.apply(path, "second", [{**self.rule(sid, LATER, SAID_LATER), "kind": "supersede", "old_id": rid}])
        cut = self.iso.run([sys.executable, "-c", STOP, MEM,
                            "real = tidy_apply._restore_update\n"
                            "def stop(*a, **k):\n    real(*a, **k)\n    os._exit(75)\n"
                            "tidy_apply._restore_update = stop", "tidy-undo", "second"], cwd=self.here)
        self.assertEqual((cut.returncode, self.common()[rid]["body"]), (75, RULE), cut.stderr)
        self.mem("tidy-undo", "second")
        self.assertEqual(self.common()[rid]["body"], RULE)


class InputTest(CommonRuleCase):

    def test_the_nearest_current_rules_are_offered_within_the_records_places(self):
        near = self.seed("user-correction", "표에서 첫 열은 언제나 날짜다", "--topic", "field:docs", "--topic", "tables")
        far = [self.seed("preference", f"Reviewer note {n} lists blocking issues") for n in range(12)]
        self.seed("lesson", "표의 첫 열에는 날짜를 쓰라는 교훈")                        # not the user's rule
        self.seed("user-correction", "표의 첫 열에는 날짜를 쓰라는 이 프로젝트의 교정", scope="project")
        retired = self.seed("user-correction", "표의 첫 열에는 날짜를 쓰라는 예전 교정")
        self.mem("supersede", retired, "--by", near)
        for n in range(3):
            self.seed("decision", f"표의 첫 열에 쓰는 날짜 결정 {n}", scope="project")
        _path, _sid, doc = self.assemble([claude(f"{SAID}\nreviewer note blocking")], limit=11)
        offered = [row["id"] for row in doc["common_rules"]]
        self.assertIn(near, offered[:2])                          # each line's nearest before any line's second
        self.assertEqual((len(offered), set(offered) - set(far)), (10, {near}))
        self.assertEqual([row["topics"] for row in doc["common_rules"] if row["id"] == near], [["field:docs"]])
        self.assertEqual(len(doc["existing_records"]), 1)                              # 11 places in all
        self.assertLessEqual(set(offered), set(doc["bases"]))
        # Nothing near what the user said, nothing offered; an agent's words bring nothing in.
        _path, _sid, doc = self.assemble([claude("좋아"), {"type": "assistant", "message": {
            "role": "assistant", "content": "reviewer note blocking"}}])
        self.assertEqual(doc["sessions"], [])
        self.assertFalse(doc.get("common_rules"))


class FinishedMatterTest(CommonRuleCase):

    def test_a_finished_matter_is_marked_for_search_only_and_a_rule_never_is(self):
        path, sid, _doc = self.assemble([claude(SAID)])
        plain = {"kind": "add", "tier": "durable", "search_only": "done"}
        got = self.apply(path, "a", [
            {**plain, "type": "artifact-pointer", "body": "The table export report lies in reports/table.md."},
            {**plain, "type": "user-correction", "body": "Corrections stay in sight."},
            {**plain, "type": "unresolved-obligation", "body": "An open promise stays in sight."},
            {**plain, "type": "decision", "body": "A reason nobody defined.", "search_only": "whatever"},
            {**self.rule(sid), "search_only": "done"}])
        rows = [self.records()[rid] for rid in got["added"]]
        marked = {row["type"]: [t for t in json.loads(row["tags"]) if t.startswith("reach:")] for row in rows}
        self.assertEqual(marked, {"artifact-pointer": ["reach:search-only:done"], "user-correction": [],
                                  "unresolved-obligation": [], "decision": [], "preference": []})
        self.assertEqual([(d["field"], d["reason"]) for d in got["dropped"]],
                         [("search_only", "type"), ("search_only", "type"), ("search_only", "invalid"),
                          ("search_only", "preference")])
        done = got["added"][0]
        self.assertIn(done, self.mem("recall", "table export report").stdout)
        # Replacing a record with how it ended marks the new record only.
        open_id = self.seed("decision", "Try the table export this week.", scope="project")
        path, _sid, _doc = self.assemble([claude("끝났어")])
        got = self.apply(path, "b", [{"kind": "supersede", "old_id": open_id, "body": "The table export was tried and kept.",
                                      "search_only": "done"}])
        (pair,) = got["superseded"]
        self.assertIn("reach:search-only:done", json.loads(self.records()[pair["new"]]["tags"]))


if __name__ == "__main__":
    unittest.main()
