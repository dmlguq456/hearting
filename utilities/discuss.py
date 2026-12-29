#!/usr/bin/env python3
"""``hearting run discuss``: keep one record of a discussion with the person while it is going on (12-22).

The talk stays in the window. This command writes what it settles, a line at a time, into one document of the project's artifact
folder (``research/<date>_<title>/DISCUSSION.md``), and the panel's work tab shows how much is decided, disputed and open:

  hearting run discuss start "<title>" --said "<the words that opened it>"
  hearting run discuss add decided "<one line>" --said "<the person's words as said>"
  hearting run discuss end --roadmap "<one line>"

One topic goes on through several discussions with another session, and the person's words go into it as said (12-22):

  hearting run discuss round <session> "<what to ask>"
  hearting run discuss say "<the person's words as said>"

``round`` opens an ordinary discussion (``peer-steward request --discussion``) as this topic's next round; its opening carries the earlier
conclusions, what is disputed and open, and the words not sent yet. ``round <rq-id>`` takes a discussion this session opened without the
record (``start "<title>" --round <rq-id>`` begins a record with it). ``--with <session>`` adds one more to the round that opens (never to
one that runs), and either may be ``temporary`` for this round alone. Use ``temporary:<harness>[:<model|top>]`` only when the person
named the harness or model. ``say`` puts the person's words into the round that runs, between the
turns, else keeps them for the next one. A round's end is written into the record by itself, and no round opens by itself.

``add`` takes decided, dissent, open, changed, basis or roadmap; ``--replaces "<first words>"`` settles or corrects a line that
stands. With no argument the record is printed. Every call ends with one ``next`` line, so nothing here has to be remembered.
Start one only when the person asks for it or says yes to the one-line offer; it asks for no approval and no required input, and
opens no route. A discussion opened with ``peer-steward request --discussion`` in a window without an open record begins one by itself.
``start --file <record>`` goes on with another session's record or one that had ended;
after ``/clear``, or in a window that took this one's seat on, the discussion goes on by itself.
Exit 0 when written (or shown), 1 when nothing is written, 2 for a usage error. Words follow the person's language.
"""
import argparse
import contextlib
import importlib.util
import io
import os
import re
import shlex
import subprocess
import sys
import time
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


def _steward():
    """The peer-steward module, whose sealed messages and carriers a round and the person's words use."""
    name = "peer_steward_discuss"
    if name not in sys.modules:
        spec = importlib.util.spec_from_file_location(name, HERE / "peer-steward.py")
        sys.modules[name] = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(sys.modules[name])
    return sys.modules[name]


def _seats():
    """Whose seat went on to whom: a window that took one on goes on with the discussion of the window before it (12-29)."""
    from dispatch_seat_handover import seats_moved
    return seats_moved()


def _rounds(caller, path):
    """This session's request records that are rounds of the record, each written into it where that was still owed."""
    import discussion_rounds
    try:
        return discussion_rounds.of(*caller, path)
    except (OSError, ValueError):
        return []


def _running(caller, found):
    """``(the round still on, its request record where this session opened it)``, or ``(None, None)``."""
    import discussion_rounds
    import peer_request
    mine = {record["id"]: record for record in _rounds(caller, found["path"])}
    for record in reversed(mine.values()):
        if discussion_rounds.ended(record) is None:
            return {"n": record["topic"]["round"], "request": record["id"]}, record
    last = next((one for one in reversed(found["rounds"]) if one["request"]), None)
    if last and last["request"] not in mine:
        record = peer_request.load_settled(last["request"])
        if record is not None and discussion_rounds.ended(record) is None:
            return last, None
    return None, None


def _other(request):
    """The others of a round as the addresses the next one opens with."""
    import peer_request
    record = peer_request.load(request) if request else None
    if record is None:
        return "<%s>" % t("discuss.round.session")

    def address(one):
        if one.get("guest"):
            return "temporary" + (":" + one["guest"]["harness"] if one["guest"].get("named") else "")
        who = peer_request.current_recipient(one)
        return "%s:%s" % (who["harness"], who["session_id"])
    return " --with ".join(map(address, (peer_request.discussion_parent(record) and peer_request.discussion_records(record)) or [record]))


def _to_backlog(found):
    """The one backlog command that keeps an ended discussion's roadmap for later, or "" (no roadmap, or a job holds it already).

    It is printed, never run (12-23, the first discussion held here): a job for each roadmap line would only cut the list finer, and which
    job is meant is read here, not guessed by the agent: the open job that names this record, whatever the talk is called, else the one
    under this very title. It takes the record's place and the roadmap as a note, once, and is ready only under this title, where it
    waited for this talk and the talk left nothing disputed or open (the line is followed as printed, and a job may name a record it did
    not wait for). Without such a job the whole discussion is one new job. (`backlog add` under an open title would make a second job in
    most places.) Where more than one could be meant it is left to the person."""
    import backlog
    if not found["items"]["roadmap"]:
        return ""
    title, root = found["title"], _root()
    try:
        raw = backlog._read(Path(root) / backlog.NAME)[0] or b""
    except (OSError, SystemExit):
        return ""
    lines = raw.decode("utf-8", "surrogateescape").splitlines(keepends=True)
    jobs = [(lines[start][2:].strip(), "".join(lines[start:end])) for start, end in backlog._job_blocks(lines)]
    place = os.path.relpath(found["path"], root)
    note = t("discuss.backlog_note", path=place, roadmap=" · ".join(found["items"]["roadmap"]))
    named = [job for job in jobs if place in job[1]]
    same = named or [job for job in jobs if job[0] == title]
    if len(named) > 1 or same and (note in same[0][1] or [job[0] for job in jobs].count(same[0][0]) > 1):
        return ""
    note = shlex.quote(note)
    last = found["rounds"][-1] if found["rounds"] else None
    left = found["items"]["dissent"] or found["items"]["open"] or last and (last["dissent"] or not last["result"])
    if same:
        ready = same[0][0] == title and not left and re.search(r"(?m)^  state:\s*discuss\s*$", same[0][1])
        return "hearting run backlog " + ("state %s ready --note %s" if ready else "note %s %s") % (shlex.quote(same[0][0]), note)
    said = next((line.strip()[1:-1] for line in R.parse(found["text"])["head"] if re.fullmatch(r'"[^\n]+"', line.strip())), "")
    return "hearting run backlog add %s%s --note %s" % (shlex.quote(title), " --source " + shlex.quote(said) if said else "", note)


def _next(found, unsaid="", caller=None):
    items = found["items"]
    waiting = [*items["dissent"], *items["open"]]
    if found["state"] == "ended":
        command = _to_backlog(found)
        return t("discuss.next.ended_later" if command else "discuss.next.ended", path=found["path"], command=command)
    if unsaid:
        return t("discuss.next.unsaid", line=unsaid)
    if found["rounds"]:
        now, record = _running(caller, found) if caller else (None, None)
        last = next((one for one in reversed(found["rounds"]) if one["request"]), None)
        if now:
            return _next_in(now, record)
        if found["rounds"][-1]["request"] is None:
            return t("discuss.next.round", n=found["rounds"][-1]["n"], session=_other(last and last["request"]))
        return t("discuss.next.concluded", n=last["n"])
    if waiting:
        return t("discuss.next.settle", line=waiting[0])
    return t("discuss.next.close" if items["decided"] else "discuss.next.first")


def _next_in(now, record=None):
    """The one next step while a round runs: what a round with a third voice or a temporary member is waiting for, else its answer."""
    import discussion_rounds
    return (discussion_rounds.turn(record) if record else "") or t("discuss.next.running", n=now["n"], request=now["request"])


def _said(words, path, unsaid="", file=True, caller=None):
    """What was done with the counts, the file where it is news, and the one next step."""
    found = R.load(path)
    print("%s · %s" % (words, R.counts_line(found["items"])))
    if file:
        print(t("discuss.file", path=path))
    print(_next(found, unsaid, caller))
    return 0


def _unread(path, why):
    print(t("discuss.unread", path=path, why=why))
    print(t("discuss.next.unread"))
    return 1


def show(harness, sid):
    seats = _seats()
    path = R.pointed(harness, sid, seats)
    try:
        if path and R.mine(harness, sid, seats):
            _rounds((harness, sid), path)        # (what a round came to is in the record before it is read)
        found = R.mine(harness, sid, seats)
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
    print(_next(found, caller=(harness, sid)))
    return 0


def _here(harness, sid):
    """``(this session's open record, None)``, or ``(None, the exit code)`` with what to do said."""
    seats = _seats()
    path = R.pointed(harness, sid, seats)
    try:
        found = R.mine(harness, sid, seats)
    except (OSError, ValueError) as exc:
        return None, _unread(path, exc)
    if found is None or found["state"] == "ended":
        print(t("discuss.none") if found is None else t("discuss.over", title=found["title"]))
        print(t("discuss.next.start") if found is None else _next(found))
        return None, 1
    return found, None


def _asked(args):
    """The question of a round, or the person's words, as given: an argument, a file, or ``-`` for standard input."""
    if getattr(args, "body_file", None):
        return Path(args.body_file).read_text(encoding="utf-8", errors="replace")
    return sys.stdin.read() if args.text == "-" else args.text or ""


def say(harness, sid, args):
    found, code = _here(harness, sid)
    if found is None:
        return code
    words = R.exact(_asked(args))
    if not words:
        print(t("discuss.said_nothing"))
        return 2
    return _put_in(harness, sid, found["path"], words)


def _put_in(harness, sid, path, words, last=True):
    """The person's words into the round that runs, else kept in the record for the next one; what was done is said, never more.
    ``last``: nothing is done after it, so the one next step is said too."""
    import discussion_rounds
    import peer_request
    found = R.load(path)
    now, record = _running((harness, sid), found)
    if record is not None:
        import peer_request_cmd
        me, at = {"harness": harness, "session_id": sid}, time.time()
        sent = [(one, *peer_request_cmd.say(_steward(), me, one["id"], words, at)) for one in discussion_rounds._records(record)
                if not peer_request.guest_out(one)]
        ref, why = next(((ref, "") for _one, ref, _why in sent if ref), ("", sent[0][2] if sent else "nobody-left"))
        if ref and (len(sent) > 1 or record.get("guest")):
            record = peer_request.load_settled(record["id"])
            members = discussion_rounds._records(record)
            lacking = [one["id"] for one, sealed, _why in sent
                       if ((discussion_rounds._row(sealed) if sealed else None) or {}).get("state") != "received"]
            state = discussion_rounds.heard(members, lacking)
            print(t("discuss.said_round", n=now["n"], state=t("fleet.session_panel.talk_all") if state is True else state))
            return _put_said(record, path, (harness, sid), last)
        if ref:
            record, who = peer_request.load_settled(record["id"]), "[%s]" % peer_request._name(record["recipient"])
            row = discussion_rounds._row(ref)
            state = (t("fleet.session_panel.talk_both") if (row or {}).get("state") == "received"
                     else " ".join([who, peer_request.delivery_word(row) or t("peer.delivery.sent")]))
            print(t("discuss.said_round", n=now["n"], state=state))
            return _put_said(record, path, (harness, sid), last)
        print(t("discuss.said_unsent", why=why))
    try:
        number, _new = R.add_word(path, words, time.time())
    except R.Full:
        print(t("discuss.full", path=path))
        print(t("discuss.next.full"))
        return 1
    except (OSError, ValueError) as exc:
        return _unread(path, exc)
    print(t("discuss.said_waiting", n=number))
    if last:
        print(_next(R.load(path), caller=(harness, sid)))
    return 0


def _put_said(record, path, caller, last):
    import discussion_rounds
    if not discussion_rounds.written(record):
        print(t("discuss.unwritten", path=path))
    if last:
        print(_next(R.load(path), caller=caller))
    return 0


def round_(harness, sid, args):
    """The topic's next round: an ordinary discussion opened with what the record holds, or one this session opened before."""
    import discussion_rounds
    import peer_request
    found, code = _here(harness, sid)
    if found is None:
        return code
    path, caller = found["path"], (harness, sid)
    now, mine = _running(caller, found)
    found = R.load(path)                     # (with what an ended round came to, where that was still owed)
    if now:
        print(t("discuss.round_running", n=now["n"], request=now["request"]))
        if args.other:
            print(t("discuss.round_later", n=now["n"] + 1))
        print(_next_in(now, mine))
        return 1
    numbers = [record["topic"]["round"] for record in _rounds(caller, path)] + [one["n"] for one in found["rounds"] if one["request"]]
    number = max(numbers, default=0) + 1
    if peer_request._ID.fullmatch(args.session) and not args.other:
        return _join(caller, path, args.session, number)
    body, carried, counts = R.opening(found, _asked(args))
    if not args.text and not args.body_file and not counts["rounds"] and not counts["said"]:
        print(t("discuss.round_empty"))
        return 2
    import peer_request_cmd
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = peer_request_cmd.request(argparse.Namespace(
            target=args.session, text=body, body_file=None, body_stdin=False, title="%s · %s" % (found["title"][:60], t("discuss.round", n=number)),
            rev=None, cancel=False, reason=None, discussion=True, discuss_with=args.other, synthesis=False, deadline=None, route=None,
            topic={"record": path, "round": number, "carried": carried}), _steward())
    line = out.getvalue().strip()
    request = peer_request_cmd._field(line, "request")
    record = peer_request.load_settled(request) if peer_request._ID.fullmatch(request) else None
    if record is None:
        print(line)
        print(t("discuss.next.refused"))
        return code or 1
    print(t("discuss.round_opened", n=number, request=request))
    print(t("discuss.round_carried", **{key: counts[key] for key in ("rounds", "dissent", "open", "said")}))
    print(line)
    code = _round_said(caller, path, record)
    if "discussion_guest" in sys.modules:
        sys.modules["discussion_guest"].hosted()
    return code


def _round_said(caller, path, record, last=True):
    import discussion_rounds
    print(t("discuss.file" if discussion_rounds.written(record) else "discuss.unwritten", path=path))
    if last and discussion_rounds.ended(record) is None:
        print(_next_in({"n": record["topic"]["round"], "request": record["id"]}, record))
    elif last:
        print(_next(R.load(path), caller=caller))
    return 0


def _join(caller, path, request, number, last=True):
    import discussion_rounds
    record, why = discussion_rounds.join(request, path, number, caller)
    if record is None:
        print(t("discuss.round_not", request=request, why=why))
        print(t("discuss.next.refused"))
        return 1
    print(t("discuss.round_joined", request=request, n=record["topic"]["round"]))
    return _round_said(caller, path, record, last)


def start(harness, sid, args):
    try:
        current = R.mine(harness, sid, _seats())
    except (OSError, ValueError):
        current = None                      # (a record that cannot be read is left as it is; a new one may begin)
    if current and current["state"] == "open":
        print(t("discuss.already", title=current["title"], path=current["path"]))
        print(_next(current, caller=(harness, sid)))
        return 1
    if args.file:
        path = os.path.realpath(args.file)
        path = os.path.join(path, R.NAME) if os.path.isdir(path) else path
        try:
            R.resume(path, harness, sid)
        except (OSError, ValueError) as exc:
            return _unread(path, exc)
        return _said(t("discuss.resumed"), path, caller=(harness, sid))
    if not args.round:
        return _said(t("discuss.started"), R.start(_open_root(_root()), harness, sid, args.title, args.said))
    # A discussion opened without a record becomes its first round, and the words said now go into it (into the next, once it ended).
    import discussion_rounds
    found, why = discussion_rounds.join(args.round, "", 1, (harness, sid))
    if found is None:
        print(t("discuss.round_not", request=args.round, why=why))
        print(t("discuss.next.refused"))
        return 1
    path = R.start(_open_root(_root()), harness, sid, args.title)
    print(t("discuss.started"))
    said = [words for words in map(R.exact, args.said) if words]
    code = _join((harness, sid), path, args.round, 1, last=not said)
    for at, words in enumerate(said, 1):
        code = _put_in(harness, sid, path, words, last=at == len(said)) or code
    return code


def keep(request, harness, sid):
    """A discussion this window opened with ``peer-steward request --discussion`` while it keeps no open record begins one, as
    ``start "<its title>" --round <request>`` does (12-24: 14 of 18 discussions had none, so the panel's work tab never showed them and
    the person's words had nowhere to go). True once it is the record's first round. A worker, which has no person, and a window whose
    record is open keep what they have; the request itself is sent already and is never touched by what fails here."""
    import discussion_rounds
    import session_tidy
    if session_tidy.is_worker() or R.pointer_path(harness, sid) is None:
        return False
    current = R.mine(harness, sid, _seats())
    if current and current["state"] == "open":
        return False
    record, _why = discussion_rounds.join(request, "", 1, (harness, sid))
    if record is None or record.get("topic"):
        return False
    path = R.start(_open_root(_root()), harness, sid, record["title"])
    print(t("discuss.started"))
    return _join((harness, sid), path, record["id"], 1) == 0


def change(harness, sid, args):
    seats = _seats()
    path = R.pointed(harness, sid, seats)
    try:
        found = R.mine(harness, sid, seats)
        if found is None or (args.command == "add" and found["state"] == "ended"):
            print(t("discuss.none") if found is None else t("discuss.over", title=found["title"]))
            print(t("discuss.next.start") if found is None else _next(found))
            return 1
        if args.command == "end":
            _rounds((harness, sid), path)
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
    return _said(words + (" · " + t("discuss.replaced", line=replaced) if replaced else ""), path, unsaid, file=False, caller=(harness, sid))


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
    begin.add_argument("--round", metavar="RQ-ID", help="a discussion this session opened already becomes the first round")
    put = sub.add_parser("add", allow_abbrev=False, help="write one line into the record",
                         epilog="example: hearting run discuss add decided 'Results are the centre' --said 'yes, all of it' --replaces 'board'")
    put.add_argument("kind", type=_kind, metavar="decided|dissent|open|changed|basis|roadmap")
    put.add_argument("line", type=_words, help="one short line (the panel shows it as it is; for basis, the file's path and what it showed)")
    put.add_argument("--said", action="append", default=[], help="the person's words behind it, exactly as said (repeat)")
    put.add_argument("--proposed", default="", help="what you put forward, kept apart from the person's words")
    put.add_argument("--replaces", default="", help="the first words of a line this one settles or corrects")
    word = sub.add_parser("say", allow_abbrev=False, help="put the person's words into the discussion, as said")
    word.add_argument("text", help="the words exactly as said (- reads them from standard input)")
    again = sub.add_parser("round", allow_abbrev=False, help="open this topic's next discussion with another session")
    again.add_argument("session", help="a session address, temporary, or rq-xxxxxx. Use temporary:<harness>[:<model|top>] "
                                       "only when the person named the harness or model")
    again.add_argument("--with", dest="other", metavar="SESSION", help="one more in this round: another session, or temporary")
    again.add_argument("text", nargs="?", default="", help="what to ask (- reads it from standard input); what the record holds goes along by itself")
    again.add_argument("--body-file", help="read what to ask from this file")
    close = sub.add_parser("end", allow_abbrev=False, help="end the discussion")
    close.add_argument("--roadmap", action="append", default=[], help="one line of what follows from it (repeat)")
    args = parser.parse_args(argv)
    if args.command == "start" and bool(args.title) == bool(args.file):
        begin.error("give a title, or --file with a record")
    if args.command == "start" and args.round and args.file:
        begin.error("--round begins a new record; with --file, run: hearting run discuss round <rq-id>")
    caller = _caller()
    if not args.command:
        return show(*caller)
    return {"start": start, "say": say, "round": round_}.get(args.command, change)(*caller, args)


if __name__ == "__main__":
    raise SystemExit(main())
