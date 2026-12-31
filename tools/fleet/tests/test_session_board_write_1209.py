"""The memo board's writing path (12-09, sian SIAN-PANEL-BOARD-SKIM-1209, part 2).

The person: "하팅에 보드 작성의 규칙이나 UI도 근본적으로 그렇게 쓸수 밖에 없에 고치게끔 … 기억에 의존하면 또 이렇게 하겠지 뭐." Whoever
writes the board meets its rule where they write:

1. the line edits (``session_board.add_line`` / ``drop_line`` / the popup's change): one line changed and every other byte kept; an add
   goes to its part's end, the first part, a new part at the board's end, or a new board made from the template; the bytes replaced
   are kept in one copy;
2. an item is pointed at by its key (its part, its line as written and its order among the same lines there) and its line as
   written, checked again on the board read right before the write: gone or changed meanwhile, nothing is written (two lines of
   the same words and other links stay two lines); another line changed meanwhile is no conflict, and the same line twice in a part is told by its order;
3. the rule line: a new board carries it; a board without it gets it on top the first time a line edit writes it (once); reading
   never writes, and no drawing shows it;
4. ``hearting run board``: the board as the person sees it, with the panel's counts; ``add`` refuses past 60 cells (Korean and wide
   characters counted as the board counts them; exactly 60 is taken), a line break and a link the popup would not open, and says
   when a part goes past five; ``done`` removes nothing for more than one match or none; exit codes 0 / 1 / 2;
5. two writes at once (two commands; a command and the person's `e` save): neither one's words are lost without a word;

Every file is in a ``TemporaryDirectory``; the command runs as a process with ``AGENT_ARTIFACT_ROOT`` naming the fixture root. No
real board, session, window or card is touched.
"""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../../run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
import fcntl
import hashlib
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[3]
for _path in (str(ROOT / "tools"), str(ROOT / "utilities")):
    if _path not in sys.path:
        sys.path.insert(0, _path)

from fleet import session_board, session_status  # noqa: E402
import session_shell  # noqa: E402

BOARD_PY = ROOT / "utilities" / "board.py"
ME = "00000000-0000-4000-8000-0000000012b9"
HEAD_KO = ("<!-- 메모판: 훑어보는 판입니다. 칸(## ) 아래 한 줄 항목(- )만 씁니다. 한 줄 60칸, 칸마다 5개. 자세한 것은 줄 끝에 [›](파일). "
           "쓰기: hearting run board -->")
OLD = ("# 메모판\n\n사용자와 에이전트가 함께 고치는 메모입니다.\n\n## 마감\n- 12-12 중간 발표\n- 12-19 전환\n\n"
       "## 사용자 차례\n- 실패 312건 [›](reports/options.md)\n- 같은 줄\n  자세한 줄\n- 같은 줄\n\n## 정한 것\n* 평가는 A · B\n")


def change_line(root, key, raw, more, words, link=None, cwd=None):
    """The popup's `change` (``_change_line``): the item pointed at by its key, line and detail lines."""
    return session_board._change_line(root, {"key": key, "raw": raw, "more": more}, words, link, cwd, False)


def rows_of(text):
    return [line for line in text.splitlines()]


class Folder(unittest.TestCase):
    """A project (a git checkout) with its artifact root and one report a link may name."""

    def setUp(self):
        scratch = tempfile.TemporaryDirectory(prefix="sbw-")
        self.addCleanup(scratch.cleanup)
        self.top = Path(scratch.name).resolve()
        self.cwd = self.top / "repo"
        (self.cwd / ".git").mkdir(parents=True)
        self.root = self.cwd / ".agent_reports"
        (self.root / "reports").mkdir(parents=True)
        (self.root / "reports" / "options.md").write_text("# options\n", encoding="utf-8")
        self.board = self.root / "board.md"
        self.backup = self.root / ".runtime" / "board.md.bak"
        lang = mock.patch.dict(os.environ, {"FLEET_NOW_LANG": "ko"})
        lang.start()
        self.addCleanup(lang.stop)
        patch = mock.patch.object(session_status, "_root", lambda cwd, now: str(self.root) if Path(cwd) == self.cwd else None)
        patch.start()
        self.addCleanup(patch.stop)

    def write(self, text):
        self.board.write_bytes(text.encode("utf-8"))

    def read(self):
        return self.board.read_bytes().decode("utf-8")

    def item(self, part, words, nth=1):
        """``(key, raw, more)`` of the ``nth`` item of ``part`` whose words are ``words``, as read now (what the popup and the command
        point at a line with: its key, and its line as written and detail lines to check again right before the write)."""
        parts = session_board.read_parts(str(self.root))
        found = [item for p in parts if p["name"] == part for item in p["items"] if item["text"] == words][nth - 1]
        return found["key"], found["raw"], found["more"]

    def run_board(self, *args, lang="ko"):
        env = {**os.environ, "AGENT_ARTIFACT_ROOT": str(self.root), "FLEET_NOW_LANG": lang}
        return subprocess.run([sys.executable, str(BOARD_PY), *args], cwd=self.cwd, env=env, capture_output=True, text=True, timeout=60)

    def popup(self, columns):
        with mock.patch.object(session_shell, "_popup_view_model", side_effect=AssertionError("no Fleet collection")):
            return session_shell._panel_popup({"harness": "claude", "sid": ME}, {"kind": "board", "columns": columns, "cwd": str(self.cwd),
                                                                                "routes": [], "part": "list"})


class LineEdits(Folder):
    def test_1_an_add_goes_to_its_part_and_keeps_every_other_byte(self):
        self.write(HEAD_KO + "\n" + OLD)
        before = self.board.read_bytes()
        # Into a part that stands: after its last item and that item's detail lines; nothing else moves.
        added = session_board.add_line(str(self.root), "새 결정", part="정한 것")
        self.assertEqual((added["ok"], added["part"], added["count"], added["made"], added["headed"], added["new_part"]),
                         (True, "정한 것", 2, False, False, False))
        self.assertEqual(self.read(), HEAD_KO + "\n" + OLD + "- 새 결정\n")
        self.assertEqual(self.backup.read_bytes(), before)                     # (the bytes it replaced, one copy)
        self.assertEqual(added["changed"], ["+ - 새 결정"])
        # A part in the middle: the line goes under its last item's detail, before the blank line.
        session_board.add_line(str(self.root), "하나 더", part="사용자 차례")
        self.assertIn("- 같은 줄\n  자세한 줄\n- 같은 줄\n- 하나 더\n\n## 정한 것", self.read())
        # No part named: the first part with a name.
        self.assertEqual(session_board.add_line(str(self.root), "첫 칸으로")["part"], "마감")
        self.assertIn("- 12-19 전환\n- 첫 칸으로\n\n## 사용자 차례", self.read())
        # A part that is not there: made at the board's end.
        made = session_board.add_line(str(self.root), "볼 것 하나", part="볼 것")
        self.assertTrue(made["new_part"])
        self.assertTrue(self.read().endswith("- 새 결정\n\n## 볼 것\n- 볼 것 하나\n"))
        # Only those lines went in: taking them out again gives the first bytes back.
        self.assertEqual(self.backup.read_bytes().decode("utf-8") + "\n## 볼 것\n- 볼 것 하나\n", self.read())
        kept = [line for line in rows_of(self.read()) if line not in ("- 하나 더", "- 첫 칸으로", "- 볼 것 하나", "## 볼 것", "- 새 결정")]
        self.assertEqual(kept[:-1], rows_of((HEAD_KO + "\n" + OLD).rstrip("\n")))

    def test_2_no_board_a_last_line_with_no_break_and_crlf(self):
        # No board: made from the template (the rule on top), then the line in its first part.
        added = session_board.add_line(str(self.root), "12-12 중간 발표")
        self.assertEqual((added["ok"], added["made"], added["part"]), (True, True, "마감"))
        self.assertEqual(self.read(), session_board.template().replace("## 마감\n", "## 마감\n- 12-12 중간 발표\n"))
        self.assertTrue(self.read().startswith(HEAD_KO + "\n# 메모판\n"))
        self.assertFalse(self.backup.exists() and self.backup.read_bytes())    # (nothing was replaced)
        # A last line with no break: the break goes first, the old bytes stay a prefix.
        self.write(HEAD_KO + "\n## 마감\n- 끝 줄")
        session_board.add_line(str(self.root), "다음")
        self.assertEqual(self.read(), HEAD_KO + "\n## 마감\n- 끝 줄\n- 다음\n")
        # A board written with CRLF and bytes that are not UTF-8 keeps them; the new line takes its breaks.
        raw = (HEAD_KO + "\r\n## 마감\r\n- 하나\r\n").encode("utf-8") + b"- \xff\xfe odd\r\n"
        self.board.write_bytes(raw)
        session_board.add_line(str(self.root), "둘")
        self.assertEqual(self.board.read_bytes(), raw + "- 둘\r\n".encode("utf-8"))
        # A byte order mark stays the board's first character when the rule line goes on top.
        self.board.write_bytes("\ufeff## 마감\n- 하나\n".encode("utf-8"))
        self.assertTrue(session_board.add_line(str(self.root), "둘")["headed"])
        self.assertEqual(self.read(), "\ufeff" + HEAD_KO + "\n## 마감\n- 하나\n- 둘\n")

    def test_3_drop_and_change_one_line_by_its_words_and_order(self):
        self.write(HEAD_KO + "\n" + OLD)
        # The same line twice in a part: the second is pointed at by its order; its detail lines go with the first.
        second = self.item("사용자 차례", "같은 줄", 2)
        self.assertEqual(second, (self.item("사용자 차례", "같은 줄")[0] + ":2", "- 같은 줄", []))
        dropped = session_board.drop_line(str(self.root), *second)
        self.assertEqual((dropped["ok"], dropped["part"], dropped["text"]), (True, "사용자 차례", "같은 줄"))
        self.assertEqual(self.read(), HEAD_KO + "\n" + OLD.replace("  자세한 줄\n- 같은 줄\n", "  자세한 줄\n"))
        first = self.item("사용자 차례", "같은 줄")
        session_board.drop_line(str(self.root), *first)
        self.assertEqual(self.read(), HEAD_KO + "\n" + OLD.replace("- 같은 줄\n  자세한 줄\n- 같은 줄\n", ""))
        # A change: the words, the list mark and the line break kept, the link kept unless another or none is given.
        self.write(HEAD_KO + "\n" + OLD.replace("* 평가는 A · B\n", "* 평가는 A · B\r\n"))
        changed = change_line(str(self.root), *self.item("정한 것", "평가는 A · B"), "평가는 A · B · C")
        self.assertEqual((changed["ok"], changed["part"]), (True, "정한 것"))
        self.assertTrue(self.read().endswith("## 정한 것\n* 평가는 A · B · C\r\n"))
        change_line(str(self.root), *self.item("사용자 차례", "실패 312건"), "실패 312건 버릴지", cwd=str(self.cwd))
        self.assertIn("- 실패 312건 버릴지 [›](reports/options.md)\n", self.read())
        change_line(str(self.root), *self.item("사용자 차례", "실패 312건 버릴지"), "실패 312건 버릴지", link="")
        self.assertIn("- 실패 312건 버릴지\n- 같은 줄", self.read())
        # A change past 60 cells is refused as an add is.
        refused = change_line(str(self.root), *self.item("마감", "12-19 전환"), "가" * 31)
        self.assertEqual((refused["ok"], refused["reason"], refused["cells"]), (False, "too-long", 62))

    def test_4_a_line_changed_meanwhile_is_not_written_over_another_line_is_no_conflict(self):
        self.write(HEAD_KO + "\n" + OLD)
        target = self.item("마감", "12-19 전환")
        # Another line changed after the line was read: no conflict, the edit lands on the board as it is now.
        self.write(self.read().replace("- 12-12 중간 발표", "- 12-12 중간 발표 (장소 정함)"))
        self.assertTrue(change_line(str(self.root), *target, "12-20 전환")["ok"])
        self.assertIn("- 12-12 중간 발표 (장소 정함)\n- 12-20 전환\n", self.read())
        # The line itself changed (or went): nothing written, and the answer says so.
        stale = self.item("마감", "12-20 전환")
        self.write(self.read().replace("- 12-20 전환", "- 12-21 전환"))
        before = self.board.read_bytes()
        for answer in (change_line(str(self.root), *stale, "다른 글"), session_board.drop_line(str(self.root), *stale)):
            self.assertEqual((answer["ok"], answer["reason"]), (False, "changed"))
        self.assertEqual(self.board.read_bytes(), before)
        # A write that lands while the new bytes are staged, right before the swap: read again and made over it (an add), or
        # refused (its own line gone); the staged files never stay.
        real = session_board.tempfile.mkstemp
        hits = []

        def meanwhile(*args, **kwargs):
            if not hits:
                hits.append(1)
                self.board.write_bytes(self.board.read_bytes() + "- 사람이 방금\n".encode("utf-8"))
            return real(*args, **kwargs)
        with mock.patch.object(session_board.tempfile, "mkstemp", meanwhile):
            self.assertTrue(session_board.add_line(str(self.root), "명령의 줄", part="정한 것")["ok"])
        self.assertTrue(self.read().endswith("* 평가는 A · B\n- 사람이 방금\n- 명령의 줄\n"))
        hits.clear()
        gone = self.item("정한 것", "명령의 줄")

        def remove_it(*args, **kwargs):
            if not hits:
                hits.append(1)
                self.write(self.read().replace("- 명령의 줄\n", ""))
            return real(*args, **kwargs)
        with mock.patch.object(session_board.tempfile, "mkstemp", remove_it):
            self.assertEqual(session_board.drop_line(str(self.root), *gone)["reason"], "changed")
        self.assertNotIn("명령의 줄", self.read())
        self.assertEqual(sorted(p.name for p in self.root.iterdir()), [".runtime", "board.md", "reports"])
        self.assertEqual(sorted(p.name for p in (self.root / ".runtime").iterdir()), ["board.lock", "board.md.bak"])


    def test_11_the_same_words_with_other_links_are_two_lines_and_the_line_is_checked_before_the_write(self):
        """Two lines of the same words and other links (the review of #2236, 🟡5): the first gone meanwhile, an edit of it writes
        nothing and the second is not taken for it; a key is not trusted alone, its line as written is checked on the board read
        right before the write."""
        for name in ("a.md", "b.md"):
            (self.root / "reports" / name).write_text(name + "\n", encoding="utf-8")
        board = HEAD_KO + "\n## 볼 것\n- 확인 [›](reports/a.md)\n- 확인 [›](reports/b.md)\n- 끝\n"
        self.write(board)
        first, second = session_board.parse(board)[0]["items"][:2]
        self.assertNotEqual(first["key"], second["key"])
        self.write(board.replace("- 확인 [›](reports/a.md)\n", ""))           # (the first line goes, by hand)
        before = self.board.read_bytes()
        for answer in (change_line(str(self.root), first["key"], first["raw"], first["more"], "고친 확인"),
                       session_board.drop_line(str(self.root), first["key"], first["raw"], first["more"])):
            self.assertEqual((answer["ok"], answer["reason"]), (False, "changed"))
        self.assertEqual(self.board.read_bytes(), before)
        # The second, read before the first went, is still itself: its edit writes it alone, its link kept.
        self.assertTrue(change_line(str(self.root), second["key"], second["raw"], second["more"], "확인 B")["ok"])
        self.assertEqual(self.read(), HEAD_KO + "\n## 볼 것\n- 확인 B [›](reports/b.md)\n- 끝\n")
        # A key that names a line written otherwise than the line read: nothing written.
        now = session_board.parse(self.read())[0]["items"][0]
        self.assertEqual(session_board.drop_line(str(self.root), now["key"], second["raw"], [])["reason"], "changed")
        self.assertEqual(session_board.drop_line(str(self.root), now["key"], now["raw"], now["more"])["text"], "확인 B")
        self.assertEqual(self.read(), HEAD_KO + "\n## 볼 것\n- 끝\n")

    def test_12_a_board_that_starts_with_a_byte_order_mark_keeps_it_and_every_other_byte(self):
        board = "\ufeff" + HEAD_KO + "\r\n## 마감\r\n- 하나\r\n- 둘\r\n"
        self.board.write_bytes(board.encode("utf-8"))
        self.assertFalse(session_board.add_line(str(self.root), "셋")["headed"])        # (the rule line after the mark is the board's)
        self.assertEqual(self.board.read_bytes(), (board + "- 셋\r\n").encode("utf-8"))
        session_board.drop_line(str(self.root), *self.item("마감", "하나"))
        change_line(str(self.root), *self.item("마감", "둘"), "둘 고침")
        self.assertEqual(self.board.read_bytes(), ("\ufeff" + HEAD_KO + "\r\n## 마감\r\n- 둘 고침\r\n- 셋\r\n").encode("utf-8"))
        # An item on the first line, right after the mark: its line as read has no mark, and the mark stays the first character.
        self.write("\ufeff- 첫 줄\n" + HEAD_KO + "\n## 마감\n- 하나\n")
        self.assertEqual(self.item("", "첫 줄")[1], "- 첫 줄")
        self.assertTrue(change_line(str(self.root), *self.item("", "첫 줄"), "첫 줄 고침")["ok"])
        self.assertEqual(self.read(), "\ufeff- 첫 줄 고침\n" + HEAD_KO + "\n## 마감\n- 하나\n")
        self.assertTrue(session_board.drop_line(str(self.root), *self.item("", "첫 줄 고침"))["ok"])
        self.assertEqual(self.read(), "\ufeff" + HEAD_KO + "\n## 마감\n- 하나\n")


    def test_14_an_add_goes_after_all_its_part_holds_never_above_a_code_block(self):
        """A part with no item and a code block (or a comment) only: the new line goes after it, so the block is no detail of the
        new line, and taking the new line out again leaves the block (the review of #2239, 🔴2)."""
        board = HEAD_KO + "\n## 명령\n```\npython run.py --all\n```\n\n## 메모\n<!-- 손으로 쓴 메모 -->\n\n## B\n- b1\n"
        self.write(board)
        added = session_board.add_line(str(self.root), "새 줄", part="명령")
        self.assertTrue(added["ok"], added)
        session_board.add_line(str(self.root), "메모 줄", part="메모")
        self.assertEqual(self.read(), board.replace("```\n\n## 메모", "```\n- 새 줄\n\n## 메모").replace("-->\n\n## B", "-->\n- 메모 줄\n\n## B"))
        self.assertEqual(self.item("명령", "새 줄")[2], [])                     # (no detail lines of its own)
        done = self.run_board("done", "새 줄")
        self.assertEqual((done.returncode, done.stdout), (0, "지움 · 명령 · 새 줄\n"))
        self.assertIn("## 명령\n```\npython run.py --all\n```\n\n## 메모", self.read())
        # A part whose last item has a fenced detail: the line goes after the fence, and that item keeps it.
        self.write(HEAD_KO + "\n## A\n- a\n```\nx\n```\n")
        session_board.add_line(str(self.root), "b", part="A")
        self.assertEqual((self.item("A", "a")[2], self.item("A", "b")[2]), (["x"], []))

    def test_15_a_line_edit_writes_only_where_just_that_one_item_changes(self):
        """The invariant (the review of #2239): the board a line edit would write, read by the reading rule, is the board it read with
        only that one item put in, taken out or changed; else nothing is written (`not-read`)."""
        board = HEAD_KO + "\n## A\n- a\n- b\n"
        self.write(board)
        for words in ("**", "``", "[]()"):                     # (words the reading rule reads as no item: the line would go)
            answer = change_line(str(self.root), *self.item("A", "a"), words)
            self.assertEqual((answer["ok"], answer["reason"]), (False, "not-read"), words)
            answer = session_board.add_line(str(self.root), words, part="A")
            self.assertEqual((answer["ok"], answer["reason"]), (False, "not-read"), words)
        self.assertEqual(self.read(), board)
        # The check itself: one item more at its place and nothing else; one item less; one item's line only.
        before = session_board.parse("## A\n- a\n  d\n- b\n")
        self.assertTrue(session_board._only(before, session_board.parse("## A\n- a\n  d\n- b\n- c\n"), 2, "add", line="- c"))
        self.assertFalse(session_board._only(before, session_board.parse("## A\n- a\n- b\n- c\n"), 2, "add", line="- c"))
        self.assertFalse(session_board._only(before, session_board.parse("## A\n- a\n  d\n- b\n- c\n  e\n"), 2, "add", line="- c"))
        self.assertTrue(session_board._only(before, session_board.parse("## A\n- b\n"), 0, "drop"))
        self.assertFalse(session_board._only(before, session_board.parse("## B\n- b\n"), 0, "drop"))
        self.assertTrue(session_board._only(before, session_board.parse("## A\n- x\n  d\n- b\n"), 0, "change", line="- x"))
        self.assertFalse(session_board._only(before, session_board.parse("## A\n- x\n- b\n"), 0, "change", line="- x"))

    def test_16_an_item_is_pointed_at_with_its_detail_lines_too(self):
        """Three lines alike with other detail lines: the second read, the first taken out meanwhile; the edit of the second (its key
        now the third's) finds other detail lines and writes nothing (the review of #2239, 🟡3, probe p2-C)."""
        board = HEAD_KO + "\n## A\n- same\n  d1\n- same\n  d2\n- same\n  d3\n"
        self.write(board)
        second = self.item("A", "same", 2)
        self.assertEqual(second[1:], ("- same", ["  d2"]))
        session_board.drop_line(str(self.root), *self.item("A", "same", 1))
        before = self.board.read_bytes()
        for answer in (session_board.drop_line(str(self.root), *second), change_line(str(self.root), *second, "other")):
            self.assertEqual((answer["ok"], answer["reason"]), (False, "changed"))
        self.assertEqual(self.board.read_bytes(), before)
        self.assertEqual(self.read(), HEAD_KO + "\n## A\n- same\n  d2\n- same\n  d3\n")

    def test_17_a_change_keeps_the_lines_end_as_written(self):
        """a change with ``link`` None keeps the line's end as written: a web address and a picture stay, and a linked file that
        is gone does not stop a change of the words; only a link given is checked (the review of #2239, 🟡5)."""
        board = (HEAD_KO + "\n## A\n- 스펙 [spec](https://example.invalid/s)\n- 그림 ![p](a.png)\n- 사라진 파일 [›](reports/gone.md)\n")
        self.write(board)
        for words, new in (("스펙 spec", "스펙 B"), ("그림 !p", "그림 B"), ("사라진 파일", "사라진 파일 B")):
            answer = change_line(str(self.root), *self.item("A", words), new)
            self.assertTrue(answer["ok"], (words, answer))
        self.assertEqual(self.read(), HEAD_KO + "\n## A\n- 스펙 B [spec](https://example.invalid/s)\n- 그림 B ![p](a.png)\n"
                                                "- 사라진 파일 B [›](reports/gone.md)\n")
        refused = change_line(str(self.root), *self.item("A", "사라진 파일 B"), "새 링크", link="reports/gone.md")
        self.assertEqual((refused["ok"], refused["reason"]), (False, "link"))

    def test_18_a_line_with_bytes_that_are_not_utf8_is_taken_out_and_the_rest_kept(self):
        raw = (HEAD_KO + "\n## A\n- ok\n").encode("utf-8") + b"- bad \xff byte\n- \xfe odd \xc3\n"
        self.board.write_bytes(raw)
        done = self.run_board("done", "bad")
        self.assertEqual((done.returncode, done.stdout), (0, "지움 · A · bad � byte\n"))
        self.assertEqual(self.board.read_bytes(), raw.replace(b"- bad \xff byte\n", b""))
        self.assertTrue(change_line(str(self.root), *self.item("A", "ok"), "좋음")["ok"])
        self.assertEqual(self.board.read_bytes(), raw.replace(b"- bad \xff byte\n", b"").replace(b"- ok\n", "- 좋음\n".encode("utf-8")))


class RuleLine(Folder):
    def test_5_the_rule_line_new_boards_old_boards_once_never_by_reading_never_drawn(self):
        # An older board has no rule line: the first line edit puts it on top, once.
        self.write(OLD)
        for _read in range(2):                                    # (reading writes nothing: the panel, the popup and the command)
            session_board.panel_value(str(self.root))
            self.popup(92)
            session_board.doc_rows(str(self.root), 92)
            self.assertEqual(self.run_board().returncode, 0)
        self.assertEqual(self.read(), OLD)
        self.assertFalse((self.root / ".runtime").exists())
        first = session_board.add_line(str(self.root), "하나")
        self.assertTrue(first["headed"])
        self.assertTrue(self.read().startswith(HEAD_KO + "\n# 메모판\n"))
        second = session_board.drop_line(str(self.root), *self.item("마감", "하나"))
        self.assertFalse(second["headed"])
        self.assertEqual(self.read(), HEAD_KO + "\n" + OLD)
        self.assertEqual(self.read().count("hearting run board"), 1)
        # The command says so; a rule line a person moved or wrote in English is one too.
        self.write(OLD)
        said = self.run_board("add", "둘", "--part", "마감")
        self.assertEqual((said.returncode, said.stdout), (0, "넣음 · 마감 · 판 맨 위에 규칙 한 줄을 넣음\n"))
        self.write(OLD + "<!-- Board: to write: hearting run board -->\n")
        self.assertFalse(session_board.add_line(str(self.root), "셋")["headed"])
        # The rule line is drawn nowhere: not in the popup's list, the document rows, the records tab or the command.
        self.write(HEAD_KO + "\n" + OLD)
        drawn = [str(entry) for entry in self.popup(200)["list"]] + [str(row) for row in session_board.doc_rows(str(self.root), 200)]
        drawn += [str(session_board.panel_value(str(self.root))), self.run_board().stdout]
        self.assertFalse([text for text in drawn if "훑어보는 판" in text or "<!--" in text])
        self.assertEqual(session_board.counts(session_board.parse(HEAD_KO + "\n" + OLD))["items"], 6)


LONG = "가" * 30 + "나"      # 62 cells


def busy_board():
    lines = ["# 메모판", "", "## 한 것"] + ["- %d %s" % (n, "긴 글 " * 14) for n in range(7)] + ["", "## 할 것", "- 하나", "- " + LONG]
    lines += ["", "## 볼 것"] + ["- 결과 %d [›](reports/options.md)" % n for n in range(6)]
    return "\n".join(lines) + "\n"


class Command(Folder):
    def test_6_the_view_is_the_board_the_person_sees_with_the_panels_counts(self):
        missing = self.run_board()
        self.assertEqual(missing.returncode, 0)
        self.assertEqual(missing.stdout.splitlines()[0], "메모판이 아직 없습니다: %s" % self.board)
        self.assertIn('hearting run board add "<한 줄>"', missing.stdout)
        self.assertFalse(self.board.exists())
        self.write(busy_board())
        shown = self.run_board()
        self.assertEqual((shown.returncode, shown.stderr), (0, ""))
        lines = shown.stdout.splitlines()
        tally = session_board.counts(session_board.parse(busy_board()))
        self.assertEqual(lines[0], "! 넘친 줄 %d · 숨은 항목 %d · 한 줄 60칸 · 칸마다 5개" % (tally["over"], tally["hidden"]))
        self.assertEqual((tally["over"], tally["hidden"]), (8, 3))
        # The same rows as the panel's list but for where an item is cut (60 cells here, the popup's width there).
        popup = [row for entry in self.popup(120)["list"] if entry.get("when") != "open"
                 for row in ("".join(run[0] for run in r).rstrip() for r in entry["rows"])]
        self.assertEqual([line for line in lines[:len(popup)] if not line.startswith("  · ")], [row for row in popup if not row.startswith("  · ")])
        self.assertIn("  +2 더 ▸", lines)
        self.assertIn("  · " + "가" * 29 + "…", lines)                        # (62 cells: cut at 60)
        self.assertTrue(any(line.startswith("  · 결과 0") for line in lines))                    # (a link item: its words, no mark past the 60 cells (12-18))
        self.assertTrue(all(session_board.cells(line) <= 66 for line in lines[:len(popup)]))
        self.assertEqual(lines[-2:], ['규칙: 칸(## ) 아래 한 줄 항목(- ) · 한 줄 60칸 · 칸마다 5개 · 자세한 것은 --link 파일 · 더하기 add "<한 줄>" '
                                      '[--part 칸] · 지우기 done "<줄 앞부분>"', "파일: %s" % self.board])
        # The person's language: English where it is declared.
        self.assertEqual(self.run_board(lang="en").stdout.splitlines()[0], "! lines over 8 · hidden items 3 · one line 60 cells · 5 a part")

    def test_7_add_refuses_past_60_cells_a_break_and_a_link_it_cannot_open(self):
        self.write(HEAD_KO + "\n" + OLD)
        before = self.board.read_bytes()
        for words, cells in ((LONG, 62), ("Ａ" * 31, 62), ("a" * 59 + "가", 61), ("a" * 61, 61)):
            refused = self.run_board("add", words)
            self.assertEqual((refused.returncode, refused.stdout),
                             (1, "%d칸입니다. 60칸으로 줄이고 자세한 것은 --link 파일로. 쓰지 않음\n" % cells), words)
        for words in ("첫 줄\n둘째 줄", "  "):
            self.assertEqual(self.run_board("add", words).stdout, "글 한 줄만 받습니다(비었거나 줄바꿈이 있음). 쓰지 않음\n")
        outside = self.top / "outside.md"
        outside.write_text("x\n", encoding="utf-8")
        (self.root / "reports" / "through").symlink_to(self.top)
        for link in (str(outside), "../../outside.md", "reports/missing.md", "reports/through/outside.md", "reports/a b.md"):
            refused = self.run_board("add", "자세한 것", "--link", link)
            self.assertEqual(refused.returncode, 1, link)
            self.assertTrue(refused.stdout.startswith("링크를 열 수 없습니다: "), refused.stdout)
        self.assertEqual(self.board.read_bytes(), before)                     # (nothing refused was written)
        self.assertFalse(self.backup.exists())
        # Exactly 60 cells, Korean or wide, is taken; a link the popup opens is written at the line's end.
        for words in ("가" * 30, "Ａ" * 30, "a" * 60):
            self.assertEqual(self.run_board("add", words, "--part", "정한 것").returncode, 0, words)
        taken = self.run_board("add", "선택지 표", "--part", "사용자 차례", "--link", "reports/options.md")
        self.assertEqual((taken.returncode, taken.stdout), (0, "넣음 · 사용자 차례\n"))
        self.assertIn("- 같은 줄\n- 선택지 표 [›](reports/options.md)\n", self.read())
        # A usage error is 2 (argparse), as any command's.
        self.assertEqual(self.run_board("move", "x").returncode, 2)
        self.assertEqual(self.run_board("add").returncode, 2)

    def test_8_a_part_past_five_is_said_and_done_takes_one_line_or_none(self):
        self.write(HEAD_KO + "\n" + OLD)
        for n in range(2):
            self.assertEqual(self.run_board("add", "차례 %d" % n, "--part", "사용자 차례").stdout, "넣음 · 사용자 차례\n")
        sixth = self.run_board("add", "차례 여섯째", "--part", "사용자 차례")
        self.assertEqual((sixth.returncode, sixth.stdout), (0, "넣음 · 사용자 차례 · 칸 '사용자 차례' 6/5 · 1개는 판에서 숨음\n"))
        # More than one line starts so: nothing removed, the candidates shown.
        before = self.board.read_bytes()
        many = self.run_board("done", "차례")
        self.assertEqual(many.returncode, 1)
        self.assertEqual(many.stdout.splitlines(), ["줄 앞부분 '차례'에 맞는 줄이 3개입니다. 지우지 않음 · 더 긴 앞부분이나 --part 칸으로 하나만 가리키세요:",
                                                    "  사용자 차례 · 차례 0", "  사용자 차례 · 차례 1", "  사용자 차례 · 차례 여섯째"])
        none = self.run_board("done", "없는 줄")
        self.assertEqual((none.returncode, none.stdout), (1, "줄 앞부분 '없는 줄'에 맞는 줄이 없습니다. 지우지 않음\n"))
        self.assertEqual(self.run_board("done", "12-12", "--part", "정한 것").returncode, 1)     # (only under that part)
        self.assertEqual(self.board.read_bytes(), before)
        # One line: removed, and only it. The words in full win over longer lines that start the same.
        gone = self.run_board("done", "차례 여섯")
        self.assertEqual((gone.returncode, gone.stdout), (0, "지움 · 사용자 차례 · 차례 여섯째\n"))
        self.assertEqual(self.board.read_bytes(), before.replace("- 차례 여섯째\n".encode("utf-8"), b""))
        self.write(self.read() + "- 차례 1의 뒤\n")
        self.assertEqual(self.run_board("done", "차례 1").stdout, "지움 · 사용자 차례 · 차례 1\n")
        # The same line twice: more than one, nothing removed.
        self.assertEqual(self.run_board("done", "같은 줄").returncode, 1)


    def test_13_a_link_the_command_writes_reads_back_as_the_same_link(self):
        """``--link`` with parentheses or blanks in its path (the reading rule of #2238: ``_tail_link`` and ``_DESTINATION``): the line
        written reads back as that link, and the popup opens it."""
        self.write(HEAD_KO + "\n## 볼 것\n")
        names = ["표(1).md", "a b.md", "c (2) d.md", "deep/x y/z.md"]
        for name in names:
            (self.root / "reports" / name).parent.mkdir(parents=True, exist_ok=True)
            (self.root / "reports" / name).write_text("내용 " + name + "\n", encoding="utf-8")
            link = "reports/" + name + ("#part" if name.startswith("deep") else "")
            taken = self.run_board("add", "자료 " + name, "--link", link)
            self.assertEqual((taken.returncode, taken.stdout), (0, "넣음 · 볼 것\n"), name)
        self.assertIn("- 자료 a b.md [›](<reports/a b.md>)\n", self.read())
        self.assertIn("- 자료 표(1).md [›](reports/표(1).md)\n", self.read())
        items = session_board.parse(self.read())[0]["items"]
        self.assertEqual([item["link"] for item in items], ["reports/" + name for name in names])
        for item, name in zip(items, names):
            rows, reason, _link = session_board.link_rows(str(self.root), str(self.cwd), item["key"], 80)
            self.assertEqual(reason, "", name)
            self.assertIn("내용 " + name, ["".join(run[0] for run in row) for row in rows])
        # A path the reading rule cannot read back as a link (a parenthesis left open) is refused, nothing written.
        (self.root / "reports" / "odd(.md").write_text("x\n", encoding="utf-8")
        before = self.board.read_bytes()
        refused = self.run_board("add", "열린 괄호", "--link", "reports/odd(.md")
        self.assertEqual((refused.returncode, refused.stdout.startswith("링크를 열 수 없습니다: ")), (1, True))
        self.assertEqual(self.board.read_bytes(), before)


    def test_19_control_characters_are_refused_in_words_and_part_names(self):
        """C0 and C1 controls (ESC, BEL, DEL, a tab), the direction controls and U+FEFF are refused, in the words and in ``--part``;
        ZWNJ and ZWJ are taken (the review of #2239, 🔴1)."""
        self.write(HEAD_KO + "\n" + OLD)
        before = self.board.read_bytes()
        for char in ("\x1b", "\x07", "\x7f", "\t", "\x9b", "؜", "‎", "‏", "‪", "‮", "⁦", "⁩", "﻿"):
            refused = self.run_board("add", "앞" + char + "뒤")
            self.assertEqual((refused.returncode, refused.stdout),
                             (1, "제어 문자(U+%04X)는 판에 쓰지 않습니다. 쓰지 않음\n" % ord(char)), repr(char))
        refused = self.run_board("add", "칸 이름", "--part", "새\x1b[2J칸")
        self.assertEqual((refused.returncode, refused.stdout), (1, "제어 문자(U+001B)는 판에 쓰지 않습니다. 쓰지 않음\n"))
        self.assertEqual(self.board.read_bytes(), before)
        answer = change_line(str(self.root), *self.item("마감", "12-19 전환"), "12-19\x1b[31m 전환")
        self.assertEqual((answer["ok"], answer["reason"], answer["char"]), (False, "control", "U+001B"))
        self.assertEqual(session_board.refused_char("\x00"), "U+0000")
        for words in ("가족 \U0001F468‍\U0001F469‍\U0001F467", "می‌خواهم"):
            self.assertEqual(self.run_board("add", words, "--part", "정한 것").returncode, 0, words)
        self.assertIn("- 가족 \U0001F468‍\U0001F469‍\U0001F467\n- می‌خواهم\n", self.read())

    def test_20_done_says_the_detail_lines_that_went_with_the_line(self):
        self.write(HEAD_KO + "\n## A\n- a1\n- a2\n  detail\n\n```\nfence\n```\n- a3\n")
        gone = self.run_board("done", "a2")
        self.assertEqual((gone.returncode, gone.stdout), (0, "지움 · A · a2 · 딸린 5줄도\n"))
        self.assertEqual(self.read(), HEAD_KO + "\n## A\n- a1\n- a3\n")
        answer = session_board.drop_line(str(self.root), *self.item("A", "a1"))
        self.assertEqual((answer["removed"], answer["text"]), (1, "a1"))
        self.assertEqual(self.run_board("done", "a3").stdout, "지움 · A · a3\n")

    def test_21_a_board_that_cannot_be_written_is_said_so(self):
        """`.runtime` that cannot be made (a file there): the command and the person's save say the board could not be written, not
        that it could not be read (the review of #2239, 🟡4); the person's save under a held lock says busy."""
        self.write(HEAD_KO + "\n" + OLD)
        (self.root / ".runtime").write_text("not a folder\n", encoding="utf-8")
        failed = self.run_board("add", "못 씀")
        self.assertEqual((failed.returncode, failed.stdout),
                         (1, "메모판을 쓰지 못함: %s (디스크와 .runtime 폴더를 보세요). 쓰지 않음\n" % self.board))
        sign = hashlib.sha256(self.board.read_bytes()).hexdigest()
        self.assertEqual(session_board.save_board(str(self.root), sign, "x\n")["reason"], "board-unwritten")
        self.assertEqual(self.read(), HEAD_KO + "\n" + OLD)


class TwoWrites(Folder):
    def test_9_two_writes_at_once_lose_no_ones_words(self):
        self.write(HEAD_KO + "\n" + OLD)
        # Commands at once: every line lands.
        runs = [subprocess.Popen([sys.executable, str(BOARD_PY), "add", "동시 %d" % n, "--part", "정한 것"], cwd=self.cwd,
                                 env={**os.environ, "AGENT_ARTIFACT_ROOT": str(self.root)}, stdout=subprocess.PIPE, text=True)
                for n in range(6)]
        self.assertEqual([run.wait(timeout=60) for run in runs], [0] * 6)
        for run in runs:
            run.stdout.close()
        self.assertEqual(sorted(line for line in rows_of(self.read()) if line.startswith("- 동시")), ["- 동시 %d" % n for n in range(6)])
        # The person opened the board with `e`, a command wrote meanwhile: the save says `changed`, their text stays in its copy.
        opened = session_shell._panel_board({"harness": "claude", "sid": ME}, {"cwd": str(self.cwd), "step": "open"})
        self.assertEqual(self.run_board("add", "명령이 먼저", "--part", "마감").returncode, 0)
        Path(opened["copy"]).write_text(opened["text"] + "- 사람의 글\n", encoding="utf-8")
        with mock.patch("fleet.session_panel.board_stewards", lambda cwd: []):
            saved = session_shell._panel_board({"harness": "claude", "sid": ME}, {"cwd": str(self.cwd), "step": "save",
                                                                                 "sign": opened["sign"], "copy": opened["copy"]})
        self.assertEqual((saved["ok"], saved["reason"]), (False, "changed"))
        self.assertIn("- 명령이 먼저\n", self.read())
        self.assertTrue(Path(opened["copy"]).read_text(encoding="utf-8").endswith("- 사람의 글\n"))
        # The person's save and a command hold the same lock: one waits for the other, then reads what the other wrote.
        lock_path = self.root / session_board.LOCK
        with mock.patch.object(session_board, "LOCK_WAIT", 20.0):
            for first in ("command", "person"):
                sign = hashlib.sha256(self.board.read_bytes()).hexdigest()
                answers = {}
                with open(lock_path, "a") as lock:
                    fcntl.flock(lock, fcntl.LOCK_EX)
                    if first == "command":       # (the lock is the command's: the person's save waits, then finds the board changed)
                        late = threading.Thread(target=lambda: answers.update(saved=session_board.save_board(str(self.root), sign, "x\n")))
                    else:                        # (the lock is the person's save: the command waits, then adds to the saved text)
                        late = threading.Thread(target=lambda: answers.update(saved=session_board.add_line(str(self.root), "기다린 명령")))
                    late.start()
                    time.sleep(0.3)
                    self.assertTrue(late.is_alive())                       # (waiting on the lock)
                    self.write(self.read() + ("- 명령이 쓴 줄\n" if first == "command" else "- 사람이 저장한 줄\n"))
                    fcntl.flock(lock, fcntl.LOCK_UN)
                late.join(timeout=30)
                if first == "command":
                    self.assertEqual((answers["saved"]["ok"], answers["saved"]["reason"]), (False, "changed"))
                    self.assertTrue(self.read().endswith("- 명령이 쓴 줄\n"))
                else:
                    self.assertTrue(answers["saved"]["ok"])
                    self.assertIn("- 사람이 저장한 줄\n", self.read())
                    self.assertIn("- 기다린 명령\n", self.read())
        # A lock held past the wait: nothing written, and the command says so.
        with mock.patch.object(session_board, "LOCK_WAIT", 0.2), open(lock_path, "a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            before = self.board.read_bytes()
            self.assertEqual(session_board.add_line(str(self.root), "못 씀")["reason"], "busy")
            self.assertEqual(session_board.save_board(str(self.root), hashlib.sha256(before).hexdigest(), "y\n")["reason"], "busy")
            self.assertEqual(self.board.read_bytes(), before)


if __name__ == "__main__":
    unittest.main()
