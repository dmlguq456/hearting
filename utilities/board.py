#!/usr/bin/env python3
"""``hearting run board [add|done]``: see and write the project's memo board, ``<artifact root>/board.md`` (core/CORE.md ``board.md``).

12-09 (sian SIAN-PANEL-BOARD-SKIM-1209 §3.4; the person: "기억에 의존하면 또 이렇게 하겠지 뭐"): whoever writes the board meets its
rule here, not from memory. With no argument the board is printed as the person sees it (one 60-cell line per item cut with ``…``, a
part's sixth on behind ``+N 더``, what runs over counted on top), then the rule and the file. ``add`` puts one line in and refuses one
past 60 cells (or holding a control character), with the reason and what to do instead, as ``hearting run backlog add`` refuses a
long title; ``done`` takes one line out by its first words (more than one match takes none out, unless exactly one line's words are
those words in full), and says how many detail lines went with it. The root is the one ``artifact-root.sh`` names (a linked worktree writes to its primary checkout's); no other
path is taken. Every write goes through ``fleet.session_board``'s line edits (its lock, a read again right before the board is
replaced, one copy). Exit 0 when written (or shown), 1 when nothing is written, 2 for a usage error. Words follow the person's language.
"""
import argparse
import os
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
for _path in (str(HERE), str(HERE.parent / "tools")):
    if _path not in sys.path:
        sys.path.insert(0, _path)
from fleet import session_board as S  # noqa: E402
from fleet.config import ui_text as t  # noqa: E402

VIEW_WIDTH = 2 + 2 + S.LINE_CELLS + 2      # the row's lead (`  · `), a 60-cell line and ` ›`
REASONS = {"one-line": "board.run.one_line", "link": "board.run.link", "not-read": "board.run.not_read", "busy": "board.run.busy",
           "board-big": "board.run.big", "changed": "board.run.changed", "control": "board.run.control",
           "board-unwritten": "board.run.unwritten"}


def _root():
    done = subprocess.run(["sh", str(HERE / "artifact-root.sh"), os.getcwd()], capture_output=True, text=True)
    if done.returncode:
        raise SystemExit(done.stderr.strip() or "board: no artifact root here")
    return done.stdout.strip()


def _text(row):
    return "".join(text for text, _key in row).rstrip()


def view(root):
    """The board as the person sees it, then the rule and the file; 0, or 1 where it cannot be read."""
    path = S.board_path(root)
    try:
        parts = S.read_parts(root)
    except OSError as exc:
        print(t("board.run.unreadable", path=path) + " (%s)" % exc)
        return 1
    if parts is None:
        print(t("board.run.none", path=path))
        print(t("board.run.none_hint"))
        return 0
    rows = [_text(row) for entry in S.board_entries(parts, VIEW_WIDTH, line=S.LINE_CELLS) if entry.get("when") != "open"
            for row in entry["rows"]]
    if os.stat(path).st_size > S.TEXT_LIMIT:
        rows.append("… 48 KiB")
    print("\n".join(rows).rstrip("\n"))
    print("")
    print(t("board.run.rule", cells=S.LINE_CELLS, items=S.PART_ITEMS))
    print(t("board.run.file", path=path))
    return 0


def _refused(answer):
    reason = answer.get("reason")
    if reason == "too-long":
        return t("board.run.long", cells=answer["cells"], limit=S.LINE_CELLS)
    if reason == "board-unreadable":
        return t("board.run.unreadable", path=answer.get("path", "")) + " · " + t("board.run.nothing")
    return t(REASONS.get(reason, "board.run.busy"), link=answer.get("link", ""), path=answer.get("path", ""), char=answer.get("char", ""))


def _said(answer, first):
    notes = [first]
    if answer.get("new_part"):
        notes.append(t("board.run.new_part"))
    if answer.get("count", 0) > S.PART_ITEMS:
        notes.append(t("board.run.full", part=answer["part"], n=answer["count"], items=S.PART_ITEMS, hidden=answer["count"] - S.PART_ITEMS))
    if answer.get("made"):
        notes.append(t("board.run.made", path=answer["path"]))
    if answer.get("removed", 0) > 1:
        notes.append(t("board.run.dropped_more", n=answer["removed"] - 1))
    if answer.get("headed"):
        notes.append(t("board.run.headed"))
    return " · ".join(notes)


def add(root, args):
    os.makedirs(root, exist_ok=True)
    answer = S.add_line(root, args.line, part=args.part, link=args.link, cwd=os.getcwd())
    if not answer.get("ok"):
        print(_refused(answer))
        return 1
    print(_said(answer, t("board.run.added", part=answer["part"] or t("board.run.no_part"))))
    return 0


def done(root, args):
    """Take out the one line whose words start with ``args.start``: more than one match takes none out, unless exactly one line's words
    are those words in full (else ``회의`` could not be taken out beside ``회의 자료 준비``). The line is pointed at as it was read (its
    key, its line as written and its detail lines)."""
    try:
        parts = S.read_parts(root)
    except OSError:
        print(t("board.run.unreadable", path=S.board_path(root)) + " · " + t("board.run.nothing"))
        return 1
    start = " ".join(args.start.split()).casefold()
    within = S.named_parts(parts or [], args.part) if args.part else parts or []
    found = [(part, item) for part in within for item in part["items"] if " ".join(item["text"].split()).casefold().startswith(start)]
    if len(found) > 1:
        whole = [(part, item) for part, item in found if " ".join(item["text"].split()).casefold() == start]
        found = whole if len(whole) == 1 else found
    if not start or not found:
        print(t("board.run.no_match", prefix=args.start))
        return 1
    if len(found) > 1:
        print(t("board.run.many", prefix=args.start, n=len(found)))
        for part, item in found:
            print("  %s · %s" % (part["name"] or t("board.run.no_part"), _text(S.transcript._cut([(item["text"], None)], S.LINE_CELLS))))
        return 1
    part, item = found[0]
    answer = S.drop_line(root, item["key"], item["raw"], item["more"])
    if not answer.get("ok"):
        print(_refused(answer))
        return 1
    print(_said(answer, t("board.run.dropped", part=answer["part"] or t("board.run.no_part"), text=answer["text"])))
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(prog="hearting run board", allow_abbrev=False, description=__doc__.split("\n\n")[0])
    sub = parser.add_subparsers(dest="command")
    put = sub.add_parser("add", allow_abbrev=False, help=f"add one line of at most {S.LINE_CELLS} cells to the board",
                         epilog="example: hearting run board add '12-12 interim talk' --part Deadlines")
    put.add_argument("line", help=f"the item in one line of at most {S.LINE_CELLS} cells")
    put.add_argument("--part", help="the part (## heading) it goes under (default: the first part; a new one at the end if none is so named)")
    put.add_argument("--link", help="a file under the artifact root or in the repository holding the detail (written [›](file) at the end)")
    out = sub.add_parser("done", allow_abbrev=False, help="take one line off the board by its first words",
                         epilog="example: hearting run board done '12-12 interim'")
    out.add_argument("start", help="the line's first words (more than one match removes nothing, unless exactly one line's words "
                                   "are these words in full)")
    out.add_argument("--part", help="look only under this part")
    args = parser.parse_args(argv)
    root = _root()
    try:
        return {"add": add, "done": done}[args.command](root, args) if args.command else view(root)
    except OSError as exc:
        print(t("board.run.unwritten", path=S.board_path(root)) + " (%s)" % exc)
        return 1


if __name__ == "__main__":
    sys.exit(main())
