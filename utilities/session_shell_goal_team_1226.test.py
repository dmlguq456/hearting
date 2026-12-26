"""12-26: a goal is on the panel of the window that set it and of the windows its supervisor declared into its team, from the record to the screen.

The person: "응 목표도 그 세션에서 설정하고, 명시적으로 그 목표를 함께 진행하도록 감독-피감독 체계로 일종의 '팀'을 꾸리는 경우 까지만 허락하는게 맞지 싶어."
and, of when a team is one, "감독이 한 번 밝힌 때". The declaration is a row on the supervisor's record: `targets[<session>].goals`,
`{"goal": <document>, "joined_at": <UTC>, "ended_at": null}`.

* the record is read as it is written: an ended row, a target without the field and a malformed row are no team;
* a window supervised by one session and declared by another is in that other's team (the PEERS line gives a window to one supervisor);
* the shared producer's map carries each team whole to every window in it, bounded, and an older cache without it reads as no team;
* the panel draws it: the same goal, routes and team row in each window of the team, and nothing in a window outside it.
"""
import os
import sys

if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):
    os.execv(sys.executable, [
        sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"),
        "--direct-run", sys.executable, *sys.orig_argv[1:],
    ])

import json
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "utilities"), str(ROOT / "tools")]

import human_wait_state  # noqa: E402
from fleet import details, model  # noqa: E402
from fleet.collectors import steward  # noqa: E402
from fleet.explorer import live  # noqa: E402

GOAL, OTHER = "/r/.agent_reports/research/t/inputs/GOAL-ONE.md", "/r/.agent_reports/research/t/inputs/GOAL-TWO.md"
NOW = 1_798_000_000.0


def joined(goal, at="2026-12-26T05:40:00Z", ended=None):
    return {"goal": goal, "joined_at": at, "ended_at": ended}


def marker(sid, **targets):
    """A supervisor's record as `peer-steward` keeps it: `targets` by session, each `(harness, goals)`."""
    return {"schema_version": 2, "harness": "claude", "session_id": sid, "targets": {
        known: {"harness": harness, "session_id": known, "name": known, "kind": "watch", "source": "watch", "ts": "2026-12-26T05:00:00Z",
                **({} if goals is None else {"goals": goals})} for known, (harness, goals) in targets.items()}}


def session(sid, harness="claude"):
    return model.Session(harness=harness, session_id=sid, cwd="/r", pid=None)


def feed(markers, *sessions):
    """What the shared cache holds for each window, from the records: the collector, the producer's map, the cache's own check."""
    with mock.patch.object(steward, "read_relations", return_value=[]), mock.patch.object(steward, "_registry_sessions", return_value=[]), \
            mock.patch.object(steward, "_native_role_sessions", return_value=[]), mock.patch.object(steward, "end_observation", return_value=None):
        steward.enrich(sessions, markers, record_supervision=False)
    with mock.patch.object(live, "_registered_tag", side_effect=lambda harness, sid: "z" + sid[-1] if sid.startswith("away") else None):
        rows = [{"tag": s.session_id[-2:], "harness": s.harness} for s in sessions]
        index = {row["tag"]: {"session": s, "ids": [s.session_id]} for row, s in zip(rows, sessions)}
        found = live.session_peers({}, NOW, records=(rows, index))
    return human_wait_state._valid_peers(json.loads(json.dumps(found)))


class TeamRecord(unittest.TestCase):
    def test_only_an_open_declaration_makes_a_team(self):
        record = marker("s-74", **{"s-83": ("claude", [joined(GOAL), joined(OTHER, ended="2026-12-26T06:00:00Z")]), "s-cf": ("claude", None),
                                   "s-5a": ("opencode", [joined(GOAL, "2026-12-26T05:30:00Z")])})
        for bad in ("x", [None, "x", {}, {"goal": 3}, joined(""), joined("GOAL-relative.md")]):
            record["targets"]["bad-" + str(len(record["targets"]))] = {"harness": "claude", "session_id": "s-bad", "goals": bad}
        record["targets"]["no-session"] = {"harness": "claude", "session_id": None, "goals": [joined(GOAL)]}
        # In the order they joined.
        self.assertEqual(steward.goal_teams({("claude", "s-74"): record}), {
            GOAL: {"stewards": [("claude", "s-74")], "members": [("opencode", "s-5a"), ("claude", "s-83")]}})
        for none in ({}, None, {("claude", "s-74"): None}, {("claude", "s-74"): marker("s-74", **{"s-83": ("claude", None)})}):
            self.assertEqual(steward.goal_teams(none), {})

    def test_each_window_of_a_team_has_it_whole_and_no_other_does(self):
        # [cf] supervises [83] on its row; [74] declared it, and [cf] too, into its goal's team, and [cf] took [5a] in.
        markers = {("claude", "s-74"): marker("s-74", **{"s-83": ("claude", [joined(GOAL)]), "s-cf": ("claude", [joined(GOAL, "2026-12-26T05:41:00Z")]),
                                                         "away-1": ("claude", [joined(GOAL, "2026-12-26T05:43:00Z")]), "gone-2": ("claude", [joined(GOAL)])}),
                   ("claude", "s-cf"): marker("s-cf", **{"s-83": ("claude", None), "s-5a": ("opencode", [joined(GOAL, "2026-12-26T05:42:00Z")])})}
        windows = [session("s-74"), session("s-83"), session("s-cf"), session("s-5a", "opencode"), session("s-52")]
        got = feed(markers, *windows)
        team = [GOAL, [["74", "claude"], ["cf", "claude"]], [["83", "claude"], ["cf", "claude"], ["5a", "opencode"], ["z1", "claude"]]]
        # (one with no number on this machine any more, `gone-2`, is not shown; one that draws no panel now stands by its registered number)
        for key in ("claude\0s-74", "claude\0s-83", "claude\0s-cf", "opencode\0s-5a"):
            self.assertEqual(got[key]["teams"], [team], key)
        self.assertNotIn("claude\0s-52", got)

    def test_a_relation_without_a_team_reads_as_before(self):
        got = feed({("claude", "s-74"): marker("s-74", **{"s-83": ("claude", None)})}, session("s-74"), session("s-83"))
        self.assertTrue(all("teams" not in entry for entry in got.values()), got)

    def test_the_cache_keeps_only_a_bounded_team(self):
        entry = {"tag": "74", "supervisors": [], "targets": []}
        good, pair = [GOAL, [["74", "claude"]], [["83", "claude"]]], ["83", "claude"]
        for bad in ("x", {}, [GOAL], [GOAL, [], "x"], [3, [], []], [GOAL, [["74"]], []], [GOAL, [], [pair] * 17], ["/r/\x1b[2J", [], []], ["/" * 5000, [], []]):
            self.assertEqual(human_wait_state._valid_peers({"claude\0s": {**entry, "teams": [bad, good]}})["claude\0s"].get("teams"), [good], bad)
        self.assertNotIn("teams", human_wait_state._valid_peers({"claude\0s": {**entry, "teams": "x"}})["claude\0s"])
        self.assertEqual(len(human_wait_state._valid_peers({"claude\0s": {**entry, "teams": [good] * 20}})["claude\0s"]["teams"]), 8)

    def test_the_team_travels_with_the_other_relations_of_a_pass(self):
        self.assertIn("goal_teams", details._STEWARD_RELATIONS)


if __name__ == "__main__":
    unittest.main()
