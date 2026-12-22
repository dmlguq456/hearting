"""12-16 (the person: "에이전트가 반복해서 앞으로 그러지 않겠다는 말만큼 의미없는게 없어"): a correction the person
asked for keeps what counts as done and the work that carries it, so the next session can look at the result instead of the
promise (artifact-path-contract U11a).

Through the shipped command (`hearting run backlog`): the correction is written once with `verify:` and `route:`; the same
request again joins that job; `evidence` says whether the work linked last completed after it was linked and after the last
`correction:`; and `close` writes the same on the `closed:` line. Nothing here holds a job back: `close` always closes.
"""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
import datetime
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "utilities")]
import backlog  # noqa: E402
import backlog_items as B  # noqa: E402

TITLE = "Turso 복제 사고 재발 방지와 교정 결과 검증"
SOURCE = "사용자 “재발한 원인을 조사해. 그리고 하팅에서 해결 방안을 마련해”"
VERIFY = "모의 호출 0회, 허용 사례와 로컬 복원 통과"
FIRST, SECOND, THIRD = ("rt-" + letter * 16 for letter in "abc")
SECONDS = datetime.timedelta(seconds=1)


def now():
    return datetime.datetime.now(datetime.timezone.utc)


def iso(moment):
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


class CorrectionJobTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="blg-correction-")
        self.addCleanup(self._tmp.cleanup)
        self.project = Path(self._tmp.name) / "project"
        self.root = self.project / ".agent_reports"
        (self.root / ".runtime" / "routes").mkdir(parents=True)
        self.cycles = self.root / ".runtime" / "artifact-producer" / "v1" / "cycles"
        self.cycles.mkdir(parents=True)
        self.file, self.closed = self.root / "backlog.md", self.root / "backlog-closed.md"
        for route in (FIRST, SECOND, THIRD):
            (self.root / ".runtime" / "routes" / f"{route}.json").write_text(json.dumps({"route_id": route}))

    def backlog(self, *args, ok=True):
        env = dict(os.environ, AGENT_HOME=str(ROOT))
        env.pop("AGENT_ARTIFACT_ROOT", None)
        done = subprocess.run(["sh", str(ROOT / "tools/install/harness.sh"), "run", "backlog", *args], cwd=self.project,
                              env=env, capture_output=True, text=True, timeout=120)
        self.assertEqual(done.returncode == 0, ok, done.stdout + done.stderr)
        return done.stdout if ok else done.stderr

    def cycle(self, route, *, state="sealed", cycle_state=None, at=None):
        cycle_id = f"cyc_{route[3:]}"
        record = {"cycle_id": cycle_id, "route_id": route, "state": state, "schema_version": 1, "started_on": iso(now()),
                  "cycle_state": cycle_state, "completion": {"at": iso(at)} if at else None}
        (self.cycles / f"{cycle_id}.json").write_text(json.dumps({key: value for key, value in record.items() if value}))

    def text(self):
        return self.file.read_text(encoding="utf-8")

    def age(self, seconds):
        """Every stamp in the file ``seconds`` earlier, so the test need not wait for the clock."""
        def back(found):
            return iso(datetime.datetime.fromisoformat(found.group().replace("Z", "+00:00")) - seconds * SECONDS)
        self.file.write_text(backlog.re.sub(r"\d{4}-\d\d-\d\dT[\d:]+Z", back, self.text()), encoding="utf-8")

    def result(self, says):
        before = self.file.read_bytes()
        shown = self.backlog("evidence", TITLE)
        self.assertIn(says, shown.splitlines()[-1])
        self.assertEqual(self.file.read_bytes(), before, "evidence only reads")
        return shown

    def test_a_correction_is_followed_from_the_first_request_to_its_completed_work(self):
        self.backlog("add", TITLE, "--campaign", "c1", "--kind", "fix", "--source", SOURCE, "--note", "처음 본 일",
                     "--verify", VERIFY, "--route", FIRST)
        self.assertIn(f"  verify: {VERIFY}\n", self.text())
        self.assertRegex(self.text(), rf"  route: {FIRST} · linked [0-9T:-]+Z\n")
        written = self.text()
        self.assertIn("nothing written", self.backlog("add", TITLE, "--campaign", "c1", "--note", "처음 본 일", "--route", FIRST))
        self.assertEqual(self.text(), written, "the same command twice adds nothing")
        self.result("not confirmed: route " + FIRST + " has no producer cycle")
        self.cycle(FIRST, state="open")
        self.result("is still running")
        self.cycle(FIRST, cycle_state="abandoned")
        self.result("ended without a completion")
        # Another owner takes it over: the work linked last is the one looked at; a progress note changes nothing.
        self.backlog("link", TITLE, SECOND)
        self.assertIn("nothing written", self.backlog("link", TITLE, SECOND))
        self.backlog("note", TITLE, "진행: 1단계 구현 완료, 검토 대기")
        self.age(60)
        self.cycle(SECOND, cycle_state="completed", at=now() - 30 * SECONDS)
        self.result(f"result: confirmed by linked work {SECOND}")
        # The person says it again, in another campaign: the one job takes it, and the earlier completion no longer covers it.
        said = self.backlog("add", TITLE, "--campaign", "c2", "--topic", "다른 주제", "--note", "아직도 호출이 난다\n로그에 남음")
        self.assertIn("no second job added", said)
        self.assertRegex(self.text(), r"\n  correction: 아직도 호출이 난다 로그에 남음 · at [0-9T:-]+Z\n")
        self.assertEqual(self.text().count(f"- {TITLE}"), 1)
        self.result("before the last correction")
        # Work finished long ago is not this correction's; the work completed after it is.
        self.age(60)
        self.cycle(THIRD, cycle_state="completed", at=now() - datetime.timedelta(days=30))
        self.backlog("link", TITLE, THIRD)
        self.result("completed before it was linked")
        self.cycle(THIRD, cycle_state="completed", at=now() + SECONDS)
        shown = self.result(f"confirmed by linked work {THIRD}")
        self.assertIn(f"verify: {VERIFY}", shown)
        self.assertIn("correction: 아직도 호출이 난다", shown)
        # The same words again: one line, with the new time.
        self.age(60)
        self.cycle(THIRD, cycle_state="completed", at=now() - 30 * SECONDS)
        self.result("confirmed by linked work")
        self.backlog("note", TITLE, "아직도 호출이 난다 로그에 남음", "--correction")
        self.assertEqual(self.text().count("correction:"), 1)
        self.result("before the last correction")

    def test_close_always_closes_and_says_what_was_confirmed(self):
        for completed, says in ((False, f"not confirmed: route {FIRST} has no producer cycle"),
                                (True, rf"confirmed by linked work {FIRST} \(cycle cyc_a+, [0-9T:-]+Z\)")):
            with self.subTest(says=says):
                self.backlog("add", TITLE, "--verify", VERIFY, "--route", FIRST)
                if completed:
                    self.cycle(FIRST, cycle_state="completed", at=now() + SECONDS)
                self.assertIn("Closed", said := self.backlog("close", TITLE, "--text", "사람이 접기로 함"))
                self.assertRegex(said, "Result " + says)
                self.assertRegex(self.closed.read_text(encoding="utf-8"), rf"  closed: [0-9-]+ 사람이 접기로 함 · {says}\n")
                self.assertNotIn(TITLE, self.text())
                self.closed.unlink()

    def test_a_broken_record_does_not_hold_the_close(self):
        self.backlog("add", TITLE, "--verify", VERIFY, "--route", FIRST)
        self.cycle(FIRST, cycle_state="completed", at=now())
        record = next(self.cycles.glob("cyc_*.json"))
        record.write_text(json.dumps({**json.loads(record.read_text()), "completion": "broken"}))
        self.assertIn("could not be read", self.backlog("close", TITLE))
        self.assertIn(f"- {TITLE}", self.closed.read_text(encoding="utf-8"))

    def test_jobs_without_verify_are_as_before(self):
        self.backlog("add", "Panel shows the wrong count", "--campaign", "c1", "--kind", "fix")
        self.assertIn("Added", self.backlog("add", "Panel shows the wrong count", "--campaign", "c2"))
        self.backlog("add", "Other", "--kind", "task")
        self.assertIn("no verify: line", self.backlog("evidence", "Other"))
        self.assertNotIn("Result", self.backlog("close", "Other", "--text", "fixed by #1234"))
        self.assertRegex(self.closed.read_text(encoding="utf-8"), r"  closed: [0-9-]+ fixed by #1234\n$")
        # A title open twice is not guessed at: the request is a job of its own place, as `add` always was.
        self.assertIn("Added", self.backlog("add", "Panel shows the wrong count", "--campaign", "c3", "--verify", VERIFY))

    def test_an_existing_job_gains_its_criterion_and_work_once(self):
        self.backlog("add", TITLE, "--kind", "fix", "--source", SOURCE)
        self.backlog("add", TITLE + " 후속 정리")                         # a title sharing the prefix
        self.assertIn("no second job added", self.backlog("add", TITLE, "--verify", VERIFY, "--route", FIRST))
        self.assertIn("matches 2 jobs", self.backlog("link", TITLE, FIRST, "--verify", "다른 기준", ok=False))
        self.assertEqual((self.text().count("verify:"), self.text().count(f"route: {FIRST}")), (1, 1))

    def test_a_route_id_is_looked_at_but_an_unregistered_one_is_written(self):
        self.backlog("add", TITLE, "--verify", VERIFY)
        self.result("no registered work is linked")
        self.assertIn("not a route id", self.backlog("link", TITLE, "not-a-route", ok=False))
        unknown = "rt-" + "e" * 16
        self.assertIn("is not registered under", self.backlog("link", TITLE, unknown))
        self.assertIn(f"  route: {unknown} · linked", self.text())
        self.file.write_text(self.text().split(" · linked")[0] + "\n", encoding="utf-8")       # a line written by hand
        self.cycle(unknown, cycle_state="completed", at=now())
        self.result("does not say when it was linked")

    def test_a_finished_route_names_the_job_it_was_linked_to(self):
        self.backlog("add", TITLE, "--verify", VERIFY, "--route", FIRST)
        self.backlog("note", TITLE, "진행 메모에는 route 이름이 없다")
        self.backlog("add", "Named by memo and link", "--note", f"{FIRST} 병합 대기", "--route", FIRST)
        self.backlog("add", "Taken over", "--route", FIRST)
        self.backlog("link", "Taken over", SECOND)
        with mock.patch.dict(os.environ, {"FLEET_NOW_LANG": "en"}):
            lines = backlog.route_close_notices({"route_id": FIRST, "artifact_root": str(self.root)})
        self.assertEqual([line.split(" — ")[0] for line in lines], ['backlog: "Named by memo and link"', f'backlog: "{TITLE}"'])
        self.assertIn(f"linked to route {FIRST} · close: hearting run backlog close", lines[1])

    def test_a_continuation_is_judged_by_its_own_completion(self):
        campaign, cycle = "camp_" + "1" * 32, "cyc_" + "2" * 32
        folder = self.root / "campaigns" / "c1"
        (folder / "cycles" / cycle).mkdir(parents=True)
        (folder / "campaign.json").write_text(json.dumps({"campaign_id": campaign}))
        t1, t2 = "2026-12-16T01:00:00Z", "2026-12-16T03:00:00Z"
        record = {"campaign_id": campaign, "cycle_id": cycle, "route_id": FIRST, "completion": {"at": t1}}

        def event(kind, by, at):
            return {"event_type": kind, "recorded_at": at, "provenance": {"producer_route_id": by}, "payload": {"route_id": by}}

        def completion(route, *events):
            manifest = folder / "cycles" / cycle / "manifest.json"
            if events:
                manifest.write_text(json.dumps({"cycle": {"state": "completed"}, "events": list(events)}))
            at = backlog.route_completion(self.root, record, route)
            return at and iso(at)
        self.assertEqual((completion(FIRST), completion(SECOND)), (t1, None), "no manifest: only the route that began the cycle")
        both = [event("cycle.completed", FIRST, t1), event("route.terminal.recorded", FIRST, t1),
                event("cycle.completed", SECOND, t2)]
        self.assertEqual((completion(FIRST, *both), completion(SECOND, *both)), (t1, t2))
        taken = [event("cycle.abandoned", FIRST, t1), event("route.terminal.recorded", FIRST, t1),
                 event("route.terminal.recorded", SECOND, t2)]
        self.assertEqual((completion(FIRST, *taken), completion(SECOND, *taken)), (None, t2))

    def test_reader_keeps_the_new_lines_as_text(self):
        self.backlog("add", TITLE, "--kind", "fix", "--verify", VERIFY, "--route", FIRST)
        (_heading, job), = B.jobs(B.parse(self.text().splitlines()))
        self.assertEqual(job["kind"], "fix")
        self.assertIn((None, f"verify: {VERIFY}"), job["lines"])


if __name__ == "__main__":
    unittest.main()
