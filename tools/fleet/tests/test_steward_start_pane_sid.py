"""A `start` entry recorded before the launched session's id was known
(session_id=null, pane recorded) joins that session by pane once a session
of the target's harness sits in the pane — and never joins a pane now
holding a different harness, a different process, or two sessions."""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):
    os.execv(sys.executable, [sys.executable,
                              os.path.join(os.path.dirname(os.path.abspath(__file__)), "../../run-tests.py"),
                              "--direct-run", sys.executable, *sys.orig_argv[1:]])
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from fleet.collectors import steward  # noqa: E402

HOLDER = "holder-1"
PANE = "wB:pDB"
TS = "2026-12-11T00:10:00Z"


def row(harness, sid, cwd, *, name=None, pane=None, pid=None, proc_start=None):
    return SimpleNamespace(harness=harness, session_id=sid, cwd=str(cwd),
                           runtime_name=name, pane=pane, pid=pid, proc_start=proc_start)


def relation(target):
    return {"released": False, "holder": {"harness": "claude", "sid": HOLDER},
            "targets": [target]}


def start_target(harness, **extra):
    return {"harness": harness, "session_id": None, "name": "started-name",
            "pane": PANE, "server": "default", "kind": "start", "source": "start",
            "ts": TS, **extra}


class StartNullSidPaneJoinTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = Path(tmp.name) / "repo"
        (self.repo / ".git").mkdir(parents=True)
        (self.repo / ".git" / "HEAD").write_text("ref: refs/heads/main\n")
        self.holder = row("claude", HOLDER, self.repo)

    def resolved(self, rows, target):
        return steward.role_targets("claude", HOLDER, markers={}, sessions=rows,
                                    _relations=[relation(target)])

    def unresolved(self, rows, target):
        with mock.patch.object(steward, "read_relations", return_value=[relation(target)]):
            return steward.unresolved_role_targets("claude", HOLDER, sessions=rows)

    def test_null_sid_start_joins_the_same_pane_session_of_each_harness(self):
        for harness in ("claude", "codex", "opencode"):
            with self.subTest(harness=harness):
                child = row(harness, f"{harness}-sid", self.repo,
                            name="a-different-runtime-name", pane=PANE, pid=4242,
                            proc_start="1000")
                rows = [self.holder, child]
                self.assertEqual([t["session_id"] for t in self.resolved(rows, start_target(harness))],
                                 [f"{harness}-sid"])
                self.assertEqual(self.unresolved(rows, start_target(harness)), [])

    def test_pane_holding_another_harness_does_not_join(self):
        child = row("claude", "claude-sid", self.repo, name="runtime", pane=PANE)
        rows = [self.holder, child]
        self.assertEqual(self.resolved(rows, start_target("codex")), [])
        left = self.unresolved(rows, start_target("codex"))
        self.assertEqual([(t["session_id"], t.get("unresolved")) for t in left], [(None, True)])

    def test_pane_holding_a_different_process_than_the_start_anchor_does_not_join(self):
        child = row("codex", "codex-sid", self.repo, name="runtime", pane=PANE,
                    pid=2222, proc_start="2000")
        rows = [self.holder, child]
        anchored = start_target("codex", start_process=[1111, "1000"])
        self.assertEqual(self.resolved(rows, anchored), [])
        self.assertEqual(len(self.unresolved(rows, anchored)), 1)
        # The anchored process itself, once visible in the pane, joins.
        same = start_target("codex", start_process=[2222, "2000"])
        self.assertEqual([t["session_id"] for t in self.resolved(rows, same)], ["codex-sid"])
        self.assertEqual(self.unresolved(rows, same), [])

    def test_two_sessions_in_one_pane_join_neither(self):
        rows = [self.holder,
                row("codex", "codex-a", self.repo, pane=PANE),
                row("codex", "codex-b", self.repo, pane=PANE)]
        self.assertEqual(self.resolved(rows, start_target("codex")), [])
        self.assertEqual(len(self.unresolved(rows, start_target("codex"))), 1)


if __name__ == "__main__":
    unittest.main()
