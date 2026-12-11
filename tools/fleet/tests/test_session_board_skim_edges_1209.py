"""The memo board's first part, its edges (12-09, the independent review of PR #2236, its six 🟡).

The board is still read by one rule (``session_board.parse``) and drawn as a list, never rewritten; these are the edges the review
found, each a step the writing command and the line edits (parts 2 and 3) stand on:

1. a name on the way to a linked file swapped for a symbolic link after the check is not followed: the file is opened one name at a
   time from the place it was checked under, none of them a link (no ``/proc``: macOS reads it the same way);
2. a FIFO at a link's end (or as the board itself) does not hold the read: it is not read, at once;
3. an item with a link shows its whole words and its detail lines over the file, and over the words that say why the file is not
   opened, so a cut item is read whole whatever becomes of its link;
4. the reading rule's edges: a board saved with a byte order mark keeps its first part's name, ``## C#`` is the part ``C#``, a link's
   path with matched parentheses, in ``<…>`` (blanks too) or with a title is still its link (and one that is no path leaves no
   ``.md)`` behind; a picture at an item's end is no link), on a board whose fence is left open to its end a part's heading ends it
   (a board whose fences all close reads as before: a ``## `` line in a code block is code), and a Setext underline is no item;
5. an item's key is made of its line as written: two lines of the same words and other links have their own keys, and a line taken
   out leaves the others' keys (the records tab's press and the popup's choice follow the same line);
6. the host's reading limit says which answers pass 60 KiB (the memo board's list as the backlog's), and a board too heavy for its
   list still answers its document.

Every file is in a ``TemporaryDirectory``; the host's own code runs in a ``vm`` with the backend's real answers. No window, harness,
model or real board is touched.
"""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../../run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
import json
import re
import shutil
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[3]
for _path in (str(ROOT / "tools"), str(ROOT / "utilities")):
    if _path not in sys.path:
        sys.path.insert(0, _path)

from fleet import session_board, session_status  # noqa: E402
import session_shell  # noqa: E402

HOST = ROOT / "utilities/session-shell/host.cjs"
LIST = ROOT / "utilities/session-shell/status-list.cjs"
ME = "00000000-0000-4000-8000-0000000012aa"


def text(row):
    return "".join(run[0] if isinstance(run, list) else run[0] for run in row)


def names(parts):
    return [(part["name"], [item["text"] for item in part["items"]]) for part in parts]


class Folder(unittest.TestCase):
    """A project folder (a git checkout) with its artifact root, and a folder outside both."""

    def setUp(self):
        scratch = tempfile.TemporaryDirectory(prefix="sbe-")
        self.addCleanup(scratch.cleanup)
        self.cwd = Path(scratch.name).resolve() / "repo"
        self.outside = Path(scratch.name).resolve() / "outside"
        (self.cwd / ".git").mkdir(parents=True)
        self.outside.mkdir()
        self.root = self.cwd / ".agent_reports"
        (self.root / "reports").mkdir(parents=True)
        self.board = self.root / "board.md"
        patch = mock.patch.object(session_status, "_root", lambda cwd, now: str(self.root) if Path(cwd) == self.cwd else None)
        patch.start()
        self.addCleanup(patch.stop)
        lang = mock.patch.dict(os.environ, {"FLEET_NOW_LANG": "ko"})
        lang.start()
        self.addCleanup(lang.stop)

    def popup(self, part, columns=60, **extra):
        with mock.patch.object(session_shell, "_popup_view_model", side_effect=AssertionError("no Fleet collection")):
            return session_shell._panel_popup({"harness": "claude", "sid": ME}, {"kind": "board", "columns": columns, "cwd": str(self.cwd),
                                                                                "routes": [], "part": part, **extra})

    def keys(self):
        return [item["key"] for part in session_board.read_parts(str(self.root)) for item in part["items"]]


class LinkOpen(Folder):
    def test_1_a_name_swapped_for_a_link_after_the_check_is_not_followed(self):
        (self.root / "r").mkdir()
        (self.root / "r" / "a.md").write_text("# 안의 파일\n", encoding="utf-8")
        (self.outside / "a.md").write_text("OUTSIDE SECRET\n", encoding="utf-8")
        self.board.write_text("## 볼 것\n- 안 [›](r/a.md)\n", encoding="utf-8")
        key, = self.keys()
        self.assertIn("안의 파일", [text(row) for row in session_board.link_rows(str(self.root), str(self.cwd), key, 60)[0]])
        real = session_board.link_path

        def swapped(*args):
            # (the check is made, then the folder on the way becomes a link to the outside before the file is opened)
            found = real(*args)
            shutil.move(str(self.root / "r"), str(self.root / "r-was"))
            (self.root / "r").symlink_to(self.outside, target_is_directory=True)
            return found
        with mock.patch.object(session_board, "link_path", swapped):
            rows, reason, link = session_board.link_rows(str(self.root), str(self.cwd), key, 60)
        drawn = [text(row) for row in rows]
        self.assertNotIn("OUTSIDE SECRET", "\n".join(drawn))
        self.assertEqual((reason, link, drawn[-1]), ("link-unread", "r/a.md", "읽지 못함 · r/a.md"))

    def test_2_a_fifo_is_not_waited_on(self):
        pipe = self.root / "reports" / "pipe.md"
        os.mkfifo(pipe)
        self.board.write_text("## 볼 것\n- 관 [›](reports/pipe.md)\n", encoding="utf-8")
        key, = self.keys()
        said = {}

        def read(name, call):
            worker = threading.Thread(target=lambda: said.update({name: call()}), daemon=True)
            worker.start()
            worker.join(5)
            stuck = worker.is_alive()
            if stuck:                       # (a reader waits on the FIFO: a writer that opens it lets the read go, so nothing stays)
                os.close(os.open(pipe, os.O_WRONLY | os.O_NONBLOCK))
                worker.join(5)
            return stuck
        self.assertFalse(read("link", lambda: session_board.link_rows(str(self.root), str(self.cwd), key, 60)))
        self.assertEqual(said["link"][1:], ("link-unread", "reports/pipe.md"))
        # The board itself a FIFO: the records tab's read does not wait either (no board to draw).
        self.board.unlink()
        os.mkfifo(self.board)
        pipe = self.board
        self.assertFalse(read("panel", lambda: session_board.panel_value(str(self.root))))
        self.assertEqual(said["panel"], {"has_doc": False, "total": 0})


class LinkScreen(Folder):
    def test_3_the_whole_words_and_the_detail_stand_over_the_file_or_why_it_is_not_opened(self):
        long = "길게 쓴 항목 " * 12 + "끝"
        (self.root / "reports" / "ok.md").write_text("# 열린 파일\n", encoding="utf-8")
        self.board.write_text(f"## 사용자 차례\n- {long} [›](reports/none.md)\n  자세한 줄 하나\n  - 자세한 줄 둘\n"
                              "- 밖 [›](../../outside/x.md)\n  밖의 자세한 줄\n- 열림 [›](reports/ok.md)\n  열린 것의 자세한 줄\n", encoding="utf-8")
        (self.outside / "x.md").write_text("OUTSIDE\n", encoding="utf-8")
        unread, outside, opened = (self.popup("link", open=key) for key in self.keys())
        for answer in (unread, outside, opened):
            self.assertTrue(answer["ok"], answer)
        rows = [text(row) for row in unread["rows"]]
        at = rows.index("    자세한 줄 하나")
        self.assertEqual("".join(rows[:at]).replace(" ", ""), long.replace(" ", ""))          # (the whole words, wrapped)
        self.assertEqual(rows[at:], ["    자세한 줄 하나", "    - 자세한 줄 둘", "reports/none.md", "", "읽지 못함 · reports/none.md"])
        self.assertEqual([text(row) for row in outside["rows"]], ["밖", "    밖의 자세한 줄", "../../outside/x.md", "",
                                                                  "열지 않음: artifact root와 저장소 밖 · ../../outside/x.md"])
        self.assertEqual([text(row) for row in opened["rows"]], ["열림", "    열린 것의 자세한 줄", "reports/ok.md", "", "열린 파일"])
        # An item with no link, or a key that is no item's: nothing to open.
        self.board.write_text("## 볼 것\n- 링크 없음\n", encoding="utf-8")
        self.assertEqual(self.popup("link", open=self.keys()[0])["reason"], "no-item")


class ReadingEdges(unittest.TestCase):
    def test_4_the_reading_rules_edges(self):
        parse = session_board.parse
        # A byte order mark before the first heading.
        self.assertEqual(names(parse("\ufeff## 첫 칸\n- 하나\n")), [("첫 칸", ["하나"])])
        # The closing `#`s are a closing sequence only after a blank.
        self.assertEqual([part["name"] for part in parse("## C#\n- a\n## 이름 ##\n- b\n## F# 메모 #\n- c\n")], ["C#", "이름", "F# 메모"])
        # A link's path: matched parentheses, `<…>` with blanks, a title; one that is no path leaves no `)` or `.md)` behind.
        items = parse("## 볼 것\n- 괄호 [›](reports/a(b).md)\n- 빈칸 [›](<reports/my file.md>)\n- 제목 [표](reports/t.md \"표 제목\")\n"
                      "- 웹 [›](https://example.invalid/a(b))\n- 짝 없음 [›](reports/a(b.md)\n")[0]["items"]
        self.assertEqual([(item["text"], item["link"]) for item in items], [
            ("괄호", "reports/a(b).md"), ("빈칸", "reports/my file.md"), ("제목 표", "reports/t.md"), ("웹 ›", None), ("짝 없음 ›", None)])
        # A picture at an item's end is no link: its words are what the plain reading makes of them.
        picture, = parse("## 볼 것\n- x ![말](a.png)\n")[0]["items"]
        self.assertEqual((picture["text"], picture["link"]), (session_board.project_status._plain("x ![말](a.png)"), None))
        # A fence left open: the next part's heading ends it, and the parts after it stand (the fenced lines are the item's detail).
        parts = parse("## A\n- x\n```\ncode\n## B\n- y\n## C\n- z\n")
        self.assertEqual(names(parts), [("A", ["x"]), ("B", ["y"]), ("C", ["z"])])
        self.assertEqual(parts[0]["items"][0]["more"], ["code"])
        self.assertEqual(session_board.counts(parts)["items"], 3)
        # A Setext underline is no item (`---` was a rule already; `===`, `--` and a lone `-` are none either).
        self.assertEqual(names(parse("## A\n- x\n제목 같은 줄\n===\n--\n-\n")), [("A", ["x", "제목 같은 줄"])])

    def test_4b_a_fence_ends_at_a_parts_heading_only_on_a_board_left_open(self):
        """(12-09, the supervisor's probe of #2238) A board whose fences all close reads as #2236 read it: a `## ` line in a code block
        is code (`git status -sb`'s `## main...origin/main`, a Markdown sample), and the closing fence is no opening one."""
        parse = session_board.parse
        parts = parse("## A\n- a\n```\n## in code\n```\n- after\n## B\n- b\n")
        self.assertEqual(names(parts), [("A", ["a", "after"]), ("B", ["b"])])
        self.assertEqual([(item["more"], item["line"], item["raw"]) for item in parts[0]["items"]], [(["## in code"], 1, "- a"), ([], 5, "- after")])
        self.assertEqual([part["line"] for part in parts], [0, 6])
        # A fence left open to the board's end: a part's heading ends it, and a code block that closes after it is its item's detail.
        parts = parse("## A\n- x\n```\ncode\n## B\n- y\n```\nmore code\n```\n## C\n- z\n")
        self.assertEqual(names(parts), [("A", ["x"]), ("B", ["y"]), ("C", ["z"])])
        self.assertEqual([item["more"] for part in parts for item in part["items"]], [["code"], ["more code"], []])


class Keys(Folder):
    def test_5_an_items_key_is_its_line_as_written(self):
        self.board.write_text("## 볼 것\n- 다른 것\n- 확인 [›](reports/a.md)\n- 확인 [›](reports/b.md)\n", encoding="utf-8")
        other, first, second = self.keys()
        self.assertEqual(len({other, first, second}), 3)
        self.assertFalse([key for key in (other, first, second) if re.search(r":\d+$", key)])      # (none told apart by its order)
        # The first `확인` line taken out: the other two keep their keys.
        self.board.write_text("## 볼 것\n- 다른 것\n- 확인 [›](reports/b.md)\n", encoding="utf-8")
        self.assertEqual(self.keys(), [other, second])
        # The same line written twice is told by its order, as before.
        twice = [item["key"] for item in session_board.parse("## a\n- x\n- x\n")[0]["items"]]
        self.assertEqual((len(set(twice)), twice[1].endswith(":2")), (2, True))
        # The records tab's items carry the keys the popup's list has, on the same lines.
        self.board.write_text("## 볼 것\n- 다른 것\n- 확인 [›](reports/a.md)\n- 확인 [›](reports/b.md)\n", encoding="utf-8")
        panel = session_board.panel_value(str(self.root))["items"]
        listed = {entry["key"]: entry for entry in self.popup("list")["list"] if entry.get("key", "").startswith("i:")}
        self.assertEqual([item["key"] for item in panel], [other, first, second])
        self.assertEqual(set(listed), {other, first, second})
        # The popup's choice follows its line when the board is read again with a line taken out above it.
        before = self.popup("list")
        self.board.write_text("## 볼 것\n- 다른 것\n- 확인 [›](reports/b.md)\n", encoding="utf-8")
        after = self.popup("list")
        done = subprocess.run(["node", "-e", FOLLOW, str(HOST), str(LIST)], capture_output=True, text=True, timeout=60,
                              input=json.dumps({"before": before, "after": after, "sel": second}))
        self.assertEqual(done.returncode, 0, done.stderr)
        out = json.loads(done.stdout)
        self.assertEqual(out["before"], ["  · 다른 것", "  · 확인 ›", "▶ · 확인 ›"])
        self.assertEqual(out["after"], ["  · 다른 것", "▶ · 확인 ›"])
        self.assertEqual(out["sel"], second)


FOLLOW = r"""
const fs=require('node:fs'),vm=require('node:vm'),assert=require('node:assert/strict');
const source=fs.readFileSync(process.argv[1],'utf8'),statusList=require(process.argv[2]),input=JSON.parse(fs.readFileSync(0,'utf8'));
const cut=(from,to)=>{const a=source.indexOf(from),b=source.indexOf(to,a);assert(a>=0&&b>a,from);return source.slice(a,b);};
const body=[cut('function tableRows(inner){',"// The backlog board's entries"),cut('let fleetAsking=false',"// The NOW popup's answer"),
  cut("// Enter: the unfolded route's page","// Enter in the NOW popup")].join('\n');
const c={statusList,cellWidth:t=>[...String(t)].reduce((n,ch)=>n+(ch.codePointAt(0)>0x2e7f?2:1),0),asked:[],answers:[],selection:1,expanded:false,
  boardNote:'',POPUP_KIND:{BOARD:'board'},process:{cwd:()=>'/p'},folder:()=>'/p',rows:40,height:()=>20,panelView:{popupRoom:()=>30},statusGeneration:1,popupKeys:{},
  routePopup:null,backlogBoard:{fromAnswer:()=>null},statusRoutes:()=>[],statusHeld:()=>null,ownFolder:()=>'',queueDisplay(){},boardOn:()=>false,
  listed:k=>k==='STATUS'||k==='BACKLOG'||k==='BOARD',headed:k=>k==='STATUS'||k==='BOARD',label:(n,f)=>f,tableParts:r=>statusList.rowsOf(r),
  statusEntries:r=>statusList.entriesOf(r),pending:[],readAction(extra){return new Promise(done=>c.pending.push({extra,done}));}};
vm.createContext(c);vm.runInContext('let table=null,tableAsking=false,tableAgain=false;'+body+';this.set=t=>{table=t};',c);
const answer=(part,value)=>{const at=c.pending.findIndex(p=>p.extra.part===part);assert(at>=0,part);c.pending.splice(at,1)[0].done(value);};
const items=rows=>rows.map(r=>r.map(p=>p.text).join('').replace(/\s+›$/,' ›').trimEnd()).filter(r=>/^(▶ |  )· /.test(r));
const settle=()=>new Promise(done=>setTimeout(done,10));
(async()=>{
  // The popup opened on an item (a press on the records tab's row: `popup:BOARD:<key>`), then read again after a line above it went.
  const t={kind:'BOARD',rows:[],hits:[],scroll:0,open:input.sel,loaded:false,width:44,listing:null,screen:'',sel:input.sel,fold:new Set(),items:new Set(),
    more:{},moreAsking:new Set(),reveal:true,listScroll:0};
  c.set(t);c.askTable();answer('list',input.before);await settle();
  const before=items(c.tableRows(40));
  c.askTable();answer('list',input.after);await settle();
  process.stdout.write(JSON.stringify({before,after:items(c.tableRows(40)),sel:t.sel}));
})().catch(e=>{console.error(e);process.exit(1);});
"""


class Heavy(Folder):
    def test_6_the_hosts_limit_says_which_answers_pass_60_kib_and_a_heavy_board_still_draws(self):
        # A board whose list weighs past 60 KiB (and under the backlog's 200 KiB) answers its list; one past 200 KiB its document.
        weigh = lambda answer: len(json.dumps({"id": 0, **answer}, ensure_ascii=False).encode())
        self.board.write_text("## 칸\n" + "".join(f"- 항목 {n}\n" for n in range(700)), encoding="utf-8")
        listed = self.popup("list")
        self.assertIn("list", listed)
        self.assertTrue(60 * 1024 < weigh(listed) <= session_shell.BACKLOG_ANSWER_BYTES, weigh(listed))
        self.board.write_text("## 칸\n" + "".join(f"- {n}\n" for n in range(8000)), encoding="utf-8")
        heavy = self.popup("list")
        self.assertNotIn("list", heavy)
        self.assertEqual(text(heavy["rows"][0]), "칸")
        # The host reads 256 KiB of an answer; its own words say which answers come past 60 KiB.
        source = HOST.read_text(encoding="utf-8")
        said = next(line for line in source.splitlines() if "262144" in line)
        self.assertIn("memo board", said)
        self.assertNotIn("every other answer is kept to 60 KiB by the backend)", said.replace("the memo board's list", "").split("backlog")[0])


if __name__ == "__main__":
    unittest.main()
