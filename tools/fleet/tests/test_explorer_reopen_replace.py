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
        sessions = [
            self.session(),
            self.session(tag="bb", state="working"),
            self.session(tag="cc", ask={"id": "q1"}),
            self.session(tag="dd", steward=True),
            self.session(tag="ee", pane=None),
            self.session(tag="ff", old_shell=False),
            self.session(tag="gg", succession=True),
        ]
        targets, excluded = reopen_selection(sessions)
        self.assertEqual([t["tag"] for t in targets], ["aa", "gg"])
        self.assertEqual(targets[0]["path"], "exit-resume")
        self.assertEqual(targets[1]["path"], "succession")
        reasons = {e["tag"]: e["reason"] for e in excluded}
        self.assertEqual(reasons, {"bb": "작업 중", "cc": "답 대기 중",
                                    "dd": "감독 중", "ee": "창 없음"})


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
            return Done(1, "replaced=false state=failed reason=start-failed path=exit-resume "
                           "resume_command='claude --resume sid-3'")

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
        self.assertIn("claude --resume sid-3", result["failed"][0]["resume_command"])
        self.assertEqual(calls[0][2], "replace")
        self.assertIn("--incarnation", calls[0])
        self.assertIn("a" * 32, calls[0])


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
        state, effects = reduce(state, {"type": "key", "key": "enter", "screen_rows": 45})
        self.assertIsNone(state.reopen_overlay)
        self.assertEqual(effects[0][0], "reopen.apply")
        self.assertEqual([t["tag"] for t in effects[0][1]], ["aa"])
        state = self.open_state()
        state, effects = reduce(state, {"type": "key", "key": "escape", "screen_rows": 45})
        self.assertIsNone(state.reopen_overlay)
        self.assertEqual(effects, ())

    def test_enter_is_refused_when_the_popup_cannot_be_drawn(self):
        state = self.open_state()
        same, effects = reduce(state, {"type": "key", "key": "enter", "screen_rows": 5})
        self.assertIsNotNone(same.reopen_overlay)
        self.assertEqual(effects, ())

    def test_popup_lists_targets_excluded_and_the_exit_resume_risk(self):
        overlay = {"targets": ({"tag": "aa", "harness": "claude", "repo": "web-api/",
                                 "title": "Rate limit", "path": "exit-resume"},),
                   "excluded": ({"tag": "bb", "harness": "codex", "repo": "web-api/",
                                  "title": "Pagination", "reason": "답 대기 중"},),
                   "offset": 0}
        text = "\n".join(draw(_vm(), NavState(view="OVERVIEW", title="OVERVIEW",
                                             reopen_overlay=overlay), 100, 45, beat=1).text_rows())
        self.assertIn("옛 판 창 다시 열기", text)
        self.assertIn("Rate limit", text)
        self.assertIn("카드 저장됨", text)
        self.assertIn("답 대기 중", text)
        self.assertIn("셸 프롬프트에 남고 복구 명령", text)
        self.assertIn("Enter 다시 열기 · Esc 취소", text)


class ReopenKeyPathTest(unittest.TestCase):
    def test_curses_r_maps_to_the_reducer_key(self):
        from tools.fleet.render_explorer import _explorer_key_name

        self.assertEqual(_explorer_key_name(ord("R")), "R")


if __name__ == "__main__":
    unittest.main(verbosity=2)
