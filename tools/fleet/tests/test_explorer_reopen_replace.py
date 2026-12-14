"""Fleet R reopen: selection, confirmation state, popup, and execution plumbing."""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../../run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
import unittest
from pathlib import Path

from tools.fleet.explorer.frame import draw
from tools.fleet.explorer.live import reopen_selection, reopen_windows
from tools.fleet.explorer.state import NavState, reduce
from tools.fleet.explorer.view_model import ExplorerViewModel, load_fixture

FIXTURES = Path(__file__).parent / "fixtures" / "explorer"


def _mapping():
    return load_fixture(FIXTURES / "view_model.json").to_mapping()


def _vm(**changes):
    values = _mapping()
    values.update(changes)
    return ExplorerViewModel.from_mapping(values)


class ReopenSelectionTest(unittest.TestCase):
    def session(self, **kw):
        base = {"tag": "aa", "harness": "claude", "sid": "sid-1", "pane": "w1:p1",
                "cwd": "/repo", "title": "Work", "state": "idle", "old_shell": True}
        base.update(kw)
        return base

    def test_only_idle_old_windows_without_a_steward_are_targets(self):
        identity = {"incarnation": "a" * 32, "host_pid": 111, "host_start": "h1",
                    "native_pid": 222, "native_start": "n1"}
        sessions = [
            self.session(shell_identity=dict(identity), succession=True),
            self.session(tag="bb", state="working", shell_identity=dict(identity), succession=True),
            self.session(tag="cc", ask={"id": "q1"}, shell_identity=dict(identity), succession=True),
            self.session(tag="dd", steward=True, shell_identity=dict(identity), succession=True),
            self.session(tag="ee", pane=None, shell_identity=dict(identity), succession=True),
            self.session(tag="ff", old_shell=False),
            self.session(tag="gg", shell_identity=dict(identity), succession=False),
            self.session(tag="hh", shell_identity=dict(identity), succession=None),
            self.session(tag="ii", shell_identity={"incarnation": "x"}),
        ]
        targets, excluded = reopen_selection(sessions)
        self.assertEqual([t["tag"] for t in targets], ["aa"])
        reasons = {e["tag"]: e["reason_key"] for e in excluded}
        self.assertEqual(reasons, {
            "bb": "fleet.reopen.reason_working",
            "cc": "fleet.reopen.reason_answer",
            "dd": "fleet.reopen.reason_steward",
            "ee": "fleet.reopen.reason_no_window",
            "gg": "fleet.reopen.reason_succession",
            "hh": "fleet.reopen.reason_succession",
            "ii": "fleet.reopen.reason_identity",
        })


class ReopenWindowsTest(unittest.TestCase):
    def test_replace_receipts_are_classified_per_window(self):
        calls = []

        class Done:
            def __init__(self, rc, out):
                self.returncode = rc
                self.stdout = out
                self.stderr = ""

        def runner(argv):
            calls.append(list(argv))
            if "w1:p1" in argv:
                return Done(0, "replaced=true state=replaced reason=succession path=succession")
            if "w1:p2" in argv:
                return Done(0, "replaced=false state=excluded reason=target-changed path=-")
            return Done(1, "replaced=false state=failed reason=replace-timeout path=succession")

        identity = {"incarnation": "a" * 32, "host_pid": 111, "host_start": "h1",
                    "native_pid": 222, "native_start": "n1"}
        targets = [
            {"tag": "aa", "harness": "claude", "sid": "sid-1", "pane": "w1:p1",
             "cwd": "/repo", "title": "Work", "shell_identity": identity},
            {"tag": "bb", "harness": "codex", "sid": "sid-2", "pane": "w1:p2",
             "cwd": "/repo2", "title": "Other", "shell_identity": identity},
            {"tag": "cc", "harness": "claude", "sid": "sid-3", "pane": "w1:p3",
             "cwd": "/repo3", "title": "Third", "shell_identity": identity},
        ]
        result = reopen_windows(targets, runner=runner)
        self.assertEqual([t["tag"] for t in result["replaced"]], ["aa"])
        self.assertEqual([t["tag"] for t in result["excluded"]], ["bb"])
        self.assertEqual([t["tag"] for t in result["failed"]], ["cc"])
        self.assertEqual(calls[0][2], "replace")
        self.assertIn("--incarnation", calls[0])
        self.assertIn("a" * 32, calls[0])
        self.assertEqual([e["state"] for e in result["results"]],
                         ["replaced", "excluded", "failed"])
        self.assertIn("1 replaced", result["message"])


class ReopenConfirmTest(unittest.TestCase):
    CANDIDATES = [
        {"tag": "aa", "harness": "claude", "title": "Work", "target": True, "path": "exit-resume"},
        {"tag": "bb", "harness": "codex", "title": "Busy", "target": False, "reason": "작업 중"},
    ]

    def open_state(self):
        state, effects = reduce(NavState(view="OVERVIEW", title="OVERVIEW"),
                                {"type": "key", "key": "R", "reopen_candidates": self.CANDIDATES,
                                 "screen_rows": 45})
        self.assertEqual(effects, ())
        self.assertIsNotNone(state.reopen_overlay)
        return state

    def test_r_opens_enter_applies_targets_only_escape_cancels(self):
        state = self.open_state()
        state, effects = reduce(state, {"type": "key", "key": "enter",
                                        "screen_rows": 45, "screen_cols": 100})
        self.assertIsNone(state.reopen_overlay)
        self.assertEqual(effects[0][0], "reopen.apply")
        self.assertEqual([t["tag"] for t in effects[0][1]], ["aa"])
        state = self.open_state()
        state, effects = reduce(state, {"type": "key", "key": "escape", "screen_rows": 45})
        self.assertIsNone(state.reopen_overlay)
        self.assertEqual(effects, ())

    def test_enter_is_refused_until_every_line_fits(self):
        state = self.open_state()
        same, effects = reduce(state, {"type": "key", "key": "enter",
                                       "screen_rows": 5, "screen_cols": 100})
        self.assertIsNotNone(same.reopen_overlay)
        self.assertEqual(effects, ())
        self.assertIn("Enlarge", same.status)

    def test_results_overlay_closes_on_enter(self):
        state, _ = reduce(NavState(view="OVERVIEW", title="OVERVIEW", reopen_overlay={
            "results": ({"tag": "aa", "title": "Work", "state": "replaced", "reason": ""},)}),
            {"type": "key", "key": "enter", "screen_rows": 45, "screen_cols": 100})
        self.assertIsNone(state.reopen_overlay)

    def test_popup_lists_targets_and_excluded(self):
        overlay = {"targets": ({"tag": "aa", "harness": "claude", "repo": "web-api/",
                                 "title": "Rate limit", "sid": "sid-1", "pane": "w1:p1",
                                 "cwd": "/repo", "shell_identity": {}},),
                   "excluded": ({"tag": "bb", "harness": "codex", "repo": "web-api/",
                                  "title": "Pagination", "reason_key": "fleet.reopen.reason_answer"},),
                   "offset": 0}
        text = "\n".join(draw(_vm(), NavState(view="OVERVIEW", title="OVERVIEW",
                                             reopen_overlay=overlay), 100, 45, beat=1).text_rows())
        self.assertIn("Reopen old-release windows", text)
        self.assertIn("Rate limit", text)
        self.assertIn("answer waiting", text)
        self.assertIn("Enter replace", text)
        self.assertNotIn("카드 저장됨", text)


class ReopenKeyPathTest(unittest.TestCase):
    def test_curses_r_maps_to_the_reducer_key(self):
        from tools.fleet.render_explorer import _explorer_key_name

        self.assertEqual(_explorer_key_name(ord("R")), "R")


if __name__ == "__main__":
    unittest.main(verbosity=2)
