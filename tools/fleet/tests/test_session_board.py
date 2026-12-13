"""The project's memo board in the panel (12-08, ``tools/fleet/session_board.py``).

The person: "아냐 패널에 전부 동등한 위치로 뜨게해". The board is ``<artifact root>/board.md``; the records tab has a BOARD part beside
STATUS, BACKLOG and MEM, and its popup is the STATUS popup's frame: the summary lines (drawn from the records that stand, never
written), then the board. A person's save through the panel tells each steward of the project the changed lines once, by the
steward popup's notice path; an agent's edit is a file edit the panel's file watch shows and tells no one.

1. a missing board is made from the template the first time the panel opens it for editing (and never made again over one);
2. the summary lines say what each session of the project is doing, the cards' next steps, the questions and open requests, and
   what ended today (routes, merged PRs);
3. the records tab shows BOARD as STATUS, BACKLOG and MEM stand (one head row, a press opens its popup; a session with no route),
   STATUS as it was and no part pushed out; the popup's answers are the board (12-09: its list screen, ``test_session_board_skim_1209``)
   and the summary lines;
4. a save tells each steward once (one of each harness, through each one's carrier), the changed lines alone;
5. no steward: the answer says so (``stewards: 0``) and nothing is sent;
6. the board changed since it was read: nothing is written and the answer says ``changed``;
7. an agent's edit: the panel's watch has the board, its part is read again, the host draws it and reopens the popup; no notice;
8. an ``open`` first takes the copies beside the board that still hold the board's own text out (a quick `:q`, an ``open`` cut
   off); the person's own words stay, and so does a copy an editor is out on.

Every file is in a ``TemporaryDirectory``; the steward notices run the real `peer-steward prompt` path and pending store under a
throwaway ledger root with every receiving end a recording fake (``test_steward_panel_notify_1207.Ends``). No window, harness,
model or real state is touched.
"""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../../run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
import hashlib
import json
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parents[3]
for _path in (str(Path(__file__).resolve().parent), str(ROOT / "tools"), str(ROOT / "utilities")):
    if _path not in sys.path:
        sys.path.insert(0, _path)

from fleet import session_board, session_panel, session_status  # noqa: E402
from fleet.collectors import steward as steward_collector  # noqa: E402
import peer_request  # noqa: E402
import session_shell  # noqa: E402
import session_tidy  # noqa: E402
from test_steward_panel_notify_1207 import A, B, C, ME, Ends, RealPrompt, language  # noqa: E402

VIEW = ROOT / "utilities/session-shell/panel-view.cjs"
HOST = ROOT / "utilities/session-shell/host.cjs"
STEWARDS = [("claude", A), ("opencode", B), ("codex", C)]
# (12-09, sian 1209 §3.5: the parts the summary lines do not already say, so a new board is not a second, longer summary; part 2:
# the rule in one comment line on top, which no drawing shows)
HEAD = {"ko": "<!-- 메모판: 훑어보는 판입니다. 칸(## ) 아래 한 줄 항목(- )만 씁니다. 한 줄 60칸, 칸마다 5개. 자세한 것은 줄 끝에 [›](파일). 쓰기: hearting run board -->\n",
        "en": "<!-- Board: a board to skim. Write one-line items (- ) under parts (## ) only. One line 60 cells, 5 a part. The detail goes in a file linked at the line's end, [›](file). To write: hearting run board -->\n"}
TEMPLATE = {"ko": HEAD["ko"] + "# 메모판\n\n사용자와 에이전트가 함께 고치는 메모입니다. 칸은 마음대로 바꿔도 됩니다.\n\n## 마감\n\n## 사용자 차례\n\n## 정한 것\n\n## 볼 것\n",
            "en": HEAD["en"] + "# Board\n\nNotes the person and the agents keep together. Change the parts as you like.\n\n## Deadlines\n\n## Your turn\n\n## Decided\n\n## To read\n"}


def text(row):
    return "".join(part for part, _key in row)


class Folder(unittest.TestCase):
    """A project folder with its artifact root; ``session_status._root`` names it."""

    def setUp(self):
        scratch = tempfile.TemporaryDirectory(prefix="sb-")
        self.addCleanup(scratch.cleanup)
        self.cwd = Path(scratch.name).resolve()
        self.root = self.cwd / ".agent_reports"
        self.root.mkdir()
        self.board = self.root / "board.md"
        patch = mock.patch.object(session_status, "_root", lambda cwd, now: str(self.root) if Path(cwd) == self.cwd else None)
        patch.start()
        self.addCleanup(patch.stop)

    def op(self, request, stewards=()):
        with mock.patch.object(session_panel, "board_stewards", lambda cwd: list(stewards)):
            return session_shell._panel_board({"harness": "claude", "sid": ME}, {"cwd": str(self.cwd), **request})


class Template(Folder):
    def test_1_a_missing_board_is_made_from_the_template_the_first_time(self):
        for lang in ("ko", "en"):
            self.board.unlink(missing_ok=True)
            with language(lang):
                opened = self.op({"step": "open"})
            self.assertEqual(self.board.read_text(encoding="utf-8"), TEMPLATE[lang])
            self.assertEqual((opened["ok"], opened["path"], opened["text"]), (True, str(self.board), TEMPLATE[lang]))
            self.assertEqual(opened["sign"], hashlib.sha256(TEMPLATE[lang].encode()).hexdigest())
            self.assertEqual(Path(opened["copy"]).read_text(encoding="utf-8"), TEMPLATE[lang])     # (the person's copy to edit)
        # A board that stands is never made again.
        self.board.write_text("- mine\n", encoding="utf-8")
        self.assertEqual(self.op({"step": "open"})["text"], "- mine\n")
        self.assertEqual(self.board.read_text(encoding="utf-8"), "- mine\n")


class Copies(Folder):
    def test_8_an_open_takes_its_copies_still_holding_the_boards_own_text_out(self):
        """A quick `:q` (the host keeps the copy) and an ``open`` cut off before its answer leave copies that read as the
        board; the next open takes those out, the person's own words stay, and so does a copy an editor is out on."""
        self.board.write_text("# 메모판\n- 일\n", encoding="utf-8")
        copies = self.root / ".runtime" / "board-copies"
        quick = self.op({"step": "open"})["copy"]                       # (the host kept it: the person quit at once)
        cut_off = copies / "board-20261208-120001-cut.md"               # (an open cut off before its answer left it)
        cut_off.write_text("# 메모판\n- 일\n", encoding="utf-8")
        mine = copies / "board-20261208-120002-mine.md"
        mine.write_text("# 메모판\n- 사람의 글\n", encoding="utf-8")     # (the person's own words, unlike the board)
        self.assertEqual(sorted(path.name for path in copies.iterdir()),
                         sorted([Path(quick).name, cut_off.name, mine.name]))
        opened = self.op({"step": "open"})
        self.assertEqual(sorted(path.name for path in copies.iterdir()), sorted([mine.name, Path(opened["copy"]).name]))
        self.assertEqual(mine.read_text(encoding="utf-8"), "# 메모판\n- 사람의 글\n")
        self.assertEqual(Path(opened["copy"]).read_text(encoding="utf-8"), "# 메모판\n- 일\n")
        # A copy an editor is out on still reads as the board until the person writes: the next open leaves it alone, and
        # takes it out once no command names it any more.
        editing = self.op({"step": "open"})["copy"]
        holder = subprocess.Popen([sys.executable, "-c", "import time;time.sleep(60)", editing])
        self.addCleanup(lambda: holder.poll() is None and (holder.kill(), holder.wait()))
        opened = self.op({"step": "open"})
        self.assertEqual(sorted(path.name for path in copies.iterdir()),
                         sorted([mine.name, Path(editing).name, Path(opened["copy"]).name]))
        holder.terminate()
        self.assertEqual(holder.wait(timeout=10), -15)
        opened = self.op({"step": "open"})
        self.assertEqual(sorted(path.name for path in copies.iterdir()), sorted([mine.name, Path(opened["copy"]).name]))


class Summary(Folder):
    def test_2_the_summary_lines(self):
        now = time.time()
        day = time.localtime(now)
        midnight = time.mktime((day.tm_year, day.tm_mon, day.tm_mday, 0, 0, 0, 0, 0, -1))
        # Today's merged PRs: the main line's merge commits since midnight (an older one and a side branch's are not today's).
        git = lambda *args, **env: subprocess.run(["git", "-C", str(self.cwd), *args], check=True, capture_output=True,
                                                  env={**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t",
                                                       "GIT_COMMITTER_EMAIL": "t@t", **env})
        git("init", "-q", "-b", "main")
        old = time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(midnight - 3600))
        git("commit", "-q", "--allow-empty", "-m", "Merge pull request #2100 from a/b", GIT_COMMITTER_DATE=old, GIT_AUTHOR_DATE=old)
        git("commit", "-q", "--allow-empty", "-m", "Merge pull request #2190 from a/board")
        git("commit", "-q", "--allow-empty", "-m", "fix: not a merge #2191")
        git("commit", "-q", "--allow-empty", "-m", "Merge pull request #2192 from a/tabs")
        # The session cards: this project's newest card per session within a day; another project's and an old one say nothing.
        cards = session_tidy.state_root() / "cards"
        cards.mkdir(parents=True, exist_ok=True)
        body = "원래 목표: 판\n진행 중:\n- 시안\n다음 할 일:\n- 출판 전 검토\n- 그 다음\n"
        for name, author, cwd, at in (("a", ("claude", A), self.cwd, now - 60), ("b", ("codex", C), Path("/elsewhere"), now - 60),
                                      ("c", ("opencode", B), self.cwd, now - 2 * 86400)):
            (cards / (name + ".json")).write_text(json.dumps({"author": {"harness": author[0], "sid": author[1]}, "cwd": str(cwd),
                                                              "authored_at_epoch": at, "body": body}), encoding="utf-8")
        # Fleet's view: two repositories whose folders share a name (`hearting`, Fleet's project name for both: [x1] is the other's).
        # Each line is this repository's by the same rule as the cards, requests and stewards: the sessions whose folder is in it.
        routes = self.root / ".runtime" / "routes"
        routes.mkdir(parents=True)
        for rid in ("rt-mine-done", "rt-mine-old", "rt-mine-open"):
            (routes / (rid + ".json")).write_text("{}", encoding="utf-8")
        vm = SimpleNamespace(
            sessions=({"tag": "74", "repo_id": "hearting", "title": "판 시안", "now": "표면 조사"},
                      {"tag": "d7", "repo_id": "hearting", "title": "탭", "now": ""},
                      {"tag": "x1", "repo_id": "hearting", "title": "남의 저장소 일", "now": "다른 것"}),
            questions=({"session_tag": "74"}, {"session_tag": "d7", "sent": True}, {"session_tag": "d7", "older": True},
                       {"session_tag": None, "route_id": "rt-mine-open"}, {"session_tag": "x1"}, {"session_tag": None, "route_id": "rt-theirs"}),
            routes=({"id": "rt-mine-done", "repo": "hearting", "state": "done", "result_at": now - 60},
                    {"id": "rt-mine-old", "repo": "hearting", "state": "done", "result_at": midnight - 60},
                    {"id": "rt-theirs", "repo": "hearting", "state": "done", "result_at": now - 60},
                    {"id": "rt-mine-open", "repo": "hearting", "state": "working", "result_at": None}))
        records = {"rq-000001": ("codex:x", "claude:" + A, "open"), "rq-000002": ("codex:x", "claude:" + A, "final"),
                   "rq-000003": ("codex:x", "opencode:" + B, "partial"), "rq-000004": ("claude:" + A, "codex:other", "open")}
        repository = lambda cwd: "repo" if str(cwd).startswith(str(self.cwd)) else "other"
        with mock.patch.object(steward_collector, "_repository_key", repository), \
                mock.patch.object(steward_collector, "_projection_sessions", lambda: [
                    SimpleNamespace(harness="claude", session_id=A, cwd=str(self.cwd)), SimpleNamespace(harness="opencode", session_id=B, cwd=str(self.cwd / "wt")),
                    SimpleNamespace(harness="codex", session_id="other", cwd="/elsewhere")]), \
                mock.patch.object(peer_request, "_index", lambda: {rid: record[:2] for rid, record in records.items()}), \
                mock.patch.object(peer_request, "load", lambda rid: {"state": records[rid][2]}), \
                mock.patch("fleet.session_tags.assigned_tag", lambda h, s: {A: "74", B: "d7", "other": "x1"}.get(s)):
            facts = session_board.gather(vm, str(self.cwd), str(self.root), now)
        self.assertEqual(facts, {"sessions": [("74", "판 시안", "표면 조사"), ("d7", "탭", "")], "steps": [("74", "출판 전 검토")],
                                 "questions": 2, "requests": 2, "routes": 1, "prs": [2192, 2190]})   # (questions: [74]'s, and rt-mine-open's)
        with language("ko"):
            rows = [text(row) for row in session_board.summary_rows(facts, 40)]
        self.assertEqual(rows, ["하는 중     [74] 판 시안 · 표면 조사",
                                "            [d7] 탭",
                                "할 것       [74] 출판 전 검토",
                                "기다리는 것 질문 2 · 요청 2 · q 질문판",
                                "오늘 끝남   route 1 · PR #2192 #2190",
                                "── board.md " + "─" * 28])
        # A record that cannot be read leaves its line empty and the others standing.
        with mock.patch.object(steward_collector, "_repository_key", repository), \
                mock.patch.object(steward_collector, "_projection_sessions", lambda: []), \
                mock.patch.object(peer_request, "_index", side_effect=OSError("unreadable")), \
                mock.patch.object(session_board, "card_steps", side_effect=ValueError("broken card")), \
                mock.patch.object(session_board, "merged_today", side_effect=OSError("no git")):
            partial = session_board.gather(vm, str(self.cwd), str(self.root), now)
        self.assertEqual({k: partial[k] for k in ("steps", "requests", "prs", "questions", "routes")},
                         {"steps": [], "requests": 0, "prs": [], "questions": 1, "routes": 1})
        # Two real repositories with the same folder name: Fleet names both `api`, the summary of one has none of the other's.
        from fleet.model import project_of
        repos = [self.cwd / "work" / "api", self.cwd / "home" / "api"]
        for repo in repos:
            repo.mkdir(parents=True)
            subprocess.run(["git", "init", "-q", str(repo)], check=True)
        self.assertEqual(project_of(str(repos[0])), project_of(str(repos[1])))
        named = SimpleNamespace(sessions=({"tag": "a1", "repo_id": project_of(str(repos[0])), "title": "A의 일", "now": ""},
                                          {"tag": "b1", "repo_id": project_of(str(repos[1])), "title": "남의 저장소 일", "now": ""}))
        with mock.patch.object(steward_collector, "_projection_sessions", lambda: [SimpleNamespace(harness="claude", session_id="sa", cwd=str(repos[0])),
                                                                                    SimpleNamespace(harness="claude", session_id="sb", cwd=str(repos[1]))]), \
                mock.patch("fleet.session_tags.assigned_tag", lambda h, s: {"sa": "a1", "sb": "b1"}[s]), \
                mock.patch.object(session_board, "merged_today", lambda cwd, now: []):
            self.assertEqual(session_board.gather(named, str(repos[0]), str(self.root), now)["sessions"], [("a1", "A의 일", "")])
        # Nothing at all: each line says so; and nothing of it is written to the board.
        with language("en"):
            rows = [text(row) for row in session_board.summary_rows({}, 60)]
        self.assertEqual(rows, ["Doing      —", "Next       —", "Waiting    questions 0 · requests 0 · q questions",
                                "Done today routes 0 · PR 0", "── board.md " + "─" * 48])
        self.assertFalse(self.board.exists())


SCRIPT = r"""
const pv=require(process.argv[1]),P=text=>({text});
const doc=(word,extra)=>({word,has_doc:true,total:3,items:[],...extra});
const model=c=>({styles:{dim:{dim:true}},colors:256,tag:'[e9]',repo_side:[P('hearting')],repo:[P('hearting')],selected:[P('Opus high')],context_side:[P('52%')],
  session_title:'Memo board',now:'Writing',routes:[],route_count:0,status_doc:doc('STATUS'),
  backlog_doc:{word:'BACKLOG',has_doc:true,total:c.full?3:1,items:(c.full?['one','two','three']:['one']).map((text,i)=>({key:'i:'+i,text,kind:'task',state:'ready',date:'2026-12-0'+(i+1)}))},
  ...(c.board?{board_doc:doc('BOARD',c.board)}:{}),memory_items:(c.full?['a rule','b rule','c rule']:['a rule','b rule']).map((text,i)=>({text,kind:'decision',scope:'project',tier:'durable',age:i+'h'})),
  usage:[{harness:'claude',parts:[P('7d 52%')]}]});
const out=JSON.parse(require('fs').readFileSync(0,'utf8')).map(c=>{
  const v=pv.render({width:c.width,height:c.height,side:true,fill:true,harness:'claude',model:model(c),state:'idle',frame:1,brief:()=>null,
    background:'dark',configuration:{theme:'terminal',rule_motion:'off'},tab:c.tab||'records'});
  return {rows:v.rows.map(r=>r.map(p=>p.text).join('')),hits:v.hits.filter(h=>/^popup:/.test(String(h.action))).map(h=>[h.action,h.row])};});
process.stdout.write(JSON.stringify(out));
"""


def render(*cases):
    done = subprocess.run(["node", "-e", SCRIPT, str(VIEW)], input=json.dumps(cases), check=True, capture_output=True, text=True, timeout=120)
    return json.loads(done.stdout)


class Panel(Folder):
    def test_3_the_records_tab_shows_board_as_status_backlog_and_mem_and_its_popup_is_the_board(self):
        for width in (40, 60):
            for height in (30, 18):
                without, with_board = render({"width": width, "height": height}, {"width": width, "height": height, "board": {"total": 4}})
                heads = lambda view: [action for action, _row in view["hits"] if action.count(":") == 1 and action != "popup:NOW"]
                self.assertEqual(heads(with_board), ["popup:STATUS", "popup:BOARD", "popup:BACKLOG", "popup:MEM"], with_board["rows"])
                self.assertEqual(heads(without), ["popup:STATUS", "popup:BACKLOG", "popup:MEM"])
                rows = {action: row for action, row in with_board["hits"]}
                # One head row each, one under another; BOARD's as STATUS's (` BOARD 4 … ›`), the press opens its popup.
                self.assertEqual([rows["popup:STATUS"] + 1, rows["popup:STATUS"] + 2], [rows["popup:BOARD"], rows["popup:BACKLOG"]])
                self.assertRegex(with_board["rows"][rows["popup:BOARD"]], r"^│ BOARD 4 +› │$")
                # STATUS as it was, the frame above it as it was, and every row of the other parts still shown (none pushed out).
                at = rows["popup:STATUS"]
                self.assertEqual(with_board["rows"][:at + 1], without["rows"][:at + 1])
                self.assertEqual(len([h for h in with_board["hits"]]), len(without["hits"]) + 1)
        # Short of rows BOARD goes first: at every height the tab is what it is without BOARD, BOARD standing only on a row left over.
        sizes = [(w, h) for w in (40, 64) for h in range(10, 33)]
        views = render(*({"width": w, "height": h, "full": True, **({"board": {"total": 4}} if b else {})} for w, h in sizes for b in (False, True)))
        shown = []
        for (w, h), without, with_board in zip(sizes, views[0::2], views[1::2]):
            actions = lambda view: [action for action, _row in view["hits"]]
            if "popup:BOARD" not in actions(with_board):
                self.assertEqual(with_board["rows"], without["rows"], (w, h))
            else:
                shown.append((w, h))
                self.assertEqual([a for a in actions(with_board) if a != "popup:BOARD"], actions(without), (w, h))
                self.assertEqual(sum(1 for row in without["rows"] if row.strip("│ ") == "") - 1,
                                 sum(1 for row in with_board["rows"] if row.strip("│ ") == ""), (w, h))   # (it took a row left empty)
        self.assertIn((40, 30), shown)
        self.assertNotIn((40, 14), shown)
        # Another tab has no BOARD part.
        self.assertNotIn("popup:BOARD", [a for a, _r in render({"width": 40, "height": 30, "board": {"total": 4}, "tab": "work"})[0]["hits"]])
        # The popup's two answers: the board (with its title) and the summary lines, for a session with no route.
        # (12-09: the board's first screen is its list, one row per item; the document read whole is still its `doc` answer.)
        self.board.write_text("# 메모판\n\n## 할 것\n- 출판 전 검토\n", encoding="utf-8")
        ask = lambda part: session_shell._panel_popup({"harness": "claude", "sid": ME}, {"kind": "board", "columns": 40, "cwd": str(self.cwd),
                                                                                         "routes": [], "part": part})
        doc = ask("list")
        self.assertEqual((doc["ok"], doc["has_doc"], doc["title"].split(" · ")[0]), (True, True, "BOARD"))
        self.assertEqual(["".join(run[0] for run in row) for entry in doc["list"] for row in entry["rows"]], ["할 것 1", "  · 출판 전 검토", ""])
        self.assertEqual(["".join(run[0] for run in row) for row in ask("doc")["rows"]], ["메모판", "", "할 것", "• 출판 전 검토"])   # (Fleet's document rows)
        with mock.patch.object(session_shell, "_popup_view_model", lambda *a: SimpleNamespace()), \
                mock.patch.object(session_board, "gather", lambda vm, cwd, root, now: {"sessions": [("74", "판", "")]}):
            head = ask("fleet")
        self.assertEqual("".join(run[0] for run in head["rows"][0]).split(), ["Doing", "[74]", "판"])
        # Without a board: one dim line that `e` makes it.
        self.board.unlink()
        self.assertEqual(["".join(run[0] for run in row) for row in ask("list")["rows"]], ["No board yet · e makes board.md"])


class FleetPart(unittest.TestCase):
    def test_3b_turning_between_status_and_board_while_one_is_read_gives_each_its_own_lines(self):
        done = subprocess.run(["node", "-e", FLEET_SCRIPT, str(HOST)], capture_output=True, text=True, timeout=60)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(json.loads(done.stdout), {
            "BOARD>STATUS": {"asked": ["board", "status"], "head": [["STATUS lines"]]},
            "STATUS>BOARD": {"asked": ["status", "board"], "head": [["BOARD lines"]]},
            "STATUS>STATUS": {"asked": ["status"], "head": [["STATUS lines"]]}})      # (one popup: asked once, as before)


class Notices(RealPrompt, Folder):
    def setUp(self):
        RealPrompt.setUp(self)
        Folder.setUp(self)
        self.board.write_text("# 메모판\n\n## 하는 중\n- 판 시안\n\n## 할 것\n- 옛 일\n", encoding="utf-8")

    def save(self, text, stewards=STEWARDS, ends=None, opened=None):
        """The person's `e`: the board opened (a copy of it made beside it), the copy edited, then saved."""
        steward, ends = self.steward, ends or Ends({B: "draft"})
        opened = opened or self.op({"step": "open"})
        Path(opened["copy"]).write_text(text, encoding="utf-8")
        with mock.patch.object(steward, "_from_name", lambda harness, sid: "board"), \
                mock.patch.object(steward, "_prompt_codex_native_owner", lambda sid: None), \
                mock.patch.object(steward, "_prompt_codex_owner_conflict", lambda sid: False), \
                mock.patch.object(steward, "_herdr_prompt", side_effect=AssertionError("no window input")), \
                mock.patch.object(steward, "_read_screen", side_effect=AssertionError("no window screen is read")), \
                mock.patch.object(steward.peer_obligations, "ensure_normal_runner"), \
                mock.patch.object(self.peer, "deliver_pending_codex", side_effect=ends.codex), \
                mock.patch.object(session_shell, "exact_binding", side_effect=ends.binding), \
                mock.patch.object(session_shell, "control", side_effect=ends.control):
            return self.op({"step": "save", "sign": opened["sign"], "copy": opened["copy"]}, stewards), ends

    def pending(self):
        return {row["to"]["session_id"]: row["text"] for row in self.peer._pending_rows(ref="board-panel")}

    def test_4_a_save_tells_each_steward_once_the_changed_lines_alone(self):
        answer, ends = self.save("# 메모판\n\n## 하는 중\n- 판 시안\n\n## 할 것\n- 새 일\n")
        self.assertEqual({k: answer[k] for k in ("ok", "changed", "stewards", "lost")}, {"ok": True, "changed": 2, "stewards": 3, "lost": False})
        self.assertEqual(self.board.read_text(encoding="utf-8"), "# 메모판\n\n## 하는 중\n- 판 시안\n\n## 할 것\n- 새 일\n")
        rows = [row for row in self.peer._pending_rows(ref="board-panel")]
        self.assertEqual(sorted((row["to"]["harness"], row["to"]["session_id"]) for row in rows), sorted(STEWARDS))
        body = "[Board] The person edited the project board in the panel (%s). Changed lines:\n- - 옛 일\n+ - 새 일" % self.board
        for row in rows:
            self.assertTrue(row["text"].startswith(body + "\n\n(peer-from: claude "), row["text"])
            self.assertNotIn("판 시안", row["text"])        # an unchanged line is not told
        # Each harness's own carrier: Claude idle and empty takes it at once, OpenCode waits for its plugin
        # (no window status, screen or input), Codex's thread queue.
        self.assertEqual([asked[1] for asked in ends.asked if asked[0] == A], ["status", "inject"])
        self.assertEqual([asked[1] for asked in ends.asked if asked[0] == B], [])
        self.assertEqual(len(ends.queued), 1)
        self.assertEqual(list((self.root / ".runtime" / "board-copies").iterdir()), [])      # (the saved copy is gone)
        # A changed line is one whatever it reads: a rule `---` taken out alone, `-- …` taken out, `++ …` put in.
        self.assertEqual(session_board.changed_lines("-- 메모\n- a\n", "- a\n++ 추가\n"), ["- -- 메모", "+ ++ 추가"])
        self.board.write_text("# 메모판\n\n---\n- 일\n", encoding="utf-8")
        answer, _ends = self.save("# 메모판\n\n- 일\n")
        self.assertEqual({k: answer[k] for k in ("ok", "changed", "stewards")}, {"ok": True, "changed": 1, "stewards": 3})
        told = [row["text"] for row in self.peer._pending_rows(ref="board-panel") if "Changed lines:\n- ---\n" in row["text"]]
        self.assertEqual(len(told), 3)
        # Blank lines alone tell no one, and the answer still says how many stewards there are.
        before = len(list(self.peer._pending_rows(ref="board-panel")))
        answer, _ends = self.save("# 메모판\n\n\n- 일\n")
        self.assertEqual({k: answer[k] for k in ("ok", "changed", "stewards")}, {"ok": True, "changed": 0, "stewards": 3})
        self.assertEqual(len(list(self.peer._pending_rows(ref="board-panel"))), before)

    def test_5_no_steward_is_said_and_nothing_is_sent(self):
        answer, _ends = self.save("# 메모판\n- 하나 더\n", stewards=())
        self.assertEqual((answer["ok"], answer["stewards"]), (True, 0))
        self.assertEqual(self.pending(), {})

    def test_6_a_board_changed_meanwhile_is_not_overwritten(self):
        opened = self.op({"step": "open"})
        self.board.write_text("# 메모판\n- 에이전트가 고침\n", encoding="utf-8")         # an agent's edit after the panel read it
        answer, _ends = self.save("# 메모판\n- 사람이 고침\n", opened=opened)
        self.assertEqual((answer["ok"], answer["reason"], answer["copy"]), (False, "changed", opened["copy"]))
        self.assertEqual(self.board.read_text(encoding="utf-8"), "# 메모판\n- 에이전트가 고침\n")
        self.assertEqual(self.pending(), {})
        # The person's text stays in its copy beside the board (under the root's runtime folder), and the popup names it.
        self.assertEqual(Path(opened["copy"]).read_text(encoding="utf-8"), "# 메모판\n- 사람이 고침\n")
        self.assertEqual(Path(opened["copy"]).parent, self.root / ".runtime" / "board-copies")
        rows = ["".join(text for text, _key in row) for row in session_board.doc_rows(str(self.root), 120)]
        self.assertEqual(rows[-1], "1 copy(ies) of your edit not saved · newest: .runtime/board-copies/" + Path(opened["copy"]).name)
        # An agent's edit while the person's text is being written, right before it replaces the board: not overwritten either.
        Path(opened["copy"]).unlink()
        opened = self.op({"step": "open"})
        real = session_board.tempfile.mkstemp

        def agent_meanwhile(*args, **kwargs):
            made = real(*args, **kwargs)
            self.board.write_text("# 메모판\n- 에이전트가 방금\n", encoding="utf-8")
            return made
        with mock.patch.object(session_board.tempfile, "mkstemp", agent_meanwhile):
            answer, _ends = self.save("# 메모판\n- 사람\n", opened=opened)
        self.assertEqual((answer["ok"], answer["reason"]), (False, "changed"))
        self.assertEqual(self.board.read_text(encoding="utf-8"), "# 메모판\n- 에이전트가 방금\n")
        self.assertEqual(sorted(p.name for p in self.root.iterdir()), [".runtime", "board.md"])     # (no temporary file left)
        # A board deleted meanwhile, and one made meanwhile where there was none, are changes too.
        opened = self.op({"step": "open"})
        self.board.unlink()
        self.assertEqual(self.save("x\n", opened=opened)[0]["reason"], "changed")
        self.assertFalse(self.board.exists())
        # A copy the backend did not make is not read.
        stray = self.root / "elsewhere.md"
        stray.write_text("x\n", encoding="utf-8")
        self.assertEqual(self.op({"step": "save", "sign": "", "copy": str(stray)})["reason"], "invalid-board")

    def test_7_an_agents_edit_redraws_the_panel_and_tells_no_one(self):
        with mock.patch.object(session_status, "_campaign_folders", lambda *a: []), \
                mock.patch.object(session_status.project_status, "collect", lambda *a: {}):
            view = session_status.read(str(self.cwd))
        self.assertIn(str(self.board), view["watch"])            # the panel's file watch (no poller) has the board
        first = session_status.panel_lists(str(self.cwd), view, {})["board"]
        self.assertEqual((first["has_doc"], first["total"]), (True, 2))
        self.assertEqual(session_status.panel_lists(str(self.cwd), view, {"board": first["sign"]})["board"], {"same": True})
        self.board.write_text("# 메모판\n- 판 시안\n- 에이전트가 더함\n- 하나 더\n", encoding="utf-8")
        os.utime(self.board, (1_900_000_000, 1_900_000_000))
        again = session_status.panel_lists(str(self.cwd), view, {"board": first["sign"]})["board"]
        self.assertEqual((again["has_doc"], again["total"]), (True, 3))
        self.assertEqual(self.pending(), {})
        # The host: the watch event's read draws the new BOARD part and reads its open popup again.
        done = subprocess.run(["node", "-e", HOST_SCRIPT, str(HOST)], input=json.dumps({"first": first, "again": again}),
                              capture_output=True, text=True, timeout=60)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(json.loads(done.stdout), {"before": 2, "after": 3, "asked": ["status", "status"], "have": first["sign"], "tables": 1})


FLEET_SCRIPT = r"""
const fs=require('node:fs'),vm=require('node:vm');
const source=fs.readFileSync(process.argv[1],'utf8');
const cut=(from,to)=>{const a=source.indexOf(from),b=source.indexOf(to,a);if(a<0||b<a)throw new Error(from);return source.slice(a,b);};
const host=()=>{const c={asked:[],answers:[],table:null,statusGeneration:1,rows:40,expanded:false,height:()=>20,panelView:{popupRoom:()=>30},
  statusRoutes:()=>[],statusHeld:()=>null,process:{cwd:()=>'/p'},queueDisplay(){},keepStatus(){},statusListing:()=>false,tableParts:r=>r.rows,
  readAction(extra){c.asked.push(extra.kind);return new Promise(done=>c.answers.push(done));}};
  vm.createContext(c);vm.runInContext(cut('const POPUP_KIND=','const tableKind')+cut('let fleetAsking=false','// The NOW popup')+';this.set=t=>{table=t};',c);return c;};
const popup=kind=>({kind,loaded:true,listing:null,doc:[['d']],width:60,scroll:0});
const settle=()=>new Promise(done=>setTimeout(done,20));
(async()=>{
  const out={};
  // The popup the person turned to while the other's lines were read gets its own: BOARD then STATUS, STATUS then BOARD, the same twice.
  for(const [first,then] of [['BOARD','STATUS'],['STATUS','BOARD'],['STATUS','STATUS']]){
    const c=host(),a=popup(first),b=then===first?a:popup(then);
    c.set(a);c.askFleet();c.set(b);c.askFleet();
    c.answers.shift()({ok:true,rows:[[first+' lines']]});await settle();
    if(c.answers.length){c.answers.shift()({ok:true,rows:[[then+' lines']]});await settle();}
    out[first+'>'+then]={asked:c.asked,head:b.head};
  }
  process.stdout.write(JSON.stringify(out));
})().catch(e=>{console.error(e);process.exit(1);});
"""


HOST_SCRIPT = r"""
const fs=require('node:fs'),vm=require('node:vm'),path=require('node:path');
const source=fs.readFileSync(process.argv[1],'utf8'),input=JSON.parse(fs.readFileSync(0,'utf8'));
const cut=(from,to)=>{const a=source.indexOf(from),b=source.indexOf(to,a);if(a<0||b<a)throw new Error(from);return source.slice(a,b);};
const c={asked:[],answers:[],tables:0,path,process:{cwd:()=>'/p'},selection:1,panelModel:{routes:[]},table:null,
  readAction(extra,op){c.asked.push({op,...extra});return new Promise(done=>c.answers.push(done));},
  observeFiles:()=>false,queueProjection(){},queueDisplay(){},askTable(){c.tables++;}};
vm.createContext(c);vm.runInContext(cut("const listed=","const tableKind")+cut('let statusValue=null','// At a projection')+';this.get=()=>({panelModel,panelLists});',c);
const status={word:'STATUS',has_doc:false,title:'STATUS',path:'',slot:'',watch:['/p/.agent_reports/board.md']};
(async()=>{
  c.askStatus();c.answers.shift()({ok:true,status,lists:{status:{sign:null,items:[],total:0},backlog:{sign:null,has_doc:false,items:[],total:0},board:input.first}});
  await new Promise(r=>setTimeout(r,20));const before=c.get().panelModel.board_doc.total;
  c.table={kind:'BOARD'};c.askStatus(true);const have=c.asked.at(-1).have.board;
  c.answers.shift()({ok:true,status,lists:{status:{same:true},backlog:{same:true},board:input.again}});
  await new Promise(r=>setTimeout(r,20));
  process.stdout.write(JSON.stringify({before,after:c.get().panelModel.board_doc.total,asked:c.asked.map(a=>a.op),have,tables:c.tables}));
})().catch(e=>{console.error(e);process.exit(1);});
"""


if __name__ == "__main__":
    unittest.main()
