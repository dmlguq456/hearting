#!/usr/bin/env python3
"""What a session start shows without being asked (memory-system D-97, ``reach.py``).

Every command runs in ``tidy_isolation`` on synthetic records only.
"""

from __future__ import annotations
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../../run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])

import datetime
import hashlib
import json
from pathlib import Path
import re
import shutil
import subprocess
import time
import unittest
from unittest import mock

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(ROOT / "tools" / "memory"))

from test_mem_reading import ReadingCase  # noqa: E402
import mem_base  # noqa: E402

ALWAYS = "## Always shown"
WORK = "## Working memory (this project; expires automatically)"
RULES = "## The user's latest rules"
OTHER = "## Durable memory — this project"
ELSEWHERE = "git:example.com/another/project"


def day(back=0):
    return (datetime.date.fromisoformat(mem_base.today()) - datetime.timedelta(days=back)).isoformat()


class ReachCase(ReadingCase):
    def setUp(self):
        super().setUp()
        anchor = self.seed("anchor record that only names this project", tier="working", rtype="note")
        self.project = self.pkey()
        self.sql("DELETE FROM records WHERE id=?", (anchor,))

    def put(self, body, *, tier="durable", rtype="preference", scope="project", project=None, back=0,
            topics=(), tags=(), **columns):
        """One stored record, as a write leaves it."""
        rid = f"{rtype}_{len(body)}_{hashlib.sha256((body + scope + str(project)).encode()).hexdigest()[:6]}"
        row = {"id": rid, "tier": tier, "scope": scope, "type": rtype, "body": body, "headline": body[:80],
               "cwd_origin": "global" if scope == "global" else project or self.project,
               "created": day(back), "updated": day(back), "tags": json.dumps(list(tags)), "links": "[]",
               "topics": json.dumps(list(topics)), "strength": 1, "injection_flag": 0,
               "delivery_state": "ordinary", "status": "active", "canonical_id": rid, "capsule_version": 1,
               "expires": day(-15) if tier == "working" else None, **columns}
        self.sql(f"INSERT INTO records({','.join(row)}) VALUES({','.join('?' * len(row))})", tuple(row.values()))
        for topic in topics:
            self.sql("INSERT INTO record_topics VALUES(?,?)", (rid, topic.casefold()))
        return rid

    def open_items(self, count, body="open item {} still being worked on", **kw):
        return [self.put(body.format(n), tier="working", rtype="decision", **kw) for n in range(count)]

    def text(self, *args, extra=None):
        return self.ok("inject", *args, extra=extra).stdout.rstrip("\n")

    def sections(self, text=None):
        """``{heading: record lines}`` of a summary."""
        out, at = {}, None
        for line in (self.text() if text is None else text).splitlines():
            if line.startswith("## "):
                at = line
            elif line.startswith("- ") and at:
                out.setdefault(at, []).append(line[2:])
        return out


class ChoiceTest(ReachCase):
    def test_the_users_rules_come_from_both_scopes_latest_said_first(self):
        for back in (9, 2, 5):
            self.put(f"shared rule said {back} days ago", scope="global", back=back)
            self.put(f"project correction said {back} days ago", rtype="user-correction", back=back)
        self.put("an old decision everyone saved again", rtype="decision", strength=50)
        self.open_items(8)
        rules = self.sections()[RULES]
        self.assertEqual([re.sub(r" …_\w{6}$", "", line) for line in rules],
                         ["[all projects] shared rule said 2 days ago", "[all projects] shared rule said 5 days ago",
                          "project correction said 2 days ago", "project correction said 5 days ago"])
        self.assertNotIn("an old decision", self.text())

    def test_the_day_it_was_said_counts_not_the_day_it_was_stored(self):
        said = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
        self.put("rule kept since long ago and said again now", scope="global", back=40,
                 tags=["preference-origin:direct", "preference-said:" + said])
        self.put("rule stored yesterday", scope="global", back=1)
        self.put("habit seen in the work", scope="global", back=2, tags=["preference-origin:observed"])
        rules = self.sections()[RULES]
        self.assertTrue(rules[0].startswith("[all projects] rule kept since long ago"), rules)
        self.assertTrue(rules[1].startswith("[all projects] rule stored yesterday"), rules)
        self.sql("UPDATE records SET status='superseded' WHERE body='rule stored yesterday'")
        self.assertTrue(self.sections()[RULES][1].startswith("[all projects · observed] habit"), self.text())

    def test_always_shows_the_labelled_records_and_only_once(self):
        self.put("this project's purpose", rtype="decision", topics=["purpose", "audience:main"], back=50)
        for n in range(2):
            self.put(f"shared rule for everyone {n}", scope="global", topics=["audience:all"], back=n)
        self.put("words for some other reader", rtype="decision", topics=["audience:reviewer"])
        self.open_items(9)
        shown = self.sections()
        self.assertEqual([line.split(" …_")[0] for line in shown[ALWAYS]],
                         ["this project's purpose", "shared rule for everyone 0", "shared rule for everyone 1"])
        self.assertNotIn(RULES, shown)
        self.assertNotIn("some other reader", self.text())
        self.assertNotIn("not listed", self.text())

    def test_labelled_records_past_the_limit_are_told_not_dropped_in_silence(self):
        self.put("this project's purpose", rtype="decision", topics=["audience:main"], back=50)
        for n in range(10):
            self.put(f"shared standing rule {n}", scope="global", topics=["audience:main"], back=n)
        for n in range(2):
            self.put(f"newest shared rule {n}", scope="global", rtype="user-correction")
        text = self.text()
        lines = self.sections(text)[ALWAYS]
        self.assertEqual(len(lines), 9)
        self.assertTrue(lines[0].startswith("this project's purpose"), lines)   # its own never gives way to a shared one
        self.assertIn("(+2 more always-shown records not listed)", text)
        self.assertNotIn("standing rule 8", text)

    def test_saving_the_same_text_with_the_label_keeps_it_shown(self):
        """The documented way to label a record: the same text, its topics and the label."""
        body = "what this tool is for, in the user's words"
        rid = self.seed(body, "--topic", "purpose")
        self.open_items(8)
        self.assertNotIn(ALWAYS, self.sections())
        self.ok("add", "durable", "decision", body, "--topic", "purpose", "--topic", "audience:main")
        self.assertEqual(self.sql("SELECT id, topics FROM records WHERE body=?", (body,)),
                         [(rid, '["purpose", "audience:main"]')])
        self.assertEqual(self.sections()[ALWAYS], [f"{body} …_{rid[-6:]}"])

    def test_every_line_ends_with_the_six_characters_that_find_it(self):
        rid = self.put("release notes name the changed command first", scope="global")
        line = self.sections()[RULES][0]
        self.assertTrue(line.endswith("…_" + rid[-6:]), line)
        self.ok("index", "--rebuild")
        self.assertIn(rid, self.ok("recall", rid[-6:], "--no-touch").stdout)


class WrittenRuleTimeTest(ReachCase):
    """A rule a window writes by hand keeps the time it was written, with or without an origin."""

    def write(self, body, *flags, rtype="preference", scope="project", tier="durable"):
        out = self.ok("add", tier, rtype, body, "--scope", scope, *flags).stdout
        return re.search(r"(?:→ |recurred; incremented strength: )(\S+)", out).group(1)

    def rules(self, scope):
        shared = scope == "global"
        return [re.sub(r"^\[all projects\] | …_\w{6}$", "", line) for line in self.sections().get(RULES, [])
                if line.startswith("[all projects]") == shared]

    def said(self, rid):
        (raw,), = self.sql("SELECT tags FROM records WHERE id=?", (rid,))
        return [tag for tag in json.loads(raw or "[]") if tag.startswith("preference-said:")]

    def test_the_two_rules_written_last_are_the_two_shown(self):
        p, c = "preference", "user-correction"
        written = [self.write(f"{scope} rule written as number {n}", rtype=rtype, scope=scope)
                   for scope, kinds in (("global", (p, p, c, p)), ("project", (c, c, p, p)))
                   for n, rtype in enumerate(kinds)]
        for scope in ("global", "project"):
            self.assertEqual(self.rules(scope), [f"{scope} rule written as number {n}" for n in (3, 2)])
        self.assertEqual([len(self.said(rid)) for rid in written], [1] * 8)

    def test_the_same_rule_written_again_keeps_one_new_time_and_goes_first(self):
        cases = (("preference", (), ()), ("user-correction", (), ()),
                 ("preference", ("--source", "dates"), ("--source", "dates")),
                 ("user-correction", ("--source", "names"), ("--source", "names")),
                 ("preference", ("--tags", "preference-origin:direct", "--links", "evidence:x"), ()))
        for n, (rtype, first, again) in enumerate(cases):
            body = f"the rule that is said again, number {n}"
            rid = self.write(body, *first, rtype=rtype, scope="global")
            before = self.said(rid)
            self.write(f"another rule written in between, number {n}", scope="global")
            self.assertEqual(self.write(body, *again, rtype=rtype, scope="global"), rid)
            after = self.said(rid)
            self.assertEqual((len(before), len(after)), (1, 1), body)
            self.assertGreater(after, before)
            self.assertEqual(self.rules("global")[0], body)
        stale = "preference-said:2020-01-01T00:00:00.000Z"
        rid = self.write("a caller cannot date its own rule", "--tags", stale, rtype="user-correction")
        self.assertGreater(self.said(rid), [stale])

    def test_supersede_activate_and_graduate_leave_one_time(self):
        old, new, newer = (self.write(f"rule version {name}") for name in ("one", "two", "three"))
        held = self.said(old)
        self.ok("supersede", old, "--by", new)
        self.ok("supersede", new, "--by", newer)
        self.ok("activate", old)
        self.assertEqual((self.said(old), len(self.said(new))), (held, 1))
        working = self.write("a correction first kept for a while", rtype="user-correction", tier="working")
        self.assertEqual(self.said(working), [])
        self.ok("graduate", working)
        self.assertEqual(self.said(working), [])
        self.assertEqual(self.write("a correction first kept for a while", rtype="user-correction"), working)
        self.assertEqual(len(self.said(working)), 1)

    def test_a_record_with_no_time_comes_after_the_timed_ones_of_its_day_and_keeps_its_tags(self):
        for name in ("zz-old-1", "zz-old-2"):       # ids that would win a tie of the same day
            self.put(f"an old rule with no time, {name}", scope="global", id=name, canonical_id=name)
        self.write("the rule written by hand today", scope="global")
        self.assertEqual(self.rules("global"), ["the rule written by hand today", "an old rule with no time, zz-old-2"])
        self.assertEqual(self.sql("SELECT tags FROM records WHERE id LIKE 'zz-old-%'"), [("[]",), ("[]",)])


class FenceTest(ReachCase):
    def test_nothing_of_another_project_is_shown(self):
        repo = mem_base.repo_topic(ELSEWHERE)
        leaks = [self.put("LEAK their rule", project=ELSEWHERE),
                 self.put("LEAK their correction", rtype="user-correction", project=ELSEWHERE),
                 self.put("LEAK their open work", tier="working", rtype="decision", project=ELSEWHERE),
                 self.put("LEAK their promise", tier="working", rtype="unresolved-obligation", project=ELSEWHERE),
                 self.put("LEAK their standing words", rtype="decision", project=ELSEWHERE, topics=["audience:all"]),
                 self.put("LEAK shared but only for them", scope="global", topics=[repo]),
                 self.put("LEAK shared, standing, only for them", scope="global", topics=[repo, "audience:main"])]
        mine = [self.put("shared rule", scope="global"),
                self.put("shared rule for this one", scope="global", topics=[mem_base.repo_topic(self.project)])]
        text = self.text()
        self.assertNotIn("LEAK", text)
        for rid in mine:
            self.assertIn(rid[-6:], text)
        self.assertCountEqual(self.events("session-inject")[-1]["injected_ids"], mine)
        self.assertEqual(len(leaks), 7)

    def test_disputed_flagged_expired_conflicted_and_search_only_records_stay_out(self):
        settled = self.put("settled shared rule", scope="global", back=3)
        key = "pref:" + "a" * 32
        for n in range(2):
            self.put(f"OUT disputed wording {n}", scope="global", source=key)
        self.put("OUT flagged", scope="global", injection_flag=1)
        self.put("OUT expired", scope="global", expires=day(1))
        self.put("OUT replaced", scope="global", status="superseded", superseded_by=settled)
        self.put("OUT old profile", scope="global", rtype="profile", topics=["audience:main"])
        torn = self.put("OUT conflicted", scope="global", topics=["audience:all"])
        self.sql("INSERT INTO sync_conflicts(project_key,record_id,op_id,diagnostic_id) VALUES('global',?,'op','d')",
                 (torn,))
        aside = ["reach:search-only:finished"]
        self.put("OUT put aside", scope="global", tags=aside)
        self.put("OUT put aside though labelled", scope="global", tags=aside, topics=["audience:main"])
        self.put("OUT put aside work", tier="working", rtype="decision", tags=["x", *aside])
        self.put("OUT expired work", tier="working", rtype="decision", expires=day(1))
        text = self.text()
        self.assertNotIn("OUT", text)
        self.assertIn("settled shared rule", text)
        self.assertNotIn("omitted", text)                # what is put aside is not counted as cut
        self.ok("index", "--rebuild")
        found = self.ok("recall", "aside", "--no-touch").stdout
        self.assertIn("OUT put aside", found)            # asking for it still finds it

    def test_a_near_duplicate_signal_shows_no_record_the_fence_keeps_out(self):
        """The signal carries a record's words and ids, so it reads behind the same fence."""
        def pair(mark, **kw):
            head = f"{mark} opening words that two records share well past the eighty characters the signal compares "
            return [self.put(head + end, rtype="lesson", **kw) for end in ("first", "second")]

        self.open_items(1)
        pair("OUT aside", tags=["reach:search-only:finished"])
        pair("OUT flagged", injection_flag=1)
        pair("OUT expired", expires=day(1))
        pair("OUT their repository", topics=[mem_base.repo_topic(ELSEWHERE)])
        for torn in pair("OUT conflicted"):
            self.sql("INSERT INTO sync_conflicts(project_key,record_id,op_id,diagnostic_id) VALUES(?,?,?,'d')",
                     (self.project, torn, "op-" + torn))
        mine = pair("KEPT")
        text = self.text(extra={"MEM_INJECT_CLEANUP_LINES": "9"})
        self.assertNotIn("OUT", text)
        signals = [line for line in text.splitlines() if line.startswith("- near-dup")]
        self.assertEqual(len(signals), 1, text)
        self.assertTrue(all(rid in signals[0] for rid in mine), signals)


class OpenWorkTest(ReachCase):
    LONG = "a long line " * 12

    def test_foreign_count_and_recall_with_and_without_index(self):
        self.promise("own obligation", tier="working", entities=json.dumps(["maker-session:codex:mine"]))
        ids = [self.promise(f"glacier foreign obligation {n}", tier="working",
                            entities=json.dumps(["maker-session:codex:other"])) for n in range(10)]
        self.put("omitted memo", tier="working", rtype="note", strength=10)
        for n in range(3):
            self.put(f"decision {n}", tier="working", rtype="decision")
        for indexed in (False, True):
            if indexed:
                self.ok("index", "--rebuild")
            text = self.text("--session-id", "mine")
            self.assertIn("(+10 open records from other windows not listed; mem recall finds them)", text)
            work = text.split(WORK + "\n", 1)[1].split("\n\n", 1)[0]
            self.assertTrue(work.endswith("(+10 open records from other windows not listed; mem recall finds them)"))
            self.assertEqual(len(self.sections(text)[WORK]), 4)
            self.assertNotIn("glacier foreign", text)
        found = self.ok("recall", "glacier foreign obligation", "--no-touch").stdout
        self.assertTrue(any(rid in found for rid in ids), found)

    def test_foreign_only_still_has_work_heading(self):
        for n in range(3):
            self.promise(f"other obligation {n}", tier="working",
                         entities=json.dumps(["maker-session:codex:other"]))
        text = self.text("--session-id", "mine")
        self.assertIn(WORK + "\n(+3 open records from other windows not listed; mem recall finds them)", text)
        self.assertEqual(self.sections(text).get(WORK, []), [])

    def test_foreign_count_preserves_lines_and_inactive_output_bytes(self):
        baseline = self.iso.root / "before-count"
        target = baseline / "tools" / "memory"
        target.parent.mkdir(parents=True)
        shutil.copytree(ROOT / "tools/memory", target, ignore=shutil.ignore_patterns("__pycache__", "tests"))
        utilities = baseline / "utilities"
        utilities.mkdir()
        for name in ("artifact_identity.py", "artifact_root_selection.py", "claude_project_dir.py"):
            shutil.copyfile(ROOT / "utilities" / name, utilities / name)
        commit = "9acd976c3a649ff49f52faf3521e3542444d087f"
        held = subprocess.run(["git", "-C", str(ROOT), "ls-tree", "--name-only", f"{commit}:tools/memory"],
                              capture_output=True, text=True, check=True).stdout.split()
        for name in (path.name for path in (ROOT / "tools/memory").glob("*.py")):
            if name not in held:        # a module that came later
                (target / name).unlink()
                continue
            before = subprocess.run(["git", "-C", str(ROOT), "show", f"{commit}:tools/memory/{name}"],
                                    capture_output=True, check=True)
            (target / name).write_bytes(before.stdout)
        self.promise("my obligation " + self.LONG, tier="working", entities=json.dumps(["maker-session:codex:mine"]))
        self.promise("foreign obligation " + self.LONG, tier="working", entities=json.dumps(["maker-session:codex:other"]))
        self.open_items(5, "decision {} " + self.LONG)
        extra = {"MEM_INJECT_MAX_CHARS": "1400"}
        for args in ((), ("--session-id", "opencode-plugin")):
            self.assertEqual(self.ok("inject", *args, extra=extra, mem=target / "mem.py").stdout.encode(),
                             self.ok("inject", *args, extra=extra).stdout.encode())
        before = self.ok("inject", "--session-id", "mine", extra=extra, mem=target / "mem.py").stdout
        after = self.ok("inject", "--session-id", "mine", extra=extra).stdout
        self.assertEqual(self.sections(before), self.sections(after))
        self.assertIn("(+1 open records from other windows not listed; mem recall finds them)", after)
        for limit in (400, 800, 1000):
            budget = {"MEM_INJECT_MAX_CHARS": str(limit)}
            old = self.ok("inject", "--session-id", "mine", extra=budget, mem=target / "mem.py").stdout
            new = self.ok("inject", "--session-id", "mine", extra=budget).stdout
            self.assertEqual(self.sections(old), self.sections(new), (limit, old, new))
            self.assertIn("(+1 open records from other windows not listed; mem recall finds them)", new)
        for n in range(4):
            self.put(f"pending delivery {n} " + self.LONG, tier="working", rtype="handoff",
                     delivery_state="pending", expires=None)
        for limit in (400, 600, 800, 1000):
            budget = {"MEM_INJECT_MAX_CHARS": str(limit)}
            old = self.ok("inject", "--session-id", "mine", extra=budget, mem=target / "mem.py").stdout
            new = self.ok("inject", "--session-id", "mine", extra=budget).stdout
            self.assertEqual(self.sections(old), self.sections(new), (limit, old, new))
            self.assertIn("(+1 open records from other windows not listed; mem recall finds them)", new)
        for n in range(9):
            self.put(f"x{n}", rtype="decision", topics=["audience:main"])
        for limit in (400, 500, 600):
            budget = {"MEM_INJECT_MAX_CHARS": str(limit)}
            old = self.ok("inject", "--session-id", "mine", extra=budget, mem=target / "mem.py").stdout
            new = self.ok("inject", "--session-id", "mine", extra=budget).stdout
            self.assertEqual(self.sections(old), self.sections(new), (limit, old, new))
            self.assertIn("(+1 open records from other windows not listed; mem recall finds them)", new)
        self.sql("DELETE FROM records WHERE body LIKE 'foreign obligation%'")
        self.assertEqual(self.ok("inject", "--session-id", "mine", extra=extra, mem=target / "mem.py").stdout.encode(),
                         self.ok("inject", "--session-id", "mine", extra=extra).stdout.encode())

    def test_pending_correction_is_shown_but_ordinary_correction_is_omitted(self):
        self.promise("own obligation", tier="working", entities=json.dumps(["maker-session:codex:mine"]))
        self.promise("other obligation", tier="working", entities=json.dumps(["maker-session:codex:other"]))
        pending = self.put("pending correction", tier="working", rtype="user-correction", delivery_state="pending")
        self.put("ordinary correction", tier="working", rtype="user-correction", strength=9)
        lines = self.sections(self.text("--session-id", "mine"))[WORK]
        self.assertTrue(any(pending in line and "pending correction" in line for line in lines), lines)
        self.assertFalse(any("ordinary correction" in line for line in lines), lines)

    def test_nonwork_is_removed_after_selection_without_filling_gaps(self):
        own = self.promise("my open obligation", tier="working",
                           entities=json.dumps(["maker-session:codex:mine"]))
        for n in range(10):
            self.promise(f"other obligation {n}", tier="working",
                         entities=json.dumps(["maker-session:codex:other"]))
        note = self.put("glacier unshown memo", tier="working", rtype="note", strength=10)
        self.put("completed project", tier="working", rtype="project-completion", strength=9)
        self.put("temporary correction", tier="working", rtype="user-correction", strength=8)
        for n in range(4):
            self.put(f"selected decision {n}", tier="working", rtype="decision", strength=7-n)
        self.put("older decision outside eight", tier="working", rtype="decision", strength=1)
        self.ok("index", "--rebuild")
        text = self.text("--session-id", "mine")
        sections = self.sections(text)
        lines = sections[WORK]
        self.assertEqual(len(lines), 5, text)
        self.assertIn(own[-6:], lines[0])
        self.assertNotIn("glacier unshown memo", text)
        self.assertNotIn("completed project", text)
        self.assertNotIn("temporary correction", text)
        self.assertNotIn("older decision outside eight", text)
        self.assertIn("working 14;", text)
        self.assertNotIn("glacier unshown memo", "\n".join(sections.get(OTHER, [])))
        self.assertIn(note, self.ok("candidates", "glacier", "--session-id", "mine").stdout)

    def test_pending_durable_deliveries_remain_visible(self):
        self.promise("own obligation", tier="working", entities=json.dumps(["maker-session:codex:mine"]))
        self.promise("other obligation", tier="working", entities=json.dumps(["maker-session:codex:other"]))
        for rtype in ("note", "project-completion", "user-correction"):
            self.put(f"removed {rtype}", rtype=rtype, delivery_state="pending")
        self.put("ordinary durable", rtype="decision")
        text = self.text("--session-id", "mine")
        for rtype in ("note", "project-completion", "user-correction"):
            self.assertIn(f"removed {rtype}", text)
        self.assertIn("ordinary durable", text)
        self.assertIn("working 1;", text)

    def test_removed_work_slots_do_not_expand_rule_budget(self):
        import mem
        import reach
        self.promise("own obligation", tier="working", entities=json.dumps(["maker-session:codex:mine"]))
        self.promise("other obligation", tier="working", entities=json.dumps(["maker-session:codex:other"]))
        for n in range(2):
            self.put(f"memo {n}", tier="working", rtype="note", strength=5)
        self.put("work decision", tier="working", rtype="decision")
        self.put("shared rule", scope="global")
        self.put("local rule", scope="project")
        con = self.db()
        try:
            chosen = reach.start(mem, con, self.project, lines=5, work=4, durable=4, session_id="mine")
        finally:
            con.close()
        self.assertEqual(len(chosen["work"]), 2)
        self.assertEqual(len(chosen["shared"]), 1)
        self.assertEqual(len(chosen["local"]), 0)
        self.assertEqual(chosen["left_out"]["working"], 3)

    def test_session_owns_first_and_other_obligations_are_counted(self):
        for n in range(10):
            self.promise(f"foreign obligation {n}", tier="durable", back=n % 3,
                         entities=json.dumps(["maker-session:codex:other"]))
        self.promise("my old obligation", back=40, entities=json.dumps(["maker-session:codex:mine"]))
        self.promise("unmarked promise", tier="working")
        self.put("waiting delivery", tier="working", rtype="handoff", delivery_state="pending")
        self.open_items(2)
        text = self.text("--session-id", "mine")
        lines = self.sections(text)[WORK]
        self.assertIn("my old obligation", lines[0])
        self.assertEqual(sum("foreign obligation" in line for line in lines), 0)
        self.assertFalse(any("foreign obligation" in line for line in self.sections(text).get(OTHER, [])))
        self.assertTrue(any("unmarked promise" in line for line in lines))
        self.assertTrue(any("waiting delivery" in line for line in lines))
        self.assertIn("durable 10;", text)
        other = self.sections(self.text("--session-id", "other"))[WORK]
        self.assertIn("foreign obligation", other[0])

    def test_session_without_foreign_obligations_keeps_bytes(self):
        self.promise("my old obligation", back=40, entities=json.dumps(["maker-session:codex:mine"]))
        self.put("an ordinary memo", tier="working", rtype="note", strength=10)
        self.open_items(10)
        self.assertIn("an ordinary memo", self.text())
        self.assertEqual(self.text(), self.text("--session-id", "mine"))

    def test_zero_limit_also_keeps_durable_foreign_out_of_other_lines(self):
        import mem
        import reach
        for n in range(4):
            self.promise(f"foreign durable {n}", entities=json.dumps(["maker-session:codex:other"]))
        self.promise("mine", tier="working", entities=json.dumps(["maker-session:codex:mine"]))
        self.promise("unmarked durable")
        con = self.db()
        try:
            chosen = reach.start(mem, con, self.project, lines=21, work=8, durable=4, session_id="mine")
        finally:
            con.close()
        bodies = [body for part in reach.START_PARTS for _, body in chosen[part]]
        self.assertIn("mine", bodies)
        self.assertIn("unmarked durable", bodies)
        self.assertFalse(any("foreign durable" in body for body in bodies))
        self.assertEqual(chosen["left_out"]["durable"], 4)

    def test_limit_can_be_restored_to_two(self):
        import mem
        import reach
        for n in range(4):
            self.promise(f"foreign durable {n}", entities=json.dumps(["maker-session:codex:other"]))
        self.promise("mine", tier="working", entities=json.dumps(["maker-session:codex:mine"]))
        con = self.db()
        try:
            with mock.patch.object(reach, "START_FOREIGN_OBLIGATIONS", 2):
                chosen = reach.start(mem, con, self.project, lines=21, work=8, durable=4, session_id="mine")
        finally:
            con.close()
        bodies = [body for part in reach.START_PARTS for _, body in chosen[part]]
        self.assertEqual(sum("foreign durable" in body for body in bodies), 2)
        self.assertEqual(chosen["left_out"]["durable"], 2)

    def test_without_session_bytes_match_previous_code_with_and_without_ties(self):
        baseline = self.iso.root / "baseline"
        target = baseline / "tools" / "memory"
        target.parent.mkdir(parents=True)
        shutil.copytree(ROOT / "tools/memory", target, ignore=shutil.ignore_patterns("__pycache__", "tests"))
        utilities = baseline / "utilities"
        utilities.mkdir()
        for name in ("artifact_identity.py", "artifact_root_selection.py", "claude_project_dir.py"):
            shutil.copyfile(ROOT / "utilities" / name, utilities / name)
        for name in (path.name for path in (ROOT / "tools/memory").glob("*.py")):
            old = subprocess.run(["git", "-C", str(ROOT), "show", f"d3accbe3b:tools/memory/{name}"],
                                 capture_output=True)
            if old.returncode:
                self.skipTest("the pre-change revision is not available")
            (target / name).write_bytes(old.stdout)
        for tie in (False, True):
            with self.subTest(tie=tie):
                self.sql("DELETE FROM records")
                self.put("an ordinary memo", tier="working", rtype="note", back=-1,
                         delivery_state="pending", strength=10)
                for n in range(12):
                    self.promise(f"synthetic {n}", tier="working", back=0 if tie else n,
                                 entities=json.dumps(["maker-session:codex:other"]))
                started = time.perf_counter()
                before = self.ok("inject", mem=target / "mem.py").stdout
                self.assertIn("an ordinary memo", before)
                before_seconds = time.perf_counter() - started
                started = time.perf_counter()
                after = self.ok("inject").stdout
                after_seconds = time.perf_counter() - started
                print(f"synthetic inject tie={tie}: before={before_seconds:.4f}s after={after_seconds:.4f}s")
                self.assertEqual(before.encode(), after.encode())
                started = time.perf_counter()
                self.ok("inject", "--session-id", "mine", mem=target / "mem.py")
                before_seconds = time.perf_counter() - started
                started = time.perf_counter()
                self.ok("inject", "--session-id", "mine")
                after_seconds = time.perf_counter() - started
                print(f"synthetic session inject tie={tie}: before={before_seconds:.4f}s after={after_seconds:.4f}s")

    def test_rules_never_take_a_line_from_open_work(self):
        promise = self.put("PROMISE " + self.LONG, tier="working", rtype="unresolved-obligation", back=6)
        waiting = self.put("WAITING " + self.LONG, tier="working", rtype="handoff", back=5,
                           delivery_state="pending", expires=None)
        self.open_items(12, "newer item {} " + self.LONG, strength=3)
        for n in range(10):
            self.put(f"standing {n} " + self.LONG, rtype="decision", topics=["audience:main"])
        for n in range(5):
            self.put(f"shared {n} " + self.LONG, scope="global")
            self.put(f"local {n} " + self.LONG, rtype="user-correction")
        text = self.text()
        shown = self.sections(text)
        self.assertEqual([len(shown[part]) for part in (ALWAYS, WORK, RULES)], [9, 8, 4], text)
        self.assertLessEqual(len(text), 2000)
        self.assertLessEqual(sum(line.startswith("- ") for line in text.splitlines()), 21)
        self.assertTrue(shown[WORK][0].startswith(f"[pending:{waiting}] WAITING"), shown[WORK])
        self.assertTrue(shown[WORK][1].startswith("PROMISE"), shown[WORK])
        self.assertTrue(shown[WORK][1].endswith(promise[-6:]))
        self.assertIn("working 6, durable 4;", text)     # what is left out is still counted
        self.assertIn("(+1 more always-shown records not listed)", text)

    def test_a_waiting_line_says_to_read_it_first_and_its_command_prints_the_whole_text(self):
        waiting = self.put("price list handoff\n\nchange the base price before the list", tier="working",
                           rtype="handoff", delivery_state="pending", expires=None)
        other = self.put("an open item", tier="working", rtype="decision", back=1)
        command = f"mem show {waiting}"
        self.assertEqual(self.sections()[WORK],
                         [f"[pending:{waiting}] price list handoff — read in full first: `{command}`",
                          f"an open item …_{other[-6:]}"])
        self.assertIn("change the base price before the list", self.ok(*command.split()[1:]).stdout)
        self.ok("consume", waiting)                       # a handled one is a line like any other
        self.assertIn(f"price list handoff …_{waiting[-6:]}", self.sections()[WORK])

    def test_a_long_summary_shortens_other_lines_before_the_always_shown_ones(self):
        self.put("standing " + self.LONG, rtype="decision", topics=["audience:main"])
        self.open_items(20, "item {} " + self.LONG)
        for n in range(4):
            self.put(f"rule {n} " + self.LONG, scope="global" if n % 2 else "project")
        extra = {"MEM_INJECT_MAX_CHARS": "1400"}
        shown = self.sections(self.text(extra=extra))
        self.assertEqual([len(shown[part]) for part in (ALWAYS, WORK, RULES)], [1, 8, 4])
        self.assertGreaterEqual(len(shown[ALWAYS][0]), 100)
        self.assertLess(max(len(line) for line in shown[WORK]), 80)

    def test_a_delivery_nobody_took_for_weeks_no_longer_goes_first(self):
        self.put("STALE delivery", tier="working", rtype="handoff", back=60, delivery_state="pending", expires=None)
        self.open_items(3)
        lines = self.sections()[WORK]
        self.assertEqual(len(lines), 4)
        self.assertIn("STALE", lines[-1])

    def promise(self, body, **kw):
        return self.put(body, rtype="unresolved-obligation", **kw)

    def test_a_promise_made_durable_still_waits_in_open_work(self):
        self.open_items(12, strength=3)
        for n in range(3):
            self.put(f"shared {n}", scope="global")
            self.put(f"local {n}", rtype="user-correction", strength=9)
        self.promise("KEPT promise", back=4)
        self.promise("NEWER promise", tier="working", back=2)
        shown = self.sections()
        self.assertEqual([line.split(" …_")[0] for line in shown[WORK][:2]], ["NEWER promise", "KEPT promise"])
        self.assertEqual((len(shown[WORK]), len(shown[RULES])), (8, 4))
        self.assertEqual(self.text().count("KEPT promise"), 1)
        self.assertIn("working 6, durable 1;", self.text())

    def test_old_durable_promises_take_only_the_lines_nothing_newer_needs(self):
        for n in range(9):
            self.promise(f"OLD promise {n}", back=40 + n, strength=5)
        opened = self.open_items(6)
        lines = [line.split(" …_")[0] for line in self.sections()[WORK]]
        self.assertEqual(lines, [*(f"open item {n} still being worked on" for n in sorted(range(6), key=opened.__getitem__, reverse=True)),
                                 "OLD promise 0", "OLD promise 1"])
        self.open_items(2, "one more item {}")
        self.assertNotIn("OLD", self.text())

    def test_a_received_promise_does_not_go_first(self):
        opened = self.open_items(2)
        self.promise("RECEIVED while open", tier="working", delivery_state="consumed", back=1)
        self.promise("RECEIVED and kept", delivery_state="consumed")
        self.promise("STILL waiting", tier="working", back=3)
        shown = self.sections()
        self.assertEqual([line.split(" …_")[0] for line in shown[WORK]],
                         ["STILL waiting", *(f"open item {n} still being worked on" for n in sorted(range(2), key=opened.__getitem__, reverse=True)),
                          "RECEIVED while open"])
        self.assertIn("RECEIVED and kept", shown[OTHER][0])      # an ordinary durable record by then

    def test_open_work_that_waits_for_nothing_goes_by_day_then_strength(self):
        opened = self.open_items(6)
        older = self.open_items(1, "older item {}", back=4)
        self.open_items(1, "saved twice {}", back=4, strength=2)
        self.open_items(1, "much older {}", back=9, strength=5)
        self.assertEqual(len(older), 1)
        self.assertEqual([line.split(" …_")[0] for line in self.sections()[WORK]],
                         [*(f"open item {n} still being worked on" for n in sorted(range(6), key=opened.__getitem__, reverse=True)),
                          "saved twice 0", "older item 0"])


class AnsweredChoiceTest(ReachCase):
    """An answered choice shows the answer first: on the summary line, the candidate title and the recall line."""

    LONG_ANSWER = "keep the folder per model and never touch the shared runner " * 3

    CASES = (  # key, question, answers, note
        ("short", "quokka which drink", ["barley tea"], ""),
        ("long", "quokka " + "a very long question about the layout of everything " * 5, ["two columns"], ""),
        ("lines", "quokka first line of the question\nsecond line of it", ["the second one"], ""),
        ("wide", "quokka which folder layout", [LONG_ANSWER], ""),
        ("many", "quokka which checks", ["unit", "lint"], ""),
        ("memo", "quokka which day", ["friday"], "after the\nrelease"),
    )

    def body(self, question, answers, note=""):
        sys.path.insert(0, str(ROOT / "utilities"))
        import tidy_decisions
        return tidy_decisions.decision_body(tidy_decisions.make_payload(
            question, answers, note=note, cwd="/synthetic", options=[{"label": "one", "description": "d"}]))

    def lines(self, body, key):
        """The summary line, candidate title and recall line of one stored decision."""
        self.sql("DELETE FROM records")
        self.ok("add", "working", "decision", body, "--headline", f"결정: quokka {key} → the answer")
        rid = self.sql("SELECT id FROM records")[0][0]
        summary = self.sections()[WORK][0].rsplit(" …_", 1)[0]
        prompt = f"quokka {key}"
        offered = self.ok("candidates", prompt, "--session-id", f"s-{key}").stdout
        title = next(line for line in offered.splitlines() if line.startswith("- [")).split(f"{rid}: ", 1)[1]
        self.assertLessEqual(len(offered.encode("utf-8")), mem_base.CANDIDATE_MAX_UTF8_BYTES)
        recalled = self.ok("recall", "quokka", "--no-touch").stdout
        listed = next(line for line in recalled.splitlines() if rid in line).split(f"{rid}: ", 1)[1]
        return summary, title, listed

    def test_every_place_shows_the_chosen_answer_before_the_question(self):
        for key, question, answers, note in self.CASES:
            with self.subTest(key):
                summary, title, listed = self.lines(self.body(question, answers, note), key)
                answer = " / ".join(" ".join(a.split()) for a in answers) + (" · 메모: after the release" if note else "")
                if len(answer) > 60:
                    answer = answer[:59] + "…"
                asked = ' '.join(question.split())
                head = f"[결정] 고른 답: {answer} — 질문: "
                # only the summary cuts the question at 40; the title and the list line keep their own limits
                self.assertEqual((summary, title.rstrip(), listed.rstrip()),
                                 ((head + asked[:40].rstrip())[:100], (head + asked)[:80].rstrip(),
                                  (head + asked)[:160].rstrip()))

    def test_a_decision_without_a_chosen_answer_keeps_its_lines(self):
        plain = "[결정] quokka what we settled in words\n\n출처: 대화 · 2026-12-30"
        for key, body in (("unanswered", plain), ("none", self.body("quokka nothing picked", []))):
            with self.subTest(key):
                summary, title, listed = self.lines(body, key)
                self.assertEqual(summary, body.splitlines()[0][:100])
                self.assertEqual(title, f"결정: quokka {key} → the answer")
                self.assertEqual(listed, f"결정: quokka {key} → the answer")


class SmallStoreTest(ReachCase):
    def test_a_store_without_a_single_label_still_has_a_summary(self):
        self.open_items(1)
        self.put("a plain shared rule", scope="global")
        self.assertEqual(sorted(self.sections()), sorted([WORK, RULES]))
        self.assertEqual(self.sql("SELECT count(*) FROM record_topics"), [(0,)])

    def test_a_new_project_gets_the_shared_rules_and_an_empty_store_gets_nothing(self):
        self.assertEqual(self.text(), "")
        self.put("a plain shared rule", scope="global")
        self.assertEqual(list(self.sections()), [RULES])

    def test_other_durable_records_fill_only_what_open_work_leaves(self):
        for n in range(6):
            self.put(f"fact {n}", rtype="lesson", strength=n + 1)
        self.put("a shared rule", scope="global")
        self.assertEqual([line.split(" …_")[0] for line in self.sections()[OTHER]],
                         ["[lesson] fact 5", "[lesson] fact 4", "[lesson] fact 3"])
        self.open_items(8)
        self.assertNotIn(OTHER, self.sections())
        self.assertIn("durable 6", self.text())


class SeenTest(ReachCase):
    """A line the summary showed is not offered again as a prompt candidate."""

    def setUp(self):
        super().setUp()
        self.ok("add", "durable", "user-correction", "gadget tables always name their unit")
        self.rule = self.sql("SELECT id FROM records WHERE type='user-correction'")[0][0]

    def offered(self, session):
        return self.rule in self.ok("candidates", "gadget tables", "--session-id", session).stdout

    def start(self, session, source="startup"):
        result = self.iso.run([sys.executable, str(ROOT / "tools/memory/mem.py"), "inject", "--hook"], cwd=self.proj,
                              input=json.dumps({"session_id": session, "source": source}))
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout

    def test_shown_at_the_start_and_after_a_compaction(self):
        self.assertTrue(self.offered("never-started"))
        self.assertIn(self.rule[-6:], self.start("claude-1"))
        self.assertFalse(self.offered("claude-1"))
        self.assertIn(self.rule[-6:], self.start("claude-1", "compact"))
        self.assertEqual(self.start("claude-1", "compact"), "")     # the same start delivered twice
        self.assertFalse(self.offered("claude-1"))                  # its first copy is still in the context

    def test_codex_and_opencode_starts_count_the_same(self):
        home = self.hook_env()
        for runtime in ("codex", "opencode"):
            with self.subTest(runtime=runtime):
                out = self.iso.run(["bash", str(ROOT / "adapters" / runtime / "bin" / "preflight.sh"), "memory",
                                    str(self.proj), f"{runtime}-1"], cwd=self.proj, extra=home)
                self.assertIn(self.rule[-6:], out.stdout, out.stderr)
                self.assertFalse(self.offered(f"{runtime}-1"))
        hook = (ROOT / "adapters/codex/hooks/sessionstart-lifecycle.py").read_text(encoding="utf-8")
        plugin = (ROOT / "adapters/opencode/plugins/hearting-guards.js").read_text(encoding="utf-8")
        self.assertIn('run_preflight("memory", current_cwd, sid)', hook)
        self.assertIn('collectPreflight("memory", [cwd, sid], memoryBySession.get(sid))', plugin)

    @unittest.skipUnless(shutil.which("node"), "node is not installed")
    def test_opencode_builds_the_summary_again_after_a_compaction(self):
        root, proj, mem = (json.dumps(str(path)) for path in (ROOT, self.proj, ROOT / "tools/memory/mem.py"))
        script = f"""
process.env.AGENT_HOME = {root}
const {{ spawnSync }} = await import("node:child_process")
const mod = await import({root} + "/adapters/opencode/plugins/hearting-guards.js")
const plugin = await mod.AgentHarnessGuards({{ directory: {proj}, worktree: {proj}, client: {{ session: {{
  get: async (request) => ({{ data: {{ id: request.path.id, parentID: null }} }}),
  messages: async () => ({{ data: [] }}),
}} }} }})
const summary = async (sessionID = "oc-1") => {{
  const output = {{ system: [] }}
  await plugin["experimental.chat.system.transform"]({{ sessionID }}, output)
  return output.system.join("\\n")
}}
const first = await summary()
spawnSync({json.dumps(sys.executable)}, [{mem}, "add", "durable", "user-correction", "said between the two summaries"], {{ cwd: {proj} }})
const again = await summary()
await plugin.event({{ event: {{ type: "session.compacted", properties: {{ sessionID: "oc-1" }} }} }})
const after = await summary()
const other = await summary("oc-2")
process.env.HEARTING_PYTHON = "/bin/false"
await plugin.event({{ event: {{ type: "session.compacted", properties: {{ sessionID: "oc-2" }} }} }})
console.log("RESULT" + JSON.stringify([first, again, after, other, await summary("oc-2")]))
"""
        out = self.iso.run([shutil.which("node"), "--input-type=module", "-e", script], cwd=self.proj)
        self.assertEqual(out.returncode, 0, out.stderr)
        first, again, after, other, failed = json.loads(out.stdout.split("RESULT", 1)[1])
        self.assertIn(self.rule[-6:], first)
        self.assertEqual(again, first)                              # one build, shown on every model call
        self.assertIn("said between the two summaries", after)
        self.assertFalse(self.offered("oc-1"))                      # the lines shown after it count as shown
        self.assertIn("said between the two summaries", other)
        self.assertEqual(failed, other)                             # a build that fails leaves the last summary


class CandidateTest(ReachCase):
    """What a prompt is offered: the same fence, and only lines that carry enough of the prompt."""

    PROMPT = "gadget turbine ledger harbor lantern meadow copper violet"

    def note(self, headline, **kw):
        rid = self.put(headline, rtype=kw.pop("rtype", "lesson"), **kw)
        self.sql("INSERT INTO records_capsule_fts(id,headline) VALUES(?,?)", (rid, headline))
        return rid

    def offered(self, prompt, session="", extra=None):
        out = self.ok("candidates", prompt, *(("--session-id", session) if session else ()), extra=extra).stdout
        return re.findall(r"^- \[[^\]]+\] (\S+): ", out, re.M)

    def test_a_line_that_carries_little_of_the_prompt_is_dropped_and_its_place_stays_empty(self):
        strong = self.note("gadget turbine ledger settings")
        for n in range(6):                      # one common word of eight
            self.note(f"harbor lantern note number {n} about something else" if n < 2 else f"copper entry {n}")
        weak = self.note("violet curtains")
        shown = self.offered(self.PROMPT + " " + " ".join(f"word{n}" for n in range(8)))
        self.assertIn(strong, shown)
        self.assertLessEqual(len(shown), 2)
        # The same weak word is a good match for a prompt that is about it.
        self.assertEqual(self.offered("violet curtains"), [weak])

    def test_one_shared_word_of_a_long_prompt_shows_nothing(self):
        for word in self.PROMPT.split():        # each word is carried by one record of its own
            self.note(word + " story")
        self.assertEqual(self.offered(self.PROMPT), [])
        self.assertEqual(len(self.offered("turbine")), 1)

    def long_prompt(self):
        """Twenty words, each carried by one record of its own."""
        words = (self.PROMPT + " anchor basalt cobalt dynamo ember fjord glacier hazel indigo juniper kelp lagoon").split()
        for word in words:
            self.note(word + " story")
        return " ".join(words)

    def test_a_long_prompt_keeps_its_best_match_and_drops_one_shared_word(self):
        prompt = self.long_prompt()
        self.assertEqual(self.offered(prompt), [])
        best = self.note("basalt dynamo fjord settings")
        self.sql("INSERT INTO records_fts(id,body) VALUES(?,?)", (best, "basalt dynamo fjord settings"))
        self.assertEqual(self.offered(prompt), [best])

    def test_words_the_records_use_all_the_time_do_not_keep_a_long_prompts_best_match(self):
        prompt = self.long_prompt()
        self.note("basalt dynamo fjord settings")
        for n in range(9):
            self.sql("INSERT INTO records_fts(id,body) VALUES(?,?)", (f"text_{n}", "basalt and dynamo again"))
        self.assertEqual(self.offered(prompt), [])

    def test_fillers_and_loose_numbers_are_not_what_a_prompt_is_about(self):
        self.note("지금 다시 같은 것 뒤 좀 더 12 1223")
        wanted = self.note("패널 테두리 색")
        self.assertEqual(self.offered("지금 다시 좀 더 주세요 12"), [])
        self.assertEqual(self.offered("cairn-card-int-1223 가지를 다시 봐주세요"), [])
        self.assertEqual(self.offered("지금 패널 테두리 좀 더 다시 봐주세요"), [wanted])

    def test_the_fence_is_the_one_every_place_shares(self):
        self.note("gadget one", tags=["reach:search-only:finished"])
        self.note("gadget two", project=ELSEWHERE)
        self.note("gadget three", injection_flag=1)
        self.note("gadget four", tier="working", expires=day(1))
        self.note("gadget five", scope="global", topics=["repo:git:example.com/another/project"])
        here = self.note("gadget six")
        shared = self.note("gadget seven", scope="global")
        self.assertEqual(sorted(self.offered("gadget")), sorted([here, shared]))

    def test_a_record_for_a_persons_window_is_offered_there_and_not_to_a_worker(self):
        """Candidates read the ``repo:`` label alone; whom an ``audience:`` means is a worker's condition."""
        elsewhere = "repo:git:example.com/another/project"
        mine = [self.note("gadget one", topics=["audience:main"], rtype="preference"),
                self.note("gadget two", topics=["audience:main"], rtype="preference", scope="global"),
                self.note("gadget three", topics=["unit:qa/test"], rtype="preference")]
        away = self.note("gadget four", topics=["audience:main", elsewhere], rtype="preference", scope="global")
        self.sql("UPDATE records SET strength=0 WHERE id=?", (away,))  # Keep the foreign hit below the three places.
        shown = [self.offered("gadget", "window-1") for _ in range(2)]      # two lines, then the third
        self.assertEqual(sorted(sum(shown, [])), sorted(mine))
        self.assertNotIn(away[-6:], self.text())
        handed = self.ok("bootstrap-context", "--query", "gadget", "--cwd", str(self.proj)).stdout
        for record in (*mine[:2], away):
            self.assertNotIn(record, handed)

    def test_a_text_another_session_sent_is_offered_open_work_only(self):
        events = self.iso.root / "sent-events.jsonl"
        extra = {"MEM_RECALL_EVENTS": str(events)}
        work = {"tier": "working", "expires": day(-15)}

        def replaced(by, rtype="unresolved-obligation"):
            self.put(f"what {by} took over", rtype=rtype, status="superseded", superseded_by=by, **work)

        def dropped():
            return [json.loads(line)["sent_dropped_count"] for line in events.read_text().splitlines()][-1]

        cases = {                       # headline, type, tier, replaced promise -> offered
            "a rule": (("gadget rule", "preference", {}, False), False),
            "open work": (("gadget being built", "decision", work, False), True),
            "a promise that took over another": (("gadget still owed", "unresolved-obligation", work, True), True),
            "a choice that closed a promise": (("완료: gadget goes left", "decision", work, True), True),
            "how a promise ended": (("gadget installed and seen", "project", work, True), False),
            "an ending whose promise is gone": (("[이행 2026-12-22] gadget", "note", work, False), False),
            "a noun that starts with the word": (("완료 알림은 gadget 창에 뜬다", "fact", work, False), True)}
        for name, ((headline, rtype, tier, promise), offered) in cases.items():
            with self.subTest(name):
                rid = self.note(headline, rtype=rtype, **tier)
                if promise:
                    replaced(rid)
                self.assertEqual(self.offered("gadget"), [rid])
                out = self.ok("candidates", "gadget", "--sent", "--session-id", "sent-1", extra=extra).stdout
                self.assertEqual(rid in out, offered)
                self.assertEqual(dropped(), 0 if offered else 1)
                # A line kept from a sent text was not shown: the person's next words still bring it.
                self.assertEqual(self.offered("gadget", "sent-1", extra), [] if offered else [rid])
                self.assertEqual(dropped(), 0)
                self.sql("DELETE FROM records")
                self.sql("DELETE FROM records_capsule_fts")

    def test_the_places_of_the_dropped_lines_stay_empty(self):
        for n in range(3):
            self.note(f"gadget turbine rule {n}", rtype="preference")
        later = self.note("gadget and a long story about something else entirely", rtype="decision", tier="working")
        self.assertNotIn(later, self.offered("gadget turbine"))
        self.assertEqual(self.ok("candidates", "gadget turbine", "--sent").stdout, "")

    def shown_and_left_out(self, prompt, session="", sent=False):
        """The ids a prompt is shown, and how many lines each rule of D-102 left out (its event's own columns)."""
        events = self.iso.root / "rule-events.jsonl"
        out = self.ok("candidates", prompt, "--session-id", session, *(["--sent"] if sent else ()),
                      extra={"MEM_RECALL_EVENTS": str(events)}).stdout
        event = json.loads(events.read_text().splitlines()[-1])
        counts = {why: event[f"{why}_dropped_count"] for why in ("place", "title", "bundle", "old_work")}
        return re.findall(r"^- \[[^\]]+\] (\S+): ", out, re.M), {why: n for why, n in counts.items() if n}

    def took_over(self, newest, *types):
        """``newest`` replaced a record of the first type, which had replaced one of the next, and so on."""
        for n, rtype in enumerate(types):
            newest = self.put(f"earlier {n} of {newest}", rtype=rtype, status="superseded", superseded_by=newest)

    def test_a_prompt_is_shown_two_lines_and_the_third_place_stays_empty(self):
        ids = [self.note(f"gadget {'and more ' * n}") for n in range(4)]
        self.assertEqual(self.shown_and_left_out("gadget", "places"), (ids[:2], {"place": 1}))
        # The third was not shown, so it is still new to the session; the fourth never comes in its place.
        self.assertEqual(self.shown_and_left_out("gadget", "places"), (ids[2:3], {}))
        self.assertEqual(self.shown_and_left_out("gadget", "places"), ([], {}))

    def test_a_line_whose_title_has_no_word_of_the_prompt_is_not_shown(self):
        def titled(headline, **kw):
            """Found by its alias alone, whatever its title says."""
            rid = self.put(f"about {headline} {len(headline)}", rtype="lesson", headline=headline, **kw)
            self.sql("INSERT INTO records_capsule_fts(id,headline,aliases) VALUES(?,?,?)", (rid, headline, "gadget turbine"))
            return rid

        cases = {                       # title -> shown
            "": False, "meadow at night": False, "meadow 「 」": False, "gadgets": False, "x" * 78 + " gadget": False,
            "the Gadget of the meadow": True, "meadow-gadget_12": True}
        for title, shown in cases.items():
            with self.subTest(title):
                rid = titled(title)
                self.assertEqual(self.shown_and_left_out("gadget turbine 「 」"),
                                 ([rid], {}) if shown else ([], {"title": 1}))
                self.sql("DELETE FROM records")
                self.sql("DELETE FROM records_capsule_fts")
        rid = titled("터빈의 기억은 남는다")           # a particle on either side hides no word
        self.sql("UPDATE records_capsule_fts SET aliases='터빈 기억'")
        self.assertEqual(self.shown_and_left_out("기억을 다시 찾아줘")[0], [rid])

    def test_a_record_rewritten_again_and_again_is_not_shown(self):
        cases = {                       # the types it took over, newest first -> shown
            "once": (("lesson",), True), "twice in a row": (("lesson", "lesson"), False),
            "another type between": (("lesson", "decision", "lesson"), False), "another type": (("lesson", "decision"), True)}
        for name, (types, shown) in cases.items():
            with self.subTest(name):
                rid = self.note("gadget list")
                self.took_over(rid, *types)
                self.assertEqual(self.shown_and_left_out("gadget"), ([rid], {}) if shown else ([], {"bundle": 1}))
                self.sql("DELETE FROM records")
                self.sql("DELETE FROM records_capsule_fts")

    def test_open_work_is_shown_the_day_it_was_made_and_the_next(self):
        for tier, back, shown in (("working", 0, True), ("working", 1, True), ("working", 2, False),
                                  ("durable", 2, True), ("durable", 400, True)):
            with self.subTest(tier=tier, back=back):
                rid = self.note("gadget being built", tier=tier, back=back, rtype="decision")
                # Rewritten today, it is as old as the day it was made.
                self.sql("UPDATE records SET updated=? WHERE id=?", (day(), rid))
                self.assertEqual(self.shown_and_left_out("gadget"), ([rid], {}) if shown else ([], {"old_work": 1}))
                self.sql("DELETE FROM records")
                self.sql("DELETE FROM records_capsule_fts")

    def test_a_line_left_out_keeps_its_place_empty_and_counts_as_unseen(self):
        old = self.note("gadget", tier="working", back=3, rtype="decision")
        kept = self.note("gadget and more")
        third = self.note("gadget and more and more")
        for _ in range(2):                                  # the second time the kept one is seen, and the third is new
            shown = self.shown_and_left_out("gadget", "left-out")
        self.assertEqual(shown, ([third], {"old_work": 1}))
        self.sql("UPDATE records SET created=? WHERE id=?", (day(), old))
        self.assertEqual(self.shown_and_left_out("gadget", "left-out"), ([old], {}))     # it was never shown
        self.assertEqual(self.shown_and_left_out("gadget", "left-out")[0], [])
        self.assertEqual(self.shown_and_left_out("gadget")[0], [old, kept])

    def test_a_text_another_session_sent_goes_through_the_same_rules(self):
        work = {"tier": "working", "rtype": "decision"}
        self.note("gadget rule", rtype="preference")
        fresh = self.note("gadget being built now", **work)
        old = self.note("gadget being built since last week", back=6, **work)
        self.assertEqual(self.shown_and_left_out("gadget", sent=True), ([fresh], {"old_work": 1}))
        self.took_over(fresh, "decision", "decision")
        self.assertEqual(self.shown_and_left_out("gadget", sent=True), ([], {"bundle": 1, "old_work": 1}))
        self.assertNotIn(old, self.offered("gadget"))

    def test_an_empty_result_still_leaves_its_receipt(self):
        receipts = self.iso.root / "receipts"
        self.note("gadget settings")
        extra = {"MEM_RECALL_RECEIPTS": str(receipts)}
        self.assertEqual(self.offered("nothing of the kind", "empty-1", extra), [])
        found = [json.loads(path.read_text()) for path in receipts.glob("*.json")]
        self.assertEqual([(row["source"], row["result_count"]) for row in found], [("candidate-probe", 0)])


class ParityTest(ReachCase):
    def test_opencode_missing_session_keeps_summary_and_seen_history(self):
        self.put("an ordinary memo", tier="working", rtype="note", back=-1,
                 delivery_state="pending", strength=10)
        self.put("old own obligation", tier="durable", rtype="unresolved-obligation", back=40,
                 entities=json.dumps(["maker-session:opencode:synthetic-owner"]))
        for n in range(10):
            self.put(f"foreign obligation {n}", tier="working", rtype="unresolved-obligation",
                     entities=json.dumps(["maker-session:codex:synthetic-other"]))
        home = self.hook_env()
        command = ["bash", str(ROOT / "adapters/opencode/bin/preflight.sh"), "memory", str(self.proj)]
        no_session = self.iso.run(command, cwd=self.proj, extra=home)
        fallback = self.iso.run([*command, "opencode-plugin"], cwd=self.proj, extra=home)
        self.assertEqual(no_session.returncode, 0, no_session.stderr)
        self.assertEqual(fallback.returncode, 0, fallback.stderr)
        self.assertIn("an ordinary memo", no_session.stdout)
        self.assertEqual(no_session.stdout.encode(), fallback.stdout.encode())

        rid = self.seed("gadget sentinel for remembering shown lines", "--topic", "audience:main")
        self.ok("index", "--rebuild")
        self.assertIn(rid, self.ok("candidates", "gadget sentinel", "--session-id", "another-session").stdout)
        self.ok("inject", "--session-id", "real-synthetic-session")
        self.assertNotIn(rid, self.ok("candidates", "gadget sentinel", "--session-id", "real-synthetic-session").stdout)

    def test_each_runtime_passes_its_session_to_open_work(self):
        for runtime in ("claude", "codex", "opencode"):
            self.put(f"owned by {runtime}", tier="working", rtype="unresolved-obligation",
                     entities=json.dumps([f"maker-session:{runtime}:{runtime}-synthetic"]))
        for n in range(9):
            self.put(f"other obligation {n}", tier="working", rtype="unresolved-obligation",
                     entities=json.dumps(["maker-session:codex:outside"]))
        home = self.hook_env()
        claude = self.iso.run([sys.executable, str(ROOT / "tools/memory/mem.py"), "inject", "--hook"],
                              cwd=self.proj, input=json.dumps({"session_id": "claude-synthetic", "source": "startup"}))
        self.assertEqual(claude.returncode, 0, claude.stderr)
        block = json.loads(claude.stdout)["hookSpecificOutput"]["additionalContext"]
        self.assertIn("owned by claude", self.sections(block)[WORK][0])
        for runtime in ("codex", "opencode"):
            out = self.iso.run(["bash", str(ROOT / "adapters" / runtime / "bin" / "preflight.sh"), "memory",
                                str(self.proj), f"{runtime}-synthetic"], cwd=self.proj, extra=home)
            self.assertEqual(out.returncode, 0, out.stderr)
            self.assertIn(f"owned by {runtime}", self.sections(out.stdout)[WORK][0])

    def test_three_runtimes_show_the_same_lines(self):
        self.put("standing words", rtype="decision", topics=["audience:main"])
        self.put("shared rule", scope="global")
        self.put("local rule", rtype="user-correction")
        self.open_items(9)
        home = self.hook_env()
        claude = self.iso.run([sys.executable, str(ROOT / "tools/memory/mem.py"), "inject", "--hook"], cwd=self.proj,
                              input=json.dumps({"session_id": "c-1", "source": "startup"}))
        expected = json.loads(claude.stdout)["hookSpecificOutput"]["additionalContext"]
        self.assertEqual({part: len(lines) for part, lines in self.sections(expected).items()
                          if part in (ALWAYS, WORK, RULES)}, {ALWAYS: 1, WORK: 8, RULES: 2})
        for runtime in ("codex", "opencode"):
            out = self.iso.run(["bash", str(ROOT / "adapters" / runtime / "bin" / "preflight.sh"), "memory",
                                str(self.proj), f"{runtime}-1"], cwd=self.proj, extra=home)
            self.assertEqual(out.stdout.rstrip("\n"), expected, runtime)

    def test_an_older_release_reads_a_store_with_the_new_marks(self):
        self.put("standing words", rtype="decision", topics=["audience:main"])
        self.put("put aside", tags=["reach:search-only:finished"])
        old = self.old("inject")
        self.assertEqual(old.returncode, 0, old.stderr)
        self.assertIn("standing words", old.stdout)
        self.assertIn("put aside", old.stdout)           # it does not know the mark and shows the record as before


if __name__ == "__main__":
    unittest.main()
