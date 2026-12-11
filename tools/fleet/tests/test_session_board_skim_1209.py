"""The memo board as a board to skim (12-09, sian SIAN-PANEL-BOARD-SKIM-1209, part 1: the drawing).

The person: "아 보드가 여전히 가독성이 상당히 나쁘네.. … 이걸 내가 정독하려고 만든건 아닐거 아냐." The board file is read by one rule
(``session_board.parse``) and drawn as a list, never rewritten:

1. the reading rule: a ``##`` heading is a part, a line under it an item (``-``, ``*``, ``+``, ``1.`` or plain words); the words before
   the first part, a ``#`` title and a comment are no item; an indented line and a fenced block are the detail of the item above; a
   Markdown link at an item's end is its link; the counts are the items past 60 cells and the ones past five in a part;
2. a board written in the 12-08 template (and one with no part at all) still reads whole: every list line is an item;
3. the popup's list: one row per item cut with ``…`` (its whole words come with it), ``+N more ▸`` for a part's sixth on, the line
   over a board that runs over, and ``›`` at the right end of an item with a link;
4. a link opens only under the artifact root or the repository, never through a symbolic link;
5. the host draws the list under the summary lines, opens a cut item in place, a part's rest, and an item's link in the popup (Esc
   back to the list); a link it may not open says why;
6. the records tab shows the board's first five items (``›`` for a link, ``over`` on the head of one that runs over) only on rows
   left over: every other part stands where it stands without the board, and a press opens the popup on the item.

Every file is in a ``TemporaryDirectory``; the host's own code runs in a ``vm`` with the backend's real answers. No window, harness,
model or real board is touched.
"""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../../run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[3]
for _path in (str(ROOT / "tools"), str(ROOT / "utilities")):
    if _path not in sys.path:
        sys.path.insert(0, _path)

from fleet import session_board, session_status  # noqa: E402
import session_shell  # noqa: E402

VIEW = ROOT / "utilities/session-shell/panel-view.cjs"
HOST = ROOT / "utilities/session-shell/host.cjs"
LIST = ROOT / "utilities/session-shell/status-list.cjs"
ME = "00000000-0000-4000-8000-0000000012a9"
LONG = "가" * 30 + "나"        # 62 cells: one over the line
EXACT = "가" * 30              # 60 cells: on the line

BOARD = f"""<!-- a rule for whoever writes here -->
# 메모판

Words before the first part are no item.
- a list line before the first part is an item

## 마감
- 12-12 중간 발표
* 별표 항목
+ 더하기 항목
1. 번호 항목
맨 줄 글도 항목
### 사용자 차례
- 실패 312건을 버릴지 [›](reports/options.md)
- 평가 B 결과 [표](reports/table.md#top)
- 바깥 문서 [›](https://example.invalid/x)
- 옛 줄 (자세한 것은 아래)
  들여쓴 자세한 줄
  - 들여쓴 하위 항목
```
code line
```
<!--
여러 줄 주석
-->
---
## 긴 칸
- {LONG}
- {EXACT}
- 셋
- 넷
- 다섯
- 여섯
- 일곱
"""

OLD = """# 메모판

사용자와 에이전트가 함께 고치는 메모입니다. 칸은 마음대로 바꿔도 됩니다.

## 한 것

- 12-07 색인 빌드 끝
  - 실패 312개
- 12-08 평가 채점

## 하는 중

## 할 것
- 출판 전 검토

## 기다리는 것
"""


def text(row):
    return "".join(run[0] for run in row)


def entry_rows(answer):
    return [[text(row) for row in entry["rows"]] for entry in answer["list"]]


class Folder(unittest.TestCase):
    """A project folder (a git checkout) with its artifact root; ``session_status._root`` names it."""

    def setUp(self):
        scratch = tempfile.TemporaryDirectory(prefix="sbs-")
        self.addCleanup(scratch.cleanup)
        self.cwd = Path(scratch.name).resolve() / "repo"
        self.outside = Path(scratch.name).resolve() / "outside"
        (self.cwd / ".git").mkdir(parents=True)
        self.outside.mkdir()
        self.root = self.cwd / ".agent_reports"
        self.root.mkdir()
        self.board = self.root / "board.md"
        patch = mock.patch.object(session_status, "_root", lambda cwd, now: str(self.root) if Path(cwd) == self.cwd else None)
        patch.start()
        self.addCleanup(patch.stop)
        lang = mock.patch.dict(os.environ, {"FLEET_NOW_LANG": "ko"})
        lang.start()
        self.addCleanup(lang.stop)

    def popup(self, part, columns=92, **extra):
        # (the list and a link are the board's own reads: neither waits on Fleet's collection, which only the summary lines need)
        with mock.patch.object(session_shell, "_popup_view_model", side_effect=AssertionError("no Fleet collection")):
            return session_shell._panel_popup({"harness": "claude", "sid": ME}, {"kind": "board", "columns": columns, "cwd": str(self.cwd),
                                                                                "routes": [], "part": part, **extra})


class ReadingRule(unittest.TestCase):
    def test_1_parts_items_detail_links_and_counts(self):
        parts = session_board.parse(BOARD)
        self.assertEqual([(part["name"], [item["text"] for item in part["items"]]) for part in parts], [
            ("", ["a list line before the first part is an item"]),
            ("마감", ["12-12 중간 발표", "별표 항목", "더하기 항목", "번호 항목", "맨 줄 글도 항목"]),
            ("사용자 차례", ["실패 312건을 버릴지", "평가 B 결과 표", "바깥 문서 ›", "옛 줄 (자세한 것은 아래)"]),
            ("긴 칸", [LONG, EXACT, "셋", "넷", "다섯", "여섯", "일곱"])])
        turn = parts[2]["items"]
        # The link at an item's end is its link (the fragment off); a web address is no path, its words stay.
        self.assertEqual([item["link"] for item in turn], ["reports/options.md", "reports/table.md", None, None])
        # The indented lines and the fenced block are the detail of the item above them; the comment and the rule are nothing.
        self.assertEqual(turn[3]["more"], ["  들여쓴 자세한 줄", "  - 들여쓴 하위 항목", "code line"])
        # Each item knows the line it stands on and its words as written (what the writing command and the line edits anchor to).
        self.assertEqual((turn[0]["line"], turn[0]["raw"]), (13, "- 실패 312건을 버릴지 [›](reports/options.md)"))
        self.assertEqual(parts[1]["line"], 6)
        # A key per item, made of its part and its words; the same words twice in a part are told by their order.
        twice = session_board.parse("## a\n- x\n- x\n## a\n- x\n")
        keys = [item["key"] for part in twice for item in part["items"]]
        self.assertEqual(len(set(keys)), 3)
        self.assertTrue(all(key.startswith("i:") and len(key) <= 64 for key in keys))
        self.assertEqual(session_board.find(twice, keys[1])["line"], 2)
        # The counts: past 60 cells (62 is, 60 is not) and past five in a part (the seventh and sixth of `긴 칸`).
        self.assertEqual(session_board.counts(parts), {"over": 1, "hidden": 2, "items": 17})
        self.assertEqual(session_board.counts(session_board.parse("## a\n- " + EXACT + "\n- 1\n- 2\n- 3\n- 4\n")), {"over": 0, "hidden": 0, "items": 5})


class OldBoards(Folder):
    def test_2_a_board_written_before_reads_whole(self):
        """The 12-08 template's board, and one with no part: every list line an item, the template's own line none, nothing lost."""
        self.board.write_text(OLD, encoding="utf-8")
        value = session_status.panel_lists(str(self.cwd), {"path": ""}, {})["board"]
        self.assertEqual({k: value[k] for k in ("has_doc", "total", "over")}, {"has_doc": True, "total": 3, "over": False})
        self.assertEqual([item["text"] for item in value["items"]], ["12-07 색인 빌드 끝", "12-08 평가 채점", "출판 전 검토"])
        answer = self.popup("list")
        self.assertEqual(entry_rows(answer), [["한 것 2"], ["  · 12-07 색인 빌드 끝"], ["  · 12-08 평가 채점"], [""], ["하는 중 0"], [""],
                                              ["할 것 1"], ["  · 출판 전 검토"], [""], ["기다리는 것 0"], [""]])
        # The sub-item under the first one is its detail: it opens under it.
        self.assertEqual([text(row) for row in answer["list"][1]["more"]], ["    - 실패 312개"])
        # No part at all: the list lines are the items of a part with no name (no head row).
        self.board.write_text("# 메모판\n- 판 시안\n- 에이전트가 더함\n", encoding="utf-8")
        self.assertEqual(entry_rows(self.popup("list")), [["  · 판 시안"], ["  · 에이전트가 더함"], [""]])
        # Nothing but words: one dim line that `e` edits it.
        self.board.write_text("# 메모판\n\n그냥 글.\n", encoding="utf-8")
        self.assertEqual(entry_rows(self.popup("list")), [["항목이 아직 없습니다 · e로 board.md를 고칩니다"]])
        # The file is never written by any of it.
        self.assertEqual(self.board.read_text(encoding="utf-8"), "# 메모판\n\n그냥 글.\n")


class PopupList(Folder):
    def test_3_one_row_per_item_cut_folded_and_counted(self):
        self.board.write_text(BOARD, encoding="utf-8")
        answer = self.popup("list", columns=40)
        rows = entry_rows(answer)
        self.assertEqual(rows[:2], [["! 넘친 줄 1 · 숨은 항목 2 · 한 줄 60칸 …"], [""]])           # (cut at 40 cells as any row)
        self.assertEqual(entry_rows(self.popup("list", columns=60))[0], ["! 넘친 줄 1 · 숨은 항목 2 · 한 줄 60칸 · 칸마다 5개"])
        self.assertEqual(rows[2], ["  · a list line before the first part i…"])
        long = rows.index(["긴 칸 7"])
        self.assertEqual(rows[long + 1:long + 9], [["  · " + "가" * 17 + "…"], ["  · " + "가" * 17 + "…"], ["  · 셋"], ["  · 넷"], ["  · 다섯"],
                                                  ["  · 여섯"], ["  · 일곱"], ["  +2 더 ▸"]])
        entries = answer["list"]
        cut, sixth, more = entries[long + 1], entries[long + 6], entries[long + 8]
        self.assertEqual(cut["text"], LONG)                       # (its whole words, to open in place)
        self.assertNotIn("text", entries[long + 3])               # (an item not cut has nothing to open)
        self.assertEqual((sixth.get("when"), sixth.get("group")), ("open", more["group"]))
        self.assertEqual((more["key"], [text(row) for row in more["alt"]]), ("a:" + more["group"], ["  접기 ▾"]))
        # An item with a link: ` ›` at the right end of the row, Enter opens it (no whole words to open in place).
        turn = rows.index(["사용자 차례 4"])
        linked = entries[turn + 1]
        self.assertEqual((rows[turn + 1], linked["link"], "text" in linked), (["  · 실패 312건을 버릴지" + " " * 15 + " ›"], True, False))
        self.assertEqual(rows[turn + 2], ["  · 평가 B 결과 표" + " " * 20 + " ›"])          # (its words stay, then the mark)
        self.assertTrue(all(sum(2 if ord(c) > 0x2e7f else 1 for c in row[0]) <= 40 for row in rows if row))
        # A board that does not run over has no such line; the wide popup's rows stand whole.
        self.board.write_text("## 마감\n- 12-12 중간 발표\n", encoding="utf-8")
        self.assertEqual(entry_rows(self.popup("list", columns=112)), [["마감 1"], ["  · 12-12 중간 발표"], [""]])


class Links(Folder):
    def test_4_a_link_opens_only_under_the_root_or_the_repository(self):
        (self.root / "reports").mkdir()
        (self.root / "reports" / "options.md").write_text("# 선택지\n\n- 버린다\n- 다시 돌린다\n", encoding="utf-8")
        (self.cwd / "core").mkdir()
        (self.cwd / "core" / "CORE.md").write_text("# CORE\n", encoding="utf-8")
        (self.outside / "secret.md").write_text("# 밖\n", encoding="utf-8")
        (self.root / "away").symlink_to(self.outside, target_is_directory=True)
        (self.root / "linked.md").symlink_to(self.outside / "secret.md")
        lines = {"root": "- 선택지 [›](reports/options.md)", "repo": "- 코어 [›](../core/CORE.md)", "repo_abs": f"- 절대 [›]({self.cwd}/core/CORE.md)",
                 "outside": f"- 밖 [›]({self.outside}/secret.md)", "climb": "- 위로 [›](../../outside/secret.md)",
                 "through": "- 링크 폴더 [›](away/secret.md)", "symlink": "- 링크 파일 [›](linked.md)", "missing": "- 없음 [›](reports/none.md)"}
        self.board.write_text("## 볼 것\n" + "\n".join(lines.values()) + "\n- 링크 없음\n", encoding="utf-8")
        keys = dict(zip(list(lines) + ["plain"], [item["key"] for item in session_board.read_parts(str(self.root))[0]["items"]]))
        answers = {name: self.popup("link", columns=60, open=key) for name, key in keys.items()}
        self.assertEqual([text(row) for row in answers["root"]["rows"]], ["선택지", "reports/options.md", "", "선택지", "• 버린다", "• 다시 돌린다"])
        self.assertEqual([text(row) for row in answers["repo"]["rows"]][-1], "CORE")
        self.assertTrue(answers["repo_abs"]["ok"])
        # (12-09: one not opened is the same screen, the item's words over the words why in place of the file)
        for name in ("outside", "climb", "through", "symlink"):
            self.assertTrue(answers[name]["ok"], name)
            self.assertTrue(text(answers[name]["rows"][-1]).startswith("열지 않음: artifact root와 저장소 밖 · "), name)
            self.assertNotIn("밖", [text(row) for row in answers[name]["rows"]][3:-1], name)
        self.assertEqual([text(row) for row in answers["missing"]["rows"]], ["없음", "reports/none.md", "", "읽지 못함 · reports/none.md"])
        self.assertEqual((answers["plain"]["ok"], answers["plain"]["reason"]), (False, "no-item"))
        # A key that is no item's, and a request that is not one, are refused; the part is the board's alone.
        self.assertEqual(self.popup("link", open="i:nothing")["reason"], "no-item")
        self.assertEqual(self.popup("link", open="../board.md")["reason"], "invalid-status")
        self.assertEqual(session_shell._panel_popup({"harness": "claude", "sid": ME}, {"kind": "backlog", "columns": 60, "cwd": str(self.cwd),
                                                                                       "routes": [], "part": "link", "open": keys["root"]})["reason"], "invalid-status")


HOST_SCRIPT = r"""
const fs=require('node:fs'),vm=require('node:vm'),assert=require('node:assert/strict');
const source=fs.readFileSync(process.argv[1],'utf8'),statusList=require(process.argv[2]),input=JSON.parse(fs.readFileSync(0,'utf8'));
const cut=(from,to)=>{const a=source.indexOf(from),b=source.indexOf(to,a);assert(a>=0&&b>a,from);return source.slice(a,b);};
const body=[cut('function tableGuide(kind){','// Key words packed'),cut('function tableRows(inner){',"// The backlog board's entries"),
  cut('let fleetAsking=false',"// The NOW popup's answer"),cut("// Enter: the unfolded route's page","// Enter in the NOW popup")].join('\n');
const cellWidth=t=>[...String(t)].reduce((n,c)=>n+(c.codePointAt(0)>0x2e7f?2:1),0);
const c={statusList,cellWidth,asked:[],answers:[],selection:1,expanded:false,boardNote:'',POPUP_KIND:{BOARD:'board'},process:{cwd:()=>'/p'},
  rows:40,height:()=>20,panelView:{popupRoom:()=>30},statusGeneration:1,popupKeys:{},routePopup:null,backlogBoard:{fromAnswer:()=>null},
  statusRoutes:()=>[],statusHeld:()=>null,ownFolder:()=>'',queueDisplay(){},boardOn:()=>false,listed:k=>k==='STATUS'||k==='BACKLOG'||k==='BOARD',
  headed:k=>k==='STATUS'||k==='BOARD',label:(n,f)=>input.labels[n]||f,tableParts:r=>statusList.rowsOf(r),statusEntries:r=>statusList.entriesOf(r),
  readAction(extra,op){c.asked.push({op,...extra});return new Promise(done=>c.answers.push(done));}};
vm.createContext(c);vm.runInContext('let table=null,tableAsking=false,tableAgain=false;'+body+';this.set=t=>{table=t};this.note=v=>{boardNote=v};',c);
const plain=rows=>rows.map(r=>r.map(p=>p.text).join(''));
const settle=()=>new Promise(done=>setTimeout(done,10));
(async()=>{
  const out={};
  // The popup as `openPopup('BOARD')` makes it: its first read is the list, then its summary lines are asked for and stand over it.
  const t={kind:'BOARD',rows:[],hits:[],scroll:0,open:'',loaded:false,width:44,listing:null,screen:'',sel:'',fold:new Set(),items:new Set(),more:{},
    moreAsking:new Set(),reveal:true,listScroll:0};
  c.set(t);c.askTable();out.read=c.asked.map(a=>[a.kind,a.part]);
  c.answers.shift()(input.list);await settle();out.listed=[t.screen,plain(c.tableRows(40)).length];
  out.read=c.asked.map(a=>[a.kind,a.part]);c.answers.shift()(input.head);await settle();c.asked.length=0;
  out.first=plain(c.tableRows(40));out.keys=c.tableGuide('BOARD');
  // A cut item opens in place (Enter), then closes again.
  const long=t.listing.find(e=>e.text&&e.text.startsWith('가')).key;t.sel=long;c.enterRow();out.opened=plain(c.tableRows(40));c.enterRow();out.closed=plain(c.tableRows(40)).length;
  // `+2 more ▸` opens the part's rest.
  t.sel=t.listing.find(e=>e.key&&e.key.startsWith('a:')).key;c.enterRow();out.unfolded=plain(c.tableRows(40));
  // An item with a link: Enter asks for its file (the board's `link` part, by the item's key) and draws it; Esc goes back on that item.
  const linked=t.listing.find(e=>e.link).key;t.sel=linked;c.enterRow();
  out.asked=c.asked.map(a=>[a.op,a.kind,a.part,a.open===linked]);out.waiting=plain(c.tableRows(40));out.linkKeys=c.tableGuide('BOARD');
  c.answers.shift()(input.link);await settle();out.link=plain(c.tableRows(40));
  out.back=c.popupBack();out.after=[t.screen,t.sel===linked,plain(c.tableRows(40)).some(r=>r.startsWith('▶ · 실패'))];
  // An answer that did not come: the popup's own word; Enter goes back too.
  c.enterRow();c.answers.shift()({ok:false,reason:'action-unavailable'});await settle();out.refused=plain(c.tableRows(40));
  c.enterRow();out.again=t.screen;
  // A file that cannot be read (12-09): the item's words and its link still stand, the words why in place of the file.
  t.sel=input.unreadKey;c.enterRow();c.answers.shift()(input.unread);await settle();out.unread=plain(c.tableRows(40));c.popupBack();
  // What the last edit came to stands over the summary lines.
  c.note('저장함 · 감독 1에게 알림');out.noted=plain(c.tableRows(40)).slice(0,3);
  process.stdout.write(JSON.stringify(out));
})().catch(e=>{console.error(e);process.exit(1);});
"""


class HostList(Folder):
    def test_5_the_popup_lists_the_board_and_opens_an_item_its_rest_and_its_link(self):
        (self.root / "reports").mkdir()
        (self.root / "reports" / "options.md").write_text("# 선택지\n- 버린다\n", encoding="utf-8")
        self.board.write_text(BOARD, encoding="utf-8")
        answer = self.popup("list", columns=40)
        linked, unread = (item["key"] for item in session_board.read_parts(str(self.root))[2]["items"][:2])
        labels = {}
        from fleet.config import ui_text
        for name in ("popup_status", "popup_board", "popup_keys", "popup_unfold", "popup_unread"):
            labels[name] = ui_text("fleet.session_panel." + name)
        with mock.patch.object(session_shell, "_popup_view_model", lambda *a: None), \
                mock.patch.object(session_board, "gather", lambda *a: {"sessions": [("e9", "색인", "")]}):
            head = session_shell._panel_popup({"harness": "claude", "sid": ME}, {"kind": "board", "columns": 40, "cwd": str(self.cwd), "routes": [], "part": "fleet"})
        done = subprocess.run(["node", "-e", HOST_SCRIPT, str(HOST), str(LIST)], capture_output=True, text=True, timeout=60,
                              input=json.dumps({"list": answer, "head": head, "labels": labels, "link": self.popup("link", columns=40, open=linked),
                                                "unreadKey": unread, "unread": self.popup("link", columns=40, open=unread)}))
        self.assertEqual(done.returncode, 0, done.stderr)
        out = json.loads(done.stdout)
        # The first read is the list (drawn at once), then the summary lines are asked for.
        self.assertEqual(out["read"], [["board", "list"], ["board", "fleet"]])
        self.assertEqual(out["listed"][0], "list")
        # The summary lines first, then the line over the board, then the list, the first item chosen.
        self.assertEqual(out["first"][:6], ["하는 중     [e9] 색인", "할 것       —", "기다리는 것 질문 0 · 요청 0 · q 질문판", "오늘 끝남   route 0 · PR 0",
                                            "── board.md " + "─" * 28, "! 넘친 줄 1 · 숨은 항목 2 · 한 줄 60칸 …"])
        self.assertEqual(out["first"][6:9], ["", "▶ · a list line before the first part i…", ""])
        self.assertEqual(len(out["first"]), out["listed"][1] + 5)
        self.assertNotIn("  · 여섯", out["first"])
        # The keys this part has: ↑↓, Enter, `e`, `q`, and (12-10, part 3) the line keys `a`, `c`, `x` before them.
        self.assertEqual(out["keys"][:2], ["↑↓ · Enter 열기", "a 더하기 · c 고치기 · x 끝냄 · e 통째로 · q 질문판"])
        self.assertEqual(out["linkKeys"], [labels["popup_keys"].replace("{panel}", labels["popup_unfold"])])
        # A cut item opened in place: its whole words in rows of the width, then closed.
        at = out["opened"].index("▶ · " + "가" * 18)
        self.assertEqual(out["opened"][at:at + 2], ["▶ · " + "가" * 18, "    " + "가" * 12 + "나"])
        self.assertEqual(out["closed"], len(out["first"]))
        # The part's rest opened: its sixth and seventh, and the fold word.
        self.assertEqual(out["unfolded"][-4:], ["  · 여섯", "  · 일곱", "▶ 접기 ▾", ""])
        # The link: asked by its key, a spinner until the file comes, the item's words and the link over the file; Esc back on it.
        self.assertEqual(out["asked"], [["popup", "board", "link", True]])
        self.assertEqual(out["waiting"], ["⠏"])
        self.assertEqual(out["link"][:4], ["실패 312건을 버릴지", "reports/options.md", "", "선택지"])
        self.assertEqual((out["back"], out["after"]), (True, ["list", True, True]))
        self.assertEqual(out["refused"], [labels["popup_unread"]])
        self.assertEqual(out["again"], "list")
        self.assertEqual(out["unread"], ["평가 B 결과 표", "reports/table.md", "", "읽지 못함 · reports/table.md"])
        # (12-10: what the last edit came to stands on the popup's top row, not among the rows that scroll: `popupNow`)
        self.assertEqual(out["noted"], ["하는 중     [e9] 색인", "할 것       —", "기다리는 것 질문 0 · 요청 0 · q 질문판"])


RECORDS_SCRIPT = r"""
const pv=require(process.argv[1]),P=text=>({text});
const doc=(word,extra)=>({word,has_doc:true,total:3,items:[],...extra});
const model=c=>({styles:{dim:{dim:true},lvl_y:{foreground:3}},colors:256,tag:'[e9]',repo_side:[P('hearting')],repo:[P('hearting')],selected:[P('Opus high')],
  context_side:[P('52%')],session_title:'Memo board',now:'Writing',routes:[],route_count:0,status_doc:doc('STATUS'),labels:{board_over:'넘침'},
  backlog_doc:{word:'BACKLOG',has_doc:true,total:3,items:['one','two','three'].map((text,i)=>({key:'i:'+i,text,kind:'task',state:'ready',date:'2026-12-0'+(i+1)}))},
  ...(c.board?{board_doc:doc('BOARD',c.board)}:{}),memory_items:['a rule','b rule','c rule'].map((text,i)=>({text,kind:'decision',scope:'project',tier:'durable',age:i+'h'})),
  usage:[{harness:'claude',parts:[P('7d 52%')]}]});
const out=JSON.parse(require('fs').readFileSync(0,'utf8')).map(c=>{
  const v=pv.render({width:c.width,height:c.height,side:true,fill:true,harness:'claude',model:model(c),state:'idle',frame:1,brief:()=>null,
    background:'dark',configuration:{theme:'terminal',rule_motion:'off'},tab:'records'});
  const tone={};v.rows.forEach((r,i)=>{const p=r.find(p=>p.text==='넘침');if(p)tone[i]=p.foreground;});
  return {rows:v.rows.map(r=>r.map(p=>p.text).join('')),hits:v.hits.filter(h=>/^popup:/.test(String(h.action))).map(h=>[h.action,h.row]),tone};});
process.stdout.write(JSON.stringify(out));
"""

ITEMS = [{"text": "12-12 중간 발표", "key": "i:a:1"}, {"text": "실패 312건을 버릴지 다시 돌릴지 정하기, 길게 쓴 줄", "key": "i:b:1", "link": True},
         {"text": "평가셋 B 공개 여부", "key": "i:b:2"}, {"text": "평가는 A · B 둘 다", "key": "i:c:1"}, {"text": "평가 A 결과", "key": "i:d:1", "link": True}]


def records(*cases):
    done = subprocess.run(["node", "-e", RECORDS_SCRIPT, str(VIEW)], input=json.dumps(cases), check=True, capture_output=True, text=True, timeout=120)
    return json.loads(done.stdout)


class RecordsTab(unittest.TestCase):
    def test_6_the_records_tab_shows_the_first_items_on_rows_left_over(self):
        full, = records({"width": 40, "height": 30, "board": {"total": 48, "over": True, "items": ITEMS}})
        at = {action: row for action, row in full["hits"]}
        head = at["popup:BOARD"]
        self.assertRegex(full["rows"][head], r"^│ BOARD 48 · 넘침 +› │$")
        self.assertEqual(full["tone"], {str(head): 3})                                    # (the word in the caution yellow)
        self.assertEqual(full["rows"][head + 1:head + 6], ["│   · 12-12 중간 발표                  │", "│   · 실패 312건을 버릴지 다시 돌릴… › │",
                                                          "│   · 평가셋 B 공개 여부               │", "│   · 평가는 A · B 둘 다               │",
                                                          "│   · 평가 A 결과                    › │"])
        # Each row pressed opens the popup on its item.
        self.assertEqual([at.get("popup:BOARD:" + item["key"]) for item in ITEMS], list(range(head + 1, head + 6)))
        # A board that does not run over: no word; one with no item: the head alone.
        calm, empty = records({"width": 40, "height": 30, "board": {"total": 2, "items": ITEMS[:2]}}, {"width": 40, "height": 30, "board": {"total": 0}})
        self.assertRegex(calm["rows"][dict(calm["hits"])["popup:BOARD"]], r"^│ BOARD 2 +› │$")
        self.assertEqual(sum(1 for action, _row in empty["hits"] if action.startswith("popup:BOARD")), 1)
        # At every height every other part stands as it does without the board: the board and its items take rows left empty, one
        # each, the head first and the items after it, five at most; short of rows they go (the 12-08 rule).
        sizes = [(w, h) for w in (40, 64) for h in range(10, 40)]
        views = records(*({"width": w, "height": h, **({"board": {"total": 48, "over": True, "items": ITEMS}} if b else {})} for w, h in sizes for b in (False, True)))
        shown = {}
        for (w, h), without, with_board in zip(sizes, views[0::2], views[1::2]):
            board_rows = sorted(row for action, row in with_board["hits"] if action.startswith("popup:BOARD"))
            shown[(w, h)] = len(board_rows)
            other = [row for i, row in enumerate(with_board["rows"]) if i not in board_rows and row.strip("│ ")]
            self.assertEqual(other, [row for row in without["rows"] if row.strip("│ ")], (w, h))
            blank = lambda view: sum(1 for row in view["rows"] if row.strip("│ ") == "")
            self.assertEqual(blank(without) - blank(with_board), len(board_rows), (w, h))
            self.assertEqual(board_rows, list(range(board_rows[0], board_rows[0] + len(board_rows))) if board_rows else [], (w, h))
            self.assertEqual([a for a, _r in with_board["hits"] if not a.startswith("popup:BOARD")], [a for a, _r in without["hits"]], (w, h))
        self.assertEqual(shown[(40, 30)], 6)
        self.assertEqual(shown[(40, 10)], 0)
        self.assertTrue(any(0 < n < 6 for n in shown.values()), shown)        # (a height with room for the head and some items)


if __name__ == "__main__":
    unittest.main()
