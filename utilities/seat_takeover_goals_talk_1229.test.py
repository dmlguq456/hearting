#!/usr/bin/env python3
"""12-29: a window that took a seat on goes on with the goals and the open discussion of the window before it (the person, 12-28: "인계를 해도
패널에 뜨는건 다 안넘어온 느낌인데?"). Real hand-over records in a private state folder, the three harnesses mixed.

1. [98] claude, then [86] codex, then [a0] claude: the goal titled 「감독 [98]」 and the discussion stand in [a0] alone, under its number;
2. a stranger that has the old number now gets nothing, handed on or not, and a supervisor that left the work to others keeps its goal;
3. one route handed over, a forked seat and a lineage nobody can read move nothing;
4. what the earlier window does after the hand-over is its own;
5. the card's goal line, the steward check's and every `discuss` command go on, a round too, and no record is rewritten;
6. a drawing reads the lineage no more often than before.
"""
import os
import sys

if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):
    os.execv(sys.executable, [
        sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"),
        "--direct-run", sys.executable, *sys.orig_argv[1:],
    ])

import importlib.util
import json
import tempfile
import time
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "tools"), str(ROOT / "utilities")]
import dispatch_seat_handover as handover  # noqa: E402

LINEAGE, SUCCESSOR = handover.lineage_graph, handover.session_successor        # (the rounds' fixture replaces both)


def load(name):
    spec = importlib.util.spec_from_file_location("_takeover_1229_" + name, Path(__file__).with_name(name + ".test.py"))
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


goals, records, rounds = load("goal_line"), load("discussion_record_1222"), load("discussion_rounds_1222")
import session_shell  # noqa: E402
import session_tidy as st  # noqa: E402
from fleet import discussion_record as R  # noqa: E402
from peer_read_context import PeerReadContext  # noqa: E402

G, SC = goals.G, goals.SC
FIRST = ("claude", "98989898-aaaa-4bbb-8ccc-000000000098")
SECOND = ("codex", "01a28686-aaaa-7bbb-8ccc-000000000086")
LAST = ("claude", "a0a0a0a0-aaaa-4bbb-8ccc-0000000000a0")
STRANGER = ("opencode", "ses_stranger0000000000000000")
WORKER = ("codex", "01a25a5a-aaaa-7bbb-8ccc-00000000005a")
HEIR = ("opencode", "ses_heir00000000000000000000")
TAGS = {FIRST: "98", SECOND: "86", LAST: "a0", STRANGER: "c1", WORKER: "5a", HEIR: "e7"}
NOON = datetime.fromisoformat("2026-12-24T12:00:00+00:00").timestamp()
HOUR = 3600
_seat_number = iter(range(1, 10_000))


def hand(old, new, at, source="retire"):
    """One recorded hand-over, in the taker's own ledger."""
    st._append_ledger_entry(st.Seat("pane", "takeover-%d" % next(_seat_number)), {
        "event": "handover", "source": source, "ts": at, "harness": new[0], "sid": new[1],
        "from": {"harness": old[0], "sid": old[1]}, "bindings": []})


def numbers(tags, since=None):
    """The number snapshot: who holds which number, and since when (long ago unless told)."""
    path = Path(os.environ["XDG_STATE_HOME"]) / "agent-fleet/tag-assignments.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"version": 1, "assignments": [
        {"harness": key[0], "session_id": key[1], "tag": tag, "first_seen": (since or {}).get(key, 1.0), "started_at": 1.0}
        for key, tag in tags.items()]}), encoding="utf-8")


class Goals(goals.CardBase):
    def setUp(self):
        super().setUp()
        for held in (G._launches, G._reads, G._complete, G._begun):
            held.clear()
        for patch in (mock.patch.dict(os.environ, {"XDG_STATE_HOME": str(self.repo / "state")}),
                      *(mock.patch.object(G, name, value) for name, value in
                        (("_LOOK_SECONDS", 0), ("_LOOK_WAIT", 5), ("_FIRST_READ_SECONDS", 5)))):
            patch.start()
            self.addCleanup(patch.stop)
        session_shell.registry_root()
        self.one = self.goal("GOAL-ONE.md", goals.DOC.replace("감독)", "감독 [98])"))
        numbers(TAGS)

    def work(self, who, hour, path=None):
        """Work for the goal, launched by ``who`` at that hour after noon."""
        route = self.launch(f"목표 글: {path or self.one}", sid=who[1], harness=who[0])
        *before, row = self.jobs.read_text(encoding="utf-8").splitlines(keepends=True)
        self.jobs.write_text("".join([*before, time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(NOON + hour * HOUR)) + row[19:]]),
                             encoding="utf-8")
        return route

    def twice(self):
        """[98] launched work, handed its seat to [86], which launched some and handed it to [a0]."""
        self.work(FIRST, 0)
        hand(FIRST, SECOND, NOON + 1 * HOUR)
        self.work(SECOND, 2)
        hand(SECOND, LAST, NOON + 3 * HOUR)

    def headings(self, who, *running, seats=None, at=5):
        panel = {"routes": [{"id": route["route_id"], "kind": "working", "state": "working"} for route in running]}
        view = {"session_doers": {"\0".join(key): {} for key in TAGS}}
        seats = session_shell._seats_moved(PeerReadContext()) if seats is None else seats
        with mock.patch.object(G.time, "time", return_value=NOON + at * HOUR):
            return (session_shell._panel_goals(*who, panel, view, str(self.repo), seats) or {"mine": []})["mine"]

    def shown(self, *who, **more):
        """``{number of the window: (number on the heading, who worked on it)}`` where the goal stands."""
        found = {}
        for key in who or TAGS:
            for goal in self.headings(key, **more):
                found[TAGS[key]] = goal["own"]["tag"], [end["tag"] for end in goal.get("worked", ())]
        return found

    def test_1_the_goal_goes_with_the_seat_twice_over(self):
        self.twice()
        self.assertEqual(self.shown(), {"a0": ("a0", [])})
        mine, = self.headings(LAST)
        self.assertEqual((mine["own"], mine["path"]), ({"tag": "a0", "key": "hb_claude", "me": True}, str(self.one)))
        self.assertIn("감독 [98]", self.one.read_text(encoding="utf-8"))
        # The earlier windows closed, their numbers gone: the same.
        numbers({LAST: "a0", STRANGER: "c1"})
        self.assertEqual(self.shown(LAST, STRANGER, FIRST, SECOND), {"a0": ("a0", [])})

    def test_1_a_window_that_works_for_it_names_the_one_that_took_it_on(self):
        self.twice()
        self.work(WORKER, 4)
        self.assertEqual(self.shown(), {"a0": ("a0", ["5a"]), "5a": ("a0", ["5a"])})
        # The earlier window with work of it still running in its box keeps the heading that box stands under.
        running = self.work(FIRST, 0)
        self.assertEqual(self.headings(FIRST, running)[0]["own"]["tag"], "a0")

    def test_1_a_goal_titled_with_no_number_goes_on_too(self):
        plain = self.goal("GOAL-PLAIN.md", goals.DOC)
        self.one.unlink()                                # ([98]'s own would go on with the seat beside it)
        self.work(FIRST, 0, plain)
        hand(FIRST, SECOND, NOON + HOUR)
        at = 30                                          # (a day after the launch: nobody works on it any more)
        self.assertEqual([len(self.headings(who, at=at)) for who in (FIRST, SECOND, LAST)], [0, 1, 0])

    def test_2_a_stranger_with_the_old_number_does_not_get_it(self):
        self.twice()
        numbers({STRANGER: "98", LAST: "a0"}, {STRANGER: NOON + 4 * HOUR})
        self.assertEqual([len(self.headings(who)) for who in (STRANGER, LAST)], [0, 1])
        self.assertEqual(self.headings(LAST)[0]["own"]["tag"], "a0")
        # The window that took the seat on starts the same route again, later than the stranger came.
        row = self.jobs.read_text(encoding="utf-8").splitlines(keepends=True)[0]
        with self.jobs.open("a", encoding="utf-8") as jobs:
            jobs.write(time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(NOON + 4.5 * HOUR)) + row[19:].replace(FIRST[1], LAST[1]))
        self.assertEqual([len(self.headings(who)) for who in (STRANGER, LAST)], [0, 1])

    def test_2_a_supervisor_that_left_the_work_to_others_keeps_it(self):
        self.work(WORKER, 0)
        hand(WORKER, HEIR, NOON + HOUR)
        self.assertEqual(self.shown(), {"98": ("98", ["e7"]), "e7": ("98", ["e7"])})
        self.assertEqual(self.shown(at=30), {"98": ("98", [])})           # who worked on it stands there for a day
        # Its own seat handed on, its window still open: the goal goes along though it launched nothing.
        hand(FIRST, LAST, NOON + 2 * HOUR)
        self.assertEqual(self.shown(at=30), {"a0": ("a0", [])})

    def test_2_a_number_given_anew_brings_no_goal_and_one_that_came_back_does(self):
        # [98] closed with no hand-over: whoever has the number since is not the window that set the goal.
        self.work(FIRST, 0)
        late = {STRANGER: NOON + 4 * HOUR}
        numbers({STRANGER: "98"}, late)
        self.assertEqual(self.headings(STRANGER), [])
        self.spoke(STRANGER, NOON + 4 * HOUR)
        self.assertEqual(self.headings(STRANGER), [])
        # Work of its own for the goal makes it a window of it, as before.
        self.work(STRANGER, 4.5)
        self.assertEqual(self.headings(STRANGER)[0]["own"], {"tag": "98", "key": "hb_opencode", "me": True})
        # A supervisor that left all the work to others closed and came back, so its number is written anew: the goal is still its own.
        self.jobs.write_text("", encoding="utf-8")
        G._launches.clear()
        self.work(WORKER, 0)
        numbers({FIRST: "98", WORKER: "5a"}, {FIRST: NOON + 4 * HOUR})
        self.assertEqual(self.shown(FIRST, WORKER, at=30), {})
        self.spoke(FIRST, NOON - 9 * HOUR)
        self.assertEqual(self.shown(FIRST, WORKER, at=30), {"98": ("98", [])})
        # The same after a ``/clear`` there: the conversation is new, its seat is not.
        hand(FIRST, LAST, NOON + 3 * HOUR)
        numbers({LAST: "98", WORKER: "5a"}, {LAST: NOON + 4 * HOUR})
        self.spoke(LAST, NOON + 3 * HOUR)
        self.assertEqual(len(self.headings(LAST, at=30)), 1)

    def spoke(self, who, at):
        """The first line of this conversation's timeline."""
        from fleet import titles
        self.assertTrue(titles.append_timeline(who[1], {"at": at, "kind": "prompt", "text": "처음 말씀"}, harness=who[0], now=at))

    def test_2_two_seats_that_worked_on_it_both_have_it(self):
        self.work(WORKER, 0)
        self.work(SECOND, 1)
        hand(WORKER, HEIR, NOON + 2 * HOUR)
        hand(SECOND, LAST, NOON + 2 * HOUR)
        numbers({key: tag for key, tag in TAGS.items() if key != FIRST})
        # (12-31: one number on every panel, that of the one that worked on it first)
        self.assertEqual(self.shown(LAST, HEIR, STRANGER), {"a0": ("e7", ["a0"]), "e7": ("e7", ["a0"])})
        self.work(STRANGER, 3)
        self.assertEqual(self.headings(STRANGER)[0]["own"]["tag"], "e7")

    def everywhere(self, *who, **more):
        """The number and color a goal has on each of these windows' panels."""
        return [[{key: value for key, value in goal.get("own", {}).items() if key != "me"} for goal in self.headings(key, **more)] for key in who]

    def test_6_a_goal_has_one_number_and_color_on_every_panel(self):
        """12-31 (the person: "GOAL에 뜨는 세션이 있는것도 있고 없는것도 있고, 세션 번호에 컬러가 없는것도 있는데 무슨 차이지?")."""
        far = self.repo / "other/.agent_reports/research/topic/GOAL-FAR.md"            # another project's, not in its inputs folder either
        far.parent.mkdir(parents=True)
        far.write_text(goals.DOC.replace("감독)", "감독 [98])"), encoding="utf-8")
        self.one.unlink()
        self.work(FIRST, -240, far)                                                    # ten days before the last work
        hand(FIRST, LAST, NOON - 200 * HOUR)
        self.work(WORKER, 0, far)
        self.work(STRANGER, 1, far)
        numbers({key: tag for key, tag in TAGS.items() if key != FIRST})
        self.assertEqual(self.everywhere(WORKER, STRANGER, LAST), [[{"tag": "a0", "key": "hb_claude"}]] * 3)
        # Its number is another window's by now, and nobody took the seat on: the number alone, in no window's color.
        numbers({HEIR: "98", WORKER: "5a", STRANGER: "c1"}, {HEIR: NOON + 2 * HOUR})
        self.assertEqual(self.everywhere(WORKER, STRANGER, HEIR, seats={}), [[{"tag": "98", "key": "hb_other"}]] * 2 + [[]])

    def test_6_a_title_with_no_number_shows_who_launched_work_for_it_first(self):
        plain = self.goal("GOAL-PLAIN.md", goals.DOC)
        self.one.unlink()
        self.work(FIRST, -240, plain)
        for hour, who in enumerate((WORKER, STRANGER, FIRST)):
            self.work(who, hour, plain)
        self.assertEqual(self.everywhere(FIRST, WORKER, STRANGER), [[{"tag": "98", "key": "hb_claude"}]] * 3)
        self.assertEqual([end["tag"] for end in self.headings(WORKER)[0]["worked"]], ["c1", "5a"])      # (not again among who worked on it)
        hand(FIRST, LAST, NOON + 4 * HOUR)
        self.assertEqual(self.everywhere(LAST, WORKER, STRANGER), [[{"tag": "a0", "key": "hb_claude"}]] * 3)
        # An open window the panel's list of sessions leaves out (its model is not known yet) keeps its color; one that closed has no number.
        with mock.patch.dict(TAGS, clear=False):
            del TAGS[LAST]
            numbers({**TAGS, LAST: "a0"})
            self.assertEqual(self.everywhere(WORKER, STRANGER), [[{"tag": "a0", "key": "hb_claude"}]] * 2)
            numbers(TAGS)
            self.assertEqual(self.everywhere(WORKER, STRANGER), [[{}]] * 2)

    def test_6_a_number_waits_until_the_whole_registry_was_read(self):
        """A stalled drive holds no panel; the goal stands without a number, never with one that changes later."""
        plain, gate, real = self.goal("GOAL-PLAIN.md", goals.DOC), __import__("threading").Event(), G._launched_for
        self.addCleanup(gate.set)
        self.one.unlink()
        self.work(FIRST, -240, plain)
        self.work(WORKER, 0, plain)
        with mock.patch.object(G, "_launched_for", lambda jobs: (gate.wait(20), real(jobs))[1]), mock.patch.object(G, "_LOOK_WAIT", 0.05):
            began = time.monotonic()
            self.assertEqual(self.everywhere(WORKER), [[{}]])
            self.assertLess(time.monotonic() - began, 5)
            gate.set()
            deadline = time.monotonic() + 10
            while G._asking and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertEqual(self.everywhere(WORKER), [[{"tag": "98", "key": "hb_claude"}]])

    def test_6_a_goal_s_first_work_shows_its_number_at_once(self):
        """The whole registry was read before: a launch made since is read then, not at the next look minutes later."""
        self.work(WORKER, 0)
        self.headings(WORKER)
        plain = self.goal("GOAL-PLAIN.md", goals.DOC)
        self.work(WORKER, 1, plain)
        self.assertIn([{"tag": "5a", "key": "hb_" + WORKER[0]}], [[own] for own in self.everywhere(WORKER)[0]])

    def test_3_one_route_handed_over_moves_no_goal(self):
        self.work(FIRST, 0)
        before = self.shown()
        hand(FIRST, LAST, NOON + HOUR, source="assign")
        self.assertEqual(handover.seats_moved(), {})
        self.assertEqual(self.shown(), before)
        self.assertEqual(before, {"98": ("98", [])})

    def test_3_a_fork_or_an_unread_lineage_is_no_hand_over(self):
        self.twice()
        self.work(WORKER, 4)
        plain = json.dumps([self.headings(who, seats={}) for who in TAGS])
        hand(FIRST, STRANGER, NOON + 1.5 * HOUR)
        hand(SECOND, STRANGER, NOON + 3.5 * HOUR)
        self.assertEqual(handover.seats_moved(), {})
        self.assertEqual(json.dumps([self.headings(who) for who in TAGS]), plain)
        with mock.patch.object(handover, "_lineage_signature", side_effect=OSError("unread")):
            self.assertEqual(handover.seats_moved(), {})
            self.assertEqual(json.dumps([self.headings(who) for who in TAGS]), plain)

    def test_4_what_the_earlier_window_launches_later_is_its_own(self):
        self.twice()
        later = self.goal("GOAL-LATER.md", goals.DOC.replace("감독)", "감독 [98])"))
        self.work(FIRST, 4, later)
        self.assertEqual([[Path(goal["path"]).name for goal in self.headings(who)] for who in (FIRST, SECOND, LAST)],
                         [["GOAL-LATER.md"], [], ["GOAL-ONE.md"]])
        self.assertEqual(self.headings(FIRST)[0]["own"]["tag"], "98")

    def lines(self, who):
        """The goal documents of the card this window saves and of its steward check."""
        saved = st.take_goal_lines(self.save(goals.BODY, *who))[1]
        return [[G.written_name(line) for line in found] for found in (saved, SC.goal_lines([who[1]]))]

    def test_5_the_card_and_the_steward_check_go_on(self):
        self.twice()
        for who in (FIRST, SECOND):
            self.jobs.write_text("".join(row for row in self.jobs.read_text(encoding="utf-8").splitlines(keepends=True)
                                         if SECOND[1] not in row), encoding="utf-8")
        self.assertEqual(self.lines(LAST), [["GOAL-ONE.md"], ["GOAL-ONE.md"]])
        self.assertEqual(self.lines(STRANGER), [[], []])
        later = self.goal("GOAL-LATER.md")
        self.work(FIRST, 4, later)                                         # after its seat went on
        self.assertEqual(self.lines(LAST), [["GOAL-ONE.md"], ["GOAL-ONE.md"]])
        self.assertEqual(self.lines(FIRST), [["GOAL-LATER.md"], ["GOAL-LATER.md", "GOAL-ONE.md"]])

    def test_5_the_check_of_the_window_that_took_the_seat_on_names_the_stalled_goals(self):
        """However long ago the earlier window set and left them; another number's goal and another project's are not named."""
        day = 24 * HOUR
        left = [self.goal(f"GOAL-{name}.md", goals.DOC.replace("감독)", "감독 [98])")) for name in ("LEFT", "NEVER")]
        theirs = self.goal("GOAL-THEIRS.md", goals.DOC.replace("감독)", "감독 [c1])"))
        far = self.repo / "other/.agent_reports/research/topic/inputs/GOAL-FAR.md"
        far.parent.mkdir(parents=True)
        far.write_text(goals.DOC.replace("감독)", "감독 [98])"), encoding="utf-8")
        for path in (*left, theirs, far):
            os.utime(path, (NOON - 2 * HOUR,) * 2)
        self.one.unlink()
        for path in (left[0], theirs, far):
            self.work(FIRST, 0, path)
        self.jobs.write_text(self.jobs.read_text(encoding="utf-8").replace("\topen\t", "\tdone\t"), encoding="utf-8")
        hand(FIRST, SECOND, NOON + HOUR)
        hand(SECOND, LAST, NOON + 3 * HOUR)

        def named(who, at):
            with mock.patch.object(SC, "_holder_cwd", return_value=str(self.repo)):
                lines = SC.open_goal_lines(who[0], [who[1]], NOON + at)
            return {Path(line.rsplit("(", 1)[1][:-1]).name: line.split(" · ")[1].split(" (")[0] for line in lines if line.startswith("멈춘 목표: ")}
        self.assertEqual(named(LAST, 9 * day), {"GOAL-LEFT.md": "9일째 멈춤", "GOAL-NEVER.md": "9일째 멈춤"})
        self.assertEqual([named(who, 9 * day) for who in (FIRST, SECOND, WORKER)], [{}, {}, {}])
        self.assertEqual(named(STRANGER, 9 * day), {"GOAL-THEIRS.md": "9일째 멈춤"})
        # The old number is another window's by now: neither the goal it worked on nor the one no work was ever launched for goes there.
        numbers({HEIR: "98", LAST: "a0", STRANGER: "c1"}, {HEIR: NOON + 4 * HOUR})
        self.assertEqual(named(HEIR, 9 * day), {"GOAL-NEVER.md": "9일째 멈춤"})      # (nobody's now: `맡은 창 모름`)
        self.assertIn("GOAL-LEFT.md", named(LAST, 9 * day))

    def test_5_another_project_s_goal_goes_on_only_where_its_number_did(self):
        far = self.repo / "other/.agent_reports/inputs"
        far.mkdir(parents=True)
        own, read = far / "GOAL-OWN.md", far / "GOAL-READ.md"
        own.write_text(goals.DOC.replace("감독)", "감독 [98])"), encoding="utf-8")
        read.write_text(goals.DOC.replace("감독)", "감독 [c1])"), encoding="utf-8")
        self.work(FIRST, 0, own)
        self.work(FIRST, 0.5, read)
        hand(FIRST, LAST, NOON + HOUR)
        self.assertEqual(self.lines(LAST), [["GOAL-OWN.md"], ["GOAL-OWN.md"]])
        # The old number is a stranger's by now, whose work for the goal is not this seat's.
        numbers({STRANGER: "98", LAST: "a0", HEIR: "c1"}, {STRANGER: NOON + 2 * HOUR})
        self.assertEqual(self.lines(LAST), [["GOAL-OWN.md"], ["GOAL-OWN.md"]])
        self.assertEqual(self.lines(STRANGER), [[], []])


class Talk(records.Case):
    """[98] claude, then [86] codex, then the README demo world's claude window, which the panel's own projection draws."""

    LAST = ("claude", records.SESSIONS["claude"][1])

    @classmethod
    def setUpClass(cls):
        from tools.fleet.tests import readme_demo, readme_panel
        cls.panel_rig = readme_panel
        with tempfile.TemporaryDirectory() as home, mock.patch.dict(os.environ, {"HOME": home}):
            cls.world = readme_panel.World(readme_demo.snapshot()[0], time.time())

    model, boxed = records.TheBox.model, records.TheBox.boxed

    def command(self, who, *args, **more):
        return self.discuss(*args, harness=who[0], sid=who[1], **more)

    def twice(self):
        self.command(FIRST, "start", "케언의 방향", "--said", records.OPENING)
        self.command(FIRST, "add", "open", "level 체계")
        now = time.time()
        hand(FIRST, SECOND, now + 1)
        hand(SECOND, self.LAST, now + 2)

    def pointers(self):
        return sorted(path.name for path in Path(R._state_folder()).glob("*.json"))

    def box_of(self, who):
        return R.box(*who, time.time(), seats=handover.seats_moved())[0]

    def test_5_the_box_the_popup_and_every_command_go_on(self):
        self.assertIsNone(self.boxed())
        self.twice()
        kept = self.pointers()
        self.assertEqual(self.boxed(), ["1 DISCUSSION", "⇄ 케언의 방향", "열린 것 1: level 체계"])
        self.world.now = time.time()
        popup = self.panel_rig.popup_read(self.world, self.LAST[1], "discussion", columns=72)
        self.assertIn("케언의 방향", "\n".join("".join(run[0] for run in row) for row in popup["rows"]))
        self.assertEqual([self.box_of(who) for who in (FIRST, SECOND)], [None, None])
        self.assertIn(R.pointer_path(*FIRST), R.box(*self.LAST, time.time(), seats=handover.seats_moved())[1])

        self.assertIn("# 케언의 방향", self.command(self.LAST))
        self.assertIn("열린 논의가 없습니다", self.command(FIRST)[0])
        self.assertIn("이미", " ".join(self.command(self.LAST, "start", "다른 이야기", code=1)))
        self.command(self.LAST, "add", "decided", "level은 뒤에", "--said", "그래", "--replaces", "level")
        self.command(self.LAST, "say", "하나 더")
        self.command(self.LAST, "end", "--roadmap", "여섯 단계")
        self.assertEqual((self.items()["decided"], self.items()["roadmap"]), (["level은 뒤에"], ["여섯 단계"]))
        self.assertIn("\nsession: %s/%s\n" % FIRST, self.text())
        self.assertEqual(self.pointers(), kept, "the window that took it on wrote no pointer")
        self.assertEqual(self.boxed()[0], "1 DISCUSSION 끝")

    def test_4_what_the_earlier_window_opens_later_is_its_own(self):
        self.command(FIRST, "start", "케언의 방향")
        hand(FIRST, self.LAST, time.time() - 5)
        self.assertEqual([bool(self.box_of(who)) for who in (FIRST, self.LAST)], [True, False])
        # What the window that took the seat on begins is its own, whatever the one before it had.
        self.command(self.LAST, "start", "새 이야기")
        self.assertEqual([self.box_of(who)["title"] for who in (FIRST, self.LAST)], ["케언의 방향", "새 이야기"])

    def test_3_one_route_a_fork_or_an_unread_lineage_moves_no_discussion(self):
        self.command(FIRST, "start", "케언의 방향")
        plain = json.dumps(R.box(*FIRST, time.time()))
        hand(FIRST, self.LAST, time.time() + 1, source="assign")
        judged = lambda: (json.dumps(R.box(*FIRST, time.time(), seats=handover.seats_moved())), self.box_of(self.LAST))  # noqa: E731
        self.assertEqual(judged(), (plain, None))
        hand(FIRST, self.LAST, time.time() + 1)
        self.assertIsNotNone(judged()[1])
        with mock.patch.object(handover, "_lineage_signature", side_effect=OSError("unread")):
            self.assertEqual(judged(), (plain, None))
        hand(FIRST, SECOND, time.time() + 2)
        self.assertEqual(judged(), (plain, None))

    def test_6_a_drawing_reads_the_lineage_no_more_often(self):
        self.twice()
        counted = ("_lineage_signature", "_readable_lineage_signature", "_build_lineage_graph", "_observed_ledger_bytes")

        def reads():
            handover._LINEAGE_GRAPH_CACHE.clear()
            with mock.patch.object(session_shell, "_request_views", real_views):
                patches = {name: mock.patch.object(handover, name, wraps=getattr(handover, name)) for name in counted}
                spies = {name: patch.start() for name, patch in patches.items()}
                try:
                    session_shell.panel_projection(*self.LAST, columns=54, side=True)
                finally:
                    for patch in patches.values():
                        patch.stop()
                return {name: spy.call_count for name, spy in spies.items()}
        real_views = session_shell._request_views
        now = reads()
        self.assertGreater(now["_build_lineage_graph"], 0)
        with mock.patch.object(session_shell, "_seats_moved", return_value={}):
            self.assertEqual(now, reads())


class ARound(rounds.Topic):
    def test_5_a_round_of_the_window_before_goes_on(self):
        rq = self.first()
        path, line = self.record_path(), "\nsession: %s/%s\n" % rounds.A
        running = self.opened("bee", "다시 봅시다")
        self.patch(handover, "lineage_graph", LINEAGE)
        self.patch(handover, "session_successor", SUCCESSOR)
        hand(rounds.A, LAST, time.time() + 1)
        self.assertIn("2차", " ".join(self.discuss(who=LAST)))
        self.discuss("say", rounds.SAID, who=LAST)
        self.receive(running)
        self.final(running, rounds.GITHUB)
        third = self.discuss("round", "bee", "그러면 그림은요?", who=LAST)
        self.assertRegex(third[0], "3차")
        self.assertEqual([one["request"] for one in self.rounds()][:2], [rq, running])
        self.assertEqual((len(self.rounds()), self.rounds()[1]["result"]), (3, rounds.GITHUB))
        self.assertIn(line, path.read_text(encoding="utf-8"))
        self.assertIn("열린 논의가 없습니다", self.discuss(who=rounds.A)[0])


if __name__ == "__main__":
    unittest.main()
