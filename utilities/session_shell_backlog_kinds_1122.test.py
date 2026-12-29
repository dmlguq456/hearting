"""11-22 (the person: "백로그도 가능하면 좀 세분화해서 그 보기를 유지하고 앞에서는 알파벳 하나가 아니라 그래도 적절히 3~4자로 약어든 단어든 붙이는게 맞지"):
the sort of a backlog line in the document's promise, its two readers and the panel's BACKLOG part. 11-26 (scheme A; the person: "A — FIX · TASK · NOTE에
상태(Discuss 등)와 영역을 더하고, 판은 영역별로 묶어 봄"): the kinds are `FIX`, `TASK`, `NOTE`, `TBD`, the earlier `improve` read as `TASK`.

1. A job's sort is its optional indented `kind:` line (`fix`, `task`, `note`, and the earlier `improve` as `task`; case and the blanks around the value are not read).
   None, another value or two different values is unsorted (`TBD`); nothing is refused. A `kind:` line counts under a job only, and never inside a code fence.
2. `session_status.parse_backlog` and `artifact_entrance._backlog` read it by one rule (`utilities/backlog_items.py`): on the same documents (a table of cases, and many
   random ones) they give the same count of each sort and of each state.
3. The panel's BACKLOG head tells the sorts and its rows stand behind a four-cell word; every row of every picture has the panel's width.
   11-26 (panel B): the head is `BACKLOG +N · Discuss n`, its rows the ranked ones first, state first (`· Ready   TASK 11-26 title`); 12-03: then the newest.
4. (The board, the BACKLOG popup, is tested in `utilities/session_shell_backlog_board_1126.test.py`; the entrance's backlog line,
   `N total · FIX n · TASK n · NOTE n · Discuss n · updated …`, with the entrance's own suite, `utilities/artifact_entrance.test.py`.)
"""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
import json
import random
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SHELL = ROOT / "utilities/session-shell"
NODE = shutil.which("node")
sys.path[:0] = [str(ROOT / "utilities"), str(ROOT / "tools")]

MIXED = """# 시험용 백로그
갱신 2026-11-22 09:10

## 2026-11-22_this-window
- 시험용 목록을 다시 열 때 빠진 항목 복구
  kind: fix
- 시험용 사용 안내 갱신
  kind: Improve
  source: 시험용 출처
- 시험용 참고 하나
  kind: note
- 시험용 아직 못 가른 일

## 2026-11-10_other
- 시험용 문서 날짜가 사라지는 오류 재현
  kind:   FIX
  date: 2026-11-20
- 시험용 다른 사용 안내
  kind: improve
- 시험용 두 값
  kind: fix
  kind: improve
- 시험용 모르는 값
  kind: bug

## Unassigned
- 시험용 이 창 밖의 고칠 일
  kind: fix
"""

# 11-26 (panel B): the same document with what the panel's chosen rows are made of: `priority:` (the person's order), `state:`, `area:`, `date:`.
RANKED = (MIXED
          .replace("- 시험용 목록을 다시 열 때 빠진 항목 복구\n  kind: fix\n", "- 시험용 목록을 다시 열 때 빠진 항목 복구\n  kind: fix\n  state: discuss\n  area: Routing\n  date: 2026-11-20\n  priority: 2\n")
          .replace("- 시험용 사용 안내 갱신\n  kind: Improve\n", "- 시험용 사용 안내 갱신\n  kind: Improve\n  state: ready\n  area: Docs\n  date: 2025-03-04\n  priority: 1\n")
          .replace("- 시험용 참고 하나\n  kind: note\n", "- 시험용 참고 하나\n  kind: note\n  priority: 3\n"))


KINDS = ("fix", "task", "note", "tbd")


def kinds_of(counts):
    """The kinds of `session_status.backlog_counts` (which counts the states too)."""
    return {name: counts[name] for name in KINDS}


def sort_counts(text):
    """(parse_backlog's, the entrance's) counts of each sort of `text`."""
    from fleet import session_status
    import artifact_entrance
    parsed = session_status.parse_backlog(text.splitlines())
    with tempfile.TemporaryDirectory(prefix="bk") as folder:
        (Path(folder) / "backlog.md").write_text(text, encoding="utf-8")
        seen = artifact_entrance._backlog(Path(folder))
    return kinds_of(session_status.backlog_counts(parsed)), seen


class KindRuleTest(unittest.TestCase):
    CASES = [
        ("three_values", "## A\n- a\n  kind: fix\n- b\n  kind: improve\n- c\n  kind: note\n", {"fix": 1, "task": 1, "note": 1, "tbd": 0}),
        ("case_and_blanks", "## A\n- a\n  KIND: FIX\n- b\n\t kind:\timprove  \n- c\n  Kind:   Note\t\n", {"fix": 1, "task": 1, "note": 1, "tbd": 0}),
        ("none", "## A\n- a\n- b\n  date: x\n", {"fix": 0, "task": 0, "note": 0, "tbd": 2}),
        ("unknown_value", "## A\n- a\n  kind: bug\n- b\n  kind:\n- c\n  kind: fix it\n", {"fix": 0, "task": 0, "note": 0, "tbd": 3}),
        ("two_values", "## A\n- a\n  kind: fix\n  kind: note\n- b\n  kind: fix\n  kind: bug\n", {"fix": 0, "task": 0, "note": 0, "tbd": 2}),
        ("same_value_twice", "## A\n- a\n  kind: fix\n  note: x\n  kind: Fix\n", {"fix": 1, "task": 0, "note": 0, "tbd": 0}),
        ("in_fence", "## A\n```\n- a\n  kind: fix\n```\n- b\n```\n  kind: fix\n```\n", {"fix": 0, "task": 0, "note": 0, "tbd": 1}),
        ("fence_ends_the_job", "## A\n- a\n```\n```\n  kind: fix\n- b\n", {"fix": 0, "task": 0, "note": 0, "tbd": 2}),
        ("under_a_heading", "## A\n  kind: fix\n- a\n## B\n  kind: note\n", {"fix": 0, "task": 0, "note": 0, "tbd": 1}),
        ("under_other_text", "## A\n- a\ntext\n  kind: fix\n* star\n  kind: note\n- b\n  kind: improve\n", {"fix": 0, "task": 1, "note": 0, "tbd": 1}),
        ("before_the_first_heading", "- a\n  kind: fix\n## A\n- b\n", {"fix": 0, "task": 0, "note": 0, "tbd": 1}),
        ("not_indented", "## A\n- a\nkind: fix\n", {"fix": 0, "task": 0, "note": 0, "tbd": 1}),
        ("sub_bullet_is_no_kind_line", "## A\n- a\n  - kind: fix\n", {"fix": 0, "task": 0, "note": 0, "tbd": 1}),
        ("blank_lines_between", "## A\n- a\n\n  kind: note\n\n- b\n", {"fix": 0, "task": 0, "note": 1, "tbd": 1}),
        ("crlf", "## A\r\n- a\r\n  kind: fix\r\n- b\r\n  kind: improve\r\n", {"fix": 1, "task": 1, "note": 0, "tbd": 0}),
        ("key_with_a_blank_before_the_colon", "## A\n- a\n  kind : fix\n", {"fix": 0, "task": 0, "note": 0, "tbd": 1}),
        ("nothing", "", {"fix": 0, "task": 0, "note": 0, "tbd": 0}),
        # 11-26: `task` is a kind, and the earlier `improve` is read as it (the two together are one kind, not two values)
        ("task_and_improve", "## A\n- a\n  kind: task\n- b\n  kind: TASK\n  kind: improve\n- c\n  kind: improve\n  kind: fix\n", {"fix": 0, "task": 2, "note": 0, "tbd": 1}),
    ]

    def test_the_sort_is_read_the_same_by_both_readers_on_each_case(self):
        for name, text, want in self.CASES:
            mine, entrance = sort_counts(text)
            self.assertEqual(mine, want, name)
            self.assertEqual(entrance["kinds"], want, name)
            self.assertEqual(entrance["items"], sum(want.values()), name)

    FRAGMENTS = ["## A", "## B", "  ## C", "### D", "# T", "- a", "- b", "- c", "* star", "-x", "text", "", "  kind: fix", "\tKind:IMPROVE ", "  kind:", "    kind: note",
                 "  kind: bug", "  - kind: fix", "kind: fix", "  date: x", "  source: y", "```", "~~~", "````", "갱신 2026-11-22 09:10", "갱신 2026-13-45 99:99", "- - -",
                 "  kind: Note", "- ", "　", " kind: improve", "  KIND:fix", "<!--", "-->",
                 # 11-26: the state line counts the same way in both readers
                 "  kind: task", "  state: discuss", "  State: Waiting", "  state: ready", "  state: later", "  area: Routing", "  date: 2026-11-26"]

    def test_the_two_readers_agree_on_many_random_documents(self):
        rng = random.Random(1122)
        from fleet import session_status
        import artifact_entrance
        with tempfile.TemporaryDirectory(prefix="bk") as folder:
            path = Path(folder) / "backlog.md"
            for n in range(600):
                text = rng.choice(["\n", "\r\n"]).join(rng.choice(self.FRAGMENTS) for _ in range(rng.randint(0, 40)))
                path.write_text(text, encoding="utf-8")
                seen = artifact_entrance._backlog(Path(folder))
                parsed = session_status.parse_backlog(text.splitlines())
                counts = session_status.backlog_counts(parsed)
                self.assertEqual(seen["kinds"], kinds_of(counts), repr(text))
                self.assertEqual(seen["states"], {name: counts[name] for name in ("discuss", "ready", "waiting")}, repr(text))
                self.assertEqual(seen["items"], session_status.backlog_total(parsed), repr(text))
                # the detail is read too: the same sorts, and the same count
                full = session_status.parse_backlog(text.splitlines(), detail=True)
                self.assertEqual(session_status.backlog_counts(full), counts, repr(text))

    def test_both_readers_read_a_backlog_to_the_same_limit(self):
        import artifact_entrance
        from fleet import session_status
        self.assertEqual(artifact_entrance.MAX_BACKLOG_BYTES, session_status.BACKLOG_READ_LIMIT)

    def test_a_document_at_the_read_limit_counts_its_sorts_and_not_one_byte_over(self):
        import artifact_entrance
        from fleet import session_status

        def sized(n):   # ASCII pieces, so characters are bytes; the length is kept, not re-encoded (1 MiB)
            pieces, used, k = ["## A\n"], 5, 0
            while True:
                piece = "- %05d\n  kind: %s\n" % (k + 1, ("fix", "task", "note", "")[k % 4])
                if used + len(piece) > n:
                    break
                pieces.append(piece)
                used += len(piece)
                k += 1
            return "".join(pieces) + "x" * (n - used)
        limit = artifact_entrance.MAX_BACKLOG_BYTES
        for size, readable in ((limit, True), (limit + 1, False)):
            text = sized(size)
            self.assertEqual(len(text.encode()), size)
            with tempfile.TemporaryDirectory(prefix="bk") as folder:
                (Path(folder) / "backlog.md").write_text(text, encoding="utf-8")
                seen = artifact_entrance._backlog(Path(folder))
            counts = kinds_of(session_status.backlog_counts(session_status.parse_backlog(text.splitlines())))
            if readable:
                self.assertEqual(seen["kinds"], counts)
                self.assertGreater(counts["fix"], 500)
                self.assertEqual(seen["items"], sum(counts.values()))
            else:
                self.assertEqual((seen["items"], seen["kinds"]), (None, None))
                self.assertGreater(sum(counts.values()), 500)           # the panel lists what it read and says there is more

    def test_the_rule_is_written_in_the_meta_contract(self):
        meta = (ROOT / "core" / "ARTIFACT_META.md").read_text(encoding="utf-8")
        section = meta[meta.index("### `backlog.md`"):]
        for words in ("`kind:`", "`fix`", "`task`", "`note`", "`improve`", "unsorted", "`TBD`", "nothing is refused, warned or gated", "not inside a code fence",
                      "The title line carries no tag, status or owner mark", "its `kind:` line then", "register it as a question",
                      "`state:`", "`discuss`", "`ready`", "`waiting`", "`area:`", "`No area`", "`date:`"):
            self.assertIn(words, section)


@unittest.skipUnless(NODE, "needs node")
class PanelPictureTest(unittest.TestCase):
    HEAD = (ROOT / "utilities/session_shell_panel_tidy_1122.test.py").read_text(encoding="utf-8").split('HEAD = r"""')[1].split('"""')[0]

    def docs(self):
        """The backlog values the host holds, from the documents the panel reads (the backend's own code)."""
        from fleet import session_status
        out = {}
        legacy = re.sub(r"^ +kind:.*\n|^\tKind:.*\n", "", MIXED, flags=re.M)
        many = "## A\n" + "".join("- 시험용 항목 %03d\n  kind: %s\n" % (n, "fix" if n % 3 else "task") for n in range(1, 1300))
        for name, text, own in (("mixed", MIXED, "2026-11-22_this-window"), ("legacy", legacy, ""), ("notes", "## A\n- 참고 하나\n  kind: note\n- 참고 둘\n  kind: note\n", ""),
                                ("ranked", RANKED, ""), ("empty", "# T\n", ""), ("big", many, ""), ("tbd_notes", "## A\n- 참고\n  kind: note\n- 못 가른 일\n", "")):
            parsed = session_status.parse_backlog(text.splitlines(), detail=False)
            items, total = session_status.panel_backlog_items(parsed, own)
            out[name] = {"word": "BACKLOG", "has_doc": True, "items": items, "total": total, "counts": dict(session_status.backlog_counts(parsed), topics=len(session_status.backlog_topics(parsed)))}
        return out

    def node(self, body, docs):
        result = subprocess.run([NODE, "-e", self.HEAD + body, str(SHELL), json.dumps(docs, ensure_ascii=False)], capture_output=True, text=True, timeout=300)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return result.stdout

    def test_the_pictures_by_width_and_height_and_the_cells_of_every_row(self):
        # 11-26 (panel B): the head is `BACKLOG +N · Discuss n`, the rows only the ones the person ranked (`priority:`), state first:
        # `  · Ready   TASK 11-26 Fit long titles`; the kind words and colours are the table's.
        self.node(r"""
const docs=JSON.parse(process.argv[2]);
const host=(d,year=2026)=>({...d,year,items:d.items.map(i=>({mark:'',text:i.text,key:i.key,kind:i.kind,state:i.state,area:i.area,date:i.date}))});
// (12-01, the tabs: beside the native area the BACKLOG part stands in the records tab, a section under QUESTIONS, its head at the row's start.)
const at=(o)=>{const v=draw({tab:'records',...o,status:status(),routes:1,messages:2,mem:1});return {v,ls:lines(v),a:inside(v)};};
const head=a=>a.find(l=>/^\s*BACKLOG/.test(l)),rows=a=>a.filter(l=>/^  · /.test(l));
// every row of every picture has the panel's width (cells counted, Hangul two)
let pictures=0;
for(const name of Object.keys(docs))for(const width of [59,44,30])for(const height of [40,24,14]){
  const {ls}=at({width,height,backlog:host(docs[name])});pictures++;
  assert(ls.every(l=>cells(l)===width),name+' '+width+'x'+height+'\n'+ls.map(l=>cells(l)+' '+l).join('\n'));}
assert.equal(pictures,63);
// the ranked document at 44 wide, tall: the head tells what is not shown and the Discuss count; the three ranked rows stand in the person's order
// (priority 1, 2, 3), then (12-03) the unranked ones, the dated first; state first, then the kind word, the date (`YY-MM-DD` another year, `MM-DD`
// this year, `—` none; the column as wide as the widest date shown, so the titles stand in one column), the title
{const {a,ls}=at({width:44,height:40,backlog:host(docs.ranked)});
 assert(/^ ?BACKLOG \+0 *$/.test(head(a)),ls.join('\n'));
 const r=rows(a);assert.equal(r.length,5,a.join('\n'));
 assert(r[0].startsWith('  · Ready   TASK 25-03-04 시험용')&&r[1].startsWith('  · Discuss FIX  11-20    시험용')&&r[2].startsWith('  · —       NOTE —        시험용 참고'),r.join('\n'));
 assert(r[3].startsWith('  · —       FIX  11-20    시험용 문서')&&r[4].startsWith('  · —       TBD  —        시험용 아직'),r.join('\n'));}
// the year the backend names decides which date has no year: in 2025 the old one is `03-04` and this year's is `26-11-20`
{const {a}=at({width:44,height:40,backlog:host(docs.ranked,2025)});const r=rows(a);
 assert(r[0].startsWith('  · Ready   TASK 03-04    ')&&r[1].startsWith('  · Discuss FIX  26-11-20 '),r.join('\n'));}
// from 55 cells inside (59 wide) the area stands in eight cells (nine with its gap) before the title; `—` where there is none
{const {a}=at({width:59,height:40,backlog:host(docs.ranked)});const r=rows(a);
 assert(r[0].startsWith('  · Ready   TASK 25-03-04 Docs     시험용 사용')&&r[1].startsWith('  · Discuss FIX  11-20    Routing  시험용 목록')&&r[2].startsWith('  · —       NOTE —        —        시험용 참고 하나'),r.join('\n'));
 assert(!rows(at({width:44,height:40,backlog:host(docs.ranked)}).a).some(l=>l.includes('Routing')||l.includes('Docs')));}
// the state, kind and colour words (the table's: Discuss and Waiting yellow bold, Ready dim; FIX yellow, TASK green, NOTE and TBD dim)
{const {v}=at({width:59,height:40,backlog:host({...docs.ranked,items:[{kind:'fix',state:'discuss',text:'KIND_A',key:'i:a'},{kind:'task',state:'ready',text:'KIND_B',key:'i:b'},{kind:'note',state:'waiting',text:'KIND_C',key:'i:c'}]})});
 const row=txt=>v.rows.find(r=>r.map(p=>p.text).join('').includes(txt));
 const word=(txt,w)=>row(txt).find(p=>p.text.trim()===w);
 assert.equal(word('KIND_A','FIX').foreground,186);assert.equal(word('KIND_B','TASK').foreground,150);assert.equal(word('KIND_C','NOTE').dim,true);
 assert(word('KIND_A','Discuss').foreground===186&&word('KIND_A','Discuss').bold===true);
 assert(word('KIND_C','Waiting').foreground===186&&word('KIND_C','Waiting').bold===true);
 assert.equal(word('KIND_B','Ready').dim,true);}
// The entire badge fits or drops; visible preview rows never subtract from it.
for (const width of [26,28,30,44]) {
  const {a}=at({width,height:40,backlog:host(docs.ranked)});
  assert(/^ ?BACKLOG \+0 *$/.test(head(a)),head(a));
}
// a document nobody ranked (12-03): its jobs under the head, the dated first, then the undated in the document's order, five at most
{const {a}=at({width:44,height:40,backlog:host(docs.legacy)});
 assert(/^ ?BACKLOG \+0 *$/.test(head(a)),a.join('\n'));const r=rows(a);assert.equal(r.length,5,a.join('\n'));
 assert(r[0].startsWith('  · —       TBD  11-20 시험용 문서')&&r[1].includes('시험용 목록을')&&r[4].includes('시험용 아직'),r.join('\n'));}
for(const [name,first] of [['notes','참고 하나'],['tbd_notes','참고']]){const {a}=at({width:44,height:40,backlog:host(docs[name])});
 assert(/^ ?BACKLOG \+0 *$/.test(head(a)),a.join('\n'));assert.equal(rows(a).length,2);assert(rows(a)[0].includes(first),a.join('\n'));}
// an empty document and no document
{const {a}=at({width:44,height:40,backlog:host(docs.empty)});assert(/^ ?BACKLOG \+0 *$/.test(head(a)),a.join('\n'));assert.equal(rows(a).length,0);}   // (no `+N`: no ` · ` before Discuss)
{const {a,v}=at({width:44,height:40,backlog:{word:'BACKLOG',has_doc:false,items:[],total:0}});assert(/^ ?BACKLOG *$/.test(head(a)),a.join('\n'));
 // (12-01: the part is a section of the records tab: MEM's head follows it; no `SESSION` word stands anywhere)
 const at2=a.findIndex(l=>/^\s*BACKLOG/.test(l));assert(/^MEM(?: |$)/.test(a[at2+1])&&!v.rows.some(r=>r.some(p=>p.text.includes('SESSION'))),a.join('\n'));}
// Older readers did not supply a topic count: omit the badge instead of showing an item count.
{const {a}=at({width:44,height:40,backlog:backlog(3,14,false)});assert(a.some(l=>/^ ?BACKLOG *$/.test(l)),a.join('\n'));}
""", self.docs())

    def test_scene_7_an_unranked_backlog_draws_its_newest_jobs_as_ranked_ones_are_drawn(self):
        # 12-03 (the person: "애초에 백로그에 최근것 + 중요도가 모두 고려되어야할것 같은데"): ten jobs nobody ranked, from the backend's answer
        # to the panel's own drawing, stand under the BACKLOG head newest first, five in the records tab, each row to the letter the row the same
        # job had when it was ranked (`priority: 1` on every job: the order is the same, so the pictures are). A document with no topic sends no
        # `topic_rows`, so the host draws these items (`host.cjs` `backlogDoc`; through the host: `session_shell_repo_lists_1121`).
        from unittest import mock
        from fleet import session_status
        ten = "## A\n" + "".join("- Job %02d\n  kind: %s\n  state: %s\n  date: 2026-11-%02d\n" % (n, ("fix", "task", "note")[n % 3], ("discuss", "ready", "waiting")[n % 3], day)
                                 for n, day in enumerate((3, 17, 9, 25, 1, 30, 12, 21, 6, 14), 1))
        docs = {}
        with tempfile.TemporaryDirectory(prefix="bk7") as folder:
            for name, text in (("plain", ten), ("ranked", ten.replace("\n  date:", "\n  priority: 1\n  date:"))):
                (Path(folder) / "backlog.md").write_text(text, encoding="utf-8")
                with mock.patch.object(session_status, "_root", lambda cwd, now: folder):
                    sent = session_status.panel_lists(folder, {"path": "", "has_doc": False}, {})["backlog"]
                self.assertNotIn("topic_rows", sent)
                docs[name] = {"word": "BACKLOG", **{key: sent[key] for key in ("has_doc", "items", "total", "counts")}}
        self.node(r"""
const docs=JSON.parse(process.argv[2]);
const host=d=>({...d,year:2026,items:d.items.map(i=>({mark:'',text:i.text,key:i.key,kind:i.kind,state:i.state,area:i.area,date:i.date}))});
const at=(o)=>inside(draw({tab:'records',...o,status:status(),routes:1,messages:2,mem:1}));
const rows=a=>a.filter(l=>/^  · /.test(l));
for(const width of [36,44]){
  const a=at({width,height:40,backlog:host(docs.plain)}),r=rows(a),h=a.findIndex(l=>/^\s*BACKLOG/.test(l));
  assert.equal(r.length,5,a.join('\n'));assert.equal(a[h+1],r[0],a.join('\n'));
  assert.deepEqual(r.map(l=>/Job \d+/.exec(l)[0]),['Job 06','Job 04','Job 08','Job 02','Job 10'],a.join('\n'));
  assert.deepEqual(r,rows(at({width,height:40,backlog:host(docs.ranked)})));}
""", docs)

    def test_topic_badge_counts_all_topics_in_each_panel_layout(self):
        self.node(r"""
const d=JSON.parse(process.argv[2]).ranked;
d.counts.topics=2;
d.items=[{key:'t:123456789abc',text:'Find the answered question'}];
// (12-01, the tabs: beside the native area the BACKLOG part stands in the records tab.)
const full=lines(draw({width:70,height:40,tab:'records',backlog:d}));
assert(full.some(row=>/^│ +· Find the answered question +│$/.test(row)),full.join('\n'));
assert(full.find(row=>row.includes('BACKLOG')).includes('BACKLOG +2'));
assert(!full.find(row=>row.includes('BACKLOG')).includes('Discuss'));
for(const layout of [{side:true,width:70,height:40},{side:true,width:80,height:14},{side:false,width:120,height:14}]){
  const render=()=>lines(draw({...layout,tab:layout.side?'records':undefined,status:status(),backlog:d,routes:1})).find(row=>row.includes('BACKLOG'));
  assert(render().includes('BACKLOG +2'),render());
  d.more=true;
  assert(render().includes('BACKLOG +2+'),render());
  d.more=false;
}
d.counts.topics=1;
assert(lines(draw({width:70,height:40,tab:'records',backlog:d})).some(row=>row.includes('BACKLOG +1 ')));
""", self.docs())

    def test_topicless_backlog_buttons_show_zero_topics(self):
        self.node(r"""
const docs=JSON.parse(process.argv[2]);
const host=d=>({...d,items:d.items.map(i=>({mark:'',text:i.text,key:i.key,kind:i.kind}))});
const at=(o)=>{const v=draw({...o,status:status(),routes:1,messages:2,mem:1});return {v,ls:lines(v),a:inside(v)};};
// bottom layout: the first row ends in the two buttons, BACKLOG's number the FIX and TASK together
{const v=draw({side:false,width:120,height:14,status:status(),backlog:host(docs.mixed),routes:1}),a=lines(v);
 assert(/STATUS \+\d+ +BACKLOG \+0 +│$/.test(a[1])||/BACKLOG \+0/.test(a[1]),a[1]);assert(a.every(l=>cells(l)===120));}
{const v=draw({side:false,width:120,height:14,status:status(),backlog:host(docs.legacy),routes:1}),a=lines(v);assert(/BACKLOG \+0/.test(a[1]),a[1]);}
{const v=draw({side:false,width:120,height:14,status:status(),backlog:host(docs.notes),routes:1}),a=lines(v);assert(/BACKLOG \+0/.test(a[1]),a[1]);}
// beside the native area (12-01, the tabs): the REPO row ends in no button at any height; the two parts stand in the records tab, their heads
// carrying the numbers the buttons carried (11-26, fix 1 of #1863: `STATUS 5` the board's whole count, `BACKLOG +0` the topics, whatever the kinds)
{const {a}=at({width:44,height:14,backlog:host(docs.ranked)});assert(/^ REPO /.test(a[1])&&!a[1].includes('›'),a.join('\n'));}
for(const name of ['mixed','legacy','notes','empty']){
 const {a}=at({tab:'records',width:70,height:24,backlog:host(docs[name])});
 assert(/^ REPO /.test(a[1])&&!a[1].includes('›')&&a.some(l=>/^ ?STATUS 5 *$/.test(l))&&a.some(l=>/^ ?BACKLOG \+0 *$/.test(l)),a.join('\n'));}
""", self.docs())


if __name__ == "__main__":
    unittest.main(verbosity=2)
