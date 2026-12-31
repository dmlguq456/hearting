"""The memo board's line keys in the panel popup (12-10, sian SIAN-PANEL-BOARD-SKIM-1209 §3.6 · §4.3, part 3).

The person: "그리고 편집도 여전히 좀 번거롭고 말이야." A line is put in, changed, taken out or put back from the BOARD popup, one line a
write, through the backend's ``board`` operation's ``line`` step, which is the command's own line edits (one lock, read again right before
the write, one copy, 60 cells, the characters refused):

1. ``a`` goes right under the chosen item (after its detail lines), at a part's end from its head, at the first part's end from the summary
   lines, into a board made from the template where there is none; it meets no conflict (an anchor gone: its part's end; a part gone: a new
   part at the board's end);
2. ``c`` writes the item's words anew and keeps its end (a link, a label, a picture), its detail lines and its list mark;
3. ``x`` takes the item and the lines the reading rule gives it out; ``u`` undoes the last of the three, the board back byte for byte
   where it was not changed since (a line taken out back where it stood);
4. a conflict is only that line changed (nothing written, the words kept); another line changed is none, an undo the same;
5. the review of #2239's four: a surrogate with no pair is refused (never an error, no byte written), ``x`` and ``done`` leave a comment,
   a title, a rule and a Setext underline between an item and its detail lines, ``c`` is filled with the words as written (a character
   changed is the one byte changed), and the command says a read as a read and a line break in ``--part`` as a line break;
6. each write tells each steward once, by its own harness's carrier; no steward, a conflict or a refusal tells no one;
7. the host's input line (its real functions in a ``vm``, the backend's real answers): letters, the caret, the 60 cells counted as the
   backend counts them, a UTF-8 character split across reads, a paste, other keys that leak nowhere, Esc, a board read again behind it, a
   long old line, the terminal's cursor at the caret; the STATUS and BACKLOG popups unchanged.

Every file is in a ``TemporaryDirectory``; no window, harness, model, session or real board is touched.
"""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../../run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
import fcntl
import hashlib
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[3]
for _path in (str(ROOT / "tools"), str(ROOT / "utilities"), str(Path(__file__).resolve().parent)):
    if _path not in sys.path:
        sys.path.insert(0, _path)

from fleet import session_board, session_panel, session_status  # noqa: E402
import session_shell  # noqa: E402
from test_steward_panel_notify_1207 import A, B, C, Ends, RealPrompt  # noqa: E402

BOARD_PY = ROOT / "utilities" / "board.py"
ME = "00000000-0000-4000-8000-0000000012c1"
STEWARDS = [("claude", A), ("opencode", B), ("codex", C)]
HEAD = ("<!-- 메모판: 훑어보는 판입니다. 칸(## ) 아래 한 줄 항목(- )만 씁니다. 한 줄 60칸, 칸마다 5개. 자세한 것은 줄 끝에 [›](파일). "
        "쓰기: hearting run board -->\n")
# The sian's board written by its rule (§3.1, §4.2): made-up words, no real project.
RULE = HEAD + """# 메모판

## 마감
- 12-12 중간 발표
- 12-19 색인 v3 서비스 전환

## 사용자 차례
- 실패 312건을 버릴지 다시 돌릴지 [›](reports/options.md)
- 재순위 small · base 중 하나 고르기 [›](reports/rerank.md)
- 평가셋 B 공개 여부

## 정한 것
- 평가는 평가셋 A · B 둘 다 본다
- 색인은 v3 설정으로만 짓는다
- 실패 문서는 따로 모으고 빌드는 계속한다
- 지연은 배치 32 · 1 둘 다 잰다

## 볼 것
- 평가 A 결과 [›](reports/eval-a.md)
- 평가 B 결과 [›](reports/eval-b.md)
- 색인 v3 경위 [›](reports/index-v3.md)
"""
OLD = HEAD + "# 메모판\n\n## 마감\n- A\n  a 자세한 줄\n- B\n\n## 차례\n- C\n"


def change_line(root, key, raw, more, words, link=None, cwd=None):
    """The popup's `change` (``_change_line``): the item pointed at by its key, line and detail lines."""
    return session_board._change_line(root, {"key": key, "raw": raw, "more": more}, words, link, cwd, False)


class Folder(unittest.TestCase):
    """A project (a git checkout) with its artifact root and the reports a link may name."""

    def setUp(self):
        scratch = tempfile.TemporaryDirectory(prefix="sbl-")
        self.addCleanup(scratch.cleanup)
        self.cwd = Path(scratch.name).resolve() / "repo"
        (self.cwd / ".git").mkdir(parents=True)
        self.root = self.cwd / ".agent_reports"
        (self.root / "reports").mkdir(parents=True)
        for name in ("options", "rerank", "eval-a", "eval-b", "index-v3"):
            (self.root / "reports" / (name + ".md")).write_text("# %s\n" % name, encoding="utf-8")
        self.board = self.root / "board.md"
        for patch in (mock.patch.dict(os.environ, {"FLEET_NOW_LANG": "ko"}), mock.patch.dict(session_board._UNDO, clear=True),
                      mock.patch.object(session_status, "_root", lambda cwd, now: str(self.root) if Path(cwd) == self.cwd else None)):
            patch.start()
            self.addCleanup(patch.stop)

    def write(self, text):
        self.board.write_bytes(text.encode("utf-8") if isinstance(text, str) else text)

    def read(self):
        return self.board.read_bytes().decode("utf-8")

    def found(self, part, words, nth=1):
        parts = session_board.read_parts(str(self.root))
        return [item for p in parts if p["name"] == part for item in p["items"] if item["text"] == words][nth - 1]

    def item(self, part, words, nth=1):
        """The popup's pointer at an item as it reads now: ``{key, check}`` (its list entry's key and ``check``)."""
        found = self.found(part, words, nth)
        entry = next(e for e in session_board.board_entries(session_board.read_parts(str(self.root)), 92) if e.get("key") == found["key"])
        return {"key": found["key"], "check": entry.get("check", "")}

    def part(self, name):
        found = next(p for p in session_board.read_parts(str(self.root)) if p["name"] == name)
        return {"id": found["id"], "name": name}

    def line(self, line, stewards=()):
        """The popup's ``line`` step through the backend's ``board`` operation."""
        with mock.patch.object(session_panel, "board_stewards", lambda cwd: list(stewards)):
            return session_shell._panel_board({"harness": "claude", "sid": ME}, {"cwd": str(self.cwd), "step": "line", "line": line})

    def fill(self, anchor):
        """What `c` fills its input line with, asked as it opens (``open``)."""
        return self.line({"op": "open", "anchor": anchor})

    def run_board(self, *args):
        env = {**os.environ, "AGENT_ARTIFACT_ROOT": str(self.root), "FLEET_NOW_LANG": "ko"}
        return subprocess.run([sys.executable, str(BOARD_PY), *args], cwd=self.cwd, env=env, capture_output=True, text=True, timeout=60)


class LineStep(Folder):
    def test_1_a_goes_under_the_chosen_line_or_at_a_parts_end(self):
        self.write(OLD)
        # Under an item: after its detail lines (the new line takes no one's), its key chosen in the answer.
        added = self.line({"op": "add", "anchor": self.item("마감", "A"), "part": self.part("마감"), "text": "새 줄"})
        self.assertEqual((added["ok"], added["what"], added["part"], added["index"], added["note"]), (True, "add", "마감", 1, "넣음 · 마감"))
        self.assertEqual(self.read(), OLD.replace("  a 자세한 줄\n", "  a 자세한 줄\n- 새 줄\n"))
        self.assertEqual(session_board.find(session_board.read_parts(str(self.root)), added["key"])["text"], "새 줄")
        # On a part's head (its id and name, no item): that part's end.
        self.write(OLD)
        self.assertTrue(self.line({"op": "add", "part": self.part("차례"), "text": "차례 끝"})["ok"])
        self.assertEqual(self.read(), OLD + "- 차례 끝\n")
        # From the summary lines, the rule or the line over the board (nothing chosen): the first part's end.
        self.write(OLD)
        self.assertEqual(self.line({"op": "add", "anchor": None, "part": None, "text": "첫 칸 끝"})["part"], "마감")
        self.assertEqual(self.read(), OLD.replace("- B\n", "- B\n- 첫 칸 끝\n"))
        # An anchor gone or changed meanwhile is no conflict: the line goes to its part's end.
        self.write(OLD)
        stale = self.item("마감", "A")
        self.write(OLD.replace("- A\n", "- A 고침\n"))
        answer = self.line({"op": "add", "anchor": stale, "part": self.part("마감"), "text": "그래도 넣음"})
        self.assertEqual((answer["ok"], answer["part"]), (True, "마감"))
        self.assertEqual(self.read(), OLD.replace("- A\n", "- A 고침\n").replace("- B\n", "- B\n- 그래도 넣음\n"))
        # A part gone (an id the board no longer has): the line goes nowhere else (12-11, the review of #2242 B 🟡1: `test_37`).
        before = self.board.read_bytes()
        answer = self.line({"op": "add", "part": {"id": "gone"}, "text": "칸 없는 줄"})
        self.assertEqual((answer["ok"], answer["reason"]), (False, "changed"))
        self.assertEqual(self.board.read_bytes(), before)
        # No board: made from the template first, the line in its first part.
        self.board.unlink()
        made = self.line({"op": "add", "text": "12-12 중간 발표"})
        self.assertEqual((made["ok"], made["made"], made["part"]), (True, True, "마감"))
        self.assertEqual(self.read(), session_board.template().replace("## 마감\n", "## 마감\n- 12-12 중간 발표\n"))

    def test_2_c_writes_the_words_anew_and_keeps_its_end_detail_and_mark(self):
        board = HEAD + ("## 칸\n- 링크 줄 [›](reports/options.md)\n  자세한 줄\n  ```\n  code\n  ```\n* 별 항목\n1. 번호 항목\n"
                        "맨 줄 글도 항목\n- 라벨 줄 [표](reports/eval-a.md)\n")
        self.write(board)
        for words, new in (("링크 줄", "링크 줄 고침"), ("별 항목", "별 항목 고침"), ("번호 항목", "번호 항목 고침"), ("맨 줄 글도 항목", "맨 줄 글 고침"),
                           ("라벨 줄 표", "라벨 고침")):
            item = self.item("칸", words)
            self.assertEqual(self.fill(item)["words"], words.replace(" 표", ""))
            answer = self.line({"op": "change", "anchor": item, "text": new})
            self.assertEqual((answer["ok"], answer["note"]), (True, "고침 · 칸"), words)
        self.assertEqual(self.read(), HEAD + ("## 칸\n- 링크 줄 고침 [›](reports/options.md)\n  자세한 줄\n  ```\n  code\n  ```\n* 별 항목 고침\n"
                                              "1. 번호 항목 고침\n맨 줄 글 고침\n- 라벨 고침 [표](reports/eval-a.md)\n"))
        # (the label stays once: the item now reads `라벨 고침 표`)
        self.assertEqual([i["text"] for i in session_board.read_parts(str(self.root))[0]["items"]][-1], "라벨 고침 표")

    def test_3_x_takes_the_item_out_with_its_detail_lines(self):
        board = HEAD + "## 칸\n- 하나\n  자세한 줄\n\n```\nfence\n```\n- 둘\n"
        self.write(board)
        answer = self.line({"op": "drop", "anchor": self.item("칸", "하나")})
        self.assertEqual((answer["ok"], answer["removed"], answer["note"]), (True, 6, "끝냄: 하나 · 딸린 5줄도 · u 되돌림"))
        self.assertEqual(self.read(), HEAD + "## 칸\n- 둘\n")

    def test_4_u_undoes_each_the_board_back_byte_for_byte(self):
        for op in ("add", "change", "drop"):
            self.write(OLD)
            item = self.item("마감", "A")
            line = {"add": {"op": "add", "anchor": item, "part": self.part("마감"), "text": "더한 줄"},
                    "change": {"op": "change", "anchor": item, "text": "A 고침"}, "drop": {"op": "drop", "anchor": item}}[op]
            done = self.line(line)
            self.assertNotEqual(self.read(), OLD, op)
            undone = self.line({"op": "undo"})
            self.assertEqual((undone["ok"], undone["what"], undone["note"]), (True, "undo", "되돌림 · 마감"), op)
            self.assertEqual(self.read(), OLD, op)
        # `x` then `u`: the item stands again where it stood, chosen again (its key, its index in its part).
        self.write(OLD)
        done = self.line({"op": "drop", "anchor": self.item("마감", "A")})
        undone = self.line({"op": "undo"})
        self.assertEqual((undone["index"], session_board.find(session_board.read_parts(str(self.root)), undone["key"])["text"]), (0, "A"))
        # A board with no rule line: the first edit puts it on top, its undo takes it off again (the first bytes).
        bare = OLD[len(HEAD):]
        for op in ("add", "drop"):
            self.write(bare)
            done = self.line({"op": "drop", "anchor": self.item("마감", "B")} if op == "drop" else {"op": "add", "text": "더함"})
            self.assertTrue(done["headed"] and self.read().startswith(HEAD), op)
            self.line({"op": "undo"})
            self.assertEqual(self.read(), bare, op)

    def test_5_a_conflict_is_only_that_line_changed(self):
        self.write(OLD)
        a, b = self.item("마감", "A"), self.item("마감", "B")
        # That line changed meanwhile: nothing written, the popup says so.
        self.write(OLD.replace("- A\n", "- A 다른 세션\n"))
        before = self.board.read_bytes()
        for line, note in (({"op": "change", "anchor": a, "text": "A 고침"}, "그 줄이 그 사이 바뀜 · 다시 읽음 · Enter는 새 줄로 넣음 · Esc 그만"),
                           ({"op": "drop", "anchor": a}, "그 줄이 그 사이 바뀜 · 다시 읽음")):
            answer = self.line(line)
            self.assertEqual((answer["ok"], answer["reason"], answer["note"]), (False, "changed", note))
            self.assertEqual(self.board.read_bytes(), before)
        # Another line changed meanwhile: no conflict.
        answer = self.line({"op": "change", "anchor": b, "text": "B 고침"})
        self.assertTrue(answer["ok"])
        self.assertEqual(self.read(), OLD.replace("- A\n", "- A 다른 세션\n").replace("- B\n", "- B 고침\n"))
        # An undo of a line changed since: nothing written.
        self.write(self.read().replace("- B 고침\n", "- B 또 고침\n"))
        before = self.board.read_bytes()
        self.assertEqual(self.line({"op": "undo"})["reason"], "changed")
        self.assertEqual(self.board.read_bytes(), before)
        # An undo of `x` on a board changed since (another line): back right under the item before it, with its detail lines.
        self.write(OLD)
        done = self.line({"op": "drop", "anchor": self.item("마감", "B")})
        self.write(self.read().replace("- C\n", "- C 다른 세션\n"))
        self.assertTrue(self.line({"op": "undo"})["ok"])
        self.assertEqual(self.read(), OLD.replace("- C\n", "- C 다른 세션\n"))
        # The item before it gone: at its part's end; its part gone: a new part of its name at the board's end.
        self.write(OLD)
        done = self.line({"op": "drop", "anchor": self.item("마감", "A")})
        self.write(self.read().replace("- B\n", ""))
        self.line({"op": "undo"})
        self.assertEqual(self.read(), OLD.replace("- A\n  a 자세한 줄\n- B\n", "- A\n  a 자세한 줄\n"))
        self.write(OLD)
        done = self.line({"op": "drop", "anchor": self.item("차례", "C")})
        self.write(self.read().replace("\n## 차례\n", "\n"))
        self.assertTrue(self.line({"op": "undo"})["ok"])
        self.assertEqual(self.read(), OLD)
        # The first item of its part, its part still there: before the part's first item.
        self.write(OLD)
        done = self.line({"op": "drop", "anchor": self.item("마감", "A")})
        self.write(self.read().replace("- C\n", "- C 다른 세션\n"))
        self.line({"op": "undo"})
        self.assertEqual(self.read(), OLD.replace("- C\n", "- C 다른 세션\n"))

    def test_6_two_lines_of_the_same_words_in_a_part(self):
        board = HEAD + "## 칸\n- 같은 줄\n- 같은 줄\n- 끝\n"
        self.write(board)
        second = self.item("칸", "같은 줄", 2)
        self.assertTrue(second["key"].endswith(":2"))
        self.assertTrue(self.line({"op": "change", "anchor": second, "text": "둘째 고침"})["ok"])
        self.assertEqual(self.read(), HEAD + "## 칸\n- 같은 줄\n- 둘째 고침\n- 끝\n")
        self.write(board)
        self.assertTrue(self.line({"op": "drop", "anchor": self.item("칸", "같은 줄", 2)})["ok"])
        self.assertEqual(self.read(), HEAD + "## 칸\n- 같은 줄\n- 끝\n")

    def test_7_sixty_cells(self):
        self.write(OLD)
        before = self.board.read_bytes()
        for line in ({"op": "add", "text": "가" * 30 + "a"}, {"op": "change", "anchor": self.item("마감", "A"), "text": "가" * 30 + "a"}):
            answer = self.line(line)
            self.assertEqual((answer["ok"], answer["reason"], answer["cells"]), (False, "too-long", 61))
            self.assertEqual(answer["note"], "61칸입니다. 60칸으로 줄이고 자세한 것은 --link 파일로. 쓰지 않음")     # (the command's own line)
            self.assertEqual(self.board.read_bytes(), before)
        self.assertTrue(self.line({"op": "add", "text": "가" * 30})["ok"])
        self.assertTrue(self.line({"op": "change", "anchor": self.item("마감", "A"), "text": "나" * 29 + "ab"})["ok"])

    def test_8_every_other_byte_kept(self):
        board = "﻿".encode() + (HEAD + "## 칸\r\n- 하나\r\n- 둘 ").encode().replace(b"\n", b"\r\n").replace(b"\r\r\n", b"\r\n") + b"\xff\xfe\r\n- \xc3\r\n- \xec\x9c\xbc \xe2\x80"
        self.write(board)
        for line in ({"op": "add", "anchor": self.item("칸", "하나"), "part": self.part("칸"), "text": "새"},
                     {"op": "change", "anchor": self.item("칸", "하나"), "text": "하나 고침"}, {"op": "drop", "anchor": self.item("칸", "하나")}):
            self.write(board)
            done = self.line(line)
            self.assertTrue(done["ok"], line)
            after = self.board.read_bytes()
            self.assertTrue(after.startswith(b"\xef\xbb\xbf<!--") and after.endswith(b"\r\n- \xc3\r\n- \xec\x9c\xbc \xe2\x80"), line)
            self.assertIn(b"- \xeb\x91\x98 \xff\xfe\r\n", after)
            self.line({"op": "undo"})
            self.assertEqual(self.board.read_bytes(), board, line)
            json.dumps(done, ensure_ascii=False).encode("utf-8")        # (an answer the host reads: no byte that is not UTF-8 in it)

    def test_9_a_board_that_cannot_be_written(self):
        self.write(OLD)
        before = self.board.read_bytes()
        (self.root / ".runtime").write_text("not a folder\n", encoding="utf-8")
        answer = self.line({"op": "add", "text": "못 씀"})
        self.assertEqual((answer["ok"], answer["reason"]), (False, "board-unwritten"))
        self.assertEqual(answer["note"], "메모판을 쓰지 못함: %s (디스크와 .runtime 폴더를 보세요). 쓰지 않음" % self.board)
        (self.root / ".runtime").unlink()
        (self.root / ".runtime").mkdir()
        with mock.patch.object(session_board, "LOCK_WAIT", 0.2), open(self.root / session_board.LOCK, "a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            answer = self.line({"op": "change", "anchor": self.item("마감", "A"), "text": "못 씀"})
        self.assertEqual((answer["ok"], answer["reason"], answer["note"]), (False, "busy", "다른 쓰기가 판을 쥐고 있거나 판이 계속 바뀝니다. 쓰지 않음"))
        self.assertEqual(self.board.read_bytes(), before)
        # (whatever else the step is sent is answered, never raised)
        for line in (None, 3, {"op": "move"}, {"op": "change", "anchor": "x"}, {"op": "drop", "anchor": {"key": 1}},
                     {"op": "undo", "undo": "{"}, {"op": "undo", "undo": json.dumps({"op": "add", "sign": "x", "patch": [[0, 99, []]]})},
                     {"op": "add", "text": ["a"]}, {"op": "add", "text": 7}):
            answer = self.line(line)
            self.assertFalse(answer["ok"], line)
            self.assertTrue(answer["note"], line)
        self.assertEqual(self.board.read_bytes(), before)


class ReviewOf2239(Folder):
    def test_10_a_surrogate_with_no_pair_is_refused_as_a_control(self):
        """(가) Words from JSON may hold a surrogate with no pair: refused (`control`), no error out, the board's bytes as they were."""
        self.write(OLD)
        before = self.board.read_bytes()
        a = self.item("마감", "A")
        for raw in ('{"op":"add","text":"\\ud800"}', '{"op":"add","text":"ok \\udfff","part":{"id":"\\udfff"}}',
                    '{"op":"change","anchor":%s,"text":"new\\udcff"}' % json.dumps(a), '{"op":"add","text":"a\\ud83d"}'):
            answer = session_shell._panel_board({"harness": "claude", "sid": ME},
                                                {"cwd": str(self.cwd), "step": "line", "line": json.loads(raw)})
            self.assertEqual((answer["ok"], answer["reason"]), (False, "control"), raw)
            self.assertTrue(answer["note"].startswith("제어 문자(U+D"), raw)
            json.dumps(answer, ensure_ascii=False).encode("utf-8")
            self.assertEqual(self.board.read_bytes(), before, raw)
        self.assertEqual((session_board.refused_char("\ud800"), session_board.refused_char("a\udcffb")), ("U+D800", "U+DCFF"))
        self.assertEqual(session_board.add_line(str(self.root), "\ud800")["reason"], "control")
        self.assertEqual(session_board.add_line(str(self.root), "ok", part="\udfff 칸")["reason"], "control")   # (the command's part name)
        # A pointer holding one answers as an item that is not there: nothing written, no error.
        for anchor in ({"key": "i:\ud800", "check": ""}, {"key": a["key"], "check": "\udcff"}):
            answer = self.line({"op": "change", "anchor": anchor, "text": "x"})
            self.assertEqual((answer["ok"], answer["reason"]), (False, "changed"))
            json.dumps(answer, ensure_ascii=False).encode("utf-8")
        raw = self.found("마감", "A")
        self.assertEqual(change_line(str(self.root), raw["key"], raw["raw"], raw["more"], "new\udcff")["reason"], "control")
        self.assertEqual(self.board.read_bytes(), before)
        # An emoji (a pair), ZWJ and ZWNJ stay taken.
        self.assertIsNone(session_board.refused_char("가족 \U0001F468‍\U0001F469‍\U0001F467 ‌"))

    def test_11_x_and_done_leave_what_is_no_ones_between_an_item_and_its_detail(self):
        """(나) A comment (one line or several, a blank line in it), a `#` title, a rule and a Setext underline between an item and its
        detail lines stay; what the reading rule gives the item (its line, indented lines, a fenced block, the blank lines among them)
        goes; the count said is the lines taken out; `u` gives the first bytes back."""
        board = HEAD + ("## 칸\n- 앞\n- A\n<!-- 주석 -->\n# 제목\n---\n  a1\n<!--\n여러 줄\n\n-->\n===\n\n  a2\n```\nfence\n\n```\n"
                        "- 뒤\n")
        kept = HEAD + "## 칸\n- 앞\n<!-- 주석 -->\n# 제목\n---\n<!--\n여러 줄\n\n-->\n===\n- 뒤\n"
        self.write(board)
        answer = self.line({"op": "drop", "anchor": self.item("칸", "A")})
        self.assertEqual((answer["ok"], answer["removed"], answer["note"]), (True, 8, "끝냄: A · 딸린 7줄도 · u 되돌림"))
        self.assertEqual(self.read(), kept)
        self.line({"op": "undo"})
        self.assertEqual(self.read(), board)
        done = self.run_board("done", "A")
        self.assertEqual((done.returncode, done.stdout), (0, "지움 · 칸 · A · 딸린 7줄도\n"))
        self.assertEqual(self.read(), kept)

    def test_12_c_fills_the_words_as_written_and_one_character_changed_is_one(self):
        """(다) The input line is filled with the line's words as written (no Markdown read away, the end it keeps left out); a
        character changed there is the only byte changed, a label is never doubled."""
        lines = ["- **굵게** 쓴 글 [말](reports/options.md)", "- 줄 안 [링크](reports/options.md) 뒤에 글", "- 자동 <https://example.invalid/a> 글",
                 "- 그림 끝 글 ![그림](reports/p.png)", "- 웹 끝 글 [spec](https://example.invalid/s)", "* 별표  두 칸 [›](reports/options.md)  ",
                 "- 붙은글[말](reports/options.md)"]
        board = HEAD + "## 칸\n" + "\n".join(lines) + "\n"
        fills = ["**굵게** 쓴 글", "줄 안 [링크](reports/options.md) 뒤에 글", "자동 <https://example.invalid/a> 글", "그림 끝 글", "웹 끝 글", "별표  두 칸", "붙은글"]
        ends = [{"text": " 말", "cells": 3}, None, None, {"text": " !그림", "cells": 6}, {"text": " spec", "cells": 5}, None, {"text": " 말", "cells": 3}]
        self.write(board)
        expected = board
        for n, (line, fill, end) in enumerate(zip(lines, fills, ends)):
            item = next(i for i in session_board.read_parts(str(self.root))[0]["items"] if i["line"] == n + 2)
            anchor = {"key": item["key"], "check": ""}
            opened = self.fill(anchor)
            self.assertEqual((opened["words"], opened.get("end")), (fill, end), line)
            new = fill.replace("글", "말", 1) if "글" in fill else fill.replace("칸", "줄")
            answer = self.line({"op": "change", "anchor": anchor, "text": new})
            self.assertTrue(answer["ok"], line)
            expected = expected.replace(line, line.replace(fill, new))
            self.assertEqual(self.read(), expected, line)       # (that one character the only byte changed, every other as it was)
        texts = [i["text"] for i in session_board.read_parts(str(self.root))[0]["items"]]
        self.assertEqual(texts[0], "굵게 쓴 말 말")
        self.assertEqual(texts[4], "웹 끝 말 spec")

    def test_13_the_command_says_a_read_as_a_read_and_a_line_break_in_a_part_as_one(self):
        """(라) A board that could not be read while it is shown says so (never "could not write"); `--part` with a line break is
        answered as a line break in the words is."""
        import board as command
        self.write(OLD)
        with mock.patch.object(command, "_root", lambda: str(self.root)), mock.patch.object(command.os, "stat", side_effect=OSError("gone")), \
                mock.patch("sys.stdout", new_callable=__import__("io").StringIO) as out:
            self.assertEqual(command.main([]), 1)
        self.assertEqual(out.getvalue(), "메모판을 읽지 못함: %s (gone)\n" % self.board)
        with mock.patch.object(command, "_root", lambda: str(self.root)), mock.patch.object(command, "view", side_effect=OSError("io")), \
                mock.patch("sys.stdout", new_callable=__import__("io").StringIO) as out:
            self.assertEqual(command.main([]), 1)
        self.assertTrue(out.getvalue().startswith("메모판을 읽지 못함: "))
        before = self.board.read_bytes()
        refused = self.run_board("add", "칸 이름", "--part", "새\n칸")
        self.assertEqual((refused.returncode, refused.stdout), (1, "글 한 줄만 받습니다(비었거나 줄바꿈이 있음). 쓰지 않음\n"))
        self.assertEqual(self.board.read_bytes(), before)


class Fix1(Folder):
    """The review of #2242 (12-10, RV-PR2242-1119): the undo is the backend's own; the list carries no line; the same words; bytes that
    are not UTF-8; a tab."""

    def test_26_no_undo_comes_from_the_host_and_a_big_one_is_undone(self):
        """(1) The review's forged records (a line outside the item, a control, 0xFF, a surrogate; sign right or wrong) change nothing:
        `u` carries no record and undoes only this backend's own last edit. A backend started anew has none. An item with 40 KiB of detail
        lines comes back whole."""
        base = HEAD + "## A\n- a1\n<!-- keep me -->\n- a2\n\n## B\n- b1\n"
        sign = session_board._sign(base)
        lines = base.splitlines(keepends=True)
        cmt = lines.index("<!-- keep me -->\n")
        a1, a2 = (session_board.find(session_board.parse(base), self.item_key(base, words)) for words in ("a1", "a2"))
        forged = [{"op": "add", "sign": sign, "text": "", "part": "A", "item": [a2["key"], a2["raw"], []], "patch": [[cmt, cmt + 2, ["<!-- \x1b]0;pwn\x07 -->\n"]]]},
                  {"op": "add", "sign": sign, "text": "", "part": "A", "item": [a2["key"], a2["raw"], []], "patch": [[0, 1, []], [cmt, cmt + 2, []]]},
                  {"op": "change", "sign": "0", "text": "", "part": "A", "item": [a1["key"], a1["raw"], []], "patch": [], "line": "- a1\x1b[2J\x07"},
                  {"op": "change", "sign": "0", "text": "", "part": "A", "item": [a1["key"], a1["raw"], []], "patch": [], "line": "- a1\udcff"},
                  {"op": "change", "sign": "0", "text": "", "part": "A", "item": [a1["key"], a1["raw"], []], "patch": [], "line": "- a1\ud800"}]
        for record in forged:
            self.write(base)
            answer = self.line({"op": "undo", "undo": json.dumps(record)})
            self.assertEqual((answer["ok"], answer["reason"], answer["note"]), (False, "no-undo", "되돌릴 것이 없음"))
            self.assertEqual(self.read(), base)
            # After a real edit, a record sent along changes nothing of what `u` does: the edit alone is undone, to the first bytes.
            done = self.line({"op": "add", "text": "더한 줄"})
            self.assertNotIn("undo", done)                                    # (no undo leaves the backend)
            self.assertTrue(self.line({"op": "undo", "undo": json.dumps(record)})["ok"])
            self.assertEqual(self.read(), base)
        # A backend started anew (this one's memory gone): nothing to undo, nothing written.
        self.line({"op": "drop", "anchor": self.item("A", "a1")})
        after = self.board.read_bytes()
        session_board._UNDO.clear()
        self.assertEqual(self.line({"op": "undo"})["reason"], "no-undo")
        self.assertEqual(self.board.read_bytes(), after)
        # 40 KiB of detail lines: `x` then `u` (nothing of it travels: the request is the step's name).
        big = HEAD + "## A\n- 큰 항목\n```\n" + "".join("자세한 줄 %05d %s\n" % (n, "x" * 40) for n in range(760)) + "```\n- 뒤\n"
        self.assertGreater(len(big.encode()), 40 * 1024)
        self.write(big)
        done = self.line({"op": "drop", "anchor": self.item("A", "큰 항목")})
        self.assertEqual((done["ok"], done["removed"]), (True, 763))
        self.assertTrue(self.line({"op": "undo"})["ok"])
        self.assertEqual(self.read(), big)

    def item_key(self, board, words):
        return next(i["key"] for p in session_board.parse(board) for i in p["items"] if i["text"] == words)

    def test_27_the_four_heavy_boards_list_as_on_main(self):
        """(2) The list carries no line of the board (a part's head key, an item's key, its detail lines' digest where it has them): the
        review's four boards near 48 KiB still list at 92, 100 and 196 cells, and `measure` rides past the weighing."""
        def fill(unit, limit=session_board.TEXT_LIMIT - 200):
            out, n = HEAD, 0
            while True:
                piece = ("\n## 칸 %d\n" % n if n % 5 == 0 else "") + unit(n)
                if len((out + piece).encode()) > limit:
                    return out
                out, n = out + piece, n + 1
        shapes = {"ko13": lambda n: "- 가나다라마바사아자차가나다 %d\n" % n, "ko20-link": lambda n: "- " + "가나다라마바사아자차" * 2 + " %d [›](reports/options.md)\n" % n,
                  "ko20": lambda n: "- " + "가나다라마바사아자차" * 2 + " %d\n" % n, "ascii60": lambda n: "- " + "abcdefghij" * 6 + " %d\n" % n}
        for tag, unit in shapes.items():
            self.write(fill(unit))
            for columns in (92, 100, 196):
                with mock.patch.object(session_shell, "_popup_view_model", side_effect=AssertionError("no Fleet collection")):
                    answer = session_shell._panel_popup({"harness": "claude", "sid": ME}, {"kind": "board", "columns": columns, "cwd": str(self.cwd),
                                                                                         "routes": [], "part": "list", "measure": True})
                self.assertIn("list", answer, (tag, columns))
                self.assertEqual(sorted(answer["measure"]), ["cells", "refuse", "wide", "zero"])
                weight = len(json.dumps({"id": 0, **{k: v for k, v in answer.items() if k != "measure"}}, ensure_ascii=False).encode())
                self.assertLessEqual(weight, session_shell.BACKLOG_ANSWER_BYTES, (tag, columns))
                self.assertTrue(all(set(e) <= {"rows", "key", "group", "when", "text", "more", "link", "check", "alt"} for e in answer["list"]))
        # An item with detail lines carries their digest, one without carries nothing more.
        self.write(OLD)
        entries = session_board.board_entries(session_board.read_parts(str(self.root)), 92)
        self.assertEqual([e.get("check") for e in entries if str(e.get("key", "")).startswith("i:")],
                         [session_board._check(["  a 자세한 줄"]), None, None])

    def test_28_a_line_of_the_same_words_put_in_meanwhile(self):
        """(3) Another session puts a line of the same words in the same part meanwhile: `u` of `a` or `c` cannot tell which is its own
        and writes nothing (`changed`); `c` and `x` on a line whose same words grew in number are refused as well."""
        for op in ("add", "change"):
            self.write(OLD)
            done = self.line({"op": "add", "anchor": self.item("마감", "A"), "text": "같은 줄"} if op == "add" else
                             {"op": "change", "anchor": self.item("마감", "B"), "text": "같은 줄"})
            self.assertTrue(done["ok"])
            self.write(self.read().replace("## 마감\n", "## 마감\n- 같은 줄\n"))     # (above it, the same words)
            before = self.board.read_bytes()
            answer = self.line({"op": "undo"})
            self.assertEqual((answer["ok"], answer["reason"], answer["note"]), (False, "changed", "그 줄이 그 사이 바뀜 · 다시 읽음"), op)
            self.assertEqual(self.board.read_bytes(), before, op)
        # Undone where nothing came between: the line is its own.
        self.write(OLD)
        self.line({"op": "change", "anchor": self.item("마감", "B"), "text": "같은 줄"})
        self.assertTrue(self.line({"op": "undo"})["ok"])
        self.assertEqual(self.read(), OLD)

    def test_29_a_line_with_bytes_that_are_not_utf8(self):
        """(5) `c` does not open on such a line (`e` edits it whole), nor writes it; `x` and its `u` keep every byte."""
        board = HEAD.encode() + "## 칸\n- 좋은 줄\n- 깨진 \xff 줄\n- 끝\n".encode("utf-8", "surrogateescape").replace(b"\xc3\xbf", b"\xff")
        self.write(board)
        bad = self.item("칸", "깨진 � 줄")
        answer = self.line({"op": "open", "anchor": bad})
        self.assertEqual((answer["ok"], answer["reason"], answer["note"]), (False, "bytes", "이 줄에는 UTF-8이 아닌 바이트가 있어 c로 고치지 않음 · e로 통째로 고치세요"))
        answer = self.line({"op": "change", "anchor": bad, "text": "깨진 ? 줄"})
        self.assertEqual((answer["ok"], answer["reason"]), (False, "bytes"))
        self.assertEqual(self.board.read_bytes(), board)
        self.assertEqual(self.fill(self.item("칸", "좋은 줄"))["words"], "좋은 줄")
        self.assertTrue(self.line({"op": "drop", "anchor": bad})["ok"])
        self.assertEqual(self.board.read_bytes(), board.replace(b"- \xea\xb9\xa8\xec\xa7\x84 \xff \xec\xa4\x84\n", b""))
        self.assertTrue(self.line({"op": "undo"})["ok"])
        self.assertEqual(self.board.read_bytes(), board)

    def test_30_a_line_with_a_tab_in_it(self):
        """(8) `c` fills a tab as one blank, so the words it fills can be written."""
        self.write(HEAD + "## 칸\n- 탭이\t든 줄\n")
        anchor = self.item("칸", "탭이 든 줄")
        self.assertEqual(self.fill(anchor)["words"], "탭이 든 줄")
        self.assertTrue(self.line({"op": "change", "anchor": anchor, "text": "탭이 든 줄 고침"})["ok"])
        self.assertEqual(self.read(), HEAD + "## 칸\n- 탭이 든 줄 고침\n")


class Fix2(Folder):
    """The closing review of #2242 (B, 12-11): `u` of `x` beside a line of the same words; the list's line keys past its weighing; a part
    gone meanwhile."""

    def test_35_x_then_u_beside_a_line_of_the_same_words(self):
        """The item before the one taken out has the same words: `u` puts it back where it stood, the board unchanged or changed since."""
        for board, nth in ((HEAD + "## C\n- 같은\n- 같은\n- 끝\n\n## D\n- d1\n", 2), (HEAD + "## C\n- 같은\n- 같은\n- 같은\n- 끝\n\n## D\n- d1\n", 3),
                           (HEAD + "## C\n- 같은\n  자세히\n- 같은\n  자세히\n- 끝\n\n## D\n- d1\n", 2)):
            self.write(board)
            self.assertTrue(self.line({"op": "drop", "anchor": self.item("C", "같은", nth)})["ok"])
            undone = self.line({"op": "undo"})
            self.assertEqual((undone["ok"], undone["note"]), (True, "되돌림 · C"), board)
            self.assertEqual(self.read(), board)                               # (unchanged since: the first bytes)
            self.assertTrue(self.line({"op": "drop", "anchor": self.item("C", "같은", nth)})["ok"])
            self.write(self.read().replace("- d1\n", "- d1 다른 세션\n"))
            self.assertTrue(self.line({"op": "undo"})["ok"], board)
            self.assertEqual(self.read(), board.replace("- d1\n", "- d1 다른 세션\n"))   # (changed since: back where it stood, not at the end)

    def fill(self, unit, every=5):
        out, n = HEAD, 0
        while True:
            piece = ("\n## 칸 %d\n" % n if n % every == 0 else "") + unit(n)
            if len((out + piece).encode()) > session_board.TEXT_LIMIT - 200:
                return out
            out, n = out + piece, n + 1

    def list_answer(self, columns):
        with mock.patch.object(session_shell, "_popup_view_model", side_effect=AssertionError("no Fleet collection")):
            return session_shell._panel_popup({"harness": "claude", "sid": ME}, {"kind": "board", "columns": columns, "cwd": str(self.cwd),
                                                                                "routes": [], "part": "list", "measure": True})

    def test_36_boards_whose_items_all_have_detail_lines_still_list(self):
        """A board main lists still lists at 92, 100 and 196 cells, its heads' keys and items' detail digests riding past the weighing,
        the whole within what the host reads; a board too long for them is listed as before, without them."""
        w = "가나다라마바사아자차"
        shapes = [lambda n: "- 항목 %d\n  자세히%s\n" % (n, w[:6]), lambda n: "- 항목 %d\n  자세히%s\n  자세히%s\n" % (n, w[:3], w[:3]),
                  lambda n: "- " + w * 2 + " %d [›](reports/options.md)\n" % n, lambda n: "- 가나다라마바사아자차가나다 %d\n" % n]
        for shape in shapes:
            self.write(self.fill(shape))
            for columns in (92, 100, 196):
                answer = self.list_answer(columns)
                self.assertIn("list", answer, columns)
                sent = len(json.dumps({"id": 0, **answer}, ensure_ascii=False).encode()) + 1
                self.assertLessEqual(sent, session_shell.HOST_ANSWER_BYTES - 8 * 1024)
                self.assertTrue(any(str(e.get("key", "")).startswith("h:") for e in answer["list"]))
        # (a board whose line keys would pass what the host reads: listed as before, without them)
        self.write(self.fill(shapes[0]))
        self.assertTrue(all("check" in e for e in self.list_answer(92)["list"] if str(e.get("key", "")).startswith("i:")))
        with mock.patch.object(session_shell, "HOST_ANSWER_BYTES", 150 * 1024):
            answer = self.list_answer(92)
        self.assertIn("list", answer)
        self.assertFalse(any("check" in e or str(e.get("key", "")).startswith("h:") for e in answer["list"]))

    def test_37_a_part_gone_meanwhile_takes_no_line(self):
        """The part the person chose is renamed meanwhile: `a` (and a `c` turned into one) writes nothing, `changed`, and says so."""
        self.write(OLD)
        part, a = self.part("차례"), self.item("차례", "C")
        self.write(OLD.replace("## 차례\n", "## 차례 급함\n"))
        before = self.board.read_bytes()
        for line in ({"op": "add", "part": part, "text": "차례에 넣을 줄"}, {"op": "add", "anchor": a, "part": part, "text": "C 아래"}):
            answer = self.line(line)
            self.assertEqual((answer["ok"], answer["reason"], answer["note"]),
                             (False, "changed", "그 칸이 그 사이 바뀌어 넣지 않음 · 다시 읽음 · Esc 뒤 칸을 다시 고르세요"), line)
            self.assertEqual(self.board.read_bytes(), before)
        # (an anchor that still stands takes the line, whatever its part is called now)
        self.assertTrue(self.line({"op": "add", "anchor": self.item("차례 급함", "C"), "part": part, "text": "C 아래"})["ok"])
        self.assertTrue(self.read().endswith("## 차례 급함\n- C\n- C 아래\n"))


class Notices(RealPrompt, Folder):
    """Each write tells each steward of the project once, that one line, through `peer-steward prompt`'s own path (the real pending
    store under a throwaway root; each window's host and Codex's queue are recording fakes)."""

    def setUp(self):
        RealPrompt.setUp(self)
        Folder.setUp(self)
        self.write(OLD)

    def step(self, line, stewards=STEWARDS):
        steward, ends = self.steward, Ends({B: "draft"})
        with mock.patch.object(steward, "_from_name", lambda harness, sid: "board"), \
                mock.patch.object(steward, "_prompt_codex_native_owner", lambda sid: None), \
                mock.patch.object(steward, "_prompt_codex_owner_conflict", lambda sid: False), \
                mock.patch.object(steward, "_herdr_prompt", side_effect=AssertionError("no window input")), \
                mock.patch.object(steward, "_read_screen", side_effect=AssertionError("no window screen is read")), \
                mock.patch.object(steward.peer_obligations, "ensure_normal_runner"), \
                mock.patch.object(self.peer, "deliver_pending_codex", side_effect=ends.codex), \
                mock.patch.object(session_shell, "exact_binding", side_effect=ends.binding), \
                mock.patch.object(session_shell, "control", side_effect=ends.control):
            return self.line(line, stewards), ends

    def told(self):
        return sorted((row["to"]["harness"], row["to"]["session_id"], row["text"].split("\n\n(peer-from:")[0])
                      for row in self.peer._pending_rows(ref="board-panel"))

    def test_14_each_write_tells_each_steward_once_by_its_own_carrier(self):
        path = str(self.board)
        body = "[메모판] 사용자가 패널에서 프로젝트 판의 한 줄을 고쳤습니다(%s): " % path
        answer, ends = self.step({"op": "add", "anchor": self.item("마감", "A"), "part": self.part("마감"), "text": "새 줄"})
        self.assertEqual((answer["ok"], answer["stewards"], answer["lost"], answer["note"]), (True, 3, False, "넣음 · 마감 · 감독 3에게 알림"))
        self.assertEqual(self.told(), sorted((h, s, body + "더함 · 마감 · 새 줄") for h, s in STEWARDS))
        # Each harness's own carrier: Claude idle and empty takes it at once, OpenCode waits for its
        # plugin (no window status, screen or input), Codex's thread queue.
        self.assertEqual([asked[1] for asked in ends.asked if asked[0] == A], ["status", "inject"])
        self.assertEqual([asked[1] for asked in ends.asked if asked[0] == B], [])
        self.assertEqual(len(ends.queued), 1)
        # A change, a line taken out and an undo: one notice each to each steward, what was done and the line's words in it.
        changed, _ends = self.step({"op": "change", "anchor": self.item("마감", "B"), "text": "B 고침"})
        dropped, _ends = self.step({"op": "drop", "anchor": self.item("차례", "C")})
        undone, _ends = self.step({"op": "undo"})
        self.assertEqual([a["note"] for a in (changed, dropped, undone)],
                         ["고침 · 마감 · 감독 3에게 알림", "끝냄: C · u 되돌림 · 감독 3에게 알림", "되돌림 · 차례 · 감독 3에게 알림"])
        said = [text[len(body):] for _h, _s, text in self.told()]
        for words in ("더함 · 마감 · 새 줄", "고침 · 마감 · B 고침", "끝냄 · 차례 · C", "되돌림 · 차례 · C"):
            self.assertEqual(said.count(words), 3, words)
        self.assertEqual(len(said), 12)

    def test_15_no_steward_a_conflict_or_a_refusal_tells_no_one(self):
        answer, _ends = self.step({"op": "add", "text": "알릴 감독 없음"}, stewards=())
        self.assertEqual((answer["ok"], answer["stewards"], answer["note"]), (True, 0, "넣음 · 마감"))
        stale = self.item("마감", "A")
        self.write(self.read().replace("- A\n", "- A 바뀜\n"))
        for line in ({"op": "change", "anchor": stale, "text": "겹침"}, {"op": "add", "text": "가" * 31}, {"op": "add", "text": "\x1b[2J"}):
            answer, _ends = self.step(line)
            self.assertFalse(answer["ok"], line)
            self.assertNotIn("stewards", answer)
        self.assertEqual(self.told(), [])


# -- the host (its own functions in a ``vm``; each read and write a real answer of the backend on the fixture board) --------------

DRIVER = r"""
import json, os, sys
from unittest import mock
checkout, root, cwd, stewards, page = sys.argv[1], sys.argv[2], sys.argv[3], json.loads(sys.argv[4]), sys.argv[5]
sys.path[:0] = [checkout + "/tools", checkout + "/utilities"]
from fleet import session_board, session_panel, session_status
import session_shell
facts = {"sessions": [("e9", "색인 v3 전환", "실패 문서 재시도"), ("d2", "재순위 비교", "지연 표 정리")], "steps": [("e9", "실패 312건 처리 방침 받기")],
         "questions": 1, "requests": 0, "routes": 2, "prs": [41]}
view = {"word": "STATUS", "has_doc": True, "campaign": "alpha", "age": "", "title": "STATUS alpha", "path": page, "slot": "", "watch": []}
with mock.patch.object(session_status, "_root", lambda c, now: root if os.path.realpath(str(c)) == os.path.realpath(cwd) else None), \
        mock.patch.object(session_status, "held", lambda c, claim, now=None: view), \
        mock.patch.object(session_panel, "board_stewards", lambda c: [tuple(s) for s in stewards]), \
        mock.patch.object(session_shell, "_tell", lambda steward, notices, ref: False), \
        mock.patch.object(session_shell, "_peer_message", lambda *a: type("Steward", (), {})()), \
        mock.patch.object(session_shell, "_popup_view_model", lambda *a: None), \
        mock.patch.object(session_board, "gather", lambda *a: facts):
    for line in sys.stdin:                      # (a request a line, as the backend reads them: one held backend answers many)
        request = json.loads(line)
        op, rid = request.pop("op"), request.pop("id", None)
        request.pop("binding", None)
        answer = session_shell._panel_board({"harness": "claude", "sid": "%s"}, request) if op == "board" else \
            session_shell._panel_popup({"harness": "claude", "sid": "%s"}, request)
        sys.stdout.write(json.dumps({"id": rid, **answer}, ensure_ascii=False) + "\n")
        sys.stdout.flush()
""" % (ME, ME)

# The host's own code: its popup, list and key functions cut from ``host.cjs`` and run in a ``vm`` with the real ``panel-view.cjs``,
# ``status-list.cjs`` and ``board-line.cjs``; ``readAction`` is the backend's real answer (``DRIVER``), and ``heldRead`` is the host's own,
# its backend the same driver held for the popup (a request a line). ``frame()`` is the popup as the terminal shows it (rows of text, the
# frame round them), ``cell(row, col)`` the character at a screen place; ``settle()`` waits for every answer asked for.
HARNESS = r"""
const fs=require('node:fs'),vm=require('node:vm'),cp=require('node:child_process'),assert=require('node:assert/strict');
const input=JSON.parse(fs.readFileSync(0,'utf8')),dir=input.dir,src=fs.readFileSync(dir+'/host.cjs','utf8');
const cut=(from,to)=>{const a=src.indexOf(from),b=src.indexOf(to,a+1);assert(a>=0&&b>a,from);return src.slice(a,b);};
const body=[cut('function tableGuide(kind){','// `as read at'),cut('function tableRows(inner){',"// The NOW popup's rows"),
  cut('function popupNow(){',"// The table's rows as painted parts"),cut('function tableParts(result)',"// The NOW popup's answer"),
  cut('function openPopup(name,open','// What a routes popup shows before'),cut('function closePopup(){','// Enter in the NOW popup'),
  cut('let popupPressed=false;','// 11-20: a native that does not read the mouse'),cut('let tableTail=','function exact('),
  cut('let heldWorker=null',"process.on('exit',heldStop);")].join('\n');
const panelView=require(dir+'/panel-view.cjs'),statusList=require(dir+'/status-list.cjs'),boardLine=require(dir+'/board-line.cjs');
const backlogBoard=require(dir+'/backlog-board.cjs'),{cellAttr}=require(dir+'/succession.cjs');
const cellWidth=t=>[...String(t)].reduce((n,ch)=>n+(ch.codePointAt(0)>0x2e7f?2:1),0);
const labels=input.labels,calls=[],asked=[],held=[];let waiting=0;
const driver=['-c',input.driver,input.checkout,input.root,input.cwd,JSON.stringify(input.stewards||[]),input.page],env={...process.env,FLEET_NOW_LANG:'ko'};
// (the held backend: the driver kept running; every line written to it is a request that is waited for, `settle`)
const spawn=()=>{const child=cp.spawn(input.python,driver,{stdio:['pipe','pipe','inherit'],env}),write=child.stdin.write.bind(child.stdin);
  child.stdin.write=(text,...rest)=>{waiting++;held.push(JSON.parse(text));return write(text,...rest);};
  child.stdout.on('data',data=>{waiting-=String(data).split('\n').length-1;});child.on('close',()=>{waiting=0;});return child;};
const c={panelView,statusList,boardLine,backlogBoard,cellAttr,cellWidth,Buffer,TextDecoder,setTimeout,clearTimeout,setImmediate,console,
  cols:input.cols,rows:input.rows,expanded:false,height:()=>0,selection:1,epoch:0,empty:false,actionLines:[],relay:false,fleetView:undefined,
  panelModel:{labels,styles:{dim:{dim:true},loc_repo:{foreground:6},lvl_y:{foreground:3}},colors:256},displayConfiguration:{},terminalBackground:'dark',panelBackground:()=>'',panelGroundColor:()=>'',
  POPUP_KIND:{ROUTE:'routes',STATUS:'status',BOARD:'board',BACKLOG:'backlog',NOW:'now'},listed:k=>k==='STATUS'||k==='BACKLOG'||k==='BOARD',
  headed:k=>k==='STATUS'||k==='BOARD',tableKind:n=>n==='ROUTE'?'route':'table',sections:()=>['STATUS','BOARD','BACKLOG','NOW','QUESTIONS','MEM'],
  popupShown:()=>true,label:(n,f)=>labels[n]||f,statusGeneration:1,popupKeys:{},routePopup:null,statusPopup:null,statusValue:null,sid:'s',
  statusRoutes:()=>[],statusHeld:()=>null,ownFolder:()=>'',queueDisplay(){},stewardInput(){},binding:()=>({}),
  cp:{spawn},path:require('node:path'),__dirname:dir,
  block:{focused:false,leave(){},enter(){},escaped(){calls.push('escaped');}},process:{cwd:()=>input.cwd,env:{HEARTING_SHELL_PYTHON:input.python}},
  boardEdit(){calls.push('e');},blockAction(k){calls.push('action:'+k);},
  readAction(extra,op){asked.push({op,...extra});
    const done=cp.spawnSync(input.python,driver,{input:JSON.stringify({op,...extra})+'\n',encoding:'utf8',env,maxBuffer:1<<24});
    if(done.status!==0)throw new Error(done.stderr);
    return Promise.resolve(JSON.parse(done.stdout.split('\n')[0]));}};
vm.createContext(c);
vm.runInContext('let table=null,tableAsking=false,tableAgain=false,boardNote="",popupLayer=null;'+body+
  ';this.api={get table(){return table},get note(){return boardNote},set note(v){boardNote=v},set layer(v){popupLayer=v},get measure(){return boardMeasure},'+
  'openPopup,closePopup,tableInput,popupNow,popupMouse,tableGuide,wrapGuide,boardMeasurer,askTable,heldStop,boardTyping};',c);
const api=c.api,sleep=ms=>new Promise(done=>setTimeout(done,ms));
const settle=async()=>{await sleep(30);for(let n=0;waiting>0&&n<1500;n++)await sleep(20);await sleep(20);};
const keys=async text=>{api.tableInput(Buffer.from(text,'utf8'));await settle();};
const bytes=async list=>{api.tableInput(Buffer.from(list));await settle();};
const plain=row=>row.map(p=>String(p.text)).join('');
function frame(){const v=api.popupNow(),above=v.frame.top-v.top,left=v.frame.left-v.left,right=v.left+v.width-(v.frame.left+v.frame.width);
  return v.rows.slice(above,above+v.frame.height).map(row=>plain(row.slice(left,row.length-right)));}
function cell(row,col){const v=api.popupNow(),cells=[];for(const p of v.rows[row-1-v.top]){for(const ch of String(p.text)){cells.push(ch);if(cellWidth(ch)===2)cells.push('');}}
  return cells[col-1-v.left];}
const line=()=>api.table.line,words=()=>boardLine.words(line());
// (the key of the item whose row reads `· words`)
const pick=text=>{const e=api.table.listing.find(e=>e.key&&e.key.startsWith('i:')&&plain(e.rows[0]).replace(/ +›$/,'').trim()==='· '+text);assert(e,text);return e.key;};
const out={};
(async()=>{
  SCENARIO
  api.closePopup();await settle();
  process.stdout.write(JSON.stringify(out));
})().catch(e=>{console.error(e&&e.stack||e);process.exit(1);});
"""


class Host(Folder):
    """The host's real functions, the backend's real answers."""

    def host(self, scenario, cols=100, rows=30, stewards=(), page=""):
        from fleet.config import ui_text
        names = ("popup_status", "popup_board", "popup_board_line", "popup_keys", "popup_unfold", "popup_fold", "popup_unread", "board_cells",
                 "board_failed", "popup_backlog")
        labels = {name: ui_text("fleet.session_panel." + name) for name in names}
        labels["popup_board_line"] = ui_text("fleet.session_panel.popup_board_line", cells=session_board.LINE_CELLS)
        done = subprocess.run(["node", "-e", HARNESS.replace("SCENARIO", scenario)], capture_output=True, text=True, timeout=300,
                              input=json.dumps({"dir": str(ROOT / "utilities" / "session-shell"), "checkout": str(ROOT), "root": str(self.root),
                                                "cwd": str(self.cwd), "python": sys.executable, "driver": DRIVER, "labels": labels,
                                                "cols": cols, "rows": rows, "stewards": [list(s) for s in stewards], "page": page}))
        self.assertEqual(done.returncode, 0, done.stderr)
        return json.loads(done.stdout)

    def test_16_the_input_line_letters_caret_keys_and_sixty_cells(self):
        self.write(RULE)
        out = self.host(r"""
          api.openPopup('BOARD');await settle();
          out.first=frame();out.chosen=api.table.sel===pick('12-12 중간 발표');
          const guide=['1/26',...api.tableGuide('BOARD')];out.narrow=[api.wrapGuide(guide,56,1,p=>/^[acx] /.test(p)),api.wrapGuide(guide,56,1)];
          api.table.sel=pick('평가셋 B 공개 여부');
          await keys('a');out.anchor=[line().anchor.key===pick('평가셋 B 공개 여부'),line().anchor.check,line().part.id===line().anchor.key.split(':')[1]];out.empty=frame();
          await keys('평가셋 B 공개는 발표 뒤로 미루기');out.typing=frame();out.words=words();
          out.count=boardLine.count(line(),api.boardMeasurer());
          await keys('\x1b[D\x1b[D');out.left=line().caret;await keys('\x1b[C');out.right=line().caret;
          await keys('\x1b[H');out.home=line().caret;await keys('\x1b[F');out.end=line().caret;await keys('\x1bOH');out.home2=line().caret;
          await keys('\x1b[3~');out.del=words();await keys('\x1b[F\x7f');out.back=words();
          await keys('\x1b[H'+'a'.repeat(80));out.full=[words().length,boardLine.count(line(),api.boardMeasurer())];out.fullFrame=frame();
          await keys('가');out.wide=words().length;
          out.keys=api.tableGuide('BOARD');""")
        first = out["first"]
        self.assertTrue(out["chosen"])                                              # (a board read first stands on its first item)
        self.assertIn("│ ▶ · 12-12 중간 발표", "\n".join(first))
        self.assertEqual(out["anchor"], [True, "", True])                     # (its key and detail digest; its part's id)
        # The input line stands right under the chosen line, the count at its right end; the keys are its own.
        at = next(n for n, row in enumerate(out["empty"]) if "평가셋 B 공개 여부" in row)
        self.assertEqual(out["empty"][at + 1], "│   + ▏" + " " * 81 + "0/60칸 │")
        at = next(n for n, row in enumerate(out["typing"]) if "평가셋 B 공개 여부" in row)
        self.assertEqual(out["typing"][at + 1], "│   + 평가셋 B 공개는 발표 뒤로 미루기▏" + " " * 48 + "32/60칸 │")
        self.assertEqual((out["words"], out["count"]), ("평가셋 B 공개는 발표 뒤로 미루기", 32))
        self.assertEqual(out["keys"], ["Enter 넣기 · Esc 그만 · ←→ 글자 사이 · 60칸까지"])
        # Short of rows the key line keeps `a` `c` `x` to the last (the popup passes `keep` for the board), the closing key as always.
        self.assertEqual(out["narrow"], [["a 더하기 · c 고치기 · x 끝냄 · Esc/Ctrl+] 돌아가기"],
                                         ["1/26 · ↑↓ · Enter 열기 · a 더하기 · Esc/Ctrl+] 돌아가기"]])     # (without `keep`: as before)
        self.assertIn("Enter 넣기 · Esc 그만 · ←→ 글자 사이 · 60칸까지", "\n".join(out["typing"]))
        # The caret: ←→ one letter, Home, End (`ESC O H` too), Delete the letter after it, Backspace the one before it.
        n = len("평가셋 B 공개는 발표 뒤로 미루기")
        self.assertEqual((out["left"], out["right"], out["home"], out["end"], out["home2"]), (n - 2, n - 1, 0, n, 0))
        self.assertEqual((out["del"], out["back"]), ("가셋 B 공개는 발표 뒤로 미루기", "가셋 B 공개는 발표 뒤로 미루"))
        # Sixty cells and no more: 80 letters typed stop at the 60th cell, a wide letter at 60 does not go in.
        kept = "가셋 B 공개는 발표 뒤로 미루"
        self.assertEqual(out["full"], [len(kept) + 60 - session_board.cells(kept), 60])
        self.assertEqual(out["wide"], out["full"][0])
        self.assertTrue(any(row.endswith("60/60칸 │") for row in out["fullFrame"]))

    def test_17_the_count_is_the_backends(self):
        self.write(RULE)
        table = ["한글 메모", "ＡＢＣ 전각", "é 결합", "a​b⁠c 폭 없음", "\U0001F600 이모지", "\U0001F468‍\U0001F469‍\U0001F467 가족",
                 "\U0001FAE0 새 이모지", "각 자모", "ไทยั 태국", "­\U000E0041 형식", "❤️ 하트", "가" * 30]
        out = self.host("api.openPopup('BOARD');await settle();const m=api.boardMeasurer();out.cells=%s.map(t=>m.cells(t));" % json.dumps(table))
        self.assertEqual(out["cells"], [session_board.cells(text) for text in table])

    def test_18_a_paste_and_a_letter_split_across_reads(self):
        self.write(RULE)
        out = self.host(r"""
          api.openPopup('BOARD');await settle();await keys('a');
          await keys('\x1b[200~첫 줄\r\n둘째\x1b[31m 줄\t끝\x1b[201~');out.paste=words();
          await keys('\x1b[200~'+'b'.repeat(80)+'\x1b[201~');out.over=[words().length,boardLine.count(line(),api.boardMeasurer())];
          await keys('\x1b[H\x1b[3~'.repeat(80));
          const han=[...Buffer.from('한','utf8')];await bytes([han[0]]);out.half=words();await bytes(han.slice(1));out.whole=words();
          await keys('\x1b[200~나');await bytes([0x1b,0x5b,0x32]);await bytes([0x30,0x31,0x7e]);out.split=[words(),api.table.kind];""")
        self.assertEqual(out["paste"], "첫 줄 둘째[31m 줄끝")              # (a line break one blank; ESC and a tab dropped)
        self.assertEqual(out["over"], [len("첫 줄 둘째[31m 줄끝") + 60 - session_board.cells("첫 줄 둘째[31m 줄끝"), 60])
        self.assertEqual((out["half"], out["whole"]), ("", "한"))
        self.assertEqual(out["split"], ["한나", "BOARD"])                      # (the paste's end mark split across reads)

    def test_19_other_keys_leak_nowhere_and_esc_closes_the_line_alone(self):
        self.write(RULE)
        out = self.host(r"""
          api.openPopup('BOARD');await settle();const asked=c=>c;await keys('a');
          await keys('qeacxupf');out.words=words();
          await keys('\x1b[A\x1b[B\x1b[5~\x1b[6~\x09\x1d');out.after=[words(),api.table.kind,line().caret];
          api.layer={frame:{top:0,left:0,width:200,height:60},hits:[{row:3,left:3,right:20,action:'popup:STATUS'},{row:0,left:90,right:95,action:'popup-close'}]};
          out.press=[api.popupMouse(0,5,4,false),api.popupMouse(0,5,4,true),api.table&&api.table.kind,!!line()];
          out.outside=[api.popupMouse(0,190,59,false),api.popupMouse(0,190,59,true),api.table&&api.table.kind,!!line()];
          await keys('\x1b');await settle();await settle();out.esc=[!!api.table,api.table&&api.table.kind,!!line()];
          await keys('\x1b');await settle();await settle();out.esc2=!!api.table;""")
        self.assertEqual(out["words"], "qeacxupf")                              # (letters, never a key's work: `e`, `q`, `p`, `f` did nothing)
        self.assertEqual(out["after"], ["qeacxupf", "BOARD", 8])
        self.assertEqual(out["press"][2:], ["BOARD", True])                     # (a section's name pressed: nothing)
        self.assertEqual(out["outside"][2:], ["BOARD", True])                   # (a press outside: nothing)
        self.assertEqual(out["esc"], [True, "BOARD", False])                    # one Esc: the input line alone
        self.assertFalse(out["esc2"])                                           # the next: the popup, as before

    def test_20_a_board_read_again_behind_the_input_line(self):
        self.write(RULE)
        out = self.host(r"""
          api.openPopup('BOARD');await settle();
          api.table.sel=pick('평가셋 B 공개 여부');await keys('a');await keys('뒤에서 읽혀도\x1b[D');
          fs.appendFileSync(input.root+'/board.md','- 다른 세션의 줄\n');api.askTable();await settle();
          out.kept=[words(),line().caret,api.table.listing.some(e=>e.key&&plain(e.rows[0]).includes('다른 세션의 줄'))];
          out.under=frame().findIndex(r=>r.includes('+ 뒤에서 읽혀▏도'))-frame().findIndex(r=>r.includes('평가셋 B 공개 여부'));
          fs.writeFileSync(input.root+'/board.md',fs.readFileSync(input.root+'/board.md','utf8').replace('- 평가셋 B 공개 여부\n',''));
          api.askTable();await settle();const rows=frame();
          out.gone=[words(),rows.findIndex(r=>r.includes('+ 뒤에서 읽혀▏도'))-rows.findIndex(r=>r.includes('재순위 small'))];""".replace(
            "api.askTable", "api.table&&c.api.askTable"))
        self.assertEqual(out["kept"], ["뒤에서 읽혀도", 6, True])
        self.assertEqual(out["under"], 1)
        self.assertEqual(out["gone"], ["뒤에서 읽혀도", 1])                       # (its anchor gone: at its part's end, its words kept)

    def test_21_c_on_a_line_longer_than_sixty_cells(self):
        self.write(HEAD + "## 칸\n- " + "가" * 37 + " [›](reports/options.md)\n- 다음\n")
        out = self.host(r"""
          api.openPopup('BOARD');await settle();await keys('c');
          out.words=words();out.count=boardLine.count(line(),api.boardMeasurer());
          const v=api.popupNow(),row=v.rows.find(r=>r.some(p=>p.text==='74/60칸'));out.tone=row.find(p=>p.text==='74/60칸').foreground;
          out.row=frame().find(r=>r.includes('74/60칸'));
          await keys('x');out.typed=words().length;await keys('\x7f');out.less=boardLine.count(line(),api.boardMeasurer());
          await keys('\r');await settle();out.note=api.note;out.open=!!line();""")
        self.assertEqual((out["words"], out["count"], out["tone"]), ("가" * 37, 74, 3))
        self.assertEqual(out["row"], "│ ▶ · " + "가" * 37 + "▏" + " " * 4 + "74/60칸 › │")
        self.assertEqual((out["typed"], out["less"]), (37, 72))             # (no more goes in; a letter goes out)
        self.assertEqual((out["note"], out["open"]), ("72칸입니다. 60칸으로 줄이고 자세한 것은 --link 파일로. 쓰지 않음", True))

    def test_22_the_terminals_cursor_stands_at_the_caret(self):
        self.write(RULE)
        out = self.host(r"""
          api.openPopup('BOARD');await settle();out.before=api.popupNow().cursor===undefined;
          await keys('a');await keys('한글 입력\x1b[D\x1b[D');const v=api.popupNow();out.at=cell(v.cursor.row,v.cursor.col);
          out.left=cell(v.cursor.row,v.cursor.col-1);out.right=cell(v.cursor.row,v.cursor.col+1);
          await keys('\x1b');await settle();await settle();out.after=api.popupNow().cursor===undefined;""")
        self.assertTrue(out["before"])                                          # (no input line: the table popup's cursor as before)
        self.assertEqual((out["left"], out["at"], out["right"]), (" ", "▏", "입"))   # (on the caret, between `한글 ` and `입력`)
        self.assertTrue(out["after"])

    def test_23_enter_writes_one_line_and_chooses_it(self):
        board = RULE.replace("- 평가셋 B 공개 여부\n", "- 평가셋 B 공개 여부\n- 넷째\n- 다섯째\n")
        self.write(board)
        out = self.host(r"""
          api.openPopup('BOARD');await settle();
          api.table.sel=pick('다섯째');
          const writes=()=>held.filter(h=>h.op==='board'&&h.line.op!=='open');
          await keys('a\r');out.empty=[!!line(),writes().length];const fifth=pick('다섯째');
          await keys('a여섯째 줄\r');await settle();
          out.sent=writes().map(h=>h.line);out.fifth=out.sent[0].anchor.key===fifth;out.note=api.note;out.frame=frame();
          out.chosen=frame().find(r=>r.includes('▶ '));
          await keys('c');await keys('\r');out.same=[!!line(),writes().length,held.filter(h=>h.line.op==='open').length];
          await keys('c');await keys('\x7f다시 고침\r');await settle();out.changed=[api.note,frame().find(r=>r.includes('▶ '))];
          await keys('u');await settle();out.undone=[api.note,frame().find(r=>r.includes('▶ '))];
          api.table.sel=pick('넷째');await keys('c 고침');
          fs.writeFileSync(input.root+'/board.md',fs.readFileSync(input.root+'/board.md','utf8').replace('- 넷째\n','- 넷째 다른 세션\n'));
          await keys('\r');await settle();out.conflict=[api.note,!!line(),line()&&words(),line()&&line().op,frame().find(r=>r.includes('+ 넷째 고침▏'))];
          await keys('\r');await settle();out.added=[api.note,!!line()];
          api.table.sel=pick('다섯째');await keys('x');await settle();
          out.dropped=[api.note,frame().find(r=>r.includes('▶ '))];await keys('u');await settle();out.back=api.note;""")
        self.assertEqual(out["empty"], [False, 0])                              # (an empty Enter writes nothing and closes)
        self.assertEqual((out["sent"][0]["op"], out["fifth"], out["sent"][0]["text"]), ("add", True, "여섯째 줄"))
        self.assertEqual(out["note"], "넣음 · 사용자 차례 · 칸 '사용자 차례' 6/5 · 1개는 판에서 숨음")
        self.assertIn("│ 넣음 · 사용자 차례 · 칸 '사용자 차례' 6/5 · 1개는 판에서 숨음", out["frame"][1])
        self.assertTrue(out["chosen"].startswith("│ ▶ · 여섯째 줄"), out["chosen"])  # (the sixth: its part opened, it chosen)
        self.assertEqual(out["same"], [False, 1, 1])                            # (`c` asks its words once; unchanged: nothing written)
        self.assertEqual(out["changed"][0], "고침 · 사용자 차례")
        self.assertTrue(out["changed"][1].startswith("│ ▶ · 여섯째 다시 고침 "), out["changed"])
        self.assertEqual(out["undone"][0], "되돌림 · 사용자 차례")
        self.assertTrue(out["undone"][1].startswith("│ ▶ · 여섯째 줄"), out["undone"])
        # (7) That line changed meanwhile: nothing written over, the words stay as a new line `+` at its part's end, and Enter puts it in.
        self.assertEqual(out["conflict"][:4], ["그 줄이 그 사이 바뀜 · 다시 읽음 · Enter는 새 줄로 넣음 · Esc 그만", True, "넷째 고침", "add"])
        self.assertTrue(out["conflict"][4], out["conflict"])
        self.assertEqual(out["added"], ["넣음 · 사용자 차례 · 칸 '사용자 차례' 7/5 · 2개는 판에서 숨음", False])
        self.assertEqual(out["dropped"][0], "끝냄: 다섯째 · u 되돌림")
        self.assertEqual(out["back"], "되돌림 · 사용자 차례")
        self.assertEqual(self.read(), board.replace("- 넷째\n", "- 넷째 다른 세션\n").replace("- 다섯째\n", "- 다섯째\n- 여섯째 줄\n- 넷째 고침\n"))

    def test_24_status_and_backlog_take_none_of_the_line_keys(self):
        import importlib.util
        loaded = {}
        for name, file in (("lists", "session_shell_status_list_1121.test.py"), ("backlog", "session_shell_backlog_board_1126.test.py")):
            spec = importlib.util.spec_from_file_location("sbl_" + name, ROOT / "utilities" / file)
            loaded[name] = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(loaded[name])
        page = self.root / "campaigns" / "2026-11-10_alpha" / "campaign.md"
        page.parent.mkdir(parents=True)
        page.write_text(loaded["lists"].PAGE, encoding="utf-8")
        (self.root / "backlog.md").write_text(loaded["backlog"].SAMPLE, encoding="utf-8")
        self.write(RULE)
        out = self.host(r"""
          for(const kind of ['STATUS','BACKLOG']){
            api.openPopup(kind);await settle();const before=frame(),n=asked.length,sel=api.table.sel;
            await keys('cxu');out[kind]=[JSON.stringify(frame())===JSON.stringify(before),asked.length-n,api.table.sel===sel,api.table.line===undefined,api.table.kind];
            out[kind+'_keys']=api.tableGuide(kind);
          }
          await keys('a');out.area=api.table.boardState.axis;""", page=str(page))
        self.assertEqual(out["STATUS"], [True, 0, True, True, "STATUS"])
        self.assertEqual(out["BACKLOG"], [True, 0, True, True, "BACKLOG"])
        self.assertEqual(out["STATUS_keys"][0], "↑↓ · Enter 열기")
        self.assertEqual(out["area"], "area")                                   # (the backlog's own `a`: grouped by area, as before)

    def test_25_a_with_no_board_makes_it_and_writes_the_line(self):
        out = self.host(r"""
          api.openPopup('BOARD');await settle();out.none=frame().some(r=>r.includes('아직 판이 없습니다'));
          await keys('a첫 줄');out.typing=frame().find(r=>r.includes('+ 첫 줄▏'));await keys('\r');await settle();
          out.after=[api.note,frame().find(r=>r.includes('▶ '))];""")
        self.assertTrue(out["none"])
        self.assertTrue(out["typing"].startswith("│   + 첫 줄▏"), out["typing"])
        self.assertTrue(out["after"][0].startswith("넣음 · 마감 · 판을 틀로 만듦: "), out["after"])
        self.assertTrue(out["after"][1].startswith("│ ▶ · 첫 줄 "), out["after"])
        self.assertEqual(self.read(), session_board.template().replace("## 마감\n", "## 마감\n- 첫 줄\n"))

    def test_31_u_carries_nothing_and_a_backend_started_anew_has_nothing_to_undo(self):
        self.write(RULE)
        out = self.host(r"""
          api.openPopup('BOARD');await settle();await keys('a한 줄\r');await settle();
          await keys('u');await settle();out.undone=[api.note,held.filter(h=>h.op==='board').map(h=>JSON.stringify(h.line))];
          await keys('a또 한 줄\r');await settle();api.heldStop();await settle();
          await keys('u');await settle();out.anew=api.note;""")
        self.assertEqual(out["undone"][0], "되돌림 · 마감")
        self.assertEqual(out["undone"][1][-1], '{"op":"undo"}')
        self.assertEqual(out["anew"], "되돌릴 것이 없음")
        self.assertEqual(self.read(), RULE.replace("- 12-19 색인 v3 서비스 전환\n", "- 12-19 색인 v3 서비스 전환\n- 또 한 줄\n"))

    def test_32_a_paste_comes_marked_while_the_input_line_stands(self):
        """(4) The paste mode is the popup's while its input line stands, whatever the native set; the native's own when it closes."""
        self.write(RULE)
        out = self.host(r"""
          api.openPopup('BOARD');await settle();out.before=api.boardTyping();await keys('a');out.typing=api.boardTyping();
          await keys('\x1b');await settle();await settle();out.after=api.boardTyping();""")
        self.assertEqual((out["before"], out["typing"], out["after"]), (False, True, False))
        host = (ROOT / "utilities" / "session-shell" / "host.cjs").read_text(encoding="utf-8")
        self.assertIn("[2004,m.bracketedPasteMode||owning&&(block.focused||boardTyping()||!!settings)]", host)

    def test_33_what_came_of_a_write_stands_on_the_top_row(self):
        """(6) A line written far down a long board: what came of it stands on the popup's top row, over the rows that scroll."""
        self.write(RULE + "\n## 더 볼 것\n" + "".join("- 더 볼 줄 %d\n" % n for n in range(5)))
        out = self.host(r"""
          api.openPopup('BOARD');await settle();api.table.sel=pick('더 볼 줄 4');api.table.reveal=true;frame();
          await keys('a맨 아래에 넣음\r');await settle();out.rows=frame();out.scroll=api.table.scroll;""")
        self.assertEqual(out["rows"][1], "│ 넣음 · 더 볼 것 · 칸 '더 볼 것' 6/5 · 1개는 판에서 숨음" + " " * 38 + "│")
        self.assertEqual(out["rows"][2].strip("│ "), "")
        self.assertGreater(out["scroll"], 0)
        self.assertTrue(any(row.startswith("│ ▶ · 맨 아래에 넣음") for row in out["rows"]), out["rows"])

    def test_34_c_on_a_line_with_a_tab_or_with_bytes_that_are_not_utf8(self):
        """(8) A tab is filled as one blank, and `c` with its words as filled writes nothing; (5) a line with bytes that are not UTF-8 says
        so and opens no input line."""
        self.write(HEAD.encode() + "## 칸\n- 탭이\t든 줄\n- 깨진 \xff 줄\n".encode("utf-8", "surrogateescape").replace(b"\xc3\xbf", b"\xff"))
        before = self.board.read_bytes()
        out = self.host(r"""
          api.openPopup('BOARD');await settle();await keys('c');await settle();out.words=words();await keys('\r');await settle();
          out.closed=[!!line(),held.filter(h=>h.op==='board'&&h.line.op!=='open').length];
          api.table.sel=api.table.listing.filter(e=>e.key&&e.key.startsWith('i:'))[1].key;await keys('c');await settle();
          out.bad=[!!line(),api.note];""")
        self.assertEqual(out["words"], "탭이 든 줄")
        self.assertEqual(out["closed"], [False, 0])
        self.assertEqual(out["bad"], [False, "이 줄에는 UTF-8이 아닌 바이트가 있어 c로 고치지 않음 · e로 통째로 고치세요"])
        self.assertEqual(self.board.read_bytes(), before)

    def test_38_a_part_renamed_while_a_line_is_typed(self):
        """The part renamed while `a`'s line is typed: Enter writes nothing, says so, and the line keeps its words."""
        self.write(RULE)
        out = self.host(r"""
          api.openPopup('BOARD');await settle();api.table.sel=pick('평가셋 B 공개 여부');await keys('a새 줄');
          fs.writeFileSync(input.root+'/board.md',fs.readFileSync(input.root+'/board.md','utf8').replace('## 사용자 차례\n','## 사용자 차례 급함\n').replace('- 평가셋 B 공개 여부\n','- 평가셋 B 공개 여부 (바뀜)\n'));
          await keys('\r');await settle();out.after=[api.note,!!line(),line()&&words()];""")
        self.assertEqual(out["after"], ["그 칸이 그 사이 바뀌어 넣지 않음 · 다시 읽음 · Esc 뒤 칸을 다시 고르세요", True, "새 줄"])
        self.assertNotIn("새 줄", self.read())


if __name__ == "__main__":
    unittest.main()
