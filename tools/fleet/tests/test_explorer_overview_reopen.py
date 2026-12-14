"""Session overview old-shell / number-mismatch marks (designer A, display only)."""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../../run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
import unittest
from pathlib import Path

from tools.fleet.explorer.frame import draw
from tools.fleet.explorer.state import NavState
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
    def test_old_shell_reason_is_visible_in_the_expanded_session(self):
        sessions = _marked_sessions()
        sessions[0]["shell_upgrade_reason"] = "popup-open"
        tag = sessions[0]["tag"]
        text = "\n".join(_frame(_vm(sessions=sessions), cols=140, opened=tag).text_rows())
        self.assertIn("popup", text)

    def test_summary_and_row_marks_at_100_cols(self):
        text = "\n".join(_frame(_vm(sessions=_marked_sessions()), cols=100).text_rows())
        self.assertIn("old shell 2", text)
        self.assertIn("number mismatch 1", text)
        self.assertIn("old number", text)

    def test_narrow_header_chip_at_64_cols(self):
        text = "\n".join(_frame(_vm(sessions=_marked_sessions()), cols=64).text_rows())
        self.assertIn("old 2", text)

    def test_route_tail_and_marks_keep_their_own_spans(self):
        # A row with a route count draws the count whole, then the marks after
        # it: the tail segments must not be sliced out of one another's text.
        sessions = _marked_sessions()
        route = dict(_mapping()["routes"][1])
        route.update(session_tag=str(sessions[0]["tag"]), current=True, state="working")
        for cols in (100, 140):
            with self.subTest(cols=cols):
                rows = _frame(_vm(sessions=sessions, routes=[route]), cols=cols).text_rows()
                row = next(r for r in rows if "route 1" in r)
                self.assertRegex(row, r"route 1( old number)?")
                self.assertNotIn("ro   route", row)
                if cols == 140:
                    self.assertRegex(row, r"route 1 old number")

    def test_unmarked_overview_keeps_plain_summary(self):
        text = "\n".join(_frame(_vm(), cols=100).text_rows())
        self.assertNotIn("old shell", text)
        self.assertNotIn("number mismatch", text)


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

    def test_duplicate_claimed_number_flags_the_surviving_row(self):
        # Two live sessions claim the same number (which is also the shared
        # rule's answer for both): the dedup keeps one row, and that row is
        # judged mismatched from the pre-dedup claims.
        from unittest import mock

        from tools.fleet.explorer import live

        def claimed(sid):
            return dict(harness="claude", pid=100, cwd="/repo", title="T",
                        liveness="idle", session_tag="ab12", session_id=sid)

        with mock.patch.object(live, "_shared_tag", return_value="ab12"):
            rows, _ = live._session_records(
                {"sessions": [claimed("sid-one"), claimed("sid-two")]},
                1200.0, lambda _cwd: "repo")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["tag"], "ab12")
        self.assertTrue(rows[0]["number_mismatch"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
