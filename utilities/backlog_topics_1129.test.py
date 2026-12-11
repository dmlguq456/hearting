"""11-29 (the person: "백로그에 주제의 개념을 추가하자 … 그걸 기준으로 백로그를 재정리하고 백로그를 작성하고 관리하는 방식을 근본적으로 고치자"):
the backlog's topics — a `###` heading under a campaign, named for the result the person wants — and closing one job at a time.

1. One reading (`utilities/backlog_items.py`, core/ARTIFACT_META.md `backlog.md`): a job's topic is the nearest `###` line above it in its
   campaign; `####`, four spaces and a `###` before the first `##` are none; an empty `###` names no topic; a topic is its campaign and its
   folded name together (the same name under another campaign is another topic), and names are never merged for looking alike. A document
   with no `###` reads exactly as it did (same counts, same keys, same board answer, byte for byte).
2. The transitions the contract writes down, as documents: another case of a job (one indented line), a sibling job, another result (a new
   topic), one job closed (its block moves to `backlog-closed.md` under the same campaign and topic, the siblings stay), the last job closed
   (the topic leaves the open file) and a closed result recurring (the same words reopen it, its `note:` naming the history).
3. The board (`utilities/session-shell/backlog-board.cjs` over `session_status.backlog_board`): a document with a topic opens grouped by
   Topic (`o`; `k`, `a`, `d` the others), the head says `3 topics · 5 items`, a topic whose name stands under two campaigns reads
   `<name> · <campaign>`, `Tab` twice finds a topic, and an old seven-cell answer (or a bad `counts.topics`) is a board with no topic.
4. The entrance (`utilities/artifact_entrance.py`): `3 topics · 5 items` (`주제 3 · 할 일 5`), and an old document's line is unchanged.
5. The board as the product draws it (`utilities/status_popup_picture.py`): every row the frame's width, at 100 x 26 and 60 x 20.
"""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
import json
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
SHELL = ROOT / "utilities/session-shell"
NODE = shutil.which("node")
sys.path[:0] = [str(ROOT / "utilities"), str(ROOT / "tools")]

TOPICS = """# Sample backlog
갱신 2026-11-29 10:00

## 2026-11-29_sample-a
### 질문에 한 번 답하면 어디로 갔는지 안다
- Sample answered question
  date: 2026-11-28
  kind: task
  area: Questions
  state: discuss
- Sample second under the topic
  date: 2026-11-27
  kind: fix
  area: Questions
### 패널에서 백로그를 주제로 본다
- Sample board grouped by topic
  date: 2026-11-26
  kind: task
  area: Panel

## Unassigned
- Sample with no topic
  date: 2026-11-25
  kind: note
  area: Fleet
### 패널에서 백로그를 주제로 본다
- Sample unassigned under the same topic
  date: 2026-11-24
  kind: fix
  area: Panel
"""

# the same five jobs, no `###` anywhere: the old form
PLAIN = """# Sample backlog
갱신 2026-11-29 10:00

## 2026-11-29_sample-a
- Sample answered question
  date: 2026-11-28
  kind: task
  area: Questions
  state: discuss
- Sample second under the topic
  date: 2026-11-27
  kind: fix
  area: Questions
- Sample board grouped by topic
  date: 2026-11-26
  kind: task
  area: Panel

## Unassigned
- Sample with no topic
  date: 2026-11-25
  kind: note
  area: Fleet
- Sample unassigned under the same topic
  date: 2026-11-24
  kind: fix
  area: Panel
"""

EDGES = """# Edge
갱신 2026-11-29 10:00
### Before the first campaign
- Sample before any campaign
## A
- Sample above the first topic
  kind: task
### A topic
- Sample under it
  kind: fix
#### A deeper heading
- Sample under four hashes
    ### Four spaces
- Sample under four spaces
###    A   topic ###
- Sample folded to the same name
```text
### In a fence
- Sample in a fence
```
###
- Sample under an empty topic
"""

# the board's answer for GOLD, as the code before topics answered it (11-29: an old document is unchanged, byte for byte)
GOLD = """# Sample
갱신 2026-11-26 09:30
## 2026-11-26_sample-a
- Sample one
  date: 2026-11-24
  kind: fix
  area: Routing
  state: ready
## Unassigned
- Sample two
  kind: note
"""
GOLD_ANSWER = {"campaigns": ["2026-11-26_sample-a", "Unassigned"],
               "counts": {"discuss": 0, "fix": 1, "note": 1, "ready": 1, "task": 0, "tbd": 0, "waiting": 0},
               "cut": False,
               "items": [["i:93166ffff27b", "fix", "2026-11-24", "Routing", "ready", "Sample one", 0],
                         ["i:5d6c4dffab66", "note", "", "", "", "Sample two", 1]],
               "old": False, "sent": 2, "title": "Sample", "total": 2, "updated": "updated 11-26 09:30"}
GOLD_NOW = 1795946400.0     # 2026-11-29 10:00 UTC, the time the `갱신` age is told against


def parse(text, detail=True):
    from fleet import session_status
    return session_status.parse_backlog(text.splitlines(), detail=detail)


def items_of(parsed):
    return [item for group in parsed["groups"] for item in group["items"]]


class ReadingTest(unittest.TestCase):
    def test_a_job_takes_the_nearest_topic_above_it(self):
        parsed = parse(TOPICS)
        self.assertEqual([(group["name"], group["topics"]) for group in parsed["groups"]],
                         [("2026-11-29_sample-a", ["질문에 한 번 답하면 어디로 갔는지 안다", "패널에서 백로그를 주제로 본다"]),
                          ("Unassigned", ["패널에서 백로그를 주제로 본다"])])
        self.assertEqual([item["topic"] for item in items_of(parsed)],
                         ["질문에 한 번 답하면 어디로 갔는지 안다", "질문에 한 번 답하면 어디로 갔는지 안다", "패널에서 백로그를 주제로 본다",
                          None, "패널에서 백로그를 주제로 본다"])

    def test_the_topic_line_shape_and_where_it_counts(self):
        import backlog_items
        parsed = backlog_items.parse(EDGES.splitlines())
        self.assertEqual([(group["heading"], group["topics"]) for group in parsed["groups"]], [("A", ["A topic"])])
        jobs = [(job["title"], job["topic"]) for job in parsed["groups"][0]["jobs"]]
        self.assertEqual(jobs, [("Sample above the first topic", None),     # above the first `###`: No topic
                                ("Sample under it", "A topic"),
                                ("Sample under four hashes", "A topic"),    # `####` is no topic
                                ("Sample under four spaces", "A topic"),    # four spaces are no topic; the line is the job's detail
                                ("Sample folded to the same name", "A topic"),   # `###    A   topic ###` folds to the one written above
                                ("Sample under an empty topic", None)])     # an empty `###` names no topic; the fence holds none
        self.assertEqual(backlog_items.counts(parsed)["topics"], 1)
        self.assertEqual(backlog_items.counts(parsed)["no_topic"], 2)
        self.assertEqual(backlog_items.counts(parsed)["total"], 6)

    def test_a_topic_is_its_campaign_and_its_folded_name(self):
        import backlog_items
        one = backlog_items.parse(("## A\n### T\n- a\n###  T  \n- b\n").splitlines())
        self.assertEqual(one["groups"][0]["topics"], ["T"])                       # one topic, however often written
        two = backlog_items.parse(("## A\n### T\n- a\n## B\n### T\n- b\n").splitlines())
        self.assertEqual([group["topics"] for group in two["groups"]], [["T"], ["T"]])
        self.assertEqual(backlog_items.counts(two)["topics"], 2)                  # another campaign: another topic
        self.assertEqual([job["topic"] for job in two["groups"][1]["jobs"]], ["T"])

    def test_a_topic_line_closes_the_job_above_it(self):
        import backlog_items
        parsed = backlog_items.parse(("## A\n- a\n  kind: fix\n### T\n- b\n").splitlines())
        self.assertEqual([(job["title"], job["kind"], job["topic"]) for job in parsed["groups"][0]["jobs"]],
                         [("a", "fix", None), ("b", None, "T")])

    def test_backlog_size_counts_distinct_nonempty_topics(self):
        import backlog_items
        from fleet import session_status
        docs = ["## A\n### One\n- a", "## A\n### One\n- a\n- b\n## A\n### One\n- c",
                "## A\n### One\n- a\n## B\n### One\n- b", "## A\n### Empty\n## B\n- ungrouped",
                "## **A**\n### T\n- a\n## A\n### T\n- b\n### **T**\n- c"]
        for doc, expected in zip(docs, [1, 1, 2, 0, 3]):
            self.assertEqual(backlog_items.counts(backlog_items.parse(doc.splitlines()))["topics"], expected)
            board = session_status.backlog_board(session_status.parse_backlog(doc.splitlines()))
            self.assertEqual(board["counts"].get("topics", 0), expected)

    def test_counts_names_the_topics_and_the_jobs_without_one(self):
        import backlog_items
        counts = backlog_items.counts(backlog_items.parse(TOPICS.splitlines()))
        self.assertEqual((counts["topics"], counts["no_topic"], counts["total"]), (3, 1, 5))
        self.assertEqual({name: counts[name] for name in ("fix", "task", "note", "tbd")}, {"fix": 2, "task": 2, "note": 1, "tbd": 0})

    def test_an_old_document_reads_exactly_as_before(self):
        import backlog_items
        parsed = backlog_items.parse(PLAIN.splitlines())
        self.assertEqual([group["topics"] for group in parsed["groups"]], [[], []])
        self.assertEqual([job["topic"] for job in parsed["groups"][0]["jobs"]], [None, None, None])
        counts = backlog_items.counts(parsed)
        self.assertEqual((counts["topics"], counts["no_topic"], counts["total"]), (0, 5, 5))


class TransitionTest(unittest.TestCase):
    """The contract's four `Who and when` branches and its `Done`/`Recurrence`, written out as documents and read back."""

    BASE = """# Sample
갱신 2026-11-20 09:00
## A
### 결과 하나
- Job one
  date: 2026-11-19
  kind: task
- Job two
  date: 2026-11-18
  kind: fix
## B
- Job three
  kind: note
"""

    def test_another_case_of_a_job_is_one_indented_line(self):
        text = self.BASE.replace("  date: 2026-11-19\n", "  date: 2026-11-19\n  note2: [11-29] the same thing again — source the person\n")
        parsed = parse(text)
        self.assertEqual(([g["topics"] for g in parsed["groups"]], len(items_of(parsed))), ([["결과 하나"], []], 3))
        job = items_of(parsed)[0]
        self.assertIn((None, "note2: [11-29] the same thing again — source the person"), job["lines"])

    def test_a_job_finished_apart_is_a_sibling_under_the_same_topic(self):
        text = self.BASE.replace("- Job two\n", "- Job two\n- Job four\n  kind: fix\n")
        parsed = parse(text)
        self.assertEqual([g["topics"] for g in parsed["groups"]], [["결과 하나"], []])
        self.assertEqual([job["topic"] for job in items_of(parsed)], ["결과 하나", "결과 하나", "결과 하나", None])
        self.assertEqual(len(items_of(parsed)), 4)

    def test_another_result_is_a_new_topic(self):
        text = self.BASE.replace("## B", "### 결과 둘\n- Job five\n  kind: task\n## B")
        parsed = parse(text)
        self.assertEqual([len(g["topics"]) for g in parsed["groups"]], [2, 0])
        self.assertEqual(parsed["groups"][0]["topics"], ["결과 하나", "결과 둘"])

    def test_one_job_closed_keeps_its_topic_and_stands_in_the_closed_record(self):
        opened = self.BASE.replace("- Job two\n  date: 2026-11-18\n  kind: fix\n", "")
        closed = """## A
### 결과 하나
- Job two
  date: 2026-11-18
  kind: fix
  closed: 2026-11-29 PR #2000
"""
        still = parse(opened)
        self.assertEqual([job["title"] for job in items_of(still)], ["Job one", "Job three"])
        self.assertEqual(still["groups"][0]["topics"], ["결과 하나"])          # one job left: the topic stays
        history = parse(closed)
        self.assertEqual(history["groups"][0]["topics"], ["결과 하나"])
        job = items_of(history)[0]
        self.assertEqual((job["title"], job["topic"]), ("Job two", "결과 하나"))
        self.assertIn((None, "closed: 2026-11-29 PR #2000"), job["lines"])

    def test_the_last_job_closed_takes_the_topic_out_of_the_open_file(self):
        opened = self.BASE.replace("### 결과 하나\n- Job one\n  date: 2026-11-19\n  kind: task\n- Job two\n  date: 2026-11-18\n  kind: fix\n", "")
        parsed = parse(opened)
        self.assertEqual([g["topics"] for g in parsed["groups"]], [[], []])
        self.assertEqual(parsed["groups"][0]["items"], [])
        self.assertEqual(len(items_of(parsed)), 1)

    def test_a_closed_result_recurring_opens_the_same_words_and_names_the_history(self):
        # the topic left with its last job…
        opened = "## A\n## B\n- Job three\n  kind: note\n"
        self.assertEqual(parse(opened)["groups"][0]["topics"], [])
        # …and the same words open it again, the new job naming the history it continues
        back = "## A\n### 결과 하나\n- Job six\n  kind: task\n  note: 이력: backlog-closed.md \"### 결과 하나\"\n## B\n- Job three\n  kind: note\n"
        parsed = parse(back)
        self.assertEqual(parsed["groups"][0]["topics"], ["결과 하나"])
        job = items_of(parsed)[0]
        self.assertEqual((job["title"], job["topic"]), ("Job six", "결과 하나"))
        self.assertEqual(job["note"], '이력: backlog-closed.md "### 결과 하나"')
        # (the closed record reads by the same rule: the same campaign and topic above the job, its `closed:` line under it)
        closed = "## A\n### 결과 하나\n- Job six\n  kind: task\n  closed: 2026-11-29 PR #2000\n"
        history = parse(closed)
        self.assertEqual(history["groups"][0]["topics"], ["결과 하나"])
        self.assertIn((None, "closed: 2026-11-29 PR #2000"), items_of(history)[0]["lines"])


class KeysTest(unittest.TestCase):
    def test_inserting_a_topic_keeps_every_key(self):
        from fleet import session_status
        plain = session_status._backlog_rows(parse(PLAIN))
        with_topics = session_status._backlog_rows(parse(TOPICS))
        self.assertEqual([key for _campaign, _item, key in plain], [key for _campaign, _item, key in with_topics])
        self.assertEqual([item["text"] for _c, item, _k in plain], [item["text"] for _c, item, _k in with_topics])

    def test_two_topics_of_one_campaign_with_one_title_split_the_key(self):
        from fleet import session_status
        rows = session_status._backlog_rows(parse("## A\n### T1\n- Same title\n### T2\n- Same title\n"))
        first = rows[0][2]
        self.assertEqual((first, rows[1][2]), (first, first + ":2"))
        self.assertTrue(first.startswith("i:"))

    def test_the_first_seven_cells_are_the_same(self):
        from fleet import session_status
        plain = session_status.backlog_board(session_status.parse_backlog(PLAIN.splitlines()))["items"]
        with_topics = session_status.backlog_board(session_status.parse_backlog(TOPICS.splitlines()))["items"]
        self.assertEqual([row[:7] for row in with_topics], [row[:7] for row in plain])
        self.assertEqual([row[7] for row in with_topics], [0, 0, 1, -1, 2])     # (the topic's index; -1 for no topic)
        self.assertEqual(with_topics[0][:7], plain[0][:7])

    def test_an_old_documents_board_answer_is_byte_identical(self):
        from fleet import session_status
        answer = session_status.backlog_board(session_status.parse_backlog(GOLD.splitlines()), now=GOLD_NOW)
        for key in GOLD_ANSWER:
            self.assertEqual(answer[key], GOLD_ANSWER[key], key)
        self.assertEqual(sorted(answer), sorted(GOLD_ANSWER))                  # no `topics`, no other key
        self.assertEqual(json.dumps(answer, sort_keys=True, ensure_ascii=False), json.dumps(GOLD_ANSWER, sort_keys=True, ensure_ascii=False))

    def test_panel_counts_topics_and_preserves_ranked_items_and_totals(self):
        from fleet import session_status
        with tempfile.TemporaryDirectory(prefix="btl") as folder:
            root = Path(folder)
            with mock.patch.object(session_status, "_root", lambda cwd, now: str(root)):
                seen = []
                for text in (PLAIN, TOPICS):
                    (root / "backlog.md").write_text(text, encoding="utf-8")
                    lists = session_status.panel_lists(root, {"path": "", "has_doc": False}, {})
                    backlog = lists["backlog"]
                    counts = dict(backlog["counts"])
                    self.assertEqual(counts.pop("items"), backlog["total"])       # (12-02: every job, for the records tab's head)
                    if text == PLAIN:
                        self.assertEqual(counts.pop("topics"), 0)
                        self.assertNotIn("topic_rows", backlog)                 # (12-03: a document with no topic shows its jobs)
                    else:
                        self.assertEqual(counts.pop("topics"), 3)
                    seen.append(([item["key"] for item in backlog["items"]], backlog["total"], counts, backlog["more"], backlog["has_doc"]))
                self.assertEqual(seen[0], seen[1])
                self.assertEqual(seen[1][1], 5)
                self.assertEqual(seen[1][2], {"fix": 2, "task": 2, "note": 1, "tbd": 0, "discuss": 1, "ready": 0, "waiting": 0})

    def test_a_topic_is_the_answers_campaign_order_and_index(self):
        from fleet import session_status
        board = session_status.backlog_board(session_status.parse_backlog(TOPICS.splitlines()))
        self.assertEqual(board["topics"], [["질문에 한 번 답하면 어디로 갔는지 안다", 0],
                                           ["패널에서 백로그를 주제로 본다", 0], ["패널에서 백로그를 주제로 본다", 1]])
        self.assertEqual(board["campaigns"], ["2026-11-29_sample-a", "Unassigned"])
        self.assertEqual(board["counts"]["topics"], 3)

    def test_a_limited_answer_still_names_every_topic(self):
        from fleet import session_status
        board = session_status.backlog_board(session_status.parse_backlog(TOPICS.splitlines()), limit=1)
        self.assertEqual(board["sent"], 1)
        self.assertEqual(len(board["topics"]), 3)                              # every topic of the document, whatever is sent
        self.assertEqual(board["items"][0][7], 0)


BOARD_HEAD = r"""
const fs=require('node:fs'),path=require('node:path'),assert=require('node:assert/strict');
const list=require(path.join(process.argv[1],'status-list.cjs')),board=require(path.join(process.argv[1],'backlog-board.cjs'));
const read=file=>JSON.parse(fs.readFileSync(file,'utf8'));
const text=r=>r.map(p=>p.text).join('');
const screenOf=(b,st,width=96)=>list.layout(board.entries(b,st.bs,{width}),st.t,{width}).rows.map(text);
const open=(answer)=>{const b=board.fromAnswer(answer);const st={t:{sel:'',fold:new Set(),items:new Set(),more:{}},bs:board.newState(b)};board.prepare(b,st.bs,st.t);
  st.lines=screenOf(b,st);return {b,st,lines:st.lines};};
const answer=read(process.argv[2]),b=board.fromAnswer(answer);
const fresh=()=>{const t={sel:'',fold:new Set(),items:new Set(),more:{}},bs=board.newState(b);board.prepare(b,bs,t);return {t,bs};};
const screen=(st,width=96)=>screenOf(b,st,width);
const chosen=st=>screen(st).find(l=>l.startsWith('▶ '))||'';
const items=st=>screen(st).filter(l=>/^(▶ |  )  (FIX|TASK|NOTE|TBD) /.test(l)).map(l=>l.slice(4).trim());
"""


@unittest.skipUnless(NODE, "needs node")
class BoardTest(unittest.TestCase):
    def setUp(self):
        from fleet import session_status
        import session_shell
        self.status, self.shell = session_status, session_shell
        self._tmp = tempfile.TemporaryDirectory(prefix="btb")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name).resolve()
        patch = mock.patch.object(session_status, "_root", lambda cwd, now: str(self.root))
        patch.start()
        self.addCleanup(patch.stop)

    def popup(self, part, open="", indent=0):
        binding = {"harness": "claude", "sid": "00000000-0000-4000-8000-000000000001"}
        return self.shell._status_popup(binding, {"cwd": str(self.root), "routes": [], "status": {}, "part": part, "own": "", "open": open, "indent": indent},
                                        96, 256, False, "backlog")

    def answer(self, text):
        (self.root / "backlog.md").write_text(text, encoding="utf-8")
        return self.root / "answer.json", self.popup("list")

    def node(self, body, text=TOPICS, other=None):
        path, answer = self.answer(text)
        path.write_text(json.dumps(answer, ensure_ascii=False), encoding="utf-8")
        argv = [NODE, "-e", BOARD_HEAD + body, str(SHELL), str(path)]
        if other is not None:
            second = self.root / "other.json"
            second.write_text(json.dumps(self.answer(other)[1], ensure_ascii=False), encoding="utf-8")
            argv.append(str(second))
        result = subprocess.run(argv, capture_output=True, text=True, timeout=120)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return result.stdout

    def test_clicking_a_ranked_topic_reveals_its_group_after_the_board_order_changes(self):
        doc = ("## A\n### Shared\n- A job\n  priority: 3\n"
               "### Left out\n- Unranked\n"
               "## B\n### Shared\n- Old job\n  priority: 1\n- Another\n  priority: 2\n"
               "### Third\n- Last job\n  priority: 4\n")
        self.answer(doc)
        panel = self.status.panel_lists(self.root, {})["backlog"]
        self.assertEqual(panel["counts"]["topics"], 4)
        self.assertEqual([row["text"] for row in panel["topic_rows"]], ["Shared · B", "Shared · A", "Third", "Left out"])   # (12-03: an unranked topic follows)
        key = panel["topic_rows"][0]["key"]
        self.node("const t={sel:" + json.dumps(key) + ",fold:new Set(),items:new Set()},bs=board.newState(b);" + r"""
board.prepare(b,bs,t);
assert.deepEqual([...t.fold],['topic:3']);
assert.equal(t.sel,'g:topic:3');
const rows=screenOf(b,{bs,t}).join('\n');
assert(rows.includes('Shared · B') && rows.includes('Old job') && rows.includes('Another'));
""", text=doc.replace("## A\n", "## A\n### Earlier\n- New job\n"))

    def test_a_document_with_a_topic_opens_on_topic_with_both_numbers(self):
        self.node(r"""
const st=fresh(),s=screen(st);
assert.deepEqual([s[0],...s.slice(2,5)],['Sample backlog','3 topics · 5 items · FIX 2 · TASK 2 · TBD 0 · NOTE 1','group Kind Area Date [Topic] · showing 5 · Discuss 1','']);
assert.deepEqual(s.filter(l=>/^[▾▸] /.test(l.trim())).map(l=>l.trim().replace(/^▶ /,'')),
  ['▾ 질문에 한 번 답하면 어디로 갔는지 안다 2','▸ 패널에서 백로그를 주제로 본다 · 2026-11-29_sample-a 1','▸ 패널에서 백로그를 주제로 본다 · Unassigned 1','▸ No topic 1']);
assert(/Sample answered question/.test(chosen(st)));
""")

    def test_o_k_and_the_group_order_no_topic_last(self):
        self.node(r"""
const st=fresh();
board.setAxis(b,st.bs,st.t,'kind');let s=screen(st);
assert(s.includes('group [Kind] Area Date Topic · showing 5 · Discuss 1'));
assert.deepEqual(s.filter(l=>/[▾▸] (FIX|TASK|TBD|NOTE) \d/.test(l)).map(l=>l.trim().replace(/^▶ /,'')),['▾ FIX 2','▸ TASK 2','▸ NOTE 1']);
board.setAxis(b,st.bs,st.t,'topic');s=screen(st);
assert(s.includes('group Kind Area Date [Topic] · showing 5 · Discuss 1'));
// the document's order, `No topic` last, the same name under two campaigns joined
assert.deepEqual(s.filter(l=>/^[▾▸] /.test(l.trim())).map(l=>l.trim().replace(/^▶ /,'')).slice(0,4),
  ['▾ 질문에 한 번 답하면 어디로 갔는지 안다 2','▸ 패널에서 백로그를 주제로 본다 · 2026-11-29_sample-a 1','▸ 패널에서 백로그를 주제로 본다 · Unassigned 1','▸ No topic 1']);
assert.equal(board.setAxis(b,st.bs,st.t,'topic'),false);        // the same key again changes nothing
""")

    def test_a_document_without_a_topic_opens_on_kind(self):
        self.node(r"""
const st=fresh(),s=screen(st);
assert.equal(st.bs.axis,'kind');
assert(s.includes('0 topics · 5 items · FIX 2 · TASK 2 · TBD 0 · NOTE 1'));
assert(s.includes('group [Kind] Area Date Topic · showing 5 · Discuss 1'));
""", text=PLAIN)

    def test_a_bad_counts_topics_is_a_board_with_no_topic(self):
        self.node(r"""
for(const bad of [-1,'3',2.5,null]){
  const a=JSON.parse(JSON.stringify(answer));a.board.counts.topics=bad;
  const o=open(a);
  assert.equal(o.b.counts.topics,0,String(bad));
  assert.equal(o.st.bs.axis,'kind',String(bad));
  assert(o.lines.includes('0 topics · 5 items · FIX 2 · TASK 2 · TBD 0 · NOTE 1'),String(bad));
}
""")

    def test_an_open_board_keeps_its_axis_and_a_topicless_answer_goes_back_to_kind(self):
        self.node(r"""
// (1) a board already open in Kind stays in Kind when the next answer has topics
const a1=read(process.argv[3]);                 // PLAIN: no topic
const first=board.fromAnswer(a1), t={sel:'',fold:new Set(),items:new Set(),more:{}}, bs=board.newState(first);
board.prepare(first,bs,t);
assert.equal(bs.axis,'kind');
board.prepare(b,bs,t);                          // TOPICS: the open board keeps the grouping the person chose
assert.equal(bs.axis,'kind');assert(bs.ready);
// (2) a board opened on Topic whose new answer has no topic goes back to Kind
const t2={sel:'',fold:new Set(),items:new Set(),more:{}}, bs2=board.newState(b);
board.prepare(b,bs2,t2);
assert.equal(bs2.axis,'topic');
board.prepare(first,bs2,t2);
assert.equal(bs2.axis,'kind');
assert(screenOf(first,{t:t2,bs:bs2}).includes('group [Kind] Area Date Topic · showing 5 · Discuss 1'));
""", other=PLAIN)

    def test_find_a_topic_and_the_state_filter_on_the_topic_axis(self):
        self.node(r"""
const st=fresh(),type=s=>{for(const ch of Buffer.from(s,'utf8').toString('latin1'))board.type(b,st.bs,st.t,'',ch);};
board.startFind(st.bs);
assert.deepEqual(board.inputRow(b,st.bs,96).map(p=>p.text).join(''),'/ Title: ▏   Tab field · Enter find · Esc cancel');
board.type(b,st.bs,st.t,'tab');assert(/^\/ Area: /.test(board.inputRow(b,st.bs,96).map(p=>p.text).join('')));
board.type(b,st.bs,st.t,'tab');assert(/^\/ Topic: /.test(board.inputRow(b,st.bs,96).map(p=>p.text).join('')));
board.type(b,st.bs,st.t,'tab');assert(/^\/ Title: /.test(board.inputRow(b,st.bs,96).map(p=>p.text).join('')));   // three Tabs are back to the title
board.type(b,st.bs,st.t,'tab');board.type(b,st.bs,st.t,'tab');type('패널');
board.type(b,st.bs,st.t,'enter');
assert(screen(st)[3].includes('find Topic "패널"'),screen(st)[3]);
assert.equal(items(st).length,2);
// `t` on the Topic axis keeps the topic groups and Esc undoes the state, then what was found
board.cycleFilter(b,st.bs,st.t);
assert(screen(st)[3].includes('state Discuss'));
assert.deepEqual(board.back(b,st.bs,st.t),true);      // the state
board.back(b,st.bs,st.t);                             // what was found
assert.equal(st.bs.find,null);
assert(screen(st)[3].includes('group Kind Area Date [Topic] · showing 5 · Discuss 1'));
""")

    def test_tab_twice_finds_a_topic_name_folded(self):
        self.node(r"""
const st=fresh(),type=s=>{for(const ch of Buffer.from(s,'utf8').toString('latin1'))board.type(b,st.bs,st.t,'',ch);};
board.startFind(st.bs);board.type(b,st.bs,st.t,'tab');board.type(b,st.bs,st.t,'tab');type('  패널에서  ');
assert.equal(board.inputRow(b,st.bs,96).map(p=>p.text).join('').trim(),'/ Topic:   패널에서  ▏   Tab field · Enter find · Esc cancel'.trim());
board.type(b,st.bs,st.t,'enter');
assert(screen(st)[3].includes('find Topic "패널에서"'),screen(st)[3]);
assert.equal(items(st).length,2);                      // (a topic's name: its two items, in both campaigns)
""")

    def test_an_old_seven_cell_answer_is_a_board_with_no_topic(self):
        self.node(r"""
const old=JSON.parse(JSON.stringify(answer));
for(const row of old.board.items) row.length=7;
delete old.board.topics;delete old.board.counts.topics;
const o=open(old);
assert.equal(o.st.bs.axis,'kind');
assert(o.lines.includes('0 topics · 5 items · FIX 2 · TASK 2 · TBD 0 · NOTE 1'));
assert.deepEqual(o.lines.filter(l=>/^[▾▸] /.test(l.trim())).map(l=>l.trim().replace(/^▶ /,'')),['▾ FIX 2','▸ TASK 2','▸ NOTE 1']);
const partial=JSON.parse(JSON.stringify(answer));for(const row of partial.board.items) row.length=7;
const p=open(partial);                                  // rows without the eighth cell: every item is `No topic`
assert.deepEqual([...new Set(p.b.items.map(r=>r.topic))],[-1]);
""")

    def test_a_panel_key_opens_the_topic_group_it_stands_in(self):
        self.node(r"""
const st={t:{sel:'',fold:new Set(),items:new Set(),more:{}},bs:board.newState(b)};
const wanted=b.items.find(r=>r.title==='Sample board grouped by topic');st.t.sel=wanted.key;
board.prepare(b,st.bs,st.t);
assert.equal(st.t.sel,wanted.key);
assert([...st.t.fold].some(id=>id==='topic:'+wanted.topic),[...st.t.fold].join(','));
assert(screen(st).some(l=>l.includes('▾ 패널에서 백로그를 주제로 본다 · 2026-11-29_sample-a 1')));
""")

    def test_the_detail_carries_the_topic_after_the_campaign(self):
        _path, answer = self.answer(TOPICS)
        rows = {row[5]: row[0] for row in answer["board"]["items"]}
        got = self.popup("detail", open=rows["Sample answered question"], indent=4)
        self.assertEqual(["".join(part[0] for part in row) for row in got["rows"]],
                         ["    2026-11-28 · TASK · Questions · Discuss", "    campaign 2026-11-29_sample-a",
                          "    topic 질문에 한 번 답하면 어디로 갔는지 안다"])
        got = self.popup("detail", open=rows["Sample with no topic"])
        self.assertEqual(["".join(part[0] for part in row).strip() for row in got["rows"]],
                         ["2026-11-25 · NOTE · Fleet · —", "campaign Unassigned"])   # a job with no topic: no line


class EntranceTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="bte")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name) / "root"
        self.root.mkdir()
        (self.root / "campaigns").mkdir()
        (self.root / "campaigns" / "INDEX.md").write_text("# ID index\n", encoding="utf-8")
        self._lang = os.environ.get("FLEET_NOW_LANG")
        self.addCleanup(self._restore)

    def _restore(self):
        if self._lang is None:
            os.environ.pop("FLEET_NOW_LANG", None)
        else:
            os.environ["FLEET_NOW_LANG"] = self._lang

    def note(self, text, lang=None):
        import artifact_entrance as E
        (self.root / "backlog.md").write_text(text, encoding="utf-8")
        os.environ["FLEET_NOW_LANG"] = lang or "en"
        sections = E.entrance_sections(E.scan(self.root), E._translator())
        return next(section for section in sections if section["key"] == "backlog")["lines"][0]["note"]

    def test_a_document_with_a_topic_says_both_numbers(self):
        note = self.note(TOPICS)
        self.assertTrue(note.startswith("3 topics · 5 items · FIX 2 · TASK 2 · NOTE 1 · Discuss 1 · updated 2026-11-29 10:00"), note)
        self.assertEqual(self.note(TOPICS, "ko").split(" · ")[:2], ["주제 3", "할 일 5"])

    def test_ungrouped_items_do_not_count_as_topics_at_the_entrance(self):
        self.assertEqual(self.note(PLAIN), "0 topics · 5 items · FIX 2 · TASK 2 · NOTE 1 · Discuss 1 · updated 2026-11-29 10:00")
        self.assertTrue(self.note(PLAIN, "ko").startswith("주제 0 · 할 일 5 · FIX 2 · TASK 2 · NOTE 1 · Discuss 1 · 갱신 2026-11-29 10:00"))

    def test_snapshot_backlog_count_is_topics_and_item_count_is_explicit(self):
        import artifact_entrance as E
        for doc, topics, items in [(TOPICS, 3, 5), (PLAIN, 0, 5)]:
            (self.root / "backlog.md").write_text(doc, encoding="utf-8")
            snapshot = E._backlog(self.root)
            self.assertEqual((snapshot["count"], snapshot["topics"], snapshot["items"]), (topics, topics, items))

    def test_the_fallback_dictionary_carries_the_two_new_words(self):
        import artifact_entrance as E
        for key, fields in (("entrance.backlog_topics", {"topics": "3"}), ("entrance.backlog_items", {"count": "5"})):
            self.assertNotEqual(E._fallback_translator(key, **fields), key)


@unittest.skipUnless(NODE, "needs node")
class PictureTest(unittest.TestCase):
    def picture(self, text, width, height, steps, find_topic=""):
        with tempfile.TemporaryDirectory(prefix="btp") as folder:
            path = Path(folder) / "backlog.md"
            path.write_text(text, encoding="utf-8")
            result = subprocess.run([sys.executable, "-I", "-B", str(ROOT / "utilities/status_popup_picture.py"), str(path), "--kind", "backlog",
                                     "--width", str(width), "--height", str(height), "--steps", steps, "--find-topic", find_topic],
                                    capture_output=True, text=True, timeout=300)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        screens = {}
        for block in result.stdout.split("--- ")[1:]:
            name, _, body = block.partition(" ---\n")
            screens[name] = [line for line in body.splitlines() if line.startswith(("╭", "│", "╰"))]
        return screens

    @staticmethod
    def cells(line):
        return sum(2 if ord(c) > 0x2e7f else 1 for c in line)

    def test_the_topic_screens_at_100_by_26_and_60_by_20(self):
        for width, height in ((100, 26), (60, 20)):
            shown = self.picture(TOPICS, width, height, "first,kind,topic,findtopic", find_topic="패널")
            self.assertEqual(len(shown), 4)
            for name, rows in shown.items():
                self.assertTrue(rows, name)
                self.assertTrue(all(self.cells(r) == width for r in rows), (width, name, [self.cells(r) for r in rows]))
            text = {name: "\n".join(rows) for name, rows in shown.items()}
            self.assertIn("3 topics · 5 items", text["first screen (grouped by topic)"])
            self.assertIn("group Kind Area Date [Topic]", text["first screen (grouped by topic)"])
            self.assertIn("group [Kind] Area Date Topic", text["k: grouped by kind"])
            self.assertIn("group Kind Area Date [Topic]", text["o: grouped by topic"])
            self.assertIn('find Topic "패널"', text["/ Tab Tab 패널 Enter: a topic found"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
