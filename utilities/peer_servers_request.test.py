#!/usr/bin/env python3
"""A request crosses to a session on another registered server and its reports come back.

The two servers, the stand-in for ssh and the real commands are ``peer_servers.test.py``'s. node-b
asks and keeps the record; node-c receives and holds the sealed letters alone."""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
import importlib.util
import json
import re
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
_SPEC = importlib.util.spec_from_file_location("peer_servers_fixture", str(HERE / "peer_servers.test.py"))
servers = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(servers)
ALICE, BOB, CAROL = servers.ALICE, servers.BOB, servers.CAROL
LEAD, PEER = "claude:" + ALICE, "claude:" + BOB

# What only these tests need of a server: a confirmed successor (`moved.json`), a release that takes
# plain messages from other servers but no requests (`older`), a command that stops right before it
# seals (`dies`), and a look at that server's own records (`look`, code on standard input).
MORE = r'''
import dispatch_seat_handover as handover
if os.path.exists(home + "/moved.json"):
    moved = {tuple(old): tuple(new) for old, new in json.load(open(home + "/moved.json"))}
    from types import SimpleNamespace
    def last(sid, *, harness=None, **kw):       # the end of the seat's way, as the real one answers
        end = moved.get((harness, sid))
        while end in moved: end = moved[end]
        return end[::-1] if end else ("", "")
    handover.session_successor = last
    graph = SimpleNamespace(edges=(), seat_edges=tuple(moved.items()), unresolved=(), ledger_keys={})
    handover.lineage_graph = lambda **kw: graph
    handover._pass_lineage_graph = lambda *a, **kw: graph
if os.path.exists(home + "/older"):
    import io, peer_servers
    text = sys.stdin.read() if sys.argv[3] == "__arrive" else ""
    if text and json.loads(text)["op"] not in ("send", "find"):
        print("hearting-peer-answer: " + json.dumps({"prompted": "false", "reason": "arrival-refused:ValueError"})); sys.exit(0)
    sys.stdin = SimpleNamespace(buffer=io.BytesIO(text.encode())) if text else sys.stdin
    shown = peer_servers._shown
    class Older(dict):
        def __init__(self, *a, **k): super().__init__(*a, **k); self.pop("requests", None)
    dumps = json.dumps
    peer_servers.json = SimpleNamespace(loads=json.loads, dumps=lambda v, **k: dumps(
        {**v, "found": Older(v["found"])} if isinstance(v, dict) and isinstance(v.get("found"), dict) else v, **k))
if os.path.exists(home + "/dies"):
    steward.peer_message.prepare_peer_message = lambda *a, **k: (os.unlink(home + "/dies"), os._exit(9))
argv = sys.argv[3:]
if argv[0] == "look":
    import peer_request as pr
    exec(sys.stdin.read())
    sys.exit(0)
'''
PROGRAM = servers.HEARTING.replace("argv = sys.argv[3:]\n", "from types import SimpleNamespace\n" + MORE, 1)


class RequestsBetweenServersTest(unittest.TestCase):
    setUpClass = classmethod(servers.PeerServersTest.setUpClass.__func__)
    for _name in ("setUp", "program", "ways", "run_on", "take", "kept", "calls", "prompt"):
        locals()[_name] = getattr(servers.PeerServersTest, _name)

    def server(self, name, live, tags):
        servers.PeerServersTest.server(self, name, live, tags)
        self.program(self.root / name / ".local/bin/hearting", PROGRAM)

    # --- what one side types, and what its server holds
    def request(self, *argv, text="Look at it\nand say", who=LEAD, server="node-b"):
        return self.run_on(server, who, "request", *argv, *([] if "--cancel" in argv else ["--body-stdin"]), text=text)

    def opened(self, *argv, target="2b@node-c", **more):
        sent = self.request(target, *argv, **more)
        self.assertEqual(sent.returncode, 0, sent.stdout + sent.stderr)
        return re.match(r"request=(rq-[0-9a-f]{6}) ", sent.stdout)[1]

    def report(self, *argv, who=PEER, server="node-c"):
        return self.run_on(server, who, "report", *argv)

    def look(self, server, code, who=None):
        done = self.run_on(server, who, "look", text=code)
        self.assertEqual(done.returncode, 0, done.stderr)
        return json.loads(done.stdout)

    def records(self, server):
        return {path.stem: json.loads(path.read_text()) for path in
                (self.root / server).glob(".local/state/**/peer-messages/requests/rq-*.json")}

    def only(self, server="node-b"):
        record, = self.records(server).values()
        return record

    def answers(self):
        """The report lines the asking session takes now, by report number (a window lists its rows by ref)."""
        return sorted((row["text"] for row in self.take("node-b", LEAD)), key=lambda text: re.search(r"--report (\d+)", text)[1])

    def listed(self, server="node-c", who=PEER):
        return self.run_on(server, who, "show").stdout

    # --- (1), (2): there and back, on each harness

    def test_a_request_is_worked_and_answered_as_on_one_server(self):
        through = {"node-b>node-c": "closed", "node-c>node-b": "key"}      # only node-a gets into both
        for harness, sid, ways in (("claude", BOB, {}), ("codex", "01000000-0000-7000-8000-000000000001", {}),
                                   ("opencode", "ses_bob", {}), ("claude", BOB, through)):
            with self.subTest(harness=harness, ways=ways):
                self.setUp()
                self.ways(ways)
                who = "%s:%s" % (harness, sid)
                self.server("node-c", [[harness, sid, "wB:pB3", "peer-b"]], {"2b": (harness, sid)})
                sent = self.request("2b@node-c", "--title", "Look at it")
                self.assertEqual(sent.returncode, 0, sent.stdout + sent.stderr)
                self.assertRegex(sent.stdout, r"^request=rq-[0-9a-f]{6} delivery=queued-not-delivered to=\[2b\] harness=%s "
                                              r"via=\S+ reason=held-for-delivery next=\S+ .*server=node-c\n$" % harness)
                rq = sent.stdout[8:17]
                got, = self.take("node-c", who)
                self.assertEqual(got["text"].splitlines()[0], "[요청 %s] [74@node-b] → [2b] │ Look at it │ 본문 2줄 │ "
                                 "열기: hearting run peer-steward show %s" % (rq, rq))
                self.assertIn("(peer-from: claude [74] @node-b lead ; ref=", got["text"])
                self.assertIn("hearting run peer-steward report %s --rev 1 --result" % rq, got["guide"])

                shown = self.run_on("node-c", who, "show", rq)
                self.assertEqual(shown.returncode, 0, shown.stderr)
                self.assertIn("request=%s state=open title=Look at it\nfrom=74@node-b to=2b\nrevision=1 state=current" % rq, shown.stdout)
                self.assertIn("report-final: hearting run peer-steward report %s --rev 1" % rq, shown.stdout)
                self.assertIn("--- revision 1 (sealed body) ---\nLook at it\nand say\n--- end ---", shown.stdout)

                part = self.report(rq, "--rev", "1", "--partial", "--result", "half", "--remaining", "the rest", who=who)
                self.assertEqual(part.returncode, 0, part.stdout + part.stderr)
                self.assertIn("report=%s kind=partial revision=1 late=false state=partial delivery=queued-not-delivered" % rq, part.stdout)
                self.assertIn("report-again: running this command again sends report 2", part.stdout)
                self.assertIn("← %s@node-b partial 74@node-b │ Look at it" % rq, self.listed(who=who))
                final = self.report(rq, "--rev", "1", "--result", "done", who=who)
                self.assertIn("kind=final revision=1 late=false state=final", final.stdout)
                self.assertEqual(self.listed(who=who), "requests=none\n")

                texts = self.answers()
                self.assertEqual(len(texts), 2)
                self.assertTrue(texts[0].startswith("[요청 답 %s] [2b@node-c] │ Look at it │ 일부 │ half │ " % rq), texts[0])
                self.assertTrue(texts[1].startswith("[요청 답 %s] [2b@node-c] │ Look at it │ 최종 │ done │ " % rq), texts[1])
                record = self.only()
                self.assertEqual((record["state"], [one["kind"] for one in record["reports"]]), ("final", ["partial", "final"]))
                self.assertEqual(record["reports"][0]["reporter"]["server"], "node-c")
                self.assertEqual(self.records("node-c"), {})        # the asking server alone keeps the record
                here = self.run_on("node-b", LEAD, "show", rq, "--report", "1")
                there = self.run_on("node-c", who, "show", rq, "--report", "1")
                for one in (here, there):
                    self.assertIn("--- report 1 (sealed body) ---\nhalf\n남은 것: the rest\n--- end ---", one.stdout)
                self.assertIn("--- revision 1 (sealed body) ---\nLook at it", self.run_on("node-b", LEAD, "show", rq).stdout)

    def test_a_name_found_on_one_other_server_goes_there_and_on_two_is_a_choice(self):
        self.opened(target="peer-b")
        self.assertEqual(self.only()["recipient"], {"harness": "claude", "session_id": BOB, "name": "2b@node-c", "server": "node-c"})
        self.server("node-a", [["codex", CAROL, "wC:p1", "peer-b"]], {"3c": ("codex", CAROL)})
        sent = self.request("peer-b", text="another")
        self.assertEqual((sent.returncode, sent.stdout), (5, "request=- delivery=refused reason=target-on-several-servers "
                                                          "target=peer-b choices=3c@node-a,2b@node-c\n"))
        self.assertEqual(len(self.records("node-b")), 1)
        here = self.request("74@node-b", who="claude:" + CAROL)     # this server's own name: nothing crosses
        self.assertRegex(here.stdout, r"^request=rq-\w+ delivery=queued-not-delivered to=\[74\] ")
        self.assertNotIn("server=", here.stdout)

    # --- (3): an answer that was lost, wherever it was lost

    def test_a_report_whose_answer_was_lost_is_recorded_once(self):
        rq = self.opened()
        self.take("node-c", PEER)
        again = lambda: self.report(rq, "--rev", "1", "--partial", "--result", "half")  # noqa: E731
        self.ways({"node-c>node-b": "cut"})                     # recorded there; nobody heard so
        lost = again()
        self.assertEqual((lost.returncode, lost.stdout), (
            5, "report=%s@node-b delivery=unconfirmed reason=connection-lost server=node-b\n" % rq))
        self.assertIn("Run the same command again", lost.stderr)
        self.ways({"node-c>node-b": "off"})                     # a run that reaches nobody forgets nothing
        self.assertIn("delivery=refused reason=server-unreachable server=node-b", again().stdout)
        self.ways({})
        heard = again()
        self.assertEqual(heard.returncode, 0, heard.stderr)
        self.assertIn("kind=partial revision=1 late=false state=partial delivery=queued-not-delivered via=- "
                      "reason=already-recorded next=- number=1", heard.stdout)
        self.assertEqual([one["n"] for one in self.only()["reports"]], [1])
        self.assertEqual(len(self.take("node-b", LEAD)), 1)
        self.assertIn("number=2", again().stdout)                # that settled it: said once more is a new report

    def test_a_report_that_stopped_before_it_was_sealed_is_finished_by_the_next_run(self):
        rq = self.opened()
        self.take("node-c", PEER)
        again = lambda: self.report(rq, "--rev", "1", "--result", "done")  # noqa: E731
        (self.root / "node-b/dies").touch()
        self.assertIn("delivery=unconfirmed", again().stdout)
        record = self.only()
        self.assertEqual((record["state"], record["reports"], len(record["sending"])), ("open", [], 1))
        heard = again()
        self.assertIn("kind=final revision=1 late=false state=final", heard.stdout)
        self.assertIn("number=1", heard.stdout)
        record = self.only()
        self.assertEqual((record["state"], [one["n"] for one in record["reports"]], record["sending"]), ("final", [1], []))
        self.assertEqual(len(self.take("node-b", LEAD)), 1)

    def test_a_server_that_does_not_answer_a_report_is_said_and_nothing_is_recorded(self):
        rq = self.opened()
        self.take("node-c", PEER)
        self.ways({"node-c>node-b": "off"})
        sent = self.report(rq, "--rev", "1", "--result", "done")
        self.assertEqual((sent.returncode, sent.stdout), (
            5, "report=%s@node-b delivery=refused reason=server-unreachable server=node-b\n" % rq))
        self.assertIn("not sent: node-b - that server is off or cannot be reached", sent.stderr)
        self.assertEqual(self.only()["reports"], [])
        shown = self.run_on("node-c", PEER, "show", rq)          # its letter can still be read and worked on
        self.assertEqual(shown.returncode, 0)
        self.assertIn("Look at it\nand say", shown.stdout)
        self.assertIn("node-b did not show it (that server is off or cannot be reached)", shown.stderr)
        self.ways({})
        self.assertIn("state=final", self.report(rq, "--rev", "1", "--result", "done").stdout)

    def test_a_request_whose_answer_was_lost_is_the_same_request_again(self):
        self.ways({"node-b>node-c": "off"})
        gone = self.request("2b@node-c")
        self.assertEqual((gone.returncode, gone.stdout), (5, "request=- delivery=refused reason=server-unreachable server=node-c\n"))
        self.assertEqual(self.records("node-b"), {})
        self.ways({})
        (self.root / "node-c/dies").touch()                      # it stops there before anything is sealed
        lost = self.request("2b@node-c")
        self.assertRegex(lost.stdout, r"^request=rq-\w+ delivery=unconfirmed reason=\S+ server=node-c\n$")
        rq = lost.stdout[8:17]
        self.assertIn("%s unconfirmed" % rq, self.listed("node-b", LEAD))
        for ways in ({"node-b>node-c": "off"}, {}):              # a run that reaches nobody does not end it
            self.lost_after_find("off") if ways else self.program(self.root / "bin/ssh", servers.SSH)
            self.ways(ways)
            if ways:
                self.assertEqual(self.request("2b@node-c").stdout,
                                 "request=%s delivery=unconfirmed reason=server-unreachable server=node-c\n" % rq)
        sent = self.request("2b@node-c")
        self.assertIn("request=%s delivery=queued-not-delivered" % rq, sent.stdout)
        self.assertEqual((self.only()["state"], len(self.kept("node-c"))), ("open", 1))
        self.assertEqual(len(self.take("node-c", PEER)), 1)
        self.assertNotEqual(self.opened(), rq)                   # settled: the same words again are a new request

    def test_a_letter_that_arrived_unheard_is_confirmed_by_the_report_on_it(self):
        self.server("node-c", [["claude", BOB, "wB:pB3", "peer-b"]], {"2b": ("claude", BOB)})
        self.lost_after_find()
        lost = self.request("2b@node-c")
        self.assertIn("delivery=unconfirmed reason=connection-lost", lost.stdout)
        rq = lost.stdout[8:17]
        self.assertEqual(self.only()["state"], "preparing")
        self.ways({})
        self.take("node-c", PEER)
        self.assertIn("state=final", self.report(rq, "--rev", "1", "--result", "done").stdout)
        self.assertEqual((self.only()["state"], self.only()["sending"]), ("final", []))
        self.assertIn("Look at it\nand say", self.run_on("node-b", LEAD, "show", rq).stdout)

    def test_a_letter_its_reader_confirmed_first_is_still_the_same_command_again(self):
        """The receiving window opens it before the asking one runs the command again, as it was told to."""
        self.lost_after_find()
        rq = self.request("2b@node-c").stdout[8:17]
        self.take("node-c", PEER)
        self.assertEqual(self.run_on("node-c", PEER, "show", rq).returncode, 0)
        self.assertEqual(self.only()["state"], "open")
        self.ways({})
        self.assertIn("request=%s delivery=delivered to=[2b]" % rq, self.request("2b@node-c").stdout)
        self.ways({"node-b>node-c": "cut"})
        self.assertIn("delivery=unconfirmed", self.request(rq, "--rev", "smaller", text="Half").stdout)
        self.take("node-c", PEER)
        self.assertIn("state=partial", self.report(rq, "--partial", "--result", "on it").stdout)
        self.ways({})
        self.assertIn("request=%s delivery=delivered revision=2 supersedes=1" % rq, self.request(rq, "--rev", "smaller", text="Half").stdout)
        record = self.only()
        self.assertEqual(([one["n"] for one in record["revisions"]], record["revisions"][1]["followups"], record["unheard"]), ([1, 2], [], []))
        self.assertEqual((self.take("node-c", PEER), len(self.kept("node-c"))), ([], 2))
        self.assertIn("followup=1", self.request(rq, "--rev", "smaller", text="Half").stdout)     # settled: said once more is meant

    def lost_after_find(self, way="cut"):
        """The look-up is answered; the call that seals goes ``way`` (``cut``: it runs there and its answer is lost)."""
        self.program(self.root / "bin/ssh", servers.SSH.replace(
            'way = json.load', 'asked = sys.stdin.read() if "__arrive" in argv[-1] else ""\nway = json.load', 1).replace(
            'if way == "off":', 'if \'"op": "find"\' in asked: way = "open"\nif way == "off":', 1).replace(
            'stdout=subprocess.DEVNULL if way == "cut" else None)', 'input=asked.encode(), '
            'stdout=subprocess.DEVNULL if way == "cut" else None)', 1))
        self.ways({"node-b>node-c": way})

    # --- (4): a new revision, a follow-up and a cancel

    def test_a_new_revision_replaces_the_old_one_and_a_report_on_the_old_one_is_late(self):
        rq = self.opened()
        self.take("node-c", PEER)
        sent = self.request(rq, "--rev", "smaller", text="Only the first half")
        self.assertEqual(sent.returncode, 0, sent.stdout + sent.stderr)
        self.assertRegex(sent.stdout, r"^request=%s delivery=queued-not-delivered revision=2 supersedes=1 to=\[2b\] .*server=node-c\n$" % rq)
        got, = self.take("node-c", PEER)
        self.assertIn("│ 판 2 smaller │", got["text"])
        late = self.report(rq, "--rev", "1", "--result", "for the first one")
        self.assertIn("kind=final revision=1 late=true state=open", late.stdout)
        self.assertIn("%s@node-b open" % rq, self.listed())
        self.assertIn("--rev 2", self.listed())
        self.assertIn("kind=final revision=2 late=false state=final", self.report(rq, "--result", "done").stdout)
        texts = self.answers()
        self.assertIn("늦은 답", texts[0])
        self.assertIn("최종 │ done", texts[1])
        refused = self.request(rq, "--rev", "third", text="More")
        self.assertEqual(refused.stdout, "request=%s delivery=refused reason=request-closed\n" % rq)

    def test_a_revision_replaced_before_it_was_taken_is_never_handed_over(self):
        for harness, sid in (("claude", BOB), ("opencode", "ses_bob")):
            with self.subTest(harness=harness):
                self.setUp()
                self.server("node-c", [[harness, sid, "wB:pB3", "peer-b"]], {"2b": (harness, sid)})
                rq = self.opened()
                self.assertEqual(self.request(rq, "--rev", "2", text="Only this").returncode, 0)
                self.assertEqual(self.request(rq, text="And this").returncode, 0)          # a follow-up of it
                states = self.look("node-c", "print(json.dumps([[row['request']['revision'], row['request']['role'], "
                                   "steward.peer_message._request_send_held(row, row['to'])] for row in pr._letters(%r)[1]]))"
                                   % (rq + "@node-b"))
                self.assertEqual(states, [[1, "request", True], [2, "request", False], [2, "followup", False]])
                self.assertEqual(self.request(rq, "--cancel").stdout, "request=%s state=cancelled notice=not-needed\n" % rq)
                self.assertEqual(self.listed(who="%s:%s" % (harness, sid)), "requests=none\n")

    def test_a_cancel_shows_in_the_window_that_had_it(self):
        rq = self.opened("--title", "Look")
        self.take("node-c", PEER)
        done = self.request(rq, "--cancel", "--reason", "no longer needed")
        self.assertEqual(done.stdout, "request=%s state=cancelled notice=queued-not-delivered\n" % rq)
        got, = self.take("node-c", PEER)
        self.assertTrue(got["text"].startswith("[요청 취소 %s] [74@node-b] │ Look │ 이유 no longer needed" % rq), got["text"])
        self.assertEqual(self.listed(), "requests=none\n")
        self.assertIn("late=true state=cancelled", self.report(rq, "--rev", "1", "--result", "done anyway").stdout)

    def test_a_cancel_the_other_server_did_not_hear_is_told_by_the_same_command(self):
        rq = self.opened()
        self.take("node-c", PEER)
        self.ways({"node-b>node-c": "off"})
        done = self.request(rq, "--cancel")
        self.assertEqual((done.returncode, done.stdout), (
            5, "request=%s state=cancelled notice=unconfirmed reason=server-unreachable server=node-c\n" % rq))
        self.assertEqual(self.only()["state"], "cancelled")
        self.ways({"node-b>node-c": "cut"})
        self.assertIn("reason=connection-lost", self.request(rq, "--cancel").stdout)
        self.ways({})
        self.assertEqual(self.request(rq, "--cancel").stdout, "request=%s state=cancelled notice=queued-not-delivered\n" % rq)
        self.assertEqual(len(self.take("node-c", PEER)), 1)
        self.assertIn("reason=request-closed", self.request(rq, "--cancel").stdout)

    # --- (5): who may report

    def test_a_session_that_did_not_receive_it_is_refused_as_before(self):
        self.server("node-c", [["claude", BOB, "wB:pB3", "peer-b"], ["claude", CAROL, "wB:pB4", "other"]],
                    {"2b": ("claude", BOB), "3c": ("claude", CAROL)})
        rq = self.opened()
        self.take("node-c", PEER)
        before = len(self.calls())
        for who, name, reason in (("claude:" + CAROL, rq, "reporter-not-recipient"), (PEER, "rq-000000", "request-unknown")):
            sent = self.report(name, "--rev", "1", "--result", "mine", who=who)
            self.assertEqual((sent.returncode, sent.stdout), (1, "report=%s delivery=refused reason=%s\n" % (name, reason)))
        self.assertEqual(self.run_on("node-c", "claude:" + CAROL, "show", rq).stdout, "request=%s reason=not-a-party\n" % rq)
        self.assertEqual(self.run_on("node-c", PEER, "request", rq, "--cancel").stdout,
                         "request=%s delivery=refused reason=not-the-requester\n" % rq)
        self.assertEqual(len(self.calls()), before)                 # this server's own letters answer that
        self.assertEqual(self.only()["reports"], [])

    # --- the seat goes on, on either server

    def test_successors_on_both_servers_answer_and_are_answered(self):
        rq = self.opened()
        self.take("node-c", PEER)
        next_peer, next_lead = "c3c3c3c3-0000-4000-8000-00000000000c", "d4d4d4d4-0000-4000-8000-00000000000b"
        self.server("node-c", [["claude", next_peer, "wB:pB3", "peer-b"]], {"2b": ("claude", BOB), "4d": ("claude", next_peer)})
        (self.root / "node-c/moved.json").write_text(json.dumps([[["claude", BOB], ["claude", next_peer]]]))
        self.server("node-b", [["claude", next_lead, "wA:pA1", "lead"]], {"74": ("claude", ALICE), "5e": ("claude", next_lead)})
        (self.root / "node-b/moved.json").write_text(json.dumps([[["claude", ALICE], ["claude", next_lead]]]))
        self.assertEqual(self.look("node-b", self.AGE % 4), [1, 0])       # its reminder goes on with the seat as well
        got, = self.take("node-c", "claude:" + next_peer)
        self.assertIn("한 번 되묻습니다", got["text"])
        self.assertIn(rq + "@node-b open", self.listed(who="claude:" + next_peer))
        self.assertIn("reporter-not-recipient", self.report(rq, "--rev", "1", "--result", "old one").stdout)
        part = self.report(rq, "--partial", "--rev", "1", "--result", "half", who="claude:" + next_peer)
        self.assertIn("kind=partial revision=1 late=false state=partial", part.stdout)
        got, = self.take("node-b", "claude:" + next_lead)
        self.assertIn("[요청 답 %s]" % rq, got["text"])
        self.assertEqual(self.only()["recipient"]["session_id"], next_peer)
        sent = self.request(rq, "--rev", "2", text="Then this", who="claude:" + next_lead)
        self.assertIn("revision=2 supersedes=1 to=[4d]", sent.stdout)
        self.assertEqual(len(self.take("node-c", "claude:" + next_peer)), 1)

    # --- (6): what does not cross

    def test_a_discussion_and_a_route_do_not_cross(self):
        for option, what in ((["--discussion"], "discussion"), (["--route", "rt-0123456789abcdef"], "route")):
            with self.subTest(what=what):
                sent = self.request("2b@node-c", *option)
                self.assertEqual((sent.returncode, sent.stdout), (
                    5, "request=- delivery=refused reason=%s-to-another-server-unsupported server=node-c hint=send-a-plain-request\n" % what))
                self.assertIn("cannot", sent.stderr)
        self.assertEqual((self.calls(), self.records("node-b"), self.kept("node-c")), ([], {}, []))

    # --- (7): one side is older

    def test_an_older_release_there_stops_the_request_whole(self):
        for sign in ("older", "old"):
            with self.subTest(sign=sign):
                (self.root / "node-c" / sign).touch()
                sent = self.request("2b@node-c")
                self.assertEqual((sent.returncode, sent.stdout), (5, "request=- delivery=refused reason=hearting-too-old server=node-c\n"))
                self.assertIn("the Hearting on that server has to be updated first", sent.stderr)
                self.assertEqual((self.kept("node-c"), self.records("node-b")), ([], {}))
                (self.root / "node-c" / sign).unlink()

    def test_a_server_that_went_back_to_an_older_release_takes_nothing_half(self):
        rq = self.opened()
        self.take("node-c", PEER)
        (self.root / "node-c/older").touch()
        sent = self.request(rq, "--rev", "2", text="New")
        self.assertIn("request=%s delivery=refused reason=hearting-too-old server=node-c" % rq, sent.stdout)
        self.assertEqual((len(self.kept("node-c")), len(self.only()["revisions"]), self.only()["sending"]), (1, 1, []))
        (self.root / "node-c/older").unlink()
        (self.root / "node-b/older").touch()
        self.assertIn("delivery=refused reason=hearting-too-old server=node-b", self.report(rq, "--rev", "1", "--result", "done").stdout)
        self.assertEqual(self.only()["reports"], [])

    # --- the lists that show received work, without asking anyone

    def test_received_lists_name_it_from_the_sealed_letters_alone(self):
        rq = self.opened("--title", "Look at it")
        self.take("node-c", PEER)
        before = len(self.calls())
        self.assertIn("← %s@node-b open 74@node-b │ Look at it\n  hearting run peer-steward report %s@node-b --rev 1" % (rq, rq),
                      self.listed())
        seen = self.look("node-c", """
sys.path.insert(0, os.path.join(os.path.dirname(pr.__file__), "..", "tools"))
from types import SimpleNamespace
from fleet import details, session_board, session_panel
import session_shell, time
me = ("claude", %r)
found = details._peer_requests([SimpleNamespace(harness=me[0], session_id=me[1])], [])
views, watched = session_shell._request_views(*me, time.time())
row, = session_panel.request_rows(views, time.time(), lambda h, s: "99")
print(json.dumps({"fleet": found["sides"], "board": session_board.open_requests({"claude:" + me[1]}),
                  "panel": [row[key] for key in ("id", "way", "who", "title", "status", "body")],
                  "load": pr.recipient_load(*me), "watched": any(one.endswith(views[0]["record"]["revisions"][0]["transfer_ref"] + ".json")
                                                                 for one in watched)}))
""" % BOB)
        self.assertEqual(seen["fleet"], {PEER: [[rq + "@node-b", "in"]]})
        self.assertEqual(seen["board"], 1)
        self.assertEqual(seen["panel"][:4], [rq + "@node-b", "←", "[74@node-b]", "Look at it"])
        self.assertEqual(seen["panel"][5], ["Look at it", "and say"])
        self.assertTrue(seen["watched"])
        self.assertEqual(len(self.calls()), before)
        # Without the index (an older release wrote it) the letters alone bring the list back.
        index, = (self.root / "node-c").glob(".local/state/**/requests/index.json")
        index.write_text(json.dumps({"schema": "peer-request-index-v2", "parties": {}}))
        self.assertIn(rq + "@node-b open", self.listed())
        self.assertEqual(self.records("node-c"), {})

    def test_the_steward_check_counts_one_that_waits_and_not_one_taken_back(self):
        rq = self.opened()
        count = "import steward_check\nprint(json.dumps(steward_check._pending_count(steward.peer_message, 'claude', %r)))" % BOB
        self.assertEqual(self.look("node-c", count), 1)
        self.request(rq, "--cancel")
        self.assertEqual(self.look("node-c", count), 0)
        sent = self.opened()
        self.assertEqual(self.look("node-b", "import steward_check\nprint(json.dumps(sorted(steward_check._sent_open_requests("
                                   "[%r], 'claude', %r))))" % (sent, ALICE)), [sent])

    def test_the_seven_day_history_keeps_the_letter_of_an_open_request(self):
        rq = self.opened()
        self.take("node-c", PEER)
        prune = """
import peer_steward_duties as duties, time
print(json.dumps(duties._prune_received_peer_history(now=time.time() + %d * 86400)["removed"]))"""
        self.assertEqual(self.look("node-c", prune % 8), 0)
        self.look("node-c", "import time\nnow = time.time\ntime.time = lambda: now() + 10 * 86400\n"
                  "record = pr.load(%r + '@node-b')\npr.told(record, 'open')\nprint('null')" % rq)       # its server spoke of it on day 10
        self.assertEqual(self.look("node-c", prune % 20), 0)
        self.assertEqual(self.look("node-c", prune % 25), 1)          # nothing was heard of it for the retention period
        self.assertEqual(self.listed(), "requests=none\n")
        self.assertIn("reason=request-unknown", self.report(rq, "--rev", "1", "--result", "done").stdout)

    # --- numbers two servers gave alike

    def test_the_same_number_on_two_servers_is_two_requests(self):
        rq = self.opened("--title", "From b")
        self.take("node-c", PEER)
        self.look("node-c", """
me, other = {"harness": "claude", "session_id": %r}, {"harness": "claude", "session_id": %r}
record, entry = pr.open_request(me, other, title="Local")
os.rename(pr._record_path(record["id"]), pr._record_path(%r))
path = pr._record_path(%r); kept = json.loads(path.read_text()); kept["id"], kept["state"] = %r, "cancelled"; path.write_text(json.dumps(kept))
print("null")""" % (CAROL, "e5e5e5e5-0000-4000-8000-00000000000e", rq, rq, rq))
        self.assertIn("title=From b", self.run_on("node-c", PEER, "show", rq).stdout)
        self.assertIn("state=final", self.report(rq, "--rev", "1", "--result", "done").stdout)
        self.assertEqual(self.only()["state"], "final")

    # --- the asking server's own clock

    AGE = """
import peer_servers, time
answer = pr.maintain(time.time() + %d * 86400)
for child in peer_servers._NOTICES: child.wait(30)
print(json.dumps([answer["reasked"], answer["expired"]]))"""

    def test_a_seat_that_went_on_twice_still_answers(self):
        """B reports nothing, C in part, D the rest: the record there names C when D asks."""
        rq = self.opened()
        self.take("node-c", PEER)
        third = "d4d4d4d4-0000-4000-8000-00000000000d"
        moves = [[["claude", BOB], ["claude", CAROL]], [["claude", CAROL], ["claude", third]]]
        tags = {"2b": ("claude", BOB), "3c": ("claude", CAROL), "4d": ("claude", third)}
        self.server("node-c", [["claude", CAROL, "wB:pB3", "peer-b"]], tags)
        (self.root / "node-c/moved.json").write_text(json.dumps(moves[:1]))
        self.assertIn("state=partial", self.report(rq, "--rev", "1", "--partial", "--result", "half", who="claude:" + CAROL).stdout)
        self.assertEqual(self.only()["recipient"]["session_id"], CAROL)
        self.server("node-c", [["claude", third, "wB:pB3", "peer-b"]], tags)
        (self.root / "node-c/moved.json").write_text(json.dumps(moves))
        self.assertIn(rq + "@node-b partial", self.listed(who="claude:" + third))
        shown = self.run_on("node-c", "claude:" + third, "show", rq)
        self.assertEqual(shown.returncode, 0, shown.stdout)
        self.assertIn("report-final: ", shown.stdout)
        self.assertEqual(self.only()["recipient"]["session_id"], third)
        # The first window may read it again, as on one server, and takes nobody's place by that.
        old = self.run_on("node-c", PEER, "show", rq)
        self.assertEqual(old.returncode, 0, old.stdout)
        self.assertNotIn("report-final: ", old.stdout)
        self.assertEqual(self.only()["recipient"]["session_id"], third)
        self.assertIn("reporter-not-recipient", self.report(rq, "--rev", "1", "--result", "done", who="claude:" + CAROL).stdout)
        self.assertIn("late=false state=final", self.report(rq, "--rev", "1", "--result", "done", who="claude:" + third).stdout)

    def test_the_same_words_after_their_answer_was_read_are_a_new_request(self):
        self.lost_after_find()
        rq = self.request("2b@node-c").stdout[8:17]
        self.ways({})
        self.take("node-c", PEER)
        self.assertIn("state=final", self.report(rq, "--rev", "1", "--result", "done").stdout)
        self.assertIn("request=%s delivery=delivered" % rq, self.request("2b@node-c").stdout)   # its report is still unread
        self.lost_after_find()
        rq = self.request("2b@node-c", text="Another").stdout[8:17]
        self.ways({})
        self.take("node-c", PEER)
        self.report(rq, "--rev", "1", "--result", "done")
        self.assertEqual(len(self.answers()), 2)
        self.assertNotEqual(self.opened(text="Another"), rq)
        self.assertEqual(len(self.take("node-c", PEER)), 1)

    def test_the_reader_is_told_what_its_own_server_knows_of_each_letter(self):
        rq = self.opened()
        self.take("node-c", PEER)
        self.request(rq, "--rev", "2", text="Not taken in yet")
        shown = self.run_on("node-c", PEER, "show", rq).stdout
        self.assertIn("revision=1 state=superseded label= delivery=seen\n", shown)
        self.assertRegex(shown, r"revision=2 state=current label=2 delivery=awaiting delivery")

    def test_a_record_that_cannot_be_read_now_does_not_end_the_letter(self):
        rq = self.opened()
        path, = (self.root / "node-b").glob(".local/state/**/requests/%s.json" % rq)
        kept = path.read_text()
        path.write_text(kept[:40])
        self.assertIn("delivery=refused reason=request-unreadable server=node-b", self.report(rq, "--rev", "1", "--result", "done").stdout)
        self.assertIn(rq + "@node-b open", self.listed())
        path.write_text(kept)
        self.assertEqual(len(self.take("node-c", PEER)), 1)
        self.assertIn("state=final", self.report(rq, "--rev", "1", "--result", "done").stdout)
        path.unlink()                                             # gone for good: nothing is left to answer
        other = self.look("node-c", "pr.take_place({'id': 'rq-ffffff', 'role': 'request'}, {}, {'harness': 'claude', 'session_id': 'x'}, "
                          "server='node-b')\nprint(json.dumps(sorted(pr.requests_there())))")
        self.assertEqual(other, [rq + "@node-b"])

    def test_a_new_revision_finds_the_successor_and_the_record_names_it(self):
        rq = self.opened()
        self.take("node-c", PEER)
        self.server("node-c", [["claude", CAROL, "wB:pB3", "peer-b"]], {"2b": ("claude", BOB), "4d": ("claude", CAROL)})
        (self.root / "node-c/moved.json").write_text(json.dumps([[["claude", BOB], ["claude", CAROL]]]))
        self.assertIn("revision=2 supersedes=1 to=[4d]", self.request(rq, "--rev", "2", text="Then this").stdout)
        self.assertEqual((self.only()["recipient"]["session_id"], self.only()["recipient"]["name"]), (CAROL, "4d@node-c"))
        self.assertIn("state=final", self.report(rq, "--result", "done", "--rev", "2", who="claude:" + CAROL).stdout)

    def test_the_reminder_and_the_expiry_reach_the_other_server(self):
        rq = self.opened()
        self.take("node-c", PEER)
        age = self.AGE
        self.assertEqual(self.look("node-b", age % 4), [1, 0])
        got, = self.take("node-c", PEER)
        self.assertIn("[요청 %s]" % rq, got["text"])
        self.assertIn("한 번 되묻습니다", got["text"])
        self.assertEqual(self.look("node-b", age % 9), [0, 1])
        self.assertEqual(self.only()["state"], "cancelled")
        told, = self.take("node-b", LEAD)
        self.assertIn("요청 %s 만료" % rq, told["text"])
        self.assertEqual((self.take("node-c", PEER), self.listed()), ([], "requests=none\n"))


if __name__ == "__main__":
    unittest.main()
