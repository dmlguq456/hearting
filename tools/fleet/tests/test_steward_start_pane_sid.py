"""A `start` entry recorded before the launched session's id was known
(session_id=null, pane recorded) is never joined by a reader to the session a
pane holds now — not even when the entry carries the start anchor that names
that very process. The anchor completes the entry exactly once, in the
steward-check pass that writes into the marker (`complete_started_target`);
readers then take the ordinary session_id path. Until that fill lands the
entry stays unresolved, whatever occupies its pane."""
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


class StartNullSidNoPaneJoinTest(unittest.TestCase):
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

    def test_an_anchored_id_less_start_never_joins_its_pane_occupant_on_read(self):
        # Even the anchored process itself, sitting in the recorded pane with
        # its registry pid/start matching the anchor, joins nothing on read:
        # the join is the one-time marker fill, not a reader guess.
        child = row("codex", "codex-sid", self.repo, name="runtime", pane=PANE,
                    pid=1111, proc_start="1000")
        rows = [self.holder, child]
        anchored = start_target("codex", start_process=[1111, "1000"])
        self.assertEqual(self.resolved(rows, anchored), [])
        left = self.unresolved(rows, anchored)
        self.assertEqual([(t["session_id"], t.get("unresolved")) for t in left], [(None, True)])

    def test_an_unanchored_id_less_start_stays_unresolved_whoever_holds_the_pane(self):
        child = row("claude", "claude-sid", self.repo, name="runtime", pane=PANE)
        rows = [self.holder, child]
        self.assertEqual(self.resolved(rows, start_target("claude")), [])
        left = self.unresolved(rows, start_target("claude"))
        self.assertEqual([(t["session_id"], t.get("unresolved")) for t in left], [(None, True)])

    def test_once_filled_the_entry_takes_the_ordinary_session_id_path(self):
        child = row("codex", "codex-sid", self.repo, name="runtime", pane=PANE,
                    pid=1111, proc_start="1000")
        rows = [self.holder, child]
        filled = start_target("codex", session_id="codex-sid", start_process=[1111, "1000"])
        self.assertEqual([t["session_id"] for t in self.resolved(rows, filled)], ["codex-sid"])
        self.assertEqual(self.unresolved(rows, filled), [])

    def test_two_sessions_in_one_pane_join_neither(self):
        rows = [self.holder,
                row("codex", "codex-a", self.repo, pane=PANE),
                row("codex", "codex-b", self.repo, pane=PANE)]
        self.assertEqual(self.resolved(rows, start_target("codex")), [])
        self.assertEqual(len(self.unresolved(rows, start_target("codex"))), 1)


if __name__ == "__main__":
    unittest.main()
