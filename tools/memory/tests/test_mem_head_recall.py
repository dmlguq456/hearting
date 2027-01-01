#!/usr/bin/env python3
"""``mem recall --head`` stays under one head of the memory index, the session start says when to use it, and a waiting
delivery a search finds says how to read it (memory-system D-107). Under a head, what no word matched follows what did
(D-108), and under a field the user's two latest direct words lead.

Every command runs in ``tidy_isolation`` on synthetic records only.
"""

from __future__ import annotations
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../../run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])

import contextlib
import datetime
import io
import json
from pathlib import Path
import re
import shlex
import unittest
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parents[1] / "memory"))

from test_mem_heads import HeadsCase, PLACED  # noqa: E402
from test_mem_reach import ELSEWHERE, day  # noqa: E402

LINE = re.compile(r"^  \[\w+/\w+/[^\]]+\] (?:\[pending:)?([^\]:\s]+)", re.M)
MARK = " · the user's rule for this field"


def said(days):
    """The tags of something the user said directly, ``days`` ago."""
    moment = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=days)
    return ["preference-origin:direct", "preference-said:" + moment.strftime("%Y-%m-%dT%H:%M:%S.000Z")]


class HeadRecallCase(HeadsCase):
    def fill(self, shared=PLACED):
        """Those of ``HeadsCase`` and, about one glaze, three records under heads and twelve closer ones under none."""
        super().fill(shared)
        self.under = [self.put("the page on glaze comes last", topics=["field:docs"], rtype="lesson", back=6),
                      self.put("glaze notes for a page about cups", scope="global", topics=["field:docs"], back=4),
                      self.put("glaze is tested in code", rtype="decision", topics=["field:code"], back=5)]
        self.beside = [self.put(f"glaze glaze glaze {n}", scope="global" if n % 2 else "project", rtype="lesson")
                       for n in range(12)]
        self.ok("index")

    def results(self, *args):
        return json.loads(self.ok("recall", *args, "--json").stdout)["results"]

    def found(self, *args):
        return [row["id"] for row in self.results(*args)]

    def matched(self, *args):
        """Of a search under a head, the ids the words matched."""
        return [row["id"] for row in self.results(*args) if row["word_match"]]


class UnderAHeadTest(HeadRecallCase):
    def test_a_search_finds_what_it_found_before_that_stands_under_the_head(self):
        self.fill()
        without = {words: self.found(words, "--limit", "100")
                   for words in ("a page about glaze cups", "rule poster slide kiln letter ask")}
        for asked in (" DOCS ", "field:code", "Slides", "manners", "around the desk", "Kiln", "editorial/write"):
            held = set(self.ids(asked))
            for words, found in without.items():
                with self.subTest(asked=asked, words=words):
                    self.assertEqual(self.matched(words, "--head", asked, "--limit", "100"),
                                     [rid for rid in found if rid in held])
                    self.assertCountEqual(self.found(words, "--head", asked, "--limit", "100"), held)
        self.assertEqual(self.found("glaze", "--head", "docs", "--limit", "1"), self.under[:1])  # twelve better ones are left out
        text = self.ok("recall", "glaze", "--head", "docs").stdout
        self.assertEqual(LINE.findall(text)[:2], self.under[:2])
        self.assertIn(" head=field:docs]", text.splitlines()[0])

    def test_without_words_the_newest_come_first_as_the_index_lists_them(self):
        self.fill()
        for asked in ("docs", "Kiln", "any work"):
            self.assertEqual(self.found("--head", asked), self.ids(asked))
            self.assertEqual(self.found("  ", "--head", asked), self.ids(asked))
        self.assertEqual(self.found("--head", "docs", "--limit", "2"), self.ids("docs")[:2])
        empty = self.ok("recall", "--head", "Glaze")                # on the list, and empty
        self.assertEqual(empty.stdout.splitlines()[1:], ["(no store matches)"])

    def test_an_unknown_head_is_said_on_one_line(self):
        self.fill()
        for asked in ("nothing of the kind", ""):
            listed = self.mem("topics", "--heads", asked)
            for flags in ((), ("--json",), ("--no-touch",), ("--full",)):
                with self.subTest(asked=asked, flags=flags):
                    missing = self.mem("recall", "glaze", "--head", asked, *flags)
                    self.assertEqual((missing.returncode, missing.stdout, missing.stderr),
                                     (listed.returncode, "", listed.stderr.replace("[topics]", "[recall]")))
        self.assertEqual(self.mem("recall", "glaze", "--head", "docs", "--include-superseded").returncode, 2)
        self.assertEqual(self.mem("recall").returncode, 2)

    def test_a_name_of_a_field_and_a_part_is_both(self):
        self.fill(PLACED.replace("- Machines:", "- Code: how it is kept\n- Machines:"))
        kept = self.put("glaze code is kept in one place", scope="global")
        self.file(kept, "Code", "global")
        self.ok("index")
        self.assertCountEqual(self.matched("glaze", "--head", "code"), [self.under[2], kept])
        self.assertEqual(self.matched("glaze", "--head", "field:code"), [self.under[2]])
        title = self.ok("recall", "glaze", "--head", "code").stdout.splitlines()[0]
        self.assertTrue(title.endswith(" head=Code · field:code]") or title.endswith(" head=field:code · Code]"), title)

    def test_every_other_narrowing_holds_as_well(self):
        self.fill()
        both = self.put("glaze in docs and code", topics=["field:docs", "field:code"], rtype="decision", back=7)
        open_one = self.put("glaze page still open", tier="working", rtype="thread", topics=["field:docs"])
        other = self.put("glaze docs of another project", project=ELSEWHERE, topics=["field:docs"])
        self.ok("index")
        ours, shared = self.under[:2]
        for flags, expected in (((), [shared, ours, both, open_one]), (("--topic", "field:code"), [both]),
                                (("--scope", "global"), [shared]), (("--scope", "project"), [ours, both, open_one]),
                                (("--tier", "working"), [open_one]), (("--tier", "durable"), [shared, ours, both]),
                                (("--all",), [shared, ours, both, open_one])):     # a head holds no other project's
            with self.subTest(flags=flags):
                self.assertCountEqual(self.matched("glaze", "--head", "docs", *flags), expected)
                self.assertCountEqual(self.found("glaze", "--head", "docs", *flags),      # the rest, narrowed alike
                                      self.found("--head", "docs", *flags))
        listed = self.heads("docs")["records"]
        for column, value in (("scope", "global"), ("tier", "working")):
            self.assertEqual(self.found("--head", "docs", "--" + column, value),
                             [row["id"] for row in listed if row[column] == value])
        self.assertEqual(self.found("--head", "docs", "--all"), self.ids("docs"))
        self.assertIn(other, self.found("glaze", "--all"))

    def test_a_head_that_has_records_never_answers_empty(self):
        self.set_list(PLACED, "--scope", "global")
        words = "repotting a plant"
        chosen = self.put("answer in one short line", scope="global", topics=["field:lab"], strength=9, back=30)
        ruled = [self.put(f"lab rule {n}", scope="global", topics=["field:lab"], rtype="decision", back=n) for n in range(3)]
        other = [self.put(f"lab lesson {n}", scope="global", topics=["field:lab"], rtype="lesson", strength=50 - n)
                 for n in range(21)]                                       # stronger than every rule
        self.ok("index")
        text = self.ok("recall", words, "--head", "lab").stdout.splitlines()
        self.assertEqual(text[1], "## the rest of field:lab — no search word matched these; check them for what governs "
                                  "the work")
        self.assertEqual(LINE.findall("\n".join(text)), [chosen, *ruled, *other[:16]])     # 20: rules first, strongest first
        self.assertEqual(text[-1], "(+5 more under field:lab not shown; list them: "
                                   '`mem topics --heads "field:lab" --limit 100`)')
        rows = self.results(words, "--head", "lab")
        self.assertEqual([row["word_match"] for row in rows], [False] * 20)
        self.assertEqual(self.found(words, "--head", "lab", "--limit", "2"), [chosen, ruled[0]])
        self.ok(*shlex.split(re.search(r"`mem (topics .*)`", text[-1]).group(1)))       # the command of the last line
        close = self.put("a plant is repotted in spring", scope="global", topics=["field:lab"], rtype="lesson", back=40)
        self.ok("index")
        rows = self.results(words, "--head", "lab")
        self.assertEqual([(row["id"], row["word_match"]) for row in rows[:2]], [(close, True), (chosen, False)])
        text = self.ok("recall", words, "--head", "lab").stdout.splitlines()
        self.assertTrue(text[1].startswith("  [") and close in text[1] and text[2].startswith("## the rest of"), text[:3])
        empty = self.ok("recall", words, "--head", "Machines")            # on the list, and empty
        self.assertEqual(empty.stdout.splitlines()[1:], ["(no store matches)"])
        narrowed = self.ok("recall", words, "--head", "lab", "--topic", "field:code")
        self.assertEqual(narrowed.stdout.splitlines()[1:], ["(no store matches)"])
        both = self.put("lab and code", scope="global", topics=["field:lab", "field:code"])
        self.ok("index")
        self.assertEqual(self.found(words, "--head", "lab", "--topic", "field:code"), [both])

    def test_the_last_line_of_a_large_head_names_a_listing_of_the_whole_head(self):
        self.set_list(PLACED, "--scope", "global")
        made = [self.put(f"lab note {n}", scope="global", topics=["field:lab"]) for n in range(105)]
        self.ok("index")
        text = self.ok("recall", "repotting plant", "--head", "lab").stdout.splitlines()
        self.assertEqual(text[-1], "(+85 more under field:lab not shown; list them: "
                                   '`mem topics --heads "field:lab" --limit 105`)')
        listed = self.ok(*shlex.split(re.search(r"`mem (topics .*)`", text[-1]).group(1))).stdout.splitlines()
        self.assertEqual(len(listed), 106)                                     # the heading and all 105 records
        self.assertEqual({line.split("] ", 1)[1].split(":", 1)[0] for line in listed[1:]}, set(made))

    def test_without_a_head_or_words_nothing_is_added(self):
        self.fill()
        for args in (("zeppelin",), ("glaze",), ("--head", "docs"), ("  ", "--head", "docs")):
            with self.subTest(args=args):
                self.assertNotIn("word_match", json.dumps(self.results(*args)))
                self.assertNotIn("## the rest of", self.ok("recall", *args).stdout)
        self.assertEqual(self.ok("recall", "zeppelin").stdout.splitlines()[1:], ["(no store matches)"])

    def test_nothing_from_outside_the_head_is_added_after_the_results(self):
        self.fill()
        self.classify_many({self.under[0]: ["pages"], self.beside[0]: ["pages"]})
        self.assertIn("## related", self.ok("recall", "page comes last").stdout)
        under = self.ok("recall", "page comes last", "--head", "docs").stdout
        self.assertNotIn("## related", under)
        self.assertNotIn(self.beside[0], under)
        import mem
        asked = []
        with mock.patch.object(mem, "_embedding_neighbors_inner", side_effect=lambda *args, **kw: asked.append(kw) or []):
            mem._embedding_neighbors("glaze", set(), None, within="[]")
        self.assertEqual(asked[0]["within"], "[]")

    def test_no_touch_reads_only_and_a_touching_one_marks_what_it_showed(self):
        self.fill()
        self.sql("UPDATE records SET last_accessed='2020-01-01'")
        def marked():
            return {rid for rid, in self.sql("SELECT id FROM records WHERE last_accessed<>'2020-01-01'")}
        shown = self.found("glaze", "--head", "docs", "--no-touch")
        self.assertEqual(shown[:2], self.under[:2])
        self.assertEqual((marked(), self.events("explicit-recall")), (set(), []))
        self.ok("recall", "glaze", "--head", "docs")
        self.assertEqual(marked(), set(shown))
        self.assertEqual([(event["head"], event["accessed_ids"]) for event in self.events("explicit-recall")],
                         [(["field:docs"], shown)])
        self.ok("recall", "glaze")
        self.assertNotIn("head", self.events("explicit-recall")[-1])

    def test_bodies_are_whole_with_full(self):
        self.fill()
        body = "glaze for the docs\n\nthe second paragraph says how thick it is"
        long = self.put(body, scope="global", topics=["field:docs"], headline="glaze for the docs", back=1)
        self.ok("index")
        self.assertIn(f"{long}:\n{body}", self.ok("recall", "glaze", "--head", "docs", "--full").stdout)


class SaidFirstTest(HeadRecallCase):
    def lab(self, body, *, labels=(), scope="global", **columns):
        return self.put(body, scope=scope, topics=["field:lab", *labels], **columns)

    def marked(self, *args):
        """Of a text search, the ids of the lines that say why they lead."""
        return [LINE.match(line).group(1) for line in self.ok("recall", *args).stdout.splitlines()
                if line.endswith(MARK)]

    def test_the_two_latest_direct_words_lead_a_field(self):
        self.set_list(PLACED, "--scope", "global")
        notes = [self.lab(f"report layout note {n}", rtype="lesson") for n in range(25)]
        older = self.lab("draw before writing", tags=said(10), back=1)          # stored last, said first
        latest = self.lab("figures before prose", tags=said(1), back=9)
        second = self.lab("say it in plain terms", tags=said(2), back=5)
        self.ok("index")
        words = "report layout"
        plain = [rid for rid in self.found(words, "--limit", "100") if rid in notes]
        self.assertEqual(len(plain), 25)
        for limit, first in ((1, []), (2, [latest]), (3, [latest]), (4, [latest, second]), (20, [latest, second])):
            with self.subTest(limit=limit):
                args = (words, "--head", "lab", "--limit", str(limit))
                rows = self.results(*args)
                self.assertEqual([row["id"] for row in rows], first + plain[:limit - len(first)])
                self.assertEqual([row["word_match"] for row in rows],
                                 [False] * len(first) + [True] * (limit - len(first)))
                self.assertEqual(LINE.findall(self.ok("recall", *args).stdout), [row["id"] for row in rows])
                self.assertEqual(self.marked(*args), first)
        text = self.ok("recall", "zeppelin", "--head", "lab").stdout.splitlines()   # nothing matches: still first
        self.assertEqual(LINE.findall("\n".join(text[1:3])), [latest, second])
        self.assertTrue(text[3].startswith("## the rest of field:lab"), text[:4])
        self.assertIn(older, LINE.findall("\n".join(text[4:])))
        matching = self.lab("a report layout opens with a figure", tags=said(0))  # words and origin: once, in front
        self.ok("index")
        plain = [rid for rid in self.found(words, "--limit", "100") if rid in notes]
        rows = self.results(words, "--head", "lab")
        self.assertEqual([row["id"] for row in rows], [matching, latest, *plain[:18]])
        self.assertEqual([row["word_match"] for row in rows[:2]], [True, False])
        self.assertEqual(self.marked(words, "--head", "lab"), [matching, latest])

    def test_only_what_stands_as_the_users_rule_here_leads(self):
        self.set_list(PLACED, "--scope", "global")
        shared = self.lab("write for the reader", tags=said(9))
        ours = self.lab("keep the tables short", tags=said(8), scope="project")
        coded = self.lab("name the unit of a number", tags=said(7), labels=["field:code"])
        self.lab("said in another project", tags=said(1), scope="project", project=ELSEWHERE)
        self.lab("said and replaced", tags=said(1), status="superseded")
        self.lab("said and flagged", tags=said(1), injection_flag=1)
        self.lab("said and expired", tags=said(1), expires=day(3))
        self.lab("said for another repository", tags=said(1), labels=["repo:elsewhere"])
        aside = self.lab("said and put aside", tags=[*said(1), "reach:search-only:finished"])
        self.lab("seen in the work", tags=["preference-origin:observed"])
        self.ok("index")
        for flags, expected in (((), [coded, ours]), (("--all",), [coded, ours]),
                                (("--scope", "global"), [coded, shared]), (("--scope", "project"), [ours]),
                                (("--topic", "field:code"), [coded]), (("--tier", "working"), [])):
            with self.subTest(flags=flags):
                self.assertEqual(self.marked("zeppelin", "--head", "lab", *flags), expected)
        self.assertIn(f"{aside}: said and put aside · search only: finished\n",     # in its usual place
                      self.ok("recall", "zeppelin", "--head", "lab").stdout)

    def test_other_searches_print_what_they_printed(self):
        self.fill()
        for rid in (self.docs, self.both, self.slide, self.poster, self.habit, self.letter, self.here, self.kiln):
            self.sql("UPDATE records SET tags=? WHERE id=?", (json.dumps(said(1)), rid))
        searches = [("glaze",), ("rule",), ("--head", "docs"), ("  ", "--head", "docs"),
                    *((("rule", "--head", name)) for name in
                      ("Slides", "manners", "around the desk", "Kiln", "editorial/write"))]
        def printed():
            return [self.ok("recall", *args, *form, "--no-touch").stdout
                    for args in searches for form in ((), ("--json",))]
        with_origins, leading = printed(), self.marked("rule", "--head", "docs")
        self.sql("UPDATE records SET tags='[]' WHERE instr(tags, 'preference-origin')>0")
        self.assertEqual(printed(), with_origins)
        self.assertEqual((len(leading), self.marked("rule", "--head", "docs")), (2, []))


class FunctionTest(HeadRecallCase):
    def test_the_function_refuses_what_the_command_refuses(self):
        import mem
        self.fill()
        said = io.StringIO()
        with contextlib.redirect_stdout(said), self.assertRaises(mem.HeadWithSuperseded) as refused:
            mem.recall("glaze", head="docs", include_superseded=True)
        command = self.mem("recall", "glaze", "--head", "docs", "--include-superseded")
        self.assertEqual((said.getvalue(), command.returncode, command.stdout), ("", 2, ""))
        self.assertTrue(command.stderr.rstrip().endswith(str(refused.exception)), command.stderr)

    def test_the_connection_a_head_opened_is_closed_on_every_way_out(self):
        import mem
        self.fill()
        for store_there in (True, False):
            with self.subTest(store_there=store_there):
                con = mock.MagicMock()
                with mock.patch.object(mem, "_open_under", return_value=(con, (["field:docs"], set()))), \
                        mock.patch.object(mem, "DB") as db, mock.patch("builtins.print", side_effect=BrokenPipeError):
                    db.exists.side_effect = [True, store_there]
                    with self.assertRaises(BrokenPipeError):
                        mem.recall("glaze", head="docs")
                con.close.assert_called_once_with()

    def test_without_a_store_no_head_is_read(self):
        import mem
        with mock.patch.object(mem, "DB") as db, contextlib.redirect_stdout(io.StringIO()) as said:
            db.exists.return_value = False
            self.assertEqual(mem.recall("glaze", head="nothing of the kind"), [])
        self.assertEqual(said.getvalue().splitlines()[1:], ["(store missing; run mem index or mem sync first)"])


class SessionStartTest(HeadRecallCase):
    def test_its_first_line_says_when_and_its_command_works_for_every_head_below(self):
        self.fill()
        lines = self.text().splitlines()
        at = next(n for n, line in enumerate(lines) if line.startswith("## Memory index"))
        title, below = lines[at], lines[at + 1:lines.index("", at)]
        self.assertIn("before you start work in a field or part below", title)
        self.assertLessEqual(len(title), 200)
        command = re.search(r"`(mem recall .*)`$", title).group(1)
        self.assertTrue(self.ok("candidates", "glaze").stdout.splitlines()[0].endswith(   # where a request arrives
            f"First read the rules for it: `{command}`"))
        self.assertEqual(len(below), 3)
        heads = [name.strip() for line in below for name in re.findall(
            r"(?:^|\(|, )([^()]+?) \d+(?=[,)]|$)", line.split(": ", 1)[1].replace("Any work (", "(").replace(
                " | Around the desk (", ", ("))]
        self.assertGreaterEqual(len(heads), 5, below)
        for head in heads:
            words = shlex.split(command.replace("<the work>", "glaze").replace("<field or part>", head))
            with self.subTest(head=head):
                self.ok(*words[1:])


class WaitingLineTest(HeadRecallCase):
    def test_a_waiting_delivery_says_to_read_it_first_and_its_command_prints_it(self):
        self.fill()
        body = "price list handoff\n\nchange the base price before the list"
        waiting = self.put(body, tier="working", rtype="handoff", delivery_state="pending", expires=None,
                           headline="price list handoff")
        other = self.put("the price list is open", tier="working", rtype="decision", topics=["field:docs"])
        self.ok("index")
        def lines(*flags):
            return self.ok("recall", "price list", *flags).stdout.splitlines()[1:]
        plain = f"  [working/project/decision] {other}: the price list is open"
        opening = f"  [working/project/handoff] [pending:{waiting}]"
        self.assertCountEqual(lines(), [plain, f"{opening}: price list handoff — read in full first: `mem show {waiting}`"])
        self.assertIn("change the base price", self.ok("show", waiting).stdout)
        self.assertCountEqual(lines("--full"), [f"{plain.split(': ')[0]}:", "the price list is open", f"{opening}:",
                                                *body.splitlines()])      # the whole text is already there
        found = {row["id"]: row for row in json.loads(self.ok("recall", "price list", "--json").stdout)["results"]}
        self.assertEqual((found[waiting]["delivery_state"], found[waiting]["body"]), ("pending", "price list handoff"))
        self.ok("consume", waiting)
        self.assertCountEqual(lines(), [plain, f"  [working/project/handoff] {waiting}: price list handoff"])

    def test_the_command_finds_the_delivery_where_the_search_did(self):
        self.fill()
        self.put("kiln handoff\n\nopen it slowly", tier="working", rtype="handoff", delivery_state="pending",
                 expires=None, project=ELSEWHERE)
        self.ok("index")
        text = self.ok("recall", "kiln handoff", "--all").stdout
        command = shlex.split(re.search(r"— read in full first: `(mem show .*)`$", text, re.M).group(1))
        self.assertIn("open it slowly", self.ok(*command[1:]).stdout)

    def test_a_waiting_promise_stands_under_no_head_until_it_is_taken(self):
        self.fill()
        waiting = self.put("glaze order to confirm", tier="working", rtype="thread", delivery_state="pending",
                           expires=None, topics=["field:docs"])
        self.ok("index")
        self.assertIn(f"[pending:{waiting}]: glaze order to confirm — read in full first: `mem show {waiting}`\n",
                      self.ok("recall", "confirm").stdout)
        self.assertEqual((waiting in self.found("confirm", "--head", "docs"), waiting in self.ids("docs")), (False, False))
        self.ok("consume", waiting)
        self.assertEqual((self.matched("confirm", "--head", "docs"), waiting in self.ids("docs")), ([waiting], True))


if __name__ == "__main__":
    unittest.main()
