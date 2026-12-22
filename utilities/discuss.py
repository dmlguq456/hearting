#!/usr/bin/env python3
"""``hearting run discuss``: keep one record of a discussion with the person while it is going on (12-22).

The talk stays in the window. This command writes what it settles, a line at a time, into one document of the project's artifact
folder (``research/<date>_<title>/DISCUSSION.md``), and the panel's work tab shows how much is decided, disputed and open:

  hearting run discuss start "<title>" --said "<the words that opened it>"
  hearting run discuss add decided "<one line>" --said "<the person's words as said>"
  hearting run discuss end --roadmap "<one line>"

``add`` takes decided, dissent, open, changed, basis or roadmap; ``--replaces "<first words>"`` settles or corrects a line that
stands. With no argument the record is printed. Every call ends with one ``next`` line, so nothing here has to be remembered.
Start one only when the person asks for it or says yes to the one-line offer; it asks for no approval and no required input, and
opens no route. ``start --file <record>`` goes on with a record in another session (after ``/clear``) or one that had ended.
Exit 0 when written (or shown), 1 when nothing is written, 2 for a usage error. Words follow the person's language.
"""
import argparse
import contextlib
import os
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
for _path in (str(HERE), str(HERE.parent / "tools")):
    if _path not in sys.path:
        sys.path.insert(0, _path)
from fleet import discussion_record as R  # noqa: E402
from fleet.config import ui_text as t  # noqa: E402


def _caller():
    """This conversation's ``(harness, session id)``; a worker has no person to talk with."""
    import session_tidy
    from session_identity import identity
    if session_tidy.is_worker():
        raise SystemExit(t("discuss.worker"))
    found = identity()
    if not found.known or R.pointer_path(found.harness, found.session_id) is None:
        raise SystemExit(t("discuss.no_session"))
    return found.harness, found.session_id


def _root():
    done = subprocess.run(["sh", str(HERE / "artifact-root.sh"), os.getcwd()], capture_output=True, text=True)
    if done.returncode:
        raise SystemExit(done.stderr.strip() or "discuss: no artifact root here")
    return done.stdout.strip()


def _open_root(root):
    """An artifact folder with nothing in it yet is opened as the first registered work opens it: a record written there before that
    would make it read as an old one, and no registered work would start in the project any more."""
    import artifact_producer
    with contextlib.suppress(OSError, artifact_producer.ProducerError):      # (what keeps it shut is said by the work that needs it open)
        if artifact_producer.classify_root(Path(root))["state"] == "inactive-empty":
            artifact_producer.open_empty_root(Path(root))
    return root


def _next(found, unsaid=""):
    items = found["items"]
    waiting = [*items["dissent"], *items["open"]]
    if found["state"] == "ended":
        return t("discuss.next.ended", path=found["path"])
    if unsaid:
        return t("discuss.next.unsaid", line=unsaid)
    if waiting:
        return t("discuss.next.settle", line=waiting[0])
    return t("discuss.next.close" if items["decided"] else "discuss.next.first")


def _said(words, path, unsaid="", file=True):
    """What was done with the counts, the file where it is news, and the one next step."""
    found = R.load(path)
    print("%s · %s" % (words, R.counts_line(found["items"])))
    if file:
        print(t("discuss.file", path=path))
    print(_next(found, unsaid))
    return 0


def _unread(path, why):
    print(t("discuss.unread", path=path, why=why))
    print(t("discuss.next.unread"))
    return 1


def show(harness, sid):
    path = R.pointed(harness, sid)
    try:
        found = R.mine(harness, sid)
    except (OSError, ValueError) as exc:
        return _unread(path, exc)
    if found is None:
        print(t("discuss.none"))
        for other in R.open_records(_root()):
            print(t("discuss.other", path=other))
        print(t("discuss.next.start"))
        return 0
    print("\n".join(R.document(found["text"])).strip() + "\n")
    print(R.counts_line(found["items"]))
    print(t("discuss.file", path=path))
    print(_next(found))
    return 0


def start(harness, sid, args):
    try:
        current = R.mine(harness, sid)
    except (OSError, ValueError):
        current = None                      # (a record that cannot be read is left as it is; a new one may begin)
    if current and current["state"] == "open":
        print(t("discuss.already", title=current["title"], path=current["path"]))
        print(_next(current))
        return 1
    if args.file:
        path = os.path.realpath(args.file)
        path = os.path.join(path, R.NAME) if os.path.isdir(path) else path
        try:
            R.resume(path, harness, sid)
        except (OSError, ValueError) as exc:
            return _unread(path, exc)
        return _said(t("discuss.resumed"), path)
    return _said(t("discuss.started"), R.start(_open_root(_root()), harness, sid, args.title, args.said))


def change(harness, sid, args):
    path = R.pointed(harness, sid)
    try:
        found = R.mine(harness, sid)
        if found is None or (args.command == "add" and found["state"] == "ended"):
            print(t("discuss.none") if found is None else t("discuss.over", title=found["title"]))
            print(t("discuss.next.start") if found is None else _next(found))
            return 1
        if args.command == "end":
            R.end(path, args.roadmap)
            return _said(t("discuss.ended"), path)
        replaced = R.add(path, args.kind, args.line, said=args.said, proposed=args.proposed, replaces=args.replaces)
    except R.NoMatch as exc:
        print(t("discuss.many" if exc.found else "discuss.no_match", line=args.replaces))
        for words in exc.found:
            print("  " + words)
        print(t("discuss.next.exact"))
        return 1
    except R.Full:
        print(t("discuss.full", path=path))
        print(t("discuss.next.full"))
        return 1
    except (OSError, ValueError) as exc:
        return _unread(path, exc)
    words = t("discuss.added", part=t("discuss.part." + args.kind))
    unsaid = R.one_line(args.line) if args.kind == "decided" and not args.said else ""
    return _said(words + (" · " + t("discuss.replaced", line=replaced) if replaced else ""), path, unsaid, file=False)


def _kind(name):
    kind = R.kind_of(name)
    if kind is None:
        raise argparse.ArgumentTypeError("one of: " + ", ".join(key for key, _numbered in R.KINDS))
    return kind


def _words(value):
    if not R.one_line(value):
        raise argparse.ArgumentTypeError("no words")
    return value


def main(argv=None):
    parser = argparse.ArgumentParser(prog="hearting run discuss", allow_abbrev=False, description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command")
    begin = sub.add_parser("start", allow_abbrev=False, help="open a record for this conversation (when the person asked or agreed)")
    begin.add_argument("title", nargs="?", type=_words, help="what is being discussed, in a few words")
    begin.add_argument("--said", action="append", default=[], help="the person's words that opened it, as said (repeat)")
    begin.add_argument("--file", help="go on with this record instead (another session's, or one that had ended)")
    put = sub.add_parser("add", allow_abbrev=False, help="write one line into the record",
                         epilog="example: hearting run discuss add decided 'Results are the centre' --said 'yes, all of it' --replaces 'board'")
    put.add_argument("kind", type=_kind, metavar="decided|dissent|open|changed|basis|roadmap")
    put.add_argument("line", type=_words, help="one short line (the panel shows it as it is; for basis, the file's path and what it showed)")
    put.add_argument("--said", action="append", default=[], help="the person's words behind it, exactly as said (repeat)")
    put.add_argument("--proposed", default="", help="what you put forward, kept apart from the person's words")
    put.add_argument("--replaces", default="", help="the first words of a line this one settles or corrects")
    close = sub.add_parser("end", allow_abbrev=False, help="end the discussion")
    close.add_argument("--roadmap", action="append", default=[], help="one line of what follows from it (repeat)")
    args = parser.parse_args(argv)
    if args.command == "start" and bool(args.title) == bool(args.file):
        begin.error("give a title, or --file with a record")
    caller = _caller()
    if not args.command:
        return show(*caller)
    return (start if args.command == "start" else change)(*caller, args)


if __name__ == "__main__":
    raise SystemExit(main())
