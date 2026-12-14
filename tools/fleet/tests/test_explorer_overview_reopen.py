"""Session overview old-shell marks and the R reopen confirmation (designer A)."""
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


def _frame(vm, cols=100, rows=60, **state_kw):
    state = NavState(view="OVERVIEW", title="OVERVIEW", **state_kw)
    return draw(vm, state, cols, rows, beat=1)


def _marked_sessions():
    sessions = [dict(s) for s in _mapping()["sessions"]]
    for s in sessions[:2]:
        s["old_shell"] = True
    sessions[0]["number_mismatch"] = True
    return sessions


class OverviewMarksTest(unittest.TestCase):
    def test_summary_and_row_marks_at_100_cols(self):
        text = "\n".join(_frame(_vm(sessions=_marked_sessions()), cols=100).text_rows())
        self.assertIn("옛 판 셸 2", text)
        self.assertIn("번호 어긋남 1", text)
        self.assertIn("옛판", text)
        self.assertIn("번호", text)

    def test_narrow_header_chip_at_64_cols(self):
        text = "\n".join(_frame(_vm(sessions=_marked_sessions()), cols=64).text_rows())
        self.assertIn("옛 2", text)

    def test_unmarked_overview_keeps_plain_summary(self):
        text = "\n".join(_frame(_vm(), cols=100).text_rows())
        self.assertNotIn("옛 판 셸", text)
        self.assertNotIn("번호 어긋남", text)
        self.assertNotIn("옛판", text)


class DuplicateNumberTest(unittest.TestCase):
    def test_rows_sharing_a_number_are_all_mismatched(self):
        from tools.fleet.explorer.live import _flag_duplicate_tags

        rows = [{"tag": "dup"}, {"tag": "dup"}, {"tag": "solo"}, {"tag": None}]
        _flag_duplicate_tags(rows)
        self.assertEqual([bool(r.get("number_mismatch")) for r in rows],
                         [True, True, False, False])

    def test_claimed_tag_disagreeing_with_shared_rule_is_mismatched(self):
        from unittest import mock

        from tools.fleet.explorer import live

        session = dict(harness="claude", pid=100, cwd="/repo", title="T",
                       liveness="idle", session_tag="zz9", session_id="sid-one")
        with mock.patch.object(live, "_shared_tag", return_value="ab12"):
            rows, _ = live._session_records({"sessions": [session]}, 1200.0, lambda _cwd: "repo")
        self.assertEqual(len(rows), 1)
        self.assertTrue(rows[0]["number_mismatch"])


class ReopenSelectionTest(unittest.TestCase):
    def session(self, **kw):
        base = {"tag": "aa", "harness": "claude", "sid": "sid-1", "pane": "w1:p1",
                "cwd": "/repo", "title": "Work", "state": "idle", "old_shell": True}
        base.update(kw)
        return base

    def test_idle_old_without_succession_is_the_only_target(self):
        sessions = [
            self.session(),
            self.session(tag="bb", state="working"),
            self.session(tag="cc", ask={"id": "q1"}),
            self.session(tag="dd", succession=True),
            self.session(tag="ee", pane=None),
            self.session(tag="ff", old_shell=False),
        ]
        targets, excluded = reopen_selection(sessions)
        self.assertEqual([t["tag"] for t in targets], ["aa"])
        reasons = {e["tag"]: e["reason"] for e in excluded}
        self.assertEqual(reasons, {"bb": "작업 중", "cc": "답 대기 중",
                                    "dd": "승계 예정", "ee": "창 없음"})


class ReopenWindowsTest(unittest.TestCase):
    def test_retire_then_start_and_failure_skips_start(self):
        calls = []

        class Done:
            def __init__(self, rc, out):
                self.returncode = rc
                self.stdout = out
                self.stderr = ""

        def runner(argv):
            calls.append(list(argv))
            if "retire" in argv:
                target = argv[-1]
                return Done(0, "retired=true" if target == "w1:p1" else "retired=false reason=agent-working")
            return Done(0, "started=true")

        targets = [
            {"tag": "aa", "harness": "claude", "sid": "sid-1", "pane": "w1:p1",
             "cwd": "/repo", "title": "Work"},
            {"tag": "bb", "harness": "codex", "sid": "sid-2", "pane": "w1:p2",
             "cwd": "/repo2", "title": "Other"},
        ]
        result = reopen_windows(targets, runner=runner)
        self.assertEqual([t["tag"] for t in result["reopened"]], ["aa"])
        self.assertEqual([t["tag"] for t in result["failed"]], ["bb"])
        self.assertIn("1창 완료", result["message"])
        starts = [c for c in calls if "start" in c]
        self.assertEqual(len(starts), 1)
        self.assertIn("w1:p1", starts[0])
        self.assertIn("/repo", starts[0])
        self.assertIn("claude", starts[0])


class ReopenConfirmTest(unittest.TestCase):
    def test_popup_lists_targets_and_excluded(self):
        overlay = {
            "targets": ({"tag": "aa", "harness": "claude", "repo": "web-api/",
                         "title": "Rate limit", "sid": "sid-1", "pane": "w1:p1", "cwd": "/repo"},),
            "excluded": ({"tag": "bb", "harness": "codex", "repo": "web-api/",
                          "title": "Pagination", "reason": "답 대기 중"},),
        }
        text = "\n".join(_frame(_vm(), cols=100, reopen_overlay=overlay).text_rows())
        self.assertIn("옛 판 창 다시 열기", text)
        self.assertIn("Rate limit", text)
        self.assertIn("카드 저장됨", text)
        self.assertIn("답 대기 중", text)
        self.assertIn("Enter 다시 열기 · Esc 취소", text)

    def test_r_opens_and_enter_applies_targets_only(self):
        candidates = [
            {"tag": "aa", "harness": "claude", "title": "Work", "target": True},
            {"tag": "bb", "harness": "codex", "title": "Busy", "target": False, "reason": "작업 중"},
        ]
        state, effects = reduce(NavState(view="OVERVIEW", title="OVERVIEW"),
                                {"type": "key", "key": "R", "reopen_candidates": candidates})
        self.assertIsNotNone(state.reopen_overlay)
        self.assertEqual(effects, ())
        state, effects = reduce(state, {"type": "key", "key": "enter"})
        self.assertIsNone(state.reopen_overlay)
        self.assertEqual(effects[0][0], "reopen.apply")
        self.assertEqual([t["tag"] for t in effects[0][1]], ["aa"])
        # Escape closes without an effect.
        state, _ = reduce(NavState(view="OVERVIEW", title="OVERVIEW"),
                          {"type": "key", "key": "R", "reopen_candidates": candidates})
        state, effects = reduce(state, {"type": "key", "key": "escape"})
        self.assertIsNone(state.reopen_overlay)
        self.assertEqual(effects, ())


if __name__ == "__main__":
    unittest.main(verbosity=2)
