#!/usr/bin/env python3
"""What a review or test unit looked at (`review_seen.py`), on a real repository made for each test."""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent / "tools"))
import dispatch_terminal_commit as DTC  # noqa: E402
import review_seen as V  # noqa: E402
import unit_continue as UC  # noqa: E402
import unit_ephemeral  # noqa: E402

ROUTE_ID = "rt-" + "1" * 16


def text(key, **fields):
    return key.rpartition(".")[2] + "".join(f" {value}" for value in fields.values())


class Repository(unittest.TestCase):
    """main: one commit. `fix`, checked out: `first`, then `second` (the tip)."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.git("init", "-q", "-b", "main")
        self.base = self.commit("base")
        self.git("checkout", "-q", "-b", "fix")
        self.first, self.second = self.commit("first"), self.commit("second")

    def git(self, *args):
        return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", "-C", str(self.repo),
                               *args], text=True, capture_output=True, check=True).stdout.strip()

    def commit(self, name):
        (self.repo / "work.txt").write_text(name)
        self.git("add", "work.txt")
        self.git("commit", "-q", "-m", name)
        return self.git("rev-parse", "HEAD")


class ReadTest(Repository):
    def commit_of(self, request, **kw):
        return (V.read(request, self.repo, **kw) or {}).get("commit")

    def test_the_clearest_commit_of_the_request_is_taken(self):
        first, second, base = self.first[:9], self.second[:9], self.base[:9]
        cases = {
            f"PR #12(`fix`, head `{first}`). 앞 검토 head {base}. 기준 main {base}": self.first,
            f"새 head: {first}, 커밋 {second}": self.first,
            f"지금 head는 {first}, 커밋 {second}": self.first,
            f"커밋 `{first}`만 본다": self.first,
            f"commit {first} on top of {base}": self.first,
            f"기준 {base} → 최종 {second} 차이": self.second,            # the folder's own tip, named
            "지금 고친 것을 본다": self.second,                            # nothing named
            "PR #12(가지 fix)를 본다": self.second,                         # the PR's own folder
            f"head {first}\n첫 줄 `Final verdict: mergeable — head {first}`": self.first,
        }
        for request, expected in cases.items():
            with self.subTest(request):
                self.assertEqual(self.commit_of(request), expected)

    def test_what_cannot_be_told_is_left_out(self):
        for request in ("head 0123abcdef9", "커밋 0123abcdef9", "PR #12를 본다",
                        f"앞 검토 head {self.base[:9]}가 막았다. `최종 판정: 병합 가능 — head {self.first[:9]}`"):
            with self.subTest(request):
                self.assertIsNone(V.read(request, self.repo))
        self.assertIsNone(V.read("본다", self.repo, folder=False))
        self.git("checkout", "-q", "main")
        self.assertIsNone(V.read("PR #12를 main에 합쳐도 되는지 본다", self.repo))
        self.assertIsNone(V.read(f"head {self.first}", self.root))       # no repository
        with mock.patch.object(V.subprocess, "run", side_effect=subprocess.TimeoutExpired("git", 1)):
            self.assertIsNone(V.read(f"head {self.first}", self.repo))

    def test_the_branch_and_uncommitted_edits_are_noted(self):
        self.assertEqual(V.read("본다", self.repo), {"commit": self.second, "branch": "fix"})
        self.assertNotIn("branch", V.read(f"head {self.first}", self.repo))      # no branch ends there
        self.git("branch", "stacked")
        self.assertEqual(V.read("가지 stacked를 본다", self.repo)["branch"], "stacked")
        (self.repo / "work.txt").write_text("not committed")
        self.assertIs(V.read("본다", self.repo)["uncommitted"], True)
        self.assertNotIn("uncommitted", V.read(f"head {self.first}", self.repo))  # the edits are not in that commit


class LaterReadTest(Repository):
    def setUp(self):
        super().setUp()
        self.jobs = self.root / "jobs.log"
        self.rows = []
        self.jobs.write_text("")

    def route(self, route_id=ROUTE_ID, **extra):
        value = {"route_id": route_id, "route_hash": "sha256:" + "1" * 64, "capability": "unit", "cwd": str(self.repo),
                 "artifact_root": str(self.root), "source_commit": self.second, **extra}
        (self.root / f"{route_id}.json").write_text(json.dumps(value))
        return value

    def row(self, attempt, route, **extra):
        meta = {"attempt_id": attempt, "capability": "unit", "unit": "qa/code-review", "route_node": "unit",
                "worker_type": "review", "dispatch_depth": "1", "route_id": route["route_id"],
                "route_hash": route["route_hash"], "route_file": str(self.root / f"{route['route_id']}.json"),
                "artifact_root": route["artifact_root"], "note": "completed-marker", **extra}
        self.rows.append("\t".join(["2026-12-24T01:00:00.000000Z", "done", str(self.repo), str(self.repo), attempt,
                                    ",".join(f"{key}={value}" for key, value in meta.items())]))
        self.jobs.write_text("\n".join(self.rows) + "\n")

    def report(self, attempt, route, line):
        slot = DTC.terminal_slot(self.root, route["route_id"], attempt)
        slot.mkdir(parents=True)
        (slot / "report.md").write_text(f"# Review\n\n{line}\n")
        (slot / "owner-envelope.json").write_text(json.dumps({"primary_path": str(slot / "report.md")}))


class SummaryLineTest(LaterReadTest):
    def line(self, seen, attempt="att-first"):
        return V.summary_line(self.route(seen=seen), self.jobs, attempt, text)

    def test_the_line_says_where_the_branch_stands_now(self):
        short = self.second[:7]
        seen = {"commit": self.second, "branch": "fix"}
        self.assertEqual(self.line(seen), f"seen {short}  (seen_tip)")
        self.assertEqual(self.line({**seen, "uncommitted": True}), f"seen {short}  (seen_tip · seen_uncommitted)")
        self.commit("third"), self.commit("fourth")
        self.assertEqual(self.line(seen), f"seen {short}  (seen_later 2)")
        self.assertEqual(self.line({"commit": self.first}), f"seen {self.first[:7]}  (seen_later 3)")
        self.git("checkout", "-q", "main")
        self.git("branch", "-D", "fix")                       # the branch is gone: only the commit is left to say
        self.assertEqual(self.line(seen), f"seen {short} ")
        self.assertEqual(self.line(None), "")

    def test_a_later_turn_shows_its_own_commit_and_never_the_first_one(self):
        route = self.route(seen={"commit": self.first})
        self.row("att-first", route)
        self.assertEqual(V.read_turn("고쳤습니다. 다시 봐 주세요.", route), None)      # the folder never stood for it
        told = UC.submit(self.jobs, ROUTE_ID, f"새 head {self.second[:9]}", seen=V.read_turn(f"새 head {self.second[:9]}", route))
        plain = UC.submit(self.jobs, ROUTE_ID, "고쳤습니다. 다시 봐 주세요.")
        turns = [UC.attempt_id_for(ROUTE_ID, "unit", kept["entry"]["id"]) for kept in (told, plain)]
        for number, attempt in enumerate(turns, 2):
            self.row(attempt, route, turn=number, continues_attempt_id="att-first")
        self.assertEqual(V.of_attempt(route, self.jobs, "att-first"), {"commit": self.first})
        self.assertEqual(V.of_attempt(route, self.jobs, turns[0])["commit"], self.second)
        self.assertEqual(V.summary_line(route, self.jobs, turns[1], text), "")

    def test_a_record_free_answer_carries_the_line_before_the_answer(self):
        report = self.root / "report.md"
        report.write_text("fine\n")
        lines = unit_ephemeral.answer_summary(self.route(), report, head="[done]", seen="본 것: abc1234").splitlines()
        self.assertEqual(lines[1:], ["본 것: abc1234", "Answer:", "fine"])


class LastPassedTest(LaterReadTest):
    def review(self, number, commit, verdict="mergeable", **row):
        route = self.route("rt-" + str(number) * 16, seen={"commit": commit})
        self.row(f"att-{number}", route, **row)
        self.report(f"att-{number}", route, f"Final verdict: {verdict} — head {commit[:9]}")

    def last(self, head="fix", base="main"):
        return V.last_passed(self.jobs, self.root, self.repo, head, base)

    def test_the_newest_passing_review_of_the_branch_answers(self):
        self.assertIsNone(self.last())
        self.review(1, self.base)                              # a review of main itself is not one of the branch
        self.assertIsNone(self.last())
        self.review(2, self.first)
        self.review(4, self.second, unit="qa/test")
        self.assertEqual(self.last(), {"commit": self.first, "later": 1, "route_id": "rt-" + "2" * 16, "attempt_id": "att-2"})
        self.review(3, self.second, verdict="changes requested")
        self.assertIsNone(self.last())                         # the newest one found something to fix
        self.review(5, self.second)
        self.assertEqual((self.last()["commit"], self.last()["later"]), (self.second, 0))
        self.assertEqual(self.last(head="main", base=None)["commit"], self.base)

    def test_only_the_newest_reviews_are_opened(self):
        self.review(1, self.first)
        self.review(2, self.base)
        with mock.patch.object(V, "REVIEWS_READ", 1):
            self.assertIsNone(self.last())
        self.assertEqual(self.last()["commit"], self.first)


if __name__ == "__main__":
    unittest.main()
