"""Explorer draws the shared session number and never mints one of its own.

An unconfirmed process must not invent a tag that collides with another session. A row
uses the collector's tag, then the shared resolver for a native session id, and otherwise
a pending key that cannot equal a session number.
"""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../../run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
import importlib
import time
import unittest
from unittest import mock

from tools.fleet.explorer import live

_HANDLE = importlib.import_module(live.__name__.rsplit(".", 2)[0] + ".session_handle")

# Synthetic pane identities and tags.
_HERDR = {
    ("claude", "1000009b-0000-4000-8000-0000000000aa"): ("39", "/home/example/project-b"),
    ("opencode", "ses_fixture00000000000000000003"):
        ("c4", "/home/example/projects/project-a-wt/feature-a"),
    ("opencode", "ses_fixture00000000000000000004"):
        ("ae", "/home/example/projects/fixture-item-0162/feature-b"),
    ("opencode", "ses_fixture00000000000000000002"): ("cc", "/home/example/hearting"),
}

# One process without a native session id and one confirmed session.
_OPENCODE = {"harness": "opencode", "pid": 2099088, "proc_start": "138584073", "session_id": None,
             "cwd": "/home/example/projects/project-a-wt/feature-a"}
_CLAUDE = {"harness": "claude", "pid": 2100610, "proc_start": "138585008",
           "session_id": "1000009b-0000-4000-8000-0000000000aa", "session_tag": "39",
           "cwd": "/home/example/project-b"}


def _shared(harness, sid, **_):
    found = _HERDR.get((harness, sid))
    return found[0] if found else None


class SharedNumberTest(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.object(_HANDLE, "resolve_tag", _shared)
        patcher.start()
        self.addCleanup(patcher.stop)

    def rows(self, sessions):
        rows, _index = live._session_records({"sessions": sessions}, time.time(), None)
        return rows

    def by_harness(self, sessions):
        return {row["harness"]: row["tag"] for row in self.rows(sessions)}

    def test_unconfirmed_row_mints_no_number(self):
        self.assertIsNone(live._tag_for(_OPENCODE, set()))

    def test_cairn_keeps_39_and_the_unconfirmed_row_stays_pending(self):
        for order in ([_OPENCODE, _CLAUDE], [_CLAUDE, _OPENCODE]):
            tags = self.by_harness(order)
            self.assertEqual(tags.get("claude"), "39")
            self.assertTrue(tags.get("opencode", "").startswith(live.PENDING_TAG))

    def test_same_native_session_wears_the_herdr_number_and_project(self):
        sessions = [{"harness": harness, "session_id": sid, "pid": 1000 + i, "proc_start": "1", "cwd": cwd}
                    for i, ((harness, sid), (_tag, cwd)) in enumerate(_HERDR.items())]
        rows = self.rows(sessions)
        shown = {row["tag"]: row["repo"] for row in rows}
        self.assertEqual(set(shown), {tag for tag, _cwd in _HERDR.values()})
        for tag, cwd in _HERDR.values():
            self.assertEqual(shown[tag], live._repo_of(None, cwd))

    def test_a_number_taken_by_another_row_is_not_reminted(self):
        # A different native session resolving to Cairn's 39 must not take it or shift to a new number.
        other = {"harness": "opencode", "session_id": "ses_other", "pid": 7, "proc_start": "1"}
        with mock.patch.object(_HANDLE, "resolve_tag", lambda h, s, **_: "39"):
            tags = [row["tag"] for row in self.rows([other, _CLAUDE])]
        self.assertEqual(tags.count("39"), 1)
        self.assertIn("39", tags)
        self.assertTrue(any(tag.startswith(live.PENDING_TAG) for tag in tags))

    def test_row_without_process_or_session_is_not_shown(self):
        self.assertEqual(self.rows([{"harness": "opencode"}]), [])


if __name__ == "__main__":
    unittest.main()
